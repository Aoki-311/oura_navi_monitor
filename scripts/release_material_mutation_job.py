"""Prepare the candidate's dedicated mutation worker and verify it without running it."""
import argparse
import json
from pathlib import Path
import sys
from urllib.error import URLError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.material_registration_contract import (
    MUTATION_JOB_NAME, mutation_job_spec, validate_image, verified_mutation_job, versioned_mutation_name,
)
from scripts.release_iap_job import cloud_request
from scripts.release_material_registration_job import (candidate_worker, check_permissions, require_web_identity,
                                                      verify_candidate_worker)


def deploy_worker(request, image):
    name = MUTATION_JOB_NAME
    job, existing = candidate_worker(request, mutation_job_spec(image, name))
    if existing:
        # Other revisions may still dispatch to the fixed name, even when an
        # operator has changed its settings without changing its image.
        try:
            receipt = verified_mutation_job(job, image, name)
        except ValueError:
            name = versioned_mutation_name(image)
            job, _ = candidate_worker(request, mutation_job_spec(image, name))
        else:
            return name, receipt
    receipt = verify_candidate_worker(job, lambda current: verified_mutation_job(current, image, name))
    return name, receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("plan", "deploy", "verify"))
    parser.add_argument("--image", required=True)
    parser.add_argument("--job-name")
    parser.add_argument("--pin-output", type=Path)
    parser.add_argument("--cloud-build", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if args.apply != (args.mode == "deploy") or args.cloud_build != (args.mode != "plan"):
        parser.error("plan runs locally; verify requires --cloud-build; deploy requires --apply and --cloud-build")
    if (args.mode == "deploy" and args.job_name) or (args.mode == "verify" and not args.job_name):
        parser.error("deploy chooses a new or matching worker; verify requires the candidate's pinned --job-name")
    if args.pin_output and args.mode != "deploy":
        parser.error("--pin-output is written only after a successful deployment readback")
    validate_image(args.image)
    if args.mode == "plan":
        result = mutation_job_spec(args.image, args.job_name or MUTATION_JOB_NAME)
    else:
        require_web_identity()
        request = cloud_request(None)
        if args.mode == "deploy":
            name, receipt = deploy_worker(request, args.image)
        else:
            name = args.job_name
            spec = mutation_job_spec(args.image, name)
            receipt = verified_mutation_job(request("GET", spec["name"]), args.image, name)
        result = check_permissions(request, receipt)
        if args.pin_output:
            args.pin_output.write_text(name + "\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, URLError, TimeoutError) as exc:
        sys.exit(f"Material mutation Job release failed: {exc}")
