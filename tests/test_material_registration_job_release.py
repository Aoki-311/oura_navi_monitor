from copy import deepcopy
import json
from urllib.error import HTTPError

import pytest

from app.iap_job_contract import IMAGE_REPOSITORY, JOB_ACCOUNT, WEB_ACCOUNT, WEB_SERVICE
from app.material_registration_contract import (IMAGE_ENV, JOB_ENV, JOB_PERMISSIONS, JOB_RESOURCE as ORIGINALS_JOB,
                                                PROTOCOL_ENV, job_spec, upload_job_name, verified_registration_job)
from scripts import release_material_registration_job as release

IMAGE = IMAGE_REPOSITORY + "@sha256:" + "a" * 64
OLD = IMAGE_REPOSITORY + "@sha256:" + "b" * 64
JOB_NAME = upload_job_name(IMAGE)
JOB_RESOURCE = job_spec(IMAGE)["name"]


def ready(image=IMAGE):
    return {**job_spec(image), "generation": "2", "observedGeneration": "2", "etag": "job-2",
            "terminalCondition": {"state": "CONDITION_SUCCEEDED"}}


def test_offline_plan_does_not_contact_metadata_or_run_work(monkeypatch, capsys):
    monkeypatch.setattr(release, "require_web_identity", lambda: pytest.fail("unexpected cloud call"))
    release.main(["plan", "--image", IMAGE])
    spec = json.loads(capsys.readouterr().out)
    task = spec["template"]["template"]
    assert JOB_NAME.endswith("-rag-add-" + "a" * 16)
    assert spec["name"] == JOB_RESOURCE != ORIGINALS_JOB and task["serviceAccount"] == JOB_ACCOUNT
    assert {"name": IMAGE_ENV, "value": IMAGE} in task["containers"][0]["env"]
    assert {"name": PROTOCOL_ENV, "value": "2"} in task["containers"][0]["env"]
    assert spec["template"]["parallelism"] == spec["template"]["taskCount"] == 1
    assert task["timeout"] == "3600s" and task["maxRetries"] == 0
    assert task["containers"][0]["command"] == ["python"]
    assert task["containers"][0]["args"] == ["-m", "app.jobs.material_registration"]
    assert JOB_ENV["MATERIAL_STORAGE_UPLOAD_ENABLED"] == JOB_ENV["MATERIAL_REGISTRATION_ENABLED"] == "true"
    assert JOB_ENV["MATERIAL_MUTATIONS_ENABLED"] == "false"
    release.main(["plan", "--image", OLD, "--registration-mode", "existing-only"])
    originals = json.loads(capsys.readouterr().out)
    assert originals["name"].endswith("-rag-reg-" + "b" * 16) and originals["name"] != ORIGINALS_JOB
    env = {entry["name"]: entry["value"] for entry in originals["template"]["template"]["containers"][0]["env"]}
    assert env[PROTOCOL_ENV] == "2" and env[IMAGE_ENV] == OLD
    assert env["MATERIAL_REGISTRATION_ENABLED"] == "true"
    assert env["MATERIAL_STORAGE_UPLOAD_ENABLED"] == env["MATERIAL_MUTATIONS_ENABLED"] == "false"
    for wrong in (IMAGE.rsplit("@", 1)[0] + ":latest", IMAGE.replace("oura-navi-monitor@", "lcs-rag-app@")):
        with pytest.raises(ValueError):
            release.main(["deploy", "--image", wrong, "--apply", "--cloud-build"])
    with pytest.raises(SystemExit):
        release.main(["deploy", "--image", IMAGE, "--cloud-build"])


@pytest.mark.parametrize("change", ["job", "generation", "ready", "etag", "image", "account", "entrypoint", "workingDir",
                                    "taskCount", "parallelism", "retries", "timeout", "container", "volume", "upload-off",
                                    "mutation-on", "duplicate"])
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
    elif change == "upload-off":
        next(e for e in worker["env"] if e["name"] == "MATERIAL_STORAGE_UPLOAD_ENABLED")["value"] = "false"
    elif change == "mutation-on":
        next(e for e in worker["env"] if e["name"] == "MATERIAL_MUTATIONS_ENABLED")["value"] = "true"
    else:
        worker["env"].append(deepcopy(worker["env"][0]))
    with pytest.raises(ValueError):
        verified_registration_job(job, IMAGE)


