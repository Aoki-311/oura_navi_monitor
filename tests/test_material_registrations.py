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


def directory_inventory(lib, generations, documents, *, complete=True):
    from app.domain.material_originals import OriginalInventory
    from app.repositories.material_catalog import MaterialCatalog
    catalog = MaterialCatalog(sessions=nullcontext)
    catalog._objects = lambda *_: {"items": [{"name": path, "size": "4", "generation": version}
                                              for path, version in generations.items()]}
    catalog._documents = lambda *_: {"documents": [{"name": f"{lib.resource}/branches/0/documents/{doc['id']}", **doc}
                                                    for doc in documents]}
    sources, source_complete, refs, index_complete, unlinked = catalog._snapshot(lib, fresh=True)
    return OriginalInventory((sources, source_complete, refs, complete and index_complete, unlinked))


class Store:
    def __init__(self, *, migrated=True):
        self.receipts, self.generations, self.holds = {}, {}, {}
        self.migration = {}
        self.summaries = {}
        self.lock = Lock()
        if migrated:
            from app.services.material_admission_migration import migrate
            for lib in CATALOG.values():
                migrate(self, lib)

    def registration_page(self, lib, cursor, page_size):
        prefix = f"_monitor_uploads/v1/{lib.bu}/{lib.id}/"
        names = sorted(k for k in self.receipts if k.startswith(prefix) and k > cursor)
        return names[:page_size], names[page_size-1] if len(names) > page_size else ""

    def receipt(self, path):
        with self.lock:
            store = self.migration if "/admission-migration/v1/" in path else self.receipts
            return deepcopy(store.get(path, (None, "0")))

    def save_receipt(self, path, value, version, summary):
        with self.lock:
            store = self.migration if "/admission-migration/v1/" in path else self.receipts
            if store.get(path, (None, "0"))[1] != version:
                return False
            store[path] = deepcopy(value), str(int(version) + 1)
            self.summaries[path] = deepcopy(summary)
            return True

    def set_import_hold(self, path, generation, token, *, enabled):
        with self.lock:
            if enabled:
                if self.generations.get(path) != generation or self.holds.get(path, token) != token:
                    raise VersionConflict("GCSバージョンまたは保護状態が変わりました。")
                self.holds[path] = token
            elif self.holds.get(path) == token:
                del self.holds[path]

    def metadata(self, path):
        return {"generation": self.generations[path]} if path in self.generations else None

    def delete_manifest(self, path, generation):
        with self.lock:
            if not path.endswith("/manifest.jsonl") or self.generations.get(path) != str(generation):
                return False
            del self.generations[path]
            return True


class Cloud:
    def __init__(self):
        self.storage = Store()
        self.index = self
        self.rows, self.docs, self.imports, self.search_hits = {}, {}, [], set()
        self.op_state = "waiting"
        self.lose_ack = False
        self.ack_state = "unknown"
        self.observations = []
        self.blocked = set()

    def final_inventory(self):
        return directory_inventory(LIB, self.storage.generations, self.docs.values())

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

    def current_document(self, row, *, allow_self_parent=False):
        doc = self.docs.get(row["id"])
        if doc and doc != row:
            raise VersionConflict("wrong existing record")
        return doc is not None

    def prepare_submission(self, uri, attempt_token):
        pass

    def submit_manifest(self, uri, *, attempt_token):
        self.imports.append(uri)
        if self.lose_ack:
            raise ConnectionError("after acceptance")
        return "test-operation"

    def submission_result(self, uri, attempt_token, *, read_only=False):
        return self.submission_state(uri, attempt_token), None

    def imports_pending(self):
        return self.op_state == "waiting"

    def submission_state(self, uri, attempt_token):
        self.observations.append((uri, attempt_token))
        return self.ack_state if attempt_token else "unknown"

    def valid_operation(self, name):
        return name == "test-operation"

    def operation(self, name):
        assert name == "test-operation"
        return self.op_state, None

    def searchable(self, row, *, cursor=None):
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


def legacy_consent(svc, batch, ids):
    """Receipt saved by the previously deployed multi-row manifest implementation."""
    from app.domain.rag_versions import digest
    with svc.context(LIB, ACTOR, batch) as ctx:
        record = svc.preview(ctx)
        record.update(phase="preparing", selection=digest(sorted(ids)))
        assert ctx.write(record, "0")


