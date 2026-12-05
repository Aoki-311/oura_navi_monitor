"""A legacy web revision may pause new MisW consents while keeping accepted work readable."""
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.repositories.material_catalog import CATALOG
from app.routers import materials
from app.security.auth import require_admin
from app.settings import Settings, get_settings
from test_material_existing_registration_work import OriginalsCloud
import test_material_registrations as upload_fixtures


LCS = CATALOG["lcs-product-base_1791122993584"]
MISW = CATALOG["misw-internal-operation_1795661149850"]
FLOWS = ["uploaded_single", "uploaded_batch", "existing"]


def client_for(cloud, *, paused):
    app = FastAPI()
    app.include_router(materials.router)
    settings = Settings(_env_file=None, material_storage_upload_enabled=True,
                        material_registration_enabled=True, material_legacy_misw_intake_paused=paused)
    service = materials.material_registrations(settings)
    service.sessions = nullcontext
    service.cloud_factory = lambda *_: cloud
    # The HTTP routes and receipt logic run normally. No job or cloud call leaves this test.
    driver = Mock(background=True)
    driver.dispatch.side_effect = lambda service, lib, actor, batch, receipt, **kwargs: receipt
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(email=upload_fixtures.ACTOR)
    app.dependency_overrides[materials.material_registrations] = lambda: service
    app.dependency_overrides[materials.registration_driver] = lambda: driver
    return TestClient(app), driver


def consent_request(lib, flow, monkeypatch):
    base = f"/api/admin/materials/{lib.id}"
    if flow in ("uploaded_single", "uploaded_batch"):
        # The pre-existing upload fixture builds its receipt and manifest in this library.
        monkeypatch.setattr(upload_fixtures, "LIB", lib)
        names = ("a.pdf",) if flow == "uploaded_single" else ("a.pdf", "b.pdf")
        _, cloud, batch, ids, _ = upload_fixtures.scenario(names)
        endpoint = f"{base}/uploads/{batch}/registration"
        body = {"confirm": True, "fileIds": ids}
    else:
        cloud = OriginalsCloud(lib)
        batch = str(uuid4())
        endpoint = f"{base}/original-registrations"
        body = {"confirmed": True, "batchId": batch, "files": [cloud.source("original.pdf")]}
    detail = f"{base}/uploads/{batch}/registration"
    return cloud, f"{endpoint}?bu={lib.bu}", body, f"{detail}?bu={lib.bu}"


@pytest.mark.parametrize("flow", FLOWS)
def test_paused_misw_refuses_new_consent_without_work_or_receipt(flow, monkeypatch):
    cloud, url, body, _ = consent_request(MISW, flow, monkeypatch)
    before = deepcopy(cloud.storage.receipts)
    client, driver = client_for(cloud, paused=True)

    for _ in range(2):
        rejected = client.post(url, json=body)
        assert rejected.status_code == 503
        assert "一時停止" in rejected.json()["detail"]

    assert cloud.storage.receipts == before
    driver.ready.assert_not_called()
    driver.dispatch.assert_not_called()


@pytest.mark.parametrize("flow", FLOWS)
@pytest.mark.parametrize("lib, initially_paused", [(MISW, False), (LCS, True)], ids=["misw-open", "lcs-open-during-pause"])
def test_accepted_requests_stay_readable_and_resubmission_does_not_dispatch(lib, initially_paused, flow, monkeypatch):
    cloud, url, body, detail = consent_request(lib, flow, monkeypatch)
    open_client, open_driver = client_for(cloud, paused=initially_paused)
    accepted = open_client.post(url, json=body)
    assert accepted.status_code == 200, accepted.text
    open_driver.ready.assert_called_once()
    open_driver.dispatch.assert_called_once()
    receipt = accepted.json()
    assert receipt["bu"] == lib.bu
    before = deepcopy(cloud.storage.receipts)

    paused_client, paused_driver = client_for(cloud, paused=True)
    detail_response = paused_client.get(detail)
    replay_response = paused_client.post(url, json=body)
    assert detail_response.status_code == replay_response.status_code == 200
    assert detail_response.json() == receipt
    assert replay_response.json() == receipt
    assert cloud.storage.receipts == before
    paused_driver.ready.assert_not_called()
    paused_driver.dispatch.assert_not_called()


@pytest.mark.parametrize("paused", [False, True])
def test_catalog_advertises_pause_for_the_selected_bu_only(paused):
    client, driver = client_for(None, paused=paused)
    for bu in ("misw", "lcs"):
        catalog = client.get("/api/admin/materials/libraries", params={"bu": bu})
        assert catalog.status_code == 200
        data = catalog.json()
        assert data["newRegistrationPaused"] is (paused and bu == "misw")
        assert data["uploadEnabled"] and data["existingRegistrationEnabled"]
        assert {item["id"] for item in data["libraries"]} == {lib.id for lib in CATALOG.values() if lib.bu == bu}
    driver.ready.assert_not_called()
    driver.dispatch.assert_not_called()
