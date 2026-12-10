import json
import sys

import pytest

from app import iap_job_contract as contract
from app.material_registration_contract import MUTATION_JOB_ENV, registration_environment, versioned_mutation_name
from scripts import iap_web_release as web
from scripts import release_workloads
from scripts.release_iap_job import job_spec


IMAGE = contract.IMAGE_REPOSITORY + "@sha256:" + "a" * 64
ENABLED = {web.FLAG: "true", web.IMAGE: IMAGE}
TARGET = dict(project=contract.PROJECT, project_number=contract.PROJECT_NUMBER,
              region=contract.REGION, service=contract.WEB_SERVICE, service_account=contract.WEB_ACCOUNT)


def test_reviewed_worker_image_is_a_web_only_setting(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"enabled": True, "jobImage": IMAGE}))
    assert web.web_iap_environment(path) == ENABLED
    source = (web.ROOT / "deploy/cloudrun.env.yaml").read_text()
    web.verify_source_template(source, ENABLED)
    with pytest.raises(ValueError, match="MONITOR_FIRESTORE_DATABASE"):
        web.verify_source_template(source.replace('"lcs-user-data"', '"wrong-db"'), ENABLED)
    with pytest.raises(ValueError, match="duplicate"):
        web.verify_source_template(source + f'\n{web.IMAGE}: "{IMAGE}"', {web.FLAG: "false"})


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("upload", [False, True])
def test_rendered_candidate_and_release_readback_use_same_reviewed_switch(tmp_path, monkeypatch, enabled, upload):
    config = tmp_path / "iap-roster-sync.json"
    config.write_text(json.dumps({"enabled": enabled, "jobImage": IMAGE if enabled else None}))
    monkeypatch.setattr(web, "CONFIG", config)
    rendered = tmp_path / "web-env.yaml"
    audience = f"/projects/{contract.PROJECT_NUMBER}/locations/{contract.REGION}/services/{contract.WEB_SERVICE}"
    manifest = {"iapAudience": audience, "exportBucket": "test-monitor-exports"}
    mutation_job = versioned_mutation_name(IMAGE)
    option = (["--upload-and-register", IMAGE, "--mutation-job", mutation_job]
              if upload else ["--existing-original-registration", IMAGE])
    expected = registration_environment(IMAGE, upload_enabled=upload)
    if upload:
        expected["MATERIAL_MUTATIONS_ENABLED"] = "true"
        expected[MUTATION_JOB_ENV] = mutation_job
    monkeypatch.setattr(sys, "argv", ["release_workloads.py", "--audience", audience,
                        "--bucket", manifest["exportBucket"], "--project-number", contract.PROJECT_NUMBER,
                        "--source", str(web.ROOT / "deploy/cloudrun.env.yaml"), "--output", str(rendered),
                        *option])
    release_workloads.main()
    env = []
    for line in rendered.read_text().splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            name, value = line.split(":", 1)
            env.append({"name": name, "value": json.loads(value)})
    assert [row["value"] for row in env if row["name"] == web.FLAG] == [str(enabled).lower()]
    assert [row["value"] for row in env if row["name"] == web.IMAGE] == ([IMAGE] if enabled else [])
    assert [row["value"] for row in env if row["name"] == MUTATION_JOB_ENV] == ([mutation_job] if upload else [])
    assert [row["value"] for row in env if row["name"] == "MATERIAL_MUTATIONS_ENABLED"] == ["true" if upload else "false"]
    revision = {"spec": {"serviceAccountName": contract.WEB_ACCOUNT, "containers": [{"env": env, "image": IMAGE}]}}
    release_workloads.verify_web_environment(revision, manifest, material_flags=expected)
    for name, value in expected.items():
        row = next(item for item in env if item["name"] == name)
        row["value"] = str(value != "true").lower()
        with pytest.raises(ValueError, match=name):
            release_workloads.verify_web_environment(revision, manifest, material_flags=expected)
        row["value"] = value
    revision["spec"]["serviceAccountName"] = contract.JOB_ACCOUNT
    with pytest.raises(ValueError, match="runtime account"):
        release_workloads.verify_web_environment(revision, manifest, material_flags=expected)
    release_workloads.verify_web_environment(revision, manifest)
    next(row for row in env if row["name"] == web.FLAG)["value"] = str(not enabled).lower()
    with pytest.raises(ValueError, match=web.FLAG):
        release_workloads.verify_web_environment(revision, manifest)


