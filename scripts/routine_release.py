#!/usr/bin/env python3
"""Software releases and explicitly selected one-time roster migrations.

This is not the initial migration workflow. No DTS, IAM, schema, source,
measurement boundary or Scheduler configuration is changed here. Every cloud
mutation requires an exact plan confirmation; interrupted stages retain their
locks and must be resumed explicitly after readback.
"""
from __future__ import annotations

import argparse
import copy
from contextlib import contextmanager
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from datetime import date, datetime, timezone, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

if os.name == "nt":
    import msvcrt
else:
    import fcntl


@contextmanager
def _exclusive_process_lock(path: Path):
    with path.open("a+") as lock:
        if os.name == "nt":
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            try:
                yield lock
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield lock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.domain.analysis_scopes import PREVIOUS_SCOPE_POLICY_VERSION, SCOPE_POLICY_VERSION, V3_SCOPE_POLICY_VERSION
from app.domain.user_log_columns import USER_LOG_COLUMNS
from scripts.credential_preflight import approved_credential_path
from scripts.monitor_legacy_dts import LEGACY_QUERY_SHA256, TRANSFER, transfer_state
from scripts.configure_history_scheduler import NAME as HISTORY_SCHEDULER, URI as HISTORY_URI, validate_trigger
from scripts.promotion_release_lock import (
    acquire_release_lock, release_release_lock, service_lock_document_id,
    _expected_lock, _matches_exact_lock, _validated_tombstone_disposition,
)
from scripts.release_operation_lock import (
    acquire_operation_lock, release_operation_lock, operation_lock_document_id,
    _expected as operation_expected, _matches as operation_matches,
)
from scripts.promotion_receipt_state import _validate_revision
from scripts.verify_candidate_service import verify_candidate
from scripts.verify_service_access_contract import (
    _access, _iam, require_reconciled_ready, traffic_planes,
    require_reconciled_traffic, require_exact_tagged_revision,
)
from scripts.validate_refresh_job import validate_refresh_job, validate_refresh_execution
from scripts.render_runtime_env import news_usage_environment
from scripts.iap_web_release import check_worker, environment_for_revision
from scripts.material_writer_preflight import (
    collect_material_writers, governed_job_read, legacy_work, pending_run_operations, require_material_cutover,
)
from scripts.release_workloads import (RAG_JOB, RAG_ACCOUNT, rag_deploy_arguments, verify_previous_reader,
                                      verify_rag_job, verify_web_environment, validate_web_values, verify_ingress, read_iap_backend, has_rag_command_fence)

PROTOCOL = "monitor.routine-update.v1"
STAGES = ("freeze", "promote-reader", "update-job", "sync-roster", "refresh",
          "verify-v3", "restore-schedulers", "complete")
SOFTWARE_PROTOCOL = "monitor.software-release.v1"
SOFTWARE_STAGES = ("freeze", "update-rag-job", "promote-reader", "update-job",
                   "verify-readers", "restore-schedulers", "complete")
PROJECT = "lcs-developer-483404"
REGION = "us-central1"
SERVICE = "oura-navi-monitor"
JOB = "oura-navi-monitor-refresh"
DATASET = "oura_navi_monitor"
FIRST_RELEASE_EXPORT_BUCKET = "oura-navi-monitor-user_data"
SCHEDULER = "oura-navi-monitor-refresh-three-hour"
LEGACY_SCHEDULER = "oura-navi-monitor-refresh-quarter-hour"
JOB_URI = f"https://{REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/{PROJECT}/jobs/{JOB}:run"
REFRESH_KEY = f"refresh-chain:{JOB}:{LEGACY_SCHEDULER}:{SCHEDULER}"
LEGACY_TABLES = {f"{PROJECT}.{DATASET}.{name}" for name in (
    "monitor_answer_events", "monitor_user_daily", "monitor_system_hourly", "monitor_dashboard_snapshots")}
PERMISSIONS = (
    "run.services.get", "run.services.update", "run.revisions.get", "run.revisions.list", "run.jobs.get", "run.jobs.list", "run.jobs.update",
    "run.jobs.run", "run.jobs.runWithOverrides", "run.executions.get", "run.executions.list", "run.operations.list",
    "cloudscheduler.jobs.get", "cloudscheduler.jobs.list", "cloudscheduler.jobs.pause",
    "cloudscheduler.jobs.enable", "bigquery.jobs.create", "bigquery.jobs.listAll",
    "bigquery.tables.getData", "datastore.entities.get", "datastore.entities.list",
    "datastore.entities.create", "datastore.entities.update", "datastore.entities.delete",
)


class Pending(ValueError):
    """A recorded stage needs a later readback, not a second blind mutation."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def stamp(value: Any) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":"), default=str).encode()).hexdigest()


def file_digest(path: str | Path) -> str:
    checksum = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def verify_operator_source(sha: str) -> None:
    """Local imports must implement the image's rules, not an unreviewed tree."""
    paths = ["app", "sql", "deploy", "cloudbuild.yaml", "Dockerfile", "requirements.txt", ".dockerignore",
             "scripts/stage_first_csv_rollback.py", "scripts/adapt_legacy_csv.py", "scripts/routine_release.py",
             "scripts/release_workloads.py", "scripts/csv_rollback.py", "scripts/dry_run_monitor_sql.py", "scripts/configure_history_scheduler.py", "scripts/import_monitor_users.py",
             "scripts/verify_monitor_data_contract.py", "scripts/render_runtime_env.py",
             "scripts/iap_web_release.py", "scripts/release_iap_job.py", "scripts/release_iap_warm.py",
             "scripts/release_material_registration_job.py", "scripts/release_material_mutation_job.py",
             "scripts/material_writer_preflight.py", "scripts/reconcile_material_handoffs.py",
             "scripts/prepare_material_intake_pause.py", "scripts/promote_candidate.sh",
             "scripts/validate_refresh_job.py", "scripts/credential_preflight.py", "scripts/monitor_legacy_dts.py",
             "scripts/collect_legacy_pause_evidence.py",
             "scripts/promotion_release_lock.py", "scripts/release_operation_lock.py",
             "scripts/promotion_receipt_state.py", "scripts/verify_candidate_service.py",
             "scripts/verify_service_access_contract.py", "scripts/scheduler_execution_provenance.py"]
    result = subprocess.run(["git", "-c", "core.fileMode=false", "diff", "--quiet", sha, "--", *paths],
                            cwd=ROOT, capture_output=True)
    extra = subprocess.run(["git", "ls-files", "--others", "--exclude-standard", "--", *paths],
                           cwd=ROOT, capture_output=True, text=True)
    if result.returncode or extra.returncode or extra.stdout.strip():
        raise ValueError("local runtime/import/validation source differs from the candidate Git SHA")


def load(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_new(path: Path, payload: Any) -> None:
    with path.open("x", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, default=str)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def save_state(path: Path, state: dict) -> None:
    # The sibling process lock protects local checkpoints; cloud locks protect
    # the actual resources across independent release entry points.
    state["updatedAt"] = now()
    temporary = path.with_name(path.name + ".next")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(state, handle, ensure_ascii=False, indent=2, default=str)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def manifest_contract(value: dict) -> dict:
    required = {"protocol", "project", "projectNumber", "region", "service", "job",
                "gitSha", "buildId", "revision", "image", "webServiceAccount",
                "jobServiceAccount", "previousRevision", "schedulerAccounts",
                "legacyTransferResource", "workbook", "workbookSha256", "actor",
                "expectedRoster", "legacyDependencyEvidence", "legacyDependencyEvidenceSha256"}
    software = value.get("protocol") == SOFTWARE_PROTOCOL
    if software:
        if "firstV2Upgrade" in value:
            if value["firstV2Upgrade"] is not True:
                raise ValueError("firstV2Upgrade must be true or omitted")
            required.add("firstV2Upgrade")
        required -= {"expectedRoster", "workbook", "workbookSha256"}
        required |= {"ragJob", "ragServiceAccount", "iapAudience", "exportBucket"}
    if set(value) != required:
        raise ValueError("manifest fields differ from the routine release contract")
    for key, expected in {"protocol": SOFTWARE_PROTOCOL if software else PROTOCOL, "project": PROJECT, "region": REGION,
                          "service": SERVICE, "job": JOB}.items():
        if value[key] != expected:
            raise ValueError(f"unsupported manifest {key}")
    if not re.fullmatch(r"[0-9a-f]{40}", value["gitSha"]):
        raise ValueError("full Git SHA required")
    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value["buildId"]):
        raise ValueError("exact Build UUID required")
    if value["revision"] != f"{SERVICE}-{value['gitSha'][:7]}-{value['buildId'][:8]}":
        raise ValueError("revision does not bind the Build and Git SHA")
    if not re.fullmatch(rf"{REGION}-docker\.pkg\.dev/{PROJECT}/cloud-run-source-deploy/{SERVICE}@sha256:[0-9a-f]{{64}}", value["image"]):
        raise ValueError("exact Monitor image digest required")
    if not re.fullmatch(r"[1-9][0-9]*", value["projectNumber"]):
        raise ValueError("project number required")
    if set(value["schedulerAccounts"]) not in ({SCHEDULER, LEGACY_SCHEDULER},
                                               {SCHEDULER, LEGACY_SCHEDULER, HISTORY_SCHEDULER}):
        raise ValueError("both existing Scheduler identities must be explicit")
    for account in [value["webServiceAccount"], value["jobServiceAccount"], *value["schedulerAccounts"].values()]:
        if not re.fullmatch(rf"[^@\s]+@{PROJECT}\.iam\.gserviceaccount\.com", account):
            raise ValueError("explicit project service account required")
    # The retired legacy trigger remains inventoried with its real identity.
    # Its PAUSED state is enforced on every inventory, including during recovery.
    if any(account == value["jobServiceAccount"]
           for name, account in value["schedulerAccounts"].items()
           if not software or name != LEGACY_SCHEDULER):
        raise ValueError("writer and Scheduler invoker identities must differ")
    if not value["previousRevision"].startswith(SERVICE + "-") or value["previousRevision"] == value["revision"]:
        raise ValueError("explicit previous production revision required")
    if not re.fullmatch(rf"projects/({PROJECT}|{value['projectNumber']})/locations/us/transferConfigs/[^/\s]+", value["legacyTransferResource"]):
        raise ValueError("exact existing US legacy transfer resource required")
    if software:
        if value["ragJob"] != RAG_JOB or value["ragServiceAccount"] != RAG_ACCOUNT:
            raise ValueError("dedicated document Job identity mismatch")
        validate_web_values(value["iapAudience"], value["exportBucket"], value["projectNumber"])
        if value.get("firstV2Upgrade") and value["exportBucket"] != FIRST_RELEASE_EXPORT_BUCKET:
            raise ValueError(f"first release requires the approved CSV export bucket {FIRST_RELEASE_EXPORT_BUCKET}")
    else:
        workbook = Path(value["workbook"])
        if not workbook.is_absolute() or not workbook.is_file() or file_digest(workbook) != value["workbookSha256"]:
            raise ValueError("workbook bytes differ from the approved manifest")
        if set(value["expectedRoster"]) != {"total", "active", "inactive", "deleted", "global", "userMap"}:
            raise ValueError("complete expected roster counts required")
        if any(type(number) is not int or number < 0 for number in value["expectedRoster"].values()):
            raise ValueError("roster counts must be nonnegative integers")
    dependency = Path(value["legacyDependencyEvidence"])
    if not dependency.is_absolute() or not dependency.is_file() or file_digest(dependency) != value["legacyDependencyEvidenceSha256"]:
        raise ValueError("reviewed legacy dependency evidence is missing or changed")
    return value


