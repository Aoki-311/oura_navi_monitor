from copy import deepcopy
import json
import os
from types import SimpleNamespace

import pytest

from app import material_registration_contract as contract
from app.iap_job_contract import JOB_ACCOUNT, PROJECT_NUMBER, REGION, WEB_ACCOUNT, WEB_SERVICE
from app.release_scope import MONITOR_RELEASE_OWNER, service_lock_document_id
from scripts import material_writer_preflight as audit
from scripts.promotion_receipt_state import _validate_target_service
from scripts.release_workloads import RAG_FENCE_ENV, RAG_FENCE_VERSION, RAG_JOB, record_candidate_material_access

IMAGE = contract.IMAGE_REPOSITORY + "@sha256:" + "a" * 64
OLD = contract.IMAGE_REPOSITORY + "@sha256:" + "b" * 64
TARGET = WEB_SERVICE + "-candidate"
PREVIOUS = WEB_SERVICE + "-old"


class Store:
    def __init__(self, paths=(), contents=None):
        self.paths = paths
        self.contents = contents if contents is not None else {}
        self.cursor = ""
        self.size = None

    def collection(self, name):
        return Store((*self.paths, name), self.contents)

    document = collection

    def where(self, *, filter):
        assert (filter.field_path, filter.value) == ("state", ["queued", "running"])
        return self

    def select(self, fields):
        assert fields == [] or "kind" in fields
        return self

    def transaction(self, *, read_only):
        from unittest.mock import Mock
        assert read_only
        return Mock(_read_only=True, _max_attempts=1)

    def order_by(self, key):
        assert key == "__name__"
        return self

    def start_after(self, snapshot):
        from copy import copy
        result = copy(self)
        result.cursor = snapshot.id
        return result

    def limit(self, n):
        self.size = n
        return self

    def stream(self, *, transaction=None):
        if self.size != 1:
            assert transaction._read_only
        if self.cursor and self.contents.get((*self.paths, "fail-after")) == self.cursor:
            raise RuntimeError(f"second page denied after {self.cursor}")
        rows = self.contents.get(self.paths, {})
        if rows is True:
            rows = {"receipt-a": {"revision": TARGET}}
        keys = sorted(k for k in rows if k > self.cursor)[:self.size]
        return iter(SimpleNamespace(id=k, to_dict=lambda k=k: rows[k]) for k in keys)

    def get(self, *, field_paths):
        return SimpleNamespace(to_dict=lambda: self.contents.get(self.paths))


def revision(name, image, flags):
    return {"metadata": {"name": name, "namespace": PROJECT_NUMBER, "labels": {
                "serving.knative.dev/service": WEB_SERVICE, "cloud.googleapis.com/location": REGION}},
            "spec": {"serviceAccountName": WEB_ACCOUNT, "containers": [{
                "image": image.split("@")[0] + ":deployed",
                "env": [{"name": key, "value": value} for key, value in flags.items()]}]},
            "status": {"imageDigest": image}}


def worker(name, image, module):
    task = {"serviceAccountName": JOB_ACCOUNT, "containers": [{
        "image": image, "command": ["python"], "args": ["-m", module]}]}
    return {"metadata": {"name": name}, "spec": {"template": {"spec": {"template": {"spec": task}}}}}


