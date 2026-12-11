"""Tests for paginated delete preview, GCS-only unregistered delete, BU-wide recent updates, IAP updatedAt, and favicon."""
from contextlib import nullcontext
from datetime import datetime, timezone
from hashlib import sha256
import json
from types import SimpleNamespace
from urllib.parse import unquote

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.domain.material_originals import manifest_fingerprint
from app.main import app as main_app
from app.repositories.iap_queue import public as iap_public
from app.repositories.material_catalog import CATALOG, MaterialCatalog
from app.routers.materials import (
    material_catalog, material_mutations, material_registrations, material_uploads, optional_user_directory, router,
)
from app.security.auth import require_admin
from app.services.material_upload_batches import StoredOwner
from app.settings import Settings, get_settings


LIB = CATALOG["misw-product-base_1795660923957"]
ROOT = LIB.folder


def obj(name, generation="101", metageneration="1", size="2048", **extra):
    return {
        "name": f"{ROOT}/{name}",
        "generation": generation,
        "metageneration": metageneration,
        "size": size,
        **extra,
    }


def doc(name, doc_id, generation="101"):
    uri = f"gs://{LIB.bucket}/{ROOT}/{name}"
    return {
        "id": doc_id,
        "name": f"{LIB.resource}/branches/0/documents/{doc_id}",
        "content": {"uri": uri, "mimeType": "application/pdf"},
        "structData": {
            "space_id": LIB.bu,
            "source_relative_path": f"{ROOT}/{name}",
            "source_generation": generation,
        },
    }


class FakeHttp:
    def __init__(self, delete_status=204, stream_body=b"%PDF-1.4 sample", get_status=200):
        self.delete_status = delete_status
        self.stream_body = stream_body
        self.get_status = get_status
        self.deleted_calls = []
        self.posted_audit = []
        self.posted_folders = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def close(self):
        self.closed = True

    def get(self, url, params=None, stream=False, timeout=None):
        if params and params.get("alt") == "media":
            status = self.get_status
            body = self.stream_body

            class _Resp:
                status_code = status
                headers = {"Content-Length": str(len(body))}

                def raise_for_status(self):
                    if self.status_code >= 400:
                        raise RuntimeError(f"HTTP {self.status_code}")

                def iter_content(self, chunk_size=65536):
                    yield body

                def close(self):
                    pass

            return _Resp()
        if params and "prefix" in params:
            return SimpleNamespace(status_code=200, json=lambda: {"items": []}, raise_for_status=lambda: None)
        return SimpleNamespace(status_code=404, json=lambda: {}, raise_for_status=lambda: None)

    def delete(self, url, params=None, timeout=None):
        self.deleted_calls.append((url, params))
        return SimpleNamespace(status_code=self.delete_status)

    def post(self, url, params=None, data=None, headers=None, timeout=None):
        if headers and headers.get("Content-Type") == "application/x-directory":
            self.posted_folders.append((params["name"], params.get("ifGenerationMatch")))
            return SimpleNamespace(status_code=200, raise_for_status=lambda: None)
        self.posted_audit.append((params["name"], json.loads(data.decode("utf-8"))))
        return SimpleNamespace(status_code=200)


class StubCatalog(MaterialCatalog):
    def __init__(self, objects, documents, http=None, receipt_facts=None):
        self.http = http or FakeHttp()
        super().__init__(sessions=lambda: self.http, clock=lambda: 0)
        self._obj_list = objects
        self._doc_list = documents
        self._receipt_facts = receipt_facts or {}

    def _objects(self, http, library, prefix, token, *, directory=False):
        if prefix.startswith("_monitor_uploads/"):
            return {"items": []}
        if directory:
            matched = [it for it in self._obj_list if it["name"].startswith(prefix)]
            return {"items": matched, "prefixes": []}
        return {"items": [it for it in self._obj_list if it["name"].startswith(prefix)]}

    def _documents(self, http, library, token):
        return {"documents": self._doc_list}

    def _receipt_rows(self, lib, rows, tags, *, targeted=False):
        return {r["path"]: self._receipt_facts.get(r["path"], []) for r in rows}


