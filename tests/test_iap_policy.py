from copy import deepcopy
from types import SimpleNamespace

import pytest
from google.auth.exceptions import RefreshError, TransportError
from requests import Timeout

from app.jobs import iap_access
from app.repositories import iap_policy
from app.repositories.iap_policy import ACCESSOR, POLICY_URL, IapPolicyError, LcsIapPolicy


EMAIL = "employee@example.com"
MEMBER = "user:" + EMAIL
OTHER = "user:another@example.com"
CONDITION = {"title": "Limited", "expression": "request.time < timestamp('2027-01-01T00:00:00Z')"}


def binding(*members, role=ACCESSOR, condition=False):
    row = {"role": role, "members": list(members)}
    if condition:
        row["condition"] = CONDITION
    return row


class PolicyApi:
    def __init__(self, *bindings):
        self.policy = {"bindings": list(bindings), "etag": "initial", "version": 3,
                       "auditConfigs": [{"service": "allServices", "auditLogConfigs": [{"logType": "DATA_READ"}]}]}
        self.sets = []
        self.reads = 0
        self.on_set = None
        self.get_status = 200

    def post(self, url, *, json, timeout, allow_redirects):
        assert url.startswith(POLICY_URL + ":") and allow_redirects is False
        if url == POLICY_URL + ":getIamPolicy":
            assert json == {"options": {"requestedPolicyVersion": 3}}
            self.reads += 1
            return SimpleNamespace(status_code=self.get_status, json=lambda: deepcopy(self.policy))
        assert url == POLICY_URL + ":setIamPolicy"
        candidate = json["policy"]
        assert candidate["etag"] == self.policy["etag"] and candidate["version"] == 3
        assert candidate["auditConfigs"] == self.policy["auditConfigs"]
        self.sets.append(deepcopy(candidate))
        if self.on_set:
            return self.on_set(candidate)
        self.policy = {**candidate, "etag": str(len(self.sets))}
        return SimpleNamespace(status_code=200)


@pytest.fixture(autouse=True)
def fast_retry(monkeypatch):
    monkeypatch.setattr(iap_policy, "sleep", lambda seconds: None)


def test_grant_preserves_policy_and_checks_google_readback():
    other = binding(MEMBER, role="roles/viewer")
    limited = binding(OTHER, condition=True)
    group = "group:team@example.com"
    cloud = PolicyApi(other, limited, binding(group, OTHER))
    granted = LcsIapPolicy(cloud).reconcile("  EMPLOYEE@example.com ", True)
    assert granted == "granted" and cloud.reads == 2
    assert cloud.policy["bindings"] == [other, limited, binding(group, OTHER, MEMBER)]
    assert LcsIapPolicy(cloud).reconcile(EMAIL, True) == "already_granted"
    assert len(cloud.sets) == 1


@pytest.mark.parametrize("failure,transient", [(TransportError("timeout"), True),
                                               (RefreshError("unavailable", retryable=True), True),
                                               (RefreshError("denied"), False)])
def test_service_credential_failure_is_classified_for_delivery(failure, transient):
    cloud = PolicyApi()

    def unavailable(*_args, **_kwargs):
        raise failure

    cloud.post = unavailable
    with pytest.raises(IapPolicyError) as error:
        LcsIapPolicy(cloud).reconcile(EMAIL, True)
    assert isinstance(error.value, iap_policy.IapPolicyUnavailable) is transient


def test_conditional_membership_is_reported_without_removing_restrictions():
    cloud = PolicyApi(binding(MEMBER, condition=True))
    assert LcsIapPolicy(cloud).reconcile(EMAIL, True) == "already_conditional"
    assert not cloud.sets