@pytest.mark.parametrize("implementation", ["single", "multi", "legacy-batch"])
def test_upload_closes_only_after_confirming_a_lost_receipt(implementation):
    names = ("one.pdf",) if implementation == "single" else ("one.pdf", "two.pdf")
    svc, cloud, batch, ids, clock = scenario(names)
    if implementation == "legacy-batch":
        legacy_consent(svc, batch, ids)
    else:
        svc.confirm(LIB, ACTOR, batch, ids)
    cloud.lose_ack, cloud.op_state = True, "done"
    for _ in range(16):
        if svc.advance(LIB, ACTOR, batch)["state"] == "verifying":
            break
    expected = 2 if implementation == "multi" else 1
    assert len(cloud.imports) == expected
    clock[0] += INDEX_WAIT + 1
    for _ in range(8):
        view = svc.advance(LIB, ACTOR, batch)
        if view["state"] == "failed":
            break
    assert view["recoveryAction"] == "verify" and view["reasonCode"] == "manual_confirmation_required"
    assert all(f["reasonCode"] == view["reasonCode"] and f["status"] == "failed" for f in view["files"])
    assert len(cloud.storage.holds) == len(ids) + expected
    assert svc.retry_once(LIB, ACTOR, batch)[1]
    cloud.docs.update(cloud.rows)
    # Per-file uploads are prepared directly from the upload receipt.
    if implementation == "multi":
        with svc.context(LIB, ACTOR, batch) as ctx:
            record, _ = ctx.read()
            from app.services.material_registrations import UploadedFiles
            cloud.docs.update((r["id"], r) for r in (UploadedFiles(ctx).row(f) for f in record["entries"].values()))
    cloud.search_hits.update(cloud.docs)
    for _ in range(10):
        if svc.advance(LIB, ACTOR, batch)["state"] == "completed":
            break
    assert svc.get(LIB, ACTOR, batch)["state"] == "completed"
    assert len(cloud.imports) == expected and not cloud.storage.holds


def test_existing_originals_only_worker_cannot_resume_an_accepted_upload(monkeypatch):
    import sys
    from app.jobs import material_registration as job
    from app.settings import Settings

    full, cloud, batch, ids, _ = scenario()
    full.confirm(LIB, ACTOR, batch, ids)
    restricted = MaterialRegistrations(nullcontext, lambda *_: cloud, originals_only=True)
    owner = paths(LIB, ACTOR).rsplit("/", 1)[1]
    from app.iap_job_contract import IMAGE_REPOSITORY
    image = IMAGE_REPOSITORY + "@sha256:" + "a" * 64
    monkeypatch.setenv(job.IMAGE_ENV, image)
    monkeypatch.setenv(job.PROTOCOL_ENV, str(job.REGISTRATION_PROTOCOL_VERSION))
    monkeypatch.setenv("CLOUD_RUN_JOB", job.registration_job_name(image, upload_enabled=False))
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
    assert len([path for path in cloud.storage.receipts if "/registrations/" in path]) == 1
    assert len([path for path in cloud.storage.receipts if "/version-claims/" in path]) == 1
    assert not cloud.imports
    svc.advance(LIB,ACTOR,batch)
    svc.advance(LIB,ACTOR,batch)
    assert len(cloud.imports)==1 and len(cloud.manifest.splitlines())==1 and len(cloud.rows)==1


def test_verify_each_row_after_lro_partial_then_retry_and_late_search():
    svc, cloud, batch, ids, _ = scenario()
    legacy_consent(svc, batch, ids)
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
    cloud.lose_ack = False
    assert svc.advance(LIB, ACTOR, batch, retry=True)["state"] == "verifying"
    assert len(cloud.imports) == 1 and cloud.observations[-1][0] == cloud.imports[0]
    cloud.ack_state = "succeeded"
    svc.advance(LIB, ACTOR, batch)
    cloud.docs.update(cloud.rows)
    cloud.search_hits.update(cloud.rows)
    assert svc.advance(LIB, ACTOR, batch)["state"] == "completed" and len(cloud.imports) == 1


def test_generation_change_between_manifest_and_import_stops_before_submission():
    svc, cloud, batch, ids,_=scenario(("a.txt",))
    svc.confirm(LIB,ACTOR,batch,ids)
    svc.advance(LIB,ACTOR,batch)
    cloud.storage.generations[LIB.folder+"/a.txt"]="202"
    result=svc.advance(LIB,ACTOR,batch)
    assert result["state"]=="failed" and not result["retryable"] and not cloud.imports