def test_delete_preview_expands_folders_without_20_file_cap_and_classifies_items():
    objects = [
        obj("folderA/reg.pdf", generation="201"),
        obj("folderA/sub/unreg.xlsx", generation="202"),
        obj("folderA/held.pdf", generation="203", temporaryHold=True),
        *(obj(f"bulk/doc_{i:02d}.pdf", generation=str(300 + i)) for i in range(25)),
    ]
    documents = [doc("folderA/reg.pdf", "doc-reg-01", generation="201")]
    catalog = StubCatalog(objects, documents)

    preview = catalog.delete_preview(
        LIB,
        paths=[f"{ROOT}/folderA/reg.pdf"],
        folders=[f"{ROOT}/folderA", f"{ROOT}/bulk", f"{ROOT}/empty_dir"],
    )

    assert preview["emptyFolders"] == [f"{ROOT}/empty_dir"]
    by_path = {item["path"]: item for item in preview["files"]}
    assert len(by_path) == 28  # 3 in folderA + 25 in bulk (no 20-file limit!)

    reg = by_path[f"{ROOT}/folderA/reg.pdf"]
    assert reg["kind"] == "registered" and reg["deletable"] is True
    assert reg["docId"] == "doc-reg-01" and len(reg["deleteSelection"]) == 64

    unreg = by_path[f"{ROOT}/folderA/sub/unreg.xlsx"]
    assert unreg["kind"] == "gcs_only" and unreg["deletable"] is True and unreg["generation"] == "202"

    held = by_path[f"{ROOT}/folderA/held.pdf"]
    assert held["kind"] == "blocked" and held["deletable"] is False and "保護" in held["reason"]

    for i in range(25):
        item = by_path[f"{ROOT}/bulk/doc_{i:02d}.pdf"]
        assert item["kind"] == "gcs_only" and item["deletable"] is True


def test_delete_unregistered_deletes_gcs_only_writes_audit_and_refuses_registered_files():
    http = FakeHttp(delete_status=204)
    objects = [
        obj("unreg.pdf", generation="401"),
        obj("reg.pdf", generation="402"),
        obj("changed.pdf", generation="409"),
    ]
    documents = [doc("reg.pdf", "doc-reg-02", generation="402")]
    catalog = StubCatalog(objects, documents, http=http)

    result = catalog.delete_unregistered(
        LIB,
        "admin@tc.terumo.co.jp",
        [
            {"path": f"{ROOT}/unreg.pdf", "generation": "401"},
            {"path": f"{ROOT}/reg.pdf", "generation": "402"},
            {"path": f"{ROOT}/changed.pdf", "generation": "403"},
        ],
    )

    assert len(result["deleted"]) == 1
    assert result["deleted"][0]["path"] == f"{ROOT}/unreg.pdf"
    assert len(http.deleted_calls) == 1
    assert unquote(http.deleted_calls[0][0]).endswith(f"/{ROOT}/unreg.pdf")
    assert http.deleted_calls[0][1] == {"ifGenerationMatch": "401"}

    failed_by_path = {f["path"]: f["error"] for f in result["failed"]}
    assert "RAG検索に登録" in failed_by_path[f"{ROOT}/reg.pdf"]
    assert "GCSバージョン" in failed_by_path[f"{ROOT}/changed.pdf"]

    assert len(http.posted_audit) == 1
    audit_name, audit_body = http.posted_audit[0]
    assert f"_monitor_uploads/v1/{LIB.bu}/{LIB.id}/gcs-deletes/" in audit_name
    assert audit_body["action"] == "delete" and audit_body["actor"] == "admin@tc.terumo.co.jp"


