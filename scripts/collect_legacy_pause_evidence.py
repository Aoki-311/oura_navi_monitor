#!/usr/bin/env python3
"""Collect three real production hourly publications for the legacy DTS pause.

Read-only. Invoke with python scripts/collect_legacy_pause_evidence.py
--credential-file /absolute/path/to/credential.json --output /new/path.json.
An optional --expected-image pins the immutable refresh Job image.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.credential_preflight import approved_credential_path
from app.refresh_policy import REFRESH_POLICY
from scripts.configure_history_scheduler import NAME as HISTORY, URI as HISTORY_URI, CRON as HISTORY_CRON, validate_trigger
from scripts.routine_release import DATASET, JOB, JOB_URI, PROJECT, REGION, SCHEDULER, stamp
from scripts.scheduler_execution_provenance import validate_natural_refreshes

SCHEDULER_ACCOUNT = f"oura-monitor-scheduler@{PROJECT}.iam.gserviceaccount.com"
RUNTIME_ACCOUNT = f"lcs-agent@{PROJECT}.iam.gserviceaccount.com"
PARENT = f"projects/{PROJECT}/locations/{REGION}/jobs"
RUN = f"https://run.googleapis.com/v2/{PARENT}/{JOB}"
SCHEDULE = f"https://cloudscheduler.googleapis.com/v1/{PARENT}/{SCHEDULER}"
RUN_COLUMNS = "source, run_id, execution_id, trigger_source, status, started_at, finished_at, window_start, window_end"
STATE_COLUMNS = "source, status, published_run_id, data_through, roster_snapshot_run_id, scope_policy_version"


def pick(mapping: dict, fields: str) -> dict:
    return {key: mapping[key] for key in fields.split() if key in mapping}


def get_json(session, url, params=None):
    response = session.get(url, params=params, timeout=40)
    response.raise_for_status()
    return response.json()


def read_entries(session, log_filter):
    request = {"resourceNames": [f"projects/{PROJECT}"], "filter": log_filter,
               "orderBy": "timestamp asc", "pageSize": 400}
    entries = []
    while True:
        response = session.post("https://logging.googleapis.com/v2/entries:list",
                                json=request, timeout=45)
        response.raise_for_status()
        page = response.json()
        entries.extend(page.get("entries", []))
        token = page.get("nextPageToken")
        if not token:
            return entries
        request["pageToken"] = token


def execution_fields(execution):
    result = pick(execution, "name uid creator createTime startTime completionTime conditions succeededCount "
                             "failedCount cancelledCount retriedCount taskCount runningCount")
    template = execution["template"]
    result["template"] = pick(template, "serviceAccount timeout maxRetries")
    result["template"]["containers"] = [pick(c, "name image command args") for c in template["containers"]]
    return result


def receipt_log(entry, kind):
    """Keep linkage fields from the source entry. Exclude env, tokens and application details."""
    result = pick(entry, "timestamp receiveTimestamp logName resource labels insertId severity")
    if kind in {"attempts", "starts", "historyAttempts", "historyStarts"}:
        result["httpRequest"] = pick(entry.get("httpRequest", {}), "status")
        result["jsonPayload"] = pick(entry.get("jsonPayload", {}),
                                     "@type jobName targetType targetUrl url status debugInfo scheduledTime")
    elif kind == "schedulerRunRequests":
        proto = entry.get("protoPayload", {})
        # Only retain the identity of the targeted resource, never the operator.
        result["targets"] = [name for name in (
            proto.get("resourceName"), proto.get("request", {}).get("name"),
            *(row.get("resource") for row in proto.get("authorizationInfo", [])),
        ) if name]
    elif kind == "publicationLogs":
        payload = entry.get("jsonPayload", {})
        result["jsonPayload"] = pick(payload, "monitor_pipeline_event runId windowStart windowEnd dataThrough status")
        result["jsonPayload"]["newsUsage"] = pick(payload.get("newsUsage", {}),
                                                  "runId status publishedRunId rosterSnapshotRunId windowEnd dataThrough")
    else:
        proto = entry.get("protoPayload", {})
        result["protoPayload"] = pick(proto, "serviceName methodName resourceName status")
        result["protoPayload"]["authenticationInfo"] = pick(proto.get("authenticationInfo", {}), "principalEmail")
        source = proto.get("response", {})
        meta = source.get("metadata", {})
        if kind == "systemEvents":
            response = pick(source, "kind apiVersion")
            response["metadata"] = pick(meta, "name uid namespace creationTimestamp")
            response["metadata"]["annotations"] = pick(meta.get("annotations", {}), "run.googleapis.com/creator")
            response["status"] = pick(source.get("status", {}), "completionTime startTime succeededCount "
                                                                     "failedCount cancelledCount conditions")
        else:
            response = {"metadata": pick(meta, "name target"), "response": pick(source.get("response", {}), "name")}
        result["protoPayload"]["response"] = response
    return result


def verify_scheduler_dispatch(raw, executions, *, job=SCHEDULER, uri=JOB_URI, minutes=(5,), check_source=False):
    # Force-running a Scheduler uses the same service account and target as cron.
    # Its RunJob is an Admin Activity event; scan all project events to avoid
    # depending on one spelling of project name/number or one API version.
    for request in raw["schedulerRunRequests"]:
        labels = request.get("resource", {}).get("labels", {})
        targets = [(m[1], m[2]) for name in request["targets"]
                   if (m := re.search(r"(?:^|/)locations/([^/]+)/jobs/([^/]+)$", name))]
        if labels.get("job_id"):
            targets.append((labels.get("location") or labels.get("location_id"), labels["job_id"]))
        if not targets or any(target == job and region in (None, REGION) for region, target in targets):
            raise ValueError("manual Scheduler RunJob request for this job or an unidentified target")

    starts, finishes = raw["starts"], raw["attempts"]
    if len(starts) != len(finishes) or len(starts) != len(executions):
        raise ValueError("expected one Scheduler start and finish for every execution")
    if check_source:
        from scripts.scheduler_execution_provenance import _attempt_succeeded, _scheduler_region_matches
        for kind, rows in (("AttemptStarted", starts), ("AttemptFinished", finishes)):
            for row in rows:
                resource = row.get("resource", {})
                labels, payload = resource.get("labels", {}), row["jsonPayload"]
                if (resource.get("type") != "cloud_scheduler_job" or labels.get("project_id") != PROJECT
                        or not _scheduler_region_matches(labels, REGION) or labels.get("job_id") != job
                        or row.get("logName") != f"projects/{PROJECT}/logs/cloudscheduler.googleapis.com%2Fexecutions"
                        or payload.get("@type") != "type.googleapis.com/google.cloud.scheduler.logging." + kind
                        or payload.get("jobName") != f"{PARENT}/{job}" or (payload.get("url") or payload.get("targetUrl")) != uri
                        or (kind == "AttemptFinished" and not _attempt_succeeded(row))):
                    raise ValueError("Scheduler dispatch source, target or result conflicts")
    seen = set()
    for execution in executions:
        created = stamp(execution["createTime"])
        slots = [created.replace(minute=m, second=0, microsecond=0) for m in minutes]
        tick = next((slot for slot in slots if slot <= created <= slot + timedelta(minutes=2)), None)
        if tick is None:
            raise ValueError("execution falls outside its Scheduler cadence")
        deadline = tick + timedelta(minutes=2)
        near = [r for r in starts if tick <= stamp(r["timestamp"]) <= deadline]
        done = [r for r in finishes if tick <= stamp(r["timestamp"]) <= deadline]
        if len(near) != 1 or len(done) != 1:
            raise ValueError("missing or ambiguous Scheduler start and finish at the scheduled hour")
        started, finished = near[0], done[0]
        payload = started["jsonPayload"]
        scheduled = stamp(payload.get("scheduledTime"))
        # Cloud Logging emits start and HTTP response records asynchronously.
        # Bind both to the planned dispatch; their log timestamps can be reversed.
        ids = {started.get("insertId"), finished.get("insertId")}
        if (None in ids or "" in ids or len(ids) != 2 or ids & seen
                or payload.get("jobName") != f"{PARENT}/{job}"
                or (payload.get("url") or payload.get("targetUrl")) != uri
                or not tick <= scheduled <= created <= deadline
                or stamp(started["timestamp"]) < scheduled or stamp(finished["timestamp"]) < created):
            raise ValueError("Scheduler start, planned time and execution disagree")
        seen.update(ids)


def executions_since(http, start, end):
    # executions.list orders by creation time descending, including across page tokens.
    params = {"pageSize": 50, "showDeleted": "true"}
    rows, seen, tokens = [], set(), set()
    prior = None
    while True:
        page = get_json(http, RUN + "/executions", params)
        for execution in page.get("executions", []):
            created = stamp(execution["createTime"])
            if prior is not None and created > prior:
                raise ValueError("execution inventory changed order; collect again")
            prior = created
            if created < start:
                return rows
            if created > end or execution["name"] in seen or execution.get("deleteTime"):
                raise ValueError("execution inventory changed or is ambiguous; collect again")
            seen.add(execution["name"])
            rows.append(execution_fields(execution))
        token = page.get("nextPageToken")
        if not token:
            return rows
        if token in tokens:
            raise ValueError("repeated execution inventory page")
        tokens.add(token)
        params["pageToken"] = token


def verify_history_executions(receipt, *, image, writer, invoker):
    """Only proved scheduled history workers may share the writer's execution stream."""
    from scripts.scheduler_execution_provenance import (
        _audit_execution_name, _audit_succeeded, _execution_creator, _terminal_system_event,
    )
    from scripts.validate_refresh_job import validate_refresh_execution
    raw = receipt["raw"]
    workers = raw.get("historyExecutions", [])
    starts, finishes = raw.get("historyStarts", []), raw.get("historyAttempts", [])
    history_dispatch = {"starts": starts, "attempts": finishes, "schedulerRunRequests": raw["schedulerRunRequests"]}
    verify_scheduler_dispatch(history_dispatch, workers, job=HISTORY, uri=HISTORY_URI,
                              minutes=tuple(map(int, HISTORY_CRON.split()[0].split(","))), check_source=True)
    if not (workers or starts or finishes):
        return
    schedule = receipt.get("historyScheduler")
    if not schedule or schedule.get("name") != f"{PARENT}/{HISTORY}" or schedule.get("state") != "ENABLED" or not invoker:
        raise ValueError("history execution has no governed enabled Scheduler")
    timeout = validate_trigger(schedule, invoker)
    ids = {ex["uid"] for ex in raw["executions"]}
    for worker in workers:
        name = worker["name"].rsplit("/", 1)[-1]
        spec = worker["template"]
        validate_refresh_execution(worker, expected_image=image, expected_service_account=writer)
        if (worker["name"] != f"{PARENT}/{JOB}/executions/{name}" or not worker.get("uid") or worker["uid"] in ids
                or _execution_creator(worker) != invoker or worker.get("taskCount") != 1 or spec.get("timeout") != timeout
                or [c.get("state") for c in worker.get("conditions", []) if c.get("type") == "Completed"] != ["CONDITION_SUCCEEDED"]
                or [c.get("command") for c in spec["containers"]] != [["python"]]
                or [c.get("args") for c in spec["containers"]] != [["-m", "app.jobs.history_replay", "--apply"]]
                or any(worker.get(k) for k in ("retriedCount", "cancelledCount", "runningCount"))
                or stamp(worker["completionTime"]) > stamp(receipt["capturedAt"])):
            raise ValueError("history execution identity, command or terminal state differs")
        ids.add(worker["uid"])
        _terminal_system_event(raw["systemEvents"], worker, project=PROJECT, region=REGION, job=JOB, invoker=invoker)
        adjacent = [e for e in raw["audits"]
                    if abs(stamp(e["timestamp"])-stamp(worker["createTime"])) <= timedelta(minutes=2)]
        if adjacent:
            proto = adjacent[0]["protoPayload"]
            if (len(adjacent) != 1 or not _audit_succeeded(proto) or _audit_execution_name(adjacent[0]) != name
                    or proto.get("authenticationInfo", {}).get("principalEmail") != invoker):
                raise ValueError("history RunJob audit contradicts the scheduled execution")


