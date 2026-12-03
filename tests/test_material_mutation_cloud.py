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
        assert params["ifGenerationMatch"] == "0"
        assert not self.metadata(target)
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
