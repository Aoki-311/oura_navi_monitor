from __future__ import annotations

import copy

import pytest

from scripts.scheduler_execution_provenance import validate_provenance


PROJECT = "test-project"
REGION = "us-central1"
JOB = "oura-navi-monitor-refresh"
SCHEDULER = "oura-navi-monitor-refresh-three-hour"
SCHEDULER_SA = "scheduler@test-project.iam.gserviceaccount.com"
JOB_SA = "writer@test-project.iam.gserviceaccount.com"
IMAGE = "us-central1-docker.pkg.dev/test-project/repo/monitor@sha256:" + "a" * 64
URI = (
    "https://us-central1-run.googleapis.com/apis/run.googleapis.com/v1/"
    "namespaces/test-project/jobs/oura-navi-monitor-refresh:run"
)


def _inputs() -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    runs = [{"execution_id": f"execution-{index}"} for index in range(1, 4)]
    executions = []
    audits = []
    for index in range(1, 4):
        name = (
            f"projects/{PROJECT}/locations/{REGION}/jobs/{JOB}/executions/"
            f"execution-{index}"
        )
        executions.append(
            {
                "name": name,
                "creator": SCHEDULER_SA,
                "template": {
                    "taskCount": 1,
                    "template": {
                        "serviceAccount": JOB_SA,
                        "containers": [{"image": IMAGE}],
                    },
                },
                "status": {
                    "succeededCount": 1,
                    "failedCount": 0,
                    "conditions": [{"type": "Completed", "status": "True"}],
                },
            }
        )
        audits.append(
            {
                "protoPayload": {
                    "serviceName": "run.googleapis.com",
                    "methodName": "google.cloud.run.v2.Jobs.RunJob",
                    "authenticationInfo": {"principalEmail": SCHEDULER_SA},
                    "resourceName": f"projects/{PROJECT}/locations/{REGION}/jobs/{JOB}",
                    "response": {"metadata": {"name": name}},
                },
                "insertId": f"audit-{index}",
                "timestamp": f"2026-08-30T0{index}:05:00Z",
            }
        )
    attempts = [
        {
            "insertId": f"attempt-{index}",
            "timestamp": f"2026-08-30T0{index}:05:00Z",
            "severity": "INFO",
            "resource": {
                "type": "cloud_scheduler_job",
                "labels": {
                    "project_id": PROJECT,
                    "location_id": REGION,
                    "job_id": SCHEDULER,
                },
            },
            "jsonPayload": {
                "jobName": f"projects/{PROJECT}/locations/{REGION}/jobs/{SCHEDULER}",
                "url": URI,
                "status": "OK",
            },
        }
        for index in range(1, 4)
    ]
    return runs, executions, attempts, audits


def _validate(values: tuple[list[dict], list[dict], list[dict], list[dict]]) -> int:
    runs, executions, attempts, audits = values
    return validate_provenance(
        runs=runs,
        executions=executions,
        attempts=attempts,
        audits=audits,
        project=PROJECT,
        region=REGION,
        job=JOB,
        scheduler=SCHEDULER,
        scheduler_service_account=SCHEDULER_SA,
        expected_job_uri=URI,
        expected_image=IMAGE,
        expected_job_service_account=JOB_SA,
    )


def test_exact_lro_execution_identity_and_creator_are_required() -> None:
    values = _inputs()
    assert _validate(values) == 3

    without_identity = copy.deepcopy(values)
    audit = without_identity[3][0]
    audit["protoPayload"].pop("response")
    audit["operation"] = {"id": "execution-1"}
    with pytest.raises(ValueError, match="exactly one consistent"):
        _validate(without_identity)


def test_run_job_audit_principal_must_equal_execution_creator() -> None:
    values = _inputs()
    values[3][0]["protoPayload"]["authenticationInfo"]["principalEmail"] = (
        "manual@example.com"
    )
    with pytest.raises(ValueError, match="no unique exact Scheduler RunJob audit"):
        _validate(values)


def test_one_conflicting_audit_cannot_be_reused_for_multiple_executions() -> None:
    values = _inputs()
    values[3][0]["protoPayload"]["response"]["response"] = {
        "name": (
            f"projects/{PROJECT}/locations/{REGION}/jobs/{JOB}/executions/"
            "execution-2"
        )
    }

    with pytest.raises(ValueError, match="exactly one consistent"):
        _validate(values)


def test_duplicate_scheduler_attempt_log_does_not_count_as_three_attempts() -> None:
    runs, executions, attempts, audits = _inputs()
    values = (runs, executions, [copy.deepcopy(attempts[0]) for _ in range(3)], audits)

    with pytest.raises(ValueError, match="three unique"):
        _validate(values)


def test_scheduler_attempt_requires_explicit_success_status() -> None:
    values = _inputs()
    values[2][0]["jsonPayload"].pop("status")

    with pytest.raises(ValueError, match="three unique"):
        _validate(values)