class Cloud:
    def __init__(self, *, upload=False, mutate=False):
        env = contract.registration_environment(IMAGE, upload_enabled=upload)
        registration = contract.registration_job_name(IMAGE, upload_enabled=upload)
        self.jobs = [worker(registration, IMAGE, contract.MODULE), worker(contract.JOB_NAME, OLD, contract.MODULE)]
        if mutate:
            name = contract.versioned_mutation_name(IMAGE)
            env.update(MATERIAL_MUTATIONS_ENABLED="true", MATERIAL_MUTATION_JOB=name)
            self.jobs.append(worker(name, IMAGE, contract.MUTATION_MODULE))
        self.v2 = {registration: contract.job_spec(IMAGE, upload_enabled=upload)}
        if mutate:
            self.v2[name] = contract.mutation_job_spec(IMAGE, name)
        for job in self.v2.values():
            job.update(generation="3", observedGeneration="3", terminalCondition={"state": "CONDITION_SUCCEEDED"}, etag="revision-3")
        self.revisions = {TARGET: revision(TARGET, IMAGE, env),
                          PREVIOUS: revision(PREVIOUS, contract.PRE_MATERIALS_IMAGE, {})}
        routes = [{"revisionName": PREVIOUS, "percent": 100},
                  {"revisionName": TARGET, "tag": "candidate", "percent": 0}]
        self.service = {"metadata": {"generation": 1}, "spec": {"traffic": deepcopy(routes)},
                        "status": {"observedGeneration": 1, "traffic": routes}}
        self.operations = []
        self.executions = []
        self.fs = Store()
        self.calls = []

    def call(self, *args):
        self.calls.append(args)
        if args[:3] == ("run", "services", "describe"):
            return deepcopy(self.service)
        if args[:3] == ("run", "revisions", "describe"):
            return deepcopy(self.revisions[args[3]])
        if args == ("run", "revisions", "list", f"--service={WEB_SERVICE}", f"--region={REGION}"):
            return deepcopy(list(self.revisions.values()))
        if args == ("run", "jobs", "list", f"--region={REGION}"):
            return deepcopy(self.jobs)
        if args == ("run", "jobs", "executions", "list", f"--region={REGION}"):
            return deepcopy(self.executions)
        raise AssertionError(args)

    def read_job(self, name):
        self.calls.append(("v2-job", name))
        return deepcopy(self.v2[name])

    def list_operations(self):
        self.calls.append(("pending-operations",))
        return deepcopy(self.operations)

    def inventory(self):
        return audit.collect_material_writers(self.call, self.fs, candidate_revision=TARGET, candidate_image=IMAGE, list_operations=self.list_operations, read_job=self.read_job)


def test_promoted_candidate_alias_is_one_writer_but_no_longer_a_zero_traffic_candidate(tmp_path):
    # The promoted service's request and Cloud Run readback encode the same
    # candidate alias and 100% allocation on two rows and one row respectively.
    cloud = Cloud(upload=True)
    cloud.service["metadata"]["name"] = WEB_SERVICE
    cloud.service["spec"]["traffic"] = [{"revisionName": TARGET, "tag": "candidate"},
                                        {"revisionName": TARGET, "percent": 100}]
    cloud.service["status"]["traffic"] = [{"revisionName": TARGET, "tag": "candidate", "percent": 100}]
    del cloud.revisions[PREVIOUS]

    report = cloud.inventory()
    audit.require_material_cutover(report)
    assert report["routes"] == [(TARGET, "", 100), (TARGET, "candidate", 0)]
    assert [row["revision"] for row in report["ingress"]] == [TARGET]
    assert report["ingress"][0]["registrationCompatible"]
    assert report["ingress"][0]["flags"]["MATERIAL_STORAGE_UPLOAD_ENABLED"]
    _validate_target_service(cloud.service, project=contract.PROJECT, region=REGION,
                             service_name=WEB_SERVICE, target_revision=TARGET)
    with pytest.raises(ValueError, match="zero-traffic"):
        record_candidate_material_access(cloud.call, TARGET, IMAGE, 1, tmp_path / "readback.json")
    assert not (tmp_path / "readback.json").exists()


def test_tag_moving_to_a_different_revision_is_still_a_routing_conflict():
    cloud = Cloud()
    cloud.service["status"]["traffic"] = [{"revisionName": PREVIOUS, "percent": 100, "tag": "candidate"}]
    with pytest.raises(ValueError, match="entry points disagree"):
        cloud.inventory()


