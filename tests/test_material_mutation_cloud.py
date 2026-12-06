from copy import deepcopy
from hashlib import sha256
from http.client import RemoteDisconnected
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from requests import ConnectionError, ReadTimeout, Timeout
from urllib3.exceptions import ProtocolError

from app.domain.rag_versions import VersionConflict
from app.repositories.material_catalog import CATALOG
from app.repositories.material_mutations import MutationCloud, document_fields
from app.repositories.material_storage import IMPORT_HOLD_OWNER, MaterialStorage
from app.services.material_upload_batches import paths


LIB = next(lib for lib in CATALOG.values() if lib.bu == "misw")


class Storage:
    """Model GCS object generations and the ambiguous post-write acknowledgement."""
    def __init__(self):
        self.blobs = {}
        self.old_generations = {}
        self.counter = 1
        self.fail_after_write = False
        self.writes = []
        self.http = self
        self.rename_during_delete = False
        self.uniform = True

    def seed(self, path, data, tags=None):
        self.counter += 1
        info = {"name": path, "generation": str(self.counter), "size": str(len(data)),
                "metageneration": "1", "crc32c": str(hash(data)), "metadata": deepcopy(tags or {})}
        self.blobs[path] = (data, info)
        return info["generation"]

    def metadata(self, path, *, generation=None):
        current = self.blobs.get(path, (None, None))[1]
        if generation is not None and (not current or current["generation"] != generation):
            return deepcopy(self.old_generations.get((path, generation)))
        return deepcopy(current)

    set_import_hold = MaterialStorage.set_import_hold

    def patch(self, path, *, params, json, timeout):
        _, current = self.blobs[path]
        if (current["generation"] != params["ifGenerationMatch"]
                or current["metageneration"] != params["ifMetagenerationMatch"]):
            return SimpleNamespace(status_code=412)
        current.update(metageneration=str(int(current["metageneration"]) + 1), temporaryHold=json["temporaryHold"],
                       metadata={k: v for k, v in json["metadata"].items() if v is not None})
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: deepcopy(current))

    def receipt(self, path):
        record = self.blobs.get(path)
        return (json.loads(record[0]), record[1]["generation"]) if record else (None, "0")

    def save_receipt(self, path, value, generation, summary):
        if str((self.metadata(path) or {}).get("generation", "0")) != generation:
            return False
        self.seed(path, json.dumps(value).encode())
        return True

    def insert_original(self, path, mime, data, tags):
        old = self.blobs.get(path)
        if old:
            return old[1]["generation"] if (old[0], old[1]["metadata"]) == (data, tags) else None
        return self.seed(path, data, tags)

    def get(self, url, *, params, timeout):
        assert url == f"https://storage.googleapis.com/storage/v1/b/{LIB.bucket}"
        return SimpleNamespace(status_code=200, raise_for_status=lambda:None,
                               json=lambda:{"name":LIB.bucket, "iamConfiguration":{"uniformBucketLevelAccess":{"enabled":self.uniform}}})

    def _insert(self, path, mime, data, tags, guard, *, metageneration=None):
        current = self.metadata(path) or {"generation": "0"}
        self.writes.append((path, guard))
        if current["generation"] != guard or (metageneration and current["metageneration"] != metageneration):
            return SimpleNamespace(status_code=412)
        if current.get("temporaryHold"):
            return SimpleNamespace(status_code=403)
        self.seed(path, data, tags)
        if self.fail_after_write:
            self.fail_after_write = False
            raise Timeout("response was lost")
        return SimpleNamespace(status_code=200, raise_for_status=lambda:None)

    def object_url(self, path):
        return path

    def delete(self, path, *, params, timeout):
        guard = params["ifGenerationMatch"]
        if self.rename_during_delete:
            self.seed(path, b"concurrent content")
        if (self.metadata(path)["generation"] != guard or (params.get("ifMetagenerationMatch")
                and self.metadata(path)["metageneration"] != params["ifMetagenerationMatch"])):
            return SimpleNamespace(status_code=412)
        if self.metadata(path).get("temporaryHold"):
            return SimpleNamespace(status_code=403)
        del self.blobs[path]
        return SimpleNamespace(status_code=204, raise_for_status=lambda:None)

    def post(self, url, *, params, json, timeout):
        from urllib.parse import unquote
        source, target = url.split(f"/rewriteTo/b/{LIB.bucket}/o/")
        target = unquote(target)
        assert params["sourceGeneration"] == self.metadata(source)["generation"]
        existing = self.metadata(target) or {"generation":"0"}
        if (params["ifGenerationMatch"] != existing["generation"]
                or ("ifMetagenerationMatch" in params and params["ifMetagenerationMatch"] != existing["metageneration"])):
            return SimpleNamespace(status_code=412)
        self.seed(target, self.blobs[source][0], json["metadata"])
        return SimpleNamespace(status_code=200, raise_for_status=lambda:None, json=lambda:{"done": True})


class Index:
    def __init__(self, docs):
        self.docs = docs
        self.hits = set(docs)

    def document(self, key):
        return deepcopy(self.docs.get(key))

    def searchable(self, row, *, cursor=None):
        return row["id"] in self.hits

    def delete(self, key):
        del self.docs[key]  # Old search results intentionally lag the delete.


def make(*, replacing=True, new_name=None):
    base = paths(LIB, "operator@example.invalid")
    batch, fid = str(uuid4()), str(uuid4())
    old_name = "資料.pdf"
    old_path = LIB.folder + "/" + old_name
    store = Storage()
    old = {"path": old_path, "docId": "old-id", "generation": store.seed(old_path, b"original")}
    doc = {"id": "old-id", "name": LIB.resource + "/branches/0/documents/old-id",
           "content": {"uri": f"gs://{LIB.bucket}/{old_path}", "mimeType": "application/pdf"},
           "structData": {"title": "旧版の検索用タイトル"}}
    cloud = MutationCloud(None, LIB)
    cloud.storage = store
    cloud.index = Index({doc["id"]: doc})
    cloud.source_paths = lambda: store.blobs
    cloud.references = lambda: {path: {d["id"] for d in cloud.index.docs.values() if d["content"]["uri"].endswith("/" + path)}
                                for path in (old_path, LIB.folder + "/" + (new_name or old_name))}
    staged = None
    if replacing:
        name = new_name or old_name
        data = b"new bytes"
        source = f"{base}/staged/{batch}/{fid}/{name}"
        staged = {"generation":store.seed(source, data), "status":"uploaded", "old":old,
                  "uri":f"gs://{LIB.bucket}/{source}", "targetPath":LIB.folder + "/" + name, "fileId":fid,
                  "relativePath":name, "size":len(data), "sha256":sha256(data).hexdigest()}
        cloud.check_file = lambda *a, **kw: data if kw.get("read_bytes") else None
    return cloud, old, staged, base, batch, fid


def prepared_replacement():
    cloud, old, uploaded, base, batch, file_id = make()
    f = cloud.freeze(old, uploaded, base, batch, file_id)
    cloud.promote(f)
    token = str(uuid4())
    cloud.prepare_inputs(f, token)
    return cloud, f, token, cloud.protection_targets(f)


def test_submit_requires_both_exact_inputs_owned_throughout_import():
    cloud, frozen, token, targets = prepared_replacement()
    posted = []
    cloud.index.submit_manifest = lambda uri, *, attempt_token: posted.append((uri, attempt_token))
    with pytest.raises(VersionConflict):
        cloud.submit(frozen, token)
    cloud.protect_inputs(frozen, token)
    cloud.protect_inputs(frozen, token)
    for path, gen in targets:
        assert cloud.storage.metadata(path)["metadata"][IMPORT_HOLD_OWNER] == token
        assert cloud.storage._insert(path, "application/pdf", b"external", {}, gen).status_code == 403
        assert cloud.storage.delete(path, params={"ifGenerationMatch": gen}, timeout=5).status_code == 403
    with pytest.raises(VersionConflict):
        cloud.submit(frozen, str(uuid4()))
    cloud.submit(frozen, token)
    assert posted == [(cloud.manifest_uri(frozen), token)]
    cloud.release_inputs(frozen, token)
    assert cloud._installed(frozen) == targets[0][1]
    for path, gen in targets:
        meta = cloud.storage.metadata(path)
        assert meta["generation"] == gen and not meta["temporaryHold"] and IMPORT_HOLD_OWNER not in meta["metadata"]