def test_delete_preview_and_unregistered_routes_enforce_mutation_flag():
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(email="admin@tc.terumo.co.jp")
    catalog = StubCatalog([obj("draft.pdf", generation="501")], [])
    app.dependency_overrides[material_catalog] = lambda: catalog

    app.dependency_overrides[get_settings] = lambda: Settings(
        material_storage_upload_enabled=True,
        material_mutations_enabled=False,
    )
    client = TestClient(app)
    resp = client.post(
        f"/api/admin/materials/{LIB.id}/delete-preview",
        params={"bu": LIB.bu},
        json={"paths": [f"{ROOT}/draft.pdf"], "folders": []},
    )
    assert resp.status_code == 403

    app.dependency_overrides[get_settings] = lambda: Settings(
        material_storage_upload_enabled=True,
        material_mutations_enabled=True,
    )
    resp = client.post(
        f"/api/admin/materials/{LIB.id}/delete-preview",
        params={"bu": LIB.bu},
        json={"paths": [f"{ROOT}/draft.pdf"], "folders": []},
    )
    assert resp.status_code == 200
    assert resp.json()["files"][0]["kind"] == "gcs_only"

    bad = client.post(
        f"/api/admin/materials/{LIB.id}/delete-unregistered",
        params={"bu": LIB.bu},
        json={"confirmed": False, "files": [{"path": f"{ROOT}/draft.pdf", "generation": "501"}]},
    )
    assert bad.status_code == 400

    ok = client.post(
        f"/api/admin/materials/{LIB.id}/delete-unregistered",
        params={"bu": LIB.bu},
        json={"confirmed": True, "files": [{"path": f"{ROOT}/draft.pdf", "generation": "501"}]},
    )
    assert ok.status_code == 200
    assert len(ok.json()["deleted"]) == 1


def test_recent_updates_aggregates_all_libraries_in_bu_sorted_newest_first():
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(email="admin@tc.terumo.co.jp")
    app.dependency_overrides[get_settings] = lambda: Settings(
        material_storage_upload_enabled=True,
        material_registration_enabled=True,
        material_mutations_enabled=True,
    )
    bid = "11111111-1111-4111-8111-111111111111"
    oid = "22222222-2222-4222-8222-222222222222"

    lcs_libs = [lib for lib in CATALOG.values() if lib.bu == "lcs"]
    pb_id = next(lib.id for lib in lcs_libs if lib.folder == "product_base")
    pk_id = next(lib.id for lib in lcs_libs if lib.folder == "product_knowledge")

    class StubUploads:
        def list(self, lib, actor, token):
            if lib.id == pb_id:
                return {"batches": [{"batchId": bid, "updatedAt": "2026-12-10T01:00:00Z"}]}
            return {"batches": []}

        def get(self, lib, actor, batch_id):
            return {
                "batchId": str(batch_id), "mode": "add", "state": "awaiting_confirmation",
                "updatedAt": "2026-12-10T01:00:00Z",
                "files": [{"fileId": "f1", "targetPath": "product_base/a.pdf", "status": "uploaded"}],
            }

    class StubRegs:
        def get(self, lib, actor, batch_id, read_only=True):
            return {
                "batchId": str(batch_id), "state": "completed", "updatedAt": "2026-12-10T01:05:00Z",
                "files": [{"fileId": "f1", "status": "verified"}],
            }

        def list_existing(self, lib, actor, token):
            return {"receipts": []}

    class StubMuts:
        def list(self, lib, actor, token):
            if lib.id == pk_id:
                return {"operations": [{"operationId": oid, "updatedAt": "2026-12-10T02:00:00Z"}]}
            return {"operations": []}

        def get(self, lib, actor, op_id):
            return {
                "operationId": str(op_id), "action": "delete", "state": "completed",
                "updatedAt": "2026-12-10T02:00:00Z",
                "files": [{"path": "product_knowledge/old.pdf", "status": "completed"}],
            }

    class StubCat:
        def list_gcs_deletes(self, lib, *, limit=15):
            if lib.id == pb_id:
                return [{
                    "id": "g1", "updatedAt": "2026-12-10T03:00:00Z", "state": "completed",
                    "files": [{"path": "product_base/unreg.xlsx", "name": "unreg.xlsx", "status": "deleted", "error": ""}],
                }]
            return []

    app.dependency_overrides[material_catalog] = StubCat
    app.dependency_overrides[material_uploads] = StubUploads
    app.dependency_overrides[material_registrations] = StubRegs
    app.dependency_overrides[material_mutations] = StubMuts
    app.dependency_overrides[optional_user_directory] = lambda: None

    client = TestClient(app)
    resp = client.get("/api/admin/materials/recent-updates", params={"bu": "lcs"})
    assert resp.status_code == 200
    entries = resp.json()["entries"]
    assert [e["id"] for e in entries] == ["gcs-delete:g1", f"mutation:{oid}", f"upload:{bid}"]
    assert entries[0]["action"] == "delete" and entries[0]["libraryFolder"] == "product_base"
    assert entries[1]["action"] == "delete" and entries[1]["libraryFolder"] == "product_knowledge"
    assert entries[2]["action"] == "add" and entries[2]["files"][0]["status"] == "verified"


