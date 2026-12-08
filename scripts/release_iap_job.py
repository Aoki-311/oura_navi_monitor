"""Plan, deploy or verify the independent Monitor IAP Job. Never start an execution."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.iap_job_contract import (
    ENTRYPOINT, JOB_ACCOUNT, JOB_ENV, JOB_NAME, JOB_RESOURCE, PROJECT, PROJECT_NUMBER, REGION,
    validate_iap_job, validate_iap_job_image,
)
from scripts.credential_preflight import approved_credential_path

RUN = "https://run.googleapis.com/v2/"
METADATA_TOKEN = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def job_spec(image):
    validate_iap_job_image(image)
    return {
        "name": JOB_RESOURCE,
        "template": {
            "taskCount": 1,
            "parallelism": 1,
            "template": {
                "serviceAccount": JOB_ACCOUNT,
                "maxRetries": 1,
                "timeout": "600s",
                "containers": [{
                    "image": image, "command": ["python"], "args": ["-m", ENTRYPOINT],
                    "env": [{"name": key, "value": value} for key, value in JOB_ENV.items()],
                }],
            },
        },
    }


def access_token(opener, credential_file):
    if credential_file is not None:
        env = {**os.environ, "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE": str(approved_credential_path(credential_file)),
               "CLOUDSDK_CORE_DISABLE_PROMPTS": "1", "CLOUDSDK_CORE_DISABLE_FILE_LOGGING": "true"}
        exe = shutil.which("gcloud") or "gcloud" if os.name == "nt" else "gcloud"
        result = subprocess.run([exe, "auth", "print-access-token"], env=env, check=True,
                                capture_output=True, text=True)
        token = result.stdout.strip()
    else:
        req = Request(METADATA_TOKEN, headers={"Metadata-Flavor": "Google"})
        with opener.open(req, timeout=5) as response:
            if response.headers.get("Metadata-Flavor") != "Google":
                raise ValueError("Cloud Build runtime identity could not be verified")
            token = json.load(response).get("access_token")
    if not isinstance(token, str) or not token or any(c.isspace() for c in token):
        raise ValueError("missing runtime access token")
    return token


def cloud_request(credential_file, *, endpoint=RUN):
    if endpoint not in {RUN, "https://cloudtasks.googleapis.com/v2/", "https://cloudscheduler.googleapis.com/v1/",
                        "https://cloudbuild.googleapis.com/v1/"}:
        raise ValueError("Unexpected Monitor release API endpoint")
    opener = build_opener(NoRedirect())
    token = access_token(opener, credential_file)

    def request(method, path, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = Request(endpoint + path, data=data, method=method,
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        with opener.open(req, timeout=30) as response:
            return json.load(response)

    return request


def verified_job(job, image):
    validate_iap_job(job, expected_image=image)
    task = job["template"]["template"]
    return {"job": job["name"], "generation": job["generation"], "image": task["containers"][0]["image"],
            "serviceAccount": task["serviceAccount"], "ready": True}


def deploy(request, image):
    return reconcile_job(request, job_spec(image), image, verified_job)


def reconcile_job(request, spec, image, verify, *, before_change=None):
    """Configure one named Job with optimistic concurrency, without starting an execution."""
    resource = spec["name"]
    parent, job_name = resource.rsplit("/", 1)
    try:
        current = request("GET", resource)
    except HTTPError as exc:
        if exc.code != 404:
            raise
        if before_change:
            before_change(None)
        # Cloud Run takes the new Job's name only from the jobId query parameter.
        del spec["name"]
        operation = request("POST", parent + "?jobId=" + job_name, spec)
    else:
        if current.get("reconciling") or current.get("deleteTime"):
            raise ValueError(f"{job_name} is being updated or deleted; wait and read it again")
        try:
            return verify(current, image)
        except ValueError:
            pass
        etag = current.get("etag")
        if not isinstance(etag, str) or not etag:
            raise ValueError(f"existing {job_name} has no usable etag")
        if before_change:
            before_change(current)
        # Jobs.patch replaces the Job. Retain its admission policy and metadata;
        # execution tokens are requests to start work and must never be copied.
        for key in ("labels", "annotations", "launchStage"):
            if key in current:
                spec[key] = current[key]
        if "binaryAuthorization" in current:
            # A previous emergency bypass is not authorization for another deployment.
            spec["binaryAuthorization"] = {key: value for key, value in current["binaryAuthorization"].items()
                                           if key != "breakglassJustification"}
        spec["etag"] = etag
        operation = request("PATCH", resource, spec)

    wait_for_job_operation(request, operation, job_name)
    return verify(request("GET", resource), image)


class JobOperationError(ValueError):
    def __init__(self, job_name, code):
        self.code = code
        super().__init__(f"{job_name} deployment failed (operation code {code})")


def wait_for_job_operation(request, operation, job_name):
    deadline = time.monotonic() + 300
    while not operation.get("done"):
        path = operation.get("name", "")
        if not re.fullmatch(rf"projects/(?:{PROJECT}|{PROJECT_NUMBER})/locations/{REGION}/operations/[\w.-]+", path):
            raise ValueError("unexpected Cloud Run operation name")
        if time.monotonic() >= deadline:
            raise ValueError(f"{job_name} deployment is still pending; verify before retrying")
        time.sleep(2)
        operation = request("GET", path)
    if "error" in operation:
        raise JobOperationError(job_name, operation["error"].get("code", "unknown"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("plan", "verify", "deploy"), nargs="?", default="plan")
    parser.add_argument("--apply", action="store_true", help="apply the explicit deploy operation")
    parser.add_argument("--image", help="approved immutable Monitor image URI")
    auth = parser.add_mutually_exclusive_group()
    auth.add_argument("--credential-file", help="explicit local release credential")
    auth.add_argument("--cloud-build", action="store_true", help="use the attached Cloud Build identity")
    args = parser.parse_args(argv)
    if args.apply != (args.mode == "deploy"):
        parser.error("deploy requires --apply; plan and verify are read-only")
    if args.mode != "verify" and not args.image:
        parser.error("plan and deploy require --image")
    if args.mode != "plan" and not (args.credential_file or args.cloud_build):
        parser.error("choose --credential-file or --cloud-build for a cloud read or deploy")
    if args.image is not None:
        validate_iap_job_image(args.image)
    if args.mode == "plan":
        result = job_spec(args.image)
    else:
        request = cloud_request(args.credential_file)
        if args.mode == "deploy":
            result = deploy(request, args.image)
        else:
            result = verified_job(request("GET", JOB_RESOURCE), args.image)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, URLError, subprocess.CalledProcessError, TimeoutError) as exc:
        sys.exit(f"IAP Job release failed: {exc}")