def test_interrupted_acquire_cannot_reinstall_either_hold_after_cleanup():
    cloud, frozen, token, targets = prepared_replacement()
    source, manifest = targets
    cloud.storage.set_import_hold(*source, token, enabled=True, expected_metageneration="1")
    cloud.release_inputs(frozen, token)  # The second delayed PATCH can still be in flight.
    for path, gen in targets:
        with pytest.raises(VersionConflict):
            cloud.storage.set_import_hold(path, gen, token, enabled=True, expected_metageneration="1")
        assert not cloud.storage.metadata(path)["temporaryHold"]
    second_token = str(uuid4())
    cloud.prepare_inputs(frozen, second_token)
    cloud.protect_inputs(frozen, second_token)
    cloud.release_inputs(frozen, token)
    assert all(cloud.storage.metadata(path)["metadata"][IMPORT_HOLD_OWNER] == second_token for path, _ in targets)
    cloud.release_inputs(frozen, second_token)


def test_release_attempts_both_objects_even_when_first_patch_fails():
    cloud, frozen, token, targets = prepared_replacement()
    cloud.protect_inputs(frozen, token)
    patch = cloud.storage.patch
    def fail_source(path, **kwargs):
        if path == targets[0][0]:
            raise Timeout()
        return patch(path, **kwargs)
    cloud.storage.patch = fail_source
    with pytest.raises(Timeout):
        cloud.release_inputs(frozen, token)
    assert cloud.storage.metadata(targets[0][0])["temporaryHold"]
    assert not cloud.storage.metadata(targets[1][0])["temporaryHold"]
    cloud.storage.patch = patch
    cloud.release_inputs(frozen, token)
    assert not cloud.storage.metadata(targets[0][0])["temporaryHold"]


def test_foreign_hold_is_preserved_if_second_acquire_fails():
    cloud, frozen, token, targets = prepared_replacement()
    other = str(uuid4())
    cloud.storage.set_import_hold(*targets[1], other, enabled=True)
    with pytest.raises(VersionConflict):
        cloud.protect_inputs(frozen, token)
    cloud.release_inputs(frozen, token)
    assert not cloud.storage.metadata(targets[0][0])["temporaryHold"]
    assert cloud.storage.metadata(targets[1][0])["metadata"][IMPORT_HOLD_OWNER] == other


def test_untracked_legacy_restore_requires_an_idle_branch_if_promoted():
    cloud, old, uploaded, base, batch, file_id = make()
    frozen = cloud.freeze(old, uploaded, base, batch, file_id)
    del frozen["approvalFormat"]  # Historical receiver cleared all import identifiers.
    cloud.index.imports_pending = lambda: True
    assert cloud.untracked_restore_safe(frozen)
    cloud.promote(frozen)
    restored, retained = cloud.restore_source(frozen)
    assert cloud.restoration_visible(frozen, restored, retained)
    assert cloud.restoration_observation(frozen, restored, retained, {}) == "awaiting_restore"
    cloud.index.imports_pending = lambda: False
    assert cloud.restoration_observation(frozen, restored, retained, {}) == "verified"


def test_changed_manifest_blocks_approval_and_holds_before_any_live_original_is_replaced():
    cloud, old, uploaded, base, batch, file_id = make()
    frozen = cloud.freeze(old, uploaded, base, batch, file_id)
    cloud.storage.seed(frozen["archive"] + "/manifest.jsonl", b'{"id":"other"}')
    with pytest.raises(VersionConflict):
        cloud.check_before_promotion(frozen)
    with pytest.raises(VersionConflict):
        cloud.promote(frozen)
    assert cloud.storage.metadata(old["path"])["generation"] == old["generation"]


def test_self_parent_parsed_failed_candidate_can_be_restored_without_deleting_foreign_hierarchy():
    from app.repositories.material_registration import DocumentParseFailure
    from app.domain.rag_diagnostics import parse_failure_guidance
    cloud, old, uploaded, base, batch, file_id = make()
    frozen = cloud.freeze(old, uploaded, base, batch, file_id)
    cloud.promote(frozen)
    row = frozen["newRow"]
    key = row["id"]
    doc = {**row, "name": LIB.resource + "/branches/0/documents/" + key,
           "parentDocumentId": key, "indexStatus": {"errorSamples": [{"code": 3, "message": "Failed to parse the PDF file: encrypted"}]}}
    cloud.index.docs[key] = doc
    assert cloud.candidate_present(row)
    with pytest.raises(DocumentParseFailure):
        cloud.new_visible(frozen)
    assert cloud.parsed_failure(frozen, read_only=True) == parse_failure_guidance("application/pdf")
    restored, retained = cloud.restore_source(frozen)
    doc["parentDocumentId"] = "other-parent"
    with pytest.raises(VersionConflict):
        cloud.remove_candidate(frozen, restored, retained, before_delete=lambda: True)
    assert key in cloud.index.docs
    doc["parentDocumentId"] = key
    assert cloud.remove_candidate(frozen, restored, retained, before_delete=lambda: True) is False
    assert key not in cloud.index.docs and old["docId"] in cloud.index.docs


@pytest.mark.parametrize("initially_self", [False, True])
def test_source_freeze_and_recovery_digest_survive_only_equivalent_parent_spelling(initially_self):
    cloud, old, uploaded, base, batch, fid = make()
    doc = cloud.index.docs[old["docId"]]
    if initially_self:
        doc["parentDocumentId"] = doc["id"]
    frozen = cloud.freeze(old, uploaded, base, batch, fid)
    if initially_self:
        del doc["parentDocumentId"]
    else:
        doc["parentDocumentId"] = doc["id"]
    assert cloud.freeze(old, uploaded, base, batch, fid) == frozen
    cloud.check_before_promotion(frozen)
    cloud.promote(frozen)
    restored, kept = cloud.restore_source(frozen)
    assert not kept and cloud.restoration_visible(frozen, restored, kept)
    for field, value in (("parentDocumentId", "other-id"), ("aclInfo", {}), ("schemaId", "other-schema")):
        different = {**doc, field: value}
        assert cloud._observed_digest(frozen, different) != frozen["oldDigest"]


def test_same_name_conditional_promotion_recovers_lost_ack_and_waits_for_stale_hit():
    c, old, uploaded, base, batch, fid = make()
    f = c.freeze(old, uploaded, base, batch, fid)
    c.assert_bound(f, old, uploaded, base, batch, fid)
    assert c.storage.blobs[f["archive"] + "/original"][0] == b"original"
    assert c.storage.receipt(f["archive"] + "/original.json")[0]["document"] == document_fields(c.index.docs["old-id"])
    assert c.storage.receipt(f["archive"] + "/manifest.jsonl")[0] == f["newRow"]
    assert f["newRow"]["content"]["uri"].endswith("/" + old["path"]) and f["newRow"]["id"] != old["docId"]
    c.storage.fail_after_write = True
    with pytest.raises(Timeout):
        c.promote(f)
    c.promote(f)
    assert c.storage.writes == [(old["path"], old["generation"])]
    row = f["newRow"]
    c.index.docs[row["id"]] = {**row, "name": LIB.resource + "/branches/0/documents/" + row["id"]}
    assert not c.new_visible(f)
    c.index.hits.add(row["id"])
    c.index.docs[row["id"]]["parentDocumentId"] = row["id"]
    assert c.new_visible(f)
    c.index.docs[row["id"]]["parentDocumentId"] = "different-parent"
    with pytest.raises(VersionConflict):
        c.new_visible(f)
    assert old["docId"] in c.index.docs
    del c.index.docs[row["id"]]["parentDocumentId"]
    assert c.new_visible(f)
    c.delete_approved_source(f)
    c.delete_document_after_source(f)
    assert c.storage.blobs[old["path"]][0] == b"new bytes"
    assert not c.old_absent(f)
    c.index.hits.remove(old["docId"])
    assert c.old_absent(f)