def test_production_v3_empty_condition_duplicate_revoke_restore():
    members = [f"user:employee{i}@example.com" for i in range(194)]
    unaffected = binding(OTHER, role="roles/viewer")
    original = {**binding(*members, MEMBER), "condition": {}}
    cloud = PolicyApi(unaffected, original)
    client = LcsIapPolicy(cloud)
    assert client.reconcile(EMAIL, True) == "already_listed"
    assert cloud.reads == 1 and not cloud.sets
    assert client.reconcile(EMAIL, False) == "revoked"
    assert cloud.policy["bindings"] == [unaffected, {**original, "members": members}]
    assert client.reconcile(EMAIL, True) == "granted"
    assert cloud.policy["bindings"] == [unaffected, original]
    assert cloud.reads == 5 and len(cloud.sets) == 2
    assert all(write["bindings"][1]["condition"] == {} for write in cloud.sets)


@pytest.mark.parametrize("other_binding", [binding(OTHER), binding(OTHER, condition=True),
                                            {**binding(OTHER), "condition": {}}])
@pytest.mark.parametrize("grant", [True, False])
def test_mixed_or_duplicate_opaque_templates_never_written(other_binding, grant):
    original = {**binding(OTHER if grant else MEMBER), "condition": {}}
    cloud = PolicyApi(original, other_binding)
    with pytest.raises(IapPolicyError):
        LcsIapPolicy(cloud).reconcile(EMAIL, grant)
    assert not cloud.sets


@pytest.mark.parametrize("rows,grant", [
    ([{**binding(MEMBER), "condition": {}}], False),
    ([binding(OTHER, condition=True)], True),
    ([binding(OTHER), binding("group:other@example.com")], True),
])
def test_no_loss_of_only_template_or_widening_of_a_real_condition(rows, grant):
    cloud = PolicyApi(*rows)
    with pytest.raises(IapPolicyError):
        LcsIapPolicy(cloud).reconcile(EMAIL, grant)
    assert not cloud.sets


@pytest.mark.parametrize("others", [[], [binding(OTHER)]])
def test_revoke_from_a_genuine_conditional_binding_removes_direct_access(others):
    cloud = PolicyApi(binding(MEMBER, condition=True), *others)
    assert LcsIapPolicy(cloud).reconcile(EMAIL, False) == "revoked"
    assert cloud.policy["bindings"] == others


@pytest.mark.parametrize("status", [200, 409, 412])
def test_opaque_grant_refuses_changed_template_on_readback_or_retry(status):
    cloud = PolicyApi({**binding(OTHER), "condition": {}})
    def change_template(candidate):
        cloud.policy = {**candidate, "bindings": [binding(OTHER, MEMBER) if status == 200 else binding(OTHER)],
                        "etag": "changed"}
        return SimpleNamespace(status_code=status)
    cloud.on_set = change_template
    with pytest.raises(IapPolicyError):
        LcsIapPolicy(cloud).reconcile(EMAIL, True)
    assert len(cloud.sets) == 1
    assert cloud.sets[0]["bindings"] == [{**binding(OTHER, MEMBER), "condition": {}}]


def test_opaque_revoke_requires_original_template_to_survive_on_readback():
    cloud = PolicyApi({**binding(OTHER, MEMBER), "condition": {}})
    def rewrite(candidate):
        cloud.policy = {**candidate, "bindings": [binding(OTHER)], "etag": "changed"}
        return SimpleNamespace(status_code=200)
    cloud.on_set = rewrite
    with pytest.raises(IapPolicyError):
        LcsIapPolicy(cloud).reconcile(EMAIL, False)
    assert len(cloud.sets) == 1 and cloud.sets[0]["bindings"] == [{**binding(OTHER), "condition": {}}]


@pytest.mark.parametrize("condition,version", [({}, 1), (None, 3), ([], 3), (True, 3),
                                               ({"title": "missing expression"}, 3),
                                               ({"expression": "   "}, 3), ({"expression": 1}, 3)])
def test_invalid_condition_is_not_an_empty_template(condition, version):
    cloud = PolicyApi({**binding(OTHER), "condition": condition})
    cloud.policy["version"] = version
    with pytest.raises(IapPolicyError):
        LcsIapPolicy(cloud).reconcile(EMAIL, True)
    assert not cloud.sets


