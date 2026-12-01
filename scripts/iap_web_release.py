"""Read the reviewed Monitor Web IAP setting and check its independent worker."""
import argparse
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.iap_job_contract import (JOB_ENV, JOB_RESOURCE, PROJECT, PROJECT_NUMBER, REGION,
                                  WEB_ACCOUNT, WEB_SERVICE, validate_iap_job_image)
from scripts.release_iap_job import cloud_request, verified_job
from scripts.release_iap_warm import MODE, PIN, SCHEDULER, TASKS, check_warm, env_pin

CONFIG = ROOT / "deploy/iap-roster-sync.json"
FLAG = "MONITOR_IAP_ROSTER_SYNC_ENABLED"
IMAGE = "MONITOR_IAP_JOB_IMAGE"
ROSTER_SOURCE = {**JOB_ENV, "MONITOR_SOURCE_SERVICE": "lcs-rag-app", "MONITOR_ALLOW_UNVERIFIED_LOCAL": "false"}


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field in Monitor IAP roster configuration")
    return result


def release_config(path=None):
    config = json.loads((path or CONFIG).read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
    if (not isinstance(config, dict) or not {"enabled", "jobImage"} <= set(config)
            or set(config) - {"enabled", "jobImage", "dispatchMode", "workerImage"}
            or type(config["enabled"]) is not bool):
        raise ValueError("Monitor IAP roster configuration requires enabled and jobImage")
    mode = config.get("dispatchMode", "job")
    if mode not in ("job", "tasks") or (mode == "tasks" and not config["enabled"]):
        raise ValueError("Unexpected IAP dispatch mode")
    if "workerImage" in config:
        if mode != "tasks":
            raise ValueError("An explicit worker image requires task dispatch")
        validate_iap_job_image(config["workerImage"])
    return config


def web_iap_environment(path=None, *, worker_image=None, bootstrap_image=None):
    config = release_config(path)
    if config.get("dispatchMode") == "tasks":
        validate_iap_job_image(config["jobImage"])
        if config.get("workerImage") and worker_image and worker_image != config["workerImage"]:
            raise ValueError("Runtime worker digest conflicts with the reviewed release pin")
        pin = worker_image or config.get("workerImage") or bootstrap_image
        validate_iap_job_image(pin)
        return {FLAG: "true", IMAGE: config["jobImage"], MODE: "tasks", PIN: pin}
    if worker_image:
        raise ValueError("A warm worker image requires task dispatch")
    if config["enabled"]:
        validate_iap_job_image(config["jobImage"])
        return {FLAG: "true", IMAGE: config["jobImage"]}
    if config["jobImage"] is not None:
        raise ValueError("a disabled IAP roster release must have a null jobImage")
    return {FLAG: "false"}


def verify_source_template(source, environment):
    # The deployment template uses JSON-quoted values for flat Cloud Run env keys.
    entries = [{"name": key, "value": value} for key, value in environment.items()]
    for line in source.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, separator, value = line.partition(":")
        name = name.strip()
        if name.strip("\"'").upper() in {FLAG, IMAGE, MODE, PIN}:
            raise ValueError("duplicate Web release configuration for the IAP roster")
        if IMAGE not in environment:
            continue
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name):
            raise ValueError("IAP roster sync requires the flat Web environment template")
        if name.upper() in ROSTER_SOURCE or name.upper() == "FIRESTORE_EMULATOR_HOST":
            entries.append({"name": name, "value": json.loads(value)})
    if IMAGE in environment:
        verify_web_readback(entries, environment)


def verify_web_readback(entries, environment):
    expected = {name: environment.get(name) for name in (FLAG, IMAGE, MODE, PIN)}
    if IMAGE in environment:
        expected.update(ROSTER_SOURCE, FIRESTORE_EMULATOR_HOST=None)
    for key, value in expected.items():
        found = [row for row in entries if row.get("name", "").upper() == key]
        wanted = [{"name": key, "value": value}] if value is not None else []
        if found != wanted:
            raise ValueError(f"Web runtime {key} differs from the reviewed IAP roster configuration")


def require_web_target(project, project_number, region, service, service_account):
    if (project, str(project_number), region, service, service_account) != (
            PROJECT, str(PROJECT_NUMBER), REGION, WEB_SERVICE, WEB_ACCOUNT):
        raise ValueError("IAP roster sync requires the production Monitor Web target and runtime identity")


def environment_for_revision(revision):
    pin = env_pin(revision["spec"]["containers"][0].get("env", []))
    return web_iap_environment(worker_image=pin) if pin else web_iap_environment()


def check_worker(environment, *, project, project_number, region, service, service_account,
                 credential_file=None):
    if IMAGE not in environment:
        return
    require_web_target(project, project_number, region, service, service_account)
    request = cloud_request(credential_file)
    verified_job(request("GET", JOB_RESOURCE), environment[IMAGE])
    if environment.get(MODE) == "tasks":
        check_warm(request, cloud_request(credential_file, endpoint=TASKS),
                   cloud_request(credential_file, endpoint=SCHEDULER), environment[PIN])


def check_migration_reader(revision, *, project, region, service, service_account, credential_file):
    # The original migration can still select a revision that predates the switch.
    env = revision["spec"]["containers"][0].get("env", [])
    expected = environment_for_revision(revision)
    if IMAGE not in expected and not any(row.get("name", "").upper() in {FLAG, IMAGE, MODE, PIN} for row in env):
        return
    verify_web_readback(env, expected)
    if IMAGE in expected and revision["spec"].get("serviceAccountName") != service_account:
        raise ValueError("IAP roster reader has an unexpected runtime service account")
    check_worker(expected, project=project, project_number=revision.get("metadata", {}).get("namespace"),
                 region=region, service=service, service_account=service_account,
                 credential_file=credential_file)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--project-number")
    target.add_argument("--migration-revision-stdin", action="store_true")
    parser.add_argument("--region", required=True)
    parser.add_argument("--service", required=True)
    parser.add_argument("--service-account", required=True)
    parser.add_argument("--worker-image")
    identity = parser.add_mutually_exclusive_group(required=True)
    identity.add_argument("--credential-file")
    identity.add_argument("--cloud-build", action="store_true", help="use the attached Cloud Build identity")
    options = vars(parser.parse_args())
    options.pop("cloud_build")
    pin = options.pop("worker_image")
    if options.pop("migration_revision_stdin"):
        if not options["credential_file"]:
            parser.error("operator promotion requires its explicit credential file")
        options.pop("project_number")
        check_migration_reader(json.load(sys.stdin), **options)
    else:
        check_worker(web_iap_environment(worker_image=pin), **options)
