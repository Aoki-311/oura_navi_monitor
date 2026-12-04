"""Prepare and verify the candidate's RAG registration Job without running it."""
import argparse
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import URLError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.iap_job_contract import PROJECT, WEB_ACCOUNT
from app.material_registration_contract import (
    JOB_PERMISSIONS, PARENT, job_spec, same_resource, validate_image, verified_registration_job,
)
from scripts.release_iap_job import cloud_request, reconcile_job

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


def preserve_existing_worker(current):
    # A serving or previously approved revision may still own this name.
    # reconcile_job already returns an exact readback without entering here.
    if current is not None:
        raise ValueError("An existing registration Job has a different image or configuration; leaving it intact")


def check_permissions(request, receipt):
    access = request("POST", receipt["job"] + ":testIamPermissions", {"permissions": list(JOB_PERMISSIONS)})
    missing = set(JOB_PERMISSIONS) - set(access.get("permissions") or [])
    if missing:
        raise ValueError("Monitor web account lacks registration Job permissions: " + ", ".join(sorted(missing)))
    return {**receipt, "dispatchAccount": WEB_ACCOUNT, "permissions": sorted(JOB_PERMISSIONS)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("plan", "deploy", "verify"))
    parser.add_argument("--image", required=True)
    parser.add_argument("--cloud-build", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if args.apply != (args.mode == "deploy") or args.cloud_build != (args.mode != "plan"):
        parser.error("plan is offline; verify requires --cloud-build; deploy requires --apply and --cloud-build")
    validate_image(args.image)
    spec = job_spec(args.image)
    if args.mode == "plan":
        result = spec
    else:
        require_web_identity()
        request = cloud_request(None)
        if args.mode == "deploy":
            receipt = reconcile_job(request, spec, args.image, verified_registration_job,
                                    before_change=preserve_existing_worker)
        else:
            receipt = verified_registration_job(request("GET", spec["name"]), args.image)
        result = check_permissions(request, receipt)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, URLError, TimeoutError) as exc:
        sys.exit(f"Registration Job release failed: {exc}")
