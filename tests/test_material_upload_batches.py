from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from hashlib import sha256
from threading import Lock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from requests import ConnectionError

from app.repositories.material_catalog import CATALOG
from app.routers.materials import material_uploads, router
from app.security.auth import AdminIdentity, require_admin
from app.services import material_upload_batches as batches
from app.settings import Settings, get_settings


class MemoryStorage:
    def __init__(self):
        self.data = {}
        self.receipts = {}
        self.index = {}
        self.lock = Lock()
        self.fail_ack = False

    def receipt(self, path):
        with self.lock:
            return deepcopy(self.receipts.get(path, (None, "0")))

    def save_receipt(self, path, value, generation, summary):
        with self.lock:
            if self.receipts.get(path, (None, "0"))[1] != generation:
                return False
            self.receipts[path] = (deepcopy(value), str(int(generation) + 1))
            return True

    def recent_receipts(self, prefix, limit, cursor):
        return [(k, batches.summary(v[0])) for k,v in self.receipts.items() if k.startswith(prefix)][:limit], ""

    def existing_upload(self, path, data, tags):
        with self.lock:
            if path not in self.data:
                return None
            return self.data[path] == (data, tags), "2"

    def insert_original(self, path, mime, data, tags):
        with self.lock:
            if path in self.data and self.data[path] != (data, tags):
                return None
            self.data[path] = (data, tags)
            if self.fail_ack:
                self.fail_ack = False
                raise ConnectionError("simulated failure after bytes were persisted")
            return "2"

    def metadata(self, path):
        return {"generation": "2"} if path in self.data else None

    def check_old(self, old):
        return (old["docId"] in self.index.get(old["path"], set()) and self.metadata(old["path"])
                and old["generation"] == "2")


BU = "misw"
LIB = next(lib for lib in CATALOG.values() if lib.bu == BU)
ROOT = f"/api/admin/materials/{LIB.id}/uploads"
JAPANESE = "文書".encode()


@pytest.fixture
def setup(monkeypatch):
    store = MemoryStorage()
    monkeypatch.setattr(batches, "MaterialStorage", lambda http, lib: store)
    monkeypatch.setattr(batches.MaterialCatalog, "_scan", lambda *_args, index: (store.index if index else store.data, True, False))
    app = FastAPI()
    app.include_router(router)
    cfg = Settings(_env_file=None, material_storage_upload_enabled=True, material_mutations_enabled=True)
    app.dependency_overrides[material_uploads] = lambda: batches.MaterialUploadBatches(
        sessions=nullcontext, allow_replacement_uploads=cfg.material_mutations_enabled)
    app.dependency_overrides[get_settings] = lambda: cfg
    app.dependency_overrides[require_admin] = lambda: AdminIdentity("admin@example.com", "iap", True)
    return TestClient(app), store, cfg


def plan(*names, mode="add", old=None):
    files = [{"fileId": str(uuid4()), "relativePath": name, "size": len(JAPANESE),
              "sha256": sha256(JAPANESE).hexdigest()} for name in names]
    if old:
        files[0]["old"] = old
    return {"batchId": str(uuid4()), "mode": mode, "prefix": LIB.folder, "files": files}


def put(client, request, index=0, data=JAPANESE):
    url = ROOT + "/" + request["batchId"] + "/files/" + request["files"][index]["fileId"]
    return client.put(url, params={"bu": BU}, headers={"content-type": "application/octet-stream"}, content=data)


def create(client, request):
    return client.post(ROOT, params={"bu": BU}, json=request)


