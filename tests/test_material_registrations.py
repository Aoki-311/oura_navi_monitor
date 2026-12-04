from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from hashlib import sha256
from threading import Lock
from uuid import uuid4

import pytest
from requests import ConnectionError

from app.domain.rag_versions import VersionConflict
from app.repositories.material_catalog import CATALOG
from app.services.material_manifests import build_registration_row
from app.services.material_registrations import INDEX_WAIT, MaterialRegistrations
from app.services.material_upload_batches import UploadIssue, UploadPlan, paths, prepare


LIB = CATALOG["misw-product-base_1795660923957"]
ACTOR = "a@example.com"


class Store:
    def __init__(self):
        self.receipts, self.generations = {}, {}
        self.lock = Lock()

    def receipt(self, path):
        with self.lock:
            return deepcopy(self.receipts.get(path, (None, "0")))

    def save_receipt(self, path, value, version, summary):
        with self.lock:
            if self.receipts.get(path, (None, "0"))[1] != version:
                return False
            self.receipts[path] = deepcopy(value), str(int(version) + 1)
            return True

    def metadata(self, path):
        return {"generation": self.generations[path]} if path in self.generations else None


class Cloud:
    def __init__(self):
        self.storage = Store()
        self.index = self
        self.rows, self.docs, self.imports, self.search_hits = {}, {}, [], set()
        self.op_state = "waiting"
        self.lose_ack = False
        self.blocked = set()

    def source_paths(self):
        return self.storage.generations

    def references(self):
        return {}

    def row(self, item):
        if item["relativePath"] in self.blocked:
            raise VersionConflict("旧版と同じ名前です。")
        return build_registration_row(LIB, item, item["targetPath"])

    def check_file(self, item, batch, owner):
        self.check_generation(item, item["generation"])

    def check_generation(self, item, generation):
        if self.storage.generations[item["targetPath"]] != generation:
            raise VersionConflict("generation changed")

    def prepare(self, item, batch, owner, row):
        self.check_file(item, batch, owner)
        self.rows[row["id"]] = deepcopy(row)
        return item["generation"]

    def write_manifest(self, path, data, batch):
        self.storage.generations[path] = "99"
        self.manifest = data
        return "99"

    def reserve_uploaded_registration(self, item, batch_id, owner):
        from app.services.material_upload_batches import MaterialUploadBatches
        from app.domain.material_paths import path_reservation
        MaterialUploadBatches.reserve_add(self.storage, None, LIB, path_reservation(LIB, item["targetPath"]),
                                          {"owner":owner, "uploadRegistration":batch_id, "fileId":item["fileId"]})

    def current_document(self, row):
        doc = self.docs.get(row["id"])
        if doc and doc != row:
            raise VersionConflict("wrong existing record")
        return doc is not None

    def submit_manifest(self, uri):
        self.imports.append(uri)
        if self.lose_ack:
            raise ConnectionError("after acceptance")
        return "test-operation"

    def valid_operation(self, name):
        return name == "test-operation"

    def operation(self, name):
        assert name == "test-operation"
        return self.op_state, None

    def searchable(self, row):
        return row["id"] in self.search_hits


def scenario(names=("a.pdf", "b.pdf")):
    clock = [2_000_000_000.0]
    cloud = Cloud()
    service = MaterialRegistrations(nullcontext, lambda *_args: cloud, lambda: clock[0])
    batch = str(uuid4())
    owner = paths(LIB, ACTOR).rsplit("/", 1)[1]
    plan = UploadPlan.model_validate({"batchId":batch, "prefix":LIB.folder, "mode":"add",
        "files":[{"fileId":str(uuid4()), "size":4, "sha256":sha256(name.encode()).hexdigest(),
                  "relativePath":name} for name in names]})
    receipt = prepare(LIB, plan)
    receipt.update(_owner=owner, state="awaiting_confirmation")
    for item in receipt["files"]:
        item.update(status="uploaded",generation="101",uri=f"gs://{LIB.bucket}/{item['targetPath']}")
        cloud.storage.generations[item["targetPath"]] = "101"
    cloud.storage.save_receipt(f"{paths(LIB, ACTOR)}/batches/{batch}.json", receipt,"0",{})
    return service, cloud, batch, [f["fileId"] for f in receipt["files"]], clock


