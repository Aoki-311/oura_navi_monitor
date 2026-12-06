from contextlib import nullcontext
from hashlib import sha256
from uuid import uuid4

import pytest

from app.domain.rag_diagnostics import parse_failure_guidance
from app.repositories.material_registration import DocumentParseFailure, RegistrationIndex
from app.services.material_registrations import INDEX_WAIT, MaterialRegistrations
from test_material_existing_registration_work import OriginalsCloud, run, terminal
from test_material_registrations import ACTOR, LIB, legacy_consent, scenario


PDF_ERROR = parse_failure_guidance("application/pdf")
PARSE_SAMPLE = {"code": 3, "message": "Document parsing stage failure: Failed to parse the PDF file: FILE_READ_ERROR."}


def accept(method):
    if method == "original":
        cloud = OriginalsCloud(LIB)
        clock = [1_700_000_000.]
        service = MaterialRegistrations(nullcontext, lambda *_: cloud, lambda: clock[0])
        batch = str(uuid4())
        receipt, _ = service.confirm_existing(LIB, ACTOR, batch, [cloud.source("check.pdf")])
        keys = [f["fileId"] for f in receipt["files"]]
    else:
        service, cloud, batch, keys, clock = scenario(("check.pdf",))
        service.confirm(LIB, ACTOR, batch, keys)
    run(service, LIB, ACTOR, batch, lambda _: bool(cloud.ops if method == "original" else cloud.imports))
    return service, cloud, batch, keys, clock


@pytest.mark.parametrize("method", ["upload", "original"])
def test_parse_error_without_document_stops_immediately_and_reopen_cannot_resubmit(monkeypatch, method):
    service, cloud, batch, _, _ = accept(method)
    monkeypatch.setattr(cloud, "operation", lambda _:("failed", {"parseFailure": True, "failureCount": 1}))
    failed = service.advance(LIB, ACTOR, batch)
    assert failed["state"] == "failed" and failed["retryable"] is False
    assert failed["files"][0]["status"] == "failed" and failed["files"][0]["error"] == PDF_ERROR
    assert failed["files"][0]["retryable"] is False
    markers = [value for key, (value, _) in cloud.storage.receipts.items() if "/parse-failures/" in key]
    assert len(markers) == 1 and markers[0]["documentId"].startswith("v-")
    assert service.retry_once(LIB, ACTOR, batch) == (failed, False)
    assert not cloud.storage.holds


@pytest.mark.parametrize("method", ["upload", "original"])
def test_preupgrade_timeout_is_reconciled_on_reopen_before_offering_retry(monkeypatch, method):
    service, cloud, batch, keys, clock = accept(method)
    cloud.op_state = "done"
    run(service, LIB, ACTOR, batch, lambda r:r["state"] == "verifying")
    clock[0] += INDEX_WAIT + 1
    failed = service.advance(LIB, ACTOR, batch)
    assert failed["state"] == "failed" and failed["retryable"]
    # Read the persisted pre-upgrade timeout with new evidence from the exact document.
    def observed_failure(row, **_):
        raise DocumentParseFailure(PDF_ERROR)
    monkeypatch.setattr(cloud, "current_document", observed_failure)
    fresh = service.get(LIB, ACTOR, batch)
    assert fresh["state"] == "failed" and not fresh["retryable"] and fresh["files"][0]["error"] == PDF_ERROR
    unchanged, accepted = service.retry_once(LIB, ACTOR, batch)
    assert not accepted and unchanged == fresh
    assert not fresh.get("observationOnly")  # Reconciliation has already persisted the confirmed failure.
    if method == "original":
        duplicate = service.confirm_existing(LIB, ACTOR, batch, [{"path": LIB.folder + "/check.pdf", "generation": "12"}])
    else:
        duplicate = service.accept_once(LIB, ACTOR, batch, keys)
    assert duplicate == (fresh, False)
    assert len(cloud.ops if method == "original" else cloud.imports) == 1


@pytest.mark.parametrize("method", ["upload", "original"])
def test_retry_observes_changed_manifest_even_when_stored_timeout_allowed_a_retry(method):
    service, cloud, batch, _, clock = accept(method)
    cloud.op_state = "done"
    run(service, LIB, ACTOR, batch, lambda view: view["state"] == "verifying")
    clock[0] += INDEX_WAIT + 1
    assert service.advance(LIB, ACTOR, batch)["retryable"]
    manifest, = [p for p in cloud.storage.generations if p.endswith("/manifest.jsonl")]
    cloud.storage.generations[manifest] = "987654"
    reopened = service.get(LIB, ACTOR, batch)
    assert reopened["observationOnly"] and not reopened["retryable"]
    assert reopened["files"][0]["reasonCode"] == "identity_conflict"
    assert service.retry_once(LIB, ACTOR, batch) == (reopened, False)
    assert len(cloud.ops if method == "original" else cloud.imports) == 1