def test_reopen_lost_ack_retry_concurrent_files_and_history(setup):
    client, store, _ = setup
    request = plan("nested/日本語.txt", "another.txt", "third.txt")
    assert create(client, request).json()["state"] == "uploading"
    store.fail_ack = True
    assert put(client, request).status_code == 503
    batch_url = ROOT + "/" + request["batchId"]
    assert client.get(batch_url, params={"bu": BU}).json()["files"][0]["status"] == "failed"
    receipt = create(client, request).json()
    assert receipt["files"][0]["status"] == "failed"
    with ThreadPoolExecutor(2) as pool:
        assert all(r.status_code == 200 for r in pool.map(lambda i: put(client, request, i), range(3)))
    result = client.get(batch_url, params={"bu": BU}).json()
    assert result["state"] == "awaiting_confirmation"
    assert len(store.data) == 3
    assert all(f["status"] == "uploaded" and f["generation"] == "2" and "error" not in f for f in result["files"])
    assert put(client, request).json() == result
    assert put(client, request, data=b"wrong").status_code == 409
    assert client.get(ROOT, params={"bu": BU}).json()["batches"][0]["uploadedCount"] == 3
    assert create(client, dict(request, prefix=LIB.folder + "/elsewhere")).status_code == 409
    assert client.get(batch_url, params={"bu": "lcs"}).status_code == 404
    client.app.dependency_overrides[require_admin] = lambda: AdminIdentity("other@example.com", "iap", True)
    assert client.get(batch_url, params={"bu": BU}).status_code == 404
    assert not client.get(ROOT, params={"bu": BU}).json()["batches"]
    assert put(client, request).status_code == 404
    # Different administrator / same batch+file IDs must never adopt another's object.
    assert create(client, request).status_code == 200
    assert put(client, request).status_code == 409


def test_conflict_or_invalid_file_leaves_existing_bytes_intact(setup):
    client, store, _ = setup
    request = plan("taken.txt", "renamed.pdf")
    store.data[LIB.folder + "/taken.txt"] = (b"original", {})
    assert create(client, request).status_code == 200
    assert put(client, request, 0).status_code == 409
    assert put(client, request, 1).status_code == 400
    assert store.data == {LIB.folder + "/taken.txt": (b"original", {})}


def test_replacement_verifies_live_pair_and_stages_same_name_outside_business_directory(setup):
    client, store, _ = setup
    path = LIB.folder + "/sub/旧版.txt"
    old = {"docId": "old-id", "path": path, "generation": "2"}
    request = plan("旧版.txt", mode="replace", old=old)
    store.data[path] = (b"old", {})
    store.index[path] = {"old-id", "second"}
    assert create(client, request).status_code == 409
    store.index[path] = {"old-id"}
    assert create(client, request).status_code == 200
    store.index.clear()
    assert put(client, request).status_code == 409
    assert store.data == {path: (b"old", {})}
    store.index[path] = {"old-id"}
    result = put(client, request).json()
    assert result["state"] == "awaiting_confirmation"
    file = result["files"][0]
    assert file["targetPath"] == path and file["old"] == old
    assert not file["uri"].startswith(f"gs://{LIB.bucket}/{LIB.folder}/")
    assert store.data[path] == (b"old", {}) and store.index == {path: {"old-id"}}
    assert len(store.data) == 2


def test_add_only_release_rejects_new_and_previous_replacement_uploads(setup):
    client, store, cfg = setup
    path = LIB.folder + "/sub/旧版.txt"
    old = {"docId": "old-id", "path": path, "generation": "2"}
    previous = plan("新版.txt", mode="replace", old=old)
    store.data[path] = (b"old", {})
    store.index[path] = {"old-id"}
    assert create(client, previous).is_success
    cfg.material_mutations_enabled = False
    assert create(client, plan("新版.txt", mode="replace", old=old)).status_code == 409
    assert put(client, previous).status_code == 409
    assert list(store.data) == [path]


@pytest.mark.parametrize("paths", [("../x.txt",),("x/../file.txt",),("x/.hidden.txt",),
                                   ("x/a.txt", "x/A.txt"),("/etc/x.txt",),("manifest.jsonl",),
                                   ("n/../new.txt",),("dir//file.txt",)])
def test_scope_and_duplicate_validation(setup, paths):
    client, store, _ = setup
    assert create(client, plan(*paths)).status_code in {400, 409}
    assert not store.receipts and not store.data