def test_run_job_audit_requires_exact_service_and_success() -> None:
    wrong_service = _inputs()
    wrong_service[3][0]["protoPayload"]["serviceName"] = "another.googleapis.com"
    with pytest.raises(ValueError, match="no unique exact"):
        _validate(wrong_service)

    wrong_method = _inputs()
    wrong_method[3][0]["protoPayload"]["methodName"] = "evil.Jobs.RunJob"
    with pytest.raises(ValueError, match="no unique exact"):
        _validate(wrong_method)

    failed = _inputs()
    failed[3][0]["protoPayload"]["status"] = {"code": 7}
    with pytest.raises(ValueError, match="no unique exact"):
        _validate(failed)


def _three_natural_hours():
    runs, executions, attempts, _ = _inputs()
    raw = {"runs": runs, "executions": executions, "attempts": attempts,
           "audits": [], "newsRuns": [], "systemEvents": [], "publicationLogs": []}
    run_log = {"type": "cloud_run_job", "labels": {"job_name": JOB, "project_id": PROJECT, "location": REGION}}
    for i, (chat, ex, attempt) in enumerate(zip(runs, executions, attempts), start=1):
        name = chat["execution_id"]
        hour = f"2026-08-30T0{i}:"
        chat_id, news_id = f"chat-{i}", f"news-{i}"
        chat.update(source="published", run_id=chat_id, status="succeeded", trigger_source="scheduler_hourly",
                    started_at=hour + "05:40Z", finished_at=hour + "06:00Z", window_end=hour + "01:00Z")
        raw["newsRuns"].append(dict(chat, source="news_usage", run_id=news_id, execution_id=f"local-{i}",
                                    started_at=hour + "06:01Z", finished_at=hour + "07:00Z", window_end=hour + "03:00Z"))
        ex.pop("status")
        ex.update(uid=f"uid-{i}", createTime=hour + "05:01Z", completionTime=hour + "08:00Z",
                  succeededCount=1, conditions=[{"type": "Completed", "state": "CONDITION_SUCCEEDED"}])
        ex["template"] = {"serviceAccount": JOB_SA, "containers": [{"image": IMAGE, "command": ["python"],
                          "args": ["-m", "app.jobs.refresh_analytics", "--apply", "--trigger-source", "scheduler_hourly"]}]}
        attempt["resource"]["labels"]["location"] = attempt["resource"]["labels"].pop("location_id")
        attempt["jsonPayload"].pop("status")
        attempt["jsonPayload"]["@type"] = "type.googleapis.com/google.cloud.scheduler.logging.AttemptFinished"
        attempt.update(httpRequest={"status": 200}, logName=f"projects/{PROJECT}/logs/cloudscheduler.googleapis.com%2Fexecutions")
        raw["systemEvents"].append({
            "resource": run_log, "insertId": f"system-{i}",
            "logName": f"projects/{PROJECT}/logs/cloudaudit.googleapis.com%2Fsystem_event",
            "protoPayload": {"resourceName": f"namespaces/{PROJECT}/executions/{name}",
                             "methodName": "/Jobs.RunJob", "serviceName": "run.googleapis.com",
                             "response": {"kind": "Execution", "metadata": {"name": name, "uid": ex["uid"],
                               "annotations": {"run.googleapis.com/creator": SCHEDULER_SA}},
                               "status": {"succeededCount": 1, "completionTime": ex["completionTime"]}}}})
        raw["publicationLogs"].append({
            "resource": run_log, "labels": {"run.googleapis.com/execution_name": name}, "insertId": f"pub-{i}",
            "logName": f"projects/{PROJECT}/logs/run.googleapis.com%2Fstdout", "timestamp": hour + "07:05Z",
            "jsonPayload": {"monitor_pipeline_event": True, "runId": chat_id, "status": "succeeded",
                            "windowEnd": chat["window_end"],
                            "newsUsage": {"status": "succeeded", "rosterSnapshotRunId": chat_id,
                                          "publishedRunId": news_id, "windowEnd": hour + "03:00Z"}}})
    def ptr(r):
        return {"status": r["status"], "source": r["source"], "data_through": r["window_end"], "published_run_id": r["run_id"]}
    return {
        "raw": raw, "capturedAt": "2026-08-30T03:20:00Z", "schedulerReadback": {"name": f"projects/{PROJECT}/locations/{REGION}/jobs/{SCHEDULER}",
            "schedule": "5 * * * *", "timeZone": "Asia/Tokyo", "state": "ENABLED", "uri": URI,
            "oauthServiceAccount": SCHEDULER_SA},
        "jobReadback": {"name": f"projects/{PROJECT}/locations/{REGION}/jobs/{JOB}", "generation": "4",
            "observedGeneration": "4", "latestCreatedExecution": {"name": name, "completionStatus": "EXECUTION_SUCCEEDED"}},
        "latestPublication": {"published": ptr(chat), "news_usage": dict(ptr(raw["newsRuns"][-1]), roster_snapshot_run_id=chat_id)},
    }