def test_delete_keeps_parallel_replacement_and_other_references():
    c, old, uploaded, base, batch, fid = make(replacing=False)
    f = c.freeze(old, uploaded, base, batch, fid)
    c.index.docs["another"] = {**c.index.docs[old["docId"]], "id":"another"}
    with pytest.raises(VersionConflict):
        c.delete_approved_source(f)
    assert old["docId"] in c.index.docs
    del c.index.docs["another"]
    c.storage.rename_during_delete = True
    with pytest.raises(VersionConflict):
        c.delete_approved_source(f)
    assert c.storage.blobs[old["path"]][0] == b"concurrent content"
    assert old["docId"] in c.index.docs
    with pytest.raises(VersionConflict):
        c.delete_document_after_source(f)
    assert old["docId"] in c.index.docs and not c.old_absent(f)


def test_delete_refuses_changed_document_and_missing_backup():
    c, old, uploaded, base, batch, fid = make(replacing=False)
    f = c.freeze(old, uploaded, base, batch, fid)
    c.index.docs[old["docId"]]["aclInfo"] = {"readers":[]}
    with pytest.raises(VersionConflict):
        c.delete_approved_source(f)
    del c.index.docs[old["docId"]]["aclInfo"]
    del c.storage.blobs[f["archive"] + "/original"]
    with pytest.raises(VersionConflict):
        c.delete_approved_source(f)
    assert old["docId"] in c.index.docs


@pytest.mark.parametrize("change", [
    {"temporaryHold":True}, {"eventBasedHold":True}, {"metadata":{"monitor-import-hold":"external"}},
    {"retentionExpirationTime":"2999-12-31T00:00:00Z"},
    {"retention":{"mode":"Locked", "retainUntilTime":"2999-12-31T00:00:00Z"}},
])
def test_source_protection_set_after_approval_retains_both_objects(change):
    c, old, uploaded, base, batch, fid = make(replacing=False)
    frozen = c.freeze(old, uploaded, base, batch, fid)
    c.storage.blobs[old["path"]][1].update(change)
    with pytest.raises(VersionConflict):
        c.delete_approved_source(frozen)
    assert c.storage.metadata(old["path"])["generation"] == old["generation"]
    assert c.index.document(old["docId"])


def test_lost_source_delete_ack_and_delayed_search_hit_use_same_original_and_id():
    c, old, _, base, batch, fid = make(replacing=False)
    frozen = c.freeze(old, None, base, batch, fid)
    remove, calls = c.storage.delete, []
    def lose_ack(path, *, params, timeout):
        calls.append(dict(params))
        remove(path, params=params, timeout=timeout)
        raise ReadTimeout("local lost acknowledgement")
    c.storage.delete = lose_ack
    with pytest.raises(Timeout):
        c.delete_approved_source(frozen)
    assert c.index.document(old["docId"])
    c.delete_approved_source(frozen)
    assert calls == [{"ifGenerationMatch": old["generation"], "ifMetagenerationMatch": "1"}]
    c.delete_document_after_source(frozen)
    c.delete_document_after_source(frozen)  # Worker lost the index DELETE acknowledgement too.
    entry = {"old":old, "frozen":frozen, "stage":"completed"}
    assert not c.old_absent(frozen) and c.delete_observation(entry)["status"] == "running"
    c.index.hits.clear()
    assert c.old_absent(frozen) and c.delete_observation(entry) is None
    c.storage.seed(old["path"], b"new version")
    assert c.delete_observation(entry) == {"archivedOriginal": True}


def test_index_changed_after_source_delete_is_preserved_for_manual_reconciliation():
    c, old, _, base, batch, fid = make(replacing=False)
    frozen = c.freeze(old, None, base, batch, fid)
    c.delete_approved_source(frozen)
    c.index.docs[old["docId"]]["structData"]["title"] = "別資料"
    with pytest.raises(VersionConflict):
        c.delete_document_after_source(frozen)
    assert c.index.document(old["docId"])["structData"]["title"] == "別資料"
    assert c.storage.metadata(frozen["archive"] + "/original")


@pytest.mark.parametrize("side", ["source", "index"])
def test_index_delete_rechecks_the_target_after_recording_send_intent(side):
    c, old, _, base, batch, fid = make(replacing=False)
    frozen = c.freeze(old, None, base, batch, fid)
    c.delete_approved_source(frozen)
    def checkpoint():
        if side == "source":
            c.storage.seed(old["path"], b"new independent original")
        else:
            c.index.docs[old["docId"]]["structData"]["title"] = "別の資料"
        return True
    with pytest.raises(VersionConflict):
        c.delete_document_after_source(frozen, before_delete=checkpoint)
    assert c.index.document(old["docId"])
    if side == "source":
        assert c.storage.blobs[old["path"]][0] == b"new independent original"


@pytest.mark.parametrize("conflict", ["different-pages", "stale-list", "new-child"])
def test_index_list_disagreement_or_new_child_blocks_both_deletes(conflict):
    from app.domain.material_originals import OriginalIndex

    c, old, _, base, batch, fid = make(replacing=False)
    frozen = c.freeze(old, None, base, batch, fid)
    doc_id, path = old["docId"], old["path"]
    doc = c.index.document(doc_id)
    listing = OriginalIndex()
    listing[path] = {doc_id}
    def observe(metadata):
        listing.observe(LIB, path, doc["content"]["uri"], doc_id, metadata, (), valid_name=True, content=doc["content"])
    observe({"title":"別の名称"} if conflict == "stale-list" else doc["structData"])
    if conflict == "different-pages":
        observe({"title":"別の名称"})
    if conflict == "new-child":
        listing.parents_with_children.add(doc_id)
    c.references = lambda: listing
    with pytest.raises(VersionConflict):
        c.delete_approved_source(frozen)
    assert c.index.document(doc_id) == doc
    assert c.storage.metadata(path)["generation"] == old["generation"]


def test_different_name_and_scope_validation():
    c, old, uploaded, base, batch, fid = make(new_name="新版.pdf")
    f = c.freeze(old, uploaded, base, batch, fid)
    for change in ({"archive":"someone/else"}, {"newRow":None}, {"old":{**old, "docId":"other"}}):
        with pytest.raises(VersionConflict):
            c.assert_bound({**f, **change}, old, uploaded, base, batch, fid)
    c.promote(f)
    assert c.storage.writes == [(uploaded["targetPath"], "0")]
    assert c.storage.blobs[old["path"]][0] == b"original"
    row = f["newRow"]
    c.index.docs[row["id"]] = {**row, "name": "scoped-name"}
    c.index.hits.add(row["id"])
    c.delete_approved_source(f)
    assert c.storage.metadata(old["path"]) is None
    assert old["docId"] in c.index.docs
    c.delete_document_after_source(f)
    assert old["docId"] not in c.index.docs
    assert c.storage.blobs[uploaded["targetPath"]][0] == b"new bytes"


@pytest.mark.parametrize("new_name", [None, "新版.pdf"], ids=["same", "renamed"])
@pytest.mark.parametrize("when", ["before_review", "after_review"])
def test_replacement_never_promotes_over_protected_original(new_name, when):
    cloud, old, staged, base, op, fid = make(new_name=new_name)
    if when == "after_review":
        frozen = cloud.freeze(old, staged, base, op, fid)
    cloud.storage.blobs[old["path"]][1]["eventBasedHold"] = True
    if when == "before_review":
        with pytest.raises(VersionConflict, match="保護"):
            cloud.freeze(old, staged, base, op, fid)
    else:
        for action in (cloud.check_before_promotion, cloud.promote):
            with pytest.raises(VersionConflict, match="保護"):
                action(frozen)
    assert cloud.storage.blobs[old["path"]][0] == b"original"
    assert set(cloud.index.docs) == {old["docId"]}
    assert not cloud.storage.writes


def indexed_replacement(new_name=None):
    cloud, old, staged, base, op, fid = make(new_name=new_name)
    frozen = cloud.freeze(old, staged, base, op, fid)
    cloud.promote(frozen)
    new = frozen["newRow"]
    cloud.index.docs[new["id"]] = {**new, "name": LIB.resource + "/branches/0/documents/" + new["id"]}
    cloud.index.hits.add(new["id"])
    return cloud, frozen


def reference_candidate(cloud, frozen):
    class References(dict):
        parents_with_children = {frozen["newRow"]["id"]}
    indexed = References(cloud.references())
    cloud.references = lambda: indexed