def test_index_probe_rotates_past_first_six_and_rechecks_originals():
    svc, cloud, batch, ids, _ = scenario([f"{n}.txt" for n in range(8)])
    legacy_consent(svc, batch, ids)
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
    def unknown(uri, *, attempt_token):
        cloud.imports.append(uri)
        raise VersionConflict("operator name missing after POST")
    cloud.submit_manifest = unknown
    cloud.ack_state = "succeeded"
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
            claimed, won = service.reserve_dispatch(lib, actor, batch_id, "received")
            if not won:
                return claimed
            self.kicks.append(record["state"])
            self.worker = (claimed["dispatch"]["token"], "local-execution")
            return service.worker_dispatch(lib, actor, batch_id, *self.worker)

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
    service.advance(LIB,ACTOR,batch,worker=driver.worker)
    service.advance(LIB,ACTOR,batch,worker=driver.worker)
    cloud.op_state = "failed"
    assert service.advance(LIB,ACTOR,batch,worker=driver.worker)["state"] == "failed"
    driver.is_ready = False
    unavailable = post({"retry":True},url+"/advance")
    assert unavailable.status_code == 503 and "受付はそのまま" in unavailable.json()["detail"]
    assert service.get(LIB,ACTOR,batch)["state"]=="failed"
    driver.is_ready = True
    with ThreadPoolExecutor(2) as pool:
        retried = list(pool.map(lambda _:post({"retry":True},url+"/advance"),range(2)))
    assert all(r.status_code == 200 and r.json()["state"] == "importing" for r in retried)
    assert driver.kicks == ["preparing","importing"]


def test_first_completion_reprobes_search_for_earlier_verified_file():
    svc, cloud, batch, ids, _ = scenario()
    legacy_consent(svc, batch, ids)
    cloud.op_state = "done"
    for _ in range(4):
        svc.advance(LIB, ACTOR, batch)
    first, last = cloud.rows
    cloud.docs.update(cloud.rows)
    cloud.search_hits.add(first)
    assert [r["status"] for r in svc.advance(LIB, ACTOR, batch)["files"]] == ["verified", "prepared"]
    cloud.search_hits = {last}
    partial = svc.advance(LIB, ACTOR, batch)
    assert partial["state"] == "verifying" and partial["files"][0]["status"] == "prepared"
    assert svc.get(LIB, ACTOR, batch) == partial
    cloud.search_hits.add(first)
    assert svc.advance(LIB, ACTOR, batch)["state"] == "completed" and len(cloud.imports) == 1


def test_ordinary_unknown_with_changed_source_retains_only_unresolved_work_until_receipt():
    from app.domain.material_paths import path_reservation
    from app.services.material_upload_batches import MaterialUploadBatches
    svc, cloud, batch, ids, clock = scenario()
    legacy_consent(svc, batch, ids)
    cloud.lose_ack = True
    for _ in range(3):
        svc.advance(LIB, ACTOR, batch)
    first, last = cloud.rows.values()
    other_path = LIB.folder + "/b.pdf"
    foreign = {"owner": "another-holder"}
    # Simulate the historical loss of the acknowledgement followed by a source change.
    cloud.storage.generations[LIB.folder + "/a.pdf"] = "102"
    cloud.docs[last["id"]] = last
    cloud.search_hits.add(last["id"])
    seen = svc.advance(LIB, ACTOR, batch)
    assert [f["status"] for f in seen["files"]] == ["failed", "verified"]
    assert seen["state"] == "verifying" and len(cloud.imports) == 1
    clock[0] += INDEX_WAIT + 1
    assert svc.advance(LIB, ACTOR, batch)["retryable"]
    with pytest.raises(UploadIssue, match="処理中"):
        MaterialUploadBatches.reserve_add(cloud.storage, None, LIB, path_reservation(LIB, other_path), foreign)
    assert svc.request_retry(LIB, ACTOR, batch)["state"] == "verifying"
    assert svc.advance(LIB, ACTOR, batch)["state"] == "verifying" and len(cloud.imports) == 1
    cloud.ack_state = "failed"
    stopped = svc.advance(LIB, ACTOR, batch)
    assert stopped["state"] == "failed" and not stopped["retryable"]
    assert [f["status"] for f in stopped["files"]] == ["failed", "verified"]
    for path in (LIB.folder + "/a.pdf", other_path):
        MaterialUploadBatches.reserve_add(cloud.storage, None, LIB, path_reservation(LIB, path), foreign)
    assert len(cloud.imports) == 1


@pytest.mark.parametrize("old_phase", ["failed", "submit", "submitting"])
def test_old_ambiguous_retry_or_crash_cannot_replay_without_original_attempt(old_phase):
    svc, cloud, batch, ids, clock = scenario(("old.pdf",))
    svc.confirm(LIB, ACTOR, batch, ids)
    svc.advance(LIB, ACTOR, batch)
    receipt_path = f"{paths(LIB, ACTOR)}/registrations/{batch}.json"
    receipt, version = cloud.storage.receipt(receipt_path)
    receipt.update(phase=old_phase, unknown=True, observeSince=clock[0] - INDEX_WAIT - 2)
    if old_phase == "failed":
        receipt.update(resume="submit", retryable=False, error="old failure")
    if old_phase == "submitting":
        receipt["operation"] = "test-operation"  # belongs to a previous attempt
        cloud.op_state = "failed"
    assert cloud.storage.save_receipt(receipt_path, receipt, version, {})
    if old_phase == "failed":
        assert svc.retry_once(LIB, ACTOR, batch)[1]
    for _ in range(2):
        result = svc.advance(LIB, ACTOR, batch, retry=True)
        assert result["state"] in {"verifying", "failed"} and not cloud.imports
        clock[0] += INDEX_WAIT + 1
    assert cloud.observations and cloud.observations[-1][1] is None


