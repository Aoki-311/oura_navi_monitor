"""Release and runtime contracts for the Monitor material workers."""
import re

from app.iap_job_contract import IMAGE_REPOSITORY, JOB_ACCOUNT, PROJECT, PROJECT_NUMBER, REGION, WEB_ACCOUNT, WEB_SERVICE
from app.material_registration_protocol import REGISTRATION_PROTOCOL_VERSION

JOB_NAME = WEB_SERVICE + "-rag-register"
PARENT = f"projects/{PROJECT}/locations/{REGION}"
JOB_RESOURCE = f"{PARENT}/jobs/{JOB_NAME}"
IMAGE_ENV = "MATERIAL_REGISTRATION_IMAGE"
PROTOCOL_ENV = "MATERIAL_REGISTRATION_PROTOCOL"
MODULE = "app.jobs.material_registration"
MUTATION_JOB_NAME = WEB_SERVICE + "-rag-mutate"
MUTATION_JOB_ENV = "MATERIAL_MUTATION_JOB"
MUTATION_MODULE = "app.jobs.material_mutations"
FEATURE_FLAGS = {
    "MATERIAL_REGISTRATION_ENABLED": "true",
    "MATERIAL_STORAGE_UPLOAD_ENABLED": "true",
    "MATERIAL_MUTATIONS_ENABLED": "false",
}
ORIGINALS_ONLY_FLAGS = {**FEATURE_FLAGS, "MATERIAL_STORAGE_UPLOAD_ENABLED": "false"}
JOB_ENV = {"MONITOR_PROJECT_ID": PROJECT, "MONITOR_SOURCE_SERVICE": "lcs-rag-app", **FEATURE_FLAGS}
JOB_PERMISSIONS = ("run.jobs.get", "run.jobs.run", "run.jobs.runWithOverrides")
# 6aa7864 predates both material APIs. Its actual release digest identifies
# this exception even if the revision was created from a tag.
PRE_MATERIALS_IMAGE = IMAGE_REPOSITORY + "@sha256:855db8af0574c679b3251978471fce53f2ee05b31ab96820a6dc210e4c0397ae"

# 88e2447 (Cloud Build efe61560). The three modern feature switches do not
# close its separate rag-versions API. Start the unchanged image with those
# POST routes removed before FastAPI includes the router. This immutable
# process cannot have accepted a material write earlier in its lifetime.
PAUSABLE_MATERIAL_IMAGE = IMAGE_REPOSITORY + "@sha256:c36613af15a07627467e6cec62ddbda17e695505fec03f065aeb1a109e16d6bd"
PAUSED_LEGACY_COMMAND = ["python"]
PAUSED_LEGACY_ARGS = ["-I", "-c", """import os
import sys
sys.path.insert(0, "/app")
from app.routers.rag_versions import router
router.routes[:] = [route for route in router.routes if route.methods <= {"GET", "HEAD", "OPTIONS"}]
import uvicorn
uvicorn.run("app.main:app", host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
"""]


def material_traffic_routes(rows):
    """Represent reachable tags and a revision's total traffic independently.

    Cloud Run can attach the entire revision share to a tag in its status
    even when the service requested that share on a separate untagged row.
    """
    shares = {}
    tags = {}
    for revision, tag, percent in rows:
        if type(percent) is not int or not 0 <= percent <= 100:
            raise ValueError("Invalid traffic allocation")
        if percent:
            shares[revision] = shares.get(revision, 0) + percent
        if tag:
            if tag in tags:
                raise ValueError("Duplicate traffic tag")
            tags[tag] = revision
    if sum(shares.values()) != 100:
        raise ValueError("Incomplete traffic allocation")
    routes = [(revision, "", percent) for revision, percent in shares.items()]
    routes.extend((revision, tag, 0) for tag, revision in tags.items())
    return sorted(routes)


def reviewed_pause_flags(image, env):
    if image != PAUSABLE_MATERIAL_IMAGE or not isinstance(env, list):
        return False
    flags = []
    for item in env:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            return False
        name = item["name"]
        if name.upper() in FEATURE_FLAGS:
            if set(item) != {"name", "value"} or item["value"] != "false":
                return False
            flags.append(name)
    return sorted(flags) == sorted(FEATURE_FLAGS)


def reviewed_pause_entrypoint(image, container):
    return (container.get("command") == PAUSED_LEGACY_COMMAND and container.get("args") == PAUSED_LEGACY_ARGS
            and reviewed_pause_flags(image, container.get("env")))