@pytest.mark.parametrize("new_name", [None, "新版.pdf"], ids=["same", "renamed"])
def test_restore_cannot_replace_or_remove_new_source_while_candidate_has_children(new_name):
    cloud, frozen = indexed_replacement(new_name)
    reference_candidate(cloud, frozen)
    with pytest.raises(VersionConflict, match="親文書"):
        cloud.restore_source(frozen, old_cursor={})
    assert cloud.storage.blobs[frozen["staged"]["targetPath"]][0] == b"new bytes"
    assert set(cloud.index.docs) == {frozen["old"]["docId"], frozen["newRow"]["id"]}


def test_same_name_rechecks_hierarchy_after_restoration_source_approval_is_saved():
    cloud, frozen = indexed_replacement()
    write = cloud.storage.insert_original
    def checkpoint(path, mime, data, tags):
        generation = write(path, mime, data, tags)
        if path.endswith("/rollback-source.json"):
            reference_candidate(cloud, frozen)
        return generation
    cloud.storage.insert_original = checkpoint
    with pytest.raises(VersionConflict, match="親文書"):
        cloud.restore_source(frozen)
    assert cloud.storage.blobs[frozen["old"]["path"]][0] == b"new bytes"
    assert cloud.index.document(frozen["newRow"]["id"])


def test_same_name_restore_does_not_pair_archived_bytes_with_an_independently_revised_old_id():
    cloud, frozen = indexed_replacement()
    old = frozen["old"]
    cloud.index.docs[old["docId"]]["structData"]["title"] = "別に承認された資料"
    with pytest.raises(VersionConflict, match="登録内容"):
        cloud.restore_source(frozen)
    assert cloud.storage.blobs[old["path"]][0] == b"new bytes"
    assert set(cloud.index.docs) == {old["docId"], frozen["newRow"]["id"]}


def test_interrupted_in_place_restore_reuses_the_restored_bytes_and_rechecks_late_children():
    cloud, frozen = indexed_replacement()
    sent = []
    post = cloud.storage.http.post
    def lost(url, **kwargs):
        sent.append(url)
        assert post(url, **kwargs).status_code == 200
        raise ReadTimeout("lost rewrite acknowledgement")
    cloud.storage.http.post = lost
    with pytest.raises(ReadTimeout):
        cloud.restore_source(frozen)
    assert cloud.storage.blobs[frozen["old"]["path"]][0] == b"original"
    original_refs = cloud.references
    reference_candidate(cloud, frozen)
    with pytest.raises(VersionConflict, match="親文書"):
        cloud.restore_source(frozen)
    assert cloud.index.document(frozen["newRow"]["id"])
    cloud.references = original_refs
    restored, retained = cloud.restore_source(frozen)
    assert not cloud.remove_candidate(frozen, restored, retained, before_delete=lambda: True)
    assert len(sent) == 1


def test_rename_rechecks_new_children_after_recording_source_delete_intent():
    cloud, frozen = indexed_replacement("新版.pdf")
    restored, retained = cloud.restore_source(frozen)
    save = cloud.storage.save_receipt
    def add_child(path, value, generation, summary):
        won = save(path, value, generation, summary)
        if path.endswith("/withdrawing-source.json") and value["state"] == "sending":
            reference_candidate(cloud, frozen)
        return won
    cloud.storage.save_receipt = add_child
    with pytest.raises(VersionConflict, match="親文書"):
        cloud.remove_candidate(frozen, restored, retained, before_delete=lambda: True)
    assert cloud.storage.receipt(frozen["archive"] + "/withdrawing-source.json")[0]["state"] == "not_sent"
    assert cloud.storage.blobs[frozen["staged"]["targetPath"]][0] == b"new bytes"
    assert cloud.index.document(frozen["newRow"]["id"])


@pytest.mark.parametrize("new_name", [None, "新版.pdf"], ids=["same", "renamed"])
@pytest.mark.parametrize("side", ["child", "historic_hold", "old_search"])
def test_rollback_revalidates_both_ids_and_object_protection_after_index_intent(new_name, side):
    from app.domain.rag_versions import SearchObservationPending

    cloud, frozen = indexed_replacement(new_name)
    old, new = frozen["old"]["docId"], frozen["newRow"]["id"]
    path = frozen["staged"]["targetPath"]
    source = cloud.storage.metadata(path)
    cloud.storage.old_generations[(path, source["generation"])] = source
    restored, retained = cloud.restore_source(frozen)
    not_sent = []
    def checkpoint():
        if side == "child":
            reference_candidate(cloud, frozen)
        elif side == "historic_hold":
            source.update(temporaryHold=True, metageneration="2")
        else:
            cloud.index.hits.remove(old)
        return True
    with pytest.raises(SearchObservationPending if side == "old_search" else VersionConflict):
        cloud.remove_candidate(frozen, restored, retained, before_delete=checkpoint,
                               on_unsent=lambda: not_sent.append(True), old_cursor={})
    assert not_sent == [True]
    assert set(cloud.index.docs) == {old, new}
    assert cloud.storage.blobs[restored["path"]][0] == b"original"


def test_restore_observes_lost_conditional_source_and_index_ack_without_resending():
    cloud, frozen = indexed_replacement("新版.pdf")
    restored, retained = cloud.restore_source(frozen)
    ids, objects = [], []
    remove_object, remove_id = cloud.storage.http.delete, cloud.index.delete
    def lose_object(path, **args):
        objects.append(path)
        assert remove_object(path, **args).status_code == 204
        raise ReadTimeout("no GCS acknowledgement")
    def lose_id(key):
        ids.append(key)
        remove_id(key)
        raise Timeout("no Vertex acknowledgement")
    cloud.storage.http.delete = lose_object
    cloud.index.delete = lose_id
    with pytest.raises(ReadTimeout):
        cloud.remove_candidate(frozen, restored, retained, before_delete=lambda: True)
    assert set(cloud.index.docs) == {frozen["old"]["docId"], frozen["newRow"]["id"]}
    marker = []
    with pytest.raises(Timeout):
        cloud.remove_candidate(frozen, restored, retained, before_delete=lambda: marker.append(True) or True)
    assert marker == [True]
    assert cloud.remove_candidate(frozen, restored, retained, observe_only=True)
    assert objects == [frozen["staged"]["targetPath"]] and ids == [frozen["newRow"]["id"]]
    assert not cloud.restoration_visible(frozen, restored, retained)
    cloud.index.hits.remove(frozen["newRow"]["id"])
    assert cloud.restoration_visible(frozen, restored, retained)


def test_restore_does_not_adopt_a_source_removed_outside_the_request():
    cloud, frozen = indexed_replacement("新版.pdf")
    restored, retained = cloud.restore_source(frozen)
    del cloud.storage.blobs[frozen["staged"]["targetPath"]]
    with pytest.raises(VersionConflict, match="文書IDは保持"):
        cloud.remove_candidate(frozen, restored, retained, before_delete=lambda: True)
    assert cloud.index.document(frozen["newRow"]["id"])


def test_explicit_index_rejection_can_retry_without_deleting_the_new_original_twice():
    from requests import HTTPError, Response
    from app.repositories.material_mutations import IndexDeleteRejected

    cloud, frozen = indexed_replacement("新版.pdf")
    restored, retained = cloud.restore_source(frozen)
    new = frozen["newRow"]["id"]
    delete = cloud.index.delete
    sent = []
    def reject_once(doc_id):
        sent.append(doc_id)
        if len(sent) == 1:
            denial = Response()
            denial.status_code = 403
            raise HTTPError("forbidden", response=denial)
        delete(doc_id)
    cloud.index.delete = reject_once
    with pytest.raises(IndexDeleteRejected):
        cloud.remove_candidate(frozen, restored, retained, before_delete=lambda: True)
    assert cloud.storage.metadata(frozen["staged"]["targetPath"]) is None and cloud.index.document(new)
    assert not cloud.remove_candidate(frozen, restored, retained, before_delete=lambda: True)
    assert cloud.remove_candidate(frozen, restored, retained, observe_only=True)
    assert sent == [new, new] and cloud.index.document(frozen["old"]["docId"])


def test_rollback_with_a_live_candidate_requires_a_durable_index_dispatch_callback():
    cloud, frozen = indexed_replacement("新版.pdf")
    restored, retained = cloud.restore_source(frozen)
    with pytest.raises(VersionConflict, match="送信記録"):
        cloud.remove_candidate(frozen, restored, retained)
    assert cloud.storage.blobs[frozen["staged"]["targetPath"]][0] == b"new bytes"
    assert cloud.index.document(frozen["newRow"]["id"])