def test_removal_of_only_direct_grants_preserves_other_principals_and_roles():
    group = "group:team@example.com"
    read_access = binding(MEMBER, role="roles/viewer")
    cloud = PolicyApi(binding("user:Employee@example.com", OTHER), binding(MEMBER, condition=True),
                      binding(MEMBER, group, condition=True), read_access)
    assert LcsIapPolicy(cloud).reconcile(EMAIL, False) == "revoked"
    assert cloud.policy["bindings"] == [binding(OTHER), binding(group, condition=True), read_access]
    assert LcsIapPolicy(cloud).reconcile(EMAIL, False) == "already_absent"
    assert len(cloud.sets) == 1


def test_concurrent_policy_change_is_reread_and_merged():
    cloud = PolicyApi()
    def race(candidate):
        cloud.policy["bindings"].append(binding(OTHER))
        cloud.policy["etag"] = "concurrent"
        cloud.on_set = None
        return SimpleNamespace(status_code=409)
    cloud.on_set = race
    leases = []
    assert LcsIapPolicy(cloud).reconcile(EMAIL, True, before_write=lambda: leases.append(1)) == "granted"
    assert [p["etag"] for p in cloud.sets] == ["initial", "concurrent"]
    assert leases == [1, 1] and cloud.policy["bindings"] == [binding(OTHER, MEMBER)]


def test_lost_response_after_write_is_verified_without_resubmission():
    cloud = PolicyApi()
    def lose_response(candidate):
        cloud.policy = {**candidate, "etag":"updated"}
        raise Timeout()
    cloud.on_set = lose_response
    assert LcsIapPolicy(cloud).reconcile(EMAIL, True) == "granted"
    assert len(cloud.sets) == 1 and cloud.reads == 2


def test_unconfirmed_writes_and_permission_errors_never_report_success():
    cloud = PolicyApi()
    cloud.on_set = lambda _: SimpleNamespace(status_code=200)
    with pytest.raises(IapPolicyError, match="確認できません"):
        LcsIapPolicy(cloud).reconcile(EMAIL, True)
    assert cloud.reads == 5
    cloud.get_status = 403
    with pytest.raises(IapPolicyError, match="設定権限"):
        LcsIapPolicy(cloud).reconcile(EMAIL, False)


@pytest.mark.parametrize("corrupt", [{"etag": ""}, {"version": 9}, {"bindings": {}},
                                     {"bindings": [binding(MEMBER, role=ACCESSOR+"_withcond_hash")]},
                                     {"version": 1, "bindings": [binding(MEMBER, condition=True)]}])
def test_unusable_google_policy_never_written(corrupt):
    cloud = PolicyApi()
    cloud.policy.update(corrupt)
    with pytest.raises(IapPolicyError):
        LcsIapPolicy(cloud).reconcile(EMAIL, True)
    assert not cloud.sets


def test_lost_lease_cannot_write():
    cloud = PolicyApi()
    def expired():
        raise RuntimeError("expired")
    with pytest.raises(RuntimeError, match="expired"):
        LcsIapPolicy(cloud).reconcile(EMAIL, True, before_write=expired)
    assert not cloud.sets


@pytest.mark.parametrize("wrong", ["CLOUD_RUN_JOB", "project/project-id",
                                  "instance/service-accounts/default/email", "instance/region"])
def test_worker_rejects_wrong_target_before_opening_store(monkeypatch, wrong):
    values = {"project/project-id": iap_access.PROJECT, "instance/service-accounts/default/email": iap_access.JOB_ACCOUNT,
              "instance/region": "projects/643644246736/regions/us-central1"}
    monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
    monkeypatch.setenv("CLOUD_RUN_JOB", "other" if wrong == "CLOUD_RUN_JOB" else iap_access.JOB_NAME)
    values[wrong] = "other"
    monkeypatch.setattr(iap_access, "_metadata_value", values.__getitem__)
    monkeypatch.setattr(iap_access, "_runtime_session", lambda: pytest.fail("unexpected Google session"))
    with pytest.raises(RuntimeError, match="実行アカウント"):
        iap_access.main()


