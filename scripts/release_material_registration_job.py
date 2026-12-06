"""Prepare and verify the candidate's RAG registration Job without running it."""
import argparse
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.iap_job_contract import PROJECT, WEB_ACCOUNT
from app.material_registration_contract import (
    JOB_PERMISSIONS, PARENT, job_spec, same_resource, validate_image, verified_registration_job,
)
from scripts.release_iap_job import JobOperationError, cloud_request, wait_for_job_operation


def require_web_identity():
    # BUILD_ID is assigned by Cloud Build. Read the actual Build as well as
    # checking its substitution so a supplied email alone cannot pass this gate.
    build_id = os.environ.get("REGISTRATION_BUILD_ID", "")
    if (os.environ.get("REGISTRATION_BUILD_ACCOUNT") != WEB_ACCOUNT
            or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", build_id)):
        raise ValueError("Cloud Build ID and account must match the Monitor candidate build")
    request = cloud_request(None, endpoint="https://cloudbuild.googleapis.com/v1/")
    build = request("GET", f"{PARENT}/builds/{build_id}")
    if (build.get("id") != build_id or build.get("projectId") != PROJECT
            or not same_resource(build.get("serviceAccount"), f"projects/{PROJECT}/serviceAccounts/{WEB_ACCOUNT}")):
        raise ValueError("Current build does not use the Monitor web account for permission verification")


def candidate_worker(request, spec):
    """Read the exact Job or create it once. A concurrent creator owns its configuration."""
    resource = spec["name"]
    parent, name = resource.rsplit("/", 1)
    existing = True
    try:
        current = request("GET", resource)
    except HTTPError as exc:
        if exc.code != 404:
            raise
        payload = {key: value for key, value in spec.items() if key != "name"}
        try:
            operation = request("POST", parent + "?jobId=" + name, payload)
            wait_for_job_operation(request, operation, name)
            existing = False
        except HTTPError as conflict:
            if conflict.code != 409:
                raise
        except JobOperationError as conflict:
            if conflict.code != 6:  # google.rpc.Code.ALREADY_EXISTS
                raise
        current = request("GET", resource)
    if not isinstance(current, dict) or not same_resource(current.get("name"), resource):
        raise ValueError(f"Unexpected material Job in readback of {resource}")
    return current, existing


def verify_candidate_worker(job, verify):
    try:
        return verify(job)
    except ValueError as exc:
        raise ValueError(f"{exc}; leaving it intact") from exc


def check_permissions(request, receipt):
    access = request("POST", receipt["job"] + ":testIamPermissions", {"permissions": list(JOB_PERMISSIONS)})
    missing = set(JOB_PERMISSIONS) - set(access.get("permissions") or [])
    if missing:
        raise ValueError(f"Monitor web account lacks permissions on {receipt['job']}: " + ", ".join(sorted(missing)))
    return {**receipt, "dispatchAccount": WEB_ACCOUNT, "permissions": sorted(JOB_PERMISSIONS)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("plan", "deploy", "verify"))
    parser.add_argument("--image", required=True)
    parser.add_argument("--registration-mode", choices=("upload-and-register", "existing-only"),
                        default="upload-and-register")
    parser.add_argument("--cloud-build", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if args.apply != (args.mode == "deploy") or args.cloud_build != (args.mode != "plan"):
        parser.error("plan is offline; verify requires --cloud-build; deploy requires --apply and --cloud-build")
    validate_image(args.image)
    upload_enabled = args.registration_mode == "upload-and-register"
    spec = job_spec(args.image, upload_enabled=upload_enabled)
    if args.mode == "plan":
        result = spec
    else:
        require_web_identity()
        request = cloud_request(None)
        if args.mode == "deploy":
            job, _ = candidate_worker(request, spec)
        else:
            job = request("GET", spec["name"])
        receipt = verify_candidate_worker(
            job, lambda current: verified_registration_job(current, args.image, upload_enabled=upload_enabled)
        )
        result = check_permissions(request, receipt)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, URLError, TimeoutError) as exc:
        sys.exit(f"Registration Job release failed: {exc}")
