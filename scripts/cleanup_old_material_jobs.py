#!/usr/bin/env python3
"""Safely identify and delete obsolete, unreferenced versioned Monitor material Cloud Run Jobs."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.iap_job_contract import PROJECT, REGION, WEB_SERVICE
from app.material_registration_contract import (
    IMAGE_ENV,
    MUTATION_JOB_ENV,
    PARENT,
    registration_job_name,
    validate_image,
    versioned_mutation_name,
)
from scripts.release_iap_job import NoRedirect, RUN, cloud_request

VERSIONED_MATERIAL_JOB_RE = re.compile(
    rf"^{re.escape(WEB_SERVICE)}-rag-(?:add|reg|mutate)-[0-9a-f]{{16}}$"
)


def _short_name(resource: str) -> str:
    return str(resource or "").rstrip("/").rsplit("/", 1)[-1]


def _parse_rfc3339(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def is_versioned_material_job(name: str) -> bool:
    return bool(VERSIONED_MATERIAL_JOB_RE.fullmatch(_short_name(name)))


def reachable_revisions(service: dict[str, Any]) -> set[str]:
    """Collect every revision referenced by traffic, trafficStatuses, tags, or latest pointers."""
    revs: set[str] = set()
    for field in ("latestReadyRevision", "latestCreatedRevision"):
        val = _short_name(service.get(field, ""))
        if val:
            revs.add(val)
    for key in ("traffic", "trafficStatuses"):
        for item in service.get(key) or []:
            if not isinstance(item, dict):
                continue
            rev = _short_name(item.get("revision", ""))
            percent = int(item.get("percent") or 0)
            tag = str(item.get("tag") or "").strip()
            if rev and (percent > 0 or tag):
                revs.add(rev)
    return revs


def referenced_jobs_from_revision(revision: dict[str, Any]) -> set[str]:
    """Extract every versioned material job name a Cloud Run v2 revision could invoke."""
    jobs: set[str] = set()
    containers = revision.get("containers") or []
    for container in containers:
        if not isinstance(container, dict):
            continue
        env_map: dict[str, str] = {}
        for entry in container.get("env") or []:
            if isinstance(entry, dict) and isinstance(entry.get("name"), str) and isinstance(entry.get("value"), str):
                env_map[entry["name"]] = entry["value"]
        mut = _short_name(env_map.get(MUTATION_JOB_ENV, ""))
        if mut:
            jobs.add(mut)
        for img_candidate in (env_map.get(IMAGE_ENV, ""), str(container.get("image") or "")):
            if not img_candidate:
                continue
            try:
                validate_image(img_candidate)
            except ValueError:
                continue
            jobs.add(registration_job_name(img_candidate, upload_enabled=True))
            jobs.add(registration_job_name(img_candidate, upload_enabled=False))
            jobs.add(versioned_mutation_name(img_candidate))
    return jobs


def execution_is_active(execution: dict[str, Any]) -> bool:
    """Return True if a Cloud Run Job execution has not reached a terminal state."""
    if execution.get("reconciling") is True:
        return True
    if int(execution.get("runningCount") or 0) > 0:
        return True
    if execution.get("completionTime"):
        return False
    for cond in execution.get("conditions") or []:
        if isinstance(cond, dict) and cond.get("type") == "Completed":
            return cond.get("state") not in {"CONDITION_SUCCEEDED", "CONDITION_FAILED"}
    return True


def _list_paginated(request: Callable[..., Any], path: str, field: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    token = ""
    while True:
        sep = "&" if "?" in path else "?"
        url = f"{path}{sep}pageToken={token}" if token else path
        page = request("GET", url)
        items.extend(page.get(field) or [])
        token = str(page.get("nextPageToken") or "")
        if not token:
            break
    return items


def plan_cleanup(
    request: Callable[..., Any],
    *,
    extra_keep: set[str] | None = None,
    min_age_minutes: int = 0,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Inspect live service revisions, versioned material jobs, and executions to compute safe deletions."""
    now_utc = now or datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(minutes=max(0, int(min_age_minutes)))

    service = request("GET", f"{PARENT}/services/{WEB_SERVICE}")
    revs = sorted(reachable_revisions(service))
    protected_jobs: set[str] = {_short_name(j) for j in (extra_keep or set()) if _short_name(j)}
    for rev in revs:
        rev_obj = request("GET", f"{PARENT}/services/{WEB_SERVICE}/revisions/{rev}")
        protected_jobs.update(referenced_jobs_from_revision(rev_obj))

    all_jobs = _list_paginated(request, f"{PARENT}/jobs", "jobs")
    versioned_jobs = [job for job in all_jobs if is_versioned_material_job(job.get("name", ""))]

    to_delete: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []

    for job in sorted(versioned_jobs, key=lambda j: _short_name(j.get("name", ""))):
        name = _short_name(job.get("name", ""))
        created = _parse_rfc3339(job.get("createTime") or job.get("updateTime"))
        if name in protected_jobs:
            kept.append({"job": name, "reason": "referenced_by_active_or_tagged_revision"})
            continue
        if job.get("reconciling") is True or job.get("deleteTime"):
            kept.append({"job": name, "reason": "reconciling_or_deleting"})
            continue
        if min_age_minutes > 0 and (created is None or created > cutoff):
            kept.append({"job": name, "reason": "within_min_age_window"})
            continue
        executions = _list_paginated(request, f"{PARENT}/jobs/{name}/executions", "executions")
        if any(execution_is_active(ex) for ex in executions):
            kept.append({"job": name, "reason": "active_execution_running"})
            continue
        to_delete.append({
            "job": name,
            "resource": f"{PARENT}/jobs/{name}",
            "createTime": job.get("createTime", ""),
            "executionCount": len(executions),
        })

    return {
        "project": PROJECT,
        "region": REGION,
        "service": WEB_SERVICE,
        "reachableRevisions": revs,
        "protectedJobs": sorted(protected_jobs),
        "kept": kept,
        "delete": to_delete,
    }