def retiring_web_writers(rows, routes, candidate_image):
    """88e did not track admitted HTTP calls. Require infrastructure retirement for old, unrouted processes."""
    if not isinstance(rows, list):
        raise ValueError("Missing Monitor revision inventory")
    found = set()
    pending = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("metadata"), dict):
            raise ValueError("Invalid entry in Monitor revision inventory")
        meta, status = row["metadata"], row.get("status") or {}
        name = meta.get("name", "")
        labels = meta.get("labels") or {}
        if (not isinstance(labels, dict) or not isinstance(status, dict)
                or not isinstance(name, str) or not re.fullmatch(re.escape(WEB_SERVICE) + r"-[a-z0-9-]+", name)
                or name in found or meta.get("namespace") != PROJECT_NUMBER
                or labels.get("serving.knative.dev/service") != WEB_SERVICE
                or labels.get("cloud.googleapis.com/location") != REGION):
            raise ValueError("Invalid entry in Monitor revision inventory")
        found.add(name)
        if name in routes:
            continue
        try:
            web, actual, paused = material_web_revision(row.get("spec") or {}, status)
            if paused or registration_peer_compatible(candidate_image, actual, web.get("env", [])):
                continue
        except (ValueError, AttributeError, TypeError):
            pass  # Unknown code or entrypoint must have retired before promotion.
        conditions = status.get("conditions") or []
        if not isinstance(conditions, list) or not all(isinstance(item, dict) for item in conditions):
            raise ValueError("Invalid conditions in Monitor revision inventory")
        active = [item for item in conditions if item.get("type") == "Active"]
        if len(active) != 1 or active[0].get("status") != "False" or active[0].get("reason") != "Retired":
            pending.append(name)
    if not set(routes) <= found:
        raise ValueError("Revision inventory omitted a reachable Monitor revision")
    return sorted(pending)


def same_resource(actual, resource):
    return actual in (resource, resource.replace(f"projects/{PROJECT}/", f"projects/{PROJECT_NUMBER}/", 1))


def validate_image(image):
    if not isinstance(image, str) or not re.fullmatch(re.escape(IMAGE_REPOSITORY) + r"@sha256:[0-9a-f]{64}", image):
        raise ValueError("Registration Job requires an immutable Monitor image digest")


def resolved_monitor_image(declared, resolved, *, repository=IMAGE_REPOSITORY):
    """Resolve a tag using Cloud Run v1 status; a pinned declaration stands on its own."""
    digest_pattern = r"sha256:[0-9a-f]{64}"
    if not isinstance(declared, str):
        raise ValueError("Cloud Run did not resolve the Monitor image")
    reference_pattern = re.escape(repository) + r"(?::[\w][\w.-]{0,127})?"
    if resolved is None:
        pinned = re.fullmatch(reference_pattern + "@(" + digest_pattern + ")", declared, re.ASCII)
        if pinned:
            return repository + "@" + pinned.group(1)
    if not isinstance(resolved, str):
        raise ValueError("Cloud Run did not resolve the Monitor image")
    image = repository + "@" + resolved if re.fullmatch(digest_pattern, resolved) else resolved
    if not re.fullmatch(re.escape(repository) + "@" + digest_pattern, image):
        raise ValueError("Cloud Run did not resolve the expected repository and digest")
    digest = image.split("@", 1)[1]
    if declared == digest and resolved == image:
        return image
    reference, separator, pin = declared.partition("@")
    if not re.fullmatch(reference_pattern, reference, re.ASCII) or (separator and pin != digest):
        raise ValueError("Declared and resolved Monitor images do not match")
    return image


def material_web_container(spec, *, status=None):
    """Check the original web runtime or the exact approved startup of the paused 88e image."""
    containers = spec.get("containers")
    if (spec.get("serviceAccountName") != WEB_ACCOUNT or spec.get("volumes")
            or not isinstance(containers, list) or len(containers) != 1 or not isinstance(containers[0], dict)):
        raise ValueError("Unexpected material web runtime account, volumes or containers")
    container = containers[0]
    if container.get("volumeMounts") or container.get("workingDir") not in (None, "", "/app"):
        raise ValueError("Unexpected material web entrypoint")
    if container.get("command") or container.get("args"):
        if status is None or not reviewed_pause_entrypoint(
                resolved_monitor_image(container.get("image"), status.get("imageDigest")), container):
            raise ValueError("Unexpected material web entrypoint")
    return container


def material_web_revision(spec, status):
    container = material_web_container(spec, status=status)
    actual = resolved_monitor_image(container.get("image"), status.get("imageDigest"))
    return container, actual, reviewed_pause_entrypoint(actual, container)


def registration_peer_compatible(candidate_image, actual_image, env):
    """Whether this standard web image can share this candidate's material data."""
    validate_image(candidate_image)
    validate_image(actual_image)
    if actual_image == PRE_MATERIALS_IMAGE:
        return True
    if actual_image != candidate_image or not isinstance(env, list):
        return False
    # With a different binary, a protocol number or three disabled switches
    # do not prove what its registration and legacy replacement routes do.
    values = {}
    keys = {*FEATURE_FLAGS, IMAGE_ENV, PROTOCOL_ENV}
    for item in env:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            return False
        key = item["name"].upper()
        if key not in keys:
            continue
        if item["name"] != key or key in values or set(item) != {"name", "value"}:
            return False
        values[key] = item["value"]
    if values.get(IMAGE_ENV) != candidate_image or values.get(PROTOCOL_ENV) != str(REGISTRATION_PROTOCOL_VERSION):
        return False
    if any(values.get(key, "false") not in ("true", "false") for key in FEATURE_FLAGS):
        return False
    # This exact web implementation disables all legacy POSTs in these two
    # modes. When all three flags are off its legacy replacement API is open.
    return (values.get("MATERIAL_REGISTRATION_ENABLED") == "true" or
            (values.get("MATERIAL_STORAGE_UPLOAD_ENABLED") == "true" and
             values.get("MATERIAL_MUTATIONS_ENABLED") == "true"))