def test_legacy_mixed_import_uses_only_the_attributed_manifest_line(monkeypatch):
    service, cloud, batch, ids, _ = scenario(("good.pdf", "encrypted.pdf"))
    legacy_consent(service, batch, ids)
    run(service, LIB, ACTOR, batch, lambda _:bool(cloud.imports))
    uri, = cloud.imports
    sample = {**PARSE_SAMPLE, "details":[{"@type":"type.googleapis.com/google.rpc.ResourceInfo", "resourceName":uri + ":2"}]}
    vertex = RegistrationIndex(LIB)
    monkeypatch.setattr(vertex, "_api", lambda *_:{"done":True, "metadata":{"failureCount":"1"}, "response":{"errorSamples":[sample]}})
    phase, diagnostic = vertex.operation(LIB.resource + "/branches/0/operations/import-1")
    assert diagnostic["parseFailureLines"] == [[sha256(uri.encode()).hexdigest(), 2]]
    assert uri not in str(diagnostic) and PARSE_SAMPLE["message"] not in str(diagnostic)
    monkeypatch.setattr(cloud, "operation", lambda _: (phase, diagnostic))
    good = next(row for row in cloud.rows.values() if row["structData"]["title"] == "good.pdf")
    cloud.docs[good["id"]] = good
    cloud.search_hits.add(good["id"])
    result = run(service, LIB, ACTOR, batch, terminal)
    assert [f["status"] for f in result["files"]] == ["verified", "failed"]
    assert result["files"][1]["error"] == PDF_ERROR and not result["retryable"]
    assert len(cloud.imports) == 1


@pytest.mark.parametrize("method", ["upload", "original"])
@pytest.mark.parametrize("keep_operation", [True, False])
def test_preupgrade_timeout_with_missing_document_uses_bound_operation_receipt(monkeypatch, method, keep_operation):
    service, cloud, batch, _, clock = accept(method)
    cloud.op_state = "done"
    with service.context(LIB, ACTOR, batch) as ctx:
        inflight, _ = ctx.read()
        operation = (inflight.get("operation") or next(iter(inflight["entries"].values()))["operation"])
    run(service, LIB, ACTOR, batch, lambda r:r["state"] == "verifying")
    cloud.docs.clear()
    clock[0] += INDEX_WAIT + 1
    assert service.advance(LIB, ACTOR, batch)["retryable"]
    with service.context(LIB, ACTOR, batch) as ctx:
        old, generation = ctx.read()
        section = next(iter(old["entries"].values())) if method == "original" else old
        assert section["attemptToken"]
        if keep_operation:
            section["operation"] = operation
        else:
            section.pop("operation", None)
        assert ctx.write(old, generation)
    diagnostic = {"parseFailure":True, "failureCount":1}
    monkeypatch.setattr(cloud, "operation", lambda _:("failed", diagnostic))
    def read_only_receipt(uri, token, *, read_only):
        assert read_only and token == section["attemptToken"] and uri.endswith("/manifest.jsonl")
        return "failed", diagnostic
    monkeypatch.setattr(cloud, "submission_result", read_only_receipt)
    result = service.get(LIB, ACTOR, batch)
    assert result["files"][0]["error"] == PDF_ERROR and not result["files"][0]["retryable"]
    assert not service.retry_once(LIB, ACTOR, batch)[1]


@pytest.mark.parametrize("method", ["upload", "original"])
def test_preupgrade_active_wait_reports_known_parse_failure_on_open(monkeypatch, method):
    service, cloud, batch, _, _ = accept(method)
    cloud.op_state = "done"
    run(service, LIB, ACTOR, batch, lambda r:r["state"] == "verifying")
    with service.context(LIB, ACTOR, batch) as ctx:
        old, generation = ctx.read()
        old.pop("parseDiagnostics")
        assert ctx.write(old, generation)
    def observed_failure(row, **_):
        raise DocumentParseFailure(PDF_ERROR)
    monkeypatch.setattr(cloud, "current_document", observed_failure)
    receipt = service.get(LIB, ACTOR, batch)
    assert receipt["state"] == "failed" and not receipt["retryable"]
    assert receipt["files"][0]["error"] == PDF_ERROR


