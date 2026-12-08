from contextlib import nullcontext
from uuid import uuid4

import pytest
from requests import ConnectionError

from app.services.existing_material_registrations import ExistingRegistration
from app.services.material_admission_migration import migrate, migrated_owners, migrated_versions, migration_root
from app.services.material_registrations import MaterialRegistrations
from app.services.material_upload_batches import UploadIssue, paths
from test_material_existing_registration_work import OriginalsCloud
from test_material_registrations import ACTOR, LIB, Store, legacy_consent, scenario


def test_migrate_unopened_old_receipts_by_scope_and_resume_without_touching_sources():
    cloud = OriginalsCloud(LIB)
    cloud.storage = Store(migrated=False)
    cloud.storage.http = None
    svc = MaterialRegistrations(nullcontext, lambda *_: cloud)
    a, b, clean = [cloud.source(name) for name in ("old.pdf", "old-unknown.pdf", "untouched.pdf")]
    owner = paths(LIB, ACTOR).rsplit("/", 1)[1]
    earlier = str(uuid4())
    historical = ExistingRegistration(LIB, ACTOR, earlier, cloud)
    assert historical.write(historical.new([cloud.sources[a["path"]]]), "0")
    broken = str(uuid4())
    journal = paths(LIB, ACTOR) + "/registrations/" + broken + ".json"
    cloud.storage.save_receipt(journal, {"entries":{"k":{"path":b["path"],"generation":"unknown"}}}, "0", {})
    assert not any("/folder-registrations/" in k for k in cloud.storage.receipts)
    with pytest.raises(UploadIssue) as exc:
        svc.confirm_existing(LIB, "other@example.com", uuid4(), [clean])
    assert exc.value.status == 503

    part = migrate(cloud.storage, LIB, max_pages=1, page_size=1)
    assert part["state"] == "scanning"
    with pytest.raises(UploadIssue):
        svc.confirm_existing(LIB, "other@example.com", uuid4(), [a])
    done = migrate(cloud.storage, LIB, max_pages=8, page_size=1)
    assert done["state"] == "completed" and done["journals"] == 2 and done["invalid"] == 1
    assert migrate(cloud.storage, LIB) == done
    assert migrated_owners(cloud.storage, LIB, [a, {**b,"generation":"312"}]) == {
        a["path"]:{(owner, earlier)}, b["path"]:{(owner, broken)}}
    assert migrated_versions(cloud.storage, LIB, [a, {**b,"generation":"312"}])[1] == {b["path"]}
    for src in (a, b):
        with pytest.raises(UploadIssue) as exc:
            svc.confirm_existing(LIB, "other@example.com", uuid4(), [src])
        assert exc.value.status == 409
    assert svc.confirm_existing(LIB, ACTOR, uuid4(), [clean])[1]
    assert not cloud.ops and not cloud.manifests


def test_migrate_ordinary_legacy_receipt_and_its_original_generation():
    svc, cloud, batch, ids, _ = scenario(("old-upload.pdf",))
    cloud.storage.migration.clear()
    legacy_consent(svc, batch, ids)
    assert migrate(cloud.storage, LIB)["state"] == "completed"
    path = LIB.folder + "/old-upload.pdf"
    owner = paths(LIB, ACTOR).rsplit("/", 1)[1]
    assert migrated_owners(cloud.storage, LIB, [{"path":path,"generation":"101"}]) == {path:{(owner,batch)}}
    assert not migrated_owners(cloud.storage, LIB, [{"path":path,"generation":"102"}])


def test_cli_requires_old_intake_closed_and_resumes_with_same_scoped_storage(monkeypatch):
    import sys
    from app.jobs import material_admission_migration as job

    store = Store(migrated=False)
    store.save_receipt(f"{paths(LIB, ACTOR)}/registrations/{uuid4()}.json",
                       {"entries": []}, "0", {})
    monkeypatch.setattr(job, "authenticated_session", nullcontext)
    monkeypatch.setattr(job, "MaterialStorage", lambda http, lib: store)
    arguments = ["material_admission_migration", "--library", LIB.id]
    monkeypatch.setattr(sys, "argv", arguments)
    with pytest.raises(SystemExit):
        job.main()
    assert not store.migration
    monkeypatch.setattr(sys, "argv", [*arguments, "--old-intake-closed", "--max-pages", "1"])
    assert job.main() == 0 and job.main() == 0
    report, _ = store.receipt(migration_root(LIB) + "/checkpoint.json")
    assert report["journals"] == report["invalid"] == 1


