"""Pause the reviewed production Monitor transfer while the existing reader stays live.

Only the DTS disabled field is mutable through this entry point. The local intent
survives a lost PATCH response. Finish observation after a new linked chat and
News publication and at least 45 minutes of unchanged retired tables.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

if os.name == "nt":
    import msvcrt
else:
    import fcntl


@contextmanager
def _exclusive_blocking_lock(path: Path):
    with path.open("a+") as lock:
        if os.name == "nt":
            while True:
                try:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
            try:
                yield lock
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield lock

from app.refresh_policy import REFRESH_POLICY
from scripts.credential_preflight import approved_credential_path
from scripts.monitor_legacy_dts import DTS, TRANSFER, digest, disable, require, transfer_state
from scripts.release_operation_lock import operation_lock_document_id
from scripts.routine_release import (
    PROJECT,
    REGION,
    DATASET,
    JOB,
    JOB_URI,
    SCHEDULER,
    REFRESH_KEY,
    LEGACY_SCHEDULER,
    LEGACY_TABLES,
)

REGIONAL = f"projects/{PROJECT}/locations/{REGION}"
INVOKER = f"oura-monitor-scheduler@{PROJECT}.iam.gserviceaccount.com"
WRITER = f"lcs-agent@{PROJECT}.iam.gserviceaccount.com"
STATE_TYPE = "monitor.operational-dts-pause.v1"


def stamp(value):
    value = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    require(value.tzinfo is not None, "timezone missing")
    return value.astimezone(timezone.utc)


def now():
    return datetime.now(timezone.utc)


def save(path, data):
    """Persist a complete checkpoint; never truncate the preceding one in place."""
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        try:
            json.dump(data, tmp, indent=2, sort_keys=True)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def state_write(path, state):
    save(path, {"payload": state, "sha256": digest(state)})


def state_read(path):
    envelope = json.loads(path.read_text())
    state = envelope["payload"]
    require(
        envelope["sha256"] == digest(state)
        and state["type"] == STATE_TYPE
        and state["transfer"] == TRANSFER,
        "invalid pause checkpoint",
    )
    return state


class Cloud:
    def __init__(self, path):
        from google.auth.transport.requests import AuthorizedSession
        from google.cloud import bigquery
        from google.oauth2 import service_account

        credentials = service_account.Credentials.from_service_account_file(
            str(approved_credential_path(path)), scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        self.credential_path = path
        self.http = AuthorizedSession(credentials)
        self.bq = bigquery.Client(project=PROJECT, location="US", credentials=credentials)

    def get(self, url, params=None):
        response = self.http.get(url, params=params, timeout=45)
        response.raise_for_status()
        return response.json()

    def transfer(self):
        return transfer_state(self.get(DTS))

    def disable(self, expected_before):
        disable(self.http, TRANSFER, expected_before)

    def check_runs(self, since=None):
        # Check every attempt (LATEST hides attempts on the same day). Do not
        # assume that the API returns rows ordered by schedule or creation time.
        params = {
            "pageSize": 1000,
            "runAttempt": "RUN_ATTEMPT_UNSPECIFIED",
            "fields": "nextPageToken,transferRuns(name,state,startTime,scheduleTime,updateTime)",
        }
        if since is None:
            params["states"] = ["PENDING", "RUNNING"]
        while True:
            page = self.get(DTS + "/runs", params)
            for run in page.get("transferRuns", []):
                require(run.get("name", "").startswith(TRANSFER + "/runs/"), "unrelated transfer run")
                require(
                    run["state"] in {"SUCCEEDED", "FAILED", "CANCELLED"}, "legacy DTS has an in-flight run"
                )
                if since is not None:
                    # Failed or cancelled transfers can end without a start time.
                    # Their update time also catches a manually backdated schedule.
                    ts = run.get("startTime") or run.get("updateTime") or run["scheduleTime"]
                    require(stamp(ts) < since, "legacy DTS ran after pause")
            if not page.get("nextPageToken"):
                return
            params["pageToken"] = page["nextPageToken"]

    def tables(self):
        result = {}
        for name in sorted(LEGACY_TABLES):
            resource = self.bq.get_table(name).to_api_repr()
            project, dataset, table = name.split(".")
            require(
                resource["tableReference"] == {"projectId": project, "datasetId": dataset, "tableId": table}
                and resource["type"] == "TABLE",
                "wrong legacy table",
            )
            result[table] = {
                key: resource[key] for key in ("creationTime", "lastModifiedTime", "numRows", "etag")
            }
        return result

    def publications(self):
        from google.cloud import bigquery

        sql = f"""SELECT s.source, s.status, s.published_run_id, s.data_through,
            s.roster_snapshot_run_id, r.status AS run_status, r.trigger_source, r.execution_id, r.started_at
          FROM `{PROJECT}.{DATASET}.pipeline_state` AS s
          JOIN `{PROJECT}.{DATASET}.pipeline_runs` AS r
            ON r.run_id = s.published_run_id AND r.source = s.source AND r.window_end = s.data_through
          WHERE s.source IN ('published', 'news_usage')
            AND DATE(r.started_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 2 DAY)"""
        config = bigquery.QueryJobConfig(use_query_cache=False, maximum_bytes_billed=64 * 1024 * 1024)
        rows = list(self.bq.query(sql, job_config=config).result())
        require(
            len(rows) == 2 and {r.source for r in rows} == {"published", "news_usage"},
            "missing publication pair",
        )
        result = {}
        for r in rows:
            require(
                r.status == r.run_status == "succeeded"
                and r.trigger_source == "scheduler_hourly"
                and r.published_run_id
                and r.execution_id
                and timedelta(0)
                <= now() - r.data_through
                <= timedelta(minutes=REFRESH_POLICY.freshness_stale_after_minutes),
                f"unhealthy {r.source} publication",
            )
            result[r.source] = {
                "id": r.published_run_id,
                "watermark": r.data_through.isoformat(),
                "execution": r.execution_id,
                "startedAt": r.started_at.isoformat(),
                "rosterSnapshot": r.roster_snapshot_run_id,
            }
        require(
            result["news_usage"]["rosterSnapshot"] == result["published"]["id"],
            "News not bound to same chat snapshot",
        )
        return result

    def workloads(self):
        job = self.get(f"https://run.googleapis.com/v2/{REGIONAL}/jobs/{JOB}")
        template = job["template"]["template"]
        require(
            template["serviceAccount"] == WRITER and len(template["containers"]) == 1,
            "unexpected refresh job runtime",
        )
        image = template["containers"][0]["image"]
        require("@sha256:" in image, "refresh Job does not use an immutable image")
        states = {}
        for name, expected in ((SCHEDULER, "ENABLED"), (LEGACY_SCHEDULER, "PAUSED")):
            s = self.get(f"https://cloudscheduler.googleapis.com/v1/{REGIONAL}/jobs/{name}")
            require(
                s["state"] == expected and s["httpTarget"]["uri"] == JOB_URI,
                "Scheduler state or target changed",
            )
            if name == SCHEDULER:
                require(
                    s["httpTarget"]["oauthToken"]["serviceAccountEmail"] == INVOKER
                    and s["schedule"] == REFRESH_POLICY.scheduler_cron
                    and s["timeZone"] == REFRESH_POLICY.timezone,
                    "hourly Scheduler changed",
                )
            fields = (
                "name",
                "schedule",
                "state",
                "timeZone",
                "httpTarget",
                "attemptDeadline",
                "retryConfig",
            )
            states[name] = digest({k: s.get(k) for k in fields})
        return {
            "jobUid": job["uid"],
            "generation": job["generation"],
            "jobTemplate": digest(job["template"]),
            "image": image,
            "schedulers": states,
        }

    def natural_evidence(self, image):
        from scripts.collect_legacy_pause_evidence import collect

        return collect(self.credential_path, expected_image=image)

    def no_release_in_progress(self):
        lock = operation_lock_document_id(
            {"project": PROJECT, "region": REGION, "resourceKey": REFRESH_KEY}
        )
        url = f"https://firestore.googleapis.com/v1/projects/{PROJECT}/databases/lcs-user-data/documents/monitor_release_locks/{lock}"
        response = self.http.get(url, params={"mask.fieldPaths": "operationKind"}, timeout=45)
        if response.status_code != 404:
            response.raise_for_status()
            raise ValueError("another release owns the refresh chain")


def check_evidence(proof, workloads, pubs):
    from scripts.scheduler_execution_provenance import validate_natural_refreshes

    validated = validate_natural_refreshes(
        proof,
        project=PROJECT,
        region=REGION,
        job=JOB,
        scheduler=SCHEDULER,
        scheduler_service_account=INVOKER,
        expected_job_uri=JOB_URI,
        expected_image=workloads["image"],
        expected_job_service_account=WRITER,
    )
    latest = validated["runs"][-1]
    require(
        validated["matched"] == len(validated["runs"]) == 3
        and latest["execution_id"] == pubs["published"]["execution"]
        and latest["run_id"] == pubs["published"]["id"]
        and latest["news_run_id"] == pubs["news_usage"]["id"]
        and stamp(latest["window_end"]) == stamp(pubs["published"]["watermark"])
        and stamp(latest["news_window_end"]) == stamp(pubs["news_usage"]["watermark"]),
        "verified natural executions do not end at the current publication pair",
    )
    return validated


def pause(cloud, proof, path, apply):
    initial = cloud.transfer()
    workloads = cloud.workloads()
    tables = cloud.tables()
    state = state_read(path) if path.exists() else None
    if state:
        require(
            state["transferContract"] == initial["contract"]
            and state["tables"] == tables
            and state["workloads"] == workloads
            and state["proofHash"] == digest(proof),
            "live resources or evidence differ from pause intent",
        )
        if state["status"] == "paused":
            require(
                initial["disabled"] and initial["updatedAt"] == state["pausedUpdate"],
                "DTS pause state changed",
            )
            return state
        require(state["status"] == "intent", "unknown pause state")
    if not initial["disabled"]:
        pubs = cloud.publications()
        verified = check_evidence(proof, workloads, pubs)
        live_proof = cloud.natural_evidence(workloads["image"])
        require(
            check_evidence(live_proof, workloads, pubs) == verified,
            "saved evidence differs from the three real production executions",
        )
        cloud.no_release_in_progress()
        cloud.check_runs()
        if state:
            require(
                state["publications"] == pubs and state["transferUpdate"] == initial["updatedAt"],
                "unapplied intent is stale; reread the natural evidence before making a new plan",
            )
        else:
            state = {
                "type": STATE_TYPE,
                "status": "intent",
                "createdAt": now().isoformat(),
                "transfer": TRANSFER,
                "transferUpdate": initial["updatedAt"],
                "transferContract": initial["contract"],
                "tables": tables,
                "workloads": workloads,
                "proofHash": digest(proof),
                "publicationProof": verified,
                "publications": pubs,
            }
        if not apply:
            return state
        state_write(path, state)
        cloud.disable(initial)
    else:
        require(
            state is not None and state["status"] == "intent",
            "DTS already disabled without this local intent",
        )
        if not apply:
            return state
    after = cloud.transfer()
    require(
        after["disabled"]
        and after["contract"] == state["transferContract"]
        and stamp(after["updatedAt"]) >= stamp(state["createdAt"]),
        "DTS did not read back the exact requested change",
    )
    require(cloud.tables() == tables, "legacy table changed while pausing DTS")
    cloud.check_runs()
    # A remotely committed PATCH can be recovered without moving the observation
    # start forward on further retries. Start no earlier than confirmed disablement.
    state.update(status="paused", pausedAt=after["updatedAt"], pausedUpdate=after["updatedAt"])
    state_write(path, state)
    return state


def observe(cloud, state, *, minimum=45):
    require(minimum >= 45 and state["status"] == "paused", "completed pause and >=45 minutes required")
    since = stamp(state["pausedAt"])
    elapsed = (now() - since).total_seconds()
    require(elapsed >= minimum * 60, f"pause observation pending: {elapsed / 60:.1f} of {minimum} minutes")
    live = cloud.transfer()
    require(
        live["disabled"]
        and live["contract"] == state["transferContract"]
        and live["updatedAt"] == state["pausedUpdate"],
        "transfer changed after pause",
    )
    workloads = cloud.workloads()
    require(workloads == state["workloads"], "hourly job or Scheduler changed after pause")
    require(cloud.tables() == state["tables"], "one of the four legacy tables changed after pause")
    current = cloud.publications()
    for source, old in state["publications"].items():
        new = current[source]
        require(
            new["id"] != old["id"]
            and stamp(new["watermark"]) > stamp(old["watermark"])
            and stamp(new["startedAt"]) > since,
            f"waiting for a later {source} publication",
        )
    proof = cloud.natural_evidence(workloads["image"])
    verified = check_evidence(proof, workloads, current)
    latest = verified["runs"][-1]
    require(stamp(latest["created_at"]) > since, "latest natural execution was created before pause")
    cloud.check_runs(since=since)
    return {
        "type": "monitor.operational-dts-observation.v1",
        "transfer": TRANSFER,
        "snapshotSha256": digest(state),
        "pausedAt": state["pausedAt"],
        "verifiedAt": now().isoformat(),
        "elapsedMinutes": elapsed / 60,
        "oldTablesUnchanged": state["tables"],
        "publicationsBefore": state["publications"],
        "publicationsAfter": current,
        "latestNaturalExecution": latest,
        "naturalEvidence": proof,
        "naturalEvidenceSha256": digest(proof),
        "noTransferRunsSincePause": True,
        "workloads": state["workloads"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("pause", "verify"))
    parser.add_argument("--credential-file", required=True)
    parser.add_argument("--pause-snapshot", type=Path, required=True)
    parser.add_argument("--natural-evidence", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--receipt-output", type=Path)
    parser.add_argument("--min-observation-minutes", type=int, default=45)
    args = parser.parse_args()
    cloud = Cloud(args.credential_file)
    if args.command == "pause":
        require(args.natural_evidence and not args.receipt_output, "pause needs --natural-evidence")
        require(
            args.natural_evidence.resolve() != args.pause_snapshot.resolve(),
            "pick distinct proof and snapshot",
        )
        proof = json.loads(args.natural_evidence.read_text())
        if args.apply:
            # Concurrent local re-invocations share the durable intent.
            with _exclusive_blocking_lock(Path(str(args.pause_snapshot) + ".lock")):
                result = pause(cloud, proof, args.pause_snapshot, True)
        else:
            result = pause(cloud, proof, args.pause_snapshot, False)
    else:
        require(
            args.receipt_output and not args.apply and not args.natural_evidence,
            "verify needs only --pause-snapshot and --receipt-output",
        )
        require(
            args.receipt_output.resolve() != args.pause_snapshot.resolve(),
            "use distinct receipt and snapshot",
        )
        result = observe(cloud, state_read(args.pause_snapshot), minimum=args.min_observation_minutes)
        save(args.receipt_output, result)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except ValueError as error:
        raise SystemExit(str(error)) from None
