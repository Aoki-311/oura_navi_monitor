from contextlib import nullcontext
from hashlib import sha256
from uuid import uuid4

import pytest

from app.domain.rag_versions import VersionConflict
from app.jobs.material_registration import run_registration
from app.repositories.material_catalog import CATALOG
from app.repositories.rag_worker import LOCATION, RUN, SERVICE, WORKER_ACCOUNT
from app.services.material_registration_driver import JOB_RESOURCE, MODULE, RegistrationDriver, MaterialMutationDriver
from app.services.material_upload_batches import UploadIssue
from e2e.materials_worker_fixture import LocalWorkerControl, response


LIB = next(iter(CATALOG.values()))
OWNER = sha256(b"operator@example.invalid").hexdigest()


class JobAPI:
    def __init__(self, fault=None, driver_type=RegistrationDriver):
        self.worker = driver_type
        self.fault = fault
        self.executions = []

    def get(self, url, **kwargs):
        web = f"{LOCATION}/services/{SERVICE}/revisions/{SERVICE}-candidate"
        if url == RUN + web:
            return response(200, {"name": web, "containers": [{"image": LocalWorkerControl.image}]})
        assert url == RUN + self.worker.resource
        if self.fault == "missing":
            return response(404, {})
        worker = {"command": ["python"], "args": ["-m", self.worker.module], "image": LocalWorkerControl.image,
                  "env": [{"name": self.worker.flag, "value": "true"}]}
        task = {"containers": [worker], "serviceAccount": WORKER_ACCOUNT, "timeout": "3600s"}
        if self.fault == "account":
            task["serviceAccount"] = "other"
        if self.fault == "disabled":
            worker["env"] = []
        if self.fault == "image":
            worker["image"] = LocalWorkerControl.image[:-1] + "f"
        if self.fault == "short":
            task["timeout"] = "30s"
        return response(200, {"name": self.worker.resource, "generation": "2", "observedGeneration": "2",
                              "terminalCondition": {"state": "CONDITION_SUCCEEDED"}, "etag": "v2",
                              "template": {"template": task, "taskCount": 1}})

    def post(self, url, *, json, timeout):
        if url == RUN + self.worker.resource + ":testIamPermissions":
            return response(200, {"permissions": ["run.jobs.run"] if self.fault == "no-overrides" else json["permissions"]})
        assert url == RUN + self.worker.resource + ":run"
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


def test_only_scoped_job_is_started_without_passing_email_or_selectable_runtime_overrides(monkeypatch):
    monkeypatch.setenv("K_SERVICE", SERVICE)
    api = JobAPI()
    driver = RegistrationDriver(hosted=True, revision=SERVICE+"-candidate", sessions=lambda: nullcontext(api))
    batch = uuid4()
    active = {"state": "preparing"}
    driver.ready()
    assert driver.dispatch(None, LIB, "operator@example.invalid", batch, active, confirmed=True) == active
    assert api.executions == [{"etag": "v2", "overrides": {"containerOverrides": [
        {"args": ["-m", MODULE, "--library", LIB.id, "--owner", OWNER, "--batch", str(batch)]}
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


def test_mutations_require_the_separate_worker_and_do_not_dispatch_to_registration(monkeypatch):
    monkeypatch.setenv("K_SERVICE", SERVICE)
    api = JobAPI(driver_type=MaterialMutationDriver)
    driver = MaterialMutationDriver(hosted=True, revision=SERVICE+"-candidate", sessions=lambda: nullcontext(api))
    api.fault = "no-overrides"
    with pytest.raises(VersionConflict):
        driver.ready()
    assert not api.executions
    api.fault = None
    driver.ready()
    batch = uuid4()
    driver.dispatch(None, LIB, "operator@example.invalid", batch, {"state": "running"}, confirmed=True)
    args = api.executions[0]["overrides"]["containerOverrides"][0]["args"]
    assert driver.resource.endswith("/jobs/oura-navi-monitor-rag-mutate")
    assert args == ["-m", "app.jobs.material_mutations", "--library", LIB.id, "--owner", OWNER, "--batch", str(batch)]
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
    monkeypatch.setattr(job, "get_settings", lambda: SimpleNamespace(material_mutations_enabled=True))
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