def test_disabled_is_default_and_rejects_reads_and_writes(setup):
    client, store, cfg = setup
    assert not Settings(_env_file=None).material_storage_upload_enabled
    cfg.material_storage_upload_enabled = False
    assert not client.get("/api/admin/materials/libraries", params={"bu": BU}).json()["uploadEnabled"]
    assert create(client, plan("a.txt")).status_code == 403
    assert client.get(ROOT, params={"bu": BU}).status_code == 403
    assert not store.receipts


def test_wire_writes_are_create_only_and_verify_persisted_identity():
    import base64
    from hashlib import md5
    from types import SimpleNamespace

    from app.repositories.material_storage import MaterialStorage

    name = LIB.folder + "/日本.txt"
    tags = {"monitor-owner": "A", "sha256": sha256(JAPANESE).hexdigest()}
    stored = {"name": name, "md5Hash": base64.b64encode(md5(JAPANESE).digest()).decode(),
              "generation": "77", "size": str(len(JAPANESE)), "metadata": tags.copy()}

    def post(url, params, headers, data, timeout):
        assert url.endswith("/upload/storage/v1/b/" + LIB.bucket + "/o")
        assert params == {"uploadType": "multipart", "ifGenerationMatch": "0"}
        assert "multipart/related" in headers["Content-Type"] and JAPANESE in data
        return SimpleNamespace(status_code=412)

    http = SimpleNamespace(post=post)
    http.get = lambda url, **kwargs: SimpleNamespace(status_code=200, json=lambda: stored,
                                                       raise_for_status=lambda: None)
    storage = MaterialStorage(http, LIB)
    assert storage.insert_original(name, "text/plain", JAPANESE, tags) == "77"
    stored["metadata"]["monitor-owner"] = "B"
    assert storage.insert_original(name, "text/plain", JAPANESE, tags) is None


def test_wire_old_reference_rejects_wrong_id_uri_branch_library_or_generation():
    from types import SimpleNamespace

    from app.repositories.material_storage import MaterialStorage

    path = LIB.folder + "/旧.txt"
    old = {"path": path, "docId": "edition-2025", "generation": "8"}
    object_data = {"name": path, "generation": "8"}
    expected = {"id": old["docId"], "name": LIB.resource + "/branches/0/documents/" + old["docId"],
                "content": {"uri": f"gs://{LIB.bucket}/{path}"}}
    doc = deepcopy(expected)

    def get(url, **kwargs):
        payload = doc if "discoveryengine" in url else object_data
        return SimpleNamespace(status_code=200, json=lambda: payload, raise_for_status=lambda: None)

    storage = MaterialStorage(SimpleNamespace(get=get), LIB)
    assert storage.check_old(old)
    for replacement in [{"id": "wrong-id"}, {"content": {"uri": "gs://elsewhere/x.txt"}},
                        {"name": expected["name"].replace("/branches/0/", "/branches/another/")},
                        {"name": expected["name"].replace(LIB.id, "other-store")}]:
        doc = dict(expected, **replacement)
        assert not storage.check_old(old)
    doc = expected
    object_data["generation"] = "9"
    assert not storage.check_old(old)


@pytest.mark.parametrize("field", ["targetPath", "bu", "_owner", "library", "batchId", "state"])
def test_changed_receipt_cannot_redirect_uploads(setup, field):
    client, store, _ = setup
    request = plan("normal.txt")
    assert create(client, request).status_code == 200
    receipt, _ = next(iter(store.receipts.values()))
    if field == "targetPath":
        receipt["files"][0][field] = "other_library/anything.txt"
    else:
        receipt[field] = "other"
    assert put(client, request).status_code == 409
    assert create(client, request).status_code == 409
    assert not store.data


