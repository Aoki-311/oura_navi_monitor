"""Exercise the candidate render/readback CLI with local Cloud Run responses."""
import json
import os
from pathlib import Path
import subprocess
import sys
from textwrap import dedent
from types import SimpleNamespace

import pytest

from app.iap_job_contract import IMAGE_REPOSITORY, PROJECT_NUMBER, REGION, WEB_ACCOUNT, WEB_SERVICE
from app.material_registration_contract import PRE_MATERIALS_IMAGE, job_spec, registration_job_name
from scripts import release_workloads as web


IMAGE = IMAGE_REPOSITORY + "@sha256:" + "a" * 64
OLD = IMAGE_REPOSITORY + "@sha256:" + "b" * 64
TARGET = WEB_SERVICE + "-candidate"
PRODUCTION = WEB_SERVICE + "-production"


def revision(name, image, env):
    return {
        "metadata": {"name": name, "namespace": PROJECT_NUMBER, "labels": {
            "cloud.googleapis.com/location": REGION, "serving.knative.dev/service": WEB_SERVICE}},
        "spec": {"serviceAccountName": WEB_ACCOUNT, "containers": [{"image": image, "env": env}]},
        "status": {"imageDigest": image},
    }


@pytest.mark.parametrize("production_image,expected", [(PRE_MATERIALS_IMAGE, "compatible"), (IMAGE, "compatible"),
                                                     (OLD, "browse-only")], ids=["first-launch", "same-image", "coexist"])
@pytest.mark.parametrize("mode", ["existing-only", "upload-and-register"])
def test_release_steps_use_actual_routed_images_and_the_selected_job(tmp_path, monkeypatch, production_image, expected, mode):
    base = ["release_workloads.py", "--audience", f"/projects/{PROJECT_NUMBER}/locations/{REGION}/services/{WEB_SERVICE}",
            "--bucket", "test-monitor-exports", "--project-number", PROJECT_NUMBER, "--registration-mode", mode,
            "--material-image", IMAGE, "--iap-worker-image", IMAGE]
    rendered = tmp_path / "web.yaml"
    monkeypatch.setattr(sys, "argv", [*base, "--output", str(rendered)])
    web.main()
    env = []
    for line in rendered.read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            key, raw = line.split(":", 1)
            env.append({"name": key, "value": json.loads(raw)})
    upload = mode == "upload-and-register"
    flags = {entry["name"]: entry["value"] for entry in env}
    assert flags["MATERIAL_STORAGE_UPLOAD_ENABLED"] == str(upload).lower()
    assert flags["MATERIAL_REGISTRATION_ENABLED"] == "true" and flags["MATERIAL_MUTATIONS_ENABLED"] == "false"
    routes = [{"revisionName": PRODUCTION, "percent": 100}, {"revisionName": TARGET, "tag": "candidate"}]
    service = {"metadata": {"name": WEB_SERVICE, "namespace": PROJECT_NUMBER, "generation": 8,
                            "labels": {"cloud.googleapis.com/location": REGION},
                            "annotations": {"run.googleapis.com/iap-enabled": "true"}},
               "spec": {"traffic": routes}, "status": {"observedGeneration": 8, "traffic": routes,
               "conditions": [{"type": "Ready", "status": "True"}]}}
    candidate = revision(TARGET, IMAGE, env)
    # A shared environment (including the candidate's own image pin) cannot
    # make a different, actually running binary capable of safe handoff.
    old = revision(PRODUCTION, production_image, env if production_image != PRE_MATERIALS_IMAGE else [])
    reads = []
    def gcloud(command, **kwargs):
        reads.append(command)
        assert command[:2] == ["gcloud", "run"]
        if command[2:4] == ["revisions", "list"]:
            assert expected == "compatible"
            payload = [candidate, old]
        else:
            assert command[3] == "describe"
            payload = {WEB_SERVICE: service, TARGET: candidate, PRODUCTION: old}[command[4]]
        return SimpleNamespace(stdout=json.dumps(payload))
    monkeypatch.setattr(web.subprocess, "run", gcloud)
    for name, data in (("revision", candidate), ("service", service), ("iam", {"bindings": []})):
        (tmp_path / name).write_text(json.dumps(data))
    output = tmp_path / "material.json"
    monkeypatch.setattr(sys, "argv", [*base, "--verify-revision", str(tmp_path / "revision"),
                        "--service-readback", str(tmp_path / "service"), "--iam-readback", str(tmp_path / "iam"),
                        "--material-ingress-output", str(output)])
    web.main()
    report = json.loads(output.read_text())
    assert report["registrationCompatibility"] == expected
    assert report["incompatibleRevisions"] == ([PRODUCTION] if expected == "browse-only" else [])
    selected = registration_job_name(IMAGE, upload_enabled=upload)
    assert job_spec(IMAGE, upload_enabled=upload)["name"].endswith("/" + selected)
    assert next(row for row in report["ingress"] if row["revision"] == TARGET)["requiredJobs"] == {
        selected: "app.jobs.material_registration"}
    assert {command[4] for command in reads if command[3] == "describe"} == {WEB_SERVICE, TARGET, PRODUCTION}
    assert any(command[3] == "list" for command in reads) == (expected == "compatible")


