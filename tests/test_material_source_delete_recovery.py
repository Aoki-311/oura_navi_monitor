from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest
from requests import ReadTimeout

from app.domain.rag_versions import VersionConflict
from test_material_mutation_cloud import make


def selected_source():
    cloud, old, _, base, batch, file_id = make(replacing=False)
    frozen = cloud.freeze(old, None, base, batch, file_id)
    return cloud, old, frozen


def test_response_lost_before_storage_change_only_observes_and_resumes_once():
    cloud, old, frozen = selected_source()
    provider = cloud.storage.delete
    calls = []

    def await_application(path, *, params, timeout):
        calls.append((path, params))
        raise ReadTimeout("provider received DELETE; its response was lost")

    cloud.storage.delete = await_application
    with pytest.raises(ReadTimeout):
        cloud.delete_approved_source(frozen)
    for _ in range(3):
        assert cloud.delete_approved_source(frozen) is False
        with pytest.raises(VersionConflict):
            cloud.delete_document_after_source(frozen)
    assert cloud.index.document(old["docId"])
    assert len(calls) == 1
    path, params = calls[0]
    assert params == {"ifGenerationMatch": old["generation"], "ifMetagenerationMatch": frozen["oldMetageneration"]}
    provider(path, params=params, timeout=1)
    cloud.delete_approved_source(frozen)
    cloud.delete_document_after_source(frozen)
    assert cloud.storage.receipt(frozen["archive"] + "/retired-source.json")[0]["outcome"] == "absent_after_dispatch"
    assert cloud.index.document(old["docId"]) is None
    assert len(calls) == 1


def test_second_worker_observes_first_while_the_storage_request_is_active():
    cloud, old, frozen = selected_source()
    sent, finish = Event(), Event()
    provider = cloud.storage.delete
    calls = []

    def delayed(path, **kwargs):
        calls.append(path)
        sent.set()
        assert finish.wait(3)
        return provider(path, **kwargs)

    cloud.storage.delete = delayed
    with ThreadPoolExecutor(max_workers=1) as pool:
        owner = pool.submit(cloud.delete_approved_source, frozen)
        assert sent.wait(3)
        try:
            assert cloud.delete_approved_source(frozen) is False
            assert cloud.index.document(old["docId"])
        finally:
            finish.set()
        owner.result()
    assert calls == [old["path"]]
    assert cloud.storage.receipt(frozen["archive"] + "/retired-source.json")[0]["outcome"] == "acknowledged"


def test_crash_after_recording_intent_cannot_explain_external_removal():
    cloud, old, frozen = selected_source()
    save = cloud.storage.save_receipt

    def interrupted(*args):
        save(*args)
        raise SystemExit("stopped after CAS, before provider call")

    cloud.storage.save_receipt = interrupted
    cloud.storage.delete = lambda *a, **kw: pytest.fail("unexpected storage delete")
    with pytest.raises(SystemExit):
        cloud.delete_approved_source(frozen)
    cloud.storage.save_receipt = save
    assert cloud.delete_approved_source(frozen) is False
    del cloud.storage.blobs[old["path"]]
    with pytest.raises(VersionConflict):
        cloud.delete_approved_source(frozen)
    with pytest.raises(VersionConflict):
        cloud.delete_document_after_source(frozen)
    assert cloud.index.document(old["docId"])


@pytest.mark.parametrize("cause", ["legacy", "missing-intent", "changed-intent", "unknown-state"])
def test_untracked_or_changed_receipt_never_reinitializes_the_delete(cause):
    cloud, old, frozen = selected_source()
    path = frozen["archive"] + "/retiring-source.json"
    if cause == "legacy":
        frozen.pop("sourceDeleteVersion")
        del cloud.storage.blobs[path]
    elif cause == "missing-intent":
        del cloud.storage.blobs[path]
    else:
        gate, version = cloud.storage.receipt(path)
        if cause == "changed-intent":
            gate["source"]["old"]["generation"] = "99999"
        else:
            gate.pop("state")
        cloud.storage.save_receipt(path, gate, version, {})
    cloud.storage.delete = lambda *a, **kw: pytest.fail("unexpected resend")
    with pytest.raises(VersionConflict):
        cloud.delete_approved_source(frozen)
    del cloud.storage.blobs[old["path"]]
    with pytest.raises(VersionConflict):
        cloud.delete_document_after_source(frozen)
    assert cloud.index.document(old["docId"])