@pytest.mark.parametrize("old_revision", ["active", "unverified", "retired"])
def test_candidate_and_strict_release_check_old_processes_even_without_a_tag(tmp_path, old_revision):
    cloud = Cloud(upload=True)
    prior = WEB_SERVICE + "-draining"
    cloud.revisions[prior] = revision(prior, OLD, {})
    if old_revision == "retired":
        cloud.revisions[prior]["status"]["conditions"] = [{"type": "Active", "status": "False", "reason": "Retired"}]

    def read(*parts):
        if parts[:3] == ("run", "revisions", "list") and old_revision == "unverified":
            raise ValueError("Revision inventory not available")
        return cloud.call(*parts)

    output = tmp_path / "candidate.json"
    record_candidate_material_access(read, TARGET, IMAGE, 1, output)
    candidate = json.loads(output.read_text())
    allowed = old_revision == "retired"
    assert candidate["registrationCompatibility"] == ("compatible" if allowed else "browse-only")
    if allowed:
        assert not candidate["retirementCheckReason"]
    else:
        assert (prior if old_revision == "active" else "not available") in candidate["retirementCheckReason"]

    # The formal URL and the candidate alias have converged. The old process
    # remains relevant even though both URLs now target the same new revision.
    cloud.service["spec"]["traffic"] = [{"revisionName": TARGET, "tag": "candidate"},
                                        {"revisionName": TARGET, "percent": 100}]
    cloud.service["status"]["traffic"] = [{"revisionName": TARGET, "tag": "candidate", "percent": 100}]
    def strict():
        report = audit.collect_material_writers(read, cloud.fs, candidate_revision=TARGET, candidate_image=IMAGE,
                                              list_operations=cloud.list_operations, read_job=cloud.read_job)
        audit.require_material_cutover(report)
    if allowed:
        strict()
    else:
        with pytest.raises(ValueError, match=prior if old_revision == "active" else "not available"):
            strict()


@pytest.mark.parametrize(("upload", "mutate"), [(False, False), (True, False), (True, True)])
def test_first_cutover_inventories_originals_upload_and_versioned_workers(upload, mutate):
    cloud = Cloud(upload=upload, mutate=mutate)
    cloud.jobs.append(worker(RAG_JOB, OLD, audit.LEGACY_MODULE))
    # An idle non-selected worker may have older options and a different image.
    cloud.jobs[-1]["spec"]["template"]["spec"]["template"]["spec"]["serviceAccountName"] = "legacy"
    report = cloud.inventory()
    audit.require_material_cutover(report)
    route = next(r for r in report["ingress"] if r["revision"] == TARGET)
    assert route["flags"] == {"MATERIAL_REGISTRATION_ENABLED": True, "MATERIAL_STORAGE_UPLOAD_ENABLED": upload,
                               "MATERIAL_MUTATIONS_ENABLED": mutate}
    assert route["registrationCompatible"] and route["legacyApi"] == "disabled"
    assert set(route["requiredJobs"]) == ({contract.registration_job_name(IMAGE, upload_enabled=upload)}
                                         | ({contract.versioned_mutation_name(IMAGE)} if mutate else set()))
    assert set(report["jobs"]) == {r["metadata"]["name"] for r in cloud.jobs}
    assert cloud.calls[-1][1:3] == ("services", "describe")


def test_zero_percent_old_tag_is_inventoried_with_actual_digest_not_environment():
    cloud = Cloud()
    other = WEB_SERVICE + "-old-tag"
    cloud.revisions[other] = revision(other, OLD, contract.registration_environment(IMAGE, upload_enabled=True))
    for plane in ("spec", "status"):
        cloud.service[plane]["traffic"].append({"tag": "legacy", "revisionName": other})
    report = cloud.inventory()
    row = next(r for r in report["ingress"] if r["revision"] == other)
    assert not row["registrationCompatible"] and row["image"] == OLD
    with pytest.raises(ValueError, match=other):
        audit.require_material_cutover(report)
    # Turning off modern flags doesn't prove the older HTTP replacement API is closed.
    cloud.revisions[other] = revision(other, OLD, {RAG_FENCE_ENV: RAG_FENCE_VERSION})
    with pytest.raises(ValueError, match=other):
        audit.require_material_cutover(cloud.inventory())


