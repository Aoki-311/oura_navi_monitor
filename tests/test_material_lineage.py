from copy import deepcopy
from uuid import uuid4

import pytest

from app.domain.rag_versions import VersionConflict
from app.repositories import material_lineage as lineage
from app.repositories.material_catalog import InventoryUnavailable
from app.services.material_upload_batches import paths
from test_material_mutation_cloud import indexed_replacement, make
from test_material_mutation_service import ACTOR, LIB, inputs, setup, step


@pytest.mark.parametrize("action", ["delete", "replace"])
def test_later_operation_retires_only_the_selected_edition_after_search_confirms_absence(action, monkeypatch):
    svc, cloud, plan, _ = setup(action)
    old = plan.items[0].old.model_dump()
    cloud.visible.add(old["docId"])
    cloud.old_hits.add(old["docId"])
    assert step(svc, plan, 10)["files"][0]["stage"] == "verifying_absence"
    assert lineage.retired_by(cloud.storage, LIB, old) is None

    save = cloud.storage.save_receipt
    sightings = []
    def before_settlement(path, value, generation, summary):
        result = save(path, value, generation, summary)
        if result and path == lineage._retirement_path(LIB, old):
            # The marker exists, but the terminal receipt's CAS has not happened yet.
            sightings.append(lineage.retired_by(cloud.storage, LIB, old))
        return result
    monkeypatch.setattr(cloud.storage, "save_receipt", before_settlement)
    cloud.old_hits.clear()
    assert step(svc, plan)["state"] == "completed"
    assert sightings == [None]
    assert lineage.retired_by(cloud.storage, LIB, old) == str(plan.operationId)
    assert lineage.retired_by(cloud.storage, LIB, {**old, "generation": "333"}) is None
    assert lineage.retired_by(cloud.storage, LIB, {**old, "docId": "another-document"}) is None
    assert cloud.calls.count(("actually_deleted", old["docId"])) == 1


@pytest.mark.parametrize("renamed", [False, True])
def test_restored_bytes_and_search_determine_the_consumed_generations(renamed):
    # Use the actual MutationCloud GCS/Vertex request logic on generation-aware,
    # in-memory transports; a rename first explicitly retires the old source.
    cloud, frozen = indexed_replacement("別名.pdf" if renamed else None)
    old = frozen["old"]
    candidate = frozen["newRow"]["id"]
    uploaded_path = frozen["staged"]["targetPath"]
    installed = cloud.storage.metadata(uploaded_path)["generation"]
    if renamed:
        assert cloud.delete_approved_source(frozen)
    restored, retained = cloud.restore_source(frozen)
    assert not retained and len({old["generation"], installed, restored["generation"]}) == 3
    assert not cloud.remove_candidate(frozen, restored, retained, before_delete=lambda: True)
    cloud.index.hits.remove(candidate)
    assert cloud.restoration_visible(frozen, restored, retained)

    entry = {"stage": "restored", "frozen": frozen, "uploaded": frozen["staged"], "old": old,
             "restoredOld": restored, "keptCurrentOriginal": retained}
    expected = [{"path": uploaded_path, "generation": installed, "docId": candidate}, old]
    # Older saved rows can lack installedGeneration; require the exact immutable installation receipt.
    assert lineage.consumed_versions(cloud.storage, entry) == expected
    entry["installedGeneration"] = installed
    assert lineage.consumed_versions(cloud.storage, entry) == expected
    assert restored not in expected and cloud.index.document(old["docId"])
    assert not cloud.index.document(candidate) and cloud.storage.blobs[restored["path"]][0] == b"original"


@pytest.mark.parametrize("renamed", [False, True])
def test_restoring_kept_external_bytes_does_not_claim_the_previous_original(renamed):
    cloud, old, uploaded, base, operation, file_id = make(new_name="別名.pdf" if renamed else None)
    frozen = cloud.freeze(old, uploaded, base, operation, file_id)
    installed = cloud.promote(frozen)
    external = cloud.storage.seed(old["path"], b"external writer")
    restored, retained = cloud.restore_source(frozen)
    assert retained and restored["generation"] == external
    assert cloud.remove_candidate(frozen, restored, retained, before_delete=lambda: True)
    assert cloud.restoration_visible(frozen, restored, retained)
    entry = {"stage": "restored", "frozen": frozen, "old": old, "uploaded": uploaded,
             "installedGeneration": installed, "restoredOld": restored, "keptCurrentOriginal": retained}
    assert lineage.consumed_versions(cloud.storage, entry) == [
        {"path": uploaded["targetPath"], "docId": frozen["newRow"]["id"], "generation": installed}]
    assert cloud.storage.blobs[old["path"]][0] == b"external writer"


