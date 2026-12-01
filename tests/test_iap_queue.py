from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore
import pytest

from app.domain.management_errors import revision_text
from app.repositories.iap_policy import IapPolicyError
from app.repositories.iap_queue import DISPATCH_UNCONFIRMED, LEASE, IapQueue, public, transitions
from app.repositories.user_directory import UserDirectoryRepository
from app.settings import Settings


def test_slow_operations_offer_recovery_only_with_a_persisted_signal():
    now = datetime.now(timezone.utc)
    row = {"state": "pending", "updatedAt": now - timedelta(seconds=45), "actions": []}
    assert public(row, "receipt")["retryReason"] is None
    assert public({**row, "message": DISPATCH_UNCONFIRMED}, "receipt")["retryReason"] == "dispatch_unconfirmed"
    stalled = {**row, "updatedAt": now - 2 * LEASE}
    for state in ("pending", "running"):
        assert public({**stalled, "state": state}, "receipt")["retryReason"] == "no_recent_progress"
    for state in ("done", "superseded", "failed"):
        assert public({**stalled, "state": state}, "receipt")["retryReason"] is None


def test_profile_only_updates_do_not_change_permissions():
    old = {"email": "one@example.com", "is_active": True}
    assert transitions(old, {**old, "name": "changed"}, "update") == {}
    assert transitions({}, {**old, "is_active": False}, "create") == {}
    assert transitions({**old, "iap_managed_email": "first@example.com"},
                       {**old, "is_deleted": True, "is_active": False}, "delete") == {
                           "first@example.com": False, "one@example.com": False}


def test_access_outage_blocks_changes_before_queue_and_allows_profile_edits(directory):
    from app.contracts.admin import UserCreate, UserDelete, UserPatch
    from app.domain.analysis_scopes import SCOPE_POLICY_VERSION
    from app.domain.management_errors import ManagementError
    from app.services.user_management import UserManagementService

    calls = []
    available = True

    def check_ready():
        if not available:
            raise RuntimeError("IAP 同期 Job の準備を確認できません。")

    service = UserManagementService(directory=directory, iap_wake=lambda _op, _generation: calls.append("run"), iap_readiness=check_ready)
    actor = "admin@example.com"
    version = {"expected_scope_policy_version": SCOPE_POLICY_VERSION}
    profile = UserCreate(name="担当者", email="one@example.com", area="首都圏A", workplace="東京",
                         role="社員MR", department="DM専任", **version)
    registered = service.create_user(profile, actor=actor)
    op = registered["iapSync"]["id"]
    member = registered["roster_id"]
    available = False
    revision = {"expected_updated_at": revision_text(registered["updated_at"]), **version}
    for action in (
        lambda: service.create_user(profile, actor=actor),
        lambda: service.create_user(profile.model_copy(update={"email": "two@example.com"}), actor=actor),
        lambda: service.update_user(member, UserPatch(is_active=False, **revision), actor=actor),
        lambda: service.update_user(member, UserPatch(email="new@example.com", **revision), actor=actor),
        lambda: service.delete_user(member, UserDelete(**revision), actor=actor),
        lambda: service.iap_operation(op, retry=True),
    ):
        with pytest.raises(ManagementError) as blocked:
            action()
        assert blocked.value.code == "iap_job_unavailable"
    assert directory.get_user(member)["updated_at"] == registered["updated_at"]
    assert service.iap_operation(op)["state"] == "pending"
    assert [row["id"] for row in service.iap_operations(open_only=False)] == [op]
    assert directory.find_user_by_email("two@example.com") is None
    saved = service.update_user(member, UserPatch(name="新しい表示名", **revision), actor=actor)
    assert saved["name"] == "新しい表示名" and calls == ["run"]


@pytest.fixture
def directory():
    if not os.environ.get("FIRESTORE_EMULATOR_HOST", "").startswith("127.0.0.1:"):
        pytest.skip("requires a loopback Firestore emulator")
    db = firestore.Client(project="demo-monitor-iap-" + uuid4().hex[:9], credentials=AnonymousCredentials())
    try:
        yield UserDirectoryRepository(Settings(_env_file=None), client=db)
    finally:
        db.close()


