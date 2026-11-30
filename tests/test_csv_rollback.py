import copy
import subprocess
from zipfile import ZipFile
from pathlib import Path

import pytest

from scripts import csv_rollback as recovery
from scripts import stage_first_csv_rollback as stage_release


def first_upgrade():
    sha, prefix = "a" * 40, "12345678"
    m = {"gitSha": sha, "buildId": prefix + "-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
         "revision": "oura-navi-monitor-aaaaaaa-12345678", "previousRevision": "oura-navi-monitor-6aa7864-c5e10435",
         "projectNumber": "643644246736", "webServiceAccount": "lcs-agent@lcs-developer-483404.iam.gserviceaccount.com",
         "iapAudience": "/projects/643644246736/locations/us-central1/services/oura-navi-monitor", "exportBucket": "test-csv-private"}
    digest = "sha256:" + "b"*64
    build = {"status":"SUCCESS", "id":m["buildId"], "substitutions":{"COMMIT_SHA":sha},
             "results":{"images":[{"name":recovery.ROLLBACK_REPOSITORY + ":" + sha, "digest":digest}]}}
    recovery_id = "23456789-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    recovery_build = copy.deepcopy(build)
    recovery_build.update(id=recovery_id, sourceProvenance={"resolvedGitSource": {
        "revision": sha, "url":"https://github.com/Aoki-311/oura_navi_monitor.git"}},
        steps=[{"id":"build-csv-recovery","name":"gcr.io/cloud-builders/docker",
                "args":["build","-f","deploy/Dockerfile.csv-rollback","-t",recovery.ROLLBACK_REPOSITORY + ":" + sha,"."]}])
    recovery_build["substitutions"]["_CANDIDATE_BUILD_ID"] = m["buildId"]
    build["results"] = {"images":[]}
    account, name = m["webServiceAccount"], recovery.fallback_name(m)
    image = recovery.ROLLBACK_REPOSITORY + "@" + digest
    old = {"metadata": {"name": m["previousRevision"], "namespace": m["projectNumber"], "generation": 1,
                        "labels": {"git-sha": recovery.BASE_SHA, "cloud.googleapis.com/location": recovery.REGION,
                                   "serving.knative.dev/service": recovery.SERVICE}},
           "spec": {"serviceAccountName": account, "containers": [{"image": recovery.BASE_IMAGE}]},
           "status": {"observedGeneration": 1, "conditions": [{"type": "Ready", "status": "True"}],
                      "imageDigest": recovery.BASE_IMAGE}}
    env = [{"name":"MONITOR_EXPORT_BUCKET","value":m["exportBucket"]},
           {"name":"MONITOR_IAP_AUDIENCE","value":m["iapAudience"]},{"name":"MONITOR_ALLOW_UNVERIFIED_LOCAL","value":"false"},
           {"name":"MONITOR_ADMIN_ALLOWLIST","value":"admin@example.invalid"}]
    target = {"metadata":{"name":name, "generation":1,"namespace":m["projectNumber"],"labels":{
             "git-sha":sha,"csv-build-id":recovery_id,"csv-rollback":recovery.BASE_SHA[:7],"cloud.googleapis.com/location":recovery.REGION,
             "serving.knative.dev/service":recovery.SERVICE}},
           "spec":{"serviceAccountName":account, "containers":[{"image":image, "env":env}]},
           "status":{"observedGeneration":1,"conditions":[{"type":"Ready","status":"True"}]}}
    candidate = copy.deepcopy(target)
    candidate["spec"]["containers"][0]["env"].append({"name":"MONITOR_RAG_COMMAND_FENCE","value":"service-lock-v1"})
    revisions = {m["previousRevision"]:old, m["revision"]:candidate, name:target}
    m["image"] = recovery.REPOSITORY + "@sha256:" + "c"*64
    candidate["spec"]["containers"][0]["image"] = m["image"]
    return m, build, revisions, name, recovery_build


