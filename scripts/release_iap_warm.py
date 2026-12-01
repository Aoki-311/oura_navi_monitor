"""Bootstrap the private interactive IAP worker before exposing a candidate reader."""
import argparse
import json
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.iap_job_contract import (
    JOB_ACCOUNT, JOB_ENV, JOB_RESOURCE, PROJECT, PROJECT_NUMBER, REGION, WEB_SERVICE,
    validate_iap_job_image,
)
from app.iap_warm_contract import (
    WORKER_RESOURCE, WORKER_NAME, WORKER_COMMAND, WORKER_ARGS, QUEUE_RESOURCE, DISPATCH_ACCOUNT,
    ready_revision_name, validate_warm_service, validate_task_queue, has_worker_invoker,
)
from scripts.release_iap_job import cloud_request, verified_job

TASKS = "https://cloudtasks.googleapis.com/v2/"
SCHEDULER = "https://cloudscheduler.googleapis.com/v1/"
HEARTBEAT = f"projects/{PROJECT}/locations/{REGION}/jobs/oura-navi-monitor-iap-outbox"
HEARTBEAT_ROUTE = "/maintenance/iap-outbox"
WEB_RESOURCE = WORKER_RESOURCE.rsplit("/", 1)[0] + "/" + WEB_SERVICE
MODE = "MONITOR_IAP_DISPATCH_MODE"
PIN = "MONITOR_IAP_WORKER_IMAGE"
INVOKER = "serviceAccount:" + DISPATCH_ACCOUNT


