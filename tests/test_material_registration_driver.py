from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.domain.rag_versions import VersionConflict
from app.iap_job_contract import IMAGE_REPOSITORY, PROJECT_NUMBER, REGION, WEB_ACCOUNT
from app.jobs.material_registration import run_registration
from app.material_registration_contract import (IMAGE_ENV, MUTATION_JOB_ENV, MUTATION_JOB_NAME, PROTOCOL_ENV, job_spec,
                                                mutation_job_spec, versioned_mutation_name)
from app.repositories.material_catalog import CATALOG
from app.repositories.rag_worker import LOCATION, REVISIONS, RUN, SERVICE, WORKER_ACCOUNT
from app.services.material_registration_driver import JOB_RESOURCE, MODULE, RegistrationDriver, MaterialMutationDriver
from app.services.material_upload_batches import StoredOwner, UploadIssue, paths
from test_material_registrations import scenario, LIB as REG_LIB, ACTOR as REG_ACTOR
from test_material_mutation_service import setup as mutation_scenario, LIB as MUT_LIB, ACTOR as MUT_ACTOR
from e2e.materials_worker_fixture import LocalWorkerControl, response


LIB = next(iter(CATALOG.values()))
OWNER = sha256(b"operator@example.invalid").hexdigest()


@pytest.fixture(autouse=True)
def enable_registration(monkeypatch):
    monkeypatch.setenv(PROTOCOL_ENV, "2")
    settings = SimpleNamespace(material_registration_enabled=True, material_storage_upload_enabled=True, material_mutations_enabled=True)
    monkeypatch.setenv(IMAGE_ENV, LocalWorkerControl.image)
    monkeypatch.setenv(MUTATION_JOB_ENV, MUTATION_JOB_NAME)
    monkeypatch.setattr("app.services.material_registration_driver.get_settings", lambda: settings)


class JobAPI:
    def __init__(self, fault=None, driver_type=RegistrationDriver, mutation_name=MUTATION_JOB_NAME):
        self.worker = driver_type
        self.mutation_name = mutation_name
        self.resource = (job_spec(LocalWorkerControl.image)["name"] if driver_type is RegistrationDriver
                         else mutation_job_spec(LocalWorkerControl.image, mutation_name)["name"])
        self.fault = fault
        self.executions = []

    def get(self, url, **kwargs):
        web = f"{LOCATION}/services/{SERVICE}/revisions/{SERVICE}-candidate"
        if url == RUN + web:
            return response(200, {"name": web, "containers": [{"image": LocalWorkerControl.image}]})
        assert url == RUN + self.resource
        if self.fault == "missing":
            return response(404, {})
        if self.worker is RegistrationDriver:
            spec = job_spec(LocalWorkerControl.image)["template"]
        else:
            spec = mutation_job_spec(LocalWorkerControl.image, self.mutation_name)["template"]
        task = spec["template"]
        worker = task["containers"][0]
        if self.fault == "account":
            task["serviceAccount"] = "other"
        if self.fault == "disabled":
            worker["env"] = []
        if self.fault == "image":
            worker["image"] = LocalWorkerControl.image[:-1] + "f"
        if self.fault == "short":
            task["timeout"] = "30s"
        return response(200, {"name": self.resource, "generation": "2", "observedGeneration": "2",
                              "terminalCondition": {"state": "CONDITION_SUCCEEDED"}, "etag": "v2",
                              "template": spec})

    def post(self, url, *, json, timeout):
        if url == RUN + self.resource + ":testIamPermissions":
            return response(200, {"permissions": ["run.jobs.run"] if self.fault == "no-overrides" else json["permissions"]})
        assert url == RUN + self.resource + ":run"
        self.executions.append(json)
        return response(200, {"name": LOCATION + "/operations/test"})


@pytest.mark.parametrize("fault", ["missing", "account", "disabled", "short", "no-overrides", "image"])
def test_misbound_or_unready_worker_cannot_be_dispatched(monkeypatch, fault):
    monkeypatch.setenv("K_SERVICE", SERVICE)
    api = JobAPI(fault)
    driver = RegistrationDriver(hosted=True, revision=SERVICE+"-candidate", sessions=lambda: nullcontext(api))
    with pytest.raises(VersionConflict):
        driver.ready()
    assert not api.executions


