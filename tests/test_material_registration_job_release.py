from copy import deepcopy
import json
from urllib.error import HTTPError

import pytest

from app.iap_job_contract import IMAGE_REPOSITORY, JOB_ACCOUNT, WEB_ACCOUNT, WEB_SERVICE
from app.material_registration_contract import JOB_ENV, JOB_NAME, JOB_PERMISSIONS, JOB_RESOURCE, job_spec, verified_registration_job
from scripts import release_material_registration_job as release

IMAGE = IMAGE_REPOSITORY + "@sha256:" + "a" * 64
OLD = IMAGE_REPOSITORY + "@sha256:" + "b" * 64
LIVE = WEB_SERVICE + "-abcdef0-12345678"
LIVE_PATH = release.SERVICE_RESOURCE + "/revisions/" + LIVE


def ready(image=IMAGE):
    return {**job_spec(image), "generation": "2", "observedGeneration": "2", "etag": "job-2",
            "terminalCondition": {"state": "CONDITION_SUCCEEDED"}}


def service():
    return {"name": release.SERVICE_RESOURCE, "terminalCondition": {"state": "CONDITION_SUCCEEDED"},
            "trafficStatuses": [{"revision": LIVE, "percent": 100}, {"revision": "previous-candidate", "tag": "candidate"}]}


def test_offline_plan_does_not_contact_metadata_or_run_work(monkeypatch, capsys):
    monkeypatch.setattr(release, "require_web_identity", lambda: pytest.fail("unexpected cloud call"))
    release.main(["plan", "--image", IMAGE])
    spec = json.loads(capsys.readouterr().out)
    task = spec["template"]["template"]
    assert spec["name"] == JOB_RESOURCE and task["serviceAccount"] == JOB_ACCOUNT
    assert spec["template"]["parallelism"] == spec["template"]["taskCount"] == 1
    assert task["timeout"] == "3600s" and task["maxRetries"] == 0
    assert task["containers"][0]["command"] == ["python"]
    assert task["containers"][0]["args"] == ["-m", "app.jobs.material_registration"]
    assert JOB_ENV["MATERIAL_STORAGE_UPLOAD_ENABLED"] == JOB_ENV["MATERIAL_MUTATIONS_ENABLED"] == "false"
    assert JOB_ENV["MATERIAL_REGISTRATION_ENABLED"] == "true"
    for wrong in (IMAGE.rsplit("@", 1)[0] + ":latest", IMAGE.replace("oura-navi-monitor@", "lcs-rag-app@")):
        with pytest.raises(ValueError):
            release.main(["deploy", "--image", wrong, "--apply", "--cloud-build"])
    with pytest.raises(SystemExit):
        release.main(["deploy", "--image", IMAGE, "--cloud-build"])


@pytest.mark.parametrize("change", ["job", "generation", "ready", "etag", "image", "account", "entrypoint", "workingDir",
                                    "taskCount", "parallelism", "retries", "timeout", "container", "volume", "flag", "duplicate"])
def test_readback_rejects_drift(change):
    job = ready()
    spec = job["template"]
    task = spec["template"]
    worker = task["containers"][0]
    if change == "job":
        job["name"] = JOB_RESOURCE.replace(JOB_NAME, WEB_SERVICE + "-rag-versions")
    elif change == "generation":
        job["observedGeneration"] = "1"
    elif change == "ready":
        job["terminalCondition"]["state"] = "CONDITION_PENDING"
    elif change == "etag":
        del job["etag"]
    elif change == "image":
        worker["image"] = OLD
    elif change == "account":
        task["serviceAccount"] = WEB_ACCOUNT
    elif change == "entrypoint":
        worker["args"] = ["-m", "app.jobs.material_mutations"]
    elif change == "workingDir":
        worker["workingDir"] = "/tmp"
    elif change in ("taskCount", "parallelism"):
        spec[change] = 2
    elif change == "retries":
        task["maxRetries"] = 3
    elif change == "timeout":
        task["timeout"] = "600s"
    elif change == "container":
        task["containers"].append({})
    elif change == "volume":
        task["volumes"] = [{"name": "other"}]
    elif change == "flag":
        next(e for e in worker["env"] if e["name"] == "MATERIAL_STORAGE_UPLOAD_ENABLED")["value"] = "true"
    else:
        worker["env"].append(deepcopy(worker["env"][0]))
    with pytest.raises(ValueError):
        verified_registration_job(job, IMAGE)