def upload_job_name(image):
    return registration_job_name(image, upload_enabled=True)


def registration_job_name(image, *, upload_enabled):
    validate_image(image)
    prefix = "-rag-add-" if upload_enabled else "-rag-reg-"
    return WEB_SERVICE + prefix + image.split("@sha256:")[1][:16]


def web_upload_environment(image):
    return registration_environment(image, upload_enabled=True)


def registration_environment(image, *, upload_enabled):
    validate_image(image)
    flags = FEATURE_FLAGS if upload_enabled else ORIGINALS_ONLY_FLAGS
    return {**flags, IMAGE_ENV: image, PROTOCOL_ENV: str(REGISTRATION_PROTOCOL_VERSION)}


def versioned_mutation_name(image):
    validate_image(image)
    return MUTATION_JOB_NAME + "-" + image.split("@sha256:")[1][:16]


def validate_mutation_name(image, name):
    if name not in (versioned_mutation_name(image), MUTATION_JOB_NAME):
        raise ValueError("Unexpected material mutation Job for the candidate image")


def mutation_job_spec(image, name):
    validate_mutation_name(image, name)
    env = {**JOB_ENV, "MATERIAL_REGISTRATION_ENABLED": "false", "MATERIAL_STORAGE_UPLOAD_ENABLED": "false",
           "MATERIAL_MUTATIONS_ENABLED": "true", IMAGE_ENV: image, MUTATION_JOB_ENV: name}
    return _job_spec(image, name, MUTATION_MODULE, env)


def job_spec(image, *, upload_enabled=True):
    name = registration_job_name(image, upload_enabled=upload_enabled)
    env = {**JOB_ENV, **registration_environment(image, upload_enabled=upload_enabled)}
    return _job_spec(image, name, MODULE, env)


def _job_spec(image, name, module, env):
    return {
        "name": f"{PARENT}/jobs/{name}",
        "template": {"taskCount": 1, "parallelism": 1, "template": {
            "serviceAccount": JOB_ACCOUNT, "maxRetries": 0, "timeout": "3600s",
            "containers": [{"image": image, "command": ["python"], "args": ["-m", module],
                            "resources": {"limits": {"cpu": "2", "memory": "1Gi"}},
                            "env": [{"name": key, "value": value} for key, value in env.items()]}],
        }},
    }


def verified_registration_job(job, image, *, upload_enabled=True):
    return _verified_job(job, image, job_spec(image, upload_enabled=upload_enabled))


def verified_mutation_job(job, image, name):
    return _verified_job(job, image, mutation_job_spec(image, name))


def _verified_job(job, image, expected):
    if not isinstance(job, dict) or not same_resource(job.get("name"), expected["name"]):
        raise ValueError("Unexpected material Job resource")
    generation = job.get("generation")
    condition = job.get("terminalCondition")
    if (job.get("deleteTime") or job.get("reconciling") or not isinstance(job.get("etag"), str)
            or not job["etag"].strip() or not isinstance(generation, str) or not re.fullmatch(r"[1-9][0-9]*", generation)
            or generation != job.get("observedGeneration")
            or not isinstance(condition, dict) or condition.get("state") != "CONDITION_SUCCEEDED"):
        raise ValueError("Material Job has not reconciled its current generation")
    spec = job.get("template")
    if not isinstance(spec, dict) or not isinstance(spec.get("template"), dict):
        raise ValueError("Material Job task template is missing or unreadable")
    task = spec["template"]
    counts = (spec.get("taskCount"), spec.get("parallelism"), task.get("maxRetries"))
    if (not all(type(n) is int for n in counts) or counts != (1, 1, 0) or task.get("timeout") != "3600s"
            or task.get("serviceAccount") != JOB_ACCOUNT or task.get("volumes")):
        raise ValueError("Material Job runtime identity, task limits or volumes differ from the release")
    containers = task.get("containers")
    if not isinstance(containers, list) or len(containers) != 1 or not isinstance(containers[0], dict):
        raise ValueError("Material Job requires a single worker")
    worker = containers[0]
    expected_worker = expected["template"]["template"]["containers"][0]
    if (worker.get("image") != image or worker.get("command") != expected_worker["command"]
            or worker.get("args") != expected_worker["args"] or worker.get("workingDir") not in (None, "", "/app")
            or worker.get("volumeMounts")):
        raise ValueError("Material Job image or entrypoint differs from the candidate")
    env = worker.get("env")
    expected_env = expected_worker["env"]
    if (not isinstance(env, list) or len(env) != len(expected_env)
            or not all(entry in env for entry in expected_env)):
        raise ValueError("Material Job environment differs from the selected configuration")
    return {"job": job["name"], "generation": generation, "image": image, "serviceAccount": JOB_ACCOUNT, "ready": True}