def allocation(service: dict) -> list[dict]:
    require_reconciled_ready(service, label="Monitor service")
    return require_reconciled_traffic(traffic_planes(service, label="Monitor service"), label="Monitor service")


def service_config(service: dict) -> dict:
    spec = copy.deepcopy(service["spec"])
    spec.pop("traffic", None)
    return {"access": _access(service), "spec": spec}


def job_spec(job: dict, *, omit_image: bool = False) -> dict:
    spec = copy.deepcopy(job["spec"]) if job else None
    def clean(value: Any) -> None:
        if isinstance(value, dict):
            if omit_image and "containers" in value:
                for container in value["containers"]:
                    container.pop("image", None)
            metadata = value.get("metadata")
            if isinstance(metadata, dict):
                for key in ("creationTimestamp", "generation", "resourceVersion", "uid"):
                    metadata.pop(key, None)
                annotations = metadata.get("annotations", {})
                for key in ("run.googleapis.com/client-name", "run.googleapis.com/client-version", "run.googleapis.com/operation-id"):
                    annotations.pop(key, None)
            for item in value.values():
                clean(item)
        elif isinstance(value, list):
            for item in value:
                clean(item)
    clean(spec)
    return spec


def job_image(job: dict) -> str:
    from scripts.validate_refresh_job import _container
    return str(_container(job)["image"])


def scheduler_contract(value: dict) -> dict:
    return {key: value.get(key) for key in ("name", "schedule", "timeZone", "attemptDeadline", "retryConfig", "httpTarget")}


def transfer_contract(value: dict) -> dict:
    return {key: value.get(key) for key in ("name", "disabled", "displayName", "dataSourceId", "destinationDatasetId", "schedule", "scheduleOptions", "scheduleOptionsV2", "serviceAccountName", "ownerInfo", "userId", "params")}


def require_retired_transfer(transfer: dict) -> dict:
    state = transfer_state(transfer)
    if not state["disabled"]:
        raise ValueError("the production four-table DTS must remain disabled")
    schedule_v2 = transfer.get("scheduleOptionsV2")
    if schedule_v2 and set(schedule_v2) != {"timeBasedSchedule"}:
        raise ValueError("unexpected retired DTS schedule type")
    if schedule_v2 and schedule_v2["timeBasedSchedule"].get("schedule") != transfer["schedule"]:
        raise ValueError("conflicting retired DTS schedules")
    return state


def validate_legacy_dependencies(manifest: dict, transfer: dict, definitions: dict) -> None:
    if manifest["protocol"] == SOFTWARE_PROTOCOL:
        if manifest["legacyTransferResource"] != TRANSFER:
            raise ValueError("software release must inventory the retired production DTS")
        require_retired_transfer(transfer)
    evidence = load(manifest["legacyDependencyEvidence"])
    closure = evidence.get("canonicalDependencyClosure", {})
    if (evidence.get("readOnly") is not True or evidence.get("transferResource") != manifest["legacyTransferResource"]
            or evidence.get("transferQuerySha256") != LEGACY_QUERY_SHA256
            or set(evidence.get("legacyWriteTargets", [])) != LEGACY_TABLES
            or not closure or set(closure) & LEGACY_TABLES
            or not set(evidence.get("canonicalRoots", [])).issubset(closure)
            or set(definitions) != set(closure)):
        raise ValueError("legacy/canonical dependency separation is not proven")
    query = transfer.get("params", {}).get("query", "")
    if hashlib.sha256(query.encode()).hexdigest() != LEGACY_QUERY_SHA256:
        raise ValueError("legacy transfer query differs from the reviewed four-table owner")
    for name, expected in closure.items():
        if expected.get("unresolvedQuotedReferences") or not set(expected.get("references", [])).issubset(closure):
            raise ValueError("legacy dependency evidence contains unresolved references")
        actual = definitions[name]
        if actual != {key: expected[key] for key in ("kind", "definitionSha256", "schemaFields")}:
            raise ValueError("live canonical dependency definition drift")


def validate_schedulers(rows: list[dict], manifest: dict) -> dict[str, dict]:
    selected = {}
    for row in rows:
        uri = str(row.get("httpTarget", {}).get("uri", ""))
        name = str(row.get("name", "")).rsplit("/", 1)[-1]
        if JOB in uri or name in {SCHEDULER, LEGACY_SCHEDULER, HISTORY_SCHEDULER}:
            expected_uri = HISTORY_URI if name == HISTORY_SCHEDULER else JOB_URI
            if name not in manifest["schedulerAccounts"] or uri != expected_uri:
                raise ValueError("unknown actual Scheduler target; routine update refused")
            if row.get("state") not in {"ENABLED", "PAUSED"}:
                raise ValueError("unexpected Scheduler state")
            if row.get("httpTarget", {}).get("oauthToken", {}).get("serviceAccountEmail") != manifest["schedulerAccounts"][name]:
                raise ValueError("Scheduler invoker identity drift")
            if name == HISTORY_SCHEDULER:
                validate_trigger(row, manifest["schedulerAccounts"][name])
            if name in selected:
                raise ValueError("duplicate Scheduler resource")
            selected[name] = row
    if set(selected) != set(manifest["schedulerAccounts"]):
        raise ValueError("existing Scheduler inventory is incomplete")
    canonical = selected[SCHEDULER]
    if canonical.get("schedule") != "5 * * * *" or canonical.get("timeZone") != "Asia/Tokyo":
        raise ValueError("canonical Scheduler cadence drift")
    if str(canonical.get("attemptDeadline")) != "60s" or int(canonical.get("retryConfig", {}).get("retryCount", 0)) != 0:
        raise ValueError("canonical Scheduler deadline/retry drift")
    return selected


def require_idle_rag(activity: dict, *, rollback: bool = False) -> None:
    checks = ["pendingCommands", "unfinishedExecutions", "leasedLibraries"]
    if rollback:
        checks += ["openReplacements", "pausedRuns", "reservedResources"]
    blocked = [key for key in checks if activity[key]]
    if blocked:
        details = {key: activity[key] for key in blocked}
        if activity.get("pendingCommandRows"):
            details["pendingCommands"] = activity["pendingCommandRows"]
        raise Pending("document writers must finish before proceeding: " + json.dumps(details, ensure_ascii=False))


def validate_quiescence(inventory: dict) -> None:
    if any(row.get("state") != "PAUSED" for row in inventory["schedulers"].values()):
        raise Pending("all actual refresh triggers must be paused")
    for execution in inventory["executions"]:
        status = execution.get("status", execution)
        if not status.get("completionTime"):
            raise Pending("a Cloud Run execution is still in flight")
    if inventory["writers"]:
        raise Pending("BigQuery writes are still in flight")
    if set(inventory["pipeline"]) != {"published", "news_usage"}:
        raise ValueError("both Chat and News publication owners are required")
    for row in inventory["pipeline"].values():
        if bool(row.get("lease_run_id")) != bool(row.get("lease_expires_at")):
            raise ValueError("inconsistent publisher lease metadata")
        if row.get("lease_run_id") and (not row.get("lease_expires_at") or stamp(row["lease_expires_at"]) > datetime.now(timezone.utc)):
            raise Pending("Chat or News still owns an active publisher lease")


def publication_pair(pipeline: dict, policy: str) -> dict:
    chat, news = pipeline["published"], pipeline["news_usage"]
    for row in (chat, news):
        if (row.get("status") != "succeeded" or not row.get("published_run_id")
                or row.get("scope_policy_version") != policy):
            raise ValueError(f"need successful Chat and News publications under {policy}")
    if news.get("roster_snapshot_run_id") != chat["published_run_id"]:
        raise ValueError("News publication does not reference the current Chat roster")
    return {"policy": policy, "chatPublishedRunId": chat["published_run_id"],
            "newsPublishedRunId": news["published_run_id"],
            "chatDataThrough": stamp(chat["data_through"]).isoformat(),
            "newsDataThrough": stamp(news["data_through"]).isoformat()}


def validate_old_turns(sample: dict, receipt: dict, snapshot: dict) -> dict:
    for key in ("origin", "revision", "chatPublishedRunId", "newsPublishedRunId"):
        if key not in sample or sample[key] != receipt[key]:
            raise ValueError(f"historical turn comparison belongs to another {key}")
    if stamp(sample.get("chatDataThrough")) != stamp(snapshot["chatDataThrough"]):
        raise ValueError("historical turn comparison watermark differs from publication")
    day = date.fromisoformat(sample["dateJst"])
    if day > stamp(snapshot["chatDataThrough"]).astimezone(timezone(timedelta(hours=9))).date():
        raise ValueError("historical employee sample is after the publication watermark")
    if not re.fullmatch(r"[0-9a-f]{64}", str(sample.get("sampleIdHash", ""))):
        raise ValueError("historical turn comparison needs an anonymous employee hash")
    counts = ("verifiedTurns", "readerTurns", "oldPublishedCount", "restoredTurns", "removedRepeatAttempts")
    if any(type(sample.get(key)) is not int or sample[key] < 0 for key in counts):
        raise ValueError("historical turn comparison contains invalid counts")
    if (sample["oldPublishedCount"] < 1 or sample["verifiedTurns"] < 1
            or sample["readerTurns"] != sample["verifiedTurns"]
            or sample["removedRepeatAttempts"] > sample["oldPublishedCount"]
            or sample["oldPublishedCount"] + sample["restoredTurns"] - sample["removedRepeatAttempts"] != sample["readerTurns"]):
        raise ValueError("historical nonzero turns do not reconcile")
    return {key: sample[key] for key in ("dateJst", "sampleIdHash", *counts)}


