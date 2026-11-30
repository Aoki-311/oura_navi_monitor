from copy import deepcopy
from types import SimpleNamespace

import pytest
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


def test_conditional_membership_is_reported_without_removing_restrictions():
    cloud = PolicyApi(binding(MEMBER, condition=True))
    assert LcsIapPolicy(cloud).reconcile(EMAIL, True) == "already_conditional"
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


def test_web_wakes_only_the_fixed_job_with_no_overrides(monkeypatch):
    from contextlib import nullcontext
    calls = []
    def post(url, *, json, timeout, allow_redirects):
        calls.append((url, json, allow_redirects))
        return SimpleNamespace(status_code=200)
    monkeypatch.setenv("K_SERVICE", "oura-navi-monitor")
    monkeypatch.setattr(iap_access, "_runtime_session", lambda: nullcontext(SimpleNamespace(post=post)))
    iap_access.wake_iap_job()
    assert calls == [("https://run.googleapis.com/v2/projects/lcs-developer-483404/locations/us-central1/jobs/oura-navi-monitor-iap:run", {}, False)]
    monkeypatch.setenv("K_SERVICE", "lcs-rag-app")
    with pytest.raises(RuntimeError):
        iap_access.wake_iap_job()
    assert len(calls) == 1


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
    from app.settings import get_settings
    settings = get_settings()
    monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
    monkeypatch.setenv("K_SERVICE", "oura-navi-monitor")
    assert iap_access.web_dispatcher(settings) is None
    settings = settings.model_copy(update={"monitor_iap_roster_sync_enabled": True})
    monkeypatch.setenv("K_SERVICE", "other-service")
    assert iap_access.web_dispatcher(settings) is None
    monkeypatch.setenv("K_SERVICE", "oura-navi-monitor")
    assert iap_access.web_dispatcher(settings) is iap_access.wake_iap_job
    with pytest.raises(RuntimeError, match="名簿の保存先"):
        iap_access.web_dispatcher(settings.model_copy(update={"monitor_firestore_user_collection": "test_users"}))
    monkeypatch.setenv("FIRESTORE_EMULATOR_HOST", "127.0.0.1:8081")
    assert iap_access.web_dispatcher(settings) is None