def test_history_orders_across_gcs_pages_paginates_and_reads_zero_receipt_bodies():
    from types import SimpleNamespace

    from app.repositories.material_storage import MaterialStorage

    prefix = "operator/batches/"
    items = [{"name": f"{prefix}{n:03}.json", "updated": str(100 + (n * 7 % 25)),
              "metadata": {"monitor-summary": MaterialStorage._pack({"i": n})}} for n in range(25)]
    calls = []

    def get(url, params, timeout):
        assert url.endswith("/o") and "alt" not in params and params["delimiter"] == "/"
        calls.append(params)
        page = {"items": items[13:]} if "pageToken" in params else {"items": items[:13], "nextPageToken": "more"}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: page)

    store = MaterialStorage(SimpleNamespace(get=get), LIB)
    first, token = store.recent_receipts(prefix, 20, "")
    rest, last = store.recent_receipts(prefix, 20, token)
    assert token and not last and len(first) == 20 and len(rest) == 5 and len(calls) == 4
    assert [name for name, _ in first + rest] == [i["name"] for i in sorted(items, key=lambda i:i["updated"], reverse=True)]
    with pytest.raises(ValueError):
        store.recent_receipts("other/batches/", 20, token)


def exclude(client, request, index=0):
    url = ROOT + "/" + request["batchId"] + "/files/" + request["files"][index]["fileId"] + "/exclude"
    return client.post(url, params={"bu": BU})


def test_skip_only_failed_files_preserves_partial_success_and_failed_evidence(setup):
    client, store, _ = setup
    request = plan("save.txt", "taken.txt", "invalid.pdf")
    store.data[LIB.folder + "/taken.txt"] = (b"original", {})
    assert create(client, request).status_code == 200
    assert exclude(client, request).status_code == 409
    assert put(client, request).status_code == 200
    assert exclude(client, request).status_code == 409
    collision = put(client, request, 1)
    invalid = put(client, request, 2)
    assert (collision.status_code, invalid.status_code) == (409, 400)
    partial = exclude(client, request, 1).json()
    assert partial["state"] == "partial"
    result = exclude(client, request, 2).json()
    assert result["state"] == "awaiting_confirmation"
    assert result["files"][1]["error"] == collision.json()["detail"]
    assert result["files"][2]["error"] == invalid.json()["detail"]
    assert [row["status"] for row in result["files"]] == ["uploaded", "excluded", "excluded"]
    assert put(client, request, 1).status_code == 409
    assert exclude(client, request, 2).json() == result
    assert create(client, request).json() == result
    assert len(store.data) == 2 and store.data[LIB.folder + "/taken.txt"] == (b"original", {})
    stats = client.get(ROOT, params={"bu": BU}).json()["batches"][0]
    assert (stats["uploadedCount"], stats["excludedCount"], stats["fileCount"]) == (1, 2, 3)


def test_all_excluded_never_waits_for_registration_and_uncertain_response_cannot_be_excluded(setup):
    client, store, _ = setup
    request = plan("wrong.pdf")
    assert create(client, request).status_code == 200
    assert put(client, request).status_code == 400
    assert exclude(client, request).json()["state"] == "closed"
    request = plan("uncertain.txt")
    assert create(client, request).status_code == 200
    store.fail_ack = True
    assert put(client, request).status_code == 503
    assert exclude(client, request).status_code == 409
    assert put(client, request).json()["state"] == "awaiting_confirmation"


def test_exclusion_cannot_overtake_inflight_same_file_retry(setup, monkeypatch):
    from threading import Event
    client, store, _ = setup
    request = plan("conflict.txt")
    store.data[LIB.folder + "/conflict.txt"] = (b"original", {})
    assert create(client, request).status_code == 200
    assert put(client, request).status_code == 409
    waiting, finish = Event(), Event()
    original = store.insert_original

    def held(*args):
        waiting.set()
        assert finish.wait(10)
        return original(*args)

    monkeypatch.setattr(store, "insert_original", held)
    with ThreadPoolExecutor(1) as pool:
        retry = pool.submit(put, client, request)
        try:
            assert waiting.wait(10)
            assert exclude(client, request).status_code == 409
        finally:
            finish.set()
        assert retry.result().status_code == 409
    assert exclude(client, request).json()["state"] == "closed"