def test_recent_updates_aggregates_across_admins_with_unmasked_names():
    app = FastAPI()
    app.include_router(router)
    admin_a = "aoki@tc.terumo.co.jp"
    admin_b = "yamada@tc.terumo.co.jp"
    digest_a = sha256(admin_a.encode()).hexdigest()
    digest_b = sha256(admin_b.encode()).hexdigest()
    bid_a = "11111111-1111-4111-8111-111111111111"
    bid_b = "33333333-3333-4333-8333-333333333333"
    lcs_libs = [lib for lib in CATALOG.values() if lib.bu == "lcs"]
    pb_id = next(lib.id for lib in lcs_libs if lib.folder == "product_base")

    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(email=admin_a)
    app.dependency_overrides[get_settings] = lambda: Settings(
        material_storage_upload_enabled=True,
        material_registration_enabled=True,
        material_mutations_enabled=True,
        monitor_admin_allowlist=f"{admin_a},{admin_b}",
    )

    class StubDir:
        def list_users(self, *, include_inactive=True, include_deleted=True):
            return [
                {"email": admin_a, "name": "青木 太郎"},
                {"email": admin_b, "name": "山田 花子"},
            ]

    class StubUploads:
        def list(self, lib, actor, token):
            if lib.id != pb_id:
                return {"batches": []}
            if isinstance(actor, StoredOwner) and actor.digest == digest_b:
                return {"batches": [{"batchId": bid_b, "updatedAt": "2026-12-10T04:00:00Z"}]}
            if actor == admin_a:
                return {"batches": [{"batchId": bid_a, "updatedAt": "2026-12-10T03:00:00Z"}]}
            return {"batches": []}

        def get(self, lib, actor, batch_id):
            if str(batch_id) == bid_b:
                return {
                    "batchId": bid_b, "mode": "add", "state": "awaiting_confirmation",
                    "updatedAt": "2026-12-10T04:00:00Z",
                    "files": [{"fileId": "f2", "targetPath": "product_base/b.pdf", "status": "uploaded"}],
                }
            return {
                "batchId": bid_a, "mode": "add", "state": "closed",
                "updatedAt": "2026-12-10T03:00:00Z",
                "files": [{"fileId": "f1", "targetPath": "product_base/a.pdf", "status": "excluded"}],
            }

    class StubRegs:
        def get_stored(self, lib, actor, batch_id, existing_only=False):
            return {"batchId": str(batch_id), "state": "not_started", "files": []}

        def get(self, *args, **kwargs):
            raise AssertionError("recent_updates should prefer get_stored over live get")

        def list_existing(self, lib, actor, token):
            return {"receipts": []}

    class StubMuts:
        def get_stored(self, lib, actor, op_id):
            raise AssertionError("no mutations expected")

        def get(self, *args, **kwargs):
            raise AssertionError("recent_updates should prefer get_stored over live get")

        def list(self, lib, actor, token):
            return {"operations": []}

    class StubCat:
        def list_owners(self, lib):
            return [digest_a, digest_b] if lib.id == pb_id else []

        def list_gcs_deletes(self, lib, *, limit=15):
            if lib.id == pb_id:
                return [{
                    "id": "g2", "updatedAt": "2026-12-10T05:00:00Z", "state": "completed",
                    "actor": admin_b,
                    "files": [{"path": "product_base/del.xlsx", "name": "del.xlsx", "status": "deleted", "error": ""}],
                }]
            return []

    app.dependency_overrides[material_catalog] = StubCat
    app.dependency_overrides[material_uploads] = StubUploads
    app.dependency_overrides[material_registrations] = StubRegs
    app.dependency_overrides[material_mutations] = StubMuts
    app.dependency_overrides[optional_user_directory] = StubDir

    client = TestClient(app)
    resp = client.get("/api/admin/materials/recent-updates", params={"bu": "lcs"})
    assert resp.status_code == 200
    entries = resp.json()["entries"]
    assert [e["id"] for e in entries] == ["gcs-delete:g2", f"upload:{bid_b}", f"upload:{bid_a}"]
    assert entries[0]["actorName"] == "山田 花子" and entries[0]["actorEmail"] == admin_b
    assert entries[1]["actorName"] == "山田 花子" and entries[1]["actorEmail"] == admin_b and entries[1]["state"] == "waiting"
    assert entries[2]["actorName"] == "青木 太郎" and entries[2]["actorEmail"] == admin_a and entries[2]["state"] == "closed"


