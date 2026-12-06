"""Cloud Run readback before recording a new document command."""
import os
import re

import google.auth
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
import requests

from app.domain.rag_versions import VersionConflict
from app.iap_job_contract import REGION
from app.material_registration_contract import material_web_revision, resolved_monitor_image

PROJECT = "lcs-developer-483404"
PROJECT_NUMBER = "643644246736"
LOCATION = f"projects/{PROJECT}/locations/us-central1"
SERVICE = "oura-navi-monitor"
JOB = f"{LOCATION}/jobs/{SERVICE}-rag-versions"
WORKER_ACCOUNT = f"{SERVICE}@{PROJECT}.iam.gserviceaccount.com"
IMAGE = rf"us-central1-docker\.pkg\.dev/{PROJECT}/cloud-run-source-deploy/{SERVICE}@sha256:[0-9a-f]{{64}}"
RUN = "https://run.googleapis.com/v2/"
REVISIONS = f"https://{REGION}-run.googleapis.com/apis/serving.knative.dev/v1/namespaces/{PROJECT_NUMBER}/revisions"
WAIT_FOR_JOB = "資料管理 Job の準備を確認できません。準備完了後に再試行してください。"


class JobAccessDenied(VersionConflict):
    """The configured runtime lacks permissions on the bound Job."""


def same_resource(actual, expected):
    return actual in (expected, expected.replace(f"projects/{PROJECT}/", f"projects/{PROJECT_NUMBER}/", 1))


def web_revision_contract(http, name):
    """Read this exact Monitor revision, including the image Cloud Run resolved from its tag."""
    if not isinstance(name, str) or not re.fullmatch(re.escape(SERVICE) + r"-[a-z0-9-]+", name):
        raise ValueError("Unexpected Monitor revision")
    reply = http.get(f"{REVISIONS}/{name}", params={
        "fields": "metadata(name,namespace,labels),spec(serviceAccountName,volumes,containers(image,command,args,workingDir,volumeMounts,env)),status(imageDigest)"
    }, timeout=5)
    reply.raise_for_status()
    rev = reply.json()
    meta, spec = rev["metadata"], rev["spec"]
    labels = meta["labels"]
    if (meta.get("name") != name or meta.get("namespace") != PROJECT_NUMBER
            or labels.get("cloud.googleapis.com/location") != REGION or labels.get("serving.knative.dev/service") != SERVICE):
        raise ValueError("Unexpected revision identity")
    container, image, paused = material_web_revision(spec, rev["status"])
    return image, container.get("env", []), paused


def web_revision_binding(http, name):
    image, env, _ = web_revision_contract(http, name)
    return image, env


def verified_job(http, revision, *, resource, module, permissions):
    """Check the bound generation and the immutable image used by this web revision."""
    job_response = http.get(RUN + resource, timeout=6)
    if job_response.status_code == 404:
        raise VersionConflict(WAIT_FOR_JOB)
    job_response.raise_for_status()
    job = job_response.json()
    generation = job.get("generation")
    task = job.get("template", {}).get("template", {})
    containers = task.get("containers") or []
    if (not same_resource(job.get("name"), resource) or job.get("deleteTime") or job.get("reconciling")
            or not generation or job.get("observedGeneration") != generation
            or (job.get("terminalCondition") or {}).get("state") != "CONDITION_SUCCEEDED"
            or task.get("serviceAccount") != WORKER_ACCOUNT or len(containers) != 1):
        raise VersionConflict(WAIT_FOR_JOB)
    worker = containers[0]
    image = worker.get("image", "")
    if (not re.fullmatch(IMAGE, image) or worker.get("command") != ["python"]
            or worker.get("args") != ["-m", module]):
        raise VersionConflict(WAIT_FOR_JOB)
    web_resource = f"{LOCATION}/services/{SERVICE}/revisions/{revision}"
    web_response = http.get(RUN + web_resource, params={"fields": "name,containers(image)"}, timeout=6)
    web_response.raise_for_status()
    web = web_response.json()
    mismatch = "資料管理 Job とこの画面の版が一致しません。切替後に再読込してください。"
    containers = web.get("containers") or []
    if (not same_resource(web.get("name"), web_resource) or not isinstance(containers, list)
            or len(containers) != 1 or not isinstance(containers[0], dict)):
        raise VersionConflict(mismatch)
    declared = containers[0].get("image")
    if declared != image:
        try:
            # Reject another repository or a conflicting pin before resolving any tag.
            resolved_monitor_image(declared, image)
            web_image, _ = web_revision_binding(http, revision)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise VersionConflict(mismatch) from exc
        if web_image != image:
            raise VersionConflict(mismatch)
    permission = http.post(RUN + resource + ":testIamPermissions", json={"permissions": permissions}, timeout=6)
    permission.raise_for_status()
    if not set(permissions).issubset(permission.json().get("permissions", [])):
        raise JobAccessDenied("処理を開始する権限がありません。管理者に起動権限をご確認ください。")

    return job


def verify_worker(http, revision):
    verified_job(http, revision, resource=JOB, module="app.jobs.rag_versions", permissions=["run.jobs.run"])


def require_worker_ready():
    revision = os.environ.get("K_REVISION", "")
    if os.environ.get("K_SERVICE") != SERVICE or not re.fullmatch(r"oura-navi-monitor-[a-z0-9-]+", revision):
        raise VersionConflict(WAIT_FOR_JOB)
    try:
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        with AuthorizedSession(credentials) as http:
            verify_worker(http, revision)
    except (requests.RequestException, GoogleAuthError) as exc:
        # This check precedes the durable queue write. A rejected request can
        # safely be retried with the same key once the job is ready.
        raise VersionConflict(WAIT_FOR_JOB) from exc