@pytest.mark.parametrize(("case", "can_send", "v1_reads"), [
    ("pinned", True, 0), ("tag", True, 1), ("wrong-repository", False, 0),
    ("other-digest", False, 1), ("unresolved-tag", False, 1), ("wrong-revision", False, 1),
])
def test_dispatch_resolves_tag_to_the_actual_web_image_before_run(monkeypatch, case, can_send, v1_reads):
    monkeypatch.setenv("K_SERVICE", SERVICE)
    api = JobAPI()
    get_job = api.get
    revision = SERVICE + "-candidate"
    web = f"{LOCATION}/services/{SERVICE}/revisions/{revision}"
    declared = {"pinned": LocalWorkerControl.image, "wrong-repository": "foreign/monitor:release"}.get(
        case, IMAGE_REPOSITORY + ":release")
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        if url == RUN + web:
            return response(200, {"name": web, "containers": [{"image": declared}]})
        if url == f"{REVISIONS}/{revision}":
            digest = {"other-digest": "sha256:" + "f" * 64, "unresolved-tag": None}.get(case, LocalWorkerControl.image)
            return response(200, {
                "metadata": {"name": SERVICE + "-another" if case == "wrong-revision" else revision,
                             "namespace": PROJECT_NUMBER,
                             "labels": {"cloud.googleapis.com/location": REGION, "serving.knative.dev/service": SERVICE}},
                "spec": {"serviceAccountName": WEB_ACCOUNT, "containers": [{"image": declared}]},
                "status": {"imageDigest": digest},
            })
        return get_job(url, **kwargs)

    api.get = get
    driver = RegistrationDriver(hosted=True, revision=revision, sessions=lambda: nullcontext(api))
    service, _, batch, ids, _ = scenario()
    record = service.confirm(REG_LIB, REG_ACTOR, batch, ids)
    receipt = driver.dispatch(service, REG_LIB, REG_ACTOR, batch, record, confirmed=True)
    assert calls.count(f"{REVISIONS}/{revision}") == v1_reads
    assert receipt["dispatch"]["state"] == ("accepted" if can_send else "failed")
    assert len(api.executions) == int(can_send)


@pytest.mark.parametrize("upload_enabled", [False, True])
def test_registration_candidate_requires_the_matching_upload_mode(monkeypatch, upload_enabled):
    settings = SimpleNamespace(material_registration_enabled=True, material_storage_upload_enabled=upload_enabled)
    monkeypatch.setattr("app.services.material_registration_driver.get_settings", lambda: settings)
    monkeypatch.setenv("K_SERVICE", SERVICE)
    api = JobAPI()
    original_get = api.get
    job = {**job_spec(LocalWorkerControl.image, upload_enabled=upload_enabled), "generation":"2", "observedGeneration":"2", "etag":"worker-2",
           "terminalCondition":{"state":"CONDITION_SUCCEEDED"}}
    api.resource = job["name"]
    worker_env = job["template"]["template"]["containers"][0]["env"]
    upload_flag = next(e for e in worker_env if e["name"] == "MATERIAL_STORAGE_UPLOAD_ENABLED")
    upload_flag["value"] = str(upload_enabled).lower()
    api.get = lambda url, **kw: response(200, job) if url == RUN + job["name"] else original_get(url, **kw)
    driver = RegistrationDriver(hosted=True, revision=SERVICE+"-candidate", sessions=lambda: nullcontext(api))
    driver.ready()
    upload_flag["value"] = str(not upload_enabled).lower()
    with pytest.raises(VersionConflict):
        driver.ready()
    assert not api.executions


@pytest.mark.parametrize("wrong_name,mutation_enabled,protocol", [(False, False, "2"), (True, False, "2"),
                                                                 (False, True, "2"), (False, False, "1")])
