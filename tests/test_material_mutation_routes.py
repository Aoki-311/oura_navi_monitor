from contextlib import nullcontext
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers.materials import router, material_mutations, material_registrations, mutation_driver
from app.security.auth import AdminIdentity, require_admin
from app.services.material_mutations import MaterialMutations
from app.services.material_registrations import MaterialRegistrations
from app.services.material_registration_driver import MaterialMutationDriver
from app.settings import Settings, get_settings
from test_material_mutation_service import ACTOR, Cloud, LIB, inputs


@pytest.mark.parametrize("action", ["replace", "restore", "delete"])
def test_duplicate_confirmation_observes_the_same_result_as_reopening_without_a_worker(action):
    from types import SimpleNamespace
    from app.repositories.material_mutations import MutationCloud
    from test_material_mutation_service import setup, start_candidate_cleanup, step

    if action == "restore":
        service, cloud, plan, _, repair = start_candidate_cleanup()
        assert step(service, plan, 5)["state"] == "restored"
        cloud.visible.add("old-a")  # The withdrawn candidate becomes searchable again.
    else:
        service, cloud, plan, _ = setup(action)
        if action == "replace":
            step(service, plan, 4)
            cloud.visible.add("old-a")
            assert step(service, plan, 5)["state"] == "completed"
            cloud.visible.clear()
        else:
            assert step(service, plan, 8)["state"] == "completed"
            readback = SimpleNamespace(storage=SimpleNamespace(metadata=lambda path: None),
                                       old_index_visibility=lambda frozen, cursor: "search")
            cloud.delete_observation = lambda entry, cursor: MutationCloud.delete_observation(readback, entry, cursor)

    app = FastAPI()
    app.include_router(router)
    settings = Settings(_env_file=None, material_storage_upload_enabled=True, material_mutations_enabled=True)
    driver = SimpleNamespace(ready=lambda: pytest.fail("already accepted"), dispatch=lambda *a: pytest.fail("dispatched"))
    app.dependency_overrides.update({material_mutations: lambda: service, mutation_driver: lambda: driver,
                                     get_settings: lambda: settings,
                                     require_admin: lambda: AdminIdentity(ACTOR, "iap", True)})
    collection = f"/api/admin/materials/{LIB.id}/mutations"
    detail = f"{collection}/{plan.operationId}"
    params = {"bu": LIB.bu}
    before = list(cloud.calls)
    with TestClient(app) as client:
        observed = client.get(detail, params=params)
        assert observed.is_success
        view = observed.json()
        assert view["state"] == "running" and view["observationOnly"]
        confirms = [(collection, plan.model_dump(mode="json"))]
        file_url = f"{detail}/files/{plan.items[0].fileId}"
        if action != "delete":
            confirms.append((file_url + "/confirm-metadata",
                             {"confirmed": True, "digest": view["files"][0]["metadataReview"]["digest"]}))
        if action == "restore":
            confirms.append((file_url + "/recover", repair))
        for url, body in confirms:
            repeated = client.post(url, params=params, json=body)
            assert repeated.is_success and repeated.json() == view
    assert cloud.calls == before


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
    config.material_storage_upload_enabled = False
    config.material_mutations_enabled = False
    config.material_registration_enabled = True
    assert client.get("/api/admin/rag-versions").is_success
    reply = client.post("/api/admin/rag-versions/commands/" + "a" * 32 + "/resume")
    assert reply.status_code == 409 and "受付履歴" in reply.json()["detail"]
    config.material_storage_upload_enabled = True
    assert client.get("/api/admin/rag-versions").is_success
    reply = client.post("/api/admin/rag-versions/commands/" + "a" * 32 + "/resume")
    assert reply.status_code == 409 and "受付履歴" in reply.json()["detail"]


