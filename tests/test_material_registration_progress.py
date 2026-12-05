from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Event
from uuid import uuid4

import pytest
from requests import ConnectionError
from requests import HTTPError, Response

from app.repositories.material_catalog import InventoryUnavailable
from app.repositories.rag_versions import VertexLibrary
from app.services.material_dispatch import DispatchSuperseded
from app.services.material_registrations import MaterialRegistrations
from test_material_existing_registration_work import OriginalsCloud
from test_material_registrations import ACTOR, LIB, scenario


def working_registration(kind, *, before_submit=False):
    if kind == "existing":
        cloud, batch, clock = OriginalsCloud(LIB), str(uuid4()), [2_000_000_000.]
        app = MaterialRegistrations(nullcontext, lambda *_: cloud, lambda: clock[0])
        app.confirm_existing(LIB, ACTOR, batch, [cloud.source("sample.pdf")])
    else:
        app, cloud, batch, ids, clock = scenario(("sample.pdf",))
        app.confirm(LIB, ACTOR, batch, ids)
    args = (LIB, ACTOR, batch)
    saved, _ = app.reserve_dispatch(*args, "received")
    worker = (saved["dispatch"]["token"], "execution-1")
    app.worker_dispatch(*args, *worker)
    job = MaterialRegistrations(nullcontext, lambda *_: cloud, lambda: clock[0], for_job=True)
    with app.context(*args) as ctx:
        path = ctx.path
    for _ in range(5):
        job.advance(*args, worker=worker)
        record, _ = cloud.storage.receipt(path)
        stage = record.get("phase") or next(iter(record["entries"].values()))["status"]
        if before_submit and stage in {"prepared", "submit"}:
            return job, cloud, args, worker, path, clock
        if getattr(cloud, "ops", None) or getattr(cloud, "imports", None):
            return job, cloud, args, worker, path, clock
    pytest.fail("Vertex import was not submitted")


@pytest.mark.parametrize("kind", ["existing", "upload"])
@pytest.mark.parametrize("legacy_error", [False, True])
def test_incomplete_search_is_recoverable_without_reimport(monkeypatch, kind, legacy_error):
    job, cloud, args, worker, path, clock = working_registration(kind)
    index = VertexLibrary(LIB)
    response = {"results": [{"document": {}}]}
    monkeypatch.setattr(index, "_api", lambda *args, **kwargs: response)
    monkeypatch.setattr(cloud, "searchable", index.searchable)
    if kind == "existing":
        row = cloud.ops["op-0"]
    else:
        cloud.op_state = "done"
        row, = cloud.rows.values()
    cloud.docs[row["id"]] = row
    assert job.advance(*args, worker=worker)["state"] == "verifying"
    assert job.advance(*args, worker=worker)["state"] == "verifying"
    clock[0] += 901
    failed = job.advance(*args, worker=worker)
    assert failed["state"] == "failed" and failed["retryable"] and failed["recoveryAction"] == "verify"
    if legacy_error:
        journal, version = cloud.storage.receipt(path)
        entry, = journal["entries"].values()
        old = "検索結果の文書 ID が不明または矛盾しています"
        if kind == "existing":
            entry.update(retryable=False, error=old)
        else:
            journal.update(retryable=False, error=old)
            entry.update(status="conflict", error=old)
        assert cloud.storage.save_receipt(path, journal, version, {})
        recovered = job.get(*args)
        assert recovered["retryable"] and recovered["recoveryAction"] == "verify"
    response.update(results=[{"chunk": {"name": LIB.resource + "/branches/0/documents/" + row["id"] + "/chunks/1"}}])
    _, reopened = job.retry_once(*args)
    assert reopened
    assert job.advance(*args)["state"] == "completed"
    assert len(cloud.ops if kind == "existing" else cloud.imports) == 1