def test_candidate_appearing_at_final_preflight_cannot_be_deleted_without_an_intent():
    cloud, frozen = indexed_replacement()
    restored, retained = cloud.restore_source(frozen)
    new = frozen["newRow"]["id"]
    late = cloud.index.docs.pop(new)
    verify = cloud._rollback_pair
    def appear_after_initial_read(f, old_cursor):
        result = verify(f, old_cursor)
        cloud.index.docs[new] = late
        return result
    cloud._rollback_pair = appear_after_initial_read
    with pytest.raises(VersionConflict, match="送信記録"):
        cloud.remove_candidate(frozen, restored, retained)
    assert cloud.index.document(new) == late


def test_candidate_disappearing_during_intent_write_disarms_the_unsent_delete():
    cloud, frozen = indexed_replacement()
    restored, retained = cloud.restore_source(frozen)
    new = frozen["newRow"]["id"]
    not_sent = []
    def gone_before_dispatch():
        del cloud.index.docs[new]
        return True
    cloud.index.delete = lambda key: pytest.fail("no DELETE should be sent")
    assert cloud.remove_candidate(frozen, restored, retained, before_delete=gone_before_dispatch,
                                  on_unsent=lambda: not_sent.append(True))
    assert not_sent == [True]


def test_renamed_restore_recovers_only_its_exact_promoted_source_after_interrupted_receipt():
    cloud, old, staged, base, op, fid = make(new_name="新版.pdf")
    frozen = cloud.freeze(old, staged, base, op, fid)
    cloud.storage.fail_after_write = True
    with pytest.raises(Timeout):
        cloud.promote(frozen)
    assert cloud.storage.receipt(frozen["archive"] + "/installed.json")[0] is None
    restored, retained = cloud.restore_source(frozen)
    assert cloud.remove_candidate(frozen, restored, retained, before_delete=lambda: True)
    assert cloud.storage.metadata(staged["targetPath"]) is None
    assert cloud.storage.blobs[old["path"]][0] == b"original"
    assert set(cloud.index.docs) == {old["docId"]}


@pytest.mark.parametrize("status", [403, 404, 412])
def test_explicit_candidate_source_denial_keeps_index_even_if_source_later_disappears(status):
    cloud, frozen = indexed_replacement("新版.pdf")
    restored, retained = cloud.restore_source(frozen)
    cloud.storage.http.delete = lambda path, **kwargs: SimpleNamespace(status_code=status)
    with pytest.raises(VersionConflict):
        cloud.remove_candidate(frozen, restored, retained, before_delete=lambda: True)
    del cloud.storage.blobs[frozen["staged"]["targetPath"]]
    with pytest.raises(VersionConflict):
        cloud.remove_candidate(frozen, restored, retained, before_delete=lambda: True)
    assert cloud.index.document(frozen["newRow"]["id"])


def test_restore_rejects_changed_product_ownership_before_overwriting_same_name(lcs_files):
    cloud, old, staged, base, op, fid = lcs_files()
    frozen = cloud.freeze(old, staged, base, op, fid)
    cloud.promote(frozen)
    row = deepcopy(frozen["newRow"])
    row["name"] = LIB.resource + "/branches/0/documents/" + row["id"]
    cloud.index.docs[row["id"]] = row
    row["structData"]["source_ownership"]["provenance"]["source_id"] = "someone-else"
    with pytest.raises(VersionConflict):
        cloud.restore_source(frozen)
    assert cloud.storage.blobs[old["path"]][0] == b"new bytes"
    assert set(cloud.index.docs) == {old["docId"], row["id"]}


def test_legacy_restore_only_cleans_owned_source_after_candidate_disappears_from_search():
    from app.domain.rag_versions import SearchObservationPending

    cloud, frozen = indexed_replacement("新版.pdf")
    restored, retained = cloud.restore_source(frozen)
    old, new = frozen["old"]["docId"], frozen["newRow"]["id"]
    assert not cloud.remove_candidate(frozen, restored, retained, legacy_index_first=True)
    del cloud.index.docs[new]
    with pytest.raises(SearchObservationPending):
        cloud.remove_candidate(frozen, restored, retained, legacy_index_first=True)
    assert cloud.storage.blobs[frozen["staged"]["targetPath"]][0] == b"new bytes"
    cloud.index.hits.remove(new)
    assert cloud.remove_candidate(frozen, restored, retained, legacy_index_first=True)
    assert cloud.storage.metadata(frozen["staged"]["targetPath"]) is None
    assert set(cloud.index.docs) == {old}


@pytest.mark.parametrize("new_name", [None, "新版.pdf"], ids=["same", "renamed"])
@pytest.mark.parametrize("after_source", [False, True])
def test_replacement_rechecks_foreign_children_before_source_and_index(new_name, after_source):
    from app.domain.material_originals import OriginalIndex

    cloud, frozen = indexed_replacement(new_name)
    old, new = frozen["old"], frozen["newRow"]["id"]
    if after_source:
        cloud.delete_approved_source(frozen)
    def add_child():
        listing = OriginalIndex()
        listing.update(cloud.references())
        listing.parents_with_children.add(old["docId"])
        cloud.references = lambda: listing
        return True
    unsent = []
    with pytest.raises(VersionConflict, match="親文書"):
        if after_source:
            cloud.delete_document_after_source(frozen, before_delete=add_child, on_unsent=lambda: unsent.append(True))
        else:
            add_child()
            cloud.delete_approved_source(frozen)
    assert unsent == ([True] if after_source else [])
    assert set(cloud.index.docs) == {old["docId"], new}
    assert cloud.storage.blobs[frozen["staged"]["targetPath"]][0] == b"new bytes"
    if new_name and not after_source:
        assert cloud.storage.blobs[old["path"]][0] == b"original"


@pytest.mark.parametrize("new_name", [None, "新版.pdf"], ids=["same", "renamed"])
def test_replacement_rechecks_search_and_installed_generation_at_send(new_name):
    from app.domain.rag_versions import SearchObservationPending

    cloud, frozen = indexed_replacement(new_name)
    old, new = frozen["old"], frozen["newRow"]["id"]
    cloud.index.hits.remove(new)
    with pytest.raises(SearchObservationPending):
        cloud.delete_approved_source(frozen, successor_cursor={})
    assert cloud.storage.metadata(old["path"])
    cloud.index.hits.add(new)
    cloud.delete_approved_source(frozen)
    def concurrent_update():
        cloud.storage.seed(frozen["staged"]["targetPath"], b"another edition")
        return True
    with pytest.raises(VersionConflict):
        cloud.delete_document_after_source(frozen, before_delete=concurrent_update, successor_cursor={})
    assert set(cloud.index.docs) == {old["docId"], new}


def test_renamed_protection_after_promotion_keeps_both_ids_and_both_originals():
    cloud, frozen = indexed_replacement("新版.pdf")
    old = frozen["old"]
    cloud.storage.blobs[old["path"]][1]["retention"] = {"mode":"Locked", "retainUntilTime":"2999-12-31T00:00:00Z"}
    with pytest.raises(VersionConflict, match="保持期間"):
        cloud.delete_approved_source(frozen)
    assert {old["docId"], frozen["newRow"]["id"]} == set(cloud.index.docs)
    assert cloud.storage.blobs[old["path"]][0] == b"original"
    assert cloud.storage.blobs[frozen["staged"]["targetPath"]][0] == b"new bytes"


@pytest.mark.parametrize("dropped", [ReadTimeout("lost GCS acknowledgement"),
                                    ConnectionError(ProtocolError("connection aborted", RemoteDisconnected()))],
                         ids=["read-timeout", "remote-closed-before-response"])
def test_renamed_source_delete_lost_ack_is_observed_without_another_rpc(dropped):
    cloud, frozen = indexed_replacement("新版.pdf")
    old = frozen["old"]
    sent = []
    delete = cloud.storage.http.delete
    def lost(path, **kwargs):
        sent.append((path, kwargs["params"]))
        assert delete(path, **kwargs).status_code == 204
        raise dropped
    cloud.storage.http.delete = lost
    with pytest.raises(type(dropped)):
        cloud.delete_approved_source(frozen)
    assert cloud.index.document(old["docId"])
    cloud.delete_approved_source(frozen)
    with pytest.raises(VersionConflict, match="復元していません"):
        cloud.restore_source(frozen)
    cloud.delete_document_after_source(frozen, before_delete=lambda: True)
    assert sent == [(old["path"], {"ifGenerationMatch": old["generation"],
                                  "ifMetagenerationMatch": frozen["oldMetageneration"]})]
    assert set(cloud.index.docs) == {frozen["newRow"]["id"]}


