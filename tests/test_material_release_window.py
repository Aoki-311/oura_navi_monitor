import os
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from google.api_core.exceptions import Forbidden

from app.release_scope import MATERIAL_INGRESS_COLLECTION, MONITOR_RELEASE_OWNER
from app.routers import materials, rag_versions
from app.security.auth import AdminIdentity, require_admin
from app.services import material_release_window as gate
from app.services.material_registrations import MaterialRegistrations
from app.settings import Settings, get_settings
from test_material_existing_registration_work import OriginalsCloud
from test_material_registrations import ACTOR, LIB
from app.services.existing_material_registrations import ExistingRegistration
from app.services.material_admission import intent_path


class Ledger:
    def __init__(self):
        self.lock = None
        self.writers = {}
        self.events = []
        self.denied = False
        self.write_time = datetime.now(timezone.utc)

    def transaction(self):
        def create(ref, record):
            assert ref.id not in self.writers
            self.writers[ref.id] = record
            self.events.append(("reserve", ref.id))
        return SimpleNamespace(create=create, write_results=[SimpleNamespace(update_time=self.write_time)])

    def collection(self, name):
        assert name == MONITOR_RELEASE_OWNER["releaseLockCollection"]
        return SimpleNamespace(document=self.lock_ref)

    def lock_ref(self, name):
        assert name == gate.service_lock_document_id(MONITOR_RELEASE_OWNER)
        def read(**kwargs):
            if self.denied:
                raise Forbidden("read denied")
            self.events.append(("lock", "transaction" in kwargs))
            return SimpleNamespace(to_dict=lambda: self.lock)
        def markers(collection):
            assert collection == MATERIAL_INGRESS_COLLECTION
            def marker(key):
                def release(*, option, timeout):
                    assert option._last_update_time == self.write_time
                    self.events.append(("release", key))
                    del self.writers[key]
                def create(value, **kwargs):
                    assert key not in self.writers
                    self.writers[key] = value
                    return SimpleNamespace(update_time=self.write_time)
                def get(**kwargs):
                    return SimpleNamespace(exists=key in self.writers, to_dict=lambda: self.writers[key],
                                           update_time=self.write_time)
                return SimpleNamespace(id=key, delete=release, create=create, get=get)
            return SimpleNamespace(document=marker)
        return SimpleNamespace(get=read, collection=markers)


@pytest.fixture
def hosted(monkeypatch):
    ledger = Ledger()
    monkeypatch.setenv("K_SERVICE", MONITOR_RELEASE_OWNER["service"])
    monkeypatch.setenv("K_REVISION", MONITOR_RELEASE_OWNER["service"] + "-local")
    monkeypatch.setattr(gate, "release_database", lambda: ledger)
    monkeypatch.setattr(gate.firestore, "transactional", lambda fn: fn)
    app = FastAPI()
    app.include_router(materials.router)
    app.include_router(rag_versions.router)
    app.dependency_overrides.update({
        require_admin: lambda: AdminIdentity(ACTOR, "iap", True),
        materials.registration_access_reason: lambda: "",
        materials.registration_driver: lambda: SimpleNamespace(background=True),
        get_settings: lambda: Settings(_env_file=None, material_registration_enabled=True)
    })
    return ledger, app, TestClient(app)


