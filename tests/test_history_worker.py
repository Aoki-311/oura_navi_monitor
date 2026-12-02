import base64
from datetime import timedelta
import json

import pytest

from app.jobs import backfill_roster_history as history
from app.jobs.history_replay import run_replay_slice
from app.jobs.person_replay import valid_checkpoint
from app.jobs.rebuild_history import HistoryRows
from app.domain.legacy_lcs import TURN_ATTRIBUTION_POLICY_VERSION
from app.jobs.refresh_analytics import LeaseUnavailableError, render_publish_sql
from app.settings import Settings
from scripts import configure_history_scheduler as trigger
from scripts import routine_release
from test_person_replay import evidence
from test_requested_history_replay import queue
from test_roster_history_backfill import END, user


def receipt(batch):
    return {"status": "succeeded", "runId": "committed", "personReplayReceipts": evidence(batch)}


@pytest.mark.parametrize("source", ["chat", "news"])
@pytest.mark.parametrize("trigger_source, publication, seconds", [
    ("person_replay", True, 300), ("person_replay", False, 90),
    ("scheduler_hourly", False, None), ("manual", False, None),
])
def test_real_query_config_uses_the_wider_budget_only_for_person_publication(source, trigger_source, publication, seconds):
    from unittest.mock import Mock
    from app.jobs.news_usage_ingestion import NewsUsageRefreshJob
    from app.jobs.refresh_analytics import AnalyticsRefreshJob
    from app.refresh_policy import REFRESH_POLICY

    client = Mock()
    settings = Settings(monitor_news_usage_source_service="lcs-rag-app", monitor_news_usage_start_at=END.isoformat())
    job = (AnalyticsRefreshJob(settings, client=client, projector=object(), trigger_source=trigger_source) if source == "chat"
           else NewsUsageRefreshJob(settings, client=client, trigger_source=trigger_source))
    job._query("SELECT 1", [], person_publication=publication)
    cfg = client.query.call_args.kwargs["job_config"]
    assert cfg.to_api_repr().get("jobTimeoutMs") == (None if seconds is None else str(seconds * 1000))
    assert cfg.maximum_bytes_billed == settings.monitor_query_maximum_bytes
    assert not cfg.use_query_cache
    assert 2 * REFRESH_POLICY.history_publish_query_seconds < REFRESH_POLICY.history_execution_seconds < 15 * 60


def test_failed_person_gives_next_worker_invocation_to_another_person(queue):
    directory, replay, put = queue
    put(user("r2", created_at=END, identity_replay_pending=END))
    args = (replay, "news", END - timedelta(days=2), END)
    def fail(_):
        raise TimeoutError("lost result")
    first = run_replay_slice(*args, fail)
    assert first["rosterId"] == "r1" and first["status"] == "retry_pending"
    prior = directory.get_user("r1")["identity_replay_result"]["news"]
    assert prior["through"] is None and "rawCount" not in prior
    second = run_replay_slice(*args, receipt)
    assert second["rosterId"] == "r2" and second["personReplayAcknowledged"] == 1


def test_person_receipt_required_and_hourly_preemption_does_not_move_checkpoint(queue):
    directory, replay, _ = queue
    args = (replay, "news", END - timedelta(days=2), END)
    def locked(batch):
        raise LeaseUnavailableError()
    assert run_replay_slice(*args, locked)["status"] == "skipped_locked"
    assert run_replay_slice(*args, lambda _: {"status": "succeeded", "runId": "x"})["status"] == "awaiting_person_receipt"
    assert directory.get_user("r1")["identity_replay_result"]["news"]["through"] is None
    assert run_replay_slice(*args, receipt)["personReplayAcknowledged"] == 1


