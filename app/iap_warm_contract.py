"""Validate the single production destination for interactive Monitor IAP operations."""
import re
from urllib.parse import urlsplit

from app.iap_job_contract import (
    JOB_ACCOUNT, JOB_ENV, PROJECT, PROJECT_NUMBER, REGION, validate_iap_job_image,
)

WORKER_NAME = "oura-navi-monitor-iap-worker"
QUEUE_NAME = "oura-navi-monitor-iap"
DISPATCH_ACCOUNT = f"oura-monitor-iap-invoker@{PROJECT}.iam.gserviceaccount.com"
WORKER_RESOURCE = f"projects/{PROJECT}/locations/{REGION}/services/{WORKER_NAME}"
QUEUE_RESOURCE = f"projects/{PROJECT}/locations/{REGION}/queues/{QUEUE_NAME}"
WORKER_COMMAND = ["python"]
WORKER_ARGS = ["-m", "uvicorn", "app.iap_worker_service:app", "--host", "0.0.0.0", "--port", "8080"]


def _matches_resource(name, resource):
    return name in (resource, resource.replace(f"projects/{PROJECT}/", f"projects/{PROJECT_NUMBER}/", 1))


def _seconds(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,9})?s", value):
        raise ValueError("Invalid Cloud Tasks duration")
    return float(value[:-1])


def has_worker_invoker(policy):
    """Check the service-level invoker binding shared by Cloud Tasks and the scheduler."""
    if not isinstance(policy, dict) or not isinstance(policy.get("bindings", []), list):
        raise ValueError("Invalid IAP worker IAM policy")
    found = False
    for binding in policy.get("bindings", []):
        if not isinstance(binding, dict) or not isinstance(binding.get("members"), list):
            raise ValueError("Invalid IAP worker IAM binding")
        members = set(binding["members"])
        if members & {"allUsers", "allAuthenticatedUsers"}:
            raise ValueError("IAP worker has public IAM access")
        if binding.get("role") in {"roles/run.viewer", "roles/viewer"}:
            continue
        if binding.get("role") != "roles/run.invoker":
            raise ValueError("IAP worker has an unreviewed service IAM role")
        if found or members != {"serviceAccount:" + DISPATCH_ACCOUNT} or "condition" in binding:
            raise ValueError("IAP worker has an unexpected invoker")
        found = True
    return found


def validate_task_queue(queue):
    if (not isinstance(queue, dict) or not _matches_resource(queue.get("name"), QUEUE_RESOURCE)
            or queue.get("state") != "RUNNING" or queue.get("httpTarget") or queue.get("appEngineRoutingOverride")):
        raise ValueError("Unexpected IAP queue, state or routing override")
    rates = queue.get("rateLimits") or {}
    retries = queue.get("retryConfig") or {}
    attempts = retries.get("maxAttempts")
    duration = _seconds(retries.get("maxRetryDuration", "0s"))
    if (rates.get("maxConcurrentDispatches") != 2 or type(attempts) is not int
            or not (12 <= attempts <= 30) or _seconds(retries.get("minBackoff")) != 1
            or _seconds(retries.get("maxBackoff")) != 60 or retries.get("maxDoublings", 0) < 5
            or (duration != 0 and not 600 <= duration <= 3600)):
        raise ValueError("Unexpected IAP queue concurrency or retry configuration")


def _short_revision(value):
    if not isinstance(value, str):
        raise ValueError("Missing IAP worker revision")
    short = value.rsplit("/", 1)[-1]
    if (not re.fullmatch(re.escape(WORKER_NAME) + r"-[a-z0-9-]+", short)
            or (value != short and not _matches_resource(value, WORKER_RESOURCE + "/revisions/" + short))):
        raise ValueError("Unexpected IAP worker revision")
    return short