def test_recent_updates_filters_by_jst_date_range_and_skips_out_of_range_bodies():
    app = FastAPI()
    app.include_router(router)
    admin_a = "aoki@tc.terumo.co.jp"
    bid_dec10 = "11111111-1111-4111-8111-111111111111"
    bid_dec09 = "22222222-2222-4222-8222-222222222222"
    bid_dec01 = "33333333-3333-4333-8333-333333333333"
    lcs_libs = [lib for lib in CATALOG.values() if lib.bu == "lcs"]
    pb_id = next(lib.id for lib in lcs_libs if lib.folder == "product_base")

    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(email=admin_a)
    app.dependency_overrides[get_settings] = lambda: Settings(
        material_storage_upload_enabled=True,
        material_registration_enabled=True,
        material_mutations_enabled=True,
    )

    fetched_batches = []

    class StubUploads:
        def list(self, lib, actor, token):
            if lib.id != pb_id or token:
                return {"batches": [], "nextPageToken": ""}
            return {
                "batches": [
                    # 2026-12-09T15:30:00Z == 2026-12-10 00:30 JST (inside 2026-12-10 JST)
                    {"batchId": bid_dec10, "updatedAt": "2026-12-09T15:30:00Z"},
                    # 2026-12-09T14:30:00Z == 2026-12-09 23:30 JST (outside 2026-12-10 JST)
                    {"batchId": bid_dec09, "updatedAt": "2026-12-09T14:30:00Z"},
                    # 2026-12-01T01:00:00Z == 2026-12-01 10:00 JST (well before grace window)
                    {"batchId": bid_dec01, "updatedAt": "2026-12-01T01:00:00Z"},
                ],
                "nextPageToken": "",
            }

        def get(self, lib, actor, batch_id):
            bid = str(batch_id)
            fetched_batches.append(bid)
            stamps = {
                bid_dec10: "2026-12-09T15:30:00Z",
                bid_dec09: "2026-12-09T14:30:00Z",
                bid_dec01: "2026-12-01T01:00:00Z",
            }
            return {
                "batchId": bid, "mode": "add", "state": "awaiting_confirmation",
                "updatedAt": stamps[bid],
                "files": [{"fileId": "f1", "targetPath": f"product_base/{bid}.pdf", "status": "uploaded"}],
            }

    class StubRegs:
        def get_stored(self, lib, actor, batch_id, existing_only=False):
            return {"batchId": str(batch_id), "state": "completed", "files": [{"fileId": "f1", "status": "verified"}]}

        def list_existing(self, lib, actor, token):
            return {"receipts": [], "nextPageToken": ""}

    class StubMuts:
        def list(self, lib, actor, token):
            return {"operations": [], "nextPageToken": ""}

    class StubCat:
        def list_owners(self, lib):
            return []

        def list_gcs_deletes(self, lib, *, limit=15, start_dt=None, end_dt=None):
            return []

    app.dependency_overrides[material_catalog] = StubCat
    app.dependency_overrides[material_uploads] = StubUploads
    app.dependency_overrides[material_registrations] = StubRegs
    app.dependency_overrides[material_mutations] = StubMuts
    app.dependency_overrides[optional_user_directory] = lambda: None

    client = TestClient(app)
    resp = client.get(
        "/api/admin/materials/recent-updates",
        params={"bu": "lcs", "start_date": "2026-12-10", "end_date": "2026-12-10"},
    )
    assert resp.status_code == 200
    entries = resp.json()["entries"]
    assert [e["id"] for e in entries] == [f"upload:{bid_dec10}"]
    assert bid_dec09 not in fetched_batches  # Stopped immediately at out-of-range JST boundary
    assert bid_dec01 not in fetched_batches

    bad = client.get(
        "/api/admin/materials/recent-updates",
        params={"bu": "lcs", "start_date": "2026-12-10", "end_date": "2026-12-09"},
    )
    assert bad.status_code == 400