@pytest.mark.skipif(os.name == "nt", reason="POSIX bash script test (runs on Linux Cloud Build)")
@pytest.mark.parametrize("mode", ["existing-only", "upload-and-register"])
def test_candidate_shell_steps_pass_the_same_mode_without_needing_a_mutation_pin_in_existing_only(tmp_path, mode):
    # Exercise the release YAML's actual shell branches and expansion with a
    # local command recorder. No Google CLI or job execution is involved.
    root = Path(web.__file__).resolve().parents[1]
    build = (root / "cloudbuild.yaml").read_text()
    (tmp_path / "monitor-image-digest.txt").write_text(IMAGE)
    recorder = """
        gcloud() {
          printf '%s\\n' "$*" >> "$REHEARSAL/commands"
          case "$*" in
            *'format=value(spec.template.spec.serviceAccountName)'*) echo "$_RUNTIME_SERVICE_ACCOUNT" ;;
            *) echo '{}' ;;
          esac
        }
        bash() {
          printf '%s\\n' "$*" >> "$REHEARSAL/commands"
          case "$2 $3" in
            *release_iap_warm.py*) echo "$IMAGE" > "$REHEARSAL/monitor-iap-worker-image.txt" ;;
            *"release_material_mutation_job.py deploy") echo "test-mutation" > "$REHEARSAL/monitor-mutation-job.txt" ;;
          esac
        }
    """
    env = {"PATH": os.defpath, "REHEARSAL": str(tmp_path), "IMAGE": IMAGE, "_SERVICE_NAME": WEB_SERVICE,
           "_REGION": REGION, "_RUNTIME_SERVICE_ACCOUNT": WEB_ACCOUNT, "PROJECT_ID": web.PROJECT,
           "PROJECT_NUMBER": PROJECT_NUMBER, "SHORT_SHA": "a" * 7, "COMMIT_SHA": "a" * 40,
           "BUILD_ID": "12345678-build", "RELEASE_AUDIENCE": "fixture", "RELEASE_EXPORT_BUCKET": "fixture",
           "RELEASE_REGISTRATION_MODE": mode}
    for step in ("cloud-run-deploy", "verify-candidate"):
        section = build.split("  - id: " + step + "\n", 1)[1].split("\n  - id:", 1)[0].split("\nsubstitutions:", 1)[0]
        script = dedent(section.split("      - |\n", 1)[1]).replace("$$", "$").replace("/workspace/", str(tmp_path) + "/")
        subprocess.run(["/bin/bash", "-ec", dedent(recorder) + script], cwd=root, env=env, check=True, capture_output=True)
    calls = (tmp_path / "commands").read_text().splitlines()
    for tool in ("release_material_registration_job.py", "release_workloads.py"):
        selected = [call for call in calls if tool in call]
        assert len(selected) == 2 and all(f"--registration-mode {mode}" in call for call in selected)
    mutation = [call for call in calls if "release_material_mutation_job.py" in call]
    assert len(mutation) == (0 if mode == "existing-only" else 2)
    assert (tmp_path / "monitor-mutation-job.txt").exists() == bool(mutation)
    assert sum("--mutation-job test-mutation" in call for call in calls) == len(mutation)
    deploy, = (call for call in calls if call.startswith("run deploy "))
    assert "--no-traffic --tag candidate" in deploy
    assert "--min=1" in deploy.split() and "--min-instances" not in deploy
    assert not any("update-traffic" in call or "jobs execute" in call for call in calls)