def test_existing_originals_only_worker_cannot_resume_an_accepted_upload(monkeypatch):
    import sys
    from app.jobs import material_registration as job
    from app.settings import Settings

    full, cloud, batch, ids, _ = scenario()
    full.confirm(LIB, ACTOR, batch, ids)
    restricted = MaterialRegistrations(nullcontext, lambda *_: cloud, originals_only=True)
    owner = paths(LIB, ACTOR).rsplit("/", 1)[1]
    monkeypatch.setenv("CLOUD_RUN_JOB", job.JOB_NAME)
    monkeypatch.setattr(sys, "argv", ["worker", "--library", LIB.id, "--owner", owner, "--batch", batch])
    monkeypatch.setattr(job, "get_settings", lambda: Settings(_env_file=None, material_registration_enabled=True,
                                                               material_storage_upload_enabled=False))
    monkeypatch.setattr(job, "MaterialRegistrations", lambda **scope: MaterialRegistrations(nullcontext, lambda *_: cloud, **scope))
    monkeypatch.setattr(job, "run_registration", lambda service, lib, actor, key, **kwargs: service.advance_owner(lib, actor, key))
    with pytest.raises(UploadIssue) as denied:
        job.main()
    assert denied.value.status == 404 and cloud.imports == []
    with pytest.raises(UploadIssue) as denied:
        restricted.get(LIB, ACTOR, batch, existing_only=True)
    assert denied.value.status == 404


def test_explicit_consent_filters_blocked_files_and_scopes_history():
    svc, cloud, batch, ids, _ = scenario()
    cloud.blocked.add("a.pdf")
    preview = svc.get(LIB,ACTOR,batch)
    assert preview["state"] == "not_started" and preview["files"][0]["status"] == "blocked"
    with pytest.raises(UploadIssue):
        svc.advance(LIB,ACTOR,batch)
    with pytest.raises(UploadIssue):
        svc.confirm(LIB,ACTOR,batch,ids)
    assert len(cloud.storage.receipts)==1
    # Parallel identical operator clicks reserve only this one batch.
    with ThreadPoolExecutor(2) as pool:
        assert all(s["state"]=="preparing" for s in pool.map(lambda _:svc.confirm(LIB,ACTOR,batch,ids[1:]),range(2)))
    with pytest.raises(UploadIssue):
        svc.get(LIB,"other@example.com",batch)
    with pytest.raises(UploadIssue):
        svc.get(CATALOG["lcs-product-base_1791122993584"],ACTOR,batch)
    assert len(cloud.storage.receipts)==2 and not cloud.imports
    svc.advance(LIB,ACTOR,batch)
    svc.advance(LIB,ACTOR,batch)
    assert len(cloud.imports)==1 and len(cloud.manifest.splitlines())==1 and len(cloud.rows)==1


def test_verify_each_row_after_lro_partial_then_retry_and_late_search():
    svc, cloud, batch, ids, _ = scenario()
    svc.confirm(LIB,ACTOR,batch,ids)
    for _ in range(3):
        svc.advance(LIB,ACTOR,batch)
    assert len(cloud.imports)==1
    cloud.op_state="failed"
    first, second=list(cloud.rows.values())
    cloud.docs[first["id"]]=deepcopy(first)
    assert svc.advance(LIB,ACTOR,batch)["state"]=="failed"
    svc.advance(LIB,ACTOR,batch)
    assert len(cloud.imports)==1
    svc.advance(LIB,ACTOR,batch,retry=True)
    assert len(cloud.imports)==2 and cloud.imports[0] != cloud.imports[1]
    assert len(cloud.manifest.splitlines()) == 1 and second["id"].encode() in cloud.manifest
    cloud.op_state="done"
    assert svc.advance(LIB,ACTOR,batch)["state"]=="verifying"
    cloud.docs[second["id"]]=deepcopy(second)
    cloud.search_hits.add(second["id"])
    result=svc.advance(LIB,ACTOR,batch)
    assert result["state"]=="verifying"
    assert [f["status"] for f in result["files"]]==["prepared","verified"]
    cloud.search_hits.add(first["id"])
    assert svc.advance(LIB,ACTOR,batch)["state"]=="completed"
    assert svc.advance_owner(LIB,paths(LIB,ACTOR).split("/")[-1],batch)["state"]=="completed"


def test_unknown_ack_checks_visibility_without_blind_duplicate_and_all_blocked():
    svc, cloud, batch, ids, clock=scenario(("a.txt",))
    cloud.blocked.add("a.txt")
    with pytest.raises(UploadIssue):
        svc.confirm(LIB,ACTOR,batch,[])
    cloud.blocked.clear()
    svc.confirm(LIB,ACTOR,batch,ids)
    svc.advance(LIB,ACTOR,batch)
    cloud.lose_ack=True
    assert svc.advance(LIB,ACTOR,batch)["state"]=="verifying"
    assert len(cloud.imports)==1
    clock[0]+=INDEX_WAIT+1
    assert svc.advance(LIB,ACTOR,batch)["state"]=="failed"
    assert len(cloud.imports)==1
    cloud.lose_ack=False
    svc.advance(LIB,ACTOR,batch,retry=True)
    assert cloud.imports[0]==cloud.imports[1]