def test_two_verified_web_revisions_can_coexist_but_legacy_writes_block_modern():
    cloud = Cloud()
    cloud.revisions[PREVIOUS] = revision(PREVIOUS, IMAGE, contract.registration_environment(IMAGE, upload_enabled=False))
    audit.require_material_cutover(cloud.inventory())
    cloud.revisions[PREVIOUS] = revision(PREVIOUS, IMAGE, {RAG_FENCE_ENV: RAG_FENCE_VERSION})
    with pytest.raises(ValueError, match="prevents the candidate material API"):
        audit.require_material_cutover(cloud.inventory())
    cloud.revisions[TARGET] = revision(TARGET, IMAGE, {RAG_FENCE_ENV: RAG_FENCE_VERSION})
    audit.require_material_cutover(cloud.inventory())


@pytest.mark.parametrize("job_name", [contract.JOB_NAME, RAG_JOB, contract.MUTATION_JOB_NAME,
                                      contract.versioned_mutation_name(OLD), contract.upload_job_name(OLD),
                                      contract.registration_job_name(OLD, upload_enabled=False)])
def test_unfinished_execution_blocks_even_when_job_missing_or_beyond_first_page(job_name):
    cloud = Cloud()
    cloud.executions = [{"status": {"completionTime": "2026-12-06T00:00:00Z"}}] * 110
    cloud.executions.append({"metadata": {"name": "still-pending", "labels": {"run.googleapis.com/job": job_name}},
                             "status": {}})
    report = cloud.inventory()
    assert report["activeExecutions"] == [{"job": job_name, "execution": "still-pending", "requestAssociation": "unavailable"}]
    with pytest.raises(ValueError, match="still-pending"):
        audit.require_material_cutover(report)


@pytest.mark.parametrize("bad", ["marker", "commands", "lease", "unknown-owner", "desired-tag", "selected-job"])
def test_incomplete_or_busy_inventory_cannot_pass(bad):
    cloud = Cloud()
    if bad == "marker":
        from app.release_scope import MATERIAL_INGRESS_COLLECTION
        cloud.fs.contents[(MONITOR_RELEASE_OWNER["releaseLockCollection"], service_lock_document_id(MONITOR_RELEASE_OWNER),
                           MATERIAL_INGRESS_COLLECTION)] = True
    elif bad == "commands":
        cloud.fs.contents[("monitor_rag_commands",)] = True
    elif bad == "lease":
        from app.domain.rag_versions import LIBRARIES
        cloud.fs.contents[("monitor_rag_replacements", next(iter(LIBRARIES)))] = {"token": "unresolved"}
    elif bad == "unknown-owner":
        cloud.executions = [{"metadata": {"name": "unknown"}, "status": {}}]
    elif bad == "desired-tag":
        cloud.service["spec"]["traffic"].append({"revisionName": PREVIOUS, "tag": "new"})
    else:
        next(iter(cloud.v2.values()))["template"]["template"]["containers"][0]["image"] = OLD
    with pytest.raises(ValueError):
        audit.require_material_cutover(cloud.inventory())


def test_zero_percent_preview_records_readable_unknown_legacy_but_never_ignores_a_failed_cloud_read():
    cloud = Cloud()
    cloud.revisions[PREVIOUS]["spec"]["containers"][0].update(command=["other-server"])
    args = dict(candidate_revision=TARGET, candidate_image=IMAGE)
    report = audit.collect_material_ingress(cloud.call, **args, tolerate_unverified_peers=True)
    peer = next(row for row in report["ingress"] if row["revision"] == PREVIOUS)
    assert peer["registrationCompatible"] is False and peer["image"] == contract.PRE_MATERIALS_IMAGE and peer["reason"]
    assert not any(call[:2] == ("run", "jobs") for call in cloud.calls)
    with pytest.raises(ValueError, match="entrypoint"):
        audit.collect_material_ingress(cloud.call, **args)
    def unavailable(*parts):
        if PREVIOUS in parts:
            raise ValueError("Provider read denied")
        return cloud.call(*parts)
    with pytest.raises(ValueError, match="Provider read denied"):
        audit.collect_material_ingress(unavailable, **args, tolerate_unverified_peers=True)
    cloud.revisions[TARGET]["spec"]["containers"][0].update(command=["other-server"])
    with pytest.raises(ValueError, match="entrypoint"):
        audit.collect_material_ingress(cloud.call, **args, tolerate_unverified_peers=True)


