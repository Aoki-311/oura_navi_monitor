#!/usr/bin/env python3
"""Plan or create the independent history trigger for the released Monitor refresh image."""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from app.refresh_policy import REFRESH_POLICY
from scripts.credential_preflight import approved_credential_path
from scripts.render_runtime_env import news_usage_environment
from scripts.validate_refresh_job import _container, validate_refresh_execution, validate_refresh_job

PROJECT = "lcs-developer-483404"
REGION = "us-central1"
NAME = "oura-navi-monitor-history-replay"
URI = f"https://run.googleapis.com/v2/projects/{PROJECT}/locations/{REGION}/jobs/{REFRESH_POLICY.job_name}:run"
CRON = "20,35,50 * * * *"
BODY = {"overrides": {"containerOverrides": [{"args": ["-m", "app.jobs.history_replay", "--apply"]}],
                      "taskCount": 1, "timeout": "600s"}}


def validate_trigger(row, invoker):
    target = row.get("httpTarget") or {}
    try:
        body = json.loads(base64.b64decode(target.get("body", ""), validate=True))
    except (TypeError, ValueError):
        body = None
    if (str(row.get("name", "")).rsplit("/", 1)[-1] != NAME or row.get("schedule") != CRON
            or row.get("timeZone") != REFRESH_POLICY.timezone or row.get("attemptDeadline") != "60s"
            or int((row.get("retryConfig") or {}).get("retryCount", 0)) != 0
            or target.get("httpMethod") != "POST" or target.get("uri") != URI or body != BODY
            or (target.get("oauthToken") or {}).get("serviceAccountEmail") != invoker):
        raise ValueError("history Scheduler identity, command, timing or target differs from release contract")


def validate_released_worker(job, execution, image, writer):
    validate_refresh_job(job, expected_image=image, expected_service_account=writer, project_id=PROJECT,
                         dataset_id="oura_navi_monitor", location="US", source_service="lcs-rag-app",
                         timeout_minutes=REFRESH_POLICY.job_timeout_minutes, expected_news_environment=news_usage_environment())
    validate_refresh_execution(execution, expected_image=image, expected_service_account=writer)
    container = _container(execution)
    if container.get("command") != ["python"] or container.get("args") != ["-m", "app.jobs.history_replay", "--probe"]:
        raise ValueError("first activation requires a successful read-only worker probe of this exact image")
    if sorted(container.get("env", []), key=lambda row: row["name"]) != sorted(
            _container(job).get("env", []), key=lambda row: row["name"]):
        raise ValueError("read-only probe environment differs from the hourly Job")


def verify_invoker(credential, invoker):
    """Check the actual Scheduler identity's effective grants on this single Job."""
    from google.auth import impersonated_credentials
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account

    scopes = ["https://www.googleapis.com/auth/cloud-platform"]
    caller = service_account.Credentials.from_service_account_file(credential, scopes=scopes)
    principal = impersonated_credentials.Credentials(caller, invoker, scopes, lifetime=300)
    required = {"run.jobs.run", "run.jobs.runWithOverrides"}
    with AuthorizedSession(principal) as http:
        response = http.post(URI.removesuffix(":run") + ":testIamPermissions",
                             json={"permissions": sorted(required)}, timeout=30)
        response.raise_for_status()
        missing = required - set(response.json().get("permissions", []))
    if missing:
        raise ValueError(f"{invoker} lacks {', '.join(sorted(missing))} on {REFRESH_POLICY.job_name}")


def activation_status(inventory, invoker):
    rows = {row["name"].rsplit("/", 1)[-1]: row for row in inventory}
    hourly = rows.get(REFRESH_POLICY.scheduler_name, {})
    if (hourly.get("state") != "ENABLED" or hourly.get("schedule") != REFRESH_POLICY.scheduler_cron
            or ((hourly.get("httpTarget") or {}).get("oauthToken") or {}).get("serviceAccountEmail") != invoker):
        raise ValueError("history activation requires the running hourly Scheduler and its invoker")
    history = rows.get(NAME)
    if history is None:
        return "missing"
    validate_trigger(history, invoker)
    if history.get("state") != "ENABLED":
        raise ValueError(f"history Scheduler is {history.get('state')}; verify or end its pause before activation")
    return "enabled"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scheduler-account", required=True)
    parser.add_argument("--credential-file")
    parser.add_argument("--image", help="immutable digest of the released Monitor image")
    parser.add_argument("--writer-account", help="approved production refresh identity")
    parser.add_argument("--probe-execution", help="successful read-only probe of the released worker")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="verify released worker, effective invoker IAM and trigger without writes")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(rf"[^@\s]+@{re.escape(PROJECT)}\.iam\.gserviceaccount\.com", args.scheduler_account):
        parser.error("expected a scheduler invoker in the Monitor project")
    cmd = ["gcloud", f"--project={PROJECT}", "scheduler", "jobs"]
    create = [*cmd, "create", "http", NAME, f"--location={REGION}", f"--schedule={CRON}",
              f"--time-zone={REFRESH_POLICY.timezone}", f"--uri={URI}", "--http-method=POST",
              f"--oauth-service-account-email={args.scheduler_account}", "--headers=Content-Type=application/json",
              "--message-body=" + json.dumps(BODY, separators=(",", ":")), "--attempt-deadline=60s",
              "--max-retry-attempts=0", "--format=json"]
    if not (args.apply or args.check):
        print(json.dumps({"mode": "plan", "afterRelease": True, "probe": [
            "gcloud", f"--project={PROJECT}", "run", "jobs", "execute", REFRESH_POLICY.job_name,
            f"--region={REGION}", "--args=-m,app.jobs.history_replay,--probe", "--wait"], "command": create}))
        return 0
    if not args.image or not re.fullmatch(rf"{REGION}-docker\.pkg\.dev/{PROJECT}/[^/@]+/[^/@]+@sha256:[0-9a-f]{{64}}", args.image):
        parser.error("live checks require the immutable released --image")
    if not args.writer_account or args.writer_account == args.scheduler_account:
        parser.error("live checks require the production --writer-account")
    if not re.fullmatch(re.escape(REFRESH_POLICY.job_name) + r"-[a-z0-9-]+", args.probe_execution or ""):
        parser.error("live checks require a read-only --probe-execution of the production refresh Job")
    cred = str(approved_credential_path(args.credential_file))
    env = dict(os.environ, CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE=cred, GOOGLE_APPLICATION_CREDENTIALS=cred)
    def run(command):
        return json.loads(subprocess.check_output(command, env=env, timeout=60))
    jobs = ["gcloud", f"--project={PROJECT}", "run", "jobs"]
    live_job = run([*jobs, "describe", REFRESH_POLICY.job_name, f"--region={REGION}", "--format=json"])
    executed_probe = run([*jobs, "executions", "describe", args.probe_execution, f"--region={REGION}", "--format=json"])
    validate_released_worker(live_job, executed_probe, args.image, args.writer_account)
    inventory = run([*cmd, "list", f"--location={REGION}", "--format=json"])
    verify_invoker(cred, args.scheduler_account)
    before = activation_status(inventory, args.scheduler_account)
    if args.check:
        print(json.dumps({"scheduler": NAME, "state": before, "mode": "check", "readyToCreate": before == "missing"}))
        return 0
    if before == "missing":
        run(create)
    if activation_status(run([*cmd, "list", f"--location={REGION}", "--format=json"]), args.scheduler_account) != "enabled":
        raise ValueError("history Scheduler is absent after activation")
    print(json.dumps({"scheduler": NAME, "state": "ENABLED", "created": before == "missing"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