def test_explicit_rejection_can_retry_same_approval_but_not_claim_external_removal():
    cloud, old, frozen = selected_source()
    provider = cloud.storage.delete
    cloud.storage.delete = lambda *a, **kw: SimpleNamespace(status_code=403)
    with pytest.raises(VersionConflict):
        cloud.delete_approved_source(frozen)
    blob = cloud.storage.blobs.pop(old["path"])
    with pytest.raises(VersionConflict):
        cloud.delete_approved_source(frozen)
    with pytest.raises(VersionConflict):
        cloud.delete_document_after_source(frozen)
    cloud.storage.blobs[old["path"]] = blob
    cloud.storage.delete = provider
    cloud.delete_approved_source(frozen)
    cloud.delete_document_after_source(frozen)
    assert cloud.index.document(old["docId"]) is None


def test_reference_appearing_after_saving_intent_gets_no_delete():
    cloud, old, frozen = selected_source()
    save = cloud.storage.save_receipt
    path = frozen["archive"] + "/retiring-source.json"

    def add_reference(key, value, version, summary):
        won = save(key, value, version, summary)
        if key == path and value["state"] == "sending":
            cloud.index.docs["another"] = {**cloud.index.docs[old["docId"]], "id": "another"}
        return won

    cloud.storage.save_receipt = add_reference
    cloud.storage.delete = lambda *a, **kw: pytest.fail("protected source was deleted")
    with pytest.raises(VersionConflict):
        cloud.delete_approved_source(frozen)
    assert cloud.storage.receipt(path)[0]["state"] == "not_sent"
    assert cloud.storage.metadata(old["path"]) and cloud.index.document(old["docId"])


def test_crash_after_positive_response_before_retirement_proof_resumes_without_resend(monkeypatch):
    cloud, old, frozen = selected_source()
    immutable = cloud._immutable

    def crash(path, value, mime):
        assert path == frozen["archive"] + "/retired-source.json"
        raise SystemExit("storage acknowledged; stopped before saving final proof")

    monkeypatch.setattr(cloud, "_immutable", crash)
    with pytest.raises(SystemExit):
        cloud.delete_approved_source(frozen)
    assert cloud.storage.metadata(old["path"]) is None
    assert cloud.storage.receipt(frozen["archive"] + "/retiring-source.json")[0]["state"] == "acknowledged"
    assert cloud.index.document(old["docId"])
    monkeypatch.setattr(cloud, "_immutable", immutable)
    monkeypatch.setattr(cloud.storage, "delete", lambda *a, **kw: pytest.fail("unexpected resend"))
    cloud.delete_approved_source(frozen)
    cloud.delete_document_after_source(frozen)
    assert cloud.index.document(old["docId"]) is None


def test_noncurrent_protected_original_keeps_the_index():
    cloud, old, frozen = selected_source()
    previous = cloud.storage.metadata(old["path"])
    cloud.delete_approved_source(frozen)
    cloud.storage.old_generations[(old["path"], old["generation"])] = {
        **previous, "temporaryHold": True, "metageneration": "2"}
    with pytest.raises(VersionConflict, match="保護"):
        cloud.delete_document_after_source(frozen)
    assert cloud.index.document(old["docId"])


def test_pending_source_delete_does_not_hold_up_a_sibling_file(monkeypatch):
    from test_material_mutation_service import setup, step

    service, cloud, plan, _ = setup("delete", ("first", "second"))
    remove = cloud.delete_approved_source

    def observe_first(frozen, **kwargs):
        if frozen["old"]["docId"] == "first":
            return False
        return remove(frozen, **kwargs)

    monkeypatch.setattr(cloud, "delete_approved_source", observe_first)
    first, second = step(service, plan, 16)["files"]
    assert (first["stage"], second["stage"]) == ("deleting_source", "completed")
    assert cloud.docs == {"first"}
    assert [item for action, item in cloud.calls if action == "source"] == ["second"]