def test_mixed_batch_rechecks_only_failed_search_without_importing_again(monkeypatch):
    clock = [2_000_000_000.]
    cloud = OriginalsCloud(LIB)
    service = MaterialRegistrations(nullcontext, lambda *_: cloud, lambda: clock[0])
    args = LIB, ACTOR, str(uuid4())
    service.confirm_existing(*args, [cloud.source("first.pdf"), cloud.source("second.pdf")])
    index = VertexLibrary(LIB)
    bad = {"second.pdf"}

    def search(method, path, *, json):
        title = json["query"]
        if title in bad:
            return {"results": [{"document": {}}]}
        row = next(r for r in cloud.docs.values() if r["structData"]["title"] == title)
        return {"results": [{"chunk": {"name": LIB.resource + "/branches/0/documents/" + row["id"] + "/chunks/1"}}]}

    monkeypatch.setattr(index, "_api", search)
    monkeypatch.setattr(cloud, "searchable", index.searchable)
    for _ in range(15):
        receipt = service.advance(*args)
        if {f["status"] for f in receipt["files"]} == {"verified", "verifying"}:
            break
    assert len(cloud.ops) == 2
    clock[0] += 901
    receipt = service.advance(*args)
    assert receipt["state"] == "failed" and receipt["recoveryAction"] == "verify"
    assert [(f["path"].split("/")[-1], f["status"]) for f in receipt["files"]] == [
        ("first.pdf", "verified"), ("second.pdf", "failed")]
    bad.clear()
    receipt, changed = service.retry_once(*args)
    assert changed and [f["status"] for f in receipt["files"]] == ["verified", "verifying"]
    assert service.advance(*args)["state"] == "completed" and len(cloud.ops) == 2


def test_deep_search_yields_to_peer_and_recovers_expired_page_on_original_receipt(monkeypatch):
    cloud = OriginalsCloud(LIB)
    service = MaterialRegistrations(nullcontext, lambda *_: cloud)
    args = LIB, ACTOR, str(uuid4())
    service.confirm_existing(*args, [cloud.source("deep.pdf"), cloud.source("short.pdf")])
    calls, index = [], VertexLibrary(LIB)
    expired = []

    def search(method, path, *, json):
        title, page = json["query"], json.get("pageToken", "0")
        calls.append((title, page))
        if title == "deep.pdf" and page == "3" and not expired:
            expired.append(page)
            response = Response()
            response.status_code = 400
            raise HTTPError(response=response)
        if title == "deep.pdf" and int(page) < 7:
            return {"nextPageToken": str(int(page) + 1)}
        row = next(row for row in cloud.docs.values() if row["structData"]["title"] == title)
        return {"results": [{"chunk": {"name": LIB.resource + "/branches/0/documents/" + row["id"] + "/chunks/1"}}]}

    monkeypatch.setattr(index, "_api", search)
    monkeypatch.setattr(cloud, "searchable", index.searchable)
    for _ in range(30):
        result = service.advance(*args)
        if result["state"] == "completed":
            break
    assert result["state"] == "completed"
    assert calls.index(("short.pdf", "0")) < calls.index(("deep.pdf", "7"))
    pages = [p for t, p in calls if t == "deep.pdf"]
    # Initial stale continuation restarts once. Verification then resumes on
    # page 3 and page 6, and performs a fresh read of hit page 7 at completion.
    assert pages == ["0","1","2","3","0","1","2","3","4","5","6","7","7"]
    assert len(cloud.ops) == 2


@pytest.mark.parametrize("kind", ["existing", "upload"])
@pytest.mark.parametrize("failure", ["conflict", "before_commit", "after_commit"])
def test_progress_retry_preserves_lease_ownership_and_the_single_import(monkeypatch, kind, failure):
    job, cloud, args, worker, path, _ = working_registration(kind)
    if kind == "upload":
        cloud.op_state = "done"
    storage = cloud.storage
    write = storage.save_receipt
    faults = []

    def fail_once(key, value, version, summary):
        if key != path or "lease" in value or faults:
            return write(key, value, version, summary)
        faults.append(failure)
        if failure == "conflict":
            heartbeat, version = storage.receipt(path)
            heartbeat["dispatch"]["updated"] += 1
            assert write(path, heartbeat, version, summary)
            return False
        if failure == "after_commit":
            assert write(key, value, version, summary)
        raise ConnectionError("dropped progress write response")

    monkeypatch.setattr(storage, "save_receipt", fail_once)
    response = job.advance(*args, worker=worker)
    assert faults == [failure] and response["state"] == "verifying"
    record, _ = storage.receipt(path)
    assert "lease" not in record
    assert len(cloud.ops if kind == "existing" else cloud.imports) == 1