def test_unknown_legacy_generation_full_folder_targeted_refresh_and_confirmation():
    from types import SimpleNamespace
    from urllib.parse import unquote
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.repositories.material_catalog import MaterialCatalog
    from app.routers.materials import material_catalog, material_registrations, registration_driver, router
    from app.security.auth import AdminIdentity, require_admin
    from app.settings import Settings, get_settings

    cloud = OriginalsCloud(LIB)
    cloud.storage = Store(migrated=False)
    old, clean = [cloud.source(n) for n in ("old.pdf", "clean.pdf")]
    objects = {r["path"]: {"name": r["path"], "generation": r["generation"], "size":"12"} for r in (old, clean)}
    journal = paths(LIB, ACTOR) + f"/registrations/{uuid4()}.json"
    assert cloud.storage.save_receipt(journal, {"entries":{"x":{"path":old["path"], "generation":""}}}, "0", {})
    migrate(cloud.storage, LIB)

    class LocalTransport:
        def get(self, url, params=None, timeout=None):
            params = params or {}
            status = 200
            if "discoveryengine.googleapis.com" in url:
                result = {"documents":[]}
            elif "prefix" in params:
                result = {"items": list(objects.values()) if params["prefix"] == LIB.folder + "/" else []}
            else:
                path = unquote(url.rsplit("/",1)[-1])
                record, gen = cloud.storage.receipt(path)
                if path in objects:
                    result = objects[path]
                elif record is not None:
                    result = record if params.get("alt") == "media" else {"name":path,"generation":gen}
                else:
                    result, status = {}, 404
            return SimpleNamespace(json=lambda:result, status_code=status, raise_for_status=lambda:None)

    http = LocalTransport()
    catalog = MaterialCatalog(sessions=lambda:nullcontext(http))
    service = MaterialRegistrations(nullcontext, lambda *_:cloud)
    cloud.original_selection = lambda files, sessions: catalog.select_originals(LIB, files)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[material_catalog] = lambda: catalog
    app.dependency_overrides[material_registrations] = lambda: service
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None, material_registration_enabled=True)
    app.dependency_overrides[require_admin] = lambda: AdminIdentity(ACTOR, "iap", True)
    app.dependency_overrides[registration_driver] = lambda: SimpleNamespace(ready=lambda:None)
    client = TestClient(app)
    base = f"/api/admin/materials/{LIB.id}"
    params = {"bu":LIB.bu}
    full = client.get(base + "/originals", params=params)
    direct = client.post(base + "/originals/status", params=params, json={"prefix":LIB.folder,"files":[old,clean]})
    for response in (full, direct):
        assert response.status_code == 200, response.text
        files = {r["path"]: r for r in response.json()["files"]}
        assert files[old["path"]]["registrationStatus"] == "review"
        assert files[old["path"]]["reasonCode"] == "unknown_generation"
        assert files[clean["path"]]["registrationStatus"] == "eligible"
    rejected = client.post(base + "/original-registrations", params=params,
                           json={"batchId":str(uuid4()), "confirmed":True, "files":[old]})
    assert rejected.status_code == 409 and "GCSバージョン" in rejected.json()["detail"]
    assert len(cloud.storage.receipts) == 1 and not cloud.ops


def test_shard_write_without_checkpoint_replays_once_and_temporary_read_does_not_complete(monkeypatch):
    cloud = OriginalsCloud(LIB)
    store = cloud.storage = Store(migrated=False)
    source = cloud.source("old.pdf")
    ctx = ExistingRegistration(LIB, ACTOR, uuid4(), cloud)
    assert ctx.write(ctx.new([cloud.sources[source["path"]]]), "0")
    checkpoint = migration_root(LIB) + "/checkpoint.json"
    save = store.save_receipt
    first = []

    def stop(name, val, version, summary):
        if name == checkpoint and not first:
            first.append(True)
            raise ConnectionError("checkpoint not written")
        return save(name,val,version,summary)

    monkeypatch.setattr(store,"save_receipt",stop)
    with pytest.raises(ConnectionError):
        migrate(store, LIB)
    assert store.receipt(checkpoint)[0] is None
    assert migrate(store, LIB)["journals"] == 1
    assert len(migrated_owners(store, LIB, [source])[source["path"]]) == 1