def change(action, managed=True):
    return {"change_id": uuid4().hex, "updated_by": "admin@example.com",
            "updated_at": datetime.now(timezone.utc), "action": action, "interactive_iap": managed}


def test_changing_only_access_preserves_legacy_staff_profile(directory):
    from app.contracts.admin import UserPatch
    from app.domain.analysis_scopes import SCOPE_POLICY_VERSION
    from app.services.user_management import UserManagementService

    ref = directory._user_collection().document("legacy-admin")
    first_bound = datetime(2026, 4, 1, tzinfo=timezone.utc)
    profile = {
        "roster_id": ref.id, "user_id": "subject-1", "identity_bound_at": first_bound,
        "email": "legacy@example.com", "name": "運用担当", "role": "本部メンバー",
        "department": "管理者", "area": "本社", "area_key": "本社・虎ノ門", "workplace": "虎ノ門",
        "is_active": True, "updated_at": first_bound, "legacy_import_note": "keep this field",
    }
    ref.set(profile)
    service = UserManagementService(directory=directory, iap_wake=lambda _op, _generation: None, iap_readiness=lambda: None)
    for active, extra in [(False, {"team": "", "hire_year": None, "mr_experience": "-"}), (True, {})]:
        previous = ref.get().to_dict()
        result = service.update_user(ref.id, UserPatch(
            is_active=active, expected_scope_policy_version=SCOPE_POLICY_VERSION,
            expected_updated_at=revision_text(previous["updated_at"]), **extra,
        ), actor="admin@example.com")
        stored = ref.get().to_dict()
        assert stored["is_active"] is active and result["iapSync"]["actions"][0]["grant"] is active
        assert not {"team", "hire_year", "mr_experience"} & stored.keys()
        assert stored["identity_email_since"] == first_bound
        assert {key: stored[key] for key in profile if key not in {"updated_at", "is_active"}} == {
            key: value for key, value in profile.items() if key not in {"updated_at", "is_active"}
        }


def save(repo, email, *, before=None, managed=True, active=True, roster="r1"):
    row = {**(before or {}), "roster_id": roster, "email": email, "is_active": active,
           "name": email, "updated_at": datetime.now(timezone.utc)}
    return repo.put_user_and_change(row, change("update" if before else "create", managed),
                                    expected_updated_at=revision_text((before or {}).get("updated_at")))


def archive(repo, row):
    return repo.archive_user_and_change(row["roster_id"], change("delete"),
                                        expected_updated_at=revision_text(row["updated_at"]))


class LocalPolicy:
    def __init__(self, members=()):
        self.members = set(members)
        self.fail = set()
        self.writes = []

    def reconcile(self, email, grant, *, before_write):
        if email in self.fail:
            raise IapPolicyError("IAP の確認に失敗しました")
        if grant == (email in self.members):
            return "already_granted" if grant else "already_absent"
        before_write()
        self.writes.append((email, grant))
        if grant:
            self.members.add(email)
            return "granted"
        self.members.discard(email)
        return "revoked"


def test_import_and_profile_only_edits_never_enqueue_but_targeted_archive_does(directory):
    queue = directory.iap_queue
    old = save(directory, "employee@example.com", managed=False)
    updated = save(directory, old["email"], before=old)
    assert "iapSync" not in updated
    assert queue.operations(open_only=False) == []
    receipt = archive(directory, updated)["iapSync"]
    assert queue.drain(LocalPolicy()) == 1
    assert queue.status(receipt["id"])["actions"][0]["outcome"] == "already_absent"
    assert directory.get_user("r1")["is_deleted"]