def test_worker_uses_the_same_named_firestore_database_as_the_roster(monkeypatch):
    from contextlib import nullcontext
    from app.repositories import iap_queue
    from app.settings import get_settings
    settings = get_settings()
    values = {"project/project-id": iap_access.PROJECT, "instance/service-accounts/default/email": iap_access.JOB_ACCOUNT,
              "instance/region": "projects/643644246736/regions/us-central1"}
    monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
    monkeypatch.setenv("CLOUD_RUN_JOB", iap_access.JOB_NAME)
    monkeypatch.setattr(iap_access, "_metadata_value", values.__getitem__)
    http = SimpleNamespace(credentials=object())
    monkeypatch.setattr(iap_access, "_runtime_session", lambda: nullcontext(http))
    calls = []
    class Connection:
        def __init__(self, **options):
            calls.append(options)
        def close(self):
            calls.append("closed")
    class Queue:
        def __init__(self, db):
            assert isinstance(db, Connection)
        def drain(self, policy):
            assert isinstance(policy, LcsIapPolicy) and policy.http is http
            calls.append("drained")
    monkeypatch.setattr(iap_access.firestore, "Client", Connection)
    monkeypatch.setattr(iap_queue, "IapQueue", Queue)
    iap_access.main()
    assert settings.monitor_firestore_database == "lcs-user-data"
    assert calls == [{"project": iap_access.PROJECT, "database": "lcs-user-data", "credentials": http.credentials},
                     "drained", "closed"]


@pytest.mark.parametrize("field", ["monitor_project_id", "monitor_firestore_database", "monitor_firestore_user_collection"])
def test_worker_rejects_other_roster_source(monkeypatch, field):
    from app import settings
    source = settings.get_settings().model_copy(update={field: "other"})
    values = {"project/project-id": iap_access.PROJECT, "instance/service-accounts/default/email": iap_access.JOB_ACCOUNT,
              "instance/region": "projects/643644246736/regions/us-central1"}
    monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
    monkeypatch.setenv("CLOUD_RUN_JOB", iap_access.JOB_NAME)
    monkeypatch.setattr(iap_access, "_metadata_value", values.__getitem__)
    monkeypatch.setattr(settings, "get_settings", lambda: source)
    monkeypatch.setattr(iap_access, "_runtime_session", lambda: pytest.fail("unexpected Google session"))
    with pytest.raises(RuntimeError, match="名簿の保存先"):
        iap_access.main()


def test_only_the_monitor_web_service_can_enqueue_production_access(monkeypatch):
    from app.iap_job_contract import IMAGE_REPOSITORY
    from app.settings import get_settings
    settings = get_settings()
    monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
    monkeypatch.setenv("K_SERVICE", "oura-navi-monitor")
    assert iap_access.web_dispatcher(settings) is None
    settings = settings.model_copy(update={"monitor_iap_roster_sync_enabled": True,
                                           "monitor_iap_job_image": IMAGE_REPOSITORY + "@sha256:" + "a" * 64,
                                           "monitor_allow_unverified_local": False})
    monkeypatch.setenv("K_SERVICE", "other-service")
    with pytest.raises(RuntimeError, match="本番 Monitor"):
        iap_access.web_dispatcher(settings)
    monkeypatch.setenv("K_SERVICE", "oura-navi-monitor")
    assert iap_access.web_dispatcher(settings) is iap_access.wake_iap_job
    with pytest.raises(RuntimeError, match="名簿の保存先"):
        iap_access.web_dispatcher(settings.model_copy(update={"monitor_firestore_user_collection": "test_users"}))
    monkeypatch.setenv("FIRESTORE_EMULATOR_HOST", "127.0.0.1:8081")
    with pytest.raises(RuntimeError, match="本番 Monitor"):
        iap_access.web_dispatcher(settings)