def test_retirement_stops_if_approved_manifest_was_replaced_after_import():
    cloud, frozen = indexed_replacement("新版.pdf")
    old = frozen["old"]
    cloud.storage.seed(frozen["archive"] + "/manifest.jsonl", json.dumps(frozen["newRow"]).encode())
    with pytest.raises(VersionConflict, match="manifest"):
        cloud.delete_approved_source(frozen)
    assert cloud.storage.metadata(old["path"])["generation"] == old["generation"]
    assert cloud.index.document(old["docId"])


def test_rename_can_restore_archived_original_after_conditional_delete_before_index_send():
    cloud, frozen = indexed_replacement("新版.pdf")
    old = frozen["old"]
    cloud.delete_approved_source(frozen)
    assert cloud.storage.metadata(old["path"]) is None
    restored, preserved = cloud.restore_source(frozen)
    assert not preserved and restored["generation"] != old["generation"]
    assert cloud.storage.blobs[old["path"]][0] == b"original"
    assert cloud.index.document(old["docId"])
    assert cloud.remove_candidate(frozen, restored, preserved, before_delete=lambda: True) is False
    assert cloud.remove_candidate(frozen, restored, preserved, before_delete=lambda: True) is True
    cloud.index.hits.remove(frozen["newRow"]["id"])
    assert cloud.restoration_visible(frozen, restored, preserved)


def test_externally_removed_renamed_original_does_not_authorize_index_deletion_or_rollback():
    cloud, frozen = indexed_replacement("新版.pdf")
    old = frozen["old"]
    del cloud.storage.blobs[old["path"]]
    with pytest.raises(VersionConflict, match="削除要求も確認できません"):
        cloud.delete_approved_source(frozen)
    with pytest.raises(VersionConflict):
        cloud.delete_document_after_source(frozen)
    with pytest.raises(VersionConflict):
        cloud.restore_source(frozen)
    assert cloud.storage.metadata(old["path"]) is None
    assert set(cloud.index.docs) == {old["docId"], frozen["newRow"]["id"]}


@pytest.mark.parametrize("new_name", [None, "新版.pdf"], ids=["same", "renamed"])
def test_noncurrent_generation_newly_protected_before_index_send_is_kept(new_name):
    cloud, frozen = indexed_replacement(new_name)
    old = frozen["old"]
    key = (old["path"], old["generation"])
    previous = cloud.storage.receipt(frozen["archive"] + "/original.json")[0]["originalObject"]
    cloud.storage.old_generations[key] = previous
    cloud.delete_approved_source(frozen)
    def protect_old_generation():
        previous.update(temporaryHold=True, metageneration="2")
        return True
    with pytest.raises(VersionConflict, match="保護"):
        cloud.delete_document_after_source(frozen, before_delete=protect_old_generation)
    assert set(cloud.index.docs) == {old["docId"], frozen["newRow"]["id"]}
    assert cloud.storage.old_generations[key]["temporaryHold"] is True
    assert cloud.storage.blobs[frozen["staged"]["targetPath"]][0] == b"new bytes"


def test_parent_appears_while_renamed_source_dispatch_intent_is_saved():
    from app.domain.material_originals import OriginalIndex

    cloud, frozen = indexed_replacement("新版.pdf")
    old = frozen["old"]
    save = cloud.storage.save_receipt
    original_refs = cloud.references
    def add_child_after_sending(path, value, generation, summary):
        saved = save(path, value, generation, summary)
        if path.endswith("/retiring-source.json") and value["state"] == "sending":
            listing = OriginalIndex()
            listing.update(original_refs())
            listing.parents_with_children.add(old["docId"])
            cloud.references = lambda: listing
        return saved
    cloud.storage.save_receipt = add_child_after_sending
    with pytest.raises(VersionConflict, match="親文書"):
        cloud.delete_approved_source(frozen)
    assert cloud.storage.metadata(old["path"])["generation"] == old["generation"]
    assert cloud.storage.receipt(frozen["archive"] + "/retiring-source.json")[0]["state"] == "not_sent"
    cloud.references = original_refs
    del cloud.storage.blobs[old["path"]]
    with pytest.raises(VersionConflict):
        cloud.delete_approved_source(frozen)
    assert cloud.index.document(old["docId"])


def test_crash_after_renamed_source_intent_and_external_removal_requires_review():
    cloud, frozen = indexed_replacement("新版.pdf")
    old = frozen["old"]
    save = cloud.storage.save_receipt
    def crash(path, value, generation, summary):
        save(path, value, generation, summary)
        raise SystemExit("worker stopped immediately after recording intent")
    cloud.storage.save_receipt = crash
    with pytest.raises(SystemExit):
        cloud.delete_approved_source(frozen)
    assert cloud.storage.metadata(old["path"])
    cloud.storage.save_receipt = save
    del cloud.storage.blobs[old["path"]]
    with pytest.raises(VersionConflict):
        cloud.delete_approved_source(frozen)
    with pytest.raises(VersionConflict):
        cloud.restore_source(frozen)
    with pytest.raises(VersionConflict):
        cloud.delete_document_after_source(frozen)
    assert cloud.index.document(old["docId"])
    assert cloud.storage.metadata(old["path"]) is None


def test_rejected_source_delete_cannot_explain_a_later_external_disappearance():
    cloud, frozen = indexed_replacement("新版.pdf")
    old = frozen["old"]
    cloud.storage.http.delete = lambda *args, **kwargs: SimpleNamespace(status_code=403)
    with pytest.raises(VersionConflict, match="削除できません"):
        cloud.delete_approved_source(frozen)
    del cloud.storage.blobs[old["path"]]
    with pytest.raises(VersionConflict, match="削除要求も確認できません"):
        cloud.delete_approved_source(frozen)
    assert cloud.storage.receipt(frozen["archive"] + "/retired-source.json")[0] is None
    assert cloud.index.document(old["docId"])


def test_rename_explicit_gcs_404_after_preflight_keeps_old_index_across_retries():
    cloud, frozen = indexed_replacement("新版.pdf")
    old = frozen["old"]
    def not_found(path, **kwargs):
        del cloud.storage.blobs[path]
        return SimpleNamespace(status_code=404)
    cloud.storage.http.delete = not_found
    with pytest.raises(VersionConflict, match="この受付による削除を確認できません"):
        cloud.delete_approved_source(frozen)
    with pytest.raises(VersionConflict, match="削除要求も確認できません"):
        cloud.delete_approved_source(frozen)
    assert cloud.storage.receipt(frozen["archive"] + "/retired-source.json")[0] is None
    assert cloud.index.document(old["docId"])


@pytest.mark.parametrize("status,returned", [(403, None), (200, "999")])
def test_generation_metadata_read_never_treats_bad_permission_or_another_version_as_missing(status, returned):
    from requests import HTTPError
    from app.repositories.material_catalog import InventoryUnavailable

    path = LIB.folder + "/旧版.pdf"
    def get(url, *, params, timeout):
        assert params == {"generation": "17"}
        def check():
            if status == 403:
                raise HTTPError("forbidden")
        return SimpleNamespace(status_code=status, raise_for_status=check, json=lambda: {"name": path, "generation": returned})
    storage = MaterialStorage(SimpleNamespace(get=get), LIB)
    with pytest.raises((HTTPError, InventoryUnavailable)):
        storage.metadata(path, generation="17")


@pytest.mark.parametrize("new_name", [None, "新版.pdf"], ids=["same", "renamed"])
def test_index_first_legacy_cleanup_waits_for_exact_old_id_without_sending_delete(new_name):
    cloud, frozen = indexed_replacement(new_name)
    old, new = frozen["old"], frozen["newRow"]["id"]
    assert cloud.delete_approved_source(frozen, legacy_index_first=True, require_index_absent=True) is False
    assert set(cloud.index.docs) == {old["docId"], new}
    assert cloud.storage.metadata(old["path"])
    del cloud.index.docs[old["docId"]]
    cloud.delete_approved_source(frozen, legacy_index_first=True, require_index_absent=True)
    assert cloud.storage.blobs[frozen["staged"]["targetPath"]][0] == b"new bytes"
    if new_name:
        assert cloud.storage.metadata(old["path"]) is None