def test_existing_grant_and_repeated_job_confirm_one_email(directory):
    policy = LocalPolicy(["employee@example.com"])
    receipt = save(directory, "employee@example.com")["iapSync"]
    queue = directory.iap_queue
    assert queue.drain(policy) == 1
    assert queue.drain(policy) == 0
    result = queue.latest([receipt["id"]])[receipt["id"]]
    assert result["state"] == "done" and result["actions"][0]["outcome"] == "already_granted"
    assert not policy.writes


def test_failed_previous_rename_with_two_newer_changes_never_leaves_old_access(directory):
    queue = directory.iap_queue
    policy = LocalPolicy()
    old = save(directory, "old@example.com")
    queue.drain(policy)
    middle = save(directory, "middle@example.com", before=old)
    policy.fail.add(old["email"])
    queue.drain(policy)
    assert queue.status(middle["iapSync"]["id"])["state"] == "failed"
    newest = save(directory, "new@example.com", before=middle)
    other = save(directory, "other@example.com", roster="r2")
    queue.drain(policy)
    assert policy.members == {old["email"], other["email"]}
    assert queue.status(middle["iapSync"]["id"])["state"] == "superseded"
    newest_id = newest["iapSync"]["id"]
    assert queue.status(newest_id)["state"] == "failed"
    policy.fail.clear()
    queue.retry(newest_id, lambda _op, _generation: None)
    queue.drain(policy)
    assert policy.members == {newest["email"], other["email"]}
    assert queue.status(newest_id)["state"] == "done"
    assert queue.operations(open_only=True) == []


def test_crashed_lease_and_late_old_receipt_cannot_restore_withdrawn_access(directory):
    queue = directory.iap_queue
    old = save(directory, "employee@example.com")
    grant = queue.ops.document(old["iapSync"]["id"])
    _item, address, token = queue._claim(grant, 0)
    archived = archive(directory, old)
    # Previous worker vanished just after the provider accepted its request.
    policy = LocalPolicy([old["email"]])
    address.update({"leaseUntil": datetime.now(timezone.utc) + timedelta(milliseconds=80)})
    assert queue.drain(policy) == 1
    queue._finish(grant, 0, address, token, "granted", None)
    queue.retry(grant.id, lambda _op, _generation: None)
    queue.drain(policy)
    assert queue.status(grant.id)["state"] == "superseded"
    assert queue.status(archived["iapSync"]["id"])["state"] == "done"
    assert not policy.members


def test_dispatch_failure_preserves_the_operation_for_another_browser(directory):
    queue = directory.iap_queue
    receipt = save(directory, "employee@example.com")["iapSync"]

    def unavailable(_op, _generation):
        raise IOError("lost trigger response")

    result = queue.dispatch(receipt, unavailable)
    assert result["state"] == "pending" and result["retryReason"] == "dispatch_unconfirmed"
    assert queue.status(receipt["id"])["retryReason"] == "dispatch_unconfirmed"
    assert [op["id"] for op in queue.operations(open_only=True)] == [receipt["id"]]
    submitted = []
    retry = lambda op, generation: submitted.append((op, generation))
    queue.retry(receipt["id"], retry)
    queue.retry(receipt["id"], retry)
    assert submitted == [(receipt["id"], 2)]
    queue.drain(LocalPolicy())
    assert queue.status(receipt["id"])["state"] == "done"


def test_roster_archive_and_intent_fail_atomically(directory, monkeypatch):
    old = save(directory, "employee@example.com", managed=False)
    def fail_after_staging(self, tx, before, after, change, *, desired=None):
        tx.set(self.addresses.document("should-never-commit"), {"bad": True})
        raise RuntimeError("abort transaction")
    monkeypatch.setattr(IapQueue, "stage", fail_after_staging)
    with pytest.raises(RuntimeError):
        archive(directory, old)
    assert not directory.get_user("r1").get("is_deleted")
    assert not list(directory.iap_queue.addresses.stream())
    assert not list(directory.iap_queue.ops.stream())


