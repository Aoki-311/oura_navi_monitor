"""Cloud Run v2 configuration shared by the Monitor release and IAP dispatcher."""
from __future__ import annotations

import re


PROJECT = "lcs-developer-483404"
PROJECT_NUMBER = "643644246736"
REGION = "us-central1"
WEB_SERVICE = "oura-navi-monitor"
WEB_ACCOUNT = f"lcs-agent@{PROJECT}.iam.gserviceaccount.com"
JOB_NAME = "oura-navi-monitor-iap"
JOB_ACCOUNT = f"oura-navi-monitor@{PROJECT}.iam.gserviceaccount.com"
JOB_RESOURCE = f"projects/{PROJECT}/locations/{REGION}/jobs/{JOB_NAME}"
ROSTER_DATABASE = "lcs-user-data"
ROSTER_COLLECTION = "monitor_users"
ENTRYPOINT = "app.jobs.iap_access"
JOB_ENV = {
    "MONITOR_PROJECT_ID": PROJECT,
    "MONITOR_FIRESTORE_DATABASE": ROSTER_DATABASE,
    "MONITOR_FIRESTORE_USER_COLLECTION": ROSTER_COLLECTION,
}
IMAGE_REPOSITORY = f"{REGION}-docker.pkg.dev/{PROJECT}/cloud-run-source-deploy/{WEB_SERVICE}"


def validate_iap_job_image(image: str) -> None:
    if not isinstance(image, str) or not re.fullmatch(re.escape(IMAGE_REPOSITORY) + r"@sha256:[0-9a-f]{64}", image):
        raise ValueError("IAP Job requires an immutable Monitor image digest")


def validate_iap_job(job: dict, *, expected_image: str | None = None) -> None:
    """Check the succeeded, current Job specification from jobs.get (v2)."""
    numeric_resource = f"projects/{PROJECT_NUMBER}/locations/{REGION}/jobs/{JOB_NAME}"
    if not isinstance(job, dict) or job.get("name") not in (JOB_RESOURCE, numeric_resource):
        raise ValueError("Unexpected IAP Job resource")
    condition = job.get("terminalCondition")
    generation = job.get("generation")
    if (job.get("reconciling", False) is not False or job.get("deleteTime")
            or not isinstance(condition, dict) or condition.get("state") != "CONDITION_SUCCEEDED"
            or not isinstance(generation, str) or not re.fullmatch(r"[1-9][0-9]*", generation)
            or job.get("observedGeneration") != generation):
        raise ValueError("The current IAP Job generation is not ready")
    if not isinstance(job.get("etag"), str) or not job["etag"].strip():
        raise ValueError("Missing IAP Job etag")
    template = job.get("template")
    task = template.get("template") if isinstance(template, dict) else None
    if not isinstance(task, dict) or task.get("serviceAccount") != JOB_ACCOUNT:
        raise ValueError("Unexpected IAP Job runtime service account")
    counts = (template.get("taskCount"), template.get("parallelism"), task.get("maxRetries"))
    if not all(type(count) is int and count == 1 for count in counts) or task.get("timeout") != "600s":
        raise ValueError("IAP Job task count, parallelism, retry count or timeout differs from its release configuration")
    containers = task.get("containers")
    if not isinstance(containers, list) or len(containers) != 1 or not isinstance(containers[0], dict):
        raise ValueError("IAP Job requires a single worker container")
    worker = containers[0]
    validate_iap_job_image(worker.get("image"))
    if expected_image is not None and worker["image"] != expected_image:
        raise ValueError("IAP Job digest does not match the approved image")
    if (worker.get("command") != ["python"] or worker.get("args") != ["-m", ENTRYPOINT]
            or worker.get("workingDir") not in (None, "", "/app") or worker.get("volumeMounts")):
        raise ValueError("Unexpected IAP Job entrypoint")
    env = worker.get("env")
    expected = [{"name": name, "value": value} for name, value in JOB_ENV.items()]
    if not isinstance(env, list) or len(env) != len(expected) or not all(item in env for item in expected):
        raise ValueError("IAP Job requires the production roster environment")
