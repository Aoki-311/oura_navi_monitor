"""Run these same command/transaction scenarios against a local emulator with MONITOR_RAG_TEST_EMULATOR=1."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from google.api_core.exceptions import AlreadyExists
from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore

from app.repositories.rag_versions import VersionJournal
from app.release_scope import MONITOR_RELEASE_OWNER, service_lock_document_id
from app.domain.rag_versions import VersionConflict, digest
from app.services.rag_commands import Commands
from app.services.rag_versions import VersionService
from test_rag_versions import Cloud, LIB, REQ, row


@pytest.fixture
def journal(monkeypatch):
    if os.environ.get("MONITOR_RAG_TEST_EMULATOR") == "1":
        assert os.environ["FIRESTORE_EMULATOR_HOST"].split(":")[0] == "127.0.0.1"
        client = firestore.Client(project="demo-rag-reg-" + uuid4().hex[:12], credentials=AnonymousCredentials())
        adapter = VersionJournal(db=client)
        adapter.intake(LIB.id).set({"enabled": True})
        return adapter

    store = {}
    def ref(path):
        def create(data):
            if path in store:
                raise AlreadyExists(path)
            store[path] = deepcopy(data)
        def update(data):
            for key, value in data.items():
                if value is firestore.DELETE_FIELD:
                    store[path].pop(key, None)
                else:
                    store[path][key] = deepcopy(value)
        child = lambda key: ref(path + "/" + key)
        return SimpleNamespace(id=path.split("/")[-1], document=child, collection=child,
                               get=lambda **_: SimpleNamespace(to_dict=lambda: deepcopy(store.get(path))),
                               create=create, set=lambda data: store.__setitem__(path, deepcopy(data)), update=update,
                               delete=lambda: store.pop(path, None))
    tx = SimpleNamespace(**{name: (lambda doc, data, op=name: getattr(doc, op)(data)) for name in ("create", "set", "update")})
    tx.delete = lambda doc: doc.delete()
    monkeypatch.setattr(firestore, "transactional", lambda fn: fn)
    adapter = VersionJournal(db=SimpleNamespace(collection=ref, transaction=lambda: tx))
    adapter.intake(LIB.id).set({"enabled": True})
    return adapter


def test_release_freeze_preserves_existing_receipts_and_blocks_every_new_command(journal):
    owner = MONITOR_RELEASE_OWNER
    identity = {**owner, "targetRevision": "local-candidate", "intentPayloadSha256": "a" * 64,
                "staticContractSha256": "b" * 64}
    lock = journal.db.collection(owner["releaseLockCollection"]).document(service_lock_document_id(owner))
    service = VersionService(journal, lambda _: Cloud())
    wakes = []
    commands = Commands(journal, wake=lambda: wakes.append(True), require_ready=lambda: None)
    plan = service.preview(REQ)["id"]
    payload = {"request": REQ.model_dump(), "digest": plan}
    first = commands.enqueue("register", payload, "operator", "already-accepted")
    lock.set({**identity, "acquiredAt": datetime.now(timezone.utc)})
    assert commands.enqueue("register", payload, "operator", "already-accepted") == first
    with pytest.raises(VersionConflict, match="異なる入力"):
        commands.enqueue("register", {**payload, "digest": "0" * 64}, "operator", "already-accepted")
    for kind, body in (("register", payload), ("replace", payload), ("preview", REQ.model_dump()), ("advance", {"library": LIB.id})):
        with pytest.raises(VersionConflict, match="リリース中"):
            commands.enqueue(kind, body, "operator", "new-" + kind)
        assert commands.docs.document(digest(["operator", "new-" + kind])[:32]).get().to_dict() is None
    assert len(wakes) == 1
    commands.run(commands.docs.document(first["commandId"]), service)
    assert commands.status(first["commandId"], "operator")["result"]["stage"] == "prepared"
    for invalid in ({}, {"lockState": "retired"},
                    {**identity, "lockState": "retired", "releasedAt": datetime.now(timezone.utc),
                     "disposition": "authorized_post_recovery"}):
        lock.set(invalid)
        with pytest.raises(VersionConflict, match="リリース中"):
            commands.enqueue("preview", REQ.model_dump(), "operator", "new-preview")
    lock.set({**identity, "lockState": "retired", "releasedAt": datetime.now(timezone.utc),
              "disposition": "aborted_pre"})
    assert commands.enqueue("preview", REQ.model_dump(), "operator", "after-retired")["state"] == "queued"
    lock.delete()
    assert commands.enqueue("preview", REQ.model_dump(), "operator", "after-release")["state"] == "queued"


@pytest.mark.skipif(os.environ.get("MONITOR_RAG_TEST_EMULATOR") != "1", reason="Firestore transaction contention")
def test_actual_promotion_lock_and_material_enqueue_have_a_serial_order(journal):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from scripts.promotion_release_lock import acquire_release_lock
    owner = MONITOR_RELEASE_OWNER
    identity = {**owner, "targetRevision": "local-candidate", "intentPayloadSha256": "a" * 64,
                "staticContractSha256": "b" * 64}
    lock = journal.db.collection(owner["releaseLockCollection"]).document(service_lock_document_id(owner))
    barrier = Barrier(2)
    commands = Commands(journal, wake=lambda: None, require_ready=lambda: None)
    def compete(action):
        barrier.wait(timeout=10)
        return action()
    with ThreadPoolExecutor(max_workers=2) as pool:
        publish = pool.submit(compete, lambda: acquire_release_lock(journal.db, identity))
        submit = pool.submit(compete, lambda: commands.enqueue("preview", REQ.model_dump(), "operator", "race"))
        assert publish.result() == "acquired"
        try:
            result = submit.result()
        except VersionConflict as exc:
            assert "リリース中" in str(exc)
            assert commands.docs.document(digest(["operator", "race"])[:32]).get().to_dict() is None
        else:
            # Use Firestore commit metadata. A SERVER_TIMESTAMP transform is
            # evaluated at request time, before a contended commit may finish.
            receipt_commit = commands.docs.document(result["commandId"]).get().update_time
            assert receipt_commit <= lock.get().update_time
    with pytest.raises(VersionConflict, match="リリース中"):
        commands.enqueue("preview", REQ.model_dump(), "operator", "new-after-race")


def test_park_preserves_frozen_keys_across_other_work_and_stale_redelivery(journal):
    cloud = Cloud()
    service = VersionService(journal, lambda _: cloud)
    original = service.preview(REQ)
    original.update(runId=uuid4().hex, stage="restore_failed")
    # A pre-upgrade job has neither reservations nor a suspension marker.
    journal.create(original, "initial")

    def move(job, action, stage, revision):
        return service.advance(LIB.id, job["id"], job["runId"], "operator", action, stage, revision)

    held = move(original, "park", "restore_failed", 0)
    assert held["stage"] == "parked" and held["revision"] == 1
    cloud.docs["other-old"] = row("other-old")
    other_req = REQ.model_copy(update={"old_id": "other-old", "new_id": "other-new",
        "old_manifest": "gs://lcs_rag_source/manifests/other-old.jsonl",
        "new_manifest": "gs://lcs_rag_source/manifests/other-new.jsonl"})
    candidate = service.preview(other_req)
    for field in ("id", "original", "manifest"):
        collision = deepcopy(candidate)
        if field == "id":
            collision["new"]["row"]["id"] = collision["request"]["new_id"] = original["request"]["old_id"]
        elif field == "original":
            collision["new"]["row"]["content"]["uri"] = original["old"]["row"]["content"]["uri"]
        else:
            collision["request"]["new_manifest"] = original["request"]["old_manifest"]
        collision["id"] = digest({k: collision[k] for k in ("request", "old", "new")})
        collision["runId"] = uuid4().hex
        with pytest.raises(VersionConflict, match="保留中"):
            journal.create(collision, "collision")
        assert journal.current(LIB.id)["runId"] == original["runId"]
    other = service.register(other_req, candidate["id"], "second")
    assert other["runId"] != original["runId"]
    assert move(original, "park", "restore_failed", 0)["revision"] == 1
    with pytest.raises(VersionConflict, match="別の換版"):
        move(original, "recall", "parked", 1)
    assert journal.current(LIB.id)["runId"] == other["runId"]
    move(other, "cancel", "prepared", 0)
    resumed = move(held, "recall", "parked", 1)
    assert (resumed["stage"], resumed["revision"]) == ("restore_failed", 2)
    assert move(held, "recall", "parked", 1)["revision"] == 2
    assert move(resumed, "park", "restore_failed", 2)["revision"] == 3
    assert move(held, "recall", "parked", 1)["stage"] == "parked"
    if os.environ.get("MONITOR_RAG_TEST_EMULATOR") == "1":
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        barrier = Barrier(2)

        def compete(operation):
            barrier.wait(timeout=15)
            try:
                return operation()["runId"]
            except VersionConflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            recall = pool.submit(compete, lambda: move(held, "recall", "parked", 3))
            register = pool.submit(compete, lambda: service.register(other_req, candidate["id"], "other"))
            winners = [run for run in (recall.result(), register.result()) if run]
        assert winners == [journal.current(LIB.id)["runId"]]


def test_suspended_rollback_commands_never_adopt_a_later_revision(journal):
    cloud = Cloud()
    service = VersionService(journal, lambda _: cloud)
    job = service.preview(REQ)
    job.update(runId=uuid4().hex, stage="remove_new", revision=3)
    journal.create(job, "operator")
    # Both documents exist and removing the new one would otherwise be possible.
    cloud.docs[REQ.new_id] = job["new"]["row"]
    commands = Commands(journal, wake=lambda: None, require_ready=lambda: None)
    original = {"library": LIB.id, "runId": job["runId"], "digest": job["id"], "action": "next",
                "stage": "remove_new", "revision": 3}
    refs = []
    for state in ("queued", "running"):
        ref = commands.docs.document("old-" + state)
        ref.create({"actor": "operator", "body": original, "kind": "advance", "state": state,
                    "cursor": original, "leaseUntil": datetime.now(timezone.utc) - timedelta(minutes=1)})
        refs.append(ref)
    held = service.advance(LIB.id, job["id"], job["runId"], "operator", "park", "remove_new", 3)
    resumed = service.advance(LIB.id, job["id"], job["runId"], "operator", "recall", "parked", held["revision"])
    assert resumed["stage"] == "remove_new" and resumed["revision"] == 5
    for ref in refs:
        commands.run(ref, service)
        status = commands.status(ref.id, "operator")
        assert status["state"] == "error" and "保留・再開前" in status["detail"]
    # Fence even if a poll picked up a newer cursor between observation and claim.
    with pytest.raises(VersionConflict, match="保留・再開前"):
        service.advance(LIB.id, job["id"], job["runId"], "operator", "next", "remove_new", 5, origin_revision=3)
    assert journal.current(LIB.id)["revision"] == 5
    assert sorted(cloud.docs) == sorted((REQ.old_id, REQ.new_id))


def test_registration_redelivery_reads_its_archived_run_after_cancellation_and_new_registration(journal):
    svc = VersionService(journal, lambda _: Cloud())
    commands = Commands(journal=journal, wake=lambda: None, require_ready=lambda: None)
    actor = "local-admin"
    plan = svc.preview(REQ)["id"]
    payload = {"request": REQ.model_dump(), "digest": plan}
    refs = []
    class LostAcknowledgement(BaseException):
        pass
    def crash_after_register(*args, **kwargs):
        svc.register(*args, **kwargs)
        raise LostAcknowledgement
    for key in ("first-register-key", "second-register-key"):
        command_id = commands.enqueue("register", payload, actor, key)["commandId"]
        ref = commands.docs.document(command_id)
        with pytest.raises(LostAcknowledgement):
            commands.run(ref, SimpleNamespace(register=crash_after_register))
        refs.append(ref)
    original = journal.current(LIB.id)
    assert all(ref.get().to_dict()["registrationRunId"] == original["runId"] for ref in refs)
    svc.advance(LIB.id, plan, original["runId"], actor, "cancel", "prepared", 0)
    fresh = commands.enqueue("register", payload, actor, "fresh-register-key")
    commands.run(commands.docs.document(fresh["commandId"]), svc)
    newer = journal.current(LIB.id)
    assert newer["runId"] != original["runId"]

    for ref in refs:
        ref.update({"leaseUntil": datetime.now(timezone.utc) - timedelta(minutes=1)})
        commands.run(ref, svc)
        result = commands.status(ref.id, actor)["result"]
        assert (result["runId"], result["stage"]) == (original["runId"], "cancelled")
    assert journal.current(LIB.id)["runId"] == newer["runId"]


def test_unbound_preupgrade_running_register_cannot_reopen_a_cancelled_run(journal):
    svc = VersionService(journal, lambda _: Cloud())
    commands = Commands(journal=journal, wake=lambda: None, require_ready=lambda: None)
    actor = "local-admin"
    plan = svc.preview(REQ)["id"]
    original = svc.register(REQ, plan, actor)
    svc.advance(LIB.id, plan, original["runId"], actor, "cancel", "prepared", 0)
    ref = commands.docs.document("legacy-command")
    ref.create({"state": "running", "kind": "register", "actor": actor,
                "body": {"request": REQ.model_dump(), "digest": plan},
                "leaseUntil": datetime.now(timezone.utc) - timedelta(minutes=1)})
    commands.run(ref, svc)
    assert commands.status(ref.id, actor)["state"] == "error"
    latest = journal.current(LIB.id)
    assert (latest["runId"], latest["stage"]) == (original["runId"], "cancelled")


def test_delayed_first_execution_never_reopens_or_adopts_a_later_generation(journal):
    svc = VersionService(journal, lambda _: Cloud())
    commands = Commands(journal=journal, wake=lambda: None, require_ready=lambda: None)
    actor = "local-admin"
    plan = svc.preview(REQ)["id"]
    payload = {"request": REQ.model_dump(), "digest": plan}

    def enqueue(key):
        return commands.docs.document(commands.enqueue("register", payload, actor, key)["commandId"])
    leader = enqueue("leader")
    before = enqueue("pending-without-run")
    superseded = enqueue("pending-through-two-runs")
    commands.run(leader, svc)
    original = journal.current(LIB.id)["runId"]
    during = enqueue("already-active")
    svc.advance(LIB.id, plan, original, actor, "cancel", "prepared", 0)

    commands.run(before, svc)
    assert commands.status(before.id, actor)["result"]["stage"] == "cancelled"
    assert commands.status(before.id, actor)["result"]["runId"] == original
    fresh = enqueue("explicit-after-cancel")
    commands.run(fresh, svc)
    newer = journal.current(LIB.id)["runId"]
    assert newer != original
    commands.run(during, svc)
    assert commands.status(during.id, actor)["result"]["runId"] == original
    commands.run(superseded, svc)
    assert commands.status(superseded.id, actor)["state"] == "error"
    assert journal.current(LIB.id)["runId"] == newer

def test_confirm_once_persists_failure_and_retries_only_import(journal):
    cloud = Cloud()
    cloud.result = "failed"
    service = VersionService(journal, lambda _: cloud)
    commands = Commands(journal, wake=lambda: None, require_ready=lambda: None)
    plan = service.preview(REQ)["id"]
    body = {"request": REQ.model_dump(), "digest": plan}
    def run(kind, payload, key):
        command_id = commands.enqueue(kind, payload, "operator", key)["commandId"]
        commands.run(commands.docs.document(command_id), service)
        return commands.status(command_id, "operator")["result"]

    failed = run("replace", body, "first-confirmation")
    assert failed["stage"] == "import_failed"
    assert failed["filenames"] == {"old": "old.pdf", "new": "new.pdf"}
    assert journal.current(LIB.id)["diagnostic"] == {"category": "review"}
    assert cloud.deleted == ["old"] and cloud.submitted == ["new"]
    assert run("replace", body, "first-confirmation") == failed

    cloud.result = "done"
    action = {"library": LIB.id, "digest": plan, "runId": failed["runId"], "action": "continue",
              "stage": failed["stage"], "revision": failed["revision"]}
    done = run("advance", action, "retry-confirmation")
    assert done["stage"] == "completed" and done["runId"] == failed["runId"]
    assert cloud.deleted == ["old"] and cloud.submitted == ["new", "new"]
    assert set(cloud.docs) == {"new"}
    assert run("advance", action, "retry-confirmation") == done


def test_uninterrupted_confirmation_and_worker_reclaim_share_one_run(journal, monkeypatch):
    from app.services import rag_commands
    cloud = Cloud()
    service = VersionService(journal, lambda _: cloud)
    commands = Commands(journal, wake=lambda: None, require_ready=lambda: None)
    payload = {"request": REQ.model_dump(), "digest": service.preview(REQ)["id"]}
    receipt = commands.enqueue("replace", payload, "operator", "confirm")
    ref = commands.docs.document(receipt["commandId"])
    monkeypatch.setattr(rag_commands, "DRIVE_SECONDS", 0)
    commands.run(ref, service)
    assert ref.get().to_dict()["cursor"]["stage"] == "deleting"
    assert journal.current(LIB.id)["validatedPlan"] == payload["digest"] and cloud.deleted == []
    commands.run(ref, service)
    assert cloud.deleted == ["old"] and ref.get().to_dict()["cursor"]["stage"] == "deleted"

    # Simulate termination after registering the next revision and before finishing
    # its command. The original receipt can be reclaimed without the browser.
    ref.update({"state": "running", "leaseUntil": datetime.now(timezone.utc) - timedelta(minutes=1)})
    monkeypatch.setattr(rag_commands, "DRIVE_SECONDS", 120)
    commands.run(ref, service)
    assert commands.status(ref.id, "operator")["result"]["stage"] == "completed"
    assert cloud.deleted == ["old"] and cloud.submitted == ["new"]