def test_disabled_sync_roster_create_email_change_and_delete_never_enqueue(directory):
    from app.contracts.admin import UserCreate, UserDelete, UserPatch
    from app.domain.analysis_scopes import SCOPE_POLICY_VERSION
    from app.services.user_management import UserManagementService

    service = UserManagementService(directory=directory)
    assert not service.metadata()["iapRosterSyncEnabled"]
    expected = {"expected_scope_policy_version": SCOPE_POLICY_VERSION}
    actor = "admin@example.com"
    create = UserCreate(name="氏名", email="old@example.com", area="首都圏A", workplace="東京",
                        role="社員MR", department="DM専任", **expected)
    created = service.create_user(create, actor=actor)
    update = UserPatch(email="new@example.com", expected_updated_at=revision_text(created["updated_at"]), **expected)
    updated = service.update_user(created["roster_id"], update, actor=actor)
    delete = UserDelete(expected_updated_at=revision_text(updated["updated_at"]), **expected)
    archived = service.delete_user(created["roster_id"], delete, actor=actor)
    assert updated["email"] == "new@example.com" and archived["is_deleted"]
    assert all(not record.get("iapSync") for record in (created, updated, archived))
    assert directory.iap_queue.operations(open_only=False) == []
    with pytest.raises(KeyError):
        service.iap_operation("a" * 32, retry=True)


def test_repeat_create_preserves_profile_rechecks_access_and_never_reactivates_archived_user(directory):
    from app.contracts.admin import UserCreate
    from app.domain.analysis_scopes import SCOPE_POLICY_VERSION
    from app.services.user_management import UserManagementService

    manager = UserManagementService(directory=directory, iap_wake=lambda _op, _generation: None, iap_readiness=lambda: None)
    original = UserCreate(name="最初の氏名", email="one@example.com", area="首都圏A",
                          workplace="東京", role="社員MR", department="DM専任",
                          expected_scope_policy_version=SCOPE_POLICY_VERSION)
    repeated = original.model_copy(update={"name": "上書き禁止"})
    first = manager.create_user(original, actor="admin@example.com")
    pending = manager.create_user(repeated, actor="admin@example.com")
    assert pending["registrationOutcome"] == "already_registered"
    assert pending["iapSync"]["id"] == first["iapSync"]["id"]
    queue = directory.iap_queue
    policy = LocalPolicy()
    queue.drain(policy)
    same = manager.create_user(repeated, actor="admin@example.com")
    assert same["registrationOutcome"] == "already_registered"
    assert same["name"] == first["name"] and same["updated_at"] == first["updated_at"]
    queue.drain(policy)
    receipt = queue.status(same["iapSync"]["id"])
    assert receipt["actions"][0]["outcome"] == "already_granted"
    assert len(directory.list_users()) == 1
    inactive = save(directory, original.email, before=same, active=False, roster=same["roster_id"])
    queue.drain(policy)
    assert manager.create_user(repeated, actor="admin@example.com")["registrationOutcome"] == "already_inactive"
    archive(directory, inactive)
    queue.drain(policy)
    removed = manager.create_user(repeated, actor="admin@example.com")
    assert removed["registrationOutcome"] == "already_archived" and not removed.get("iapSync")
    assert queue.drain(policy) == 0 and not policy.members


def test_removing_a_person_after_external_rename_preserves_another_persons_new_grant(directory):
    queue = directory.iap_queue
    policy = LocalPolicy()
    person = save(directory, "old@example.com")
    queue.drain(policy)
    # An offline import renames this *unbound* record. The old email is
    # subsequently assigned to a different employee through User Management.
    migrated = save(directory, "new@example.com", before=person, managed=False)
    successor = save(directory, "old@example.com", roster="r2")
    queue.drain(policy)
    receipt = archive(directory, migrated)["iapSync"]
    queue.drain(policy)
    assert [a["email"] for a in receipt["actions"]] == [migrated["email"]]
    assert policy.members == {successor["email"]}