def test_fine_grained_acl_stops_before_creating_an_archive_or_mutating_business_data():
    c, old, uploaded, base, batch, fid = make()
    initial = deepcopy(c.storage.blobs)
    c.storage.uniform = False
    with pytest.raises(VersionConflict, match="閲覧範囲"):
        c.freeze(old, uploaded, base, batch, fid)
    assert c.storage.blobs == initial


def test_old_title_and_metageneration_are_verified_against_recovery_snapshot():
    c, old, uploaded, base, batch, fid = make(replacing=False)
    frozen = c.freeze(old, uploaded, base, batch, fid)
    with pytest.raises(VersionConflict):
        c.delete_approved_source({**frozen, "oldTitle":"another title"})
    c.storage.blobs[old["path"]][1]["metageneration"] = "2"
    with pytest.raises(VersionConflict):
        c.delete_approved_source(frozen)
    assert old["docId"] in c.index.docs

def test_recovery_restores_pinned_old_bytes_and_checks_actual_index_and_search_identity():
    cloud, old, uploaded, base, op, fid = make()
    cloud.storage.blobs[old["path"]][1]["metadata"] = {"owner":"team"}
    f = cloud.freeze(old, uploaded, base, op, fid)
    cloud.promote(f)
    row = f["newRow"]
    cloud.index.docs[row["id"]] = {**row, "name": LIB.resource + "/branches/0/documents/" + row["id"]}
    cloud.index.hits.add(row["id"])
    restored, kept = cloud.restore_source(f)
    assert not kept and restored["generation"] != old["generation"]
    assert cloud.storage.blobs[old["path"]][0] == b"original"
    assert cloud.storage.metadata(old["path"])["metadata"] == {"owner":"team"}
    assert cloud.restore_source(f) == (restored, False)
    assert not cloud.remove_candidate(f, restored, kept, before_delete=lambda: True)
    assert cloud.remove_candidate(f, restored, kept, before_delete=lambda: True)
    assert not cloud.restoration_visible(f, restored, kept)
    cloud.index.hits.remove(row["id"])
    assert cloud.restoration_visible(f, restored, kept)
    assert set(cloud.index.docs) == {old["docId"]}


@pytest.mark.parametrize("new_name", [None, "新版.pdf"])
def test_recovery_keeps_foreign_original_and_never_deletes_foreign_candidate(new_name):
    cloud, old, uploaded, base, op, fid = make(new_name=new_name)
    f = cloud.freeze(old, uploaded, base, op, fid)
    cloud.promote(f)
    generation = cloud.storage.seed(old["path"], b"external write", {"team":"external"})
    restored, kept = cloud.restore_source(f)
    assert kept and restored["generation"] == generation
    assert cloud.storage.blobs[old["path"]][0] == b"external write"
    if new_name:
        cloud.storage.seed(f["staged"]["targetPath"], b"other target")
        with pytest.raises(VersionConflict):
            cloud.remove_candidate(f, restored, kept, before_delete=lambda: True)
        assert cloud.storage.blobs[f["staged"]["targetPath"]][0] == b"other target"
    else:
        assert cloud.remove_candidate(f, restored, kept, before_delete=lambda: True)
        assert cloud.restoration_visible(f, restored, kept)


def test_renamed_replacement_with_searchable_new_version_can_keep_concurrently_changed_original():
    cloud, old, uploaded, base, op, fid = make(new_name="別名.pdf")
    f = cloud.freeze(old, uploaded, base, op, fid)
    cloud.promote(f)
    candidate = f["newRow"]
    cloud.index.docs[candidate["id"]] = {**candidate, "name": LIB.resource + "/branches/0/documents/" + candidate["id"]}
    cloud.index.hits.add(candidate["id"])
    assert cloud.new_visible(f)
    new_generation = cloud.storage.seed(old["path"], b"external write", {"team": "other"})
    with pytest.raises(VersionConflict, match="変更されています"):
        cloud.delete_approved_source(f)
    assert set(cloud.index.docs) == {old["docId"], candidate["id"]}
    restored, preserved = cloud.restore_source(f)
    assert preserved and restored["generation"] == new_generation
    assert cloud.remove_candidate(f, restored, preserved, before_delete=lambda: True) is False
    assert cloud.remove_candidate(f, restored, preserved, before_delete=lambda: True) is True
    assert not cloud.restoration_visible(f, restored, preserved)
    cloud.index.hits.remove(candidate["id"])
    assert cloud.restoration_visible(f, restored, preserved)
    assert set(cloud.index.docs) == {old["docId"]}
    assert cloud.storage.metadata(uploaded["targetPath"]) is None
    assert cloud.storage.metadata(old["path"])["generation"] == new_generation
    assert cloud.storage.blobs[old["path"]][0] == b"external write"
    cloud.storage.seed(old["path"], b"changed after restoration")
    with pytest.raises(VersionConflict):
        cloud.restoration_visible(f, restored, preserved)


def test_status_checks_validate_local_binding_and_cutover_rechecks_archived_inputs():
    cloud, old, uploaded, base, op, fid = make()
    frozen = cloud.freeze(old, uploaded, base, op, fid)
    del cloud.storage.blobs[frozen["archive"] + "/original.json"]
    cloud.assert_bound(frozen, old, uploaded, base, op, fid)
    with pytest.raises(VersionConflict, match="復旧情報"):
        cloud.check_before_promotion(frozen)


def test_renamed_cutover_keeps_new_external_generation_after_index_retired_old_id():
    cloud, old, uploaded, base, op, fid = make(new_name="別名.pdf")
    frozen = cloud.freeze(old, uploaded, base, op, fid)
    cloud.promote(frozen)
    new = frozen["newRow"]
    cloud.index.docs[new["id"]] = {**new, "name": "scoped-name"}
    cloud.index.hits.add(new["id"])
    cloud.delete_approved_source(frozen)
    cloud.delete_document_after_source(frozen)
    generation = cloud.storage.seed(old["path"], b"updated by librarian")
    with pytest.raises(VersionConflict):
        cloud.delete_approved_source(frozen)
    assert not cloud.retained_after_delete(frozen)  # old search hit is still present
    cloud.index.hits.remove(old["docId"])
    cloud.index.hits.remove(new["id"])
    assert not cloud.retained_after_delete(frozen)
    cloud.index.hits.add(new["id"])
    assert cloud.retained_after_delete(frozen)
    assert set(cloud.index.docs) == {new["id"]}
    assert cloud.storage.metadata(old["path"])["generation"] == generation
    assert cloud.storage.blobs[old["path"]][0] == b"updated by librarian"


def test_completed_delete_can_retain_a_new_original_with_its_own_registration():
    cloud, old, _, base, operation, file_id = make(replacing=False)
    frozen = cloud.freeze(old, None, base, operation, file_id)
    other = cloud.index.document(old["docId"])
    cloud.delete_approved_source(frozen)
    cloud.delete_document_after_source(frozen)
    generation = cloud.storage.seed(old["path"], b"newly registered file")
    other.update(id="new-business-id", name=LIB.resource + "/branches/0/documents/new-business-id")
    cloud.index.docs[other["id"]] = other
    cloud.index.hits.add(other["id"])
    assert not cloud.retained_after_delete(frozen)
    cloud.index.hits.remove(old["docId"])
    assert cloud.retained_after_delete(frozen)
    row = {"old": old, "stage": "completed", "frozen": frozen, "keptConcurrentSource": True}
    assert cloud.delete_observation(row) is None
    assert cloud.storage.metadata(old["path"])["generation"] == generation
    assert set(cloud.index.docs) == cloud.index.hits == {other["id"]}


def test_restore_does_not_overwrite_out_of_band_header_change_on_installed_bytes():
    cloud, old, uploaded, base, op, fid = make()
    frozen = cloud.freeze(old, uploaded, base, op, fid)
    cloud.promote(frozen)
    metadata = cloud.storage.blobs[old["path"]][1]
    metadata.update(metageneration="2", contentDisposition="inline; filename=updated.pdf")
    with pytest.raises(VersionConflict):
        cloud.restore_source(frozen)
    assert cloud.storage.blobs[old["path"]][0] == b"new bytes"
    assert cloud.storage.metadata(old["path"])["contentDisposition"] == "inline; filename=updated.pdf"


