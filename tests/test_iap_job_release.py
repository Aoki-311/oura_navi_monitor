from copy import deepcopy
import json
from urllib.error import HTTPError

import pytest

from app.iap_job_contract import JOB_ACCOUNT, JOB_ENV, JOB_NAME, JOB_RESOURCE, PROJECT, REGION
from scripts import release_iap_job as release


IMAGE = f"{REGION}-docker.pkg.dev/{PROJECT}/cloud-run-source-deploy/oura-navi-monitor@sha256:" + "a" * 64
OLD = IMAGE.replace("a" * 64, "b" * 64)
OP = f"projects/{PROJECT}/locations/{REGION}/operations/one"


def ready(image=IMAGE):
    return {
        **release.job_spec(image),
        "generation": "2", "observedGeneration": "2", "etag": "job-etag",
        "terminalCondition": {"type": "Ready", "state": "CONDITION_SUCCEEDED"},
    }


def test_offline_plan_pins_identity_roster_entrypoint_without_auth(monkeypatch, capsys):
    monkeypatch.setattr(release, "cloud_request", lambda _: pytest.fail("plan contacted Google"))
    assert release.main(["plan", "--image", IMAGE]) == 0
    spec = json.loads(capsys.readouterr().out)
    task = spec["template"]["template"]
    assert spec["name"] == JOB_RESOURCE and task["serviceAccount"] == JOB_ACCOUNT
    assert task["containers"] == [{
        "image": IMAGE, "command": ["python"], "args": ["-m", "app.jobs.iap_access"],
        "env": [{"name": key, "value": value} for key, value in JOB_ENV.items()],
    }]
    assert "startExecutionToken" not in spec and "runExecutionToken" not in spec


@pytest.mark.parametrize("image", [IMAGE.rsplit("@", 1)[0] + ":latest", IMAGE.replace("us-central1", "us-east1"),
                                    IMAGE.replace("/oura-navi-monitor@", "/lcs-rag-app@")])
def test_wrong_image_rejected_before_cloud_call(monkeypatch, image):
    monkeypatch.setattr(release, "cloud_request", lambda _: pytest.fail("invalid release contacted Google"))
    with pytest.raises(ValueError):
        release.main(["deploy", "--apply", "--image", image, "--cloud-build"])


def test_verify_only_reads_one_job(monkeypatch, capsys):
    requests = []

    def get(method, path):
        requests.append((method, path))
        return ready()

    monkeypatch.setattr(release, "cloud_request", lambda _: get)
    assert release.main(["verify", "--image", IMAGE, "--cloud-build"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["ready"] and receipt["image"] == IMAGE
    assert requests == [("GET", JOB_RESOURCE)]


def test_new_job_reconciles_and_reads_actual_template(monkeypatch):
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path))
        if len(calls) == 1:
            raise HTTPError("cloud", 404, "not found", {}, None)
        if method == "POST":
            assert path == JOB_RESOURCE.rsplit("/", 1)[0] + "?jobId=" + JOB_NAME
            assert payload == {"template": release.job_spec(IMAGE)["template"]}
            return {"name": OP}
        if path == OP:
            return {"name": OP, "done": True}
        return ready()

    monkeypatch.setattr(release.time, "sleep", lambda _: None)
    assert release.deploy(request, IMAGE)["generation"] == "2"
    assert calls == [("GET", JOB_RESOURCE), ("POST", JOB_RESOURCE.rsplit("/", 1)[0] + "?jobId=" + JOB_NAME),
                     ("GET", OP), ("GET", JOB_RESOURCE)]


def test_update_preserves_admission_policy_and_etag_without_starting_work():
    current = ready(OLD)
    preserved = {
        "labels": {"team": "monitor"}, "annotations": {"ops.example.com/team": "monitor"},
        "binaryAuthorization": {"useDefault": True}, "launchStage": "BETA",
    }
    current.update(deepcopy(preserved), startExecutionToken="old-start", runExecutionToken="old-run")
    current["binaryAuthorization"]["breakglassJustification"] = "prior emergency"
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path))
        if len(calls) == 1:
            return current
        if method == "PATCH":
            assert payload["name"] == JOB_RESOURCE
            assert payload["etag"] == current["etag"]
            assert {key: payload[key] for key in preserved} == preserved
            assert "startExecutionToken" not in payload and "runExecutionToken" not in payload
            return {"done": True}
        return ready()

    assert release.deploy(request, IMAGE)["image"] == IMAGE
    assert calls == [("GET", JOB_RESOURCE), ("PATCH", JOB_RESOURCE), ("GET", JOB_RESOURCE)]


def test_repeating_deploy_of_identical_ready_configuration_is_read_only():
    def get(method, path):
        assert method == "GET" and path == JOB_RESOURCE
        return {**ready(), "binaryAuthorization": {"useDefault": True}, "launchStage": "BETA"}

    assert release.deploy(get, IMAGE)["ready"]


@pytest.mark.parametrize("change", ["account", "image", "database", "job", "pending", "timeout"])
def test_accepted_operation_does_not_substitute_for_exact_readback(change):
    initial = ready(OLD)
    drift = deepcopy(ready())
    task = drift["template"]["template"]
    container = task["containers"][0]
    if change == "account":
        task["serviceAccount"] = "other@project.iam.gserviceaccount.com"
    elif change == "image":
        container["image"] = OLD
    elif change == "database":
        next(row for row in container["env"] if row["name"] == "MONITOR_FIRESTORE_DATABASE")["value"] = "(default)"
    elif change == "job":
        drift["name"] = JOB_RESOURCE.replace(JOB_NAME, "oura-navi-monitor-refresh")
    elif change == "pending":
        drift["reconciling"] = True
    else:
        task["timeout"] = "300s"
    replies = iter((initial, {"done": True}, drift))
    with pytest.raises(ValueError):
        release.deploy(lambda *args: next(replies), IMAGE)


def test_permissions_error_does_not_create_job():
    calls = []

    def request(method, path):
        calls.append((method, path))
        raise HTTPError("cloud", 403, "denied", {}, None)

    with pytest.raises(HTTPError):
        release.deploy(request, IMAGE)
    assert calls == [("GET", JOB_RESOURCE)]


def test_update_failure_and_unknown_operation_are_not_followed():
    for failed in ({"name": "https://example.com/leak"}, {"done": True, "error": {"code": 7}}):
        calls = iter((ready(OLD), failed))
        with pytest.raises(ValueError):
            release.deploy(lambda *args: next(calls), IMAGE)


def test_no_mutation_without_explicit_deploy_and_apply(monkeypatch):
    monkeypatch.setattr(release, "cloud_request", lambda _: pytest.fail("unconfirmed deployment contacted Google"))
    for argv in (["deploy", "--image", IMAGE, "--cloud-build"], ["verify", "--apply", "--cloud-build"]):
        with pytest.raises(SystemExit):
            release.main(argv)
