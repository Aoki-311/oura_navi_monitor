import pytest

from scripts.collect_legacy_pause_evidence import (
    JOB_URI, PARENT, SCHEDULER, execution_fields, read_entries, receipt_log, verify_scheduler_dispatch,
)


def test_empty_logging_page_can_have_more_matching_evidence():
    class Session:
        previous_tokens = []

        def post(self, url, *, json, timeout):
            self.previous_tokens.append(json.get("pageToken"))
            page = {"entries": [{"insertId": "real-entry"}]} if "pageToken" in json else {"nextPageToken": "next"}

            class Response:
                def raise_for_status(self):
                    pass

                def json(self):
                    return page

            return Response()

    session = Session()
    assert read_entries(session, "test-filter") == [{"insertId": "real-entry"}]
    assert session.previous_tokens == [None, "next"]


def test_receipt_includes_linkage_without_persisting_arbitrary_container_or_log_content():
    execution = {"name": "refresh/run", "template": {"serviceAccount": "runtime",
                 "containers": [{"image": "digest", "env": [{"name": "example", "value": "private"}]}]}}
    result = execution_fields(execution)
    assert result["template"] == {"serviceAccount": "runtime", "containers": [{"image": "digest"}]}
    src = {"insertId": "event", "jsonPayload": {"monitor_pipeline_event": True, "runId": "chat",
           "private": "unneeded", "newsUsage": {"status": "succeeded", "publishedRunId": "news",
           "rosterSnapshotRunId": "chat", "windowEnd": "time", "private": "unneeded"}}}
    result = receipt_log(src, "publicationLogs")
    assert result["jsonPayload"] == {"monitor_pipeline_event": True, "runId": "chat",
                                    "newsUsage": {"status": "succeeded", "publishedRunId": "news",
                                                  "rosterSnapshotRunId": "chat", "windowEnd": "time"}}


@pytest.fixture
def natural_dispatch():
    raw = {"starts": [], "attempts": [], "schedulerRunRequests": []}
    executions = []
    for hour in (10, 11, 12):
        minute = f"2026-11-28T{hour}:05:"
        payload = {"jobName": f"{PARENT}/{SCHEDULER}", "url": JOB_URI, "scheduledTime": minute + "03.4Z"}
        raw["starts"].append({"timestamp": minute + "06Z", "insertId": f"s{hour}", "jsonPayload": payload})
        raw["attempts"].append({"timestamp": minute + "07Z", "insertId": f"f{hour}"})
        executions.append({"createTime": minute + "03.5Z"})
    return raw, executions


@pytest.mark.parametrize("target", [
    {"resourceName": "projects/123/locations/us-central1/jobs/" + SCHEDULER},
    {"request": {"name": f"{PARENT}/{SCHEDULER}"}},
    {"authorizationInfo": [{"resource": f"{PARENT}/{SCHEDULER}"}]},
    {},
])
def test_user_run_now_rejected_even_if_all_three_ticks_and_job_creators_look_scheduled(natural_dispatch, target):
    raw, executions = natural_dispatch
    raw["schedulerRunRequests"] = [receipt_log({"protoPayload": target}, "schedulerRunRequests")]
    with pytest.raises(ValueError, match="manual Scheduler"):
        verify_scheduler_dispatch(raw, executions)


def test_unrelated_manual_invocation_does_not_block_refresh(natural_dispatch):
    raw, executions = natural_dispatch
    raw["schedulerRunRequests"] = [
        receipt_log({"protoPayload": {"resourceName": f"{PARENT}/other-job"}}, "schedulerRunRequests")
    ]
    verify_scheduler_dispatch(raw, executions)


@pytest.mark.parametrize("bad", ["missing", "duplicate", "wrong_tick", "different_target", "reused_log_id"])
def test_ambiguous_or_mismatched_start_is_rejected(natural_dispatch, bad):
    raw, executions = natural_dispatch
    if bad == "missing":
        raw["starts"].pop()
    elif bad == "duplicate":
        raw["starts"].append(raw["starts"][0])
    elif bad == "wrong_tick":
        raw["starts"][2]["jsonPayload"]["scheduledTime"] = "2026-11-28T12:04:59Z"
    elif bad == "different_target":
        raw["starts"][0]["jsonPayload"]["url"] = "other-job"
    else:
        raw["starts"][0]["insertId"] = raw["attempts"][1]["insertId"]
    with pytest.raises(ValueError):
        verify_scheduler_dispatch(raw, executions)


def test_read_full_execution_window_across_pages_and_stop_after_cutoff(monkeypatch):
    from datetime import datetime, timezone
    from scripts import collect_legacy_pause_evidence as source
    pages = {None: [("10:30", "a"), ("10:20", "b")], "next": [("10:05", "c"), ("09:50", "old")]}
    calls = []
    def fetch(http, url, params):
        token = params.get("pageToken")
        calls.append(token)
        assert params["showDeleted"] == "true"
        return {"nextPageToken": "next" if token is None else "unused", "executions": [
            {"createTime": f"2026-11-28T{clock}:00Z", "name": name, "template": {"containers": []}}
            for clock, name in pages[token]]}
    monkeypatch.setattr(source, "get_json", fetch)
    start = datetime(2026,11,28,10,tzinfo=timezone.utc)
    rows = source.executions_since(None, start, start.replace(hour=11))
    assert [r["name"] for r in rows] == ["a","b","c"] and calls == [None,"next"]


def test_late_start_log_for_real_2305_dispatch_does_not_make_it_a_manual_run(natural_dispatch):
    raw, executions = natural_dispatch
    row, finish, ex = raw["starts"][-1], raw["attempts"][-1], executions[-1]
    row["jsonPayload"]["scheduledTime"] = "2026-11-28T14:05:08.316190Z"
    ex["createTime"] = "2026-11-28T14:05:08.494042Z"
    finish["timestamp"] = "2026-11-28T14:05:15.861113826Z"
    row["timestamp"] = "2026-11-28T14:05:16.579600178Z"
    verify_scheduler_dispatch(raw, executions)
    finish["timestamp"] = "2026-11-28T14:05:08.200Z"
    with pytest.raises(ValueError, match="planned time"):
        verify_scheduler_dispatch(raw, executions)