def test_routing_change_while_draining_requires_another_preflight():
    cloud = Cloud()
    def race(*parts):
        result = cloud.call(*parts)
        if "executions" in parts:
            cloud.service["metadata"]["generation"] = 2
            cloud.service["status"]["observedGeneration"] = 2
        return result
    with pytest.raises(ValueError, match="routing changed"):
        audit.collect_material_writers(race, cloud.fs, candidate_revision=TARGET, candidate_image=IMAGE,
                                      list_operations=cloud.list_operations, read_job=cloud.read_job)


def test_candidate_receipt_refuses_promotion_during_retirement_inventory(tmp_path):
    cloud = Cloud(upload=True)

    def read(*parts):
        result = cloud.call(*parts)
        if parts[:3] == ("run", "revisions", "list"):
            cloud.service["metadata"]["generation"] = cloud.service["status"]["observedGeneration"] = 2
            cloud.service["spec"]["traffic"] = [{"revisionName": TARGET, "tag": "candidate"},
                                                {"revisionName": TARGET, "percent": 100}]
            cloud.service["status"]["traffic"] = [{"revisionName": TARGET, "tag": "candidate", "percent": 100}]
        return result

    output = tmp_path / "candidate.json"
    with pytest.raises(ValueError, match="routing changed"):
        record_candidate_material_access(read, TARGET, IMAGE, 1, output)
    assert not output.exists()


def pending_op(kind="Execution", **meta):
    return {"name": f"projects/{PROJECT_NUMBER}/locations/{REGION}/operations/op-123",
            "metadata": {"@type": "type.googleapis.com/google.cloud.run.v2." + kind, **meta}}


def test_pending_material_run_checked_before_executions_and_survives_its_handoff():
    cloud = Cloud()
    name = contract.versioned_mutation_name(OLD)
    path = f"projects/{contract.PROJECT}/locations/{REGION}/jobs/{name}"
    cloud.operations = [pending_op(job=path, name=path + "/executions/waiting")]
    report = cloud.inventory()
    assert report["pendingOperations"][0]["job"] == name and not report["activeExecutions"]
    assert cloud.calls.index(("pending-operations",)) < next(i for i,args in enumerate(cloud.calls) if "executions" in args)
    with pytest.raises(ValueError, match="op-123"):
        audit.require_material_cutover(report)

    def handoff():
        # The operation completed just before this read. Its execution is now visible.
        cloud.executions = [{"metadata": {"name": "handed-off", "labels": {"run.googleapis.com/job": name}}}]
        return []
    cloud.list_operations = handoff
    with pytest.raises(ValueError, match="handed-off"):
        audit.require_material_cutover(cloud.inventory())


def inventory_paths():
    from app.release_scope import MATERIAL_INGRESS_COLLECTION
    return ((MONITOR_RELEASE_OWNER["releaseLockCollection"], service_lock_document_id(MONITOR_RELEASE_OWNER),
             MATERIAL_INGRESS_COLLECTION), ("monitor_rag_commands",))


def test_old_worker_without_web_marker_can_be_traced_using_its_effective_args():
    cloud = Cloud()
    ids = {"library": "lcs-library", "batchId": "3ff003cf-7154-4efe-b124-fbe64aec5da7",
           "dispatchToken": "b96445b8-5bf3-407d-b9cf-998505411bef"}
    args = ["-m", contract.MODULE, "--library", ids["library"], "--owner", "private-operator",
            "--batch", ids["batchId"], "--dispatch-token", ids["dispatchToken"]]
    containers = [{"command": ["python"], "args": args}]
    cloud.operations = [pending_op(job=RAG_JOB, template={"containers": containers})]
    cloud.executions = [{"metadata": {"name": "real-execution", "labels": {"run.googleapis.com/job": RAG_JOB}},
                         "spec": {"template": {"spec": {"containers": containers}}}}]
    report = cloud.inventory()
    assert not report["activeWebRequests"]
    for row in [*report["activeExecutions"], *report["pendingOperations"]]:
        assert row["requestAssociation"] == "identified" and ids.items() <= row.items()
        assert "private-operator" not in str(row)