def service_traffic(manifest):
    rows = [{"revisionName": manifest["previousRevision"], "percent": 100},
            {"revisionName": manifest["revision"], "tag": "candidate"}]
    return {"metadata":{"generation":7}, "spec":{"traffic":rows}, "status":{"observedGeneration":7, "traffic":rows}}


def provider(revisions, recovery_build, service):
    def read(*cmd):
        if cmd[:2] == ("builds", "describe") and cmd[2] == recovery_build["id"]:
            return recovery_build
        if cmd[:3] == ("run", "services", "describe"):
            return service
        assert cmd[:3] == ("run", "revisions", "describe")
        return revisions[cmd[3]]
    return read


def test_first_upgrade_resolves_a_verified_untagged_recovery_reader():
    m, build, revs, name, recovery_build = first_upgrade()
    service = service_traffic(m)
    receipt = recovery.verify_csv_rollback(provider(revs, recovery_build, service), m, build)
    assert receipt == {"revision":name, "image":revs[name]["spec"]["containers"][0]["image"], "baseImage":recovery.BASE_IMAGE}


@pytest.mark.parametrize("change", ["image", "entry", "identity", "allowlist", "condition", "base", "build", "source", "candidate_binding", "candidate_extra", "exposed", "recipe"])
def test_first_upgrade_refuses_recovery_drift(change):
    m, build, revs, name, recovery_build = first_upgrade()
    service = service_traffic(m)
    target = revs[name]
    if change == "image":
        target["spec"]["containers"][0]["image"] = recovery.BASE_IMAGE
    elif change == "entry":
        target["spec"]["containers"][0]["command"] = ["different"]
    elif change == "identity":
        target["spec"]["serviceAccountName"] = "another"
    elif change == "allowlist":
        target["spec"]["containers"][0]["env"][-1]["value"] = "different@example.invalid"
    elif change == "condition":
        target["status"]["conditions"][0]["status"] = "False"
    elif change == "base":
        revs[m["previousRevision"]]["metadata"]["labels"]["git-sha"] = "different"
    elif change == "build":
        recovery_build["results"]["images"] = []
    elif change == "source":
        recovery_build["sourceProvenance"]["resolvedGitSource"]["revision"] = "d"*40
    elif change == "candidate_binding":
        recovery_build["substitutions"]["_CANDIDATE_BUILD_ID"] = recovery_build["id"]
    elif change == "exposed":
        service["spec"]["traffic"].append({"revisionName":name,"tag":"fallback"})
    elif change == "recipe":
        recovery_build["steps"][0]["args"][2] = "Dockerfile"
    elif change == "candidate_extra":
        revs[m["revision"]]["spec"]["containers"][0]["env"].append({"name":"SOURCE","value":"different"})
    with pytest.raises(ValueError):
        recovery.verify_csv_rollback(provider(revs, recovery_build, service), m, build)


def test_staging_retries_and_preserves_stable_and_candidates(tmp_path):
    m, build, revs, name, recovery_build = first_upgrade()
    service = service_traffic(m)
    creates = []
    def gcloud(*cmd, **kwargs):
        if cmd[:3] == ("run","services","describe"):
            return service
        if cmd[:3] == ("run","revisions","describe"):
            return revs[cmd[3]]
        if cmd[:3] == ("run","revisions","list"):
            return [revs[name]] if creates else []
        assert cmd[:2] == ("run","deploy") and "--no-traffic" in cmd and not any(v.startswith("--tag") for v in cmd)
        rendered = next(v.split("=",1)[1] for v in cmd if v.startswith("--env-vars-file="))
        assert "MONITOR_RAG_COMMAND_FENCE" not in Path(rendered).read_text()
        creates.append(cmd)
    for _ in range(2):
        stage_release.stage(gcloud, m, revs[name]["spec"]["containers"][0]["image"], recovery_build["id"])
    assert len(creates) == 1