@pytest.mark.parametrize("action", ["retire_old", "withdraw_new"])
def test_renamed_cleanup_resumes_after_acknowledged_storage_delete_before_final_proof(monkeypatch, action):
    from test_material_mutation_cloud import indexed_replacement

    cloud, frozen = indexed_replacement("新版.pdf")
    if action == "retire_old":
        path, doc_id = frozen["old"]["path"], frozen["old"]["docId"]
        intent, proof = "retiring-source.json", "retired-source.json"
        def cleanup():
            return cloud.delete_approved_source(frozen)
    else:
        restored, retained = cloud.restore_source(frozen)
        path, doc_id = frozen["staged"]["targetPath"], frozen["newRow"]["id"]
        intent, proof = "withdrawing-source.json", "withdrawn-source.json"
        def cleanup():
            return cloud.remove_candidate(frozen, restored, retained, before_delete=lambda: True)

    deletes = []
    index_calls = []
    provider = cloud.storage.delete
    remove_document = cloud.index.delete
    immutable = cloud._immutable
    def record_delete(target, **args):
        deletes.append(target)
        return provider(target, **args)
    def record_index(target):
        index_calls.append(target)
        return remove_document(target)
    def crash(name, data, mime):
        if name == frozen["archive"] + "/" + proof:
            raise SystemExit("process ended before retirement proof was persisted")
        return immutable(name, data, mime)
    monkeypatch.setattr(cloud.storage, "delete", record_delete)
    monkeypatch.setattr(cloud.index, "delete", record_index)
    monkeypatch.setattr(cloud, "_immutable", crash)
    with pytest.raises(SystemExit):
        cleanup()
    assert cloud.storage.metadata(path) is None and cloud.index.document(doc_id)
    assert cloud.storage.receipt(frozen["archive"] + "/" + intent)[0]["state"] == "acknowledged"
    assert cloud.storage.receipt(frozen["archive"] + "/" + proof)[0] is None
    monkeypatch.setattr(cloud, "_immutable", immutable)
    cleanup()
    if action == "retire_old":
        cloud.delete_document_after_source(frozen, before_delete=lambda: True)
    cloud.index.hits.remove(doc_id)
    if action == "withdraw_new":
        assert cleanup() and cloud.restoration_visible(frozen, restored, retained)
    else:
        assert cloud.old_absent(frozen) and cloud.new_visible(frozen)
    assert deletes == [path] and index_calls == [doc_id]
    assert cloud.storage.receipt(frozen["archive"] + "/" + proof)[0]["outcome"] == "acknowledged"


def test_connect_timeout_before_dispatch_allows_one_real_delete_from_original_approval(monkeypatch):
    from requests import ConnectTimeout

    cloud, old, frozen = selected_source()
    provider = cloud.storage.delete
    def refused(*args, **kwargs):
        raise ConnectTimeout("no connection was established")
    monkeypatch.setattr(cloud.storage, "delete", refused)
    with pytest.raises(ConnectTimeout):
        cloud.delete_approved_source(frozen)
    assert cloud.storage.receipt(frozen["archive"] + "/retiring-source.json")[0]["state"] == "not_sent"
    assert cloud.storage.metadata(old["path"]) and cloud.index.document(old["docId"])
    applied = []
    def count(path, **kwargs):
        applied.append(path)
        return provider(path, **kwargs)
    monkeypatch.setattr(cloud.storage, "delete", count)
    assert cloud.delete_approved_source(frozen)
    assert cloud.delete_approved_source(frozen)
    cloud.delete_document_after_source(frozen)
    assert applied == [old["path"]] and cloud.index.document(old["docId"]) is None


def test_stale_renamed_cutover_cannot_delete_the_original_after_restoration_has_begun():
    from app.repositories.material_mutations import SourceDeleteUnconfirmed
    from test_material_mutation_cloud import indexed_replacement

    cloud, frozen = indexed_replacement("新版.pdf")
    old = frozen["old"]
    restored, _ = cloud.restore_source(frozen)
    assert restored["generation"] == old["generation"]
    assert cloud.storage.receipt(frozen["archive"] + "/retiring-source.json")[0]["state"] == "cancelled"
    with pytest.raises(SourceDeleteUnconfirmed):
        cloud.delete_approved_source(frozen)
    assert cloud.storage.metadata(old["path"]) and cloud.index.document(old["docId"])


def test_recheck_after_temporary_index_reference_resumes_after_source_without_redeleting(monkeypatch):
    from app.repositories.material_mutations import DeletionBlocked
    from test_material_mutation_service import ACTOR, LIB, setup, step

    service, cloud, plan, _ = setup("delete")
    step(service, plan, 2)
    assert not cloud.origins and cloud.docs == {"old-a"}
    delete_index = cloud.delete_document_after_source
    def linked(*args, **kwargs):
        raise DeletionBlocked("他の資料から参照されています。")
    monkeypatch.setattr(cloud, "delete_document_after_source", linked)
    failed = step(service, plan)
    assert failed["files"][0]["stage"] == "deleting_document" and failed["retryable"]
    assert service.get(LIB, ACTOR, plan.operationId)["retryable"]
    monkeypatch.setattr(cloud, "delete_document_after_source", delete_index)
    assert service.retry_once(LIB, ACTOR, plan.operationId)[1]
    assert step(service, plan, 4)["state"] == "completed"
    assert not service.retry_once(LIB, ACTOR, plan.operationId)[1]
    assert cloud.calls.count(("source", "old-a")) == 1
    assert cloud.calls.count(("actually_deleted", "old-a")) == 1