@pytest.mark.parametrize("contents", [
    '{"enabled":"true","jobImage":null}', '{"enabled":true,"jobImage":null}',
    '{"enabled":true,"jobImage":"other:latest"}', '{"enabled":false,"jobImage":"orphan"}',
    '{"enabled":true,"enabled":false,"jobImage":null}',
])
def test_cannot_enable_from_ambiguous_configuration(tmp_path, contents):
    path = tmp_path / "config.json"
    path.write_text(contents)
    with pytest.raises(ValueError):
        web.web_iap_environment(path)


def test_disabled_has_no_cloud_dependency(monkeypatch):
    monkeypatch.setattr(web, "cloud_request", lambda _: pytest.fail("disabled release contacted Google"))
    web.check_worker({web.FLAG: "false"}, **TARGET)
    web.verify_web_readback([dict(name=web.FLAG, value="false")], {web.FLAG: "false"})
    with pytest.raises(ValueError):
        web.verify_web_readback([], {web.FLAG: "false"})


@pytest.mark.parametrize("drift", ["none", "job", "account", "database", "image", "generation", "web_account"])
def test_enabled_release_reads_exact_job_before_allowing_it(monkeypatch, drift):
    job = job_spec(IMAGE)
    job.update(generation="2", observedGeneration="2", etag="v2-etag",
               terminalCondition={"state": "CONDITION_SUCCEEDED"})
    worker = job["template"]["template"]
    target = TARGET.copy()
    if drift == "job":
        job["name"] += "-wrong"
    elif drift == "account":
        worker["serviceAccount"] = contract.WEB_ACCOUNT
    elif drift == "database":
        next(e for e in worker["containers"][0]["env"] if e["name"] == "MONITOR_FIRESTORE_DATABASE")["value"] = "test"
    elif drift == "image":
        worker["containers"][0]["image"] = IMAGE[:-1] + "b"
    elif drift == "generation":
        job["observedGeneration"] = "1"
    elif drift == "web_account":
        target["service_account"] = contract.JOB_ACCOUNT
    calls = []

    def request(method, path):
        calls.append((method, path))
        return job

    monkeypatch.setattr(web, "cloud_request", lambda credential_file: request)
    if drift == "none":
        web.check_worker(ENABLED, **target)
    else:
        with pytest.raises(ValueError):
            web.check_worker(ENABLED, **target)
    assert calls == ([] if drift == "web_account" else [("GET", contract.JOB_RESOURCE)])


def test_candidate_readback_checks_the_pin_flag_and_named_roster():
    deployed = [{"name": key, "value": value} for key, value in {**web.ROSTER_SOURCE, **ENABLED}.items()]
    web.verify_web_readback(deployed, ENABLED)
    for key, value in (("MONITOR_FIRESTORE_USER_COLLECTION", "test_users"),
                       (web.IMAGE, IMAGE[:-1] + "b"), (web.FLAG, "false")):
        changed = [dict(row, value=value) if row["name"] == key else row for row in deployed]
        with pytest.raises(ValueError, match=key):
            web.verify_web_readback(changed, ENABLED)


def test_candidate_checks_readiness_before_deploy_and_after_readback():
    build = (web.ROOT / "cloudbuild.yaml").read_text()
    deploy, verify = build.split("  - id: cloud-run-deploy", 1)[1].split("  - id: verify-candidate")
    assert deploy.index("scripts/iap_web_release.py") < deploy.index("gcloud run deploy")
    assert verify.index("scripts/verify_candidate_readback.py") < verify.index("scripts/iap_web_release.py")


def test_first_migration_accepts_original_reader_and_checks_new_reader(monkeypatch):
    calls = []
    monkeypatch.setattr(web, "check_worker", lambda config, **kwargs: calls.append((config, kwargs)))
    monkeypatch.setattr(web, "web_iap_environment", lambda: {web.FLAG: "false"})
    revision = {"spec": {"containers": [{}], "serviceAccountName": contract.WEB_ACCOUNT},
                "metadata": {"namespace": contract.PROJECT_NUMBER}}
    target = dict(project=contract.PROJECT, service=contract.WEB_SERVICE, region=contract.REGION,
                  service_account=contract.WEB_ACCOUNT, credential_file="selected")
    web.check_migration_reader(revision, **target)
    assert not calls
    monkeypatch.setattr(web, "web_iap_environment", lambda: ENABLED)
    with pytest.raises(ValueError, match=web.FLAG):
        web.check_migration_reader(revision, **target)
    revision["spec"]["containers"][0]["env"] = [
        {"name": key, "value": value} for key, value in {**web.ROSTER_SOURCE, **ENABLED}.items()]
    web.check_migration_reader(revision, **target)
    assert calls == [(ENABLED, dict(target, project_number=contract.PROJECT_NUMBER))]