def test_open_routes_mark_only_writes_and_cover_all_material_writer_families(hosted):
    ledger, app, client = hosted
    seen = []
    def confirm(*args, **kwargs):
        (marker,) = ledger.writers.values()
        assert marker["revision"].endswith("-local") and marker["path"].endswith("/original-registrations")
        seen.append("accepted")
        # Promotion can acquire the service lock now; promotion's next scan
        # must see the in-flight writer before this handler hands off the Job.
        ledger.lock = {"acquiredAt": "now"}
        return {"dispatch": {"state": "received"}}, True
    def dispatch(*args, **kwargs):
        assert len(ledger.writers) == 1
        seen.append("job-submitted")
        return {"state": "preparing"}
    app.dependency_overrides[materials.material_registrations] = lambda: SimpleNamespace(confirm_existing=confirm)
    app.dependency_overrides[materials.registration_driver] = lambda: SimpleNamespace(dispatch=dispatch)
    base = f"/api/admin/materials/{LIB.id}"
    selected = {"path": LIB.folder + "/x.pdf", "generation": "2"}
    response = client.post(base + "/original-registrations", params={"bu": LIB.bu},
                           json={"confirmed": True, "batchId": str(uuid4()), "files": [selected]})
    assert response.status_code == 200, response.text
    assert seen == ["accepted", "job-submitted"] and not ledger.writers
    assert [row[0] for row in ledger.events] == ["lock", "reserve", "release"]
    app.dependency_overrides[materials.material_catalog] = lambda: SimpleNamespace(
        original_statuses=lambda *unused: {"files": []}, folders=lambda *unused: {"folders": []})
    assert client.post(base + "/originals/status", params={"bu": LIB.bu},
                       json={"prefix": LIB.folder, "files": [selected]}).status_code == 200
    assert client.get(base + "/folders", params={"bu": LIB.bu}).status_code == 200
    assert len(ledger.events) == 3
    # Every POST/PUT that could modify the new scheme is protected, including
    # future routes added to the same router.
    for route in materials.router.routes:
        if not route.methods.intersection({"POST", "PUT", "DELETE", "PATCH"}) or route.path == gate.STATUS_LOOKUP:
            continue
        path = route.path.format(library=LIB.id, batch_id=uuid4(), file_id=uuid4(), operation_id=uuid4())
        result = client.request(next(iter(route.methods)), path, params={"bu": LIB.bu}, json={})
        assert (result.status_code, result.json().get("detail")) == (503, gate.PAUSED), (path, result.text)
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None)
    for route in rag_versions.router.routes:
        if "POST" not in route.methods:
            continue
        path = route.path.format(library=LIB.id, command_id="a" * 32, old_id="old")
        assert client.post(path, json={}).status_code == 503
    assert not ledger.writers


def test_denied_lock_reads_fail_closed_while_folder_listing_and_summary_still_open(hosted):
    ledger, app, client = hosted
    ledger.denied = True
    base = f"/api/admin/materials/{LIB.id}"
    response = client.get("/api/admin/materials/libraries", params={"bu": LIB.bu})
    assert response.status_code == 200
    assert response.json()["registrationReadOnlyReason"] == gate.UNAVAILABLE
    assert response.json()["existingRegistrationEnabled"] is False
    assert client.post(base + "/original-registrations", json={}).status_code == 503
    assert not ledger.writers


def test_registration_get_reads_committed_intent_without_writing_receipt_or_index(hosted):
    ledger, app, client = hosted
    ledger.lock = {"acquiredAt": "now"}
    cloud = OriginalsCloud(LIB)
    service = MaterialRegistrations(nullcontext, lambda *_: cloud)
    key = uuid4()
    ctx = ExistingRegistration(LIB, ACTOR, key, cloud)
    source = cloud.source("receipt-only.pdf")
    record = ctx.new([cloud.sources[source["path"]]])
    cloud.storage.save_receipt(intent_path(LIB, ACTOR, key), {"state": "committed", "initial": record}, "0", {})
    before = deepcopy(cloud.storage.receipts)
    app.dependency_overrides[materials.material_registrations] = lambda: service
    url = f"/api/admin/materials/{LIB.id}/uploads/{key}/registration"
    reply = client.get(url, params={"bu": LIB.bu, "existing_only": "true"})
    assert reply.status_code == 200, reply.text
    assert [f["path"] for f in reply.json()["files"]] == [source["path"]]
    assert ledger.events == [] and cloud.storage.receipts == before and not cloud.ops
    # Existing workers still have the ability to publish the missing receipt.
    assert service.get(LIB, ACTOR, key)["files"][0]["path"] == source["path"]
    assert ctx.path in cloud.storage.receipts