def ready_revision_name(service):
    if not isinstance(service, dict) or not _matches_resource(service.get("name"), WORKER_RESOURCE):
        raise ValueError("Unexpected IAP worker service")
    generation = service.get("generation")
    scaling = service.get("scaling") or {}
    if (service.get("ingress") != "INGRESS_TRAFFIC_INTERNAL_ONLY" or service.get("invokerIamDisabled")
            or service.get("defaultUriDisabled") or service.get("iapEnabled") or service.get("deleteTime") or service.get("reconciling")
            or not isinstance(generation, str) or not re.fullmatch(r"[1-9][0-9]*", generation)
            or service.get("observedGeneration") != generation
            or (service.get("terminalCondition") or {}).get("state") != "CONDITION_SUCCEEDED"
            or scaling.get("minInstanceCount") != 1 or scaling.get("maxInstanceCount") != 2
            or scaling.get("scalingMode") not in (None, "AUTOMATIC", "SCALING_MODE_UNSPECIFIED")):
        raise ValueError("IAP worker is not ready, private and warm")
    ready = _short_revision(service.get("latestReadyRevision"))
    targets = service.get("trafficStatuses")
    if (_short_revision(service.get("latestCreatedRevision")) != ready or not isinstance(targets, list)
            or len(targets) != 1 or targets[0].get("tag") or targets[0].get("percent") != 100
            or _short_revision(targets[0].get("revision")) != ready):
        raise ValueError("IAP worker requires a single current serving revision")
    return ready


def validate_worker_uri(uri):
    if not isinstance(uri, str):
        raise ValueError("Missing IAP worker URI")
    parts = urlsplit(uri)
    fixed_host = f"{WORKER_NAME}-{PROJECT_NUMBER}.{REGION}.run.app"
    hashed_host = re.escape(WORKER_NAME) + r"-[a-z0-9]+-uc\.a\.run\.app"
    if (parts.scheme != "https" or parts.path or parts.query or parts.fragment
            or uri != "https://" + parts.netloc
            or (parts.netloc != fixed_host and not re.fullmatch(hashed_host, parts.netloc))):
        raise ValueError("Unexpected IAP worker URI")
    return uri


def validate_warm_service(service, revision, *, expected_image):
    name = ready_revision_name(service)
    validate_iap_job_image(expected_image)
    if (not isinstance(revision, dict) or not _matches_resource(revision.get("name"), WORKER_RESOURCE + "/revisions/" + name)
            or revision.get("serviceAccount") != JOB_ACCOUNT or revision.get("timeout") != "120s"
            or revision.get("maxInstanceRequestConcurrency") != 1 or revision.get("deleteTime")
            or revision.get("reconciling") or revision.get("volumes")
            or not any(c.get("type") == "Ready" and c.get("state") == "CONDITION_SUCCEEDED"
                       for c in (revision.get("conditions") or []))):
        raise ValueError("Unexpected IAP worker revision configuration")
    containers = revision.get("containers")
    if not isinstance(containers, list) or len(containers) != 1:
        raise ValueError("IAP worker requires one container")
    worker = containers[0]
    env = worker.get("env")
    expected_env = [{"name": name, "value": value} for name, value in JOB_ENV.items()]
    resources = worker.get("resources") or {}
    limits = resources.get("limits") or {}
    if (worker.get("image") != expected_image or worker.get("command") != WORKER_COMMAND
            or worker.get("args") != WORKER_ARGS or worker.get("workingDir") not in (None, "", "/app")
            or worker.get("volumeMounts") or not isinstance(env, list) or len(env) != len(expected_env)
            or not all(entry in env for entry in expected_env) or resources.get("cpuIdle") is not True
            or limits.get("cpu") not in ("1", "1000m") or limits.get("memory") not in ("512Mi", "536870912")
            or ((worker.get("startupProbe") or {}).get("httpGet") or {}).get("path") != "/healthz"):
        raise ValueError("IAP worker image, entrypoint, roster or resources differ from the approved configuration")
    return validate_worker_uri(service.get("uri"))
