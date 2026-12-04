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

from app.iap_job_contract import PROJECT, WEB_ACCOUNT, WEB_SERVICE
from app.material_registration_contract import (
    JOB_PERMISSIONS, JOB_RESOURCE, PARENT, job_spec, same_resource, validate_image, verified_registration_job,
)
from scripts.release_iap_job import cloud_request, reconcile_job

SERVICE_RESOURCE = f"{PARENT}/services/{WEB_SERVICE}"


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


def guard_serving_readers(request, current):
    if current is not None and not same_resource(current.get("name"), JOB_RESOURCE):
        raise ValueError("Unexpected Job returned before candidate deployment")
    # This Job has one live configuration. Moving it must not disable a
    # registration-enabled web revision which is still serving regular traffic.
    service = request("GET", SERVICE_RESOURCE)
    traffic = service.get("trafficStatuses") or []
    if (not same_resource(service.get("name"), SERVICE_RESOURCE) or service.get("reconciling")
            or service.get("deleteTime") or (service.get("terminalCondition") or {}).get("state") != "CONDITION_SUCCEEDED"
            or any(type(row.get("percent", 0)) is not int or not 0 <= row.get("percent", 0) <= 100 for row in traffic)
            or sum(row.get("percent", 0) for row in traffic) != 100):
        raise ValueError("Could not verify the serving Monitor revision before changing the registration Job")
    for row in traffic:
        if not row.get("percent"):
            continue
        revision = row.get("revision", "")
        suffix = revision.rsplit("/", 1)[-1]
        path = f"{SERVICE_RESOURCE}/revisions/{suffix}"
        if (not re.fullmatch(re.escape(WEB_SERVICE) + r"-[a-z0-9-]+", suffix)
                or ("/" in revision and not same_resource(revision, path))):
            raise ValueError("Unexpected serving revision before changing the registration Job")
        reader = request("GET", path)
        containers = reader.get("containers") or []
        if not same_resource(reader.get("name"), path) or len(containers) != 1:
            raise ValueError("Could not identify the live Monitor reader")
        flags = [e.get("value") for e in containers[0].get("env", [])
                 if str(e.get("name", "")).upper() == "MATERIAL_REGISTRATION_ENABLED"]
        if flags not in ([], ["false"]):
            raise ValueError("Serving Monitor already uses the registration Job; preserve its worker before changing the candidate")


def check_permissions(request, receipt):
    access = request("POST", JOB_RESOURCE + ":testIamPermissions", {"permissions": list(JOB_PERMISSIONS)})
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
    if args.mode == "plan":
        result = job_spec(args.image)
    else:
        require_web_identity()
        request = cloud_request(None)
        if args.mode == "deploy":
            receipt = reconcile_job(request, job_spec(args.image), args.image, verified_registration_job,
                                    before_change=lambda current: guard_serving_readers(request, current))
        else:
            receipt = verified_registration_job(request("GET", JOB_RESOURCE), args.image)
        result = check_permissions(request, receipt)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, URLError, TimeoutError) as exc:
        sys.exit(f"Registration Job release failed: {exc}")
