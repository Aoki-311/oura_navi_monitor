from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from time import monotonic
from uuid import uuid4

from fastapi.testclient import TestClient
from google.api_core.exceptions import ServiceUnavailable
import pytest

from app import iap_worker_service as worker
from app.iap_warm_contract import QUEUE_NAME, WORKER_NAME
from app.domain.management_errors import revision_text
from app.repositories.iap_policy import IapPolicyUnavailable
from app.repositories.iap_queue import OUTBOX_BATCH_SIZE, OUTBOX_DELAY, TRANSIENT_ATTEMPTS
from test_iap_queue import LocalPolicy, archive, change, directory, save


def test_targeted_delivery_is_idempotent_and_does_not_claim_another_receipt(directory):
    queue = directory.iap_queue
    policy = LocalPolicy()
    user = save(directory, "one@example.com")
    receipt = user["iapSync"]["id"]
    other = save(directory, "two@example.com", roster="second")["iapSync"]["id"]
    assert queue.process_operation(receipt, policy)
    assert queue.process_operation(receipt, policy)
    assert queue.process_operation(uuid4().hex, policy)
    assert queue.status(other)["state"] == "pending"
    assert policy.members == {user["email"]} and len(policy.writes) == 1
    latest = archive(directory, user)["iapSync"]["id"]
    assert queue.process_operation(latest, policy)
    assert queue.process_operation(receipt, policy)
    assert not policy.members
    assert queue.status(other)["state"] == "pending"


def test_orphaned_and_duplicate_deliveries_recover_by_reading_the_actual_policy(directory):
    queue = directory.iap_queue
    user = save(directory, "one@example.com")
    op = user["iapSync"]["id"]
    ref = queue.ops.document(op)
    _item, address, old_token = queue._claim(ref, 0)
    # A worker died after writing IAM but before its completion transaction.
    policy = LocalPolicy([user["email"]])
    assert not queue.process_operation(op, policy)
    assert queue.status(op)["state"] == "running"
    address.update({"leaseUntil": datetime.now(timezone.utc)})
    assert queue.process_operation(op, policy)
    queue._finish(ref, 0, address, old_token, None, "late worker")
    assert queue.status(op)["actions"][0]["outcome"] == "already_granted"
    assert not policy.writes


def test_provider_retry_exhaustion_is_visible_and_operator_can_recover(directory):
    queue = directory.iap_queue
    op = save(directory, "one@example.com")["iapSync"]["id"]

    class Unavailable:
        def reconcile(self, *args, **kwargs):
            raise IapPolicyUnavailable("一時的に確認できません")

    for _ in range(TRANSIENT_ATTEMPTS - 1):
        assert not queue.process_operation(op, Unavailable())
        assert queue.status(op)["state"] == "pending"
    assert queue.process_operation(op, Unavailable())
    assert queue.status(op)["state"] == "failed"
    queue.retry(op, lambda _op, _generation: None)
    assert queue.process_operation(op, LocalPolicy())
    assert queue.status(op)["state"] == "done"


def test_runtime_checks_exact_service_project_region_and_account_before_health(monkeypatch):
    from app.iap_job_contract import JOB_ACCOUNT, PROJECT, PROJECT_NUMBER, REGION
    monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
    monkeypatch.setenv("K_SERVICE", WORKER_NAME)
    values = {"project/project-id": PROJECT, "instance/region": f"projects/{PROJECT_NUMBER}/regions/{REGION}",
              "instance/service-accounts/default/email": JOB_ACCOUNT}
    for field in values:
        monkeypatch.setattr(worker, "_metadata_value", lambda name: "wrong" if name == field else values[name])
        with pytest.raises(RuntimeError, match="identity"):
            with worker.production_processor():
                pytest.fail("wrong runtime admitted")
    monkeypatch.setenv("K_SERVICE", "oura-navi-monitor")
    with pytest.raises(RuntimeError, match="identity"):
        with worker.production_processor():
            pytest.fail("web application admitted as worker")