def test_upload_worker_accepts_only_the_pinned_add_only_configuration(monkeypatch, wrong_name, mutation_enabled, protocol):
    import sys
    from app.jobs import material_registration as job

    expected = job_spec(LocalWorkerControl.image)["name"].rsplit("/", 1)[1]
    monkeypatch.setenv(PROTOCOL_ENV, protocol)
    monkeypatch.setenv("CLOUD_RUN_JOB", JOB_RESOURCE.rsplit("/", 1)[-1] if wrong_name else expected)
    monkeypatch.setattr(sys, "argv", [job.__name__, "--library", LIB.id, "--owner", OWNER, "--batch", str(uuid4())])
    monkeypatch.setattr(job, "get_settings", lambda: SimpleNamespace(material_registration_enabled=True,
                        material_storage_upload_enabled=True, material_mutations_enabled=mutation_enabled))
    calls = []
    monkeypatch.setattr(job, "MaterialRegistrations", lambda **scope: calls.append(scope))
    monkeypatch.setattr(job, "run_registration", lambda *_, **__: {"state":"completed"})
    if wrong_name or mutation_enabled or protocol != "2":
        with pytest.raises(SystemExit):
            job.main()
        assert calls == []
    else:
        job.main()
        assert calls == [{"for_job":True, "originals_only":False, "allow_replacement_uploads":False}]


def test_only_scoped_job_is_started_without_passing_email_or_selectable_runtime_overrides(monkeypatch):
    monkeypatch.setenv("K_SERVICE", SERVICE)
    api = JobAPI()
    driver = RegistrationDriver(hosted=True, revision=SERVICE+"-candidate", sessions=lambda: nullcontext(api))
    service, _, batch, ids, _ = scenario()
    active = service.confirm(REG_LIB, REG_ACTOR, batch, ids)
    owner = paths(REG_LIB, REG_ACTOR).rsplit("/", 1)[1]
    driver.ready()
    accepted = driver.dispatch(service, REG_LIB, REG_ACTOR, batch, active, confirmed=True)
    assert accepted["dispatch"]["state"] == "accepted"
    assert api.executions == [{"etag": "v2", "overrides": {"containerOverrides": [
        {"args": ["-m", MODULE, "--library", REG_LIB.id, "--owner", owner, "--batch", str(batch),
                  "--dispatch-token", accepted["dispatch"]["token"]]}
    ]}}]
    driver.dispatch(None, LIB, "operator@example.invalid", batch, {"state": "completed"}, retry=True)
    assert len(api.executions) == 1


def test_worker_resumes_from_receipt_and_consumes_operator_retry_once():
    results = iter([UploadIssue(503, "receipt busy"), {"state":"preparing"}, {"state":"importing"},
                    {"state":"verifying"}, {"state":"completed"}])
    attempts = []
    waits = []

    class Steps:
        def advance_owner(self, library, owner, batch, *, retry):
            attempts.append(retry)
            result = next(results)
            if isinstance(result, Exception):
                raise result
            return result

    assert run_registration(Steps(), LIB, OWNER, uuid4(), retry=True, sleeper=waits.append)["state"] == "completed"
    assert attempts == [True, True, False, False, False]
    assert waits == [5]  # Only the transient error requires backoff.


@pytest.mark.parametrize("name", [MUTATION_JOB_NAME, versioned_mutation_name(LocalWorkerControl.image)])
def test_mutations_require_the_separate_worker_and_do_not_dispatch_to_registration(monkeypatch, name):
    monkeypatch.setenv("K_SERVICE", SERVICE)
    monkeypatch.setenv(MUTATION_JOB_ENV, name)
    api = JobAPI(driver_type=MaterialMutationDriver, mutation_name=name)
    driver = MaterialMutationDriver(hosted=True, revision=SERVICE+"-candidate", sessions=lambda: nullcontext(api))
    api.fault = "no-overrides"
    with pytest.raises(VersionConflict):
        driver.ready()
    assert not api.executions
    api.fault = None
    driver.ready()
    service, _, plan, _ = mutation_scenario("delete")
    batch = plan.operationId
    owner = paths(MUT_LIB, MUT_ACTOR).rsplit("/", 1)[1]
    sent = driver.dispatch(service, MUT_LIB, MUT_ACTOR, batch, service.get(MUT_LIB, MUT_ACTOR, batch), confirmed=True)
    args = api.executions[0]["overrides"]["containerOverrides"][0]["args"]
    assert driver.resource.endswith("/jobs/" + name)
    assert args == ["-m", "app.jobs.material_mutations", "--library", MUT_LIB.id, "--owner", owner, "--batch", str(batch),
                    "--dispatch-token", sent["dispatch"]["token"]]
    driver.dispatch(None, LIB, "operator@example.invalid", batch, {"state": "completed"})
    assert len(api.executions) == 1


