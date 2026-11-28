#!/usr/bin/env python3
"""Verify scheduled refresh executions, their Cloud Run lineage and their publications."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from scripts.validate_refresh_job import validate_refresh_execution
except ModuleNotFoundError:
    from validate_refresh_job import validate_refresh_execution


def _load(path: str) -> list[dict[str, Any]]:
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ValueError(f"{path} must contain a JSON object list")
    return value


def _short_name(value: Any) -> str:
    return str(value or "").strip().rsplit("/", 1)[-1]


def _execution_creator(execution: dict[str, Any]) -> str:
    metadata = execution.get("metadata") or {}
    annotations = metadata.get("annotations") or {}
    labels = metadata.get("labels") or {}
    return str(
        execution.get("creator")
        or metadata.get("creator")
        or annotations.get("run.googleapis.com/creator")
        or labels.get("run.googleapis.com/creator")
        or ""
    ).strip()


def _audit_execution_name(entry: dict[str, Any]) -> str:
    proto = entry.get("protoPayload") or {}
    response = proto.get("response") or {}
    metadata = response.get("metadata") or {}
    completed = response.get("response") or {}
    candidates = {
        metadata.get("name"),
        metadata.get("target"),
        completed.get("name"),
    }
    names = {
        _short_name(value)
        for value in candidates
        if str(value or "").strip()
        and "/executions/" in str(value)
    }
    if len(names) != 1:
        raise ValueError(
            "RunJob audit must identify exactly one consistent Cloud Run execution"
        )
    return next(iter(names))


def _audit_succeeded(proto: dict[str, Any]) -> bool:
    status = proto.get("status")
    if status in (None, {}):
        return True
    if not isinstance(status, dict):
        return False
    try:
        return int(status.get("code") or 0) == 0
    except (TypeError, ValueError):
        return False


def _time(value: Any) -> datetime:
    value = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("an absolute timestamp is required")
    return value.astimezone(timezone.utc)


def _scheduler_region_matches(labels: dict, expected: str) -> bool:
    return {labels[k] for k in ("location", "location_id") if k in labels} == {expected}


def _attempt_succeeded(entry: dict) -> bool:
    payload = entry.get("jsonPayload", {})
    status = payload.get("status")
    http = entry.get("httpRequest", {}).get("status")
    if entry.get("severity") not in {"DEFAULT", "INFO", "NOTICE"}:
        return False
    if http is not None and str(http) != "200":
        return False
    if isinstance(status, dict):
        return str(status.get("code")) == "0"
    if status is not None:
        return str(status).upper() in {"OK", "SUCCESS"}
    return (payload.get("@type") == "type.googleapis.com/google.cloud.scheduler.logging.AttemptFinished"
            and str(http) == "200")


def _one(rows, label):
    if len(rows) != 1:
        raise ValueError(f"expected one {label}, found {len(rows)}")
    return rows[0]


def _terminal_system_event(entries, execution, *, project, region, job, invoker):
    name = _short_name(execution["name"])
    path = f"namespaces/{project}/executions/{name}"
    related = [row for row in entries if row.get("protoPayload", {}).get("resourceName") == path]
    row = _one(related, f"Cloud Run system completion for {name}")
    proto = row["protoPayload"]
    response = proto.get("response", {})
    meta = response.get("metadata", {})
    result = response.get("status", {})
    resource = row.get("resource", {})
    labels = resource.get("labels", {})
    if not (row.get("logName") == f"projects/{project}/logs/cloudaudit.googleapis.com%2Fsystem_event"
            and row.get("insertId") and resource.get("type") == "cloud_run_job"
            and labels.get("job_name") == job and labels.get("location") == region
            and labels.get("project_id") == project and proto.get("serviceName") == "run.googleapis.com"
            and proto.get("methodName") == "/Jobs.RunJob" and _audit_succeeded(proto)
            and response.get("kind") == "Execution" and meta.get("name") == name
            and execution.get("uid") and meta.get("uid") == execution["uid"]
            and meta.get("annotations", {}).get("run.googleapis.com/creator") == invoker
            and result.get("succeededCount") == 1 and not result.get("failedCount")
            and _time(result.get("completionTime")) == _time(execution["completionTime"])):
        raise ValueError(f"Cloud Run system completion contradicts execution {name}")
    return row["insertId"]


def _publication_event(entries, name, *, project, region, job, created, completed):
    rows = [row for row in entries
            if row.get("labels", {}).get("run.googleapis.com/execution_name") == name
            and row.get("jsonPayload", {}).get("monitor_pipeline_event") is True]
    row = _one(rows, f"terminal publication stdout for {name}")
    payload = row["jsonPayload"]
    resource = row.get("resource", {})
    labels = resource.get("labels", {})
    news = payload.get("newsUsage", {})
    if not (row.get("logName") == f"projects/{project}/logs/run.googleapis.com%2Fstdout"
            and row.get("insertId") and created <= _time(row.get("timestamp")) <= completed
            and resource.get("type") == "cloud_run_job" and labels.get("project_id") == project
            and labels.get("location") == region and labels.get("job_name") == job
            and payload.get("status") == "succeeded" and news.get("status") == "succeeded"
            and payload.get("runId") and news.get("rosterSnapshotRunId") == payload["runId"]
            and news.get("publishedRunId")):
        raise ValueError(f"Chat and News publications are not bound to execution {name}")
    return payload


def _published_row(rows, run_id, source, created, completed):
    row = _one([r for r in rows if r.get("run_id") == run_id], f"{source} run {run_id}")
    if not (row.get("source") == source and row.get("status") == "succeeded"
            and row.get("trigger_source") == "scheduler_hourly"
            and created <= _time(row.get("started_at")) <= _time(row.get("finished_at")) <= completed
            and _time(row.get("window_end")) <= _time(row["finished_at"])):
        raise ValueError(f"{source} did not successfully publish inside the execution")
    return row


def validate_natural_refreshes(receipt, *, project, region, job, scheduler,
                              scheduler_service_account, expected_job_uri, expected_image,
                              expected_job_service_account, expected_count=3, allow_history=False, history_invoker=None):
    """Reconstruct consecutive hourly Chat and News publications from their raw cloud records."""
    raw = receipt["raw"]
    executions = sorted(raw["executions"], key=lambda ex: _time(ex["createTime"]))
    if expected_count not in (1, 3):
        raise ValueError("expected one release execution or three preflight executions")
    count = "three" if expected_count == 3 else "one"
    if len(executions) != expected_count or len({ex["name"] for ex in executions}) != expected_count:
        raise ValueError(f"{count} distinct Cloud Run executions required")
    proof = []
    scheduler_path = f"projects/{project}/locations/{region}/jobs/{scheduler}"
    job_path = f"projects/{project}/locations/{region}/jobs/{job}"
    from app.refresh_policy import REFRESH_POLICY

    schedule = receipt["schedulerReadback"]
    if any(schedule.get(key) != value for key, value in {
        "name": scheduler_path, "state": "ENABLED", "schedule": REFRESH_POLICY.scheduler_cron,
        "timeZone": REFRESH_POLICY.timezone, "uri": expected_job_uri,
        "oauthServiceAccount": scheduler_service_account,
    }.items()):
        raise ValueError("refresh Scheduler configuration does not match the governed target")
    workers = raw.get("historyExecutions", [])
    if allow_history:
        from scripts.collect_legacy_pause_evidence import verify_history_executions
        verify_history_executions(receipt, image=expected_image, writer=expected_job_service_account, invoker=history_invoker)
    elif workers:
        raise ValueError("unexpected history executions in three-run DTS evidence")
    newest = max(executions + workers, key=lambda ex: _time(ex["createTime"]))
    job_state = receipt["jobReadback"]
    if (job_state.get("name") != job_path or not job_state.get("generation")
            or job_state.get("generation") != job_state.get("observedGeneration")
            or _short_name(job_state.get("latestCreatedExecution", {}).get("name")) != _short_name(newest["name"])
            or job_state.get("latestCreatedExecution", {}).get("completionStatus") != "EXECUTION_SUCCEEDED"):
        raise ValueError("the latest governed Job execution has not succeeded")
    # Inspect the full collection window, including failed runs that have no
    # publication and retries that finish outside the execution's launch window.
    start = _time(executions[0]["createTime"]).replace(minute=0, second=0, microsecond=0)
    end = _time(receipt["capturedAt"])
    if end < _time(executions[-1]["completionTime"]):
        raise ValueError("evidence collection ended before the latest execution")
    scheduled_attempts = []
    for entry in raw["attempts"]:
        payload = entry.get("jsonPayload", {})
        resource = entry.get("resource", {})
        labels = resource.get("labels", {})
        if (resource.get("type") == "cloud_scheduler_job" and labels.get("project_id") == project
                and labels.get("job_id") == scheduler and _scheduler_region_matches(labels, region)
                and payload.get("@type") == "type.googleapis.com/google.cloud.scheduler.logging.AttemptFinished"
                and start <= _time(entry.get("timestamp")) <= end):
            scheduled_attempts.append(entry)
    if len(scheduled_attempts) != expected_count:
        raise ValueError(f"expected exactly {count} Scheduler AttemptFinished records across the collection window")
    scheduled_runs = {}
    for source, rows in (("published", raw["runs"]), ("news_usage", raw["newsRuns"])):
        scheduled_runs[source] = [r for r in rows if r.get("source") == source
                                  and r.get("trigger_source") == "scheduler_hourly"
                                  and start <= _time(r.get("started_at")) <= end]
        if len(scheduled_runs[source]) != expected_count:
            raise ValueError(f"expected exactly {count} {source} scheduler_hourly runs across the collection window")

    used_ids = set()
    for execution in executions:
        name = _short_name(execution["name"])
        if (execution["name"] != f"{job_path}/executions/{name}" or not execution.get("uid")
                or _execution_creator(execution) != scheduler_service_account):
            raise ValueError(f"execution {name} has a different resource or creator")
        validate_refresh_execution(execution, expected_image=expected_image,
                                   expected_service_account=expected_job_service_account)
        condition = _one([c for c in execution.get("conditions", []) if c.get("type") == "Completed"],
                         f"Completed condition for {name}")
        task = execution["template"]
        container = _one(task.get("containers", []), f"refresh container for {name}")
        if not (condition.get("state") == "CONDITION_SUCCEEDED" and execution.get("succeededCount") == 1
                and not any(execution.get(k) for k in ("retriedCount", "cancelledCount", "runningCount"))
                and container.get("command") == ["python"] and container.get("args")
                == ["-m", "app.jobs.refresh_analytics", "--apply", "--trigger-source", "scheduler_hourly"]):
            raise ValueError(f"execution {name} is not a successful normal refresh")
        created, completed = _time(execution["createTime"]), _time(execution["completionTime"])
        scheduled = created.replace(minute=int(REFRESH_POLICY.scheduler_cron.split()[0]), second=0, microsecond=0)
        if not scheduled <= created <= scheduled + timedelta(minutes=2):
            raise ValueError("execution was not created in the governed hourly schedule window")
        attempts = [row for row in scheduled_attempts
                    if abs(_time(row["timestamp"]) - created) <= timedelta(minutes=2)]
        attempt = _one(attempts, f"Scheduler AttemptFinished near {name}")
        payload = attempt["jsonPayload"]
        if not (payload.get("jobName") == scheduler_path
                and attempt.get("logName") == f"projects/{project}/logs/cloudscheduler.googleapis.com%2Fexecutions"
                and (payload.get("url") or payload.get("targetUrl")) == expected_job_uri
                and attempt.get("insertId") and _attempt_succeeded(attempt)):
            raise ValueError(f"Scheduler did not successfully invoke the governed target for {name}")

        # A RunJob request audit is not always visible. Cloud Run's immutable
        # system-event completion independently names the Scheduler principal and UID.
        request_audits = [
            entry for entry in raw["audits"] if entry.get("protoPayload", {}).get("serviceName") == "run.googleapis.com"
            and entry["protoPayload"].get("methodName") in {"/Jobs.RunJob", "google.cloud.run.v2.Jobs.RunJob"}
            and entry["protoPayload"].get("resourceName") in {job_path, f"namespaces/{project}/jobs/{job}"}
            and abs(_time(entry["timestamp"]) - created) <= timedelta(minutes=2)
        ]
        if request_audits:
            audit = _one(request_audits, f"RunJob audit near {name}")
            proto = audit["protoPayload"]
            if (not _audit_succeeded(proto) or _audit_execution_name(audit) != name
                    or proto.get("authenticationInfo", {}).get("principalEmail") != scheduler_service_account):
                raise ValueError(f"contradictory RunJob audit near {name}")
        system_id = _terminal_system_event(raw["systemEvents"], execution, project=project, region=region,
                                           job=job, invoker=scheduler_service_account)
        publication = _publication_event(raw["publicationLogs"], name, project=project, region=region,
                                         job=job, created=created, completed=completed)
        chat_id, news_id = publication["runId"], publication["newsUsage"]["publishedRunId"]
        chat = _published_row(scheduled_runs["published"], chat_id, "published", created, completed)
        news = _published_row(scheduled_runs["news_usage"], news_id, "news_usage", created, completed)
        if (_time(chat["window_end"]) != _time(publication["windowEnd"])
                or _time(news["window_end"]) != _time(publication["newsUsage"]["windowEnd"])):
            raise ValueError("publication watermarks disagree with BigQuery")
        if _short_name(chat.get("execution_id")) != name:
            raise ValueError("Chat BigQuery run belongs to another execution")
        identities = {attempt["insertId"], system_id, execution["uid"], chat_id, news_id}
        if len(identities) != 5 or used_ids.intersection(identities):
            raise ValueError("a refresh proof identity was reused")
        used_ids.update(identities)
        current = {"execution_id": name, "run_id": chat_id, "news_run_id": news_id,
                   "created_at": created.isoformat(), "window_end": _time(chat["window_end"]).isoformat(),
                   "news_window_end": _time(news["window_end"]).isoformat()}
        if proof:
            previous = proof[-1]
            if (abs(created - _time(previous["created_at"]) - timedelta(minutes=REFRESH_POLICY.cadence_minutes)) > timedelta(minutes=2)
                    or _time(current["window_end"]) <= _time(previous["window_end"])
                    or _time(current["news_window_end"]) <= _time(previous["news_window_end"])):
                raise ValueError("refreshes are not consecutive hours with advancing Chat and News watermarks")
        proof.append(current)
    latest = receipt["latestPublication"]
    for source, id_key, water_key in (("published", "run_id", "window_end"),
                                     ("news_usage", "news_run_id", "news_window_end")):
        ptr = latest[source]
        if (ptr.get("status") != "succeeded" or ptr.get("source") != source
                or ptr.get("published_run_id") != proof[-1][id_key]
                or _time(ptr.get("data_through")) != _time(proof[-1][water_key])):
            raise ValueError(f"the latest {source} publication is not the last verified run")
    if latest["news_usage"].get("roster_snapshot_run_id") != proof[-1]["run_id"]:
        raise ValueError("the latest News publication references another Chat snapshot")
    return {"matched": len(proof), "runs": proof}


def validate_provenance(
    *,
    runs: list[dict[str, Any]],
    executions: list[dict[str, Any]],
    attempts: list[dict[str, Any]],
    audits: list[dict[str, Any]],
    project: str,
    region: str,
    job: str,
    scheduler: str,
    scheduler_service_account: str,
    expected_job_uri: str,
    expected_image: str,
    expected_job_service_account: str,
) -> int:
    execution_ids = {_short_name(row.get("execution_id")) for row in runs}
    if "" in execution_ids or len(execution_ids) < 3:
        raise ValueError("three exact Scheduler execution identities are required")
    execution_by_id: dict[str, dict[str, Any]] = {}
    for payload in executions:
        execution_id = _short_name(payload.get("name") or (payload.get("metadata") or {}).get("name"))
        if execution_id:
            if execution_id in execution_by_id:
                raise ValueError("Cloud Run execution inventory has a duplicate identity")
            execution_by_id[execution_id] = payload

    target_attempts = []
    successful_attempt_ids: set[str] = set()
    for entry in attempts:
        payload = entry.get("jsonPayload") or {}
        resource = entry.get("resource") or {}
        labels = resource.get("labels") or {}
        job_name = str(payload.get("jobName") or "")
        target = str(payload.get("url") or payload.get("targetUrl") or "")
        if (
            str(resource.get("type") or "") != "cloud_scheduler_job"
            or str(labels.get("project_id") or "") != project
            or not _scheduler_region_matches(labels, region)
            or str(labels.get("job_id") or "") != scheduler
            or job_name
            != f"projects/{project}/locations/{region}/jobs/{scheduler}"
            or target != expected_job_uri
        ):
            continue
        target_attempts.append(entry)
        if _attempt_succeeded(entry):
            attempt_id = str(entry.get("insertId") or "").strip()
            timestamp = str(entry.get("timestamp") or "").strip()
            if not attempt_id or not timestamp:
                raise ValueError(
                    "successful Scheduler attempt has no unique log identity"
                )
            successful_attempt_ids.add(attempt_id)
    if len(successful_attempt_ids) < 3:
        raise ValueError("three unique successful exact Scheduler attempts are required")

    expected_job_resources = {
        f"projects/{project}/locations/{region}/jobs/{job}",
        f"namespaces/{project}/jobs/{job}",
    }
    expected_methods = {
        "/Jobs.RunJob",
        "google.cloud.run.v2.Jobs.RunJob",
    }
    audits_by_execution: dict[str, list[dict[str, Any]]] = {}
    for entry in audits:
        proto = entry.get("protoPayload") or {}
        method = str(proto.get("methodName") or "")
        principal = str(
            (proto.get("authenticationInfo") or {}).get("principalEmail") or ""
        )
        resource = str(proto.get("resourceName") or "")
        if (
            str(proto.get("serviceName") or "") != "run.googleapis.com"
            or method not in expected_methods
            or principal != scheduler_service_account
            or resource not in expected_job_resources
            or not _audit_succeeded(proto)
        ):
            continue
        execution_name = _audit_execution_name(entry)
        audits_by_execution.setdefault(execution_name, []).append(entry)

    matched = 0
    for execution_id in sorted(execution_ids):
        execution = execution_by_id.get(execution_id)
        if execution is None:
            raise ValueError("pipeline run has no matching Cloud Run execution: " + execution_id)
        creator = _execution_creator(execution)
        if creator != scheduler_service_account:
            raise ValueError(
                "Cloud Run execution creator is not the Scheduler OAuth identity: "
                + execution_id
            )
        validate_refresh_execution(
            execution,
            expected_image=expected_image,
            expected_service_account=expected_job_service_account,
            require_terminal_success=True,
        )
        exact_audits = audits_by_execution.get(execution_id, [])
        if len(exact_audits) != 1:
            raise ValueError(
                "Cloud Run execution has no unique exact Scheduler RunJob audit: "
                + execution_id
            )
        issued = exact_audits[0].get("timestamp")
        created = execution.get("createTime") or execution.get("metadata", {}).get("creationTimestamp")
        if created and issued and abs(_time(created) - _time(issued)) > timedelta(minutes=2):
            raise ValueError("RunJob audit is outside the exact execution creation window")
        origin = _time(created or issued)
        nearby = [entry for entry in target_attempts if abs(_time(entry.get("timestamp")) - origin) <= timedelta(minutes=2)]
        attempt = _one(nearby, "Scheduler attempt in the exact RunJob audit window")
        if not _attempt_succeeded(attempt) or attempt.get("insertId") not in successful_attempt_ids:
            raise ValueError("Scheduler attempt in the exact RunJob audit window failed or was reused")
        successful_attempt_ids.remove(attempt["insertId"])
        matched += 1
    return matched


def main() -> int:
    parser = argparse.ArgumentParser()
    for name in ("runs", "executions", "attempts", "audits"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument("--scheduler", required=True)
    parser.add_argument("--scheduler-service-account", required=True)
    parser.add_argument("--expected-job-uri", required=True)
    parser.add_argument("--expected-image", required=True)
    parser.add_argument("--expected-job-service-account", required=True)
    args = parser.parse_args()
    try:
        matched = validate_provenance(
            runs=_load(args.runs),
            executions=_load(args.executions),
            attempts=_load(args.attempts),
            audits=_load(args.audits),
            project=args.project,
            region=args.region,
            job=args.job,
            scheduler=args.scheduler,
            scheduler_service_account=args.scheduler_service_account,
            expected_job_uri=args.expected_job_uri,
            expected_image=args.expected_image,
            expected_job_service_account=args.expected_job_service_account,
        )
    except (OSError, TypeError, ValueError) as exc:
        raise SystemExit("scheduler_execution_provenance_invalid: " + str(exc)) from exc
    print(json.dumps({"matched": matched}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
