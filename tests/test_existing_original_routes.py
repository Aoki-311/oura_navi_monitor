from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.repositories.material_catalog import CATALOG
from app.routers.materials import material_catalog, material_registrations, registration_driver, router
from app.security.auth import AdminIdentity, require_admin
from app.settings import Settings, get_settings


def test_existing_original_intake_scopes_confirmation_and_schedules_once():
    lib = next(lib for lib in CATALOG.values() if lib.bu == "misw")
    path = f"/api/admin/materials/{lib.id}/original-registrations"
    source = {"path": lib.folder + "/原文.pdf", "generation": "109"}
    body = {"batchId": str(uuid4()), "confirmed": True, "files": [source]}
    actor = "admin@example.invalid"
    events = []
    receipt = {"batchId": body["batchId"], "state": "preparing"}

    class Registration:
        def confirm_existing(self, library, email, key, files, *, before_accept):
            assert (library, email, str(key), files) == (lib, actor, body["batchId"], [source])
            if events:
                return receipt, False
            before_accept()
            return receipt, True

        def list_existing(self, library, email, token):
            if token == "wrong-page":
                raise ValueError("invalid history page")
            assert (library, email, token) == (lib, actor, "next")
            return {"receipts": [receipt], "nextPageToken": ""}

    class Driver:
        background = True

        def ready(self):
            events.append("ready")

        def dispatch(self, service, library, email, key, saved, *, confirmed):
            assert saved == receipt and confirmed
            events.append("submitted")
            return saved

    class Catalog:
        def originals(self, library, prefix, token):
            assert (library, prefix, token) == (lib, lib.folder, "next")
            return {"prefix": prefix, "folders": [], "files": [], "nextPageToken": ""}

    cfg = Settings(_env_file=None, monitor_admin_allowlist=actor)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides.update({material_catalog: Catalog, material_registrations: Registration,
                                     registration_driver: Driver, get_settings: lambda: cfg})
    client = TestClient(app)
    endpoint = path + "?bu=misw"
    assert client.post(endpoint, json=body).status_code in (401, 403)
    app.dependency_overrides[require_admin] = lambda: AdminIdentity(actor, "iap", True)
    assert client.post(endpoint, json=body).status_code == 403
    cfg.material_registration_enabled = True
    capabilities = client.get("/api/admin/materials/libraries?bu=misw").json()
    assert capabilities["existingRegistrationEnabled"]
    assert not any(capabilities[key] for key in ("registrationEnabled", "uploadEnabled", "mutationEnabled"))
    upload_path = f"/api/admin/materials/{lib.id}/uploads"
    assert client.get(upload_path + "?bu=misw").status_code == 403
    assert client.post(upload_path + f"/{body['batchId']}/registration?bu=misw",
                       json={"confirm": True, "fileIds": [str(uuid4())]}).status_code == 403
    assert client.get(f"/api/admin/materials/{lib.id}/originals?bu=misw&page_token=next").json()["prefix"] == lib.folder
    assert client.post(path + "?bu=lcs", json=body).status_code == 404
    assert client.post(endpoint, json={**body, "confirmed": False}).status_code == 400
    assert client.post(endpoint, json={**body, "confirmed": 1}).status_code == 422
    for bad in ({"path": "../elsewhere/file.pdf", "generation": "109"}, {**source, "generation": ""}, {**source, "documentId": "other"}):
        assert client.post(endpoint, json={**body, "files": [bad]}).status_code in (400, 422)
    assert client.post(endpoint, json={**body, "files": [source, source]}).status_code == 409
    assert events == []
    assert client.post(endpoint, json=body).json() == receipt
    assert client.post(endpoint, json=body).json() == receipt
    assert events == ["ready", "submitted"]
    assert client.get(endpoint + "&page_token=next").json()["receipts"] == [receipt]
    assert client.get(endpoint + "&page_token=wrong-page").status_code == 400