def test_regular_build_is_independent_of_first_upgrade_image():
    root = Path(__file__).resolve().parents[1]
    assert "csv-rollback" not in (root / "cloudbuild.yaml").read_text()
    assert "deploy/Dockerfile.csv-rollback" in (root / "deploy/cloudbuild-csv-rollback.yaml").read_text()
    assert (root / "deploy/Dockerfile.csv-rollback").read_text().splitlines()[1] == "FROM " + recovery.BASE_IMAGE

def test_reviewed_recipe_uses_the_immutable_git_blobs(tmp_path, monkeypatch):
    # Cloud Build receives a source snapshot without historical Git objects.
    # This fixture is a git archive of the twelve reviewed inputs at 5a0b73f.
    archive = Path(__file__).parent / "fixtures/csv-recipe-5a0b73f6826e7a48e37dae2e48fdde1b291431cc.zip"
    with ZipFile(archive) as sources:
        for name in recovery.RECIPE_FILES:
            target = tmp_path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(sources.read(name))

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()
    git("init", "-q")
    git("add", ".")
    def commit():
        git("-c", "user.name=fixture", "-c", "user.email=local@example.invalid", "commit", "-qm", "fixture")
        return git("rev-parse", "HEAD")
    original = commit()
    monkeypatch.setattr(recovery, "__file__", str(tmp_path / "scripts" / "csv_rollback.py"))
    recovery.verify_historical_recipe(original)
    dockerfile = tmp_path / "deploy/Dockerfile.csv-rollback"
    dockerfile.write_text(dockerfile.read_text() + "COPY app/ /app/\n")
    git("add", ".")
    changed = commit()
    with pytest.raises(ValueError, match="not been approved"):
        recovery.verify_historical_recipe(changed)
    recovery.verify_historical_recipe(original)


@pytest.mark.parametrize("bad", ["", "source", "identity", "override", "tag", "candidate", "changed-build"])
def test_historical_ingress_can_be_retired_by_a_different_release(monkeypatch, bad):
    previous, candidate, revisions, name, recovery_build = first_upgrade()
    previous_target = revisions[name]
    candidate["results"]["images"] = [{"name":recovery.REPOSITORY, "digest":"sha256:" + "c"*64}]
    candidate["sourceProvenance"] = copy.deepcopy(recovery_build["sourceProvenance"])
    current = {**previous, "gitSha":"d"*40, "buildId":"34567890-cccc-cccc-cccc-cccccccccccc", "previousRevision":name}
    if bad == "source":
        candidate["sourceProvenance"]["resolvedGitSource"]["url"] = "https://example.invalid/unreviewed"
    elif bad == "identity":
        previous_target["spec"]["serviceAccountName"] = "other"
    elif bad == "override":
        previous_target["spec"]["containers"][0]["env"].append({"name":"PYTHONPATH","value":"/override"})
    elif bad == "tag":
        previous_target["metadata"]["name"] += "x"
    elif bad == "candidate":
        candidate["results"]["images"] = []
    elif bad == "changed-build":
        recovery_build["steps"].append({"id":"another-layer"})
    checked = []
    monkeypatch.setattr(recovery, "verify_historical_recipe", checked.append)
    def provider(*cmd):
        if cmd[:3] == ("run", "revisions", "describe"):
            return previous_target
        assert cmd[:2] == ("builds", "describe")
        return {candidate["id"]:candidate, recovery_build["id"]:recovery_build}[cmd[2]]
    if bad:
        with pytest.raises(ValueError):
            recovery.verify_readonly_ingress(provider, current, previous_target)
    else:
        assert recovery.verify_readonly_ingress(provider, current, previous_target)["revision"] == name
        recovery.verify_base(provider, current, {"status":"SUCCESS", "id":current["buildId"], "substitutions":{"COMMIT_SHA":current["gitSha"]}})
        assert checked == [previous["gitSha"], previous["gitSha"]]