def test_http_delivery_guards_and_retry_responses(monkeypatch):
    op = uuid4().hex
    calls = []
    outcomes = iter([False, ServiceUnavailable("unavailable"), True])

    @contextmanager
    def processor():
        def process(operation_id):
            calls.append(operation_id)
            result = next(outcomes)
            if isinstance(result, Exception):
                raise result
            return result
        yield process, lambda: pytest.fail("unexpected maintenance")

    monkeypatch.setattr(worker, "production_processor", processor)
    path = "/tasks/iap/" + op
    headers = {"X-CloudTasks-QueueName": QUEUE_NAME, "X-CloudTasks-TaskName": "iap-" + op + "-1"}
    with TestClient(worker.app) as http:
        assert http.get("/healthz").status_code == 200
        assert http.get("/dashboard").status_code == 404
        assert http.post(path).status_code == 403
        assert http.post(path, headers={**headers, "X-CloudTasks-TaskName": "iap-" + uuid4().hex + "-1"}).status_code == 400
        assert http.post(path + "?grant=true", headers=headers).status_code == 400
        assert http.post(path, headers=headers, json={"email": "other@example.com"}).status_code == 400
        assert calls == []
        assert [http.post(path, headers=headers).status_code for _ in range(3)] == [503, 503, 204]
        assert calls == [op, op, op]


def test_scheduler_recovers_lost_postcommit_revocation_without_browser_or_duplicate_write(directory, monkeypatch):
    queue = directory.iap_queue
    policy = LocalPolicy()
    user = save(directory, "one@example.com")
    assert queue.process_operation(user["iapSync"]["id"], policy)
    other = save(directory, "unrelated@example.com", roster="other")["iapSync"]["id"]
    policy.writes.clear()
    # Commit the actual roster archive and receipt, then omit dispatch as if the
    # web process terminated immediately after this Firestore transaction.
    removed = directory.archive_user_and_change(user["roster_id"], {**change("delete"), "warm_iap_outbox": True},
                                                expected_updated_at=revision_text(user["updated_at"]))
    receipt = queue.ops.document(removed["iapSync"]["id"])
    stored = receipt.get().to_dict()
    assert stored["warmOutbox"] is True and stored["warmOutboxDueAt"] == stored["updatedAt"] + OUTBOX_DELAY
    assert directory.get_user(user["roster_id"])["is_deleted"] is True
    assert policy.members == {user["email"]}
    assert queue.recover_stale(policy)["scanned"] == 0
    previous = datetime.now(timezone.utc) - OUTBOX_DELAY - timedelta(seconds=10)
    receipt.update({"updatedAt": previous, "warmOutboxDueAt": previous + OUTBOX_DELAY})

    @contextmanager
    def processor():
        yield lambda op: queue.process_operation(op, policy), lambda: queue.recover_stale(policy)

    monkeypatch.setattr(worker, "production_processor", processor)
    path = "/maintenance/iap-outbox"
    headers = {"X-CloudScheduler": "true", "X-CloudScheduler-JobName": worker.OUTBOX_JOB}
    with TestClient(worker.app) as http:
        assert http.get(path).status_code == 405
        assert http.post(path).status_code == 403
        assert http.post(path, headers={**headers, "X-CloudScheduler-JobName": "other"}).status_code == 403
        assert http.post(path, headers=headers, json={"email": user["email"]}).status_code == 400
        assert http.post(path + "?op=other", headers=headers).status_code == 400
        assert not policy.writes
        assert http.post(path, headers=headers).json() == {
            "scanned": 1, "terminal": 1, "pending": 0, "errors": 0, "skipped": 0}
        assert http.post(path, headers=headers).json()["scanned"] == 0
    assert policy.writes == [(user["email"], False)] and not policy.members
    assert queue.process_operation(receipt.id, policy) and len(policy.writes) == 1
    assert "warmOutboxDueAt" not in receipt.get().to_dict()
    assert queue.status(other)["state"] == "pending"


def test_outbox_reservation_is_bounded_rotates_poison_and_skips_finished_legacy_writes(directory):
    queue = directory.iap_queue
    previous = datetime.now(timezone.utc) - timedelta(minutes=10)
    # A deliberately malformed old receipt cannot monopolize this sparse index.
    for offset in range(OUTBOX_BATCH_SIZE + 1):
        now = previous + timedelta(seconds=offset)
        queue.ops.document(uuid4().hex).set({"warmOutbox": True, "warmOutboxDueAt": now, "updatedAt": "bad",
                                            "state": "pending", "actions": []})
    completed = queue.ops.document(uuid4().hex)
    completed.set({"warmOutbox": True, "warmOutboxDueAt": previous + timedelta(minutes=1),
                   "state": "done", "actions": []})
    policy = LocalPolicy()
    assert queue.recover_stale(policy, deadline=monotonic())["scanned"] == 0
    first = queue.recover_stale(policy)
    assert first["scanned"] == first["errors"] == OUTBOX_BATCH_SIZE
    second = queue.recover_stale(policy)
    assert second["scanned"] == 2 and second["errors"] == 1 and second["skipped"] == 1
    assert "warmOutboxDueAt" not in completed.get().to_dict()
    assert not policy.writes