def test_recovery_route_binds_one_file_and_schedules_only_an_accepted_action():
    calls = []
    op, row, batch, uploaded = [uuid4() for _ in range(4)]
    receipt = {"state": "running", "operationId": str(op)}
    token = "d" * 64

    class Service:
        def recover(self, *args, before_accept, **kwargs):
            if not calls:
                before_accept()
            calls.append((args, kwargs))
            return receipt, len(calls) == 1

    class Driver:
        dispatches = []

        def ready(self):
            pass

        def dispatch(self, service, lib, actor, key, result, *, confirmed):
            self.dispatches.append((lib.id, actor, key, confirmed))
            return result

    app = FastAPI()
    app.include_router(router)
    config = Settings(_env_file=None, monitor_admin_allowlist=ACTOR, material_storage_upload_enabled=True)
    driver = Driver()
    app.dependency_overrides.update({material_mutations: Service, get_settings: lambda: config,
                                     mutation_driver: lambda: driver})
    path = f"/api/admin/materials/{LIB.id}/mutations/{op}/files/{row}/recover"
    client = TestClient(app)
    data = {"action": "correct", "token": token, "batchId": str(batch), "uploadFileId": str(uploaded)}
    def send(body, bu=LIB.bu):
        return client.post(path, params={"bu": bu}, json=body)

    assert send(data).status_code in (401, 403)
    app.dependency_overrides[require_admin] = lambda: AdminIdentity(ACTOR, "iap", True)
    assert send(data).status_code == 403
    config.material_mutations_enabled = True
    assert send(data, "lcs").status_code == 404
    for bad in ({"action": "correct", "token": token}, {**data, "action": "restore"}, {**data, "action": "retain"},
                {**data, "token": ""}, {**data, "sourceUri": "unverified"}):
        assert send(bad).status_code == 422
    assert not calls
    assert send(data).json() == receipt
    assert send(data).json() == receipt
    assert calls[0] == ((LIB, ACTOR, op, row), {"action": "correct", "token": token,
                                                "batch_id": batch, "upload_file_id": uploaded})
    assert driver.dispatches == [(LIB.id, ACTOR, op, True)]


def test_job_permission_failure_distinguishes_a_new_request_from_a_saved_receipt():
    from app.repositories.rag_worker import JobAccessDenied

    class DeniedWorker:
        def ready(self):
            raise JobAccessDenied("internal permission detail")

    app = FastAPI()
    app.include_router(router)
    cloud = Cloud()
    service = MaterialMutations(lambda: nullcontext(None), lambda *_: cloud)
    config = Settings(_env_file=None, material_storage_upload_enabled=True, material_mutations_enabled=True)
    app.dependency_overrides.update({material_mutations: lambda: service, mutation_driver: DeniedWorker,
                                     get_settings: lambda: config,
                                     require_admin: lambda: AdminIdentity(ACTOR, "iap", True)})
    client = TestClient(app)
    plan = inputs(cloud, "replace")
    collection = f"/api/admin/materials/{LIB.id}/mutations"
    detail = f"{collection}/{plan.operationId}"
    query = {"bu": LIB.bu}

    initial = client.post(collection, params=query, json=plan.model_dump(mode="json"))
    assert initial.status_code == 503
    message = initial.json()["detail"]
    assert "まだ受け付けていません" in message and "権限" in message and "internal" not in message
    assert client.get(detail, params=query).status_code == 404

    app.dependency_overrides[mutation_driver] = lambda: MaterialMutationDriver(hosted=False)
    assert client.post(collection, params=query, json=plan.model_dump(mode="json")).is_success
    advanced = client.post(detail + "/advance", params=query, json={"retry": False})
    assert advanced.is_success
    saved = client.get(detail, params=query).json()
    assert saved["state"] == "reviewing_metadata"
    app.dependency_overrides[mutation_driver] = DeniedWorker
    path = f"{detail}/files/{saved['files'][0]['fileId']}/confirm-metadata"
    response = client.post(path, params=query, json={"confirmed": True, "digest": saved["files"][0]["metadataReview"]["digest"]})
    assert response.status_code == 503
    assert "受付はそのまま" in response.json()["detail"] and "internal" not in response.json()["detail"]
    assert client.get(detail, params=query).json() == saved