def test_partial_failure_retries_only_missing_and_never_a_changed_source():
    svc, cloud, batch, ids, clock = scenario(("changed.pdf", "already.pdf", "missing.pdf"))
    legacy_consent(svc, batch, ids)
    cloud.lose_ack = True
    for _ in range(4):
        svc.advance(LIB, ACTOR, batch)
    changed, already, missing = cloud.rows.values()
    cloud.storage.generations[LIB.folder+"/changed.pdf"] = "102"
    cloud.docs[already["id"]] = already
    cloud.search_hits.add(already["id"])
    cloud.ack_state = "failed"
    partial = svc.advance(LIB, ACTOR, batch)
    assert partial["state"] == "failed" and partial["retryable"]
    assert len(cloud.imports) == 1 and not cloud.storage.holds
    cloud.lose_ack = False
    assert svc.advance(LIB, ACTOR, batch, retry=True)["state"] == "importing"
    import json
    assert [json.loads(line)["id"] for line in cloud.manifest.splitlines()] == [missing["id"]]
    cloud.docs[missing["id"]] = missing
    cloud.search_hits.add(missing["id"])
    cloud.op_state = "done"
    svc.advance(LIB, ACTOR, batch)
    closed = svc.advance(LIB, ACTOR, batch)
    assert closed["state"] == "failed" and not closed["retryable"]
    assert [row["status"] for row in closed["files"]] == ["failed", "verified", "verified"]


def test_new_batch_keeps_other_original_available_while_first_ack_is_unknown():
    from app.domain.material_paths import path_reservation
    from app.services.material_upload_batches import MaterialUploadBatches
    import json

    svc, cloud, batch, ids, clock = scenario(("first.pdf", "second.pdf"))
    manifest_rows = {}
    write_manifest = cloud.write_manifest

    def store_manifest(path, data, batch_id):
        row, = [json.loads(line) for line in data.splitlines()]
        manifest_rows[f"gs://{LIB.bucket}/{path}"] = row
        return write_manifest(path, data, batch_id)

    def submit(uri, *, attempt_token):
        cloud.imports.append(uri)
        row = manifest_rows[uri]
        if row["structData"]["title"] == "first.pdf":
            raise ConnectionError("response lost")
        cloud.docs[row["id"]] = row
        cloud.search_hits.add(row["id"])
        return "test-operation"

    cloud.write_manifest, cloud.submit_manifest, cloud.op_state = store_manifest, submit, "done"
    receipt, accepted = svc.accept_once(LIB, ACTOR, batch, ids)
    assert accepted and receipt["kind"] == "uploaded_files"
    assert svc.accept_once(LIB, ACTOR, batch, ids) == (receipt, False)
    for _ in range(15):
        current = svc.advance(LIB, ACTOR, batch)
        if current["files"][1]["status"] == "verified":
            break
    assert current["state"] == "verifying"
    assert [f["status"] for f in current["files"]] == ["verifying", "verified"]
    assert len(set(cloud.imports)) == len(cloud.imports) == 2
    assert set(cloud.storage.holds) == {LIB.folder+"/first.pdf", cloud.imports[0].split("/", 3)[-1]}
    # Another operation may immediately use the successful sibling's path.
    MaterialUploadBatches.reserve_add(cloud.storage, None, LIB, path_reservation(LIB, LIB.folder+"/second.pdf"),
                                      {"owner": "another-holder"})
    with pytest.raises(UploadIssue, match="処理中"):
        MaterialUploadBatches.reserve_add(cloud.storage, None, LIB, path_reservation(LIB, LIB.folder+"/first.pdf"),
                                          {"owner": "another-holder"})
    clock[0] += INDEX_WAIT + 1
    assert svc.advance(LIB, ACTOR, batch)["retryable"]
    assert svc.get(LIB, ACTOR, batch)["files"][1]["status"] == "verified"
    assert svc.request_retry(LIB, ACTOR, batch)["state"] == "verifying"
    assert svc.advance(LIB, ACTOR, batch)["state"] == "verifying" and len(cloud.imports) == 2
    first = manifest_rows[cloud.imports[0]]
    cloud.docs[first["id"]] = first
    cloud.search_hits.add(first["id"])
    cloud.ack_state = "succeeded"
    assert svc.advance(LIB, ACTOR, batch)["state"] == "completed"
    assert len(cloud.imports) == 2 and not cloud.storage.holds