def test_tombstones_follow_existing_service_promotion_contract():
    owner = {**MONITOR_RELEASE_OWNER, "targetRevision": "next", "intentPayloadSha256": "a" * 64,
             "staticContractSha256": "b" * 64, "releasedAt": "now", "lockState": "retired"}
    assert gate.release_in_progress({}) and gate.release_in_progress({**owner, "disposition": "authorized_post_recovery"})
    assert gate.release_in_progress({**owner, "project": "other", "disposition": "aborted_pre"})
    assert not gate.release_in_progress({**owner, "disposition": "aborted_pre"})
    assert not gate.release_in_progress(None)

@pytest.mark.parametrize("mode", ["accepted", "timeout", "rejected"])
def test_dispatch_handoff_survives_delayed_execution_and_unknown_ack(hosted, monkeypatch, mode):
    from requests import ReadTimeout
    from app.jobs.material_registration import run_registration
    from app.services.material_registration_driver import RegistrationDriver
    from app.services.material_upload_batches import paths
    from e2e.materials_worker_fixture import response
    from test_material_registrations import scenario

    ledger, _, _ = hosted
    service, _, batch, ids, _ = scenario()
    saved = service.confirm(LIB, ACTOR, batch, ids)
    owner = paths(LIB, ACTOR).rsplit("/", 1)[1]
    lock = gate.lock_document(ledger)
    calls = []
    def post(url, *, json, timeout):
        (entry,) = ledger.writers.values()
        args = json["overrides"]["containerOverrides"][0]["args"]
        assert args[-1] == "--release-handoff" and args[-2] == entry["dispatchToken"]
        assert entry["receiptPath"] == f"gs://{LIB.bucket}/{paths(LIB, ACTOR)}/registrations/{batch}.json"
        calls.append(url)
        if mode == "timeout":
            raise ReadTimeout("lost reply")
        return response(403 if mode == "rejected" else 200, {"name": gate.PARENT + "/operations/launch"})
    driver = RegistrationDriver(hosted=True, revision="oura-navi-monitor-local", release_lock=lock,
                                sessions=lambda: nullcontext(SimpleNamespace(post=post)))
    driver.etag = "verified"
    result = driver.dispatch(service, LIB, ACTOR, batch, saved)
    assert len(calls) == 1
    if mode == "rejected":
        assert result["dispatch"]["state"] == "failed" and not ledger.writers
        return
    token = result["dispatch"]["token"]
    assert result["dispatch"]["state"] == ("accepted" if mode == "accepted" else "uncertain")
    assert list(ledger.writers) == ["dispatch-" + token]
    job_name = driver.resource.rsplit("/", 1)[1]
    monkeypatch.setenv("CLOUD_RUN_JOB", job_name)
    assert not gate.acknowledge_handoff(LIB, uuid4(), token, owner) and ledger.writers

    # No listing is needed for safety. Even a worker which checked in and is
    # doing its final writes keeps its own token's fence until its work has ended.
    class Worker:
        def worker_dispatch(self, *args):
            assert "dispatch-" + token in ledger.writers
            return {"state": "preparing"}
        def advance_owner(self, *args, **kwargs):
            assert "dispatch-" + token in ledger.writers
            return {"state": "completed"}
    result = run_registration(Worker(), LIB, owner, batch, execution=job_name+"-exec",
                              dispatch_token=token, acknowledge=lambda: gate.acknowledge_handoff(LIB, batch, token, owner))
    assert result["state"] == "completed" and not ledger.writers