def test_list_gcs_deletes_paginates_all_pages_and_uses_start_offset():
    prefix = f"_monitor_uploads/v1/{LIB.bu}/{LIB.id}/gcs-deletes/"
    n1 = f"{prefix}2026-12-01T01-00-00.000000Z_old.json"
    n2 = f"{prefix}2026-12-10T02-00-00.000000Z_new.json"
    list_calls = []

    class PagedHttp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, params=None, timeout=None):
            if params and params.get("alt") == "media":
                name = unquote(url.rsplit("/o/", 1)[1])
                rec = {
                    "id": "new" if name == n2 else "old",
                    "libraryId": LIB.id,
                    "updatedAt": "2026-12-10T02:00:00Z" if name == n2 else "2026-12-01T01:00:00Z",
                    "files": [],
                }
                return SimpleNamespace(status_code=200, json=lambda r=rec: r)
            list_calls.append(dict(params or {}))
            if not (params or {}).get("pageToken"):
                return SimpleNamespace(
                    status_code=200,
                    raise_for_status=lambda: None,
                    json=lambda: {"items": [{"name": n1}], "nextPageToken": "page-2"},
                )
            return SimpleNamespace(
                status_code=200,
                raise_for_status=lambda: None,
                json=lambda: {"items": [{"name": n2}], "nextPageToken": ""},
            )

    catalog = MaterialCatalog(sessions=PagedHttp)
    all_rows = catalog.list_gcs_deletes(LIB, limit=1)
    assert [r["id"] for r in all_rows] == ["new"]
    assert len(list_calls) == 2

    list_calls.clear()
    start_dt = datetime(2026, 12, 9, 15, 0, 0, tzinfo=timezone.utc)
    end_dt = datetime(2026, 12, 10, 15, 0, 0, tzinfo=timezone.utc)
    filtered = catalog.list_gcs_deletes(LIB, limit=10, start_dt=start_dt, end_dt=end_dt)
    assert [r["id"] for r in filtered] == ["new"]
    assert list_calls[0].get("startOffset") == f"{prefix}2026-12-09T15-00-00"


def test_inflight_waiting_file_blocked_and_empty_folder_placeholder_cleaned():
    http = FakeHttp(delete_status=204)
    objects = [
        obj("inflight.pdf", generation="601"),
        {"name": f"{ROOT}/empty_dir/", "generation": "602", "metageneration": "1", "size": "0"},
    ]
    receipt_facts = {f"{ROOT}/inflight.pdf": [{"active": True, "status": "importing", "approved_row": None}]}
    catalog = StubCatalog(objects, [], http=http, receipt_facts=receipt_facts)

    preview = catalog.delete_preview(LIB, paths=[f"{ROOT}/inflight.pdf"], folders=[f"{ROOT}/empty_dir"])
    assert preview["files"][0]["kind"] == "blocked"
    assert "RAG反映中" in preview["files"][0]["reason"]
    assert preview["emptyFolders"] == [f"{ROOT}/empty_dir"]

    res = catalog.delete_unregistered(
        LIB, "admin@tc.terumo.co.jp",
        [{"path": f"{ROOT}/inflight.pdf", "generation": "601"}],
        empty_folders=[f"{ROOT}/empty_dir"],
    )
    assert res["deleted"] == []
    assert "RAG反映中" in res["failed"][0]["error"]
    assert res["deletedFolders"] == [f"{ROOT}/empty_dir"]
    assert any(unquote(url).endswith(f"/{ROOT}/empty_dir/") for url, _ in http.deleted_calls)


