"""Release and runtime contract for the existing-originals registration Job."""
import re

from app.iap_job_contract import IMAGE_REPOSITORY, JOB_ACCOUNT, PROJECT, PROJECT_NUMBER, REGION, WEB_SERVICE

JOB_NAME = WEB_SERVICE + "-rag-register"
PARENT = f"projects/{PROJECT}/locations/{REGION}"
JOB_RESOURCE = f"{PARENT}/jobs/{JOB_NAME}"
MODULE = "app.jobs.material_registration"
FEATURE_FLAGS = {
    "MATERIAL_REGISTRATION_ENABLED": "true",
    "MATERIAL_STORAGE_UPLOAD_ENABLED": "false",
    "MATERIAL_MUTATIONS_ENABLED": "false",
}
JOB_ENV = {"MONITOR_PROJECT_ID": PROJECT, "MONITOR_SOURCE_SERVICE": "lcs-rag-app", **FEATURE_FLAGS}
JOB_PERMISSIONS = ("run.jobs.get", "run.jobs.run", "run.jobs.runWithOverrides")


def same_resource(actual, resource):
    return actual in (resource, resource.replace(f"projects/{PROJECT}/", f"projects/{PROJECT_NUMBER}/", 1))


def validate_image(image):
    if not isinstance(image, str) or not re.fullmatch(re.escape(IMAGE_REPOSITORY) + r"@sha256:[0-9a-f]{64}", image):
        raise ValueError("Registration Job requires an immutable Monitor image digest")


def job_spec(image):
    validate_image(image)
    return {
        "name": JOB_RESOURCE,
        "template": {"taskCount": 1, "parallelism": 1, "template": {
            "serviceAccount": JOB_ACCOUNT, "maxRetries": 0, "timeout": "3600s",
            "containers": [{"image": image, "command": ["python"], "args": ["-m", MODULE],
                            "env": [{"name": key, "value": value} for key, value in JOB_ENV.items()]}],
        }},
    }


def verified_registration_job(job, image):
    validate_image(image)
    if not isinstance(job, dict) or not same_resource(job.get("name"), JOB_RESOURCE):
        raise ValueError("Unexpected registration Job resource")
    generation = job.get("generation")
    if (job.get("deleteTime") or job.get("reconciling") or not isinstance(job.get("etag"), str)
            or not job["etag"].strip() or not isinstance(generation, str) or not re.fullmatch(r"[1-9][0-9]*", generation)
            or generation != job.get("observedGeneration")
            or (job.get("terminalCondition") or {}).get("state") != "CONDITION_SUCCEEDED"):
        raise ValueError("Registration Job has not reconciled its current generation")
    spec = job.get("template") or {}
    task = spec.get("template") or {}
    counts = (spec.get("taskCount"), spec.get("parallelism"), task.get("maxRetries"))
    if (not all(type(n) is int for n in counts) or counts != (1, 1, 0) or task.get("timeout") != "3600s"
            or task.get("serviceAccount") != JOB_ACCOUNT or task.get("volumes")):
        raise ValueError("Registration Job runtime identity, task limits or volumes differ from the release")
    containers = task.get("containers")
    if not isinstance(containers, list) or len(containers) != 1 or not isinstance(containers[0], dict):
        raise ValueError("Registration Job requires a single worker")
    worker = containers[0]
    if (worker.get("image") != image or worker.get("command") != ["python"] or worker.get("args") != ["-m", MODULE]
            or worker.get("workingDir") not in (None, "", "/app") or worker.get("volumeMounts")):
        raise ValueError("Registration Job image or entrypoint differs from the candidate")
    env = worker.get("env")
    if (not isinstance(env, list) or len(env) != len(JOB_ENV)
            or not all({"name": key, "value": value} in env for key, value in JOB_ENV.items())):
        raise ValueError("Registration Job environment differs from the existing-originals configuration")
    return {"job": job["name"], "generation": generation, "image": image, "serviceAccount": JOB_ACCOUNT, "ready": True}