def test_text_byte_limit_checked_before_creating_batch(setup):
    client, store, _ = setup
    request = plan("large.TXT")
    request["files"][0]["size"] = 2_500_001
    assert create(client, request).status_code == 400
    assert not store.receipts and not store.data


def test_conclusive_foreign_collision_resolves_previous_unknown_write(setup, monkeypatch):
    client, store, _ = setup
    request = plan("keep.txt", "collision.txt")
    assert create(client, request).status_code == 200
    assert put(client, request).status_code == 200
    original = store.insert_original
    def unavailable(*args):
        raise ConnectionError("upload result unknown")
    monkeypatch.setattr(store, "insert_original", unavailable)
    assert put(client, request, 1).status_code == 503
    assert exclude(client, request, 1).status_code == 409
    monkeypatch.setattr(store, "insert_original", original)
    store.data[LIB.folder + "/collision.txt"] = (b"someone else", {})
    assert put(client, request, 1).status_code == 409
    assert exclude(client, request, 1).json()["state"] == "awaiting_confirmation"
    assert store.data[LIB.folder + "/collision.txt"] == (b"someone else", {})


def test_lost_staging_ack_can_recover_verified_object_after_old_reference_changed(setup):
    client, store, _ = setup
    path = LIB.folder + "/old.txt"
    old = {"path": path, "docId": "old-id", "generation": "2"}
    request = plan("new.txt", mode="replace", old=old)
    store.data[path] = (b"old", {})
    store.index[path] = {"old-id"}
    assert create(client, request).status_code == 200
    store.fail_ack = True
    assert put(client, request).status_code == 503
    assert exclude(client, request).status_code == 409
    store.index[path] = {"changed-outside-monitor"}
    before = deepcopy(store.data)
    result = put(client, request).json()
    assert result["state"] == "awaiting_confirmation"
    assert result["files"][0]["old"] == old
    assert store.data == before and store.index[path] == {"changed-outside-monitor"}


@pytest.mark.parametrize("first,second", [("Guide.txt","guide.TXT"), ("手引/ガイド.txt","手引/カ\u3099イド.txt")])
def test_two_distinct_receipts_collide_on_citation_spelling_without_overwriting(setup, first, second):
    client, store, _ = setup
    one, two = plan(first), plan(second)
    assert create(client, one).is_success and create(client, two).is_success
    assert put(client, one).is_success
    response = put(client, two)
    assert response.status_code == 409
    assert first in response.json()["detail"]
    assert set(store.data) == {LIB.folder + "/" + first}
    assert put(client, one).is_success


def test_concurrent_uploads_to_equivalent_paths_leave_one_business_original(setup):
    client, store, _ = setup
    one, other = plan("Folder/Guide.txt"), plan("folder/guide.TXT")
    for request in (one, other):
        assert create(client, request).is_success
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda r: put(client, r), (one, other)))
    assert sorted(r.status_code for r in results) == [200, 409]
    assert len(store.data) == 1
    loser = (one, other)[next(i for i, r in enumerate(results) if r.status_code == 409)]
    assert put(client, loser).status_code == 409
    independent = plan("other/guide.txt")
    assert create(client, independent).is_success and put(client, independent).is_success
    assert len(store.data) == 2


def test_custom_index_link_conflicts_even_when_the_original_has_a_different_path(setup):
    from app.domain.material_paths import IndexedPaths, comparison_path
    client, store, _ = setup
    source = LIB.folder + "/archived/Guide.txt"
    cited = LIB.folder + "/引用/Guide.txt"
    store.index = IndexedPaths()
    store.index[source] = {"archived-id"}
    store.index.citations[comparison_path(cited)] = {(source, "archived-id")}
    request = plan("引用/guide.TXT")
    assert create(client, request).is_success
    response = put(client, request)
    assert response.status_code == 409 and "SharePoint" in response.json()["detail"]
    assert not store.data


