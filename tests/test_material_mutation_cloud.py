from copy import deepcopy
from hashlib import sha256
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from requests import Timeout

from app.domain.rag_versions import VersionConflict
from app.repositories.material_catalog import CATALOG
from app.repositories.material_mutations import MutationCloud, document_fields
from app.services.material_upload_batches import paths


LIB = next(lib for lib in CATALOG.values() if lib.bu == "misw")


class Storage:
    """Model GCS object generations and the ambiguous post-write acknowledgement."""
    def __init__(self):
        self.blobs = {}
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

    def metadata(self, path):
        return deepcopy(self.blobs.get(path, (None, None))[1])

    def receipt(self, path):
        record = self.blobs.get(path)
        return (json.loads(record[0]), record[1]["generation"]) if record else (None, "0")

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
        if self.metadata(path)["generation"] != guard:
            return SimpleNamespace(status_code=412)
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

    def searchable(self, row):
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
    with pytest.raises(VersionConflict):
        c.new_visible(f)
    assert old["docId"] in c.index.docs
    del c.index.docs[row["id"]]["parentDocumentId"]
    assert c.new_visible(f)
    c.remove_old_doc(f)
    c.remove_old_source(f)
    assert c.storage.blobs[old["path"]][0] == b"new bytes"
    assert not c.old_absent(f)
    c.index.hits.remove(old["docId"])
    assert c.old_absent(f)


def test_delete_keeps_parallel_replacement_and_other_references():
    c, old, uploaded, base, batch, fid = make(replacing=False)
    f = c.freeze(old, uploaded, base, batch, fid)
    c.index.docs["another"] = {**c.index.docs[old["docId"]], "id":"another"}
    with pytest.raises(VersionConflict):
        c.remove_old_doc(f)
    assert old["docId"] in c.index.docs
    del c.index.docs["another"]
    c.remove_old_doc(f)
    c.storage.rename_during_delete = True
    with pytest.raises(VersionConflict):
        c.remove_old_source(f)
    assert c.storage.blobs[old["path"]][0] == b"concurrent content"
    with pytest.raises(VersionConflict):
        c.old_absent(f)


def test_delete_refuses_changed_document_and_missing_backup():
    c, old, uploaded, base, batch, fid = make(replacing=False)
    f = c.freeze(old, uploaded, base, batch, fid)
    c.index.docs[old["docId"]]["aclInfo"] = {"readers":[]}
    with pytest.raises(VersionConflict):
        c.remove_old_doc(f)
    del c.index.docs[old["docId"]]["aclInfo"]
    del c.storage.blobs[f["archive"] + "/original"]
    with pytest.raises(VersionConflict):
        c.remove_old_doc(f)
    assert old["docId"] in c.index.docs


def test_different_name_and_scope_validation():
    c, old, uploaded, base, batch, fid = make(new_name="新版.pdf")
    f = c.freeze(old, uploaded, base, batch, fid)
    for change in ({"archive":"someone/else"}, {"newRow":None}, {"old":{**old, "docId":"other"}}):
        with pytest.raises(VersionConflict):
            c.assert_bound({**f, **change}, old, uploaded, base, batch, fid)
    c.promote(f)
    assert c.storage.writes == [(uploaded["targetPath"], "0")]
    assert c.storage.blobs[old["path"]][0] == b"original"
    c.remove_old_doc(f)
    c.remove_old_source(f)
    assert c.storage.metadata(old["path"]) is None
    assert c.storage.blobs[uploaded["targetPath"]][0] == b"new bytes"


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
        c.remove_old_doc({**frozen, "oldTitle":"another title"})
    c.storage.blobs[old["path"]][1]["metageneration"] = "2"
    with pytest.raises(VersionConflict):
        c.remove_old_doc(frozen)
    assert old["docId"] in c.index.docs

def test_recovery_restores_pinned_old_bytes_and_checks_actual_index_and_search_identity():
    cloud, old, uploaded, base, op, fid = make()
    cloud.storage.blobs[old["path"]][1]["metadata"] = {"owner":"team"}
    f = cloud.freeze(old, uploaded, base, op, fid)
    cloud.promote(f)
    row = f["newRow"]
    cloud.index.docs[row["id"]] = {**row, "name":"scoped-name"}
    cloud.index.hits.add(row["id"])
    restored, kept = cloud.restore_source(f)
    assert not kept and restored["generation"] != old["generation"]
    assert cloud.storage.blobs[old["path"]][0] == b"original"
    assert cloud.storage.metadata(old["path"])["metadata"] == {"owner":"team"}
    assert cloud.restore_source(f) == (restored, False)
    assert not cloud.remove_candidate(f, restored, kept)
    assert cloud.remove_candidate(f, restored, kept)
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
            cloud.remove_candidate(f, restored, kept)
        assert cloud.storage.blobs[f["staged"]["targetPath"]][0] == b"other target"
    else:
        assert cloud.remove_candidate(f, restored, kept)
        assert cloud.restoration_visible(f, restored, kept)


def test_renamed_replacement_with_searchable_new_version_can_keep_concurrently_changed_original():
    cloud, old, uploaded, base, op, fid = make(new_name="別名.pdf")
    f = cloud.freeze(old, uploaded, base, op, fid)
    cloud.promote(f)
    candidate = f["newRow"]
    cloud.index.docs[candidate["id"]] = {**candidate, "name": "scoped-name"}
    cloud.index.hits.add(candidate["id"])
    assert cloud.new_visible(f)
    new_generation = cloud.storage.seed(old["path"], b"external write", {"team": "other"})
    with pytest.raises(VersionConflict, match="変更されています"):
        cloud.remove_old_doc(f)
    assert set(cloud.index.docs) == {old["docId"], candidate["id"]}
    restored, preserved = cloud.restore_source(f)
    assert preserved and restored["generation"] == new_generation
    assert cloud.remove_candidate(f, restored, preserved) is False
    assert cloud.remove_candidate(f, restored, preserved) is True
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
    cloud.remove_old_doc(frozen)
    generation = cloud.storage.seed(old["path"], b"updated by librarian")
    with pytest.raises(VersionConflict):
        cloud.remove_old_source(frozen)
    assert not cloud.retained_after_delete(frozen)  # old search hit is still present
    cloud.index.hits.remove(old["docId"])
    cloud.index.hits.remove(new["id"])
    assert not cloud.retained_after_delete(frozen)
    cloud.index.hits.add(new["id"])
    assert cloud.retained_after_delete(frozen)
    assert set(cloud.index.docs) == {new["id"]}
    assert cloud.storage.metadata(old["path"])["generation"] == generation
    assert cloud.storage.blobs[old["path"]][0] == b"updated by librarian"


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
    cloud.remove_old_doc(frozen)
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
            cloud.remove_old_doc(frozen)
        assert old["docId"] in cloud.index.docs
        # Preserve nested dict references used by the next case.
        if name in previous:
            field[name] = previous[name]
        else:
            del field[name]
    cloud.remove_old_doc(frozen)
    cloud.remove_old_source(frozen)
    assert cloud.storage.metadata(old["path"]) is None
    cloud.index.hits.remove(old["docId"])
    assert cloud.old_absent(frozen)