@pytest.mark.parametrize("method", ["upload", "original"])
@pytest.mark.parametrize("document_visible", [False, True])
def test_lost_ack_finds_terminal_parse_error_before_search_timeout_and_releases_holds(monkeypatch, method, document_visible):
    service, cloud, batch, _, clock = accept(method)
    with service.context(LIB, ACTOR, batch) as ctx:
        record, gen = ctx.read()
        if method == "upload":
            record.update(phase="verifying", unknown=True, observeSince=clock[0])
            evidence = record
        else:
            evidence = next(iter(record["entries"].values()))
            evidence.update(status="verifying", uncertain=True, since=clock[0])
        evidence.pop("operation")
        assert evidence["holdingSources"] and ctx.write(record, gen)
    if document_visible:
        def parse_failed(row, **_):
            raise DocumentParseFailure(PDF_ERROR)
        monkeypatch.setattr(cloud, "current_document", parse_failed)
    monkeypatch.setattr(cloud, "submission_result", lambda *_:("failed", {"parseFailure": True, "failureCount": 1}))
    result = service.advance(LIB, ACTOR, batch)
    assert not cloud.storage.holds
    assert len([key for key in cloud.storage.receipts if "/parse-failures/" in key]) == 1
    assert result["state"] == "failed" and result["files"][0]["error"] == PDF_ERROR
    assert not result["retryable"] and not service.retry_once(LIB, ACTOR, batch)[1]


@pytest.mark.parametrize("method", ["upload", "original", "legacy-batch"])
@pytest.mark.parametrize("proof", ["matching", "other-generation", "other-manifest"])
def test_document_parse_failure_with_no_provider_receipt_requires_exact_idle_target(monkeypatch, method, proof):
    if method == "legacy-batch":
        service, cloud, batch, keys, clock = scenario(("good.pdf", "check.pdf"))
        legacy_consent(service, batch, keys)
        run(service, LIB, ACTOR, batch, lambda _: bool(cloud.imports))
    else:
        service, cloud, batch, keys, clock = accept(method)
    operations = cloud.ops if method == "original" else cloud.imports
    rows = list(cloud.ops.values() if method == "original" else cloud.rows.values())
    bad = next(r for r in rows if r["structData"]["title"] == "check.pdf")
    for row in rows:
        cloud.docs[row["id"]] = row
        cloud.search_hits.add(row["id"])
    metadata = dict(bad["structData"])
    if proof == "other-generation":
        metadata["source_generation"] = "9876"
    cloud.docs[bad["id"]] = {**bad, "structData": metadata, "indexStatus": {"errorSamples": [PARSE_SAMPLE]}}
    if proof == "other-manifest":
        path, = [p for p in cloud.storage.holds if p.endswith("/manifest.jsonl")]
        cloud.storage.generations[path] = "1234"

    def direct_document(row, **_):
        if row["id"] == bad["id"]:
            raise DocumentParseFailure(PDF_ERROR)
        return row["id"] in cloud.docs

    monkeypatch.setattr(cloud, "current_document", direct_document)
    monkeypatch.setattr(cloud, "operation", lambda *_: ("missing", None))
    monkeypatch.setattr(cloud, "submission_result", lambda *_args, **_kw: ("unknown", None))
    monkeypatch.setattr(cloud, "imports_pending", lambda: True)
    run(service, LIB, ACTOR, batch, lambda r: r["state"] == "verifying")
    clock[0] += INDEX_WAIT + 1
    manual = run(service, LIB, ACTOR, batch, terminal)
    assert manual["reasonCode"] == "manual_confirmation_required" and cloud.storage.holds
    assert not any("/parse-failures/" in p for p in cloud.storage.receipts)
    assert service.retry_once(LIB, ACTOR, batch)[1]
    monkeypatch.setattr(cloud, "imports_pending", lambda: False)
    clock[0] += INDEX_WAIT + 1
    result = run(service, LIB, ACTOR, batch, terminal)
    assert len(operations) == 1
    if proof != "matching":
        assert result["reasonCode"] == "manual_confirmation_required" and cloud.storage.holds
        assert not any("/parse-failures/" in p for p in cloud.storage.receipts)
        return
    assert result["state"] == "failed" and not result["retryable"] and not cloud.storage.holds
    assert [f["error"] for f in result["files"] if f["status"] == "failed"] == [PDF_ERROR]
    if method == "legacy-batch":
        assert result["files"][0]["status"] == "verified"
    markers = [v for p, (v, _) in cloud.storage.receipts.items() if "/parse-failures/" in p]
    assert len(markers) == 1 and markers[0]["documentId"] == bad["id"]
    assert not service.retry_once(LIB, ACTOR, batch)[1]
