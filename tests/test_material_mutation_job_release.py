import copy
import json
import subprocess
import sys
from urllib.error import HTTPError

import pytest

from app.iap_job_contract import IMAGE_REPOSITORY, JOB_ACCOUNT, WEB_ACCOUNT
from app.material_registration_contract import (
    IMAGE_ENV, JOB_PERMISSIONS, MUTATION_JOB_ENV, MUTATION_JOB_NAME, MUTATION_MODULE, PARENT,
    job_spec, mutation_job_spec, verified_mutation_job, versioned_mutation_name, web_upload_environment,
)
from scripts import release_material_mutation_job as release


FIRST = IMAGE_REPOSITORY + "@sha256:" + "1" * 64
SECOND = IMAGE_REPOSITORY + "@sha256:" + "2" * 64


def ready(job):
    return {**copy.deepcopy(job), "generation": "1", "observedGeneration": "1", "etag": "etag",
            "terminalCondition": {"state": "CONDITION_SUCCEEDED"}}


def test_two_releases_prepare_distinct_workers_and_preserve_serving_registration(monkeypatch, tmp_path):
    stable_registration = job_spec(FIRST)
    jobs = {stable_registration["name"]: ready(stable_registration)}
    writes = []
    reads = []

    def request(method, path, body=None):
        if method == "GET":
            reads.append(path)
            if path not in jobs:
                raise HTTPError("fixture", 404, "missing", {}, None)
            return copy.deepcopy(jobs[path])
        assert method == "POST"
        if path.endswith(":testIamPermissions"):
            assert set(body["permissions"]) == set(JOB_PERMISSIONS)
            assert path.removesuffix(":testIamPermissions") in jobs
            return body
        name = path.removeprefix(PARENT + "/jobs?jobId=")
        assert name in (MUTATION_JOB_NAME, versioned_mutation_name(SECOND))
        resource = PARENT + "/jobs/" + name
        assert resource not in jobs and set(body) == {"template"}
        jobs[resource] = ready({**body, "name": resource})
        writes.append(resource)
        return {"done": True}

    monkeypatch.setattr(release, "cloud_request", lambda _: request)
    monkeypatch.setattr(release, "require_web_identity", lambda: None)
    pin = tmp_path / "worker"
    for image, expected in [(FIRST, MUTATION_JOB_NAME), (FIRST, MUTATION_JOB_NAME),
                            (SECOND, versioned_mutation_name(SECOND)), (SECOND, versioned_mutation_name(SECOND))]:
        release.main(["deploy", "--apply", "--cloud-build", "--image", image, "--pin-output", str(pin)])
        assert pin.read_text().strip() == expected
        release.main(["verify", "--cloud-build", "--image", image, "--job-name", expected])
        job = jobs[PARENT + "/jobs/" + expected]
        proof = verified_mutation_job(job, image, expected)
        assert proof["serviceAccount"] == JOB_ACCOUNT != WEB_ACCOUNT
        worker = job["template"]["template"]["containers"][0]
        assert worker["args"] == ["-m", MUTATION_MODULE]
        env = {i["name"]: i["value"] for i in worker["env"]}
        assert env[IMAGE_ENV] == image and env[MUTATION_JOB_ENV] == expected
        assert env["MATERIAL_MUTATIONS_ENABLED"] == "true" and env["MATERIAL_REGISTRATION_ENABLED"] == "false"
        assert web_upload_environment(image)["MATERIAL_MUTATIONS_ENABLED"] == "false"
        assert web_upload_environment(image)["MATERIAL_REGISTRATION_PROTOCOL"] == "2"
        assert "MATERIAL_REGISTRATION_PROTOCOL" not in env
    assert writes == [PARENT + "/jobs/" + MUTATION_JOB_NAME, PARENT + "/jobs/" + versioned_mutation_name(SECOND)]
    assert jobs[stable_registration["name"]] == ready(stable_registration)
    assert jobs[writes[0]] == ready(mutation_job_spec(FIRST, MUTATION_JOB_NAME))
    assert stable_registration["name"] not in reads


@pytest.mark.parametrize("fault", ["image", "account", "entrypoint", "workers", "retries", "timeout",
                                   "flag", "pin", "permit", "digest_collision"])
def test_worker_drift_or_missing_permission_fails_before_acceptance(monkeypatch, tmp_path, fault):
    job = ready(mutation_job_spec(FIRST, MUTATION_JOB_NAME))
    tmpl = job["template"]
    task = tmpl["template"]
    c = task["containers"][0]
    if fault == "image":
        c["image"] = SECOND
    elif fault == "account":
        task["serviceAccount"] = WEB_ACCOUNT
    elif fault == "entrypoint":
        c["args"] = ["-m", "app.jobs.material_registration"]
    elif fault == "workers":
        tmpl["parallelism"] = 2
    elif fault == "retries":
        task["maxRetries"] = 1
    elif fault == "timeout":
        task["timeout"] = "90s"
    elif fault in ("flag", "pin"):
        key = "MATERIAL_MUTATIONS_ENABLED" if fault == "flag" else MUTATION_JOB_ENV
        next(row for row in c["env"] if row["name"] == key)["value"] = "wrong"
    elif fault == "digest_collision":
        collision = SECOND[:-1] + "f"
        name = versioned_mutation_name(SECOND)
        older = ready(mutation_job_spec(FIRST, MUTATION_JOB_NAME))
        job = ready(mutation_job_spec(collision, name))
    def request(method, path, body=None):
        if fault == "permit" and path == job["name"] + ":testIamPermissions":
            assert method == "POST"
            return {"permissions": ["run.jobs.run"]}
        if fault == "digest_collision" and path == older["name"]:
            assert method == "GET"
            return older
        assert method == "GET" and path == job["name"]
        return job
    pin = tmp_path / "pin"
    monkeypatch.setattr(release, "cloud_request", lambda _: request)
    monkeypatch.setattr(release, "require_web_identity", lambda: None)
    with pytest.raises(ValueError):
        if fault not in ("digest_collision", "permit"):
            release.main(["verify", "--cloud-build", "--image", FIRST, "--job-name", MUTATION_JOB_NAME])
        else:
            release.main(["deploy", "--apply", "--cloud-build", "--image",
                          SECOND if fault == "digest_collision" else FIRST, "--pin-output", str(pin)])
    assert not pin.exists()