def verify_frozen_readers(cloud, state: dict, live: dict) -> dict:
    if not state["manifest"].get("firstV2Upgrade"):
        return cloud.validate_data()
    frozen = state["frozenPublication"]
    if publication_pair(live["pipeline"], PREVIOUS_SCOPE_POLICY_VERSION) != frozen:
        raise ValueError("frozen publication changed before resuming the writer")
    receipt = cloud.validate_data(expected_scope_policy=PREVIOUS_SCOPE_POLICY_VERSION)
    require_reader_pair(receipt, frozen)
    return receipt


def require_reader_pair(receipt: dict, snapshot: dict) -> None:
    news = receipt["newsUsage"]
    if (receipt["publishedRunId"] != snapshot["chatPublishedRunId"] or news["publishedRunId"] != snapshot["newsPublishedRunId"]
            or stamp(receipt["dataThrough"]) != stamp(snapshot["chatDataThrough"])
            or stamp(news["dataThrough"]) != stamp(snapshot["newsDataThrough"])):
        raise ValueError("reader queries moved away from the verified publication")


def validate_user_log_download(row, receipt, header, records):
    columns = row.get("selectedColumns")
    if (not isinstance(columns, list) or not 1 < len(columns) < len(USER_LOG_COLUMNS)
            or any(not isinstance(key, str) or key not in USER_LOG_COLUMNS for key in columns)
            or len(set(columns)) != len(columns) or "questionAt" not in columns
            or header != [USER_LOG_COLUMNS[key] for key in columns]):
        raise ValueError("user log CSV headers must match the selected subset in order")
    start, end = row.get("startDate"), row.get("endDate")
    if not all(isinstance(day, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) for day in (start, end)):
        raise ValueError("user log CSV requires Japanese calendar dates")
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if (first > last or row["filename"] != f"monitor_user_logs_{start}_{end}_JST.csv"
            or row.get("publishedRunId") != receipt["chatPublishedRunId"]):
        raise ValueError("user log CSV dates, filename or publication differ from the selection")
    time_column = columns.index("questionAt")
    count = 0
    for record in records:
        if len(record) != len(header):
            raise ValueError("user log CSV contains unselected or missing fields")
        day = datetime.strptime(record[time_column], "%Y-%m-%d %H:%M:%S").date()
        if not first <= day <= last:
            raise ValueError("user log CSV includes a question outside the selected calendar dates")
        count += 1
    if not count or type(row.get("rowCount")) is not int or count != row["rowCount"]:
        raise ValueError("user log CSV row count differs from the export response")


def validate_candidate_downloads(path: Path, manifest: dict, receipt: dict) -> None:
    evidence = load(path)
    origin = receipt["origin"]
    expected = {"gitSha": manifest["gitSha"], "image": manifest["image"], "origin": origin}
    if any(evidence.get(key) != value for key, value in expected.items()):
        raise ValueError("CSV downloads belong to a different candidate image or origin")
    reports = {
        "summary": ("monitor_summary_", {"期間内質問数", "期間内利用日数"}),
        "person": ("monitor_user_", {"セクション", "項目", "値"}),
        "news": ("news-usage-", {"record_type", "active_users"}),
        "user_logs": ("monitor_user_logs_", set()),
    }
    downloads = evidence.get("downloads", {})
    if not isinstance(downloads, dict) or set(downloads) != set(reports):
        raise ValueError("require candidate browser downloads for summary, person, News and user logs")
    job_urls = set()
    for kind, (prefix, headers) in reports.items():
        row = downloads[kind]
        if not isinstance(row, dict):
            raise ValueError(f"{kind} CSV download record is invalid")
        filename = row.get("filename", "")
        if not isinstance(filename, str) or not re.fullmatch(re.escape(prefix) + r"[a-zA-Z0-9_-]+\.csv", filename):
            raise ValueError(f"{kind} CSV attachment filename does not match the report")
        url = row.get("url", "")
        if not isinstance(url, str) or not url.startswith(origin + "/"):
            raise ValueError(f"{kind} CSV did not come from the candidate origin")
        if kind == "news":
            address = urlsplit(url)
            query = parse_qs(address.query, keep_blank_values=True)
            fingerprints = query.get("expected_roster_fingerprint", [])
            if (address.path != "/api/news-usage/report.csv" or address.fragment
                    or query.get("expected_published_run_id") != [receipt["newsPublishedRunId"]]
                    or len(fingerprints) != 1 or not fingerprints[0].strip()):
                raise ValueError("News CSV URL does not identify the accepted publication and roster")
        else:
            if not re.fullmatch(re.escape(origin) + r"/api/export/jobs/export_[0-9a-f]{40}/download", url) or url in job_urls:
                raise ValueError(f"{kind} CSV requires a distinct candidate download job")
            job_urls.add(url)
        downloaded = path.parent / f"candidate-{kind}.csv"
        if (type(row.get("bytes")) is not int or row["bytes"] < 1 or not downloaded.is_file()
                or downloaded.stat().st_size != row["bytes"] or file_digest(downloaded) != row.get("sha256")):
            raise ValueError(f"missing, empty or changed candidate {kind} CSV download")
        try:
            with downloaded.open(encoding="utf-8-sig", newline="") as stream:
                records = csv.reader(stream, strict=True)
                header = next(records, [])
                if kind == "user_logs":
                    validate_user_log_download(row, receipt, header, records)
                elif not headers.issubset(header) or not any(next(records, [])):
                    raise ValueError(f"candidate {kind} attachment lacks the expected CSV report or data")
        except (UnicodeError, csv.Error) as exc:
            raise ValueError(f"candidate {kind} attachment is not a readable CSV") from exc


def validate_acceptance(receipt: dict, manifest: dict, inventory: dict, stage: str, *,
                        frozen_publication: dict | None = None) -> dict | None:
    expected = {"receiptType": "monitor.routine-acceptance.v1", "stage": stage,
                **{key: manifest[key] for key in ("project", "region", "service", "revision", "image", "gitSha", "buildId")}}
    if any(receipt.get(key) != value for key, value in expected.items()):
        raise ValueError("acceptance receipt belongs to a different exact candidate/stage")
    service_status = inventory["service"].get("status", {})
    origins = [row.get("url") for row in service_status.get("traffic", []) if row.get("tag") == "candidate"] if stage in {"candidate-v2", "candidate-software"} else [service_status.get("url")]
    if len(origins) != 1 or not origins[0] or receipt.get("origin") != origins[0]:
        raise ValueError("acceptance origin is not the live candidate/production URL for this stage")
    age = datetime.now(timezone.utc) - stamp(receipt.get("capturedAt"))
    if age < -timedelta(minutes=1) or age > timedelta(minutes=60):
        raise ValueError("real acceptance receipt is stale or future-dated")
    for field in ("authenticatedApiAcceptance", "loggedInBrowserAcceptance", "readOnlyAcceptance"):
        if receipt.get(field) is not True:
            raise ValueError(f"real acceptance is missing {field}")
    if not str(receipt.get("verifiedBy", "")).strip():
        raise ValueError("acceptance operator is missing")
    identity = receipt.get("authenticatedIdentity", {})
    env = {row.get("name"): row.get("value") for row in inventory["revision"]["spec"]["containers"][0].get("env", [])}
    admins = {item.strip().lower() for item in str(env.get("MONITOR_ADMIN_ALLOWLIST", "")).split(",") if item.strip()}
    if (identity.get("source") != "iap" or identity.get("verified") is not True
            or str(identity.get("email", "")).lower() not in admins
            or str(identity.get("email", "")).endswith(".gserviceaccount.com")):
        raise ValueError("real authenticated IAP administrator identity is required")
    artifacts = ["apiEvidence", "browserEvidence"]
    if manifest["protocol"] == SOFTWARE_PROTOCOL:
        artifacts.append("denialEvidence")
    if manifest.get("firstV2Upgrade"):
        artifacts.append("historicalTurnsEvidence")
    if stage == "candidate-software":
        artifacts.append("csvDownloadEvidence")
    for kind in artifacts:
        artifact = receipt.get(kind, {})
        source = Path(artifact.get("path", ""))
        if not source.is_absolute() or not source.is_file() or file_digest(source) != artifact.get("sha256"):
            raise ValueError(f"missing or changed real {kind}")
    statuses = receipt.get("endpointStatus", {})
    for key in ("overview", "regions", "users", "userDetail", "news", "newsCsv", "management"):
        if statuses.get(key) != 200:
            raise ValueError(f"real acceptance missing successful {key}")
    if manifest["protocol"] == SOFTWARE_PROTOCOL:
        if stage == "candidate-software" and inventory["legacyRagRevisions"] and receipt.get("legacyRagIntakePaused") is not True:
            raise ValueError("confirm old document writer intake is paused for this release")
        denied = receipt.get("deniedRequests", {})
        if denied.get("ordinaryEmployee") != 403 or denied.get("unauthenticated") not in {401, 403, "google-sign-in"}:
            raise ValueError("require non-admin and unauthenticated denial evidence on this exact origin")
    for source, key in (("published", "chatPublishedRunId"), ("news_usage", "newsPublishedRunId")):
        if receipt.get(key) != inventory["pipeline"][source].get("published_run_id"):
            raise ValueError("acceptance publication changed; capture a new read-only receipt")
    if stage in {"candidate-v2", "production-v2"} and inventory["pipeline"]["published"].get("scope_policy_version") not in {"summary_role_v1", "summary_department_v2"}:
        raise ValueError("candidate-first proof must read the existing supported publication")
    if stage == "candidate-software":
        validate_candidate_downloads(Path(receipt["csvDownloadEvidence"]["path"]), manifest, receipt)
    if manifest.get("firstV2Upgrade"):
        policy = SCOPE_POLICY_VERSION if stage == "production-software-v3" else PREVIOUS_SCOPE_POLICY_VERSION
        snapshot = publication_pair(inventory["pipeline"], policy)
        sample = load(receipt["historicalTurnsEvidence"]["path"])
        comparison = validate_old_turns(sample, receipt, snapshot)
        anchor = sample.get("oldReaderEvidence", {})
        source = Path(anchor.get("path", ""))
        if not source.is_absolute() or not source.is_file() or file_digest(source) != anchor.get("sha256"):
            raise ValueError("missing or changed old reader baseline evidence")
        old = load(source)
        frozen = frozen_publication or snapshot
        expected = {"origin": service_status.get("url"), "revision": manifest["previousRevision"],
                    "chatPublishedRunId": frozen["chatPublishedRunId"], "newsPublishedRunId": frozen["newsPublishedRunId"],
                    "sampleIdHash": comparison["sampleIdHash"], "dateJst": comparison["dateJst"]}
        if (any(old.get(k) != value for k, value in expected.items())
                or type(old.get("oldPublishedCount")) is not int or old["oldPublishedCount"] != comparison["oldPublishedCount"]
                or stamp(old.get("chatDataThrough")) != stamp(frozen["chatDataThrough"])):
            raise ValueError("old reader baseline does not match the frozen publication or employee counts")
        return {**comparison, "oldReaderEvidenceSha256": anchor["sha256"]}
    return None