def test_conversation_pages_resume_after_commit_count_raw_only_once_and_fence_old_page(queue, monkeypatch):
    directory, replay, _ = queue
    start = END - timedelta(days=2)
    afters = []
    def page(*args, page, **kwargs):
        afters.append(page.after)
        page.next_after = None if page.after else "chat-A"
        return HistoryRows()
    monkeypatch.setattr(history, "compile_selected", page)
    a = replay.prepare("chat", start, END, paged=True)
    b = replay.prepare("chat", start, END, paged=True)
    assert a.current(directory) and b.current(directory)
    assert a.finish(directory, evidence(a, raw=3, fallback=2), "one") == 1
    assert not b.current(directory) and b.finish(directory, evidence(b), "superseded") == 0
    cursor = directory.get_user("r1")["identity_replay_result"]["chat"]
    assert cursor["through"] is None and cursor["pageAfter"] == {"lcs": "chat-A"}
    c = replay.prepare("chat", start, END, paged=True)
    assert afters == ["", "", "chat-A"]
    assert c.current(directory) and c.finish(directory, evidence(c, raw=3, fallback=4), "two") == 1
    done = directory.get_user("r1")["identity_replay_result"]["chat"]
    assert done["rawCount"] == 3 and done["fallbackCount"] == 6 and "pageAfter" not in done


def test_corrupt_cursor_resets_only_one_history_and_invalid_aliases_do_not_block_news(queue, monkeypatch):
    directory, replay, put = queue
    start = END - timedelta(days=2)
    corrupt = {"generation": END.isoformat(), "sourceProfile": "lcs:chat_users", "through": start.isoformat(),
               "runId": "corrupt", "pageAfter": ["wrong-legacy-type"], "rawCount": -2}
    put(user(identity_replay_pending=END, identity_replay_result={"chat": corrupt}))
    put(user("invalid-alias", identity_replay_pending=END, identity_email_history=["bad", {}]))
    assert not valid_checkpoint(corrupt, start)
    monkeypatch.setattr(history, "compile_selected", lambda *a, **k: HistoryRows())
    batch = replay.prepare("chat", start, END, paged=True)
    assert batch.current(directory)
    assert batch.finish(directory, evidence(batch), "reset") == 1
    assert [target.key["roster_id"] for target in replay.prepare("news", start, END, paged=True).targets] == ["r1"]


def test_oversized_wire_payload_restarts_same_date_interval_before_advancing(queue, monkeypatch):
    directory, replay, put = queue
    start = END - timedelta(days=2)
    previous = {"generation": END.isoformat(), "sourceProfile": "lcs:chat_users", "through": start.isoformat(),
                "turnAttributionPolicy": TURN_ATTRIBUTION_POLICY_VERSION,
                "targetEnd": END.isoformat(), "from": start.isoformat(), "pageAfter": {"lcs": "page1"},
                "pageEnd": END.isoformat(), "pageFallback": 5, "rawCount": 7, "runId": "last"}
    put(user(identity_replay_pending=END, identity_replay_result={"chat": previous}))
    def big(*args, **kw):
        return HistoryRows(questions=[{"event_id": "one", "trace_id": "x" * 2_100_000}])
    monkeypatch.setattr(history, "compile_selected", big)
    batch = replay.prepare("chat", start, END, paged=True)
    assert batch.targets[0].restart_interval and batch.current(directory)
    assert batch.finish(directory, evidence(batch), "small-retry") == 1
    state = directory.get_user("r1")["identity_replay_result"]["chat"]
    assert state["through"] == start.isoformat() and state["rawCount"] == 7 and "pageEnd" not in state
    retry = replay.prepare("chat", start, END, paged=True)
    assert retry.targets[0].key["end_at"] < END and retry.targets[0].key["start_at"] == start


def test_release_inventory_validates_fixed_worker_override_and_includes_it_in_release_freeze(tmp_path):
    sa = f"replay@{trigger.PROJECT}.iam.gserviceaccount.com"
    row = {"name": trigger.NAME, "schedule": trigger.CRON, "timeZone": "Asia/Tokyo", "state": "PAUSED",
           "attemptDeadline": "60s", "httpTarget": {"httpMethod": "POST", "uri": trigger.URI,
               "oauthToken": {"serviceAccountEmail": sa}, "body": base64.b64encode(json.dumps(trigger.BODY).encode()).decode()}}
    from test_routine_release import manifest, inventory
    m = manifest(tmp_path)
    live = inventory(m)
    ordinary = list(live["schedulers"].values())
    with pytest.raises(ValueError):
        routine_release.validate_schedulers([*ordinary, row], m)
    m["schedulerAccounts"][trigger.NAME] = sa
    routine_release.manifest_contract(m)
    assert trigger.NAME in routine_release.validate_schedulers([*ordinary, row], m)
    live["schedulers"][trigger.NAME] = {**row, "state": "ENABLED"}
    with pytest.raises(routine_release.Pending):
        routine_release.validate_quiescence(live)
    row["httpTarget"]["body"] = base64.b64encode(b'{}').decode()
    with pytest.raises(ValueError):
        trigger.validate_trigger(row, sa)
    assert 'history_' in render_publish_sql(Settings(monitor_analytics_start_at=END.isoformat()))