def test_all_in_flight_writers_and_late_pages_are_reported_together(monkeypatch):
    from app.domain.rag_versions import LIBRARIES

    monkeypatch.setattr(audit, "_INVENTORY_PAGE_SIZE", 2)
    cloud = Cloud()
    markers, commands = inventory_paths()
    cloud.fs.contents[markers] = {
        f"mark-{i}": {"kind": "job_handoff" if i % 2 else "http", "batchId": f"batch-{i}", "revision": PREVIOUS}
        for i in range(5)
    }
    cloud.fs.contents[commands] = {
        f"cmd-{i}": {"kind": "advance", "state": "running", "body": {"library": "test-lib", "runId": f"run-{i}"}}
        for i in range(4)
    }
    lib = next(iter(LIBRARIES))
    cloud.fs.contents[("monitor_rag_replacements", lib)] = {"token": "unresolved"}
    op = pending_op(job=RAG_JOB)
    cloud.operations = [op, op, {**op, "name": op["name"].replace("op-123", "op-456")}]
    cloud.executions = [{"metadata": {"name": "exec-1", "labels": {"run.googleapis.com/job": RAG_JOB}}}] * 2
    cloud.executions.append({"metadata": {"name": "exec-2"}})
    report = cloud.inventory()
    assert report["activityCounts"] == {"requestMarkers": 5, "legacyCommands": 4, "leasedLibraries": 1,
                                         "pendingOperations": 2, "activeExecutions": 2}
    assert [row["requestId"] for row in report["activeWebRequests"]] == sorted(cloud.fs.contents[markers])
    assert [row["commandId"] for row in report["legacyWork"]["pendingCommandRows"]] == sorted(cloud.fs.contents[commands])
    with pytest.raises(ValueError) as raised:
        audit.require_material_cutover(report)
    message = str(raised.value)
    for identifier in [*cloud.fs.contents[markers], *cloud.fs.contents[commands], "op-123", "op-456", "exec-1", "exec-2"]:
        assert message.count(identifier) == 1
    assert lib in message and "batch-4" in message and "run-3" in message


@pytest.mark.parametrize("source", [0, 1], ids=["web-and-worker-markers", "legacy-commands"])
def test_any_failed_inventory_page_prevents_even_a_partial_receipt(monkeypatch, source):
    monkeypatch.setattr(audit, "_INVENTORY_PAGE_SIZE", 2)
    cloud = Cloud()
    path = inventory_paths()[source]
    cloud.fs.contents[path] = {str(i): {} for i in range(6)}
    cloud.fs.contents[(*path, "fail-after")] = "3"
    with pytest.raises(RuntimeError, match="second page denied after 3"):
        cloud.inventory()


@pytest.mark.skipif(os.getenv("MONITOR_RAG_TEST_EMULATOR") != "1", reason="local Firestore emulator")
def test_real_firestore_full_inventory_after_overwrite_and_drain():
    from uuid import uuid4
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import firestore
    from app.release_scope import MATERIAL_INGRESS_COLLECTION
    from app.services.material_release_window import lock_document

    assert os.environ["FIRESTORE_EMULATOR_HOST"].startswith("127.0.0.1:")
    db = firestore.Client(project="demo-inventory-" + uuid4().hex[:7], database="lcs-user-data", credentials=AnonymousCredentials())
    markers = lock_document(db).collection(MATERIAL_INGRESS_COLLECTION)
    commands = db.collection("monitor_rag_commands")
    for ref, count, record in [(markers, 401, {"kind": "job_handoff", "batchId": "old"}),
                                (commands, 201, {"kind": "advance", "state": "running", "body": {"library": "library1"}})]:
        batch = db.batch()
        for index in reversed(range(count)):
            batch.set(ref.document(f"item-{index:03}"), record)
        batch.commit()
    batch = db.batch()
    batch.update(markers.document("item-400"), {"batchId": "new"})
    batch.update(commands.document("item-000"), {"state": "done"})
    batch.update(commands.document("item-200"), {"state": "queued", "body.library": "library2"})
    batch.commit()
    cloud = Cloud()
    cloud.fs = db
    report = cloud.inventory()
    assert report["activityCounts"]["requestMarkers"] == 401
    assert report["activityCounts"]["legacyCommands"] == 200
    assert [r["requestId"] for r in report["activeWebRequests"]] == [f"item-{i:03}" for i in range(401)]
    assert report["activeWebRequests"][-1]["batchId"] == "new"
    queue = report["legacyWork"]["pendingCommandRows"]
    assert [r["commandId"] for r in queue] == [f"item-{i:03}" for i in range(1, 201)]
    assert queue[-1]["state"] == "queued" and queue[-1]["library"] == "library2"


