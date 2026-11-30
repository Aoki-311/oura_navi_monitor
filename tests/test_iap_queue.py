from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore
import pytest

from app.domain.management_errors import revision_text
from app.repositories.iap_policy import IapPolicyError
from app.repositories.iap_queue import IapQueue, transitions
from app.repositories.user_directory import UserDirectoryRepository
from app.settings import Settings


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

    service = UserManagementService(directory=directory, iap_wake=lambda: calls.append("run"), iap_readiness=check_ready)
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
    queue.retry(newest_id, lambda: None)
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
    queue.retry(grant.id, lambda: None)
    queue.drain(policy)
    assert queue.status(grant.id)["state"] == "superseded"
    assert queue.status(archived["iapSync"]["id"])["state"] == "done"
    assert not policy.members


def test_dispatch_failure_preserves_the_operation_for_another_browser(directory):
    queue = directory.iap_queue
    receipt = save(directory, "employee@example.com")["iapSync"]

    def unavailable():
        raise IOError("lost trigger response")

    result = queue.dispatch(receipt, unavailable)
    assert result["state"] == "pending" and result["message"]
    assert [op["id"] for op in queue.operations(open_only=True)] == [receipt["id"]]
    queue.retry(receipt["id"], lambda: None)
    queue.drain(LocalPolicy())
    assert queue.status(receipt["id"])["state"] == "done"


def test_roster_archive_and_intent_fail_atomically(directory, monkeypatch):
    old = save(directory, "employee@example.com", managed=False)
    def fail_after_staging(self, tx, before, after, change):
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

    manager = UserManagementService(directory=directory, iap_wake=lambda: None, iap_readiness=lambda: None)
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