@pytest.mark.parametrize("already_exists", [False, True])
def test_approved_job_creation_or_update_preserves_traffic_without_starting_a_job(already_exists, monkeypatch, capsys):
    calls = []
    def request(method, path, payload=None):
        calls.append((method, path))
        if (method, path) == ("GET", JOB_RESOURCE):
            if len(calls) == 1:
                if not already_exists:
                    raise HTTPError("cloud", 404, "missing", {}, None)
                return ready(OLD)
            return ready()
        if (method, path) == ("GET", release.SERVICE_RESOURCE):
            return service()
        if (method, path) == ("GET", LIVE_PATH):
            return {"name": path, "containers": [{}]}
        if (method, path) == ("POST", JOB_RESOURCE + ":testIamPermissions"):
            assert set(payload["permissions"]) == set(JOB_PERMISSIONS)
            return payload
        if already_exists:
            assert (method, path) == ("PATCH", JOB_RESOURCE) and payload["etag"] == "job-2"
        else:
            assert (method, path) == ("POST", JOB_RESOURCE.rsplit("/", 1)[0] + "?jobId=" + JOB_NAME)
            assert "name" not in payload
        assert not any("execution" in key.lower() for key in payload)
        assert payload["template"] == job_spec(IMAGE)["template"]
        return {"done": True}

    monkeypatch.setattr(release, "require_web_identity", lambda: None)
    monkeypatch.setattr(release, "cloud_request", lambda _: request)
    assert release.main(["deploy", "--image", IMAGE, "--cloud-build", "--apply"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["dispatchAccount"] == WEB_ACCOUNT and result["serviceAccount"] == JOB_ACCOUNT
    assert result["image"] == IMAGE and result["permissions"] == sorted(JOB_PERMISSIONS)
    assert len(calls) == 6


@pytest.mark.parametrize("flags", [
    [{"name": "MATERIAL_REGISTRATION_ENABLED", "value": "true"}],
    [{"name": "material_registration_enabled", "value": "true"}],
    [{"name": "MATERIAL_REGISTRATION_ENABLED", "valueSource": {"secretKeyRef": {}}}],
    [{"name": "MATERIAL_REGISTRATION_ENABLED", "value": "false"}, {"name": "material_registration_enabled", "value": "true"}],
])
def test_candidate_worker_does_not_replace_a_job_used_by_serving_monitor(flags):
    def request(method, path):
        assert method == "GET"
        if path == release.SERVICE_RESOURCE:
            return service()
        assert path == LIVE_PATH
        return {"name": path, "containers": [{"env": flags}]}
    with pytest.raises(ValueError, match="Serving Monitor"):
        release.reconcile_job(lambda method, path: ready(OLD) if path == JOB_RESOURCE else request(method, path),
                              job_spec(IMAGE), IMAGE, verified_registration_job,
                              before_change=lambda current: release.guard_serving_readers(request, current))


def test_wrong_verification_identity_or_missing_dispatch_permission_stops_release(monkeypatch):
    def wrong_identity():
        raise ValueError("wrong identity")
    monkeypatch.setattr(release, "require_web_identity", wrong_identity)
    monkeypatch.setattr(release, "cloud_request", lambda _: pytest.fail("unexpected cloud call"))
    with pytest.raises(ValueError, match="identity"):
        release.main(["verify", "--image", IMAGE, "--cloud-build"])
    with pytest.raises(ValueError, match="run.jobs.runWithOverrides"):
        release.check_permissions(lambda method, path, body: {"permissions": ["run.jobs.run", "run.jobs.get"]}, {})


def test_identity_comes_from_the_regional_build_resource_with_its_attached_credentials(monkeypatch):
    build_id = "17a2cb8d-7e5c-4c1b-8fab-878c33fe15f0"
    monkeypatch.setenv("REGISTRATION_BUILD_ID", build_id)
    monkeypatch.setenv("REGISTRATION_BUILD_ACCOUNT", WEB_ACCOUNT)
    build = {"id": build_id, "projectId": release.PROJECT,
             "serviceAccount": f"projects/{release.PROJECT}/serviceAccounts/{WEB_ACCOUNT}"}
    def build_api(credential, *, endpoint):
        assert credential is None and endpoint == "https://cloudbuild.googleapis.com/v1/"
        def get(method, path):
            assert (method, path) == ("GET", f"{release.PARENT}/builds/{build_id}")
            return build
        return get
    monkeypatch.setattr(release, "cloud_request", build_api)
    release.require_web_identity()
    build["serviceAccount"] = f"projects/{release.PROJECT}/serviceAccounts/{JOB_ACCOUNT}"
    with pytest.raises(ValueError, match="Current build"):
        release.require_web_identity()
    monkeypatch.setenv("REGISTRATION_BUILD_ACCOUNT", JOB_ACCOUNT)
    with pytest.raises(ValueError, match="Cloud Build ID and account"):
        release.require_web_identity()