def _natural(receipt):
    from scripts.scheduler_execution_provenance import validate_natural_refreshes
    return validate_natural_refreshes(receipt, project=PROJECT, region=REGION, job=JOB, scheduler=SCHEDULER,
                                      scheduler_service_account=SCHEDULER_SA, expected_job_uri=URI,
                                      expected_image=IMAGE, expected_job_service_account=JOB_SA)


def test_http_200_system_completion_and_joint_publication_prove_three_natural_hours():
    result = _natural(_three_natural_hours())
    assert result["matched"] == 3
    assert [row["news_run_id"] for row in result["runs"]] == ["news-1", "news-2", "news-3"]


@pytest.mark.parametrize(("path", "replacement"), [
    (("attempts", 1, "httpRequest", "status"), 503),
    (("attempts", 1, "jsonPayload", "status"), "FAILED"),
    (("attempts", 1, "resource", "labels", "location_id"), "another-region"),
    (("attempts", 1, "insertId"), "attempt-1"),
    (("executions", 1, "conditions"), []),
    (("executions", 1, "uid"), "other-uid"),
    (("systemEvents", 1, "logName"), "projects/test-project/logs/not-system-event"),
    (("systemEvents", 1, "protoPayload", "response", "metadata", "annotations", "run.googleapis.com/creator"), JOB_SA),
    (("publicationLogs", 1, "jsonPayload", "newsUsage", "rosterSnapshotRunId"), "chat-1"),
    (("publicationLogs", 1, "jsonPayload", "newsUsage", "windowEnd"), "2026-08-30T02:04:00Z"),
    (("newsRuns", 1, "window_end"), "2026-08-30T01:03:00Z"),
    (("runs", 0, "status"), "failed"),
])
def test_natural_proof_rejects_conflicting_records(path, replacement):
    proof = _three_natural_hours()
    parent = proof["raw"]
    for key in path[:-1]:
        parent = parent[key]
    parent[path[-1]] = replacement
    with pytest.raises(ValueError):
        _natural(proof)


def test_natural_proof_rejects_failure_alongside_matching_success_and_stale_publication():
    proof = _three_natural_hours()
    failed = copy.deepcopy(proof["raw"]["attempts"][1])
    failed["severity"] = "ERROR"
    proof["raw"]["attempts"].append(failed)
    with pytest.raises(ValueError, match="Scheduler AttemptFinished"):
        _natural(proof)
    proof["raw"]["attempts"].pop()
    proof["latestPublication"]["news_usage"]["roster_snapshot_run_id"] = "another-publication"
    with pytest.raises(ValueError, match="News publication"):
        _natural(proof)


def test_classic_audits_do_not_accept_three_attempts_from_other_hours():
    values = _inputs()
    for entry in values[2]:
        entry["timestamp"] = entry["timestamp"].replace("08-30", "08-31")
    with pytest.raises(ValueError, match="Scheduler attempt in the exact RunJob audit window"):
        _validate(values)

@pytest.mark.parametrize("extra", ["failed_attempt", "failed_chat", "unpaired_news", "retried_task"])
def test_full_window_rejects_unpaired_natural_attempts_and_runs(extra):
    receipt = _three_natural_hours()
    raw = receipt["raw"]
    if extra == "failed_attempt":
        row = copy.deepcopy(raw["attempts"][1])
        row.update(insertId="extra-attempt", timestamp="2026-08-30T02:08:01Z", httpRequest={"status": 503})
        raw["attempts"].append(row)
    elif extra == "retried_task":
        raw["executions"][1]["retriedCount"] = 1
    else:
        rows = raw["runs"] if extra == "failed_chat" else raw["newsRuns"]
        rows.append(dict(rows[1], run_id="extra-run", status="failed" if extra == "failed_chat" else "succeeded"))
    with pytest.raises(ValueError):
        _natural(receipt)


def test_full_window_excludes_unrelated_scheduler_and_manual_history_runs():
    receipt = _three_natural_hours()
    raw = receipt["raw"]
    elsewhere = copy.deepcopy(raw["attempts"][1])
    elsewhere["resource"]["labels"]["job_id"] = "another-scheduler"
    elsewhere["jsonPayload"]["jobName"] = elsewhere["jsonPayload"]["jobName"].replace(SCHEDULER, "another-scheduler")
    elsewhere.update(insertId="unrelated", httpRequest={"status": 503})
    raw["attempts"].append(elsewhere)
    raw["runs"].append(dict(raw["runs"][1], trigger_source="history_backfill", run_id="manual", status="failed"))
    assert _natural(receipt)["matched"] == 3

@pytest.mark.parametrize(("status", "state"), [("True", "CONDITION_FAILED"), ("False", "CONDITION_SUCCEEDED")])
def test_conflicting_v1_and_v2_execution_completion_is_never_accepted(status, state):
    values = _inputs()
    values[1][0]["status"]["conditions"] = [{"type": "Completed", "status": status, "state": state}]
    with pytest.raises(ValueError, match="Completed condition"):
        _validate(values)