def test_same_logical_edition_preserves_raw_old_path_through_index_and_manifest():
    from app.services.material_manifests import encode_registration_manifest
    c, old, uploaded, base, batch, fid = make(replacing=True)
    raw_uploaded = uploaded["relativePath"].replace(".pdf",".PDF")
    old_uri = uploaded["uri"]
    staged_path = old_uri.split("/",3)[-1].rsplit("/",1)[0] + "/" + raw_uploaded
    uploaded.update(relativePath=raw_uploaded, uri=f"gs://{LIB.bucket}/{staged_path}", targetPath=old["path"],
                    generation=c.storage.seed(staged_path,b"new bytes"))
    frozen = c.freeze(old, uploaded, base, batch, fid)
    c.assert_bound(frozen, old, uploaded, base, batch, fid)
    row = json.loads(encode_registration_manifest([frozen["newRow"]]))
    assert row["content"]["uri"] == f"gs://{LIB.bucket}/{old['path']}"
    assert row["structData"]["source_filename"] == old["path"].split("/")[-1]
    c.promote(frozen)
    assert LIB.folder+"/"+raw_uploaded not in c.storage.blobs


def test_old_index_citation_already_belongs_to_another_document_before_promotion():
    from app.domain.material_paths import IndexedPaths, comparison_path, MaterialPathConflict
    c, old, staged, base, batch, fid = make(new_name="Future.pdf")
    frozen = c.freeze(old, staged, base, batch, fid)
    refs = IndexedPaths()
    refs[old["path"]] = {old["docId"]}
    refs.citations[comparison_path(staged["targetPath"])] = {(LIB.folder+"/unrelated.pdf", "other-id")}
    c.references = lambda: refs
    with pytest.raises(MaterialPathConflict):
        c.promote(frozen)
    assert not c.storage.metadata(staged["targetPath"])


@pytest.fixture
def lcs_files(monkeypatch):
    import sys
    from app.services.material_manifests import build_registration_row

    lib = next(lib for lib in CATALOG.values() if lib.bu == "lcs")
    monkeypatch.setattr(sys.modules[__name__], "LIB", lib)

    def make_lcs(*, replacing=True):
        cloud, old, uploaded, base, op, fid = make(replacing=replacing)
        previous = {"targetPath": old["path"], "sha256": sha256(b"original").hexdigest(), "status": "uploaded"}
        row = build_registration_row(lib, previous, old["path"], source_generation=old["generation"],
                                     legacy_ownership_fields=True)
        provenance = row["structData"]["source_ownership"]["provenance"]
        provenance.update(source_id=old["docId"], doc_id=old["docId"])
        cloud.index.docs[old["docId"]].update(content=row["content"], structData=row["structData"])
        return cloud, old, uploaded, base, op, fid

    return make_lcs


def test_current_lcs_replacement_compacts_only_the_new_manifest(lcs_files):
    cloud, old, staged, base, op, fid = lcs_files()
    frozen = cloud.freeze(old, staged, base, op, fid)
    archive = frozen["archive"]
    manifest, _ = cloud.storage.receipt(archive + "/manifest.jsonl")
    assert manifest == frozen["newRow"]
    assert "owner" not in manifest["structData"]["source_ownership"]
    assert "related_entities" not in manifest["structData"]["source_ownership"]
    saved, _ = cloud.storage.receipt(archive + "/original.json")
    assert saved["document"]["structData"]["source_ownership"]["owner"] is None
    assert saved["document"]["structData"]["source_ownership"]["related_entities"] == []

    cloud.assert_bound(frozen, old, staged, base, op, fid)
    cloud.promote(frozen)
    remote = deepcopy(manifest)
    remote["structData"]["source_ownership"]["related_entities"] = []
    cloud.index.docs[manifest["id"]] = {**remote, "name": "new"}
    cloud.index.hits.add(manifest["id"])
    assert cloud.new_visible(frozen)
    cloud.delete_approved_source(frozen)
    cloud.delete_document_after_source(frozen)
    cloud.index.hits.remove(old["docId"])
    assert cloud.old_absent(frozen)


def test_historical_lcs_consent_replays_original_bytes_and_resumes_partial_freeze(lcs_files, monkeypatch):
    from app.repositories import material_mutations
    from app.services.material_replacement_metadata import replacement_metadata

    cloud, old, staged, base, op, fid = lcs_files()
    with monkeypatch.context() as legacy:
        legacy.setattr(material_mutations, "replacement_metadata", lambda lib, item, doc, **kw:
                      replacement_metadata(lib, item, doc, legacy_ownership_fields=True))
        frozen = cloud.freeze(old, staged, base, op, fid)
    assert frozen["newRow"]["structData"]["source_ownership"]["owner"] is None
    review = deepcopy(frozen["metadataReview"])
    archives = deepcopy(cloud.storage.blobs)
    envelope = cloud.index.docs[old["docId"]]["structData"]["source_ownership"]
    del envelope["owner"], envelope["related_entities"]
    assert cloud.freeze(old, staged, base, op, fid) == frozen
    assert cloud.storage.blobs == archives

    for has_binding in (True, False):
        check = deepcopy(frozen)
        if not has_binding:
            del check["metadataBinding"]
        cloud.assert_bound(check, old, staged, base, op, fid)
        cloud.check_before_promotion(check)
        assert check["metadataReview"] == review
        check["metadataReview"]["digest"] = "0" * 64
        with pytest.raises(VersionConflict):
            cloud.assert_bound(check, old, staged, base, op, fid)
    cloud.promote(frozen)
    restored, kept = cloud.restore_source(frozen)
    assert not kept
    envelope.update(owner=None, related_entities=[])
    assert cloud.restoration_visible(frozen, restored, kept)


def test_legacy_restore_proof_survives_changed_wire_shape_only(lcs_files):
    from app.domain.rag_versions import digest
    from app.repositories.material_mutations import checksum_fields, json_bytes

    cloud, old, staged, base, op, fid = lcs_files()
    frozen = cloud.freeze(old, staged, base, op, fid)
    cloud.promote(frozen)
    restored, _ = cloud.restore_source(frozen)
    doc = cloud.index.docs[old["docId"]]
    del doc["structData"]["source_ownership"]["related_entities"]
    current = cloud.storage.metadata(restored["path"])
    # Historical worker saw one optional field omitted, so it marked the live
    # document as retained and pinned its exact GET shape before interruption.
    proof = {"source": restored, "metageneration": current["metageneration"],
             "checksum": checksum_fields(current), "documentDigest": digest(document_fields(doc))}
    path = frozen["archive"] + "/restored-" + digest(proof) + ".json"
    cloud.storage.seed(path, json_bytes(proof))
    del doc["structData"]["source_ownership"]["owner"]
    assert cloud.restoration_visible(frozen, restored, True)
    doc["structData"]["source_scope"] = "another-scope"
    with pytest.raises(VersionConflict):
        cloud.restoration_visible(frozen, restored, True)


def test_lcs_deletion_accepts_absent_optional_fields_and_fences_actual_changes(lcs_files):
    cloud, old, staged, base, op, fid = lcs_files(replacing=False)
    frozen = cloud.freeze(old, staged, base, op, fid)
    doc = cloud.index.docs[old["docId"]]
    meta = doc["structData"]
    envelope = meta["source_ownership"]
    del envelope["owner"], envelope["related_entities"]
    for field, name, value in [(meta, "source_generation", "901"), (meta, "space_id", "misw"),
                               (envelope, "owner", {"role":"owner"}), (envelope, "related_entities", ["product"]),
                               (doc, "aclInfo", {"readers":[]}), (doc, "schemaId", "different")]:
        previous = deepcopy(field)
        field[name] = value
        with pytest.raises(VersionConflict):
            cloud.delete_approved_source(frozen)
        assert old["docId"] in cloud.index.docs
        # Preserve nested dict references used by the next case.
        if name in previous:
            field[name] = previous[name]
        else:
            del field[name]
    cloud.delete_approved_source(frozen)
    cloud.delete_document_after_source(frozen)
    assert cloud.storage.metadata(old["path"]) is None
    cloud.index.hits.remove(old["docId"])
    assert cloud.old_absent(frozen)