def execute_cleanup(
    request: Callable[..., Any],
    plan: dict[str, Any],
) -> dict[str, Any]:
    deleted: list[str] = []
    failed: list[dict[str, str]] = []
    for entry in plan["delete"]:
        name = entry["job"]
        try:
            request("DELETE", entry["resource"])
            deleted.append(name)
        except (HTTPError, URLError, ValueError, TimeoutError) as exc:
            failed.append({"job": name, "error": str(exc)})
    return {**plan, "applied": True, "deleted": deleted, "failed": failed}


def _service_account_request(credential_file: Path) -> Callable[..., Any]:
    from google.auth.transport.requests import Request as GoogleAuthRequest
    from google.oauth2 import service_account

    creds = service_account.Credentials.from_service_account_file(
        str(credential_file),
        scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )
    creds.refresh(GoogleAuthRequest())
    token = creds.token
    opener = build_opener(NoRedirect())

    def request(method: str, path: str, payload: Any = None) -> Any:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = Request(
            RUN + path,
            data=data,
            method=method,
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        )
        with opener.open(req, timeout=30) as response:
            body = response.read().decode("utf-8")
            return json.loads(body) if body.strip() else {}

    return request


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Delete orphaned versioned material Jobs (dry-run by default).")
    parser.add_argument("--cloud-build", action="store_true", help="Authenticate with Cloud Build metadata token.")
    parser.add_argument("--credential-file", type=Path, help="Service account JSON key path for local execution.")
    parser.add_argument("--keep", action="append", default=[], help="Additional job name to protect.")
    parser.add_argument("--min-age-minutes", type=int, default=0, help="Skip jobs newer than this many minutes.")
    parser.add_argument("--best-effort", action="store_true", help="Log warnings and exit 0 on API errors (for CI hooks).")
    args = parser.parse_args(argv)

    if bool(args.cloud_build) == bool(args.credential_file):
        parser.error("specify exactly one of --cloud-build or --credential-file")

    try:
        request = cloud_request(None) if args.cloud_build else _service_account_request(args.credential_file)
        plan = plan_cleanup(
            request,
            extra_keep=set(args.keep or []),
            min_age_minutes=args.min_age_minutes,
        )
        result = execute_cleanup(request, plan) if args.apply else {**plan, "applied": False}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.apply and result.get("failed") and not args.best_effort:
            return 1
        return 0
    except Exception as exc:
        if args.best_effort:
            print(f"Warning: material Job cleanup skipped ({type(exc).__name__}: {exc})", file=sys.stderr)
            return 0
        print(f"Material Job cleanup failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
