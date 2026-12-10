"""Tests for paginated delete preview, GCS-only unregistered delete, BU-wide recent updates, IAP updatedAt, and favicon."""
from contextlib import nullcontext
from datetime import datetime, timezone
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
    material_catalog, material_mutations, material_registrations, material_uploads, router,
)
from app.security.auth import require_admin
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
    def __init__(self, delete_status=204):
        self.delete_status = delete_status
        self.deleted_calls = []
        self.posted_audit = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def delete(self, url, params=None, timeout=None):
        self.deleted_calls.append((url, params))
        return SimpleNamespace(status_code=self.delete_status)

    def post(self, url, params=None, data=None, headers=None, timeout=None):
        self.posted_audit.append((params["name"], json.loads(data.decode("utf-8"))))
        return SimpleNamespace(status_code=200)


class StubCatalog(MaterialCatalog):
    def __init__(self, objects, documents, http=None):
        self.http = http or FakeHttp()
        super().__init__(sessions=lambda: self.http, clock=lambda: 0)
        self._obj_list = objects
        self._doc_list = documents

    def _objects(self, http, library, prefix, token, *, directory=False):
        if prefix.startswith("_monitor_uploads/"):
            return {"items": []}
        return {"items": self._obj_list}

    def _documents(self, http, library, token):
        return {"documents": self._doc_list}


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

    client = TestClient(app)
    resp = client.get("/api/admin/materials/recent-updates", params={"bu": "lcs"})
    assert resp.status_code == 200
    entries = resp.json()["entries"]
    assert [e["id"] for e in entries] == ["gcs-delete:g1", f"mutation:{oid}", f"upload:{bid}"]
    assert entries[0]["action"] == "delete" and entries[0]["libraryFolder"] == "product_base"
    assert entries[1]["action"] == "delete" and entries[1]["libraryFolder"] == "product_knowledge"
    assert entries[2]["action"] == "add" and entries[2]["files"][0]["status"] == "verified"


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