@pytest.mark.parametrize("source", ["chat", "news"])
def test_hourly_can_preempt_replay_but_replay_cannot_preempt_hourly_or_another_replay(source):
    import sqlite3
    from app.jobs.refresh_analytics import AnalyticsRefreshJob
    from app.jobs.news_usage_ingestion import NewsUsageRefreshJob
    settings = Settings(monitor_analytics_start_at=END.isoformat(), monitor_news_usage_source_service="lcs-rag-app",
                        monitor_news_usage_start_at=END.isoformat())
    job = (AnalyticsRefreshJob(settings, client=object(), projector=object()) if source == "chat"
           else NewsUsageRefreshJob(settings, client=object()))
    sql = []
    def capture(query, params):
        sql.append(query)
        return [{"acquired": True, "configuration_matches": True}]
    job._query = capture
    job._acquire_lease("lease_A")
    # Execute the actual acquire predicate; replace only the dialect's clock.
    predicate = sql[0].split("WHEN MATCHED AND ", 1)[1].split("THEN UPDATE", 1)[0]
    db = sqlite3.connect(":memory:")
    db.create_function("STARTS_WITH", 2, lambda value, prefix: (value or "").startswith(prefix))
    db.execute("CREATE TABLE locks(lease_run_id, lease_expires_at, source_service, measurement_start_at)")
    def admits(held, candidate, expiry=2):
        db.execute("DELETE FROM locks")
        db.execute("INSERT INTO locks VALUES (?,?,?,?)", (held, expiry, "prod", "start"))
        return db.execute("SELECT " + predicate.replace("CURRENT_TIMESTAMP()", "1") + " FROM locks target",
                          {"lease_id": candidate, "source_service": "prod", "measurement_start": "start"}).fetchone()[0]
    assert admits("history_A", "lease_B")
    assert not admits("lease_B", "history_C")
    assert not admits("history_A", "history_C")
    assert admits("lease_B", "history_C", expiry=0)
    assert admits("lease_B", "lease_B")
    db.close()


def test_scheduler_cannot_activate_against_an_old_image_or_an_unproven_module():
    from test_refresh_policy import _refresh_job_json, _refresh_execution_json, TEST_JOB_SERVICE_ACCOUNT
    from scripts.validate_refresh_job import _container
    from scripts.render_runtime_env import news_usage_environment
    image = "candidate@sha256:" + "a" * 64
    job = _refresh_job_json(image)
    env = _container(job)["env"]
    next(row for row in env if row["name"] == "MONITOR_PROJECT_ID")["value"] = trigger.PROJECT
    for name, value in news_usage_environment().items():
        if not any(row["name"] == name for row in env):
            env.append({"name": name, "value": value})
    execution = _refresh_execution_json(name="oura-navi-monitor-refresh-abcde", image=image,
                                       create_time="2026-11-27T00:00:00Z")
    container = _container(execution)
    container.update(command=["python"], args=["-m", "app.jobs.history_replay", "--probe"], env=env)
    trigger.validate_released_worker(job, execution, image, TEST_JOB_SERVICE_ACCOUNT)
    with pytest.raises(ValueError):
        trigger.validate_released_worker(job, execution, "older@sha256:" + "a" * 64, TEST_JOB_SERVICE_ACCOUNT)
    container["args"].append("--apply")
    with pytest.raises(ValueError, match="read-only"):
        trigger.validate_released_worker(job, execution, image, TEST_JOB_SERVICE_ACCOUNT)