def worker_spec(image):
    validate_iap_job_image(image)
    return {
        "ingress": "INGRESS_TRAFFIC_INTERNAL_ONLY", "invokerIamDisabled": False,
        "scaling": {"minInstanceCount": 1, "maxInstanceCount": 2},
        "template": {
            "serviceAccount": JOB_ACCOUNT, "maxInstanceRequestConcurrency": 1, "timeout": "120s",
            "containers": [{
                "image": image, "command": WORKER_COMMAND, "args": WORKER_ARGS,
                "resources": {"limits": {"cpu": "1", "memory": "512Mi"}, "cpuIdle": True},
                "env": [{"name": k, "value": v} for k, v in JOB_ENV.items()],
                "startupProbe": {"httpGet": {"path": "/healthz", "port": 8080}, "periodSeconds": 4,
                                 "timeoutSeconds": 3, "failureThreshold": 30},
            }],
        },
        "traffic": [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST", "percent": 100}],
    }


def resource_matches(name, expected):
    return name in (expected, expected.replace(f"projects/{PROJECT}/", f"projects/{PROJECT_NUMBER}/", 1))


def env_pin(entries):
    def values(name):
        items = [item for item in entries if item.get("name", "").upper() == name]
        if len(items) > 1 or any(set(item) != {"name", "value"} or item["name"] != name for item in items):
            raise ValueError(f"Ambiguous Web setting {name}")
        return [item["value"] for item in items]
    mode, pin = values(MODE), values(PIN)
    if not pin and mode in ([], ["job"]):
        return None
    if mode != ["tasks"] or len(pin) != 1:
        raise ValueError("Missing or inconsistent Web worker pin")
    validate_iap_job_image(pin[0])
    return pin[0]


def published_pin(run):
    service = run("GET", WEB_RESOURCE)
    targets = service.get("trafficStatuses") or []
    if (not resource_matches(service.get("name"), WEB_RESOURCE) or service.get("reconciling")
            or not service.get("generation") or service.get("generation") != service.get("observedGeneration")
            or (service.get("terminalCondition") or {}).get("state") != "CONDITION_SUCCEEDED"
            or service.get("deleteTime") or sum(target.get("percent", 0) for target in targets) != 100):
        raise ValueError("Cannot establish which production Monitor readers use the worker")
    names = set()
    for target in targets:
        if target.get("percent") or target.get("tag"):
            revision = target.get("revision", "")
            short = revision.rsplit("/", 1)[-1]
            if (not re.fullmatch(re.escape(WEB_SERVICE) + r"-[a-z0-9-]+", short)
                    or (revision != short and not resource_matches(revision, WEB_RESOURCE + "/revisions/" + short))):
                raise ValueError("Unexpected production Monitor reader revision")
            names.add(WEB_RESOURCE + "/revisions/" + short)
    pins = set()
    for name in sorted(names):
        revision = run("GET", name)
        if not resource_matches(revision.get("name"), name) or len(revision.get("containers", [])) != 1:
            raise ValueError("Unexpected production Monitor reader")
        pin = env_pin(revision["containers"][0].get("env", []))
        if pin:
            pins.add(pin)
    if len(pins) > 1:
        raise ValueError("Routable Monitor readers expect different IAP workers")
    return next(iter(pins), None)


def ensure_invoker(run, *, grant):
    path = WORKER_RESOURCE + ":getIamPolicy?options.requestedPolicyVersion=3"
    policy = run("GET", path)
    if has_worker_invoker(policy):
        return
    if not grant or not policy.get("etag"):
        raise ValueError("Missing dedicated IAP task invoker or IAM etag")
    updated = {**policy, "bindings": [*policy.get("bindings", []),
                                       {"role": "roles/run.invoker", "members": [INVOKER]}]}
    run("POST", WORKER_RESOURCE + ":setIamPolicy", {"policy": updated})
    if not has_worker_invoker(run("GET", path)):
        raise ValueError("The dedicated worker invoker binding was not observed")


def check_runtime(run, service, image):
    short = ready_revision_name(service)
    revision = run("GET", WORKER_RESOURCE + "/revisions/" + short)
    return validate_warm_service(service, revision, expected_image=image)


def heartbeat_spec(uri):
    return {"name": HEARTBEAT, "schedule": "*/2 * * * *", "timeZone": "Etc/UTC", "attemptDeadline": "90s",
            "httpTarget": {"uri": uri + HEARTBEAT_ROUTE, "httpMethod": "POST",
                           "oidcToken": {"serviceAccountEmail": DISPATCH_ACCOUNT, "audience": uri}}}


def verify_heartbeat(job, uri):
    spec = heartbeat_spec(uri)
    target = job.get("httpTarget") or {}
    retries = job.get("retryConfig") or {}
    if (not resource_matches(job.get("name"), HEARTBEAT) or job.get("state") != "ENABLED"
            or any(job.get(key) != spec[key] for key in ("schedule", "timeZone", "attemptDeadline"))
            or any(target.get(key) != value for key, value in spec["httpTarget"].items())
            or target.get("body") or target.get("oauthToken") or job.get("pubsubTarget") or job.get("appEngineHttpTarget")
            or retries.get("retryCount", 0) != 0 or retries.get("maxRetryDuration", "0s") != "0s"):
        raise ValueError("IAP outbox schedule, target, identity or retry settings differ")
    headers = {name.lower() for name in (target.get("headers") or {})}
    if headers - {"user-agent", "content-length", "content-type"}:
        raise ValueError("IAP outbox schedule has unexpected HTTP headers")


def ensure_heartbeat(scheduler, uri, *, create):
    try:
        job = scheduler("GET", HEARTBEAT)
    except HTTPError as exc:
        if exc.code != 404 or not create:
            raise
        # Cloud Scheduler takes the full new job name in the request body.
        try:
            scheduler("POST", HEARTBEAT.rsplit("/", 1)[0], heartbeat_spec(uri))
        except HTTPError as conflict:
            if conflict.code != 409:
                raise
        job = scheduler("GET", HEARTBEAT)
    verify_heartbeat(job, uri)


def check_warm(run, tasks, scheduler, image):
    validate_task_queue(tasks("GET", QUEUE_RESOURCE))
    uri = check_runtime(run, run("GET", WORKER_RESOURCE), image)
    ensure_invoker(run, grant=False)
    ensure_heartbeat(scheduler, uri, create=False)
    return uri


def finish_creation(run, operation):
    deadline = time.monotonic() + 360
    while not operation.get("done"):
        path = operation.get("name", "")
        if not re.fullmatch(rf"projects/(?:{PROJECT}|{PROJECT_NUMBER})/locations/{REGION}/operations/[\w.-]+", path):
            raise ValueError("Unexpected IAP worker creation operation")
        if time.monotonic() >= deadline:
            raise ValueError("IAP worker creation is pending; inspect it before retrying")
        time.sleep(2)
        operation = run("GET", path)
    if "error" in operation:
        raise ValueError(f"IAP worker creation failed: {operation['error']}")


def prepare(run, tasks, scheduler, candidate_image, fallback_image, reviewed_pin=None):
    validate_iap_job_image(candidate_image)
    verified_job(run("GET", JOB_RESOURCE), fallback_image)
    validate_task_queue(tasks("GET", QUEUE_RESOURCE))
    current_pin = published_pin(run)
    if reviewed_pin:
        validate_iap_job_image(reviewed_pin)
        if current_pin and current_pin != reviewed_pin:
            raise ValueError("Reviewed worker image conflicts with an active reader")
    image = current_pin or reviewed_pin or candidate_image
    try:
        service = run("GET", WORKER_RESOURCE)
    except HTTPError as exc:
        if exc.code != 404:
            raise
        if current_pin:
            raise ValueError("An active Web revision references a missing IAP worker") from exc
        path = WORKER_RESOURCE.rsplit("/", 1)[0] + "?serviceId=" + WORKER_NAME
        finish_creation(run, run("POST", path, worker_spec(image)))
        service = run("GET", WORKER_RESOURCE)
    # Never adopt or replace an arbitrary worker, or grant invocation before its spec is verified.
    uri = check_runtime(run, service, image)
    # Bootstrap can resume between creation and its first IAM binding. A later
    # release cannot silently undo a deliberate revocation on a routable worker.
    ensure_invoker(run, grant=current_pin is None)
    ensure_heartbeat(scheduler, uri, create=True)
    return image


def main():
    from scripts.iap_web_release import IMAGE, web_iap_environment, require_web_target, release_config, verify_source_template

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", required=True, action="store_true")
    parser.add_argument("--project", required=True)
    parser.add_argument("--project-number", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--service", required=True)
    parser.add_argument("--service-account", required=True)
    parser.add_argument("--candidate-image", required=True)
    parser.add_argument("--pin-output", type=Path, required=True)
    identity = parser.add_mutually_exclusive_group(required=True)
    identity.add_argument("--credential-file")
    identity.add_argument("--cloud-build", action="store_true")
    args = parser.parse_args()
    require_web_target(args.project, args.project_number, args.region, args.service, args.service_account)
    env = web_iap_environment(bootstrap_image=args.candidate_image)
    verify_source_template((ROOT / "deploy/cloudrun.env.yaml").read_text(encoding="utf-8"), env)
    pin = ""
    if env.get(MODE) == "tasks":
        # An explicitly reviewed first-release pin also permits recovery across interrupted builds.
        pin = prepare(cloud_request(args.credential_file), cloud_request(args.credential_file, endpoint=TASKS),
                      cloud_request(args.credential_file, endpoint=SCHEDULER), args.candidate_image, env[IMAGE],
                      reviewed_pin=release_config().get("workerImage"))
    args.pin_output.write_text(pin + "\n", encoding="utf-8")
    print(json.dumps({"worker": WORKER_NAME, "approvedImage": pin or None}))


if __name__ == "__main__":
    main()