def test_equivalent_replacement_keeps_original_spelling_in_new_and_legacy_receipts(setup):
    client, store, _ = setup
    original = LIB.folder + "/カ\u3099イト.TXT"
    incoming = "ガイト.txt"
    store.data[original] = (b"old", {})
    store.index[original] = {"legacy"}
    request = plan(incoming, mode="replace", old={"path": original, "docId":"legacy", "generation":"2"})
    created = create(client, request)
    assert created.json()["files"][0]["targetPath"] == original
    uploaded = put(client, request)
    row = uploaded.json()["files"][0]
    assert row["targetPath"] == original and row["relativePath"] == incoming and row["uri"].endswith("/"+incoming)
    stored_path = next(k for k in store.receipts if "/batches/" in k)
    saved, version = store.receipt(stored_path)
    saved["files"][0]["targetPath"] = LIB.folder + "/" + incoming
    assert store.save_receipt(stored_path, saved, version, batches.summary(saved))
    replay = create(client, request)
    assert replay.is_success and replay.json()["files"][0]["targetPath"] == original
    assert store.receipt(stored_path)[0]["files"][0]["targetPath"] != original


def test_new_upload_and_renamed_cutover_share_the_custom_citation_lock(setup, monkeypatch):
    from threading import Event
    from types import SimpleNamespace
    from urllib.parse import quote
    from app.domain.material_paths import MISW_SHAREPOINT_PATH, MaterialPathConflict
    from app.services.material_mutations import MaterialMutations

    client, store, _ = setup
    add = plan("published/Guide.txt")
    assert create(client, add).is_success
    entered, finish = Event(), Event()
    insert = store.insert_original
    def pause(*args):
        entered.set()
        assert finish.wait(10)
        return insert(*args)
    monkeypatch.setattr(store, "insert_original", pause)
    row = {"fileId": str(uuid4()), "stage": "promoting",
           "old": {"path":LIB.folder+"/original/previous.txt", "docId":"old-id"},
           "uploaded": {"targetPath":LIB.folder+"/original/guide.txt"},
           "frozen":{"newRow":{"structData":{"url":"https://365terumo.sharepoint.com"+
                                          quote(MISW_SHAREPOINT_PATH+LIB.folder+"/published/guide.TXT")}}}}
    service, cloud, receipt = MaterialMutations(), SimpleNamespace(storage=store), {"operationId":str(uuid4())}
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(put, client, add)
        try:
            assert entered.wait(10)
            with pytest.raises(MaterialPathConflict):
                service.reserve(cloud, LIB, "another@example.invalid", receipt, row)
        finally:
            service.release(cloud, LIB, "another@example.invalid", receipt, row)
            finish.set()
        assert pending.result().is_success


@pytest.mark.parametrize("write_reached_storage", [False, True])
def test_owner_resumes_an_interrupted_destination_claim_without_another_receipt_stealing_it(setup, monkeypatch, write_reached_storage):
    client, store, _ = setup
    first, other = plan("ガイド.txt"), plan("カ\u3099イト\u3099.TXT")
    for request in (first, other):
        assert create(client, request).is_success
    insert = store.insert_original
    class ProcessStopped(RuntimeError):
        pass
    def stop(*args):
        if write_reached_storage:
            insert(*args)
        raise ProcessStopped("local worker exited")
    monkeypatch.setattr(store, "insert_original", stop)
    with pytest.raises(ProcessStopped):
        put(client, first)
    assert bool(store.data) == write_reached_storage
    now = batches.time()
    monkeypatch.setattr(batches, "time", lambda: now+1000)
    before = deepcopy(store.data)
    rejected = put(client, other)
    assert rejected.status_code == 409 and "@" not in rejected.json()["detail"]
    assert first["batchId"] not in rejected.json()["detail"] and store.data == before
    monkeypatch.setattr(store, "insert_original", insert)
    assert create(client, first).json()["batchId"] == first["batchId"]
    saved = put(client, first)
    assert saved.is_success and saved.json()["files"][0]["generation"] == "2"
    assert len(store.data) == 1 and put(client, first).is_success
    assert put(client, other).status_code == 409