def test_generation_change_between_manifest_and_import_stops_before_submission():
    svc, cloud, batch, ids,_=scenario(("a.txt",))
    svc.confirm(LIB,ACTOR,batch,ids)
    svc.advance(LIB,ACTOR,batch)
    cloud.storage.generations[LIB.folder+"/a.txt"]="202"
    result=svc.advance(LIB,ACTOR,batch)
    assert result["state"]=="failed" and not result["retryable"] and not cloud.imports



def test_index_probe_rotates_past_first_six_and_rechecks_originals():
    svc, cloud, batch, ids, _ = scenario([f"{n}.txt" for n in range(8)])
    svc.confirm(LIB, ACTOR, batch, ids)
    for _ in range(9):
        svc.advance(LIB, ACTOR, batch)
    cloud.op_state = "done"
    svc.advance(LIB, ACTOR, batch)
    rows = list(cloud.rows.values())
    cloud.docs.update(cloud.rows)
    cloud.search_hits.update(row["id"] for row in rows[6:])
    svc.advance(LIB, ACTOR, batch)
    snapshot = svc.advance(LIB, ACTOR, batch)
    assert [f["status"] for f in snapshot["files"]] == ["prepared"] * 6 + ["verified"] * 2
    cloud.search_hits.update(cloud.rows)
    cloud.storage.generations[LIB.folder + "/6.txt"] = "103"
    assert svc.advance(LIB, ACTOR, batch)["state"] == "failed"


def test_malformed_saved_destination_never_reaches_import():
    svc, cloud, batch, ids, _ = scenario(("a.txt",))
    svc.confirm(LIB, ACTOR, batch, ids)
    reg = f"{paths(LIB, ACTOR)}/registrations/{batch}.json"
    record, version = cloud.storage.receipt(reg)
    record["entries"][ids[0]]["row"]["content"]["uri"] = "gs://foreign/materials/forged.pdf"
    cloud.storage.save_receipt(reg, record, version, {})
    with pytest.raises(VersionConflict):
        svc.advance(LIB, ACTOR, batch)
    assert not cloud.imports and not cloud.rows


def test_backend_rejects_changed_consent_set_without_creating_registration():
    svc, cloud, batch, ids, _ = scenario()
    assert len(svc.get(LIB, ACTOR, batch)["files"]) == 2
    cloud.storage.generations[LIB.folder + "/b.pdf"] = "1001"
    with pytest.raises(UploadIssue):
        svc.confirm(LIB, ACTOR, batch, ids)
    preview = svc.get(LIB, ACTOR, batch)
    assert [f["status"] for f in preview["files"]] == ["pending", "blocked"]
    assert len(cloud.storage.receipts) == 1
    svc.confirm(LIB, ACTOR, batch, [ids[0]])


def test_existing_index_reference_with_another_id_excludes_only_that_file():
    svc, cloud, batch, ids, _ = scenario()
    cloud.references = lambda: {LIB.folder + "/a.pdf": {"historical-id"}}
    preview = svc.get(LIB, ACTOR, batch)
    assert [f["status"] for f in preview["files"]] == ["blocked", "pending"]
    assert svc.confirm(LIB, ACTOR, batch, [ids[1]])["state"] == "preparing"


def test_document_metadata_jsonl_transport_and_ambiguous_operation_response(monkeypatch):
    from app.repositories.material_registration import RegistrationIndex
    index = RegistrationIndex(LIB)
    operation = LIB.resource + "/branches/0/operations/import-27"
    expected_uri = f"gs://{LIB.bucket}/_monitor_uploads/example/manifest.jsonl"
    def api(method, path, **kwargs):
        assert method == "POST" and path == LIB.resource + "/branches/default_branch/documents:import"
        assert kwargs["json"] == {"gcsSource":{"inputUris":[expected_uri],"dataSchema":"document"},
                                  "autoGenerateIds":False,"reconciliationMode":"INCREMENTAL"}
        return {"name":operation}
    monkeypatch.setattr(index, "_api", api)
    assert index.submit_manifest(expected_uri) == operation
    assert not index.valid_operation(operation.replace(LIB.id, "another-library"))
    svc, cloud, batch, ids, _ = scenario(("only.txt",))
    svc.confirm(LIB, ACTOR, batch, ids)
    svc.advance(LIB, ACTOR, batch)
    def unknown(uri):
        cloud.imports.append(uri)
        raise VersionConflict("operator name missing after POST")
    cloud.submit_manifest = unknown
    assert svc.advance(LIB, ACTOR, batch)["state"] == "verifying"
    cloud.docs.update(cloud.rows)
    cloud.search_hits.update(cloud.rows)
    assert svc.advance(LIB, ACTOR, batch)["state"] == "completed"
    assert len(cloud.imports) == 1