@pytest.mark.parametrize("state", ["reviewing_metadata", "restored", "completed", "failed"])
def test_mutation_job_exits_cleanly_at_operator_handoff(monkeypatch, state):
    import sys
    from types import SimpleNamespace
    from app.jobs import material_mutations as job

    operation = uuid4()
    monkeypatch.setenv("CLOUD_RUN_JOB", MaterialMutationDriver.job_name)
    monkeypatch.setattr(sys, "argv", [job.__name__, "--library", LIB.id, "--owner", OWNER, "--batch", str(operation)])
    monkeypatch.setattr(job, "get_settings", lambda: SimpleNamespace(material_mutations_enabled=True,
                        material_registration_enabled=False, material_storage_upload_enabled=False))
    monkeypatch.setattr(job, "MaterialMutations", object)

    def execute(_service, library, owner, batch, *, retry, active_states):
        assert (library, owner, batch, retry) == (LIB, OWNER, operation, False)
        assert state not in active_states
        return {"state": state}

    monkeypatch.setattr(job, "run_registration", execute)
    if state == "failed":
        with pytest.raises(SystemExit):
            job.main()
    else:
        job.main()


@pytest.mark.parametrize("action", ["register", "replace", "delete"])
def test_saved_receipt_records_failure_and_fences_delayed_or_duplicate_workers(monkeypatch, action):
    from requests import ReadTimeout
    from app.services.material_dispatch import DispatchSuperseded

    if action == "register":
        lib, actor, driver_type = REG_LIB, REG_ACTOR, RegistrationDriver
        service, cloud, batch, ids, clock = scenario()
        saved = service.confirm(lib, actor, batch, ids)
    else:
        lib, actor, driver_type = MUT_LIB, MUT_ACTOR, MaterialMutationDriver
        service, cloud, plan, clock = mutation_scenario(action)
        batch = plan.operationId
        saved = service.get(lib, actor, batch)
    base = lib, actor, batch
    owner = StoredOwner(paths(lib, actor).rsplit("/", 1)[1])
    api = JobAPI(driver_type=driver_type)
    driver = driver_type(hosted=True, revision=SERVICE+"-candidate", sessions=lambda: nullcontext(api))
    driver.etag = "verified"
    statuses = [403, 503, "lost", 200]

    def post(url, *, json, timeout):
        assert url == RUN + driver.resource + ":run"
        api.executions.append(json)
        code = statuses.pop(0)
        if code == "lost":
            raise ReadTimeout("raw account and diagnostic must never appear in the receipt")
        return response(code, {"name": LOCATION + "/operations/request-1"})

    monkeypatch.setattr(api, "post", post)
    failed = driver.dispatch(service, *base, saved)
    details = failed["dispatch"]
    assert details["state"] == "failed" and details["canResume"] and "権限" in details["reason"]
    assert details == service.get(*base)["dispatch"]
    first_token = details["token"]
    # Callers read the same saved failure before either of them tries to repair it.
    with ThreadPoolExecutor(2) as pool:
        attempts = list(pool.map(lambda _: driver.dispatch(service, *base, failed, dispatch_token=first_token), range(2)))
    assert len(api.executions) == 2
    uncertain = service.get(*base)["dispatch"]
    assert uncertain["state"] == "uncertain" and not uncertain["canResume"]
    assert all(r["dispatch"]["token"] == uncertain["token"] for r in attempts)
    driver.dispatch(service, *base, failed, dispatch_token=uncertain["token"])
    assert len(api.executions) == 2
    clock[0] += 61
    receipt = service.get(*base)
    assert receipt["dispatch"]["canResume"]
    lost = driver.dispatch(service, *base, receipt, dispatch_token=uncertain["token"])
    assert lost["dispatch"]["state"] == "uncertain" and "raw" not in str(lost)
    with pytest.raises(DispatchSuperseded):
        service.worker_dispatch(lib, owner, batch, uncertain["token"], "delayed-worker")
    # The worker proves :run succeeded despite the lost acknowledgement. Neither a
    # browser read, a competing execution with its token, nor late failure can undo it.
    token = lost["dispatch"]["token"]
    checked = service.worker_dispatch(lib, owner, batch, token, "first-worker")
    assert checked["dispatch"]["state"] == "running" and not checked["dispatch"]["canResume"]
    with pytest.raises(DispatchSuperseded):
        service.worker_dispatch(lib, owner, batch, token, "duplicate-worker")
    assert service.dispatch_result(*base, token, "failed", "permission")["dispatch"]["state"] == "running"
    clock[0] += 661
    assert service.get(*base)["dispatch"]["canResume"]
    restarted = driver.dispatch(service, *base, checked, dispatch_token=token)
    new_token = restarted["dispatch"]["token"]
    assert restarted["dispatch"]["state"] == "accepted" and new_token != token
    assert len(api.executions) == 4
    with pytest.raises(DispatchSuperseded):
        service.advance_owner(lib, owner.digest, batch, worker=(token, "first-worker"))
    assert service.worker_interrupted(lib, owner, batch, token, "first-worker")["dispatch"]["state"] == "accepted"
    clock[0] += 301
    assert service.get(*base)["dispatch"]["canResume"]
    assert service.worker_dispatch(lib, owner, batch, new_token, "replacement-worker")["dispatch"]["state"] == "running"
    assert not service.get(*base)["dispatch"]["canResume"]
    assert not (cloud.imports if action == "register" else cloud.calls)


