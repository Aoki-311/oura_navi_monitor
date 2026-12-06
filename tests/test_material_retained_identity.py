"""Force a change between the last search response and mutation dispatch."""
from copy import deepcopy

import pytest

from app.domain.rag_versions import VersionConflict
from test_material_mutation_cloud import indexed_replacement


def change_retained(cloud, frozen, direction, change):
    if direction == "replacement":
        doc_id, path = frozen["newRow"]["id"], frozen["staged"]["targetPath"]
    else:
        doc_id, path = frozen["old"]["docId"], frozen["old"]["path"]
    if change == "removed_document":
        del cloud.index.docs[doc_id]  # The cached search hit is still present.
    elif change == "changed_document":
        doc = deepcopy(cloud.index.docs[doc_id])
        doc["structData"]["title"] = "別の内容に更新した文書"
        cloud.index.docs[doc_id] = doc
    elif change == "parse_failure":
        cloud.index.docs[doc_id]["indexStatus"] = {
            "errorSamples": [{"code": 3, "message": "Failed to parse the PDF file: encrypted"}]}
    elif change == "changed_original":
        cloud.storage.seed(path, b"unapproved edition")
    else:
        assert change == "changed_manifest"
        manifest_path = frozen["archive"] + "/manifest.jsonl"
        cloud.storage.seed(manifest_path, cloud.storage.blobs[manifest_path][0])


@pytest.mark.parametrize("filename", [None, "新版.pdf"], ids=["same-path", "new-path"])
@pytest.mark.parametrize("direction", ["replacement", "restoration"])
@pytest.mark.parametrize("change", ["removed_document", "changed_document", "parse_failure",
                                    "changed_original", "changed_manifest"])
def test_stale_search_hit_does_not_allow_index_delete(filename, direction, change):
    cloud, frozen = indexed_replacement(filename)
    old_id, new_id = frozen["old"]["docId"], frozen["newRow"]["id"]
    if direction == "replacement":
        retained_id, delete_id = new_id, old_id
        cloud.delete_approved_source(frozen)
    else:
        retained_id, delete_id = old_id, new_id
        restored, kept = cloud.restore_source(frozen)
    search = cloud.index.searchable
    armed = changed = False

    def checkpoint():
        nonlocal armed
        armed = True
        return True

    def stale_hit(row, *, cursor=None):
        nonlocal changed
        found = search(row, cursor=cursor)
        if row["id"] == retained_id and armed and not changed:
            assert found
            change_retained(cloud, frozen, direction, change)
            changed = True
        return found

    cloud.index.searchable = stale_hit
    with pytest.raises(VersionConflict):
        if direction == "replacement":
            cloud.delete_document_after_source(frozen, before_delete=checkpoint)
        else:
            cloud.remove_candidate(frozen, restored, kept, before_delete=checkpoint)
    assert changed
    assert retained_id in cloud.index.hits and cloud.index.document(delete_id)


@pytest.mark.parametrize("direction", ["replacement", "restoration"])
def test_rename_keeps_original_if_retained_id_disappears_after_source_intent(direction):
    cloud, frozen = indexed_replacement("新版.pdf")
    old, staged = frozen["old"], frozen["staged"]
    if direction == "restoration":
        restored, kept = cloud.restore_source(frozen)
    if direction == "replacement":
        retained_id, path, receipt = frozen["newRow"]["id"], old["path"], "/retiring-source.json"
    else:
        retained_id, path, receipt = old["docId"], staged["targetPath"], "/withdrawing-source.json"
    original = cloud.storage.metadata(path)
    armed = False
    save, search = cloud.storage.save_receipt, cloud.index.searchable

    def checkpoint(key, value, generation, summary):
        nonlocal armed
        saved = save(key, value, generation, summary)
        if key.endswith(receipt) and value["state"] == "sending":
            armed = saved
        return saved

    def stale_hit(row, *, cursor=None):
        found = search(row, cursor=cursor)
        if armed and row["id"] == retained_id:
            cloud.index.docs.pop(retained_id, None)
        return found

    cloud.storage.save_receipt, cloud.index.searchable = checkpoint, stale_hit
    with pytest.raises(VersionConflict):
        if direction == "replacement":
            cloud.delete_approved_source(frozen)
        else:
            cloud.remove_candidate(frozen, restored, kept, before_delete=lambda: True)
    assert armed and not cloud.index.document(retained_id) and retained_id in cloud.index.hits
    assert cloud.storage.metadata(path) == original


@pytest.mark.parametrize("filename", [None, "新版.pdf"], ids=["same-path", "new-path"])
def test_completion_cannot_use_successor_confirmed_before_old_absence_check(filename):
    cloud, frozen = indexed_replacement(filename)
    old_id, new_id = frozen["old"]["docId"], frozen["newRow"]["id"]
    cloud.delete_approved_source(frozen)
    cloud.delete_document_after_source(frozen, before_delete=lambda: True)
    cloud.index.hits.remove(old_id)
    search = cloud.index.searchable

    def absent(row, *, cursor=None):
        if row["id"] == old_id:
            cloud.index.docs.pop(new_id)
        return search(row, cursor=cursor)

    cloud.index.searchable = absent
    assert cloud.new_visible(frozen)
    assert not cloud.old_absent(frozen)


@pytest.mark.parametrize("filename", [None, "新版.pdf"], ids=["same-path", "new-path"])
def test_completed_replacement_reopens_for_manifest_generation_drift(filename):
    cloud, frozen = indexed_replacement(filename)
    cloud.delete_approved_source(frozen)
    cloud.delete_document_after_source(frozen, before_delete=lambda: True)
    cloud.index.hits.remove(frozen["old"]["docId"])
    entry = {"frozen": frozen, "installedGeneration": cloud.storage.metadata(frozen["staged"]["targetPath"])["generation"]}
    assert cloud.completed_observation(entry, lambda: None)["registrationStatus"] == "registered"
    change_retained(cloud, frozen, "replacement", "changed_manifest")
    observed = cloud.completed_observation(entry, lambda: None)
    assert (observed["registrationStatus"], observed["reasonCode"]) == ("review", "identity_conflict")
    del frozen["manifestGeneration"]  # An incomplete historical approval cannot verify this receipt.
    observed = cloud.completed_observation(entry, lambda: None)
    assert (observed["registrationStatus"], observed["reasonCode"]) == ("review", "identity_conflict")