@pytest.mark.parametrize("kind", ["existing", "upload"])
def test_only_same_serial_worker_recovers_a_persistently_failed_progress_save(monkeypatch, kind):
    job, cloud, args, worker, path, clock = working_registration(kind)
    monkeypatch.setattr("app.services.material_import_holds.sleep", lambda _: None)
    if kind == "upload":
        cloud.op_state = "done"
    write = cloud.storage.save_receipt

    def unavailable(key, value, version, summary):
        if key == path and "lease" not in value:
            raise ConnectionError("save temporarily unavailable")
        return write(key, value, version, summary)

    monkeypatch.setattr(cloud.storage, "save_receipt", unavailable)
    with pytest.raises(InventoryUnavailable):
        job.advance(*args, worker=worker)
    stranded, generation = cloud.storage.receipt(path)
    assert stranded["leaseUntil"] > clock[0] and stranded["lease"]
    monkeypatch.setattr(cloud.storage, "save_receipt", write)
    other = MaterialRegistrations(nullcontext, lambda *_: cloud, lambda: clock[0], for_job=True)
    assert other.advance(*args, worker=worker)["state"] == "importing"
    assert cloud.storage.receipt(path)[1] == generation
    with pytest.raises(DispatchSuperseded):
        job.advance(*args, worker=(worker[0], "another-execution"))
    assert job.advance(*args, worker=worker)["state"] == "verifying"
    assert "lease" not in cloud.storage.receipt(path)[0]
    assert len(cloud.ops if kind == "existing" else cloud.imports) == 1


def test_parallel_call_cannot_enter_a_step_held_by_same_job(monkeypatch):
    job, cloud, args, worker, _, _ = working_registration("existing")
    first_poll, second_call, allow_poll = Event(), Event(), Event()
    original = cloud.operation
    calls = []

    def poll(name):
        calls.append(name)
        first_poll.set()
        assert allow_poll.wait(5)
        return original(name)

    def advance_again():
        second_call.set()
        return job.advance(*args, worker=worker)

    monkeypatch.setattr(cloud, "operation", poll)
    with ThreadPoolExecutor(2) as executor:
        first = executor.submit(job.advance, *args, worker=worker)
        assert first_poll.wait(5)
        second = executor.submit(advance_again)
        assert second_call.wait(5)
        allow_poll.set()
        assert first.result()["state"] == second.result()["state"] == "verifying"
    assert calls == ["op-0"] and len(cloud.ops) == 1


@pytest.mark.parametrize("kind", ["existing", "upload"])
def test_lost_progress_after_vertex_accepts_recovers_original_attempt_only(monkeypatch, kind):
    job, cloud, args, worker, path, _ = working_registration(kind, before_submit=True)
    monkeypatch.setattr("app.services.material_import_holds.sleep", lambda _: None)
    write = cloud.storage.save_receipt

    def lose_operation_write(key, value, version, summary):
        if key == path and "lease" not in value and summary["state"] == "importing":
            return False
        return write(key, value, version, summary)

    monkeypatch.setattr(cloud.storage, "save_receipt", lose_operation_write)
    with pytest.raises(InventoryUnavailable):
        job.advance(*args, worker=worker)
    record, _ = cloud.storage.receipt(path)
    entry = record if kind == "upload" else next(iter(record["entries"].values()))
    assert (entry.get("phase") or entry["status"]) == "submitting" and entry["attemptToken"]
    monkeypatch.setattr(cloud.storage, "save_receipt", write)
    if kind == "upload":
        cloud.ack_state = "succeeded"
        cloud.docs.update(cloud.rows)
        cloud.search_hits.update(cloud.rows)
    else:
        row = cloud.ops["op-0"]
        cloud.docs[row["id"]] = row
        cloud.search_hits.add(row["structData"]["title"])
    for _ in range(4):
        result = job.advance(*args, worker=worker)
        if result["state"] == "completed":
            break
    assert result["state"] == "completed" and not cloud.storage.holds
    assert len(cloud.ops if kind == "existing" else cloud.imports) == 1