def test_offline_plan_and_exact_name_for_verify(monkeypatch):
    monkeypatch.setattr(release, "cloud_request", lambda *_: pytest.fail("unexpected cloud request"))
    assert release.main(["plan", "--image", FIRST]) == 0
    with pytest.raises(SystemExit):
        release.main(["verify", "--cloud-build", "--image", FIRST])
    with pytest.raises(ValueError):
        release.main(["plan", "--image", FIRST, "--job-name", versioned_mutation_name(SECOND)])


def test_cloud_sdk_plan_uses_only_the_python_standard_library():
    script = release.ROOT / "scripts/release_material_mutation_job.py"
    output = subprocess.check_output([sys.executable, "-S", str(script), "plan", "--image", FIRST], text=True)
    assert json.loads(output) == mutation_job_spec(FIRST, MUTATION_JOB_NAME)


@pytest.mark.parametrize("legacy", ["old-settings", "same-image-old-settings", "unknown-template", "deleting", "pending", "missing-etag"])
def test_independent_legacy_job_drift_cannot_block_new_candidate(legacy):
    old = ready(mutation_job_spec(SECOND if legacy == "same-image-old-settings" else FIRST, MUTATION_JOB_NAME))
    if legacy in ("old-settings", "same-image-old-settings"):
        task = old["template"]["template"]
        task.update(timeout="60s", serviceAccount=WEB_ACCOUNT)
        task["containers"][0]["env"] = []
    elif legacy == "unknown-template":
        old["template"] = None
    elif legacy == "deleting":
        old["deleteTime"] = "2026-12-06T00:00:00Z"
    elif legacy == "pending":
        old["reconciling"] = True
    elif legacy == "missing-etag":
        del old["etag"]
    old_snapshot = copy.deepcopy(old)
    new_name = versioned_mutation_name(SECOND)
    new = ready(mutation_job_spec(SECOND, new_name))
    calls = []
    def request(method, path, body=None):
        calls.append((method, path))
        if path == old["name"]:
            assert method == "GET"
            return old
        if path == new["name"]:
            if len(calls) == 2:
                raise HTTPError("fixture", 404, "missing", {}, None)
            assert method == "GET"
            return new
        assert (method, path) == ("POST", PARENT + "/jobs?jobId=" + new_name)
        assert body == {"template": new["template"]}
        return {"done": True}

    name, receipt = release.deploy_worker(request, SECOND)
    assert name == new_name and receipt["job"] == new["name"] and receipt["serviceAccount"] == JOB_ACCOUNT
    assert calls == [("GET", old["name"]), ("GET", new["name"]), ("POST", PARENT + "/jobs?jobId=" + new_name),
                     ("GET", new["name"])]
    assert old == old_snapshot


@pytest.mark.parametrize("conflict", ["http", "operation"])
@pytest.mark.parametrize("winner", [FIRST, SECOND])
def test_first_deploy_create_race_rereads_winner_without_reconfiguring_it(conflict, winner):
    fixed = ready(mutation_job_spec(winner, MUTATION_JOB_NAME))
    other = ready(mutation_job_spec(SECOND, versioned_mutation_name(SECOND)))
    calls = []
    def request(method, path, body=None):
        calls.append((method, path))
        if path in (fixed["name"], other["name"]):
            assert method == "GET"
            if calls.count((method, path)) == 1:
                raise HTTPError("fixture", 404, "missing", {}, None)
            return fixed if path == fixed["name"] else other
        assert method == "POST"
        if path == PARENT + "/jobs?jobId=" + MUTATION_JOB_NAME:
            if conflict == "http":
                raise HTTPError("fixture", 409, "already exists", {}, None)
            return {"done": True, "error": {"code": 6}}
        assert path == PARENT + "/jobs?jobId=" + versioned_mutation_name(SECOND)
        assert winner == FIRST
        return {"done": True}

    name, receipt = release.deploy_worker(request, SECOND)
    expected = fixed if winner == SECOND else other
    assert name == expected["name"].rsplit("/", 1)[1] and receipt["job"] == expected["name"]
    assert calls.count(("POST", PARENT + "/jobs?jobId=" + MUTATION_JOB_NAME)) == 1


def test_resource_identity_or_access_failure_never_skips_to_another_worker():
    fixed = PARENT + "/jobs/" + MUTATION_JOB_NAME
    def wrong_name(method, path):
        assert (method, path) == ("GET", fixed)
        return ready(mutation_job_spec(FIRST, versioned_mutation_name(FIRST)))
    with pytest.raises(ValueError, match="Unexpected material Job"):
        release.deploy_worker(wrong_name, SECOND)
    def forbidden(method, path):
        assert (method, path) == ("GET", fixed)
        raise HTTPError("fixture", 403, "forbidden", {}, None)
    with pytest.raises(HTTPError) as error:
        release.deploy_worker(forbidden, SECOND)
    assert error.value.code == 403