@pytest.mark.parametrize("row", [pending_op("Service"), pending_op("Job"), pending_op(job="monitor-hourly-refresh"),
                                 pending_op(job=contract.JOB_NAME) | {"done": True}])
def test_unrelated_known_operations_and_completed_runs_do_not_block(row):
    cloud = Cloud()
    cloud.operations = [row]
    audit.require_material_cutover(cloud.inventory())


@pytest.mark.parametrize("row", [
    pending_op(), pending_op("FutureType"), pending_op(job="elsewhere", name=f"projects/{PROJECT_NUMBER}/locations/{REGION}/jobs/{RAG_JOB}/executions/task"),
    pending_op(job="projects/foreign/locations/us-central1/jobs/job"),
])
def test_unattributable_pending_operation_is_recorded_and_prevents_traffic(row):
    cloud = Cloud()
    cloud.operations = [row]
    report = cloud.inventory()
    assert report["pendingOperations"][0]["job"] is None
    with pytest.raises(ValueError, match="unverified"):
        audit.require_material_cutover(report)


def test_operation_pages_use_pinned_credentials_and_fail_closed_on_partial_reads(monkeypatch):
    from google.auth.transport import requests as transport
    session = SimpleNamespace()
    calls = []
    fail = False
    class Provider:
        def __init__(self, credentials):
            assert credentials is session

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def get(self, url, *, params, timeout):
            assert url == f"https://run.googleapis.com/v2/projects/{contract.PROJECT}/locations/{REGION}/operations"
            assert params["filter"] == "done:false" and params["pageSize"] == 100 and timeout == 30
            calls.append(params.copy())
            def check():
                if fail and params.get("pageToken"):
                    raise ValueError("read denied")
            data = {"operations": [pending_op(job=RAG_JOB)]} if params.get("pageToken") else {"nextPageToken": "next"}
            return SimpleNamespace(raise_for_status=check, json=lambda: data)
    monkeypatch.setattr(transport, "AuthorizedSession", Provider)
    assert len(audit.pending_run_operations(session)) == 1
    assert [p.get("pageToken") for p in calls] == [None, "next"]
    fail = True
    with pytest.raises(ValueError, match="read denied"):
        audit.pending_run_operations(session)


@pytest.mark.parametrize("fault", ["originals-flag", "wrong-generation", "extra-task", "mutation-flag"])
def test_only_selected_worker_is_rechecked_with_the_full_v2_runtime_contract(fault):
    cloud = Cloud(upload=fault == "mutation-flag", mutate=fault == "mutation-flag")
    target = next(reversed(cloud.v2)) if fault == "mutation-flag" else next(iter(cloud.v2))
    job = cloud.v2[target]
    if fault in ("originals-flag", "mutation-flag"):
        key = "MATERIAL_STORAGE_UPLOAD_ENABLED" if fault == "originals-flag" else "MATERIAL_MUTATIONS_ENABLED"
        flag = next(row for row in job["template"]["template"]["containers"][0]["env"] if row["name"] == key)
        flag["value"] = "true" if flag["value"] == "false" else "false"
    elif fault == "wrong-generation":
        job["observedGeneration"] = "2"
    else:
        job["template"]["taskCount"] = 2
    report = cloud.inventory()
    with pytest.raises(ValueError, match="Web-selected material worker"):
        audit.require_material_cutover(report)
    assert not report["selectedJobs"][target]["ready"]
    assert {cmd[1] for cmd in cloud.calls if cmd[0] == "v2-job"} == set(cloud.v2)
    assert contract.JOB_NAME in report["jobs"] and contract.JOB_NAME not in report["selectedJobs"]