@pytest.mark.parametrize(("status", "body", "expected"), [
    (200, {}, ("uncertain", "unknown_ack")),
    (200, {"name":"projects/elsewhere/locations/us-central1/operations/request"}, ("uncertain", "unknown_ack")),
    (200, {"name": LOCATION+"/operations/op", "done":True, "error":{"code":7,"message":"sensitive"}},
     ("failed", "permission")),
    (403, {"error":{"message":"sensitive"}}, ("failed", "permission")),
    (500, {}, ("uncertain", "unknown_ack")),
])
def test_cloud_run_reply_is_scoped_and_returns_only_operator_safe_reason(status, body, expected):
    assert RegistrationDriver.launch_reply(response(status, body)) == expected


def test_worker_stops_at_handoff_and_next_confirmation_can_launch_again():
    service, cloud, plan, clock = mutation_scenario("replace")
    base = MUT_LIB, MUT_ACTOR, plan.operationId
    owner = paths(MUT_LIB, MUT_ACTOR).rsplit("/", 1)[1]
    claimed, _ = service.reserve_dispatch(*base, "received")
    ready = run_registration(service, MUT_LIB, owner, plan.operationId, clock=lambda:clock[0],
                             dispatch_token=claimed["dispatch"]["token"], execution="first",
                             active_states=MaterialMutationDriver.active_states)
    assert ready["state"] == "reviewing_metadata" and "dispatch" not in ready
    row = ready["files"][0]
    pending, changed = service.confirm_metadata(*base, row["fileId"], row["metadataReview"]["digest"])
    assert changed and pending["dispatch"]["state"] == "received"
    old_execution = run_registration(service, MUT_LIB, owner, plan.operationId, clock=lambda:clock[0],
                                     dispatch_token=claimed["dispatch"]["token"], execution="first",
                                     active_states=MaterialMutationDriver.active_states)
    assert old_execution["state"] == "superseded" and not any(c[0]=="actually_deleted" for c in cloud.calls)
    assert service.reserve_dispatch(*base, "received")[1]