@pytest.mark.parametrize("already_exists", [False, True])
def test_approved_candidate_creates_or_reuses_its_immutable_job_without_touching_other_workloads(already_exists, monkeypatch, capsys):
    calls = []
    def request(method, path, payload=None):
        calls.append((method, path))
        if (method, path) == ("GET", JOB_RESOURCE):
            if len(calls) == 1 and not already_exists:
                raise HTTPError("cloud", 404, "missing", {}, None)
            return ready()
        if (method, path) == ("POST", JOB_RESOURCE + ":testIamPermissions"):
            assert set(payload["permissions"]) == set(JOB_PERMISSIONS)
            return payload
        assert not already_exists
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
    assert len(calls) == (2 if already_exists else 4)
    assert not any(path.startswith(ORIGINALS_JOB) for _, path in calls)
    assert all(upload_job_name(OLD) not in path for _, path in calls)


def test_candidate_does_not_reconfigure_an_existing_legacy_job_with_the_same_digest(monkeypatch):
    old_job = ready()
    env = old_job["template"]["template"]["containers"][0]["env"]
    env[:] = [row for row in env if row["name"] != PROTOCOL_ENV]
    def read_only(method, path):
        assert (method, path) == ("GET", JOB_RESOURCE)
        return old_job
    monkeypatch.setattr(release, "require_web_identity", lambda: None)
    monkeypatch.setattr(release, "cloud_request", lambda _: read_only)
    with pytest.raises(ValueError, match="leaving it intact"):
        release.main(["deploy", "--image", IMAGE, "--cloud-build", "--apply"])
    assert not any(row["name"] == PROTOCOL_ENV for row in env)


@pytest.mark.parametrize("collision", [True, False])
def test_mismatched_existing_job_is_never_patched_or_replaced(monkeypatch, collision):
    # The name is a prefix; the immutable readback must verify all 64 digits.
    other = ready(IMAGE[:-1] + "b") if collision else ready()
    if not collision:
        other["template"]["template"]["serviceAccount"] = WEB_ACCOUNT
    assert other["name"] == JOB_RESOURCE
    def request(method, path):
        assert (method, path) == ("GET", JOB_RESOURCE)
        return other
    monkeypatch.setattr(release, "require_web_identity", lambda: None)
    monkeypatch.setattr(release, "cloud_request", lambda _: request)
    with pytest.raises(ValueError, match="leaving it intact"):
        release.main(["deploy", "--image", IMAGE, "--cloud-build", "--apply"])


def test_wrong_verification_identity_or_missing_dispatch_permission_stops_release(monkeypatch):
    def wrong_identity():
        raise ValueError("wrong identity")
    monkeypatch.setattr(release, "require_web_identity", wrong_identity)
    monkeypatch.setattr(release, "cloud_request", lambda _: pytest.fail("unexpected cloud call"))
    with pytest.raises(ValueError, match="identity"):
        release.main(["verify", "--image", IMAGE, "--cloud-build"])
    with pytest.raises(ValueError, match="run.jobs.runWithOverrides"):
        release.check_permissions(lambda method, path, body: {"permissions": ["run.jobs.run", "run.jobs.get"]}, {"job": JOB_RESOURCE})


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


def test_existing_only_deploy_and_verify_never_touch_upload_or_formal_jobs(monkeypatch, capsys):
    expected = job_spec(IMAGE, upload_enabled=False)
    resource = expected["name"]
    create_url = resource.rsplit("/", 1)[0] + "?jobId=" + resource.rsplit("/", 1)[1]
    calls = []
    def request(method, path, body=None):
        calls.append((method, path))
        if (method, path) == ("GET", resource):
            if len(calls) == 1:
                raise HTTPError("fixture", 404, "missing", {}, None)
            return {**ready(), **expected}
        if (method, path) == ("POST", create_url):
            assert body == {"template": expected["template"]}
            return {"done": True}
        assert (method, path) == ("POST", resource + ":testIamPermissions")
        assert set(body["permissions"]) == set(JOB_PERMISSIONS)
        return body
    monkeypatch.setattr(release, "require_web_identity", lambda: None)
    monkeypatch.setattr(release, "cloud_request", lambda _: request)
    for argv in (["deploy", "--apply"], ["verify"]):
        assert release.main([*argv, "--image", IMAGE, "--cloud-build", "--registration-mode", "existing-only"]) == 0
        receipt = json.loads(capsys.readouterr().out)
        assert receipt["job"] == resource and receipt["serviceAccount"] == JOB_ACCOUNT
        assert receipt["dispatchAccount"] == WEB_ACCOUNT and receipt["image"] == IMAGE
    assert calls == [("GET", resource), ("POST", create_url), ("GET", resource),
                     ("POST", resource + ":testIamPermissions"), ("GET", resource),
                     ("POST", resource + ":testIamPermissions")]
    assert resource not in (ORIGINALS_JOB, JOB_RESOURCE)