def test_create_folder_search_files_and_content_preview_download_routes():
    http = FakeHttp(stream_body=b"%PDF-1.7 test")
    objects = [
        obj("01_ガイド/添付文書_製品A.pdf", generation="701"),
        obj("02_表/料金表.xlsx", generation="702"),
    ]
    documents = [doc("01_ガイド/添付文書_製品A.pdf", "doc-701", generation="701")]
    catalog = StubCatalog(objects, documents, http=http)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(email="admin@tc.terumo.co.jp")
    app.dependency_overrides[material_catalog] = lambda: catalog
    app.dependency_overrides[get_settings] = lambda: Settings(
        material_storage_upload_enabled=True,
        material_registration_enabled=True,
        material_mutations_enabled=True,
    )
    client = TestClient(app)

    # Create folder
    created = client.post(
        f"/api/admin/materials/{LIB.id}/folders",
        params={"bu": LIB.bu},
        json={"parent": ROOT, "name": "03_新フォルダ"},
    )
    assert created.status_code == 200
    assert created.json() == {"path": f"{ROOT}/03_新フォルダ", "name": "03_新フォルダ"}
    assert http.posted_folders == [(f"{ROOT}/03_新フォルダ/", "0")]

    # Cross-folder search (must NOT invoke live per-row Vertex _searchable probes)
    def forbid_searchable(*args, **kwargs):
        raise AssertionError("search_files must not call live _searchable()")
    catalog._searchable = forbid_searchable
    found = client.get(f"/api/admin/materials/{LIB.id}/search", params={"bu": LIB.bu, "q": "ガイド"})
    assert found.status_code == 200
    body = found.json()
    assert body["total"] == 1
    assert body["files"][0]["path"] == f"{ROOT}/01_ガイド/添付文書_製品A.pdf"
    assert body["files"][0]["folder"] == f"{ROOT}/01_ガイド"
    assert body["files"][0]["registrationStatus"] == "registered"
    assert body["files"][0]["documentId"] == "doc-701"

    # Inline PDF preview sets sandbox CSP
    pdf_inline = client.get(
        f"/api/admin/materials/{LIB.id}/content",
        params={"bu": LIB.bu, "path": f"{ROOT}/01_ガイド/添付文書_製品A.pdf", "download": "false"},
    )
    assert pdf_inline.status_code == 200
    assert pdf_inline.headers["content-type"].startswith("application/pdf")
    assert pdf_inline.headers["content-disposition"].startswith("inline;")
    assert pdf_inline.headers.get("content-security-policy") == "sandbox"
    assert "UTF-8''" in pdf_inline.headers["content-disposition"]
    assert pdf_inline.content == b"%PDF-1.7 test"

    # XLSX forces attachment even when download=false
    xlsx_dl = client.get(
        f"/api/admin/materials/{LIB.id}/content",
        params={"bu": LIB.bu, "path": f"{ROOT}/02_表/料金表.xlsx", "download": "false"},
    )
    assert xlsx_dl.status_code == 200
    assert xlsx_dl.headers["content-disposition"].startswith("attachment;")
    assert "content-security-policy" not in xlsx_dl.headers


def test_iap_public_includes_updated_at_and_favicon_redirects_with_version():
    ts = datetime(2026, 12, 10, 3, 15, 0, tzinfo=timezone.utc)
    payload = iap_public({
        "state": "done",
        "actions": [{"email": "user@tc.terumo.co.jp", "grant": True, "state": "done", "outcome": "granted"}],
        "updatedAt": ts,
    }, "op-123")
    assert payload["updatedAt"] == "2026-12-10T03:15:00+00:00"

    client = TestClient(main_app)
    resp = client.get("/favicon.ico", follow_redirects=False)
    assert resp.status_code in (302, 307)
    assert resp.headers["location"] == "/dashboard-assets/assets/monitor-logo.png?v=2"