def test_activation_distinguishes_missing_enabled_and_paused_history():
    sa = f"scheduler@{trigger.PROJECT}.iam.gserviceaccount.com"
    oauth = {"oauthToken": {"serviceAccountEmail": sa}}
    hourly = {"name": trigger.REFRESH_POLICY.scheduler_name, "state": "ENABLED",
              "schedule": trigger.REFRESH_POLICY.scheduler_cron, "httpTarget": oauth}
    history = {"name": trigger.NAME, "schedule": trigger.CRON, "state": "ENABLED",
               "timeZone": trigger.REFRESH_POLICY.timezone, "attemptDeadline": "60s",
               "httpTarget": {**oauth, "httpMethod": "POST", "uri": trigger.URI,
                              "body": base64.b64encode(json.dumps(trigger.BODY).encode()).decode()}}
    assert trigger.activation_status([hourly], sa) == "missing"
    assert trigger.activation_status([hourly, history], sa) == "enabled"
    assert trigger.activation_status([hourly, {**history, "state": "PAUSED"}], sa) == "paused"
    legacy = {"overrides": {**trigger.BODY["overrides"], "timeout": "600s"}}
    paused = {**history, "state": "PAUSED", "httpTarget": {**history["httpTarget"],
              "body": base64.b64encode(json.dumps(legacy).encode()).decode()}}
    assert trigger.activation_status([hourly, paused], sa) == "paused_legacy_timeout"
    legacy["overrides"]["timeout"] = "1800s"
    paused["httpTarget"]["body"] = base64.b64encode(json.dumps(legacy).encode()).decode()
    with pytest.raises(ValueError, match="contract"):
        trigger.activation_status([hourly, paused], sa)
    with pytest.raises(ValueError, match="running hourly"):
        trigger.activation_status([{**hourly, "state": "PAUSED"}, history], sa)


@pytest.mark.parametrize("mode,fail_readback,expected", [
    ("--check", False, []), ("--apply", False, []),
    ("--resume", False, ["update", "resume"]), ("--resume", True, ["update"]),
])
def test_paused_trigger_upgrades_only_on_explicit_resume(monkeypatch, mode, fail_readback, expected):
    invoker = f"scheduler@{trigger.PROJECT}.iam.gserviceaccount.com"
    writer = f"worker@{trigger.PROJECT}.iam.gserviceaccount.com"
    image = f"{trigger.REGION}-docker.pkg.dev/{trigger.PROJECT}/repo/monitor@sha256:" + "a" * 64
    oauth = {"oauthToken": {"serviceAccountEmail": invoker}}
    hourly = {"name": trigger.REFRESH_POLICY.scheduler_name, "state": "ENABLED",
              "schedule": trigger.REFRESH_POLICY.scheduler_cron, "httpTarget": oauth}
    old = {"overrides": {**trigger.BODY["overrides"], "timeout": "600s"}}
    paused = {"name": trigger.NAME, "state": "PAUSED", "schedule": trigger.CRON, "timeZone": "Asia/Tokyo",
              "attemptDeadline": "60s", "httpTarget": {**oauth, "uri": trigger.URI, "httpMethod": "POST",
              "body": base64.b64encode(json.dumps(old).encode()).decode()}}
    writes = []
    def cloud(command, **kwargs):
        if "describe" in command:
            return b"{}"
        if "list" in command:
            return json.dumps([hourly, paused]).encode()
        if "update" in command:
            writes.append("update")
            arg = next(v for v in command if v.startswith("--message-body=")).split("=", 1)[1]
            assert json.loads(arg) == trigger.BODY and paused["state"] == "PAUSED"
            if not fail_readback:
                paused["httpTarget"]["body"] = base64.b64encode(arg.encode()).decode()
            return b"{}"
        assert "resume" in command
        assert trigger.validate_trigger(paused, invoker) == trigger.BODY["overrides"]["timeout"]
        writes.append("resume")
        paused["state"] = "ENABLED"
        return b""

    monkeypatch.setattr(trigger.subprocess, "check_output", cloud)
    monkeypatch.setattr(trigger, "approved_credential_path", lambda *_: "/qa/credential")
    monkeypatch.setattr(trigger, "validate_released_worker", lambda *_: None)
    monkeypatch.setattr(trigger, "verify_invoker", lambda *_: None)
    monkeypatch.setattr(trigger.sys, "argv", ["script", mode, "--scheduler-account", invoker,
            "--writer-account", writer, "--probe-execution", trigger.REFRESH_POLICY.job_name + "-example",
            "--image", image])
    if mode == "--apply" or fail_readback:
        with pytest.raises(ValueError):
            trigger.main()
    else:
        assert trigger.main() == 0
        if mode == "--resume":
            assert trigger.main() == 0
    assert writes == expected