def test_warm_operations_commit_recoverable_intent_without_enrolling_legacy_history(directory):
    from app.contracts.admin import UserCreate, UserPatch
    from app.domain.analysis_scopes import SCOPE_POLICY_VERSION
    from app.iap_warm_dispatch import WarmIapDispatcher
    from app.services.user_management import UserManagementService

    class WebProcessStopped(BaseException):
        pass

    class StopBeforeEnqueue(WarmIapDispatcher):
        exit_process = False

        def __call__(self, operation_id, generation):
            if self.exit_process:
                raise WebProcessStopped
            raise OSError("lost dispatcher response")

    noop = lambda *args: None
    legacy = UserManagementService(directory=directory, iap_wake=noop, iap_readiness=noop)
    dispatch = StopBeforeEnqueue(None, None, "")
    warm = UserManagementService(directory=directory, iap_wake=dispatch, iap_readiness=noop)
    actor = "admin@example.com"
    scope = {"expected_scope_policy_version": SCOPE_POLICY_VERSION}
    profile = UserCreate(name="担当者", email="legacy@example.com", area="首都圏A", workplace="東京",
                         role="社員MR", department="DM専任", **scope)
    operations = directory.iap_queue.ops

    def read(result):
        return operations.document(result["iapSync"]["id"]).get().to_dict()

    old = legacy.create_user(profile, actor=actor)
    assert "warmOutbox" not in read(old) and "warmOutboxDueAt" not in read(old)
    first = warm.create_user(profile, actor=actor)
    assert first["iapSync"]["id"] != old["iapSync"]["id"]
    assert read(first)["warmOutbox"] and read(first)["warmOutboxDueAt"] > read(first)["createdAt"]
    assert "warmOutbox" not in read(old) and read(old)["state"] == "superseded"
    assert warm.create_user(profile, actor=actor)["iapSync"]["id"] == first["iapSync"]["id"]

    member = warm.create_user(profile.model_copy(update={"email": "new@example.com"}), actor=actor)
    assert read(member)["warmOutbox"] is True
    change = UserPatch(is_active=False, expected_updated_at=revision_text(member["updated_at"]), **scope)
    stopped = warm.update_user(member["roster_id"], change, actor=actor)
    assert read(stopped)["warmOutbox"] and read(stopped)["actions"][0]["grant"] is False
    before = read(stopped)["warmOutboxDueAt"]
    warm.iap_operation(stopped["iapSync"]["id"], retry=True)
    retried = read(stopped)
    assert retried["dispatchGeneration"] == 2 and retried["warmOutboxDueAt"] >= before

    dispatch.exit_process = True
    email = "interrupted@example.com"
    with pytest.raises(WebProcessStopped):
        warm.create_user(profile.model_copy(update={"email": email}), actor=actor)
    record = directory.find_user_by_email(email)
    interrupted = operations.document(record["iap_operation"]).get().to_dict()
    assert interrupted["state"] == "pending" and interrupted.get("message") is None
    assert interrupted["warmOutbox"] and interrupted["warmOutboxDueAt"] > interrupted["createdAt"]


def test_revocation_after_hourly_rename_respects_verified_historical_ownership(directory):
    now = datetime.now(timezone.utc)
    owner = "renamed"
    ref = directory._user_collection().document(owner)
    old, new = "previous@example.com", "current@example.com"
    other = "reassigned@example.com"
    history = [
        {"email": old, "subject": "sub-1"},
        {"email": other, "subject": "sub-1"},
        {"email": "unproven@example.com", "subject": "sub-1"},
        {"email": "other-subject@example.com", "subject": "sub-2"},
    ]
    ref.set({"roster_id": owner, "email": new, "user_id": "sub-1", "is_active": True,
             "identity_email_history": history, "updated_at": now})
    for email, assigned in ((old, owner), (other, "someone-else")):
        claim = directory._claim_collection().document(directory._claim_document_id("email", email))
        claim.set({"claim_type": "email", "target_id": assigned})
    archived = directory.archive_user_and_change(
        owner, change("delete"), expected_updated_at=revision_text(now))
    assert {(a["email"], a["grant"]) for a in archived["iapSync"]["actions"]} == {(old, False), (new, False)}
