from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace

import pytest
import requests

from app import settings
from app.iap_job_contract import (
    ENTRYPOINT, IMAGE_REPOSITORY, JOB_ACCOUNT, JOB_ENV, JOB_RESOURCE, PROJECT, PROJECT_NUMBER,
    REGION, WEB_ACCOUNT, WEB_SERVICE, validate_iap_job,
)
from app.jobs import iap_access


IMAGE = IMAGE_REPOSITORY + "@sha256:" + "a" * 64


def ready_job():
    worker = {"image": IMAGE, "command": ["python"], "args": ["-m", ENTRYPOINT],
              "env": [{"name": name, "value": value} for name, value in JOB_ENV.items()]}
    return {"name": JOB_RESOURCE, "generation": "3", "observedGeneration": "3", "etag": "version-3",
            "terminalCondition": {"type": "Ready", "state": "CONDITION_SUCCEEDED"},
            "template": {"taskCount": 1, "parallelism": 1, "template": {
                "containers": [worker], "serviceAccount": JOB_ACCOUNT, "maxRetries": 1, "timeout": "600s"}}}


@pytest.mark.parametrize("fields", [
    {"name": JOB_RESOURCE.replace(PROJECT, "wrong-project")}, {"name": JOB_RESOURCE + "-other"},
    {"name": JOB_RESOURCE.replace(REGION, "global")}, {"etag": ""}, {"deleteTime": "2026-12-01T00:00:00Z"},
    {"observedGeneration": "2"}, {"generation": "", "observedGeneration": ""},
    {"generation": False, "observedGeneration": False}, {"reconciling": True},
    {"terminalCondition": {"state": "CONDITION_FAILED"}}, {"terminalCondition": None},
    {"template": {}}, {"template": {"template": {"serviceAccount": WEB_ACCOUNT}}},
])
def test_wrong_or_unready_resource_is_rejected(fields):
    with pytest.raises(ValueError):
        validate_iap_job({**ready_job(), **fields}, expected_image=IMAGE)


def test_accepts_equivalent_project_number_and_unordered_job_environment():
    job = ready_job()
    job["name"] = JOB_RESOURCE.replace(PROJECT, PROJECT_NUMBER)
    job["template"]["template"]["containers"][0]["env"].reverse()
    validate_iap_job(job, expected_image=IMAGE)


@pytest.mark.parametrize("field,value", [
    ("image", IMAGE.replace("a" * 64, "b" * 64)), ("image", IMAGE_REPOSITORY + ":latest"),
    ("command", ["sh"]), ("args", ["-m", "app.jobs.refresh_analytics"]),
    ("workingDir", "/tmp"), ("volumeMounts", [{"mountPath": "/app"}]), ("env", []),
])
def test_wrong_worker_configuration_is_rejected(field, value):
    job = ready_job()
    job["template"]["template"]["containers"][0][field] = value
    with pytest.raises(ValueError):
        validate_iap_job(job, expected_image=IMAGE)


@pytest.mark.parametrize("name", JOB_ENV)
@pytest.mark.parametrize("invalid", ["wrong", "duplicate", "missing", "from-secret"])
def test_roster_target_requires_each_literal_exactly_once(name, invalid):
    job = ready_job()
    env = job["template"]["template"]["containers"][0]["env"]
    item = next(e for e in env if e["name"] == name)
    if invalid == "wrong":
        item["value"] = "test"
    elif invalid == "duplicate":
        env.append(dict(item))
    elif invalid == "missing":
        env.remove(item)
    else:
        del item["value"]
        item["valueSource"] = {"secretKeyRef": {"secret": "override", "version": "latest"}}
    with pytest.raises(ValueError):
        validate_iap_job(job)


@pytest.mark.parametrize("change", ["emulator", "sidecar", "account"])
def test_job_cannot_redirect_or_share_the_worker(change):
    job = ready_job()
    task = job["template"]["template"]
    if change == "emulator":
        task["containers"][0]["env"].append({"name": "FIRESTORE_EMULATOR_HOST", "value": "test:123"})
    elif change == "sidecar":
        task["containers"].append(deepcopy(task["containers"][0]))
    else:
        task["serviceAccount"] = WEB_ACCOUNT
    with pytest.raises(ValueError):
        validate_iap_job(job)


