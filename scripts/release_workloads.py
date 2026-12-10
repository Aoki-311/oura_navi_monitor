"""Web configuration and the dedicated production document worker release contract."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

if __package__:
    from .iap_web_release import environment_for_revision, web_iap_environment, verify_source_template, verify_web_readback
    from .verify_candidate_service import _require_revision_identity
    from .validate_refresh_job import _container, _first, _timeout_seconds
    from .verify_service_access_contract import require_reconciled_ready
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from iap_web_release import environment_for_revision, web_iap_environment, verify_source_template, verify_web_readback
    from verify_candidate_service import _require_revision_identity
    from validate_refresh_job import _container, _first, _timeout_seconds
    from verify_service_access_contract import require_reconciled_ready

from app.material_registration_contract import (
    FEATURE_FLAGS, IMAGE_ENV, MUTATION_JOB_ENV, PRE_MATERIALS_IMAGE, PROTOCOL_ENV, material_web_container,
    registration_environment, resolved_monitor_image, validate_mutation_name,
)

PROJECT = "lcs-developer-483404"
REGION = "us-central1"
SERVICE = "oura-navi-monitor"
REPOSITORY = f"{REGION}-docker.pkg.dev/{PROJECT}/cloud-run-source-deploy/{SERVICE}"
BASE_SHA = "6aa78642a4ae453d4b263779d79bd35641373c46"
BASE_IMAGE = PRE_MATERIALS_IMAGE
# Build 324f71f7 serves the v2 snapshot with the forward-compatible reader
# while the previous hourly writer is still in service.
TRANSITION_READER_REVISION = SERVICE + "-359e30a-324f71f7"
TRANSITION_READER_SHA = "359e30a6fed031ddef2cc1cdec61d0311d419cfc"
TRANSITION_READER_IMAGE = REPOSITORY + "@sha256:3a440566b1b8e081ce1b0bbdbd4c65ecc948810bf73b3a08b50d30e3605ae806"
RAG_JOB = "oura-navi-monitor-rag-versions"
RAG_ACCOUNT = f"oura-navi-monitor@{PROJECT}.iam.gserviceaccount.com"
RAG_ENV = {"MONITOR_PROJECT_ID": PROJECT, "MONITOR_FIRESTORE_DATABASE": "lcs-user-data",
           "MONITOR_SOURCE_SERVICE": "lcs-rag-app"}


def matches_revision_image(declared, resolved, expected_image):
    """Use the same digest evidence as the running web, including historical CSV readers."""
    if not isinstance(expected_image, str) or "@" not in expected_image:
        return False
    try:
        return resolved_monitor_image(declared, resolved, repository=expected_image.rsplit("@", 1)[0]) == expected_image
    except ValueError:
        return False


def verify_previous_reader(gcloud, manifest):
    """Identify the serving web revision whose v2 statistics anchor this first upgrade."""
    name = manifest["previousRevision"]
    revision = gcloud("run", "revisions", "describe", name, f"--region={REGION}")
    _require_revision_identity(revision, project_id=PROJECT, project_number=manifest["projectNumber"],
                               region=REGION, service=SERVICE, revision=name)
    require_reconciled_ready(revision, label="previous production reader")
    labels = revision["metadata"]["labels"]
    if labels.get("serving.knative.dev/service") != SERVICE:
        raise ValueError("previous production reader belongs to another service")
    spec = revision["spec"]
    if spec.get("serviceAccountName") != manifest["webServiceAccount"]:
        raise ValueError("previous production reader runtime identity mismatch")
    containers = spec.get("containers") or []
    if (len(containers) != 1 or spec.get("volumes")
            or any(containers[0].get(k) for k in ("command", "args", "volumeMounts"))):
        raise ValueError("previous production reader uses an unexpected container or entrypoint")
    if name == TRANSITION_READER_REVISION:
        if labels.get("git-sha") != TRANSITION_READER_SHA or not matches_revision_image(
                containers[0].get("image"), revision["status"].get("imageDigest"), TRANSITION_READER_IMAGE):
            raise ValueError("previous production reader does not match its reviewed Build and image")
        verify_web_environment(revision, manifest, legacy_reader=True)
        env = containers[0].get("env", [])
        for key, expected in {"MONITOR_PROJECT_ID": PROJECT, "MONITOR_BQ_DATASET": "oura_navi_monitor",
                              "MONITOR_FIRESTORE_DATABASE": "lcs-user-data", "MONITOR_SOURCE_SERVICE": "lcs-rag-app"}.items():
            if [item.get("value") for item in env if item.get("name") == key] != [expected]:
                raise ValueError(f"previous production reader {key} differs from the production data source")
        return
    if labels.get("git-sha") == BASE_SHA and matches_revision_image(
            containers[0].get("image"), revision["status"].get("imageDigest"), BASE_IMAGE):
        return
    if name.startswith(SERVICE + "-fb-"):
        # Only an old reader actually serving traffic needs this provenance check.
        if __package__:
            from .csv_rollback import verify_readonly_ingress
        else:
            from csv_rollback import verify_readonly_ingress
        verify_readonly_ingress(gcloud, manifest, revision)
        return
    raise ValueError("previous production reader does not match the reviewed v2 image")


def validate_web_values(audience, bucket, project_number):
    if not re.fullmatch(r"[1-9][0-9]*", project_number) or not re.fullmatch(
        rf"/projects/{project_number}/(?:global/backendServices/[1-9][0-9]*|locations/{REGION}/services/{SERVICE})",
        audience,
    ):
        raise ValueError("expected IAP audience for this production Monitor ingress")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]", bucket) or bucket in {"lcs_rag_source", "misw_rag_source"}:
        raise ValueError("a dedicated private export bucket name is required")


def read_iap_backend(gcloud, audience):
    if "/global/backendServices/" not in audience:
        return None
    backend_id = audience.rsplit("/", 1)[-1]
    rows = gcloud("compute", "backend-services", "list", f"--filter=id={backend_id}")
    if len(rows) != 1 or str(rows[0].get("id")) != backend_id or rows[0].get("iap", {}).get("enabled") is not True:
        raise ValueError("expected an enabled IAP backend for this audience")
    backend = rows[0]
    if f"/projects/{PROJECT}/global/backendServices/" not in backend.get("selfLink", "") or not backend.get("backends"):
        raise ValueError("unexpected external IAP backend scope")
    for item in backend["backends"]:
        group = re.fullmatch(rf"https://[^/]+/compute/v1/projects/{PROJECT}/regions/{REGION}/networkEndpointGroups/([a-z0-9-]+)", item.get("group", ""))
        if not group:
            raise ValueError("IAP backend references an unreviewed endpoint group")
        endpoint = gcloud("compute", "network-endpoint-groups", "describe", group[1], f"--region={REGION}")
        if endpoint.get("networkEndpointType") != "SERVERLESS" or endpoint.get("cloudRun", {}).get("service") != SERVICE:
            raise ValueError("IAP backend does not route to the production Monitor")
    return {"id": backend_id, "iapEnabled": True, "service": SERVICE, "region": REGION}


def verify_ingress(service, iam, audience, backend=None):
    """Check the live trust boundary, independently of whether a deploy changed it."""
    annotations = service.get("metadata", {}).get("annotations", {})
    native = service.get("iapEnabled", annotations.get("run.googleapis.com/iap-enabled"))
    if "/locations/" in audience:
        if str(native).lower() != "true":
            raise ValueError("native IAP must be enabled for the Monitor service and its tagged revisions")
        return
    ingress = service.get("ingress", annotations.get("run.googleapis.com/ingress"))
    disabled = service.get("invokerIamDisabled", annotations.get("run.googleapis.com/invoker-iam-disabled", False))
    if ingress not in {"internal-and-cloud-load-balancing", "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"} or str(disabled).lower() != "false":
        raise ValueError("external IAP needs a restricted Cloud Run origin with Invoker checks")
    if any({"allUsers", "allAuthenticatedUsers"} & set(binding.get("members", [])) for binding in iam.get("bindings", [])):
        raise ValueError("external IAP origin grants a public service role")
    if not backend or backend != {"id": audience.rsplit("/", 1)[1], "iapEnabled": True, "service": SERVICE, "region": REGION}:
        raise ValueError("IAP backend does not route the reviewed audience to the Monitor service")


# v1 stops writes during a release. v2 also verifies the worker and per-library intake.
RAG_FENCE_ENV = "MONITOR_RAG_COMMAND_FENCE"
RAG_FENCE_VERSION = "service-lock-v2"


def has_rag_command_fence(revision):
    env = revision["spec"]["containers"][0].get("env") or []
    return [item.get("value") for item in env if item.get("name") == RAG_FENCE_ENV] == [RAG_FENCE_VERSION]


def record_candidate_material_access(gcloud, revision, image, generation, output):
    from scripts.material_writer_preflight import collect_material_ingress, verify_material_routes_unchanged
    inventory = collect_material_ingress(gcloud, candidate_revision=revision, candidate_image=image,
                                         tolerate_unverified_peers=True)
    routes = inventory["routes"]
    if (inventory["serviceGeneration"] != generation or (revision, "candidate", 0) not in routes
            or any(name == revision and percent for name, _, percent in routes)):
        raise ValueError("Candidate routing changed after the zero-traffic readback")
    peers = inventory["ingress"]
    if not any(row["revision"] == revision and row["image"] == image and row["registrationCompatible"]
               and row["requiredJobs"]
               for row in peers):
        raise ValueError("The candidate's own revision cannot accept registrations with this release configuration")
    blocked = [row["revision"] for row in peers if not row["registrationCompatible"] or row.get("pauseHoldsTraffic")]
    status = "browse-only" if blocked or inventory["retirementCheckReason"] else "compatible"
    report = {**inventory, "candidateRevision": revision, "candidateImage": image,
              "registrationCompatibility": status, "incompatibleRevisions": blocked}
    verify_material_routes_unchanged(gcloud, inventory)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"candidateMaterialCompatibility": status, "routes": inventory["routes"],
                      "retirementCheckReason": inventory["retirementCheckReason"],
                      "revisions": [{"revision": row["revision"], "image": row["image"],
                                     "compatible": row["registrationCompatible"]} for row in peers]}))


def verify_web_environment(revision, manifest, *, legacy_reader=False, expected_iap=None,
                           material_flags=None):
    spec = revision["spec"]
    container = material_web_container(spec) if material_flags else spec["containers"][0]
    env = container.get("env") or []
    if material_flags:
        if not matches_revision_image(container.get("image"), (revision.get("status") or {}).get("imageDigest"), material_flags[IMAGE_ENV]):
            raise ValueError("candidate web image differs from its material registration release pin")
        if MUTATION_JOB_ENV not in material_flags and any(item.get("name", "").upper() == MUTATION_JOB_ENV for item in env):
            raise ValueError(f"candidate web runtime has an unexpected {MUTATION_JOB_ENV}")
        for name, value in material_flags.items():
            if [item for item in env if item.get("name", "").upper() == name] != [{"name": name, "value": value}]:
                raise ValueError(f"candidate web runtime {name} differs from the material registration contract")
    if not legacy_reader:
        verify_web_readback(env, expected_iap if expected_iap is not None else environment_for_revision(revision))
    if not has_rag_command_fence(revision):
        raise ValueError("Web runtime is missing the release command fence version")
    for key, value in {"MONITOR_IAP_AUDIENCE": manifest["iapAudience"],
                       "MONITOR_EXPORT_BUCKET": manifest["exportBucket"],
                       "MONITOR_ALLOW_UNVERIFIED_LOCAL": "false"}.items():
        actual = [item.get("value") for item in env if item.get("name") == key]
        if actual != [value]:
            raise ValueError(f"Web runtime {key} differs from the release inventory")


def rag_deploy_arguments(create, image):
    return ("run", "jobs", "create" if create else "update", RAG_JOB, f"--region={REGION}",
            f"--image={image}", f"--service-account={RAG_ACCOUNT}", "--command=python",
            "--args=-m,app.jobs.rag_versions", "--tasks=1", "--parallelism=1", "--max-retries=1",
            "--task-timeout=600s", "--set-env-vars=" + ",".join(f"{k}={v}" for k, v in RAG_ENV.items()))


def verify_rag_job(job, image):
    if not job or job.get("metadata", {}).get("name") != RAG_JOB:
        raise ValueError("dedicated document Job is missing")
    require_reconciled_ready(job, label="document Job")
    container = _container(job["spec"])
    env = [(item.get("name"), item.get("value")) for item in container.get("env") or []]
    account = _first(job["spec"], "serviceAccountName", "serviceAccount")
    if (container.get("image") != image or account != RAG_ACCOUNT
            or container.get("command") != ["python"] or container.get("args") != ["-m", "app.jobs.rag_versions"]
            or sorted(env) != sorted(RAG_ENV.items())
            or str(_first(job["spec"], "taskCount")) != "1" or str(_first(job["spec"], "parallelism")) != "1"
            or str(_first(job["spec"], "maxRetries")) != "1"
            or _timeout_seconds(_first(job["spec"], "timeoutSeconds", "timeout")) != 600):
        raise ValueError("dedicated document Job image, command, identity, limits or environment differs")
    return {"job": RAG_JOB, "image": image, "serviceAccount": account, "entrypoint": ["python", *container["args"]], "env": dict(env)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audience", required=True)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--project-number", required=True)
    parser.add_argument("--service-readback", type=Path)
    parser.add_argument("--iam-readback", type=Path)
    parser.add_argument("--source", type=Path, default=Path("deploy/cloudrun.env.yaml"))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument("--check-values", action="store_true")
    parser.add_argument("--iap-worker-image")
    materials = parser.add_mutually_exclusive_group()
    materials.add_argument("--existing-original-registration", metavar="IMMUTABLE_IMAGE")
    materials.add_argument("--upload-and-register", metavar="IMMUTABLE_IMAGE")
    materials.add_argument("--registration-mode", choices=("existing-only", "upload-and-register"))
    parser.add_argument("--material-image", metavar="IMMUTABLE_IMAGE")
    parser.add_argument("--mutation-job", help="prepared material worker to bind to this candidate")
    parser.add_argument("--material-ingress-output", type=Path, help="record compatibility of all live and tagged revisions")
    mode.add_argument("--verify-revision", type=Path)
    args = parser.parse_args()
    if bool(args.registration_mode) != bool(args.material_image):
        parser.error("--registration-mode and --material-image must be supplied together")
    material_image = args.material_image or args.existing_original_registration or args.upload_and_register
    upload = bool(args.upload_and_register or args.registration_mode == "upload-and-register")
    material_flags = registration_environment(material_image, upload_enabled=upload) if material_image else None
    if args.material_ingress_output and not (args.verify_revision and material_image):
        parser.error("--material-ingress-output requires --verify-revision and a material image")
    if args.mutation_job is not None:
        if not upload:
            parser.error("--mutation-job is not part of the existing-originals-only release")
        validate_mutation_name(material_image, args.mutation_job)
        material_flags["MATERIAL_MUTATIONS_ENABLED"] = "true"
        material_flags[MUTATION_JOB_ENV] = args.mutation_job
    validate_web_values(args.audience, args.bucket, args.project_number)
    if args.check_values:
        return
    iap_roster = web_iap_environment(worker_image=args.iap_worker_image)
    if args.verify_revision:
        if not args.service_readback or not args.iam_readback:
            parser.error("candidate verification requires the live service and IAM readbacks")
        # Cloud Build runs this entry point with its configured build identity.
        def gcloud(*command):
            exe = shutil.which("gcloud") or "gcloud" if os.name == "nt" else "gcloud"
            response = subprocess.run([exe, *command, f"--project={PROJECT}", "--format=json", "--quiet"],
                                      capture_output=True, text=True, timeout=60, check=True)
            return json.loads(response.stdout)
        service = json.loads(args.service_readback.read_text())
        verify_ingress(service, json.loads(args.iam_readback.read_text()),
                       args.audience, read_iap_backend(gcloud, args.audience))
        revision = json.loads(args.verify_revision.read_text())
        verify_web_environment(revision, {"iapAudience": args.audience, "exportBucket": args.bucket},
                               expected_iap=iap_roster, material_flags=material_flags)
        if args.material_ingress_output:
            record_candidate_material_access(gcloud, revision["metadata"]["name"], material_image,
                                             service["metadata"]["generation"], args.material_ingress_output)
    else:
        source = args.source.read_text().rstrip()
        verify_source_template(source, iap_roster)
        values = {"MONITOR_IAP_AUDIENCE": args.audience, "MONITOR_EXPORT_BUCKET": args.bucket,
                  RAG_FENCE_ENV: RAG_FENCE_VERSION, **iap_roster}
        if material_flags:
            values.update(material_flags)
        defined = {line.partition(":")[0].strip().strip("\"'").upper() for line in source.splitlines()
                   if line.strip() and not line.lstrip().startswith("#")}
        material_keys = {*FEATURE_FLAGS, IMAGE_ENV, PROTOCOL_ENV, MUTATION_JOB_ENV}
        if (values.keys() | material_keys) & defined:
            raise ValueError("duplicate Web release configuration")
        args.output.write_text(source + "\n" + "".join(f"{key}: {json.dumps(value)}\n" for key, value in values.items()))


if __name__ == "__main__":
    main()