def test_an_abandoned_or_forged_marker_cannot_certify_a_version():
    svc, cloud, plan, _ = setup("delete")
    step(svc, plan, 2)
    record, _ = svc.required(cloud, LIB, ACTOR, plan.operationId)
    old = plan.items[0].old.model_dump()
    owner = paths(LIB, ACTOR).rsplit("/", 1)[-1]
    uncommitted = {**record["files"][0], "stage": "completed"}
    lineage.record_retirement(cloud.storage, LIB, record, uncommitted, owner)
    assert lineage.retired_by(cloud.storage, LIB, old) is None
    assert step(svc, plan, 4)["state"] == "completed"

    marker, _ = cloud.storage.receipt(lineage._retirement_path(LIB, old))
    other = {**old, "docId": "unexpected-document"}
    other_path = lineage._retirement_path(LIB, other)
    assert cloud.storage.save_receipt(other_path, {**marker, "identity": other}, "0", {})
    assert lineage.retired_by(cloud.storage, LIB, other) is None
    forged, revision = cloud.storage.receipt(other_path)
    assert cloud.storage.save_receipt(other_path, {**forged, "fileId": str(uuid4())}, revision, {})
    with pytest.raises(VersionConflict):
        lineage.retired_by(cloud.storage, LIB, other)
    assert lineage.retired_by(cloud.storage, LIB, old) == str(plan.operationId)


def test_reopening_for_a_corrected_upload_preserves_the_original_committed_settlement():
    svc, cloud, plan, _ = setup()
    op, file_id = plan.operationId, str(plan.items[0].fileId)
    cloud.failure = ("import", "operation-old-a")
    failed = step(svc, plan, 4)["files"][0]
    assert svc.recover(LIB, ACTOR, op, file_id, action="restore", token=failed["recoveryToken"])[1]
    restored = step(svc, plan, 4)
    assert restored["state"] == "restored"
    record, _ = svc.required(cloud, LIB, ACTOR, op)
    saved = deepcopy(record["settledEditions"])
    entry = record["files"][0]
    candidate = {"path": entry["frozen"]["staged"]["targetPath"], "docId": entry["frozen"]["newRow"]["id"],
                 "generation": entry["installedGeneration"]}
    assert lineage.retired_by(cloud.storage, LIB, candidate) == str(op)

    correction = inputs(cloud)
    assert svc.recover(LIB, ACTOR, op, file_id, action="correct", token=restored["files"][0]["recoveryToken"],
                       batch_id=correction.batchId, upload_file_id=correction.items[0].fileId)[1]
    assert step(svc, plan)["files"][0]["stage"] == "promoting"
    revised, _ = svc.required(cloud, LIB, ACTOR, op)
    assert revised["settledEditions"] == saved and revised["files"][0]["attemptId"] != file_id
    assert lineage.retired_by(cloud.storage, LIB, candidate) == str(op)


def test_marker_write_failure_cannot_publish_terminal_or_repeat_delete(monkeypatch):
    svc, cloud, plan, _ = setup("delete")
    old = plan.items[0].old.model_dump()
    cloud.old_hits.add(old["docId"])
    assert step(svc, plan, 6)["files"][0]["stage"] == "verifying_absence"
    cloud.old_hits.clear()
    save = cloud.storage.save_receipt
    def unavailable(path, *args):
        if path == lineage._retirement_path(LIB, old):
            raise InventoryUnavailable("lost acknowledgement for the edition marker")
        return save(path, *args)
    monkeypatch.setattr(cloud.storage, "save_receipt", unavailable)
    assert step(svc, plan)["files"][0]["stage"] == "verifying_absence"
    assert lineage.retired_by(cloud.storage, LIB, old) is None
    monkeypatch.setattr(cloud.storage, "save_receipt", save)
    assert step(svc, plan)["state"] == "completed"
    assert lineage.retired_by(cloud.storage, LIB, old) == str(plan.operationId)
    assert cloud.calls.count(("actually_deleted", old["docId"])) == 1


def test_lease_successor_can_commit_an_orphaned_marker_without_repeating_cloud_deletion(monkeypatch):
    from app.services.material_mutations import LEASE_SECONDS

    svc, cloud, plan, clock = setup("delete")
    old = plan.items[0].old.model_dump()
    cloud.old_hits.add(old["docId"])
    assert step(svc, plan, 6)["files"][0]["stage"] == "verifying_absence"
    cloud.old_hits.clear()
    save = cloud.storage.save_receipt
    def stop_before_terminal_cas(path, value, generation, summary):
        if value.get("settledEditions") and value["files"][0]["stage"] == "completed":
            raise SystemExit("lease holder exited before committing the terminal journal")
        return save(path, value, generation, summary)
    monkeypatch.setattr(cloud.storage, "save_receipt", stop_before_terminal_cas)
    with pytest.raises(SystemExit):
        step(svc, plan)
    marker, _ = cloud.storage.receipt(lineage._retirement_path(LIB, old))
    assert marker and lineage.retired_by(cloud.storage, LIB, old) is None
    monkeypatch.setattr(cloud.storage, "save_receipt", save)
    assert step(svc, plan)["state"] == "running"
    clock[0] += LEASE_SECONDS + 1
    assert step(svc, plan)["state"] == "completed"
    assert lineage.retired_by(cloud.storage, LIB, old) == str(plan.operationId)
    assert cloud.calls.count(("source", old["docId"])) == cloud.calls.count(("actually_deleted", old["docId"])) == 1