@pytest.fixture
def web(monkeypatch):
    job = ready_job()
    calls = []
    metadata = {"project/project-id": PROJECT, "instance/region": f"projects/{PROJECT_NUMBER}/regions/{REGION}",
                "instance/service-accounts/default/email": WEB_ACCOUNT}
    state = SimpleNamespace(read_status=200, start_status=200, job=job, calls=calls, metadata=metadata)
    def get(url, *, timeout, allow_redirects):
        calls.append(("GET", url))
        assert timeout and allow_redirects is False
        return SimpleNamespace(status_code=state.read_status, json=lambda: state.job)
    def post(url, *, json, timeout, allow_redirects):
        calls.append(("POST", url, json))
        assert timeout and allow_redirects is False
        return SimpleNamespace(status_code=state.start_status)
    configured = settings.Settings(monitor_iap_roster_sync_enabled=True, monitor_iap_job_image=IMAGE,
                                   monitor_allow_unverified_local=False)
    monkeypatch.setattr(settings, "get_settings", lambda: configured)
    monkeypatch.setenv("K_SERVICE", WEB_SERVICE)
    monkeypatch.delenv("FIRESTORE_EMULATOR_HOST", raising=False)
    monkeypatch.setattr(iap_access, "_metadata_value", metadata.__getitem__)
    monkeypatch.setattr(iap_access, "_runtime_session", lambda: nullcontext(SimpleNamespace(get=get, post=post)))
    return state


def test_readiness_is_read_only_and_start_pins_fresh_configuration_without_overrides(web):
    iap_access.verify_iap_job_ready()
    url = "https://run.googleapis.com/v2/" + JOB_RESOURCE
    assert web.calls == [("GET", url)]
    web.job["etag"] = "new-current-version"
    iap_access.wake_iap_job()
    assert web.calls == [("GET", url), ("GET", url), ("POST", url + ":run", {"etag": "new-current-version"})]


@pytest.mark.parametrize("status", [302, 403, 404, 503])
def test_missing_or_unreadable_job_never_starts(web, status):
    web.read_status = status
    with pytest.raises(RuntimeError, match="読み取れません"):
        iap_access.wake_iap_job()
    assert [method for method, _ in web.calls] == ["GET"]


def test_job_reconfigured_after_web_preflight_never_starts(web):
    iap_access.verify_iap_job_ready()
    web.job["template"]["template"]["serviceAccount"] = WEB_ACCOUNT
    with pytest.raises(RuntimeError):
        iap_access.wake_iap_job()
    assert all(call[0] == "GET" for call in web.calls)


@pytest.mark.parametrize("scope,field,value", [
    ("execution", "taskCount", 2), ("execution", "parallelism", 2),
    ("task", "maxRetries", 0), ("task", "timeout", "300s"),
])
def test_worker_execution_settings_drift_blocks_both_preflight_and_start(web, scope, field, value):
    template = web.job["template"]
    target = template if scope == "execution" else template["template"]
    target[field] = value
    with pytest.raises(RuntimeError):
        iap_access.verify_iap_job_ready()
    with pytest.raises(RuntimeError):
        iap_access.wake_iap_job()
    assert [call[0] for call in web.calls] == ["GET", "GET"]


def test_changed_resource_at_start_does_not_retry_without_fingerprint(web):
    web.start_status = 412
    with pytest.raises(RuntimeError, match="再試行"):
        iap_access.wake_iap_job()
    assert len([item for item in web.calls if item[0] == "POST"]) == 1


@pytest.mark.parametrize("field", ["project/project-id", "instance/region", "instance/service-accounts/default/email"])
def test_wrong_web_runtime_fails_before_google_job_call(web, field):
    web.metadata[field] = "other"
    with pytest.raises(RuntimeError, match="実行アカウント"):
        iap_access.wake_iap_job()
    assert web.calls == []


def test_read_error_is_safe_and_fail_closed(web, monkeypatch):
    def timeout(_):
        raise requests.Timeout("internal credential diagnostics")
    monkeypatch.setattr(iap_access, "_metadata_value", timeout)
    with pytest.raises(RuntimeError, match="準備を確認できません") as error:
        iap_access.verify_iap_job_ready()
    assert "credential" not in str(error.value) and not web.calls