@pytest.mark.skipif(os.environ.get("MONITOR_RAG_TEST_EMULATOR") != "1", reason="local Firestore emulator")
def test_real_sdk_web_marker_job_handoff_and_conditional_release(monkeypatch):
    from fastapi import Request
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import firestore
    from app.jobs.material_registration import run_registration
    from app.services.material_upload_batches import paths
    from e2e.materials_worker_fixture import response
    from scripts.promotion_release_lock import acquire_release_lock, release_release_lock
    from test_material_registrations import scenario

    assert os.environ["FIRESTORE_EMULATOR_HOST"].startswith("127.0.0.1:")
    db = firestore.Client(project="demo-release-window-" + uuid4().hex[:7], database="lcs-user-data",
                          credentials=AnonymousCredentials())
    lock = gate.lock_document(db)
    markers = lock.collection(MATERIAL_INGRESS_COLLECTION)
    identity = {**MONITOR_RELEASE_OWNER, "targetRevision": "emulator", "intentPayloadSha256": "a" * 64,
                "staticContractSha256": "b" * 64}
    monkeypatch.setattr(gate, "release_database", lambda: db)
    monkeypatch.setenv("K_SERVICE", MONITOR_RELEASE_OWNER["service"])
    monkeypatch.setenv("K_REVISION", MONITOR_RELEASE_OWNER["service"] + "-local")
    service, cloud, batch, ids, clock = scenario(("probe.pdf",))
    seen = {}
    def submit(url, *, json, timeout):
        token = json["overrides"]["containerOverrides"][0]["args"][-2]
        assert json["overrides"]["containerOverrides"][0]["args"][-1] == "--release-handoff"
        seen["token"] = token
        assert acquire_release_lock(db, identity) == "acquired"
        rows = list(markers.stream())
        assert len(rows) == 2
        assert any(row.id == "dispatch-"+token and row.to_dict()["batchId"] == batch for row in rows)
        assert any(row.to_dict().get("method") == "POST" and row.to_dict()["startedAt"] for row in rows)
        return response(200, {"name": gate.PARENT + "/operations/accepted"})
    def driver(request: Request):
        worker = materials.registration_driver(request)
        worker.ready = lambda: None
        worker.etag = "local-verified"
        worker.sessions = lambda: nullcontext(SimpleNamespace(post=submit))
        return worker
    app = FastAPI()
    app.include_router(materials.router)
    app.dependency_overrides.update({
        require_admin: lambda: AdminIdentity(ACTOR, "iap", True), materials.registration_access_reason: lambda: "",
        materials.material_registrations: lambda: service, materials.registration_driver: driver,
        get_settings: lambda: Settings(_env_file=None, material_registration_enabled=True, material_storage_upload_enabled=True)
    })
    client = TestClient(app)
    url = f"/api/admin/materials/{LIB.id}/uploads/{batch}/registration"
    payload = {"confirm": True, "fileIds": ids}
    try:
        first = client.post(url, params={"bu": LIB.bu}, json=payload)
        assert first.status_code == 200, first.text
        assert first.json()["dispatch"]["state"] == "accepted"
        token = seen["token"]
        marker = markers.document("dispatch-" + token)
        assert [row.id for row in markers.stream()] == [marker.id]
        reply = client.post(url, params={"bu": LIB.bu}, json=payload)
        assert reply.status_code == 503 and reply.json()["detail"] == gate.PAUSED
        assert client.get(url, params={"bu": LIB.bu}).json()["dispatch"]["token"] == token
        expected_job = marker.get().to_dict()["job"].rsplit("/", 1)[1]
        monkeypatch.setenv("CLOUD_RUN_JOB", expected_job)
        owner = paths(LIB, ACTOR).rsplit("/", 1)[1]
        def finish_index(delay):
            assert marker.get().exists
            cloud.op_state = "done"
            cloud.docs.update(cloud.rows)
            cloud.search_hits.update(cloud.docs)
            clock[0] += delay
        result = run_registration(service, LIB, owner, batch, execution=expected_job + "-probe", dispatch_token=token,
                                  sleeper=finish_index, clock=lambda: clock[0], budget=300,
                                  acknowledge=lambda: gate.acknowledge_handoff(LIB, batch, token, owner))
        assert result["state"] == "completed" and list(markers.stream()) == [] and len(cloud.imports) == 1
        assert release_release_lock(db, identity) == "released"

        # Exercise the actual SDK's last-update precondition against a changed marker.
        created = marker.create({"version": 1})
        marker.update({"version": 2})
        assert not gate.release_marker(marker, created.update_time)
        assert marker.get().get("version") == 2
    finally:
        db.close()