def test_retry_acknowledgement_is_durable_before_worker_and_keeps_same_plan():
    svc, cloud, batch, ids, _ = scenario(("a.txt",))
    svc.confirm(LIB, ACTOR, batch, ids)
    svc.advance(LIB, ACTOR, batch)
    svc.advance(LIB, ACTOR, batch)
    cloud.op_state = "failed"
    assert svc.advance(LIB, ACTOR, batch)["state"] == "failed"
    with ThreadPoolExecutor(2) as pool:
        assert all(r["state"] == "importing" and not r["error"] for r in pool.map(
            lambda _: svc.request_retry(LIB, ACTOR, batch), range(2)))
    assert svc.get(LIB, ACTOR, batch)["state"] == "importing" and len(cloud.imports) == 1
    assert svc.advance(LIB, ACTOR, batch)["state"] == "importing" and len(cloud.imports) == 2
    cloud.op_state = "done"
    svc.advance(LIB, ACTOR, batch)
    cloud.storage.generations[LIB.folder + "/a.txt"] = "999"
    result = svc.advance(LIB, ACTOR, batch)
    assert result["state"] == "failed" and not result["retryable"]
    assert svc.request_retry(LIB, ACTOR, batch) == result


def test_http_feature_gate_and_only_one_dispatch_on_duplicate_consent_and_retry():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routers.materials import router, material_registrations, registration_driver
    from app.security.auth import AdminIdentity, require_admin
    from app.settings import Settings, get_settings

    service, cloud, batch, ids, _ = scenario(("single.txt",))
    config = Settings(_env_file=None, material_storage_upload_enabled=True)
    class Driver:
        background = True
        def __init__(self):
            self.kicks = []
            self.is_ready = True

        def ready(self):
            if not self.is_ready:
                raise VersionConflict("job unavailable")

        def dispatch(self, service, lib, actor, batch_id, record, **kwargs):
            self.kicks.append(record["state"])
            return record

    app, driver = FastAPI(), Driver()
    app.include_router(router)
    app.dependency_overrides[material_registrations] = lambda: service
    app.dependency_overrides[registration_driver] = lambda: driver
    app.dependency_overrides[get_settings] = lambda: config
    app.dependency_overrides[require_admin] = lambda: AdminIdentity(ACTOR, "iap", True)
    client = TestClient(app)
    url = f"/api/admin/materials/{LIB.id}/uploads/{batch}/registration"
    def post(body, route=url):
        return client.post(route, params={"bu":LIB.bu},json=body)
    payload = {"confirm":True,"fileIds":ids}
    assert post(payload).status_code == 403
    config.material_registration_enabled = True
    assert post({"confirm":False,"fileIds":ids}).status_code == 400
    assert post({"confirm":1,"fileIds":ids}).status_code == 422
    assert post({"retry":False},url+"/advance").status_code == 409
    driver.is_ready = False
    unavailable = post(payload)
    assert unavailable.status_code == 503 and "まだ受け付けていません" in unavailable.json()["detail"]
    assert len(cloud.storage.receipts) == 1
    driver.is_ready = True
    with ThreadPoolExecutor(2) as pool:
        assert all(r.status_code == 200 for r in pool.map(lambda _:post(payload),range(2)))
    assert driver.kicks == ["preparing"]
    driver.is_ready = False
    assert post(payload).status_code == 200 and driver.kicks == ["preparing"]
    driver.is_ready = True
    service.advance(LIB,ACTOR,batch)
    service.advance(LIB,ACTOR,batch)
    cloud.op_state = "failed"
    assert service.advance(LIB,ACTOR,batch)["state"] == "failed"
    driver.is_ready = False
    unavailable = post({"retry":True},url+"/advance")
    assert unavailable.status_code == 503 and "受付はそのまま" in unavailable.json()["detail"]
    assert service.get(LIB,ACTOR,batch)["state"]=="failed"
    driver.is_ready = True
    with ThreadPoolExecutor(2) as pool:
        retried = list(pool.map(lambda _:post({"retry":True},url+"/advance"),range(2)))
    assert all(r.status_code == 200 and r.json()["state"] == "importing" for r in retried)
    assert driver.kicks == ["preparing","importing"]