class Cloud:
    """Explicit-credential adapter; commands are arrays, never shell strings."""
    def __init__(self, manifest: dict, credential_file: str, evidence_dir: Path):
        from google.oauth2 import service_account
        from google.cloud import bigquery, firestore
        self.m = manifest
        self.evidence_dir = evidence_dir
        self.credential = str(approved_credential_path(credential_file))
        self.credentials = service_account.Credentials.from_service_account_file(self.credential, scopes=["https://www.googleapis.com/auth/cloud-platform"])
        if manifest["actor"] != self.credentials.service_account_email:
            raise ValueError("sync actor must be the actual pinned credential identity")
        self.bq = bigquery.Client(project=PROJECT, credentials=self.credentials)
        self.fs = firestore.Client(project=PROJECT, database="lcs-user-data", credentials=self.credentials)
        self.env = {**os.environ, "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE": self.credential,
                    "GOOGLE_APPLICATION_CREDENTIALS": self.credential, "PYTHONDONTWRITEBYTECODE": "1"}

    def permission_preflight(self) -> dict:
        from google.auth.transport.requests import AuthorizedSession
        session = AuthorizedSession(self.credentials)
        checks = [(f"https://cloudresourcemanager.googleapis.com/v1/projects/{PROJECT}:testIamPermissions", list(PERMISSIONS)),
                  (f"https://iam.googleapis.com/v1/projects/-/serviceAccounts/{self.m['jobServiceAccount']}:testIamPermissions", ["iam.serviceAccounts.actAs"])]
        if self.m["protocol"] == SOFTWARE_PROTOCOL:
            checks += [(f"https://iam.googleapis.com/v1/projects/-/serviceAccounts/{RAG_ACCOUNT}:testIamPermissions", ["iam.serviceAccounts.actAs"])]
            if self.rag_job() is None:
                checks[0][1].append("run.jobs.create")
        for url, required in checks:
            response = session.post(url, json={"permissions": required}, timeout=30)
            if response.status_code != 200 or set(required) - set(response.json().get("permissions", [])):
                raise ValueError("required routine release permissions missing; do not freeze writers")
        return {"checkedAt": now(), "principal": self.credentials.service_account_email, "permissions": sorted({permission for _, required in checks for permission in required})}

    def command(self, args: list[str], *, timeout: int = 60) -> Any:
        try:
            result = subprocess.run(args, env=self.env, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            artifact = self.command_failure(args, exc.stdout, exc.stderr, "timeout")
            raise ValueError(f"provider command timed out; inspect {artifact}") from None
        if result.returncode:
            artifact = self.command_failure(args, result.stdout, result.stderr, result.returncode)
            raise ValueError(f"provider command failed (exit {result.returncode}); inspect {artifact}")
        return json.loads(result.stdout) if result.stdout.strip() else {}

    def command_failure(self, args: list[str], stdout: Any, stderr: Any, outcome: Any) -> Path:
        def redact(value: Any) -> str:
            value = value.decode(errors="replace") if isinstance(value, bytes) else str(value or "")
            value = value.replace(self.credential, "[credential path]")
            value = re.sub(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----", "[redacted private key]", value, flags=re.S)
            value = re.sub(r"(?i)(Bearer\s+|(?:access_token|id_token|refresh_token|private_key)\s*[=:]\s*[\"']?)[^\s\"',}]+", r"\1[redacted]", value)
            return re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b", "[redacted token]", value)
        target = self.evidence_dir / f"provider-failure-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')}.json"
        write_new(target, {"capturedAt": now(), "command": [redact(arg) for arg in args], "outcome": outcome, "stdout": redact(stdout), "stderr": redact(stderr)})
        return target

    def gcloud(self, *args: str, timeout: int = 60) -> Any:
        exe = shutil.which("gcloud") or "gcloud" if os.name == "nt" else "gcloud"
        return self.command([exe, f"--project={PROJECT}", *args, "--format=json", "--quiet"], timeout=timeout)

    def query(self, sql: str) -> list[dict]:
        from google.cloud import bigquery
        result = self.bq.query(sql, location="US", job_config=bigquery.QueryJobConfig(
            maximum_bytes_billed=1_073_741_824, use_query_cache=False)).result(timeout=60)
        return [dict(row.items()) for row in result]

    def rag_job(self) -> dict | None:
        # A denied describe must never be interpreted as permission to create.
        jobs = self.gcloud("run", "jobs", "list", f"--region={REGION}",
                           f"--filter=metadata.name={RAG_JOB}")
        names = [row.get("metadata", {}).get("name") for row in jobs]
        if not names:
            return None
        if names != [RAG_JOB]:
            raise ValueError("unexpected dedicated Job inventory")
        return self.gcloud("run", "jobs", "describe", RAG_JOB, f"--region={REGION}")

    def legacy_rag_revisions(self, service: dict, candidate: dict, *, unfenced: list[str]) -> list[str]:
        from app.material_registration_contract import PAUSABLE_MATERIAL_IMAGE, material_web_revision
        from scripts.release_workloads import BASE_SHA, BASE_IMAGE, RAG_FENCE_ENV, matches_revision_image

        planes = traffic_planes(service, label=SERVICE)
        routable = [item for plane in planes.values() for item in plane if item["tag"] or item["percent"]]
        if not routable:
            raise ValueError("cannot identify every live or tagged document ingress revision")
        legacy = []
        for name in sorted({item["revisionName"] for item in routable}):
            revision = candidate if name == self.m["revision"] else self.gcloud("run", "revisions", "describe", name, f"--region={REGION}")
            spec = revision["spec"]
            containers = spec.get("containers") or []
            container = containers[0] if len(containers) == 1 else {}
            standard_entry = (bool(container) and not any(container.get(k) for k in ("command", "args", "volumeMounts"))
                              and not spec.get("volumes"))
            declared = container.get("image")
            resolved = revision.get("status", {}).get("imageDigest")
            if (standard_entry and revision.get("metadata", {}).get("labels", {}).get("git-sha") == BASE_SHA
                    and matches_revision_image(declared, resolved, BASE_IMAGE)):
                continue  # This exact production reader has no materials routes.
            if standard_entry and matches_revision_image(declared, resolved, self.m["image"]) and has_rag_command_fence(revision):
                continue
            if (name != self.m["revision"] and matches_revision_image(declared, resolved, PAUSABLE_MATERIAL_IMAGE)
                    and material_web_revision(spec, revision["status"])[2]):
                # The promotion preflight separately drains earlier revisions and accepted jobs.
                continue
            if name.startswith(SERVICE + "-fb-"):
                from scripts.csv_rollback import verify_readonly_ingress
                historical = verify_readonly_ingress(self.gcloud, self.m, revision)
                if matches_revision_image(declared, resolved, historical["image"]):
                    continue  # The original recovery Build also identifies readers from an earlier release.
            legacy.append(name)
            markers = [row.get("value") for row in container.get("env", []) if row.get("name") == RAG_FENCE_ENV]
            if not standard_entry or markers not in (["service-lock-v1"], ["service-lock-v2"]):
                unfenced.append(name)
        return legacy

    def rag_activity(self, *, job_exists: bool, rollback: bool = False) -> dict:
        """Read receipt state only. Never claim, wake, or cancel document work."""
        inventory = legacy_work(self.fs, rollback=rollback)
        # The execution listing is scoped to the dedicated Job. Include queued executions
        # that have not started and avoid hiding an old writer behind a numeric limit.
        executions = self.gcloud("run", "jobs", "executions", "list", f"--job={RAG_JOB}", f"--region={REGION}") if job_exists else []
        inventory["unfinishedExecutions"] = sum(not row.get("status", {}).get("completionTime") for row in executions)
        return inventory

    def material_writers(self) -> dict:
        return collect_material_writers(self.gcloud, self.fs, candidate_revision=self.m["revision"],
                                        candidate_image=self.m["image"], rollback_manifest=self.m,
                                        list_operations=lambda: pending_run_operations(self.credentials),
                                        read_job=lambda name: governed_job_read(self.credentials, name))

    def verify_writer_contract(self) -> dict:
        from app.settings import Settings
        from scripts.dry_run_monitor_sql import writer_dry_runs
        from scripts.verify_monitor_data_contract import verify_storage_contract
        news = news_usage_environment()
        settings = Settings(_env_file=None, monitor_project_id=PROJECT, monitor_bq_dataset=DATASET,
                            monitor_bq_location="US", **{key.lower(): value for key, value in news.items()})
        schema = verify_storage_contract(self.bq, f"{PROJECT}.{DATASET}", include_news=True)
        return {"schema": schema, "writerDryRuns": writer_dry_runs(self.bq, settings)}

    def inventory(self) -> dict:
        service = self.gcloud("run", "services", "describe", SERVICE, f"--region={REGION}")
        revision = self.gcloud("run", "revisions", "describe", self.m["revision"], f"--region={REGION}")
        schedulers = validate_schedulers(self.gcloud("scheduler", "jobs", "list", f"--location={REGION}"), self.m)
        pipeline = self.query(f"SELECT * FROM `{PROJECT}.{DATASET}.pipeline_state` WHERE source IN ('published','news_usage')")
        if len(pipeline) != 2:
            raise ValueError("publication owner rows missing or duplicated")
        transfer = self.command(["bq", f"--project_id={PROJECT}", "--location=US", "show", "--transfer_config", "--format=prettyjson", self.m["legacyTransferResource"]])
        definitions = self.dependency_definitions()
        validate_legacy_dependencies(self.m, transfer, definitions)
        software = {}
        if self.m["protocol"] == SOFTWARE_PROTOCOL:
            check_worker(environment_for_revision(revision), project=PROJECT, project_number=self.m["projectNumber"],
                         region=REGION, service=SERVICE, service_account=self.m["webServiceAccount"],
                         credential_file=self.credential)
            rag = self.rag_job()
            unfenced = []
            software = {"ragJob": rag, "ragWork": self.rag_activity(job_exists=rag is not None),
                        "legacyRagRevisions": self.legacy_rag_revisions(service, revision, unfenced=unfenced),
                        "unfencedRagRevisions": unfenced,
                        "iapBackend": read_iap_backend(self.gcloud, self.m["iapAudience"])}
        return {
            **software,
            "capturedAt": now(), "service": service, "revision": revision,
            "iam": self.gcloud("run", "services", "get-iam-policy", SERVICE, f"--region={REGION}"),
            "job": self.gcloud("run", "jobs", "describe", JOB, f"--region={REGION}"),
            "schedulers": schedulers,
            "executions": self.gcloud("run", "jobs", "executions", "list", f"--job={JOB}", f"--region={REGION}", "--limit=100"),
            "writers": self.query(f"SELECT job_id, state FROM `{PROJECT}.region-us.INFORMATION_SCHEMA.JOBS_BY_PROJECT` WHERE creation_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 2 DAY) AND state IN ('PENDING','RUNNING') AND (job_type IN ('LOAD','COPY') OR statement_type IS NULL OR statement_type != 'SELECT') AND ((destination_table.project_id = '{PROJECT}' AND destination_table.dataset_id = '{DATASET}') OR REGEXP_CONTAINS(IFNULL(query,''), r'({PROJECT}[.:])?{DATASET}[.`]'))"),
            "pipeline": {row["source"]: row for row in pipeline},
            "legacyTransfer": transfer, "dependencyDefinitions": definitions,
        }

    def dependency_definitions(self) -> dict:
        evidence = load(self.m["legacyDependencyEvidence"])
        definitions = {}
        for name, expected in evidence["canonicalDependencyClosure"].items():
            if expected["kind"] == "ROUTINE":
                obj = self.bq.get_routine(name)
                definition, kind, schema = obj.body or "", "ROUTINE", []
            else:
                obj = self.bq.get_table(name)
                definition, kind, schema = obj.view_query or "", obj.table_type, [field.name for field in obj.schema]
            definitions[name] = {"kind": kind, "definitionSha256": hashlib.sha256(definition.encode()).hexdigest() if definition else None, "schemaFields": schema}
        return definitions

    def directory(self):
        from app.repositories.user_directory import UserDirectoryRepository
        from app.settings import Settings
        return UserDirectoryRepository(Settings(_env_file=None, monitor_project_id=PROJECT, monitor_firestore_database="lcs-user-data"), client=self.fs)

    def sync_plan(self) -> tuple[Any, dict]:
        from scripts.import_monitor_users import load_roster_plan, _sync_diff
        plan = load_roster_plan(Path(self.m["workbook"]))
        diff = _sync_diff(plan, self.directory().list_users(include_inactive=True, include_deleted=True))
        return plan, diff["summary"]

    def sync(self, expected_digest: str) -> dict:
        from scripts.import_monitor_users import _apply_sync
        plan, _ = self.sync_plan()
        return _apply_sync(plan, directory=self.directory(), actor=self.m["actor"], expected_sync_digest=expected_digest)

    def roster_summary(self) -> dict:
        from app.domain.roster_records import read_canonical_roster_collection
        rows = self.directory().list_users(include_inactive=True, include_deleted=True)
        records = read_canonical_roster_collection(rows)
        if any(record.issues for record in records):
            raise ValueError("roster has unresolved canonical issues")
        current = [r for r in records if r.value.get("is_deleted") is not True]
        return {"total": len(current), "active": sum(r.value["is_active"] is True for r in current),
                "inactive": sum(r.value["is_active"] is False for r in current),
                "deleted": len(records) - len(current),
                "global": sum(r.evaluation.membership.global_enabled for r in current),
                "userMap": sum(r.evaluation.membership.user_map_enabled for r in current)}

    def roster_fingerprint(self) -> str:
        fields = ("roster_id", "name", "email", "area", "area_key", "workplace", "department", "role", "team", "mr_experience", "hire_year", "label_ids", "is_active", "is_deleted")
        rows = []
        for row in self.directory().list_users(include_inactive=True, include_deleted=True):
            value = {key: row.get(key) for key in fields}
            value["label_ids"] = sorted(value["label_ids"] or [])
            rows.append(value)
        return digest(sorted(rows, key=lambda row: row["roster_id"]))

    def validate_data(self, *, expected_scope_policy: str = SCOPE_POLICY_VERSION) -> dict:
        from scripts.verify_monitor_data_contract import verify_data_contract
        return verify_data_contract(self.bq, project=PROJECT, dataset=DATASET, location="US",
                                    git_sha=self.m["gitSha"], image=self.m["image"], expected_news_environment=news_usage_environment(),
                                    expected_scope_policy=expected_scope_policy)

    def publication_runs(self, start: str) -> list[dict]:
        bound = stamp(start).isoformat()
        return self.query(f"SELECT run_id, execution_id, trigger_source, source, status, started_at, finished_at FROM `{PROJECT}.{DATASET}.pipeline_runs` WHERE DATE(started_at) BETWEEN DATE(TIMESTAMP('{bound}')) AND CURRENT_DATE() AND started_at >= TIMESTAMP('{bound}') AND source IN ('published','news_usage') ORDER BY started_at DESC LIMIT 100")

    def logs(self, query: str) -> list[dict]:
        return self.gcloud("logging", "read", query, "--limit=100", "--order=asc")

    def execution_proof(self, name: str, start: str) -> dict:
        name = execution_short_name(name)
        start = stamp(start).isoformat()
        end = now()
        bounded = f'timestamp>="{start}" AND timestamp<="{end}"'
        proof = {
            "capturedAt": end,
            "execution": self.gcloud("run", "jobs", "executions", "describe", name, f"--region={REGION}"),
            "runs": self.publication_runs(start),
            "events": self.logs(f'{bounded} AND resource.type="cloud_run_job" AND resource.labels.project_id="{PROJECT}" AND resource.labels.location="{REGION}" AND resource.labels.job_name="{JOB}" AND labels."run.googleapis.com/execution_name"="{name}" AND jsonPayload.monitor_pipeline_event=true AND jsonPayload.status="succeeded"'),
        }
        return proof


def identities(state: dict) -> tuple[dict, dict]:
    m = state["manifest"]
    shared = {"project": PROJECT, "region": REGION, "intentPayloadSha256": state["intentSha256"],
              "staticContractSha256": state["manifestSha256"], "firestoreDatabase": "lcs-user-data",
              "releaseLockCollection": "monitor_release_locks"}
    return ({**shared, "service": SERVICE, "targetRevision": m["revision"]},
            {**shared, "resourceKey": REFRESH_KEY, "operationKind": "routine-update", "targetKey": m["revision"]})


def own_locks(cloud: Cloud, state: dict, *, acquire: bool = False, recover: bool = False, releasing: bool = False) -> None:
    service, refresh = identities(state)
    for identity, locator, acquire_fn, expected_fn, matches_fn in (
        (service, service_lock_document_id, acquire_release_lock, _expected_lock, _matches_exact_lock),
        (refresh, operation_lock_document_id, acquire_operation_lock, operation_expected, operation_matches),
    ):
        snapshot = cloud.fs.collection("monitor_release_locks").document(locator(identity)).get()
        if snapshot.exists:
            observed = snapshot.to_dict()
            expected = expected_fn(identity)
            if (acquire and identity is service
                    and _validated_tombstone_disposition(observed, expected_owner=expected) == "aborted_pre"):
                # The CAS owner checks again and rejects reusing the retired intent.
                acquire_fn(cloud.fs, identity)
                continue
            if not matches_fn(observed, expected):
                raise ValueError("release lock belongs to a different intent")
            if acquire and not recover:
                raise ValueError("release intent is already active; explicit recovery required")
        elif acquire:
            acquire_fn(cloud.fs, identity)
        elif not releasing:
            raise ValueError("required release lock is missing")


def check_invariant(state: dict, live: dict, *, reader_promoted: bool, new_job: bool) -> None:
    m, base = state["manifest"], state["baseline"]
    _validate_revision(live["revision"], project=PROJECT, region=REGION, service=SERVICE,
                       target_revision=m["revision"], image=m["image"], git_sha=m["gitSha"],
                       build_id=m["buildId"], service_account=m["webServiceAccount"])
    require_reconciled_ready(live["revision"], label="target revision")
    if m["protocol"] == SOFTWARE_PROTOCOL:
        verify_web_environment(live["revision"], m)
        verify_ingress(live["service"], live["iam"], m["iapAudience"], live.get("iapBackend"))
        if "update-rag-job" in state["completedStages"]:
            verify_rag_job(live["ragJob"], m["image"])
        elif state.get("pendingStage") != "update-rag-job" and job_spec(live.get("ragJob") or {}, omit_image=False) != job_spec(base.get("ragJob") or {}, omit_image=False):
            raise ValueError("dedicated document Job changed outside its release stage")
    expected = [{"revisionName": m["revision"] if reader_promoted else m["previousRevision"], "percent": 100}]
    if allocation(live["service"]) != expected:
        raise ValueError("production allocation drift; refusing traffic mutation or rollback")
    require_exact_tagged_revision(traffic_planes(live["service"], label="Monitor service"), label="candidate", tag="candidate", revision=m["revision"], percent=100 if reader_promoted else 0)
    if service_config(live["service"]) != service_config(base["service"]) or _iam(live["iam"]) != _iam(base["iam"]):
        raise ValueError("service configuration or IAM drift")
    if job_spec(live["job"], omit_image=True) != job_spec(base["job"], omit_image=True):
        raise ValueError("refresh Job changed beyond its image")
    expected_image = m["image"] if new_job else job_image(base["job"])
    validate_refresh_job(live["job"], expected_image=expected_image,
                         expected_service_account=m["jobServiceAccount"], project_id=PROJECT,
                         dataset_id=DATASET, location="US", source_service="lcs-rag-app",
                         timeout_minutes=30, expected_news_environment=news_usage_environment())
    if (m["protocol"] == SOFTWARE_PROTOCOL
            and live["legacyTransfer"].get("updateTime") != base["legacyTransfer"].get("updateTime")):
        raise ValueError("the retired DTS was modified during the software release")
    if transfer_contract(live["legacyTransfer"]) != transfer_contract(base["legacyTransfer"]):
        raise ValueError("legacy DTS changed during a routine release")
    validate_legacy_dependencies(m, live["legacyTransfer"], live["dependencyDefinitions"])
    if live["schedulers"][LEGACY_SCHEDULER]["state"] != "PAUSED":
        raise ValueError("the retired legacy Scheduler must remain paused")
    for name, scheduler in live["schedulers"].items():
        if scheduler_contract(scheduler) != scheduler_contract(base["schedulers"][name]):
            raise ValueError("Scheduler configuration drift")


def confirmation(state: dict, stage: str) -> str:
    return f"{PROJECT}/{SERVICE}/{state['manifest']['revision']}:{stage}:{state['manifestSha256']}"


def prepare(manifest: dict, cloud: Cloud, directory: Path) -> dict:
    manifest_contract(manifest)
    verify_operator_source(manifest["gitSha"])
    build = cloud.gcloud("builds", "describe", manifest["buildId"], f"--region={REGION}")
    if (build.get("id") != manifest["buildId"] or build.get("status") != "SUCCESS"
            or build.get("substitutions", {}).get("COMMIT_SHA") != manifest["gitSha"]):
        raise ValueError("exact candidate Build has not succeeded")
    image_digest = manifest["image"].rsplit("@", 1)[1]
    source = build.get("sourceProvenance", {}).get("resolvedGitSource", {})
    if source.get("url") != "https://github.com/Aoki-311/oura_navi_monitor.git" or source.get("revision") != manifest["gitSha"]:
        raise ValueError("Build resolved source does not prove the exact repository and Git SHA")
    repository = manifest["image"].split("@", 1)[0]
    images = [row for row in build.get("results", {}).get("images", [])
              if row.get("name") in {repository, f"{repository}:{manifest['gitSha']}"}]
    if len(images) != 1 or images[0].get("digest") != image_digest:
        raise ValueError("Build result does not prove the unique candidate image digest")
    live = cloud.inventory()
    verify_candidate(service=live["service"], revision=live["revision"], expected_project_id=PROJECT,
                     expected_project_number=manifest["projectNumber"], expected_region=REGION,
                     expected_service=SERVICE, expected_image=manifest["image"], expected_revision=manifest["revision"],
                     expected_service_account=manifest["webServiceAccount"], expected_git_sha=manifest["gitSha"],
                     candidate_tag="candidate", expected_news_environment=news_usage_environment())
    if live["schedulers"][SCHEDULER]["state"] != "ENABLED" or live["schedulers"][LEGACY_SCHEDULER]["state"] != "PAUSED":
        raise ValueError("routine release requires the established canonical Scheduler and paused legacy trigger")
    state = {"protocol": manifest["protocol"], "manifest": manifest, "manifestSha256": digest(manifest),
             "baseline": live, "createdAt": now(), "completedStages": [], "pendingStage": None,
             "evidenceDir": str(directory.resolve()), "build": build,
             "controllerCodeSha256": file_digest(__file__)}
    state["intentSha256"] = digest({key: state[key] for key in ("protocol", "manifestSha256", "baseline", "createdAt")})
    check_invariant(state, live, reader_promoted=False, new_job=False)
    if manifest["protocol"] == SOFTWARE_PROTOCOL:
        policy = PREVIOUS_SCOPE_POLICY_VERSION if manifest.get("firstV2Upgrade") else SCOPE_POLICY_VERSION
        publication_pair(live["pipeline"], policy)
        if live["ragJob"] is None:
            require_idle_rag(live["ragWork"])
        if manifest.get("firstV2Upgrade"):
            verify_previous_reader(cloud.gcloud, manifest)
        state["writerContract"] = cloud.verify_writer_contract()
    else:
        state["initialRoster"] = cloud.roster_summary()
        state["initialLabelsSha256"] = digest(cloud.directory().list_labels(include_inactive=True))
    state["permissionPreflight"] = cloud.permission_preflight()
    write_new(directory / "routine-state.json", state)
    return state


def run_stage(cloud: Cloud, state: dict, path: Path, args: argparse.Namespace) -> None:
    stage, m = args.stage, state["manifest"]
    done = state["completedStages"]
    if stage in done:
        raise ValueError("stage already complete; do not repeat its mutations")
    software = m["protocol"] == SOFTWARE_PROTOCOL
    stages = SOFTWARE_STAGES if software else STAGES
    if stage != stages[len(done)]:
        raise ValueError("stage is out of order")
    if state.get("pendingStage") and (state["pendingStage"] != stage or not args.recover):
        raise ValueError("interrupted stage requires explicit --recover")
    if args.confirm != confirmation(state, stage) and args.apply:
        raise ValueError("exact stage confirmation required")
    manifest_contract(m)
    if state.get("controllerCodeSha256") != file_digest(__file__):
        raise ValueError("routine controller changed after planning")
    verify_operator_source(m["gitSha"])
    live = cloud.inventory()
    promoted = "promote-reader" in done
    new_job = "update-job" in done
    # Recovery recognises only the recorded stage's exact post-state. No old
    # image or old-reader restoration is offered after data work has begun.
    if args.recover and stage == "promote-reader" and allocation(live["service"]) == [{"revisionName": m["revision"], "percent": 100}]:
        promoted = True
    if args.recover and stage == "update-job" and job_image(live["job"]) == m["image"]:
        new_job = True
    check_invariant(state, live, reader_promoted=promoted, new_job=new_job)
    if stage != "freeze":
        own_locks(cloud, state, releasing=bool(stage == "complete" and args.recover and state.get("finalVerifiedAt")))
    if stage not in {"freeze", "complete", "restore-schedulers"}:
        validate_quiescence(live)
    # Promotion lists every active request, execution, legacy command and lease
    # together. A presence-only legacy check would hide the rest of the list.
    if software and stage not in {"freeze", "promote-reader"} and not (stage == "complete" and state.get("finalVerifiedAt")):
        require_idle_rag(live["ragWork"])
    if "sync-roster" in done:
        if (cloud.roster_summary() != m["expectedRoster"] or cloud.roster_fingerprint() != state.get("syncedRosterSha256")
                or digest(cloud.directory().list_labels(include_inactive=True)) != state["initialLabelsSha256"]):
            raise ValueError("roster metadata or labels changed after the approved sync")
    acceptance_stage = {"freeze": "candidate-v2", "promote-reader": "candidate-v2", "update-job": "production-v2", "verify-v3": "production-v3"}.get(stage)
    if software:
        acceptance_stage = {"freeze": "candidate-software", "promote-reader": "candidate-software",
                            "update-job": "production-software", "verify-readers": "production-software"}.get(stage)
    if m.get("firstV2Upgrade") and stage == "complete":
        acceptance_stage = "production-software-v3"
    if m.get("firstV2Upgrade") and not promoted and stage in {"freeze", "promote-reader"}:
        verify_previous_reader(cloud.gcloud, m)
    if m.get("firstV2Upgrade") and "freeze" in done and not state.get("restoredAt"):
        if publication_pair(live["pipeline"], PREVIOUS_SCOPE_POLICY_VERSION) != state["frozenPublication"]:
            raise ValueError("frozen publication changed before resuming the writer")
    if acceptance_stage:
        if not args.acceptance_receipt:
            raise ValueError("this stage requires a fresh real API/browser acceptance receipt")
        receipt = load(args.acceptance_receipt)
        sample = validate_acceptance(receipt, m, live, acceptance_stage,
                                     frozen_publication=state.get("frozenPublication"))
        if sample is not None and "freeze" in done and sample != state["historicalTurnComparison"]:
            raise ValueError("historical employee comparison changed after freezing")
    sync_summary = None
    if stage == "sync-roster":
        _, sync_summary = cloud.sync_plan()
        counts, scopes = sync_summary["resultingRosterCounts"], sync_summary["resultingScopeCounts"]
        proposed = {"total": counts["registered"], "active": counts["active"], "inactive": counts["inactive"], "deleted": counts["deleted"], "global": scopes["global"], "userMap": scopes["user_map"]}
        if proposed != m["expectedRoster"]:
            raise ValueError("proposed roster counts differ from the approved manifest; no sync writes made")
        if args.apply and args.expected_sync_digest != sync_summary["syncDigest"]:
            raise ValueError("sync plan changed; obtain and confirm the current digest")
    unfenced = live["unfencedRagRevisions"] if software else []
    if unfenced and stage != "promote-reader":
        raise Pending("retire old writable document ingress before proceeding: " + ", ".join(unfenced))
    if stage == "freeze" and software and live["ragJob"] is None:
        require_idle_rag(live["ragWork"])
    if not args.apply:
        if stage == "promote-reader":
            require_material_cutover(cloud.material_writers() | {"unfencedRagRevisions": unfenced})
        print(json.dumps({"mode": "plan", "stage": stage, "requiredConfirmation": confirmation(state, stage), "syncPlan": sync_summary}, ensure_ascii=False))
        return
    if not state.get("pendingStage"):
        state["pendingStage"] = stage
        state["stageStartedAt"] = now()
        save_state(path, state)
    if args.acceptance_receipt:
        state.setdefault("acceptance", {})[acceptance_stage] = load(args.acceptance_receipt)
        save_state(path, state)
    if stage == "freeze":
        if software:
            state["writerContract"] = cloud.verify_writer_contract()
        state["permissionPreflight"] = cloud.permission_preflight()
        save_state(path, state)
        own_locks(cloud, state, acquire=True, recover=args.recover)
        # Recheck after both locks; a prior operator must not slip through the
        # gap between the preflight and CAS acquisition.
        live = cloud.inventory()
        check_invariant(state, live, reader_promoted=False, new_job=False)
        if software and live["unfencedRagRevisions"]:
            raise Pending("old writable document ingress appeared after locking; retire it before resuming")
        if software and live["ragJob"] is None:
            require_idle_rag(live["ragWork"])
        for name, original in state["baseline"]["schedulers"].items():
            current = live["schedulers"][name]
            if original["state"] == "PAUSED" and current["state"] != "PAUSED":
                raise ValueError("an originally paused Scheduler was enabled")
            if original["state"] == "ENABLED" and current["state"] == "ENABLED":
                cloud.gcloud("scheduler", "jobs", "pause", name, f"--location={REGION}")
        live = cloud.inventory()
        validate_quiescence(live)
        if software:
            require_idle_rag(live["ragWork"])
            if m.get("firstV2Upgrade"):
                state["historicalTurnComparison"] = validate_acceptance(receipt, m, live, acceptance_stage)
                state["frozenPublication"] = publication_pair(live["pipeline"], PREVIOUS_SCOPE_POLICY_VERSION)
    elif stage == "update-rag-job":
        prior = live.get("ragJob")
        if prior is None and state["baseline"].get("ragJob") is not None:
            raise ValueError("existing document Job disappeared outside this release")
        if job_spec(prior or {}) != job_spec(state["baseline"].get("ragJob") or {}) and not args.recover:
            raise ValueError("dedicated document Job changed before update")
        accepted = False
        if args.recover and prior:
            try:
                verify_rag_job(prior, m["image"])
                accepted = True
            except ValueError:
                if job_spec(prior, omit_image=False) != job_spec(state["baseline"].get("ragJob") or {}, omit_image=False):
                    raise ValueError("dedicated Job differs from both baseline and target")
        if not accepted:
            cloud.gcloud(*rag_deploy_arguments(prior is None, m["image"]))
        live = cloud.inventory()
        require_idle_rag(live["ragWork"])
        state["ragJobReceipt"] = verify_rag_job(live["ragJob"], m["image"])
    elif stage == "promote-reader":
        # Use current topology under our service lock on both initial promotion
        # and recovery. Earlier plan/build receipts cannot attest current workers.
        state["materialWriterPreflight"] = cloud.material_writers() | {"unfencedRagRevisions": unfenced}
        save_state(path, state)
        require_material_cutover(state["materialWriterPreflight"])
        if not promoted:
            cloud.gcloud("run", "services", "update-traffic", SERVICE, f"--region={REGION}", f"--to-revisions={m['revision']}=100")
        live = cloud.inventory()
        check_invariant(state, live, reader_promoted=True, new_job=False)
    elif stage == "update-job":
        if not new_job:
            cloud.gcloud("run", "jobs", "update", JOB, f"--region={REGION}", f"--image={m['image']}")
        live = cloud.inventory()
        check_invariant(state, live, reader_promoted=True, new_job=True)
    elif stage == "sync-roster":
        state["syncReceipt"] = cloud.sync(args.expected_sync_digest)
        if cloud.roster_summary() != m["expectedRoster"]:
            raise ValueError("live roster counts differ from the approved plan")
        if digest(cloud.directory().list_labels(include_inactive=True)) != state["initialLabelsSha256"]:
            raise ValueError("label catalog changed; this routine update does not modify labels")
        state["syncedRosterSha256"] = cloud.roster_fingerprint()
    elif stage == "refresh":
        if args.execution_name:
            if not args.recover or state.get("refreshExecution"):
                raise ValueError("execution selection is only for ambiguous submission recovery")
            state["refreshExecution"] = execution_short_name(args.execution_name)
            save_state(path, state)
        if not state.get("refreshExecution"):
            if args.recover:
                raise ValueError("submission outcome unknown; supply the exact verified --execution-name")
            execution = cloud.gcloud("run", "jobs", "execute", JOB, f"--region={REGION}",
                                     "--args=-m,app.jobs.refresh_analytics,--apply,--trigger-source,manual", "--async")
            state["refreshExecution"] = execution.get("metadata", {}).get("name") or execution.get("name")
            save_state(path, state)
            raise Pending("refresh submitted; resume this stage after execution readback")
        proof = cloud.execution_proof(state["refreshExecution"], state["stageStartedAt"])
        validate_publication_proof(proof, m, live, start=state["stageStartedAt"], trigger="manual", creator=m["actor"])
        state["refreshExecutionReadback"] = proof
        state["dataReceipt"] = cloud.validate_data()
    elif stage == "verify-readers":
        state["dataReceipt"] = verify_frozen_readers(cloud, state, live)
    elif stage == "verify-v3":
        if cloud.roster_summary() != m["expectedRoster"]:
            raise ValueError("roster changed after sync")
        state["dataReceipt"] = cloud.validate_data()
        if live["pipeline"]["published"].get("scope_policy_version") != SCOPE_POLICY_VERSION:
            raise ValueError("Chat current publication is missing")
        if live["pipeline"]["news_usage"].get("scope_policy_version") != SCOPE_POLICY_VERSION:
            raise ValueError("News current publication is missing")
        if live["pipeline"]["news_usage"].get("roster_snapshot_run_id") != live["pipeline"]["published"].get("published_run_id"):
            raise ValueError("News is not bound to the current Chat v3 roster")
    elif stage == "restore-schedulers":
        if not state.get("restoredAt"):
            validate_quiescence(live)
        for name, original in state["baseline"]["schedulers"].items():
            if original["state"] == "PAUSED" and live["schedulers"][name]["state"] != "PAUSED":
                raise ValueError("an originally paused Scheduler was enabled")
        if not software and cloud.roster_summary() != m["expectedRoster"]:
            raise ValueError("roster changed before Scheduler restoration")
        hourly_resumed = live["schedulers"][SCHEDULER]["state"] == "ENABLED"
        if not (m.get("firstV2Upgrade") and state.get("restoredAt") and hourly_resumed):
            state["dataReceipt"] = verify_frozen_readers(cloud, state, live)
        # A prior resume can have succeeded despite a lost response. The original
        # read receipt was persisted before it; the next proof is the natural v3 run.
        if not state.get("restoredAt"):
            state["restoredAt"] = now()
            save_state(path, state)
        for name, original in state["baseline"]["schedulers"].items():
            if original["state"] == "ENABLED" and live["schedulers"][name]["state"] == "PAUSED":
                cloud.gcloud("scheduler", "jobs", "resume", name, f"--location={REGION}")
        live = cloud.inventory()
        for name, original in state["baseline"]["schedulers"].items():
            if live["schedulers"][name]["state"] != original["state"]:
                raise ValueError("Scheduler restoration readback failed")
    elif stage == "complete":
        if not args.natural_evidence:
            raise Pending("one natural scheduled success must be independently verified")
        # Implemented below using the existing Scheduler provenance owner.
        if m.get("firstV2Upgrade"):
            current = publication_pair(live["pipeline"], SCOPE_POLICY_VERSION)
            frozen = state["frozenPublication"]
            for source in ("chat", "news"):
                if (current[source + "PublishedRunId"] == frozen[source + "PublishedRunId"]
                        or stamp(current[source + "DataThrough"]) <= stamp(frozen[source + "DataThrough"])):
                    raise ValueError("first natural v3 publication must advance both release watermarks")
        state["naturalProof"] = validate_natural(cloud, state, live, load(args.natural_evidence))
        state["dataReceipt"] = cloud.validate_data()
        if m.get("firstV2Upgrade"):
            require_reader_pair(state["dataReceipt"], current)
        if not software and cloud.roster_summary() != m["expectedRoster"]:
            raise ValueError("final roster differs from the approved plan")
        for name, original in state["baseline"]["schedulers"].items():
            if live["schedulers"][name]["state"] != original["state"]:
                raise ValueError("final Scheduler state drift")
        if software and not state.get("finalVerifiedAt"):
            if live["legacyRagRevisions"]:
                raise Pending("legacy document ingress is still routable: " + ", ".join(live["legacyRagRevisions"]))
            state["finalRagDrain"] = cloud.rag_activity(job_exists=live["ragJob"] is not None)
            require_idle_rag(state["finalRagDrain"])
        state["finalVerifiedAt"] = now()
        save_state(path, state)
        service, refresh = identities(state)
        release_operation_lock(cloud.fs, refresh)
        release_release_lock(cloud.fs, service)
    state["completedStages"].append(stage)
    state["pendingStage"] = None
    state.pop("lastError", None)
    state.setdefault("stageReceipts", {})[stage] = {"completedAt": now(), "inventorySha256": digest(live)}
    save_state(path, state)
    write_new(path.parent / f"{len(state['completedStages']):02d}-{stage}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')}.json", live)
    print(json.dumps({"status": "complete", "stage": stage, "state": str(path)}))


def execution_short_name(value: str) -> str:
    # Only the immutable child of this exact Job can be selected for recovery.
    full = str(value)
    short = full.rsplit("/", 1)[-1]
    allowed = {short, f"projects/{PROJECT}/locations/{REGION}/jobs/{JOB}/executions/{short}", f"namespaces/{PROJECT}/executions/{short}"}
    if full not in allowed or not re.fullmatch(rf"{JOB}-[a-z0-9]+", short):
        raise ValueError("execution is not an exact child of the refresh Job")
    return short


def validate_publication_proof(proof: dict, manifest: dict, inventory: dict, *, start: str, trigger: str, creator: str) -> str:
    from scripts.scheduler_execution_provenance import _execution_creator
    from scripts.validate_refresh_job import _container
    execution = proof["execution"]
    metadata, status = execution.get("metadata", {}), execution.get("status", execution)
    name = execution_short_name(execution.get("name") or metadata.get("name", ""))
    if metadata.get("labels", {}).get("run.googleapis.com/job") != JOB or _execution_creator(execution) != creator:
        raise ValueError("execution job/creator identity does not match this stage")
    created = stamp(metadata.get("creationTimestamp") or execution.get("createTime"))
    if created < stamp(start) or created > stamp(proof["capturedAt"]):
        raise ValueError("execution is outside this release stage")
    if not status.get("completionTime"):
        raise Pending("refresh execution is not terminal")
    validate_refresh_execution(execution, expected_image=manifest["image"], expected_service_account=manifest["jobServiceAccount"], require_terminal_success=True)
    if _container(execution).get("args") != ["-m", "app.jobs.refresh_analytics", "--apply", "--trigger-source", trigger]:
        raise ValueError("execution arguments do not match the bounded refresh stage")
    chat, news = inventory["pipeline"]["published"], inventory["pipeline"]["news_usage"]
    if any(row.get("status") != "succeeded" or row.get("scope_policy_version") != SCOPE_POLICY_VERSION for row in (chat, news)):
        raise ValueError("both current publications must be successful current-policy snapshots")
    if news.get("roster_snapshot_run_id") != chat.get("published_run_id"):
        raise ValueError("News publication is not bound to the current Chat roster")
    for source, pointer in (("published", chat), ("news_usage", news)):
        runs = [row for row in proof["runs"] if row.get("source") == source and row.get("run_id") == pointer.get("published_run_id")]
        if len(runs) != 1 or runs[0].get("status") != "succeeded" or runs[0].get("trigger_source") != trigger or stamp(runs[0]["started_at"]) < created:
            raise ValueError("current publication has no exact successful run in this execution window")
        # News's current runtime uses local-UUID. Its Cloud Run stdout binds
        # that run to the immutable execution; do not invent an execution ID.
        if source == "published" and runs[0].get("execution_id", "").rsplit("/", 1)[-1] != name:
            raise ValueError("Chat publication belongs to a different execution")
    events = []
    for event in proof["events"]:
        payload, resource = event.get("jsonPayload", {}), event.get("resource", {})
        labels = resource.get("labels", {})
        if (resource.get("type") == "cloud_run_job" and labels.get("project_id") == PROJECT
                and labels.get("location") == REGION and labels.get("job_name") == JOB
                and event.get("labels", {}).get("run.googleapis.com/execution_name") == name
                and payload.get("monitor_pipeline_event") is True and payload.get("status") == "succeeded"
                and payload.get("runId") == chat.get("published_run_id")
                and payload.get("newsUsage", {}).get("status") == "succeeded"
                and payload.get("newsUsage", {}).get("publishedRunId") == news.get("published_run_id")
                and payload.get("newsUsage", {}).get("rosterSnapshotRunId") == chat.get("published_run_id")
                and created <= stamp(event.get("timestamp")) <= stamp(proof["capturedAt"])
                and event.get("insertId")):
            events.append(event)
    if len(events) != 1:
        raise ValueError("one exact execution success log must bind Chat and News publications")
    return name


def release_refresh_proof(receipt: dict, pipeline: dict, *, image: str, invoker: str, writer: str,
                          execution: str | None = None, restored_at: str | None = None,
                          history_invoker: str | None = None) -> dict:
    """Recompute the proof from Cloud records; only a new v3 run can complete a release."""
    from scripts.collect_legacy_pause_evidence import verify_scheduler_dispatch
    from scripts.scheduler_execution_provenance import validate_natural_refreshes

    verify_scheduler_dispatch(receipt["raw"], receipt["raw"]["executions"], check_source=True)
    verified = validate_natural_refreshes(
        receipt, project=PROJECT, region=REGION, job=JOB, scheduler=SCHEDULER,
        scheduler_service_account=invoker, expected_job_uri=JOB_URI, expected_image=image,
        expected_job_service_account=writer, expected_count=1 if execution else 3,
        allow_history=True, history_invoker=history_invoker,
    )
    current = receipt["latestPublication"]
    policy = SCOPE_POLICY_VERSION if execution else current["published"].get("scope_policy_version")
    if policy not in (PREVIOUS_SCOPE_POLICY_VERSION, V3_SCOPE_POLICY_VERSION, SCOPE_POLICY_VERSION):
        raise ValueError("unsupported production publication policy")
    if publication_pair(pipeline, policy) != publication_pair(current, policy):
        raise ValueError("publication changed between release inventory and natural proof")
    last = verified["runs"][-1]
    created, captured = stamp(last["created_at"]), stamp(receipt["capturedAt"])
    # Once the following tick is due, require that newer successful publication.
    from app.refresh_policy import REFRESH_POLICY
    tick = created.replace(minute=int(REFRESH_POLICY.scheduler_cron.split()[0]), second=0, microsecond=0)
    if captured >= tick + timedelta(minutes=REFRESH_POLICY.cadence_minutes):
        raise ValueError("a later hourly refresh is due; wait for its publication")
    if execution and (last["execution_id"] != execution or not restored_at
                      or stamp(receipt["raw"]["starts"][0]["jsonPayload"]["scheduledTime"]) < stamp(restored_at)):
        raise ValueError("selected execution must follow Scheduler restoration")
    return verified


def validate_natural(cloud: Cloud, state: dict, inventory: dict, evidence: dict) -> dict:
    """The operator selects one execution. Source records always come from production."""
    from scripts.collect_legacy_pause_evidence import collect
    if set(evidence) != {"executionName"}:
        raise ValueError("natural evidence selects exactly one executionName; proof is fetched live")
    name = execution_short_name(evidence["executionName"])
    m = state["manifest"]
    history_invoker = m["schedulerAccounts"].get(HISTORY_SCHEDULER)
    observed = collect(cloud.credential, expected_image=m["image"], release_execution=name, release_mode=True,
                       history_invoker=history_invoker, restored_at=state["restoredAt"])
    release_refresh_proof(observed, inventory["pipeline"], image=m["image"], invoker=m["schedulerAccounts"][SCHEDULER],
                          writer=m["jobServiceAccount"], execution=name, restored_at=state["restoredAt"],
                          history_invoker=history_invoker)
    return observed


def preflight_schedulers(credential: str) -> dict:
    """Read only the production schedules, immutable execution records and publication pointers."""
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account
    from scripts.collect_legacy_pause_evidence import collect, get_json, RUNTIME_ACCOUNT, SCHEDULER_ACCOUNT
    from scripts.monitor_legacy_dts import DTS

    credentials = service_account.Credentials.from_service_account_file(
        approved_credential_path(credential), scopes=["https://www.googleapis.com/auth/cloud-platform"])
    with AuthorizedSession(credentials) as http:
        old = require_retired_transfer(get_json(http, DTS))
        rows, params = [], {"pageSize": 100}
        while True:
            page = get_json(http, f"https://cloudscheduler.googleapis.com/v1/projects/{PROJECT}/locations/{REGION}/jobs", params)
            rows.extend(page.get("jobs", []))
            if not page.get("nextPageToken"):
                break
            params["pageToken"] = page["nextPageToken"]
    accounts = {SCHEDULER: SCHEDULER_ACCOUNT, LEGACY_SCHEDULER: RUNTIME_ACCOUNT}
    if any(r["name"].rsplit("/", 1)[-1] == HISTORY_SCHEDULER for r in rows):
        accounts[HISTORY_SCHEDULER] = SCHEDULER_ACCOUNT
    schedules = validate_schedulers(rows, {"schedulerAccounts": accounts})
    if schedules[LEGACY_SCHEDULER]["state"] != "PAUSED" or schedules[SCHEDULER]["state"] != "ENABLED":
        raise ValueError("preflight requires paused legacy trigger and enabled hourly Scheduler")
    receipt = collect(credential, release_mode=True, history_invoker=accounts.get(HISTORY_SCHEDULER))
    matched = release_refresh_proof(receipt, receipt["latestPublication"], image=receipt["image"],
                                    invoker=SCHEDULER_ACCOUNT, writer=RUNTIME_ACCOUNT, history_invoker=accounts.get(HISTORY_SCHEDULER))
    return {"stage": "preflight-schedulers", "capturedAt": receipt["capturedAt"],
            "retiredTransfer": {"name": TRANSFER, **old}, "schedulerStates": {n: r["state"] for n, r in schedules.items()},
            "publicationPolicy": receipt["latestPublication"]["published"]["scope_policy_version"],
            "publications": matched, "sourceEvidence": receipt}



def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    plan = sub.add_parser("plan", aliases=["roster-migration-plan"])
    plan.add_argument("--manifest", required=True, type=Path)
    plan.add_argument("--evidence-dir", required=True, type=Path)
    plan.add_argument("--credential-file", required=True)
    for action, stages in (("step", SOFTWARE_STAGES), ("roster-migration-step", STAGES)):
        step = sub.add_parser(action)
        step.add_argument("--state", required=True, type=Path)
        step.add_argument("--stage", required=True, choices=stages)
        step.add_argument("--apply", action="store_true")
        step.add_argument("--confirm", default="")
        step.add_argument("--recover", action="store_true")
        step.add_argument("--acceptance-receipt", type=Path)
        step.add_argument("--natural-evidence", type=Path)
        step.add_argument("--credential-file", required=True)
        if action == "roster-migration-step":
            step.add_argument("--expected-sync-digest", default="")
            step.add_argument("--execution-name", default="")
    rollback = sub.add_parser("rag-rollback-check", help="read-only compatibility check before a reservation-unaware rollback")
    rollback.add_argument("--manifest", required=True, type=Path)
    rollback.add_argument("--credential-file", required=True)
    rollback.add_argument("--evidence-dir", required=True, type=Path)
    check = sub.add_parser("preflight-schedulers", help="read-only production scheduler and publication check before building")
    check.add_argument("--credential-file", required=True)
    check.add_argument("--evidence-dir", required=True, type=Path)
    args = parser.parse_args()
    if args.action == "preflight-schedulers":
        receipt_path = args.evidence_dir / "release-scheduler-preflight.json"
        if not args.evidence_dir.is_dir() or receipt_path.exists():
            raise ValueError("use an existing evidence directory and a new scheduler receipt")
        receipt = preflight_schedulers(args.credential_file)
        with receipt_path.open("x", encoding="utf-8") as handle:
            json.dump(receipt, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        print(json.dumps({k: v for k, v in receipt.items() if k != "sourceEvidence"}))
        return 0
    if args.action == "rag-rollback-check":
        manifest = load(args.manifest)
        if manifest.get("protocol") != SOFTWARE_PROTOCOL or not args.evidence_dir.is_dir():
            raise ValueError("require the software release manifest and existing evidence directory")
        manifest_contract(manifest)
        verify_operator_source(manifest["gitSha"])
        cloud = Cloud(manifest, args.credential_file, args.evidence_dir)
        activity = cloud.rag_activity(job_exists=cloud.rag_job() is not None, rollback=True)
        print(json.dumps({"capturedAt": now(), "ragWork": activity}))
        require_idle_rag(activity, rollback=True)
        return 0
    protocol = PROTOCOL if args.action.startswith("roster-migration-") else SOFTWARE_PROTOCOL
    if args.action in {"plan", "roster-migration-plan"}:
        if not args.evidence_dir.is_dir():
            raise ValueError("use the already prepared external evidence directory")
        manifest = manifest_contract(load(args.manifest))
        if manifest["protocol"] != protocol:
            raise ValueError("release manifest belongs to a different workflow")
        state = prepare(manifest, Cloud(manifest, args.credential_file, args.evidence_dir), args.evidence_dir)
        print(json.dumps({"mode": "plan", "state": str(args.evidence_dir / 'routine-state.json'), "nextStage": "freeze", "requiredConfirmation": confirmation(state, "freeze")}))
        return 0
    path = args.state.resolve()
    with _exclusive_process_lock(path.with_suffix(".process-lock")):
        state = load(path)
        if state.get("protocol") != protocol or state["manifest"].get("protocol") != protocol or digest(state["manifest"]) != state.get("manifestSha256"):
            raise ValueError("routine state integrity failed")
        expected_intent = digest({key: state[key] for key in ("protocol", "manifestSha256", "baseline", "createdAt")})
        if state.get("intentSha256") != expected_intent:
            raise ValueError("routine baseline integrity failed")
        try:
            run_stage(Cloud(state["manifest"], args.credential_file, path.parent), state, path, args)
        except (ValueError, TimeoutError, subprocess.TimeoutExpired) as exc:
            if args.apply and state.get("pendingStage"):
                state["lastError"] = str(exc)
                save_state(path, state)
            raise
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Pending as exc:
        print(json.dumps({"status": "pending", "reason": str(exc)}))
        raise SystemExit(3)
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"status": "stopped", "reason": str(exc)}))
        raise SystemExit(2)