def test_delete_observation_does_not_swallow_search_pending_and_isolates_newer_file():
    from app.domain.rag_versions import SearchObservationPending
    from app.repositories.material_directory_requests import deletion_view
    from app.repositories.material_mutations import MutationCloud
    from app.repositories.rag_versions import VertexLibrary

    old = {"path": f"{ROOT}/01_添付文書/guide.pdf", "docId": "old-doc-id", "generation": "100"}
    entry = {
        "old": old,
        "stage": "completed",
        "frozen": {"old": old, "oldTitle": "guide.pdf", "oldMetageneration": "1"},
    }

    # 1. SearchObservationPending during empty-path readback must propagate (not turn into fake delete_conflict).
    calls = []

    class PendingIndex:
        def document(self, doc_id):
            calls.append(("doc", doc_id))
            return None

        def searchable_documents(self, row, *, cursor=None):
            calls.append(("search_docs", row["id"]))
            raise SearchObservationPending(SearchObservationPending.TIME_LIMIT)

        def searchable(self, row, *, cursor=None):
            raise AssertionError("empty-path readback must prefer searchable_documents over CHUNKS")

    cloud = MutationCloud.__new__(MutationCloud)
    cloud.lib = LIB
    cloud.storage = SimpleNamespace(metadata=lambda path: None)
    cloud.index = PendingIndex()

    with pytest.raises(SearchObservationPending):
        cloud.delete_observation(entry, {})
    assert calls == [("doc", "old-doc-id"), ("search_docs", "old-doc-id")]

    view = deletion_view(cloud, LIB, entry)
    assert view["status"] == "running"
    assert view["stage"] == "verifying_absence"
    assert view["error"] == ""
    assert view.get("observationOnly") is True

    # 2. When a newer generation already occupies the same path and old docId is 404,
    # delete_observation returns archivedOriginal in O(1) without calling any search RPC.
    class NewerFileIndex:
        def __init__(self, old_present=False):
            self.old_present = old_present
            self.doc_calls = []

        def document(self, doc_id):
            self.doc_calls.append(doc_id)
            return {"id": doc_id} if self.old_present else None

        def searchable_documents(self, *args, **kwargs):
            raise AssertionError("replaced path must not trigger search pagination")

        def searchable(self, *args, **kwargs):
            raise AssertionError("replaced path must not trigger CHUNKS search")

    cloud.storage = SimpleNamespace(metadata=lambda path: {"name": path, "generation": "200", "metageneration": "1"})
    cloud.index = NewerFileIndex(old_present=False)
    assert cloud.delete_observation(entry, {}) == {"archivedOriginal": True}
    assert cloud.index.doc_calls == ["old-doc-id"]

    # Completed deletion with archivedOriginal stays status="completed" in deletion_view so _apply_deletions
    # never overwrites the newer file's registered status.
    settled_view = deletion_view(cloud, LIB, entry)
    assert settled_view["status"] == "completed"
    assert settled_view["archivedOriginal"] is True

    # 3. If the old document ID actually reappears, delete_observation still strictly raises delete_conflict.
    cloud.index = NewerFileIndex(old_present=True)
    conflict = cloud.delete_observation(entry, {})
    assert conflict["status"] == "failed"
    assert conflict["errorKind"] == "delete_conflict"

    # 4. VertexLibrary.searchable_worker uses CHUNKS pageSize=100 and traverses >3 pages without 3-page cutoff,
    # while searchable_documents uses DOCUMENTS pageSize=100.
    gateway = VertexLibrary(LIB)
    seen_bodies = []

    def fake_api(method, path, *, json):
        seen_bodies.append(json.copy())
        page_num = int(json.get("pageToken", "0"))
        if page_num < 4:
            return {"results": [], "nextPageToken": str(page_num + 1)}
        return {"results": []}

    gateway._api = fake_api
    assert gateway.searchable_worker({"id": "old-doc-id", "structData": {"title": "guide.pdf"}}, cursor={}) is False
    assert len(seen_bodies) == 5
    assert all(b["pageSize"] == 100 and b["contentSearchSpec"]["searchResultMode"] == "CHUNKS" for b in seen_bodies)

    seen_bodies.clear()
    assert gateway.searchable_documents({"id": "old-doc-id", "structData": {"title": "guide.pdf"}}, cursor={}) is False
    assert len(seen_bodies) == 5
    assert all(b["pageSize"] == 100 and b["contentSearchSpec"]["searchResultMode"] == "DOCUMENTS" for b in seen_bodies)