@pytest.mark.parametrize(("failure", "code"), [("permission", "permission"), ("network", "temporarily_unavailable"),
                                              ("wrong-job", "configuration")])
def test_recovery_readiness_failure_stays_with_saved_receipt(monkeypatch, failure, code):
    from requests import ConnectionError

    monkeypatch.setenv("K_SERVICE", SERVICE)
    service, _, batch, ids, _ = scenario()
    base = REG_LIB, REG_ACTOR, batch
    saved = service.confirm(*base, ids)
    api = JobAPI({"permission":"no-overrides", "wrong-job":"image"}.get(failure))
    if failure == "network":
        def unreachable(*args, **kwargs):
            raise ConnectionError("sensitive provider response")
        monkeypatch.setattr(api, "get", unreachable)
    driver = RegistrationDriver(hosted=True, revision=SERVICE+"-candidate", sessions=lambda: nullcontext(api))
    response = driver.dispatch(service, *base, saved, dispatch_token=saved["dispatch"]["token"])
    launch = response["dispatch"]
    assert (launch["state"], launch["reasonCode"], launch["canResume"]) == ("failed", code, True)
    assert "sensitive" not in launch["reason"] and not api.executions
    assert launch == service.get(*base)["dispatch"]


def test_interrupted_worker_can_resume_immediately_and_keeps_private_failure_out_of_receipt(monkeypatch):
    service, _, batch, ids, _ = scenario()
    base = REG_LIB, REG_ACTOR, batch
    service.confirm(*base, ids)
    claim, _ = service.reserve_dispatch(*base, "received")
    token = claim["dispatch"]["token"]
    owner = paths(REG_LIB, REG_ACTOR).rsplit("/", 1)[1]

    def stopped(*args, **kwargs):
        raise RuntimeError("private attachment details")

    monkeypatch.setattr(service, "advance_owner", stopped)
    with pytest.raises(RuntimeError):
        run_registration(service, REG_LIB, owner, batch, dispatch_token=token, execution="stopped-worker")
    launch = service.get(*base)["dispatch"]
    assert launch["state"] == "failed" and launch["reasonCode"] == "worker_stopped" and launch["canResume"]
    assert "private attachment" not in str(launch)
    assert service.reserve_dispatch(*base, token)[1]


def test_legacy_execution_checks_in_once_and_cannot_steal_a_current_launch():
    from app.services.material_dispatch import DispatchSuperseded

    service, _, batch, ids, clock = scenario()
    service.confirm(REG_LIB, REG_ACTOR, batch, ids)
    owner = StoredOwner(paths(REG_LIB, REG_ACTOR).rsplit("/", 1)[1])
    base = REG_LIB, owner, batch
    token = service.adopt_legacy_worker(*base, "old-overrides")
    assert service.get(*base)["dispatch"]["state"] == "running"
    assert service.adopt_legacy_worker(*base, "old-overrides") == token
    with pytest.raises(DispatchSuperseded):
        service.adopt_legacy_worker(*base, "different-execution")
    clock[0] += 661
    assert service.reserve_dispatch(*base, token)[1]
    with pytest.raises(DispatchSuperseded):
        service.adopt_legacy_worker(*base, "old-overrides")


@pytest.mark.parametrize("hosted", [False, True])
def test_late_progress_request_preserves_current_observation(hosted):
    driver = RegistrationDriver(hosted=hosted)
    observed = {"state": "verifying", "retryable": False, "observationOnly": True}
    assert driver.dispatch(object(), REG_LIB, REG_ACTOR, uuid4(), observed) == observed


def test_worker_finishing_during_reservation_returns_fresh_evidence():
    observed = {"state": "verifying", "retryable": False, "observationOnly": True}
    service = SimpleNamespace(
        reserve_dispatch=lambda *args: ({"state": "completed"}, False),
        get=lambda *args: observed,
    )
    assert RegistrationDriver(hosted=True).dispatch(service, REG_LIB, REG_ACTOR, uuid4(), {"state": "verifying"}) == observed
