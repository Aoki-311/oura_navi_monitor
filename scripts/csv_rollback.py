"""Check the legacy-web CSV recovery revision for the first production upgrade."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path

if __package__:
    from .release_workloads import PROJECT, REGION, SERVICE, validate_web_values
    from .verify_service_access_contract import require_reconciled_ready, traffic_planes
else:
    from release_workloads import PROJECT, REGION, SERVICE, validate_web_values
    from verify_service_access_contract import require_reconciled_ready, traffic_planes

REPOSITORY = f"{REGION}-docker.pkg.dev/{PROJECT}/cloud-run-source-deploy/{SERVICE}"
BASE_SHA = "6aa78642a4ae453d4b263779d79bd35641373c46"
BASE_IMAGE = REPOSITORY + "@sha256:855db8af0574c679b3251978471fce53f2ee05b31ab96820a6dc210e4c0397ae"
ROLLBACK_REPOSITORY = REPOSITORY + "-csv-rollback"


# Exact build inputs of the reviewed legacy image overlay. Keep approved historical
# fingerprints when later Monitor commits change unrelated downloads or settings.
RECIPE_FILES = (
    "deploy/Dockerfile.csv-rollback", "deploy/Dockerfile.csv-rollback.dockerignore",
    "deploy/legacy-web-privacy.patch", "app/security/management_refs.py", "app/domain/user_identity.py",
    "requirements.txt", "scripts/adapt_legacy_csv.py", "app/settings.py", "app/export_download.py",
    "app/security/auth.py", "app/repositories/export_files.py", "app/repositories/export_jobs.py",
)
APPROVED_RECIPE = "463e162a430335fa037eed24e254231d83a76b0dd100eed11e9d230ee6cccb8b"
GIT_URL = "https://github.com/Aoki-311/oura_navi_monitor.git"


def verify_historical_recipe(sha):
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("full historical recovery source SHA required")
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for name in RECIPE_FILES:
        content = subprocess.run(["git", "show", f"{sha}:{name}"], cwd=root, capture_output=True)
        if content.returncode:
            raise ValueError("reviewed recovery source must be present in the local Git history")
        digest.update(name.encode() + b"\0" + hashlib.sha256(content.stdout).digest())
    if digest.hexdigest() != APPROVED_RECIPE:
        raise ValueError("historical CSV compatibility image recipe has not been approved")


def fallback_name(manifest):
    return f"{SERVICE}-fb-{manifest['gitSha'][:7]}-{manifest['buildId'][:8]}"


def version(gcloud, name):
    return gcloud("run", "revisions", "describe", name, f"--region={REGION}")


def environment(revision):
    spec = revision["spec"]
    if len(spec["containers"]) != 1 or spec.get("volumes"):
        raise ValueError("unexpected container or volume in recovery runtime")
    container = spec["containers"][0]
    if any(container.get(k) for k in ("command", "args", "volumeMounts")):
        raise ValueError("recovery requires the reviewed web image entrypoint")
    env = container.get("env") or []
    if any(set(row) != {"name", "value"} for row in env) or len({row["name"] for row in env}) != len(env):
        raise ValueError("unexpected secret or duplicate recovery environment binding")
    return {row["name"]: row["value"] for row in env}


BUILD_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def recovery_image(gcloud, manifest, recovery_build_id, *, record=None):
    if not isinstance(recovery_build_id, str) or not BUILD_ID.fullmatch(recovery_build_id) or recovery_build_id == manifest["buildId"]:
        raise ValueError("expected a dedicated CSV recovery Build ID")
    recovery = record or gcloud("builds", "describe", recovery_build_id, f"--region={REGION}")
    source = recovery.get("sourceProvenance", {}).get("resolvedGitSource", {})
    sha = manifest["gitSha"]
    substitutions = recovery.get("substitutions", {})
    if (recovery.get("id") != recovery_build_id or recovery.get("status") != "SUCCESS"
            or substitutions.get("COMMIT_SHA") != sha or substitutions.get("_CANDIDATE_BUILD_ID") != manifest["buildId"]
            or source.get("url") != GIT_URL or source.get("revision") != sha):
        raise ValueError("CSV recovery Build does not match the candidate and resolved source")
    steps = recovery.get("steps", [])
    tag = f"{ROLLBACK_REPOSITORY}:{sha}"
    template = ROLLBACK_REPOSITORY.replace(PROJECT, "${PROJECT_ID}") + ":$COMMIT_SHA"
    if (len(steps) != 1 or steps[0].get("id") != "build-csv-recovery" or steps[0].get("name") != "gcr.io/cloud-builders/docker"
            or any(steps[0].get(key) for key in ("entrypoint", "script", "dir", "env", "secretEnv", "volumes"))
            or steps[0].get("args") not in (["build", "-f", "deploy/Dockerfile.csv-rollback", "-t", tag, "."],
                                            ["build", "-f", "deploy/Dockerfile.csv-rollback", "-t", template, "."])):
        raise ValueError("CSV recovery Build did not use the reviewed Dockerfile and image tag")
    images = [row for row in recovery.get("results", {}).get("images", []) if row.get("name") == f"{ROLLBACK_REPOSITORY}:{sha}"]
    if len(images) != 1 or not re.fullmatch(r"sha256:[0-9a-f]{64}", images[0].get("digest", "")):
        raise ValueError("CSV recovery Build has no unique immutable image")
    return ROLLBACK_REPOSITORY + "@" + images[0]["digest"]


def verify_base(gcloud, manifest, build):
    if (build.get("status") != "SUCCESS" or build.get("id") != manifest["buildId"]
            or build.get("substitutions", {}).get("COMMIT_SHA") != manifest["gitSha"]):
        raise ValueError("expected the successful candidate Build")
    old = version(gcloud, manifest["previousRevision"])
    if (old["metadata"]["labels"].get("git-sha") == BASE_SHA
            and BASE_IMAGE in (old["spec"]["containers"][0].get("image"), old["status"].get("imageDigest"))
            and old["spec"].get("serviceAccountName") == manifest["webServiceAccount"]):
        return
    # A previous first cutover may have been rolled back before v3 was published.
    if old["metadata"].get("name", "").startswith(SERVICE + "-fb-"):
        verify_readonly_ingress(gcloud, manifest, old)
        return
    raise ValueError("CSV recovery base or identity differs from the previous production image")


def verify_recovery_identity(target, manifest, image):
    require_reconciled_ready(target, label="CSV recovery revision")
    name, sha = fallback_name(manifest), manifest["gitSha"]
    labels = target["metadata"].get("labels", {})
    if (target["metadata"].get("name") != name or target["metadata"].get("namespace") != manifest["projectNumber"]
            or labels.get("serving.knative.dev/service") != SERVICE or labels.get("cloud.googleapis.com/location") != REGION
            or labels.get("csv-rollback") != BASE_SHA[:7] or labels.get("git-sha") != sha
            or target["spec"]["containers"][0].get("image") != image
            or target["status"].get("imageDigest", image) != image
            or target["spec"].get("serviceAccountName") != manifest["webServiceAccount"]):
        raise ValueError("CSV recovery revision identity, image or build labels differ")


def verify_readonly_ingress(gcloud, manifest, revision):
    """Recognize an earlier first-upgrade reader during a later routine v3 release."""
    labels = revision["metadata"].get("labels", {})
    sha, recovery_id = labels.get("git-sha", ""), labels.get("csv-build-id", "")
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or not BUILD_ID.fullmatch(recovery_id):
        raise ValueError("recovery revision has invalid historical provenance labels")
    recovery = gcloud("builds", "describe", recovery_id, f"--region={REGION}")
    build_id = recovery.get("substitutions", {}).get("_CANDIDATE_BUILD_ID", "")
    if not BUILD_ID.fullmatch(build_id):
        raise ValueError("CSV recovery Build lacks its original candidate identity")
    candidate = gcloud("builds", "describe", build_id, f"--region={REGION}")
    source = candidate.get("sourceProvenance", {}).get("resolvedGitSource", {})
    candidate_images = [row for row in candidate.get("results", {}).get("images", [])
                        if row.get("name") in (REPOSITORY, REPOSITORY + ":" + sha)
                        and re.fullmatch(r"sha256:[0-9a-f]{64}", row.get("digest", ""))]
    if (candidate.get("id") != build_id or candidate.get("status") != "SUCCESS"
            or candidate.get("substitutions", {}).get("COMMIT_SHA") != sha or len(candidate_images) != 1
            or source.get("url") != GIT_URL or source.get("revision") != sha):
        raise ValueError("historical recovery and candidate Build lineage differ")
    previous = {**manifest, "gitSha": sha, "buildId": build_id}
    image = recovery_image(gcloud, previous, recovery_id, record=recovery)
    verify_recovery_identity(revision, previous, image)
    verify_historical_recipe(sha)
    env = environment(revision)
    if (any(not key.startswith("MONITOR_") for key in env) or env.get("MONITOR_ALLOW_UNVERIFIED_LOCAL") != "false"
            or env.get("MONITOR_IAP_AUDIENCE") != manifest["iapAudience"] or env.get("MONITOR_EXPORT_BUCKET") != manifest["exportBucket"]
            or "MONITOR_RAG_COMMAND_FENCE" in env):
        raise ValueError("historical CSV web environment differs from the approved reader")
    return {"revision": fallback_name(previous), "image": image, "baseImage": BASE_IMAGE}


def verify_csv_rollback(gcloud, manifest, build, *, parked=True):
    verify_base(gcloud, manifest, build)
    name = fallback_name(manifest)
    target = version(gcloud, name)
    labels = target["metadata"].get("labels", {})
    image = recovery_image(gcloud, manifest, labels.get("csv-build-id"))
    if parked:
        service = gcloud("run", "services", "describe", SERVICE, f"--region={REGION}")
        if any(row["revisionName"] == name and (row["percent"] or row.get("tag"))
               for rows in traffic_planes(service, label=SERVICE).values() for row in rows):
            raise ValueError("CSV recovery revision must be untagged at zero traffic before promotion")
    verify_recovery_identity(target, manifest, image)
    # Every source, database, allowlist and storage binding follows the same candidate.
    # The legacy image has no RAG routes; do not mark it as implementing the command fence.
    expected = environment(version(gcloud, manifest["revision"]))
    expected.pop("MONITOR_RAG_COMMAND_FENCE", None)
    if environment(target) != expected or any(expected.get(k) != v for k, v in {
        "MONITOR_IAP_AUDIENCE": manifest["iapAudience"], "MONITOR_EXPORT_BUCKET": manifest["exportBucket"],
        "MONITOR_ALLOW_UNVERIFIED_LOCAL": "false",
    }.items()):
        raise ValueError("CSV recovery environment differs from the approved production reader")
    validate_web_values(manifest["iapAudience"], manifest["exportBucket"], manifest["projectNumber"])
    return {"revision": name, "image": image, "baseImage": BASE_IMAGE}


def main():
    if __package__:
        from .stage_first_csv_rollback import stage
        from .routine_release import Cloud, load, manifest_contract, require_idle_rag, verify_operator_source
        from .release_workloads import read_iap_backend, verify_ingress
    else:
        from stage_first_csv_rollback import stage
        from routine_release import Cloud, load, manifest_contract, require_idle_rag, verify_operator_source
        from release_workloads import read_iap_backend, verify_ingress

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("stage", "target", "verify-serving"))
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--credential-file", required=True)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--recovery-build-id")
    args = parser.parse_args()
    manifest = manifest_contract(load(args.manifest))
    if not manifest.get("firstV2Upgrade") or (args.action == "stage") != bool(args.recovery_build_id):
        parser.error("expect firstV2Upgrade manifest and --recovery-build-id only for stage")
    verify_operator_source(manifest["gitSha"])
    cloud = Cloud(manifest, args.credential_file, args.evidence_dir)
    build = cloud.gcloud("builds", "describe", manifest["buildId"], f"--region={REGION}")
    service = cloud.gcloud("run", "services", "describe", SERVICE, f"--region={REGION}")
    iam = cloud.gcloud("run", "services", "get-iam-policy", SERVICE, f"--region={REGION}")
    verify_ingress(service, iam, manifest["iapAudience"], read_iap_backend(cloud.gcloud, manifest["iapAudience"]))
    if args.action == "stage":
        verify_base(cloud.gcloud, manifest, build)
        image = recovery_image(cloud.gcloud, manifest, args.recovery_build_id)
        validate_web_values(manifest["iapAudience"], manifest["exportBucket"], manifest["projectNumber"])
        stage(cloud.gcloud, manifest, image, args.recovery_build_id)
    receipt = verify_csv_rollback(cloud.gcloud, manifest, build, parked=args.action == "stage")
    if args.action != "stage":
        require_idle_rag(cloud.rag_activity(job_exists=cloud.rag_job() is not None, rollback=True), rollback=True)
    planes = traffic_planes(service, label=SERVICE)
    if args.action == "verify-serving":
        for rows in planes.values():
            if sum(row["percent"] for row in rows if row["revisionName"] == receipt["revision"]) != 100:
                raise ValueError("CSV recovery revision does not serve 100% of stable traffic")
            if [row["revisionName"] for row in rows if row.get("tag") == "candidate"] != [receipt["revision"]]:
                raise ValueError("candidate download origin has not been switched to the recovery revision")
    print(json.dumps(receipt | {"action": args.action, "traffic": planes}, indent=2))


if __name__ == "__main__":
    main()
