from contextlib import nullcontext

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers.materials import router, material_mutations, material_registrations, mutation_driver
from app.security.auth import AdminIdentity, require_admin
from app.services.material_mutations import MaterialMutations
from app.services.material_registrations import MaterialRegistrations
from app.services.material_registration_driver import MaterialMutationDriver
from app.settings import Settings, get_settings
from test_material_mutation_service import ACTOR, Cloud, LIB, inputs


def test_delete_requires_admin_confirmation_scope_and_flag_and_resumes_original_receipt():
    app = FastAPI()
    app.include_router(router)
    cloud = Cloud()
    service = MaterialMutations(lambda: nullcontext(None), lambda *_: cloud)
    config = Settings(_env_file=None, monitor_admin_allowlist=ACTOR, material_storage_upload_enabled=True)
    app.dependency_overrides.update({material_mutations: lambda: service, get_settings: lambda: config,
                                     mutation_driver: lambda: MaterialMutationDriver(hosted=False)})
    client = TestClient(app)
    path = f"/api/admin/materials/{LIB.id}/mutations"
    plan = inputs(cloud, "delete")
    body = plan.model_dump(mode="json")

    def send(payload, bu=LIB.bu):
        return client.post(path, params={"bu": bu}, json=payload)

    assert send(body).status_code in (401, 403)
    app.dependency_overrides[require_admin] = lambda: AdminIdentity(ACTOR, "iap", True)
    assert send(body).status_code == 403
    config.material_mutations_enabled = True
    assert send(body, "lcs").status_code == 404
    assert send({**body, "confirmed": False}).status_code == 422
    assert send({**body, "confirmed": 1}).status_code == 422
    assert send(body).json()["state"] == "running"
    assert send(body).json()["operationId"] == str(plan.operationId)
    assert not cloud.calls

    detail = path + "/" + str(plan.operationId)
    for _ in range(8):
        result = client.post(detail+"/advance", params={"bu": LIB.bu}, json={"retry": False})
        assert result.is_success
        if result.json()["state"] == "completed":
            break
    assert client.get(detail, params={"bu": LIB.bu}).json()["state"] == "completed"
    assert cloud.calls.count(("actually_deleted", "old-a")) == 1
    app.dependency_overrides[require_admin] = lambda: AdminIdentity("another@example.invalid", "iap", True)
    assert client.get(detail, params={"bu": LIB.bu}).status_code == 404


def test_existing_only_receipt_doesnt_scan_the_index_and_cannot_bypass_replacement_confirmation():
    app = FastAPI()
    app.include_router(router)
    cloud = Cloud()  # Intentionally lacks the index preview methods.
    plan = inputs(cloud, "replace")
    service = MaterialRegistrations(lambda: nullcontext(None), lambda *_: cloud)
    config = Settings(_env_file=None, material_storage_upload_enabled=True,
                      material_registration_enabled=True, material_mutations_enabled=True)
    app.dependency_overrides.update({material_registrations: lambda: service, get_settings: lambda: config,
                                     require_admin: lambda: AdminIdentity(ACTOR, "iap", True)})
    client = TestClient(app)
    path = f"/api/admin/materials/{LIB.id}/uploads/{plan.operationId}/registration"
    result = client.get(path, params={"bu": LIB.bu, "existing_only": True})
    assert result.json()["state"] == "not_started"
    response = client.post(path, params={"bu": LIB.bu}, json={"confirm": True, "fileIds": [str(plan.items[0].fileId)]})
    assert response.status_code == 409


def test_legacy_writer_becomes_read_only_when_new_mutations_open():
    from app.routers.rag_versions import router as legacy_router, service

    app = FastAPI()
    app.include_router(legacy_router)
    config = Settings(_env_file=None, material_storage_upload_enabled=True, material_mutations_enabled=True)
    app.dependency_overrides.update({get_settings: lambda: config, service: lambda: None,
                                     require_admin: lambda: AdminIdentity(ACTOR, "iap", True)})
    client = TestClient(app)
    assert client.get("/api/admin/rag-versions").is_success
    reply = client.post("/api/admin/rag-versions/commands/" + "a" * 32 + "/resume")
    assert reply.status_code == 409
    assert "新しい資料管理画面" in reply.json()["detail"]