def read_bq(client, sql, params=()):
    from google.cloud import bigquery

    config = bigquery.QueryJobConfig(query_parameters=list(params), use_query_cache=False,
                                     maximum_bytes_billed=64 * 1024**2, labels={"task": "monitor-dts-pause"})
    job = client.query(sql, location="US", job_config=config)
    rows = [{key: value.isoformat() if isinstance(value, datetime) else value
             for key, value in row.items()} for row in job.result(timeout=90)]
    return rows, {"jobId": job.job_id, "sha256": hashlib.sha256(sql.encode()).hexdigest()}


def collect(credential_file: str | Path, *, expected_image: str | None = None,
            release_execution: str | None = None, release_mode=False,
            history_invoker=SCHEDULER_ACCOUNT, restored_at=None) -> dict:
    from google.auth.transport.requests import AuthorizedSession
    from google.cloud import bigquery
    from google.oauth2 import service_account

    path = approved_credential_path(credential_file)
    credentials = service_account.Credentials.from_service_account_file(
        str(path), scopes=["https://www.googleapis.com/auth/cloud-platform"])
    with AuthorizedSession(credentials) as http:
        scheduler = get_json(http, SCHEDULE)
        job = get_json(http, RUN)
        count = 1 if release_execution else 3
        end = datetime.now(timezone.utc)
        history_workers, history_scheduler = [], None
        if release_mode:
            latest_tick = end.replace(minute=int(REFRESH_POLICY.scheduler_cron.split()[0]), second=0, microsecond=0)
            if latest_tick > end:
                latest_tick -= timedelta(hours=1)
            start = (latest_tick - timedelta(hours=count-1)).replace(minute=0)
            if restored_at:
                start = max(start, stamp(restored_at))
            rows = executions_since(http, start, end)
            executions = []
            for ex in reversed(rows):
                if [c.get("args") for c in ex["template"]["containers"]] == [["-m", "app.jobs.history_replay", "--apply"]]:
                    history_workers.append(ex)
                else:
                    executions.append(ex)  # Unknown commands must fail the hourly verification.
            if history_workers:
                scheduler_row = get_json(http, f"https://cloudscheduler.googleapis.com/v1/{PARENT}/{HISTORY}")
                validate_trigger(scheduler_row, history_invoker)
                history_scheduler = pick(scheduler_row, "name schedule state timeZone attemptDeadline retryConfig")
                target = scheduler_row["httpTarget"]
                history_scheduler["httpTarget"] = {**pick(target, "uri httpMethod body"),
                                                   "oauthToken": pick(target["oauthToken"], "serviceAccountEmail")}
        else:
            rows = get_json(http, RUN + "/executions", {"pageSize": 8}).get("executions", [])
            executions = [execution_fields(x) for x in sorted(rows, key=lambda x: stamp(x["createTime"]))[-count:]]
        if len(executions) != count:
            raise ValueError(f"{count} hourly executions required")
        if release_execution and executions[-1]["name"].rsplit("/", 1)[-1] != release_execution:
            raise ValueError("selected execution is not the latest governed hourly execution")
        image = job["template"]["template"]["containers"][0]["image"]
        if not re.fullmatch(r"[\w./:-]+@sha256:[0-9a-f]{64}", image) or (expected_image and image != expected_image):
            raise ValueError("live refresh Job image does not match an immutable expected digest")
        latest = job.get("latestCreatedExecution", {})
        last_execution = max(executions + history_workers, key=lambda x: stamp(x["createTime"]))
        if latest.get("name", "").rsplit("/", 1)[-1] != last_execution["name"].rsplit("/", 1)[-1]:
            raise ValueError("Job and recent execution inventory differ; collect again")
        if not release_mode:
            start = stamp(executions[0]["createTime"]).replace(minute=0, second=0, microsecond=0)
        if end - start > timedelta(hours=count + 1) or start > end:
            raise ValueError("selected executions fall outside the recent hours")
        window = f'timestamp>="{start.isoformat()}" AND timestamp<="{end.isoformat()}"'
        attempts = (f'log_id("cloudscheduler.googleapis.com/executions") AND resource.type="cloud_scheduler_job" '
                    f'AND resource.labels.job_id="{SCHEDULER}" AND '
                    f'(resource.labels.location="{REGION}" OR resource.labels.location_id="{REGION}") '
                    'AND jsonPayload."@type"="type.googleapis.com/google.cloud.scheduler.logging.')
        filters = {
            "attempts": attempts + 'AttemptFinished"',
            "starts": attempts + 'AttemptStarted"',
            "schedulerRunRequests": 'log_id("cloudaudit.googleapis.com/activity") AND '
                                    'protoPayload.serviceName="cloudscheduler.googleapis.com" AND '
                                    'protoPayload.methodName=~"RunJob$"',
            "audits": f'protoPayload.serviceName="run.googleapis.com" AND '
                      f'(protoPayload.resourceName="{PARENT}/{JOB}" OR '
                      f'protoPayload.resourceName="namespaces/{PROJECT}/jobs/{JOB}") AND '
                      '(protoPayload.methodName="/Jobs.RunJob" OR protoPayload.methodName="google.cloud.run.v2.Jobs.RunJob")',
            "systemEvents": f'log_id("cloudaudit.googleapis.com/system_event") AND '
                            f'protoPayload.serviceName="run.googleapis.com" AND protoPayload.methodName="/Jobs.RunJob" '
                            f'AND resource.type="cloud_run_job" AND resource.labels.job_name="{JOB}"',
            "publicationLogs": f'resource.type="cloud_run_job" AND resource.labels.job_name="{JOB}" '
                               'AND jsonPayload.monitor_pipeline_event=true',
        }
        if release_mode:
            filters["historyStarts"] = filters["starts"].replace(SCHEDULER, HISTORY)
            filters["historyAttempts"] = filters["attempts"].replace(SCHEDULER, HISTORY)
        raw = {kind: [receipt_log(row, kind) for row in read_entries(http, f"{window} AND {query}")]
               for kind, query in filters.items()}
        verify_scheduler_dispatch(raw, executions)
        if release_mode:
            raw["historyExecutions"] = history_workers

    with bigquery.Client(project=PROJECT, credentials=credentials, location="US") as client:
        sql = f"""SELECT {RUN_COLUMNS} FROM `{PROJECT}.{DATASET}.pipeline_runs`
                  WHERE DATE(started_at) BETWEEN DATE(@start_at) AND DATE(@end_at)
                    AND started_at BETWEEN @start_at AND @end_at
                    AND source IN ('published','news_usage') ORDER BY started_at"""
        records, runs_job = read_bq(client, sql, [bigquery.ScalarQueryParameter("start_at", "TIMESTAMP", start),
                                                 bigquery.ScalarQueryParameter("end_at", "TIMESTAMP", end)])
        sql = f"""SELECT {STATE_COLUMNS} FROM `{PROJECT}.{DATASET}.pipeline_state`
                  WHERE source IN ('published','news_usage') ORDER BY source"""
        state, state_job = read_bq(client, sql)
    if len(state) != 2 or {r["source"] for r in state} != {"news_usage", "published"}:
        raise ValueError("both current publication pointers are required")
    raw.update(executions=executions, runs=[r for r in records if r["source"] == "published"],
               newsRuns=[r for r in records if r["source"] == "news_usage"])
    target = scheduler.get("httpTarget", {})
    receipt = {
        "schema": ("monitor.release-natural-publication.v1" if release_execution else "monitor.three-natural-publications.v1"), "project": PROJECT, "region": REGION,
        "capturedAt": end.isoformat(), "job": JOB, "scheduler": SCHEDULER,
        "runtimeAccount": RUNTIME_ACCOUNT, "schedulerAccount": SCHEDULER_ACCOUNT,
        "expectedJobUri": JOB_URI, "image": image, "raw": raw,
        "schedulerReadback": {**pick(scheduler, "name schedule state timeZone"), "uri": target.get("uri"),
                              "oauthServiceAccount": target.get("oauthToken", {}).get("serviceAccountEmail")},
        "jobReadback": pick(job, "name generation observedGeneration uid latestCreatedExecution"),
        "latestPublication": {r["source"]: r for r in state},
        "bqQueries": {"runRows": runs_job, "ptr": state_job}, "sourceFilters": filters,
    }
    if release_mode:
        receipt["historyScheduler"] = history_scheduler
    proof = validate_natural_refreshes(
        receipt, project=PROJECT, region=REGION, job=JOB, scheduler=SCHEDULER,
        scheduler_service_account=SCHEDULER_ACCOUNT, expected_job_uri=JOB_URI, expected_image=image,
        expected_job_service_account=RUNTIME_ACCOUNT, expected_count=count,
        allow_history=release_mode, history_invoker=history_invoker)
    inventory = {x["name"].rsplit("/", 1)[-1]: x for x in executions}
    receipt["runs"] = [{"execution": r["execution_id"], "createTime": inventory[r["execution_id"]]["createTime"],
                        "completionTime": inventory[r["execution_id"]]["completionTime"],
                        "chatRunId": r["run_id"], "newsRunId": r["news_run_id"],
                        "chatWatermark": r["window_end"], "newsWatermark": r["news_window_end"]}
                       for r in proof["runs"]]
    receipt["verified"] = True
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credential-file", required=True, type=Path)
    parser.add_argument("--expected-image", help="require this immutable production Job image")
    parser.add_argument("--output", required=True, type=Path, help="new local evidence file")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output must be a new evidence file")
    evidence = collect(args.credential_file, expected_image=args.expected_image)
    payload = json.dumps(evidence, ensure_ascii=False, indent=2) + "\n"
    with args.output.open("x", encoding="utf-8") as output:
        output.write(payload)
    print(json.dumps({"capturedAt": evidence["capturedAt"], "runs": evidence["runs"]}, indent=2))


if __name__ == "__main__":
    main()