def test_late_storage_ack_unblocks_manual_recheck_without_assuming_external_absence(monkeypatch):
    from app.repositories.material_mutations import SourceDeleteUnconfirmed

    cloud, old, frozen = selected_source()
    send = cloud.storage.delete
    saves, deletes = [], []
    def count(path, **kwargs):
        deletes.append(path)
        return send(path, **kwargs)
    def hold_ack(path, sending, state):
        saves.append((path, sending, state))
        raise SystemExit("acknowledgement has not yet been saved")
    save_ack = cloud._close_source_intent
    monkeypatch.setattr(cloud.storage, "delete", count)
    monkeypatch.setattr(cloud, "_close_source_intent", hold_ack)
    with pytest.raises(SystemExit):
        cloud.delete_approved_source(frozen)
    with pytest.raises(SourceDeleteUnconfirmed):
        cloud.delete_approved_source(frozen)
    assert cloud.index.document(old["docId"]) and deletes == [old["path"]]
    save_ack(*saves[0])
    assert cloud.delete_approved_source(frozen)
    cloud.delete_document_after_source(frozen)
    assert cloud.index.document(old["docId"]) is None and deletes == [old["path"]]


@pytest.mark.parametrize("legacy_stage", ["removing_old_document", "removing_old_source"])
def test_legacy_source_cleanup_can_resume_after_a_reference_clears_without_reissuing_index_delete(monkeypatch, legacy_stage):
    from app.repositories.material_mutations import DeletionBlocked
    from app.services.material_upload_batches import paths
    from test_material_mutation_service import ACTOR, LIB, setup, step

    svc, cloud, plan, _ = setup(rename=True)
    assert step(svc, plan, 6)["files"][0]["stage"] == "verifying_new"
    record, version = svc.required(cloud, LIB, ACTOR, plan.operationId)
    record["files"][0]["stage"] = legacy_stage
    assert svc.write(cloud, paths(LIB, ACTOR), record, version)
    cloud.visible.add("old-a")
    # A prior worker issued this DELETE. While its result isn't visible the
    # new worker may neither send another DELETE nor remove the source.
    assert step(svc, plan)["files"][0]["stage"] == legacy_stage
    assert ("source", "old-a") not in cloud.calls and ("delete", "old-a") not in cloud.calls
    cloud._delete_id("old-a")
    remove = cloud.delete_approved_source
    def reference_conflict(f, *, legacy_index_first, require_index_absent, **kwargs):
        assert legacy_index_first and require_index_absent
        raise DeletionBlocked("別の資料から参照されています。")
    monkeypatch.setattr(cloud, "delete_approved_source", reference_conflict)
    failed = step(svc, plan)
    assert failed["files"][0]["stage"] == legacy_stage and failed["retryable"]
    monkeypatch.setattr(cloud, "delete_approved_source", remove)
    assert svc.retry_once(LIB, ACTOR, plan.operationId)[1]
    assert step(svc, plan, 3)["state"] == "completed"
    assert cloud.calls.count(("delete", "old-a")) == cloud.calls.count(("source", "old-a")) == 1
    assert cloud.calls.count(("submit", "old-a")) == 1


def test_legacy_restore_accepts_a_missing_gate_only_when_the_object_really_does_not_exist():
    from app.repositories.material_mutations import SourceDeleteUnconfirmed
    from test_material_mutation_cloud import indexed_replacement

    cloud, frozen = indexed_replacement("新版.pdf")
    frozen.pop("sourceDeleteVersion")
    path = frozen["archive"] + "/retiring-source.json"
    _, generation = cloud.storage.receipt(path)
    assert cloud.storage.save_receipt(path, None, generation, {})
    with pytest.raises(SourceDeleteUnconfirmed):
        cloud.restore_source(frozen)
    assert cloud.storage.receipt(path)[0] is None
    assert cloud.storage.metadata(frozen["old"]["path"]) and cloud.storage.metadata(frozen["staged"]["targetPath"])