def test_changed_turn_policy_replays_completed_chat_once_preserves_news_and_prioritizes_registration(queue, monkeypatch):
    directory, replay, put = queue
    old_start = END - timedelta(days=230)
    retained = END.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=179)
    old = {"generation": END.isoformat(), "from": old_start.isoformat(), "through": END.isoformat(),
           "targetEnd": END.isoformat(), "state": "completed", "runId": "previous"}
    put(user(created_at=END, identity_replay_result={"chat": {**old, "sourceProfile": "lcs:chat_users"}, "news": old}))
    put(user("z", created_at=END, identity_replay_pending=END))
    monkeypatch.setattr(history, "compile_selected", lambda *a, **k: HistoryRows())
    assert replay.prepare("chat", old_start, END, paged=True, limit=1).targets[0].key["roster_id"] == "z"
    # Only Chat gets a new attribution contract. A retained, completed News
    # cursor does not re-enqueue the same operation.
    args = {"paged": True, "skip_roster_ids": {"z"}}
    assert not replay.prepare("news", old_start, END, **args).targets
    first = replay.prepare("chat", old_start, END, **args)
    assert first.targets[0].first == retained and first.targets[0].expected_run_id == "previous"
    assert first.finish(directory, evidence(first), "new-0") == 1
    assert first.finish(directory, evidence(first), "stale") == 0
    for index in range(1, 30):
        batch = replay.prepare("chat", old_start, END + timedelta(days=1), **args)
        if not batch.targets:
            break
        assert batch.targets[0].first == retained
        assert batch.finish(directory, evidence(batch), "new-" + str(index)) == 1
    else:
        pytest.fail("history did not finish within the retained weekly partitions")
    row = directory.get_user("r1")["identity_replay_result"]
    assert row["chat"]["turnAttributionPolicy"] == TURN_ATTRIBUTION_POLICY_VERSION
    assert row["news"] == old
    assert not replay.prepare("chat", old_start, END + timedelta(days=2), **args).targets


def test_one_malformed_conversation_does_not_drop_the_rest_of_that_persons_collection(queue, monkeypatch):
    directory, replay, _ = queue
    args = (replay, "chat", END - timedelta(days=1), END)
    observed = []
    def compile_one(*args, page, **kw):
        observed.append(page.after)
        if not page.after:
            page.next_after = "broken-first"
            raise ValueError("invalid historical body")
        page.next_after = None
        return HistoryRows()
    monkeypatch.setattr(history, "compile_selected", compile_one)
    assert run_replay_slice(*args, receipt)["personReplayAcknowledged"] == 1
    assert directory.get_user("r1")["identity_replay_result"]["chat"]["through"] is None
    assert run_replay_slice(*args, receipt)["personReplayAcknowledged"] == 1
    assert observed == ["", "broken-first"]
    assert directory.get_user("r1")["identity_replay_result"]["chat"]["state"] == "partial"


def test_worker_restarts_past_an_employee_whose_checkpoint_could_never_be_written(queue, monkeypatch):
    from app.jobs.person_replay import PersonReplay
    directory, template, put = queue
    put(user("r2", created_at=END))
    def fresh_worker():
        return PersonReplay(template.settings, directory, template.firestore, track_dispatch=True)
    start = END - timedelta(days=2)
    # The process dies while reading this person's history, before any fact or
    # checkpoint exists. The next invocation must still visit someone else.
    def crash(*args, **kwargs):
        raise RuntimeError("worker was interrupted during selected read")
    monkeypatch.setattr(history, "compile_selected", crash)
    with pytest.raises(RuntimeError, match="interrupted"):
        fresh_worker().prepare("chat", start, END, paged=True)
    assert not directory.get_user("r1").get("identity_replay_result")
    monkeypatch.setattr(history, "compile_selected", lambda *args, **kwargs: HistoryRows())
    second = fresh_worker().prepare("chat", start, END, paged=True, limit=1)
    assert second.targets[0].key["roster_id"] == "r2"
    assert second.finish(directory, evidence(second), "r2-published") == 1
    third = fresh_worker().prepare("chat", start, END, paged=True)
    assert third.targets[0].key["roster_id"] == "r1" and third.targets[0].previous == {}
