"""The same per-employee queue scenarios run against a loopback emulator when requested."""
from datetime import date, timedelta
import os
from uuid import uuid4

import pytest
from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore

from app.contracts.admin import HistoryReplayRequest
from app.domain.management_errors import ManagementError
from app.jobs.person_replay import PersonReplay
from app.repositories.user_directory import UserDirectoryRepository
from app.settings import Settings
from test_roster_history_backfill import user, END, Firestore
from test_person_replay import evidence
from test_user_directory_repository import _Client


@pytest.fixture
def queue(monkeypatch):
    settings = Settings(_env_file=None, monitor_analytics_start_at="2026-03-16T00:00:00Z",
                        monitor_news_usage_source_service="lcs-rag-app", monitor_news_usage_start_at="2026-03-16T00:00:00Z")
    if os.getenv("MONITOR_REPLAY_TEST_EMULATOR") == "1":
        assert os.environ["FIRESTORE_EMULATOR_HOST"].split(":")[0] == "127.0.0.1"
        db = firestore.Client(project="demo-person-replay-" + uuid4().hex[:10], credentials=AnonymousCredentials())
        put = lambda person: db.collection(settings.monitor_firestore_user_collection).document(person["roster_id"]).set(person)
    else:
        db = _Client()
        monkeypatch.setattr(firestore, "transactional", lambda fn: fn)
        def put(person):
            db.data.setdefault(settings.monitor_firestore_user_collection, {})[person["roster_id"]] = person
    put(user(created_at=END, identity_replay_pending=END))
    directory = UserDirectoryRepository(settings, client=db)
    return directory, PersonReplay(settings, directory, Firestore()), put


def request(source="news", **kwargs):
    return HistoryReplayRequest(**{"requestId": uuid4(), "source": source,
                                   "startDate": date(2026, 8, 19), "endDate": date(2026, 8, 20), **kwargs})


@pytest.mark.parametrize("source", ["chat", "news"])
def test_partial_date_range_can_run_again_without_modifying_other_history(queue, source):
    directory, scheduler, _ = queue
    params = request(source)
    args = (source, END - timedelta(days=60), END)
    accepted = directory.enqueue_history_replay("r1", params, "operator")
    assert accepted["startAt"] == "2026-08-18T15:00:00+00:00"
    assert accepted["endAt"] == "2026-08-20T15:00:00+00:00"
    assert directory.enqueue_history_replay("r1", params, "operator") == accepted
    with pytest.raises(ManagementError, match="受付済み"):
        directory.enqueue_history_replay("r1", request(source), "operator")
    first = scheduler.prepare(*args, limit=1)
    assert first.current(directory) and first.targets[0].request_id == accepted["requestId"]
    assert first.targets[0].key["start_at"].isoformat() == accepted["startAt"]
    assert first.finish(directory, evidence(first, available=False), "first") == 1
    assert not first.current(directory)
    assert first.finish(directory, evidence(first), "duplicate") == 0
    assert not directory.get_user("r1").get("identity_replay_result")
    assert directory.enqueue_history_replay("r1", params, "operator")["state"] == "partial"
    second = directory.enqueue_history_replay("r1", request(source), "operator")
    repeat = scheduler.prepare(*args, limit=1)
    assert repeat.targets[0].request_id == second["requestId"]
    assert repeat.finish(directory, evidence(repeat), "retry") == 1
    assert repeat.finish(directory, evidence(repeat), "duplicate-retry") == 0
    assert not directory.pending_replay_requests(source)
    automatic = scheduler.prepare(*args, limit=1)
    assert automatic.targets[0].request_id is None and automatic.targets[0].key["start_at"] == args[1]
    if os.getenv("MONITOR_REPLAY_TEST_EMULATOR") == "1":
        rows = directory.history_replays("r1")
        assert [row["requestId"] for row in directory.history_replays("r1", before=second["requestId"])] == [accepted["requestId"]]
        assert [(row["requestId"], row["state"]) for row in rows] == [(second["requestId"], "completed"), (accepted["requestId"], "partial")]


def test_queued_request_is_bound_to_identity_and_command_payload(queue):
    directory, scheduler, put = queue
    params = request()
    directory.enqueue_history_replay("r1", params, "operator")
    with pytest.raises(ManagementError):
        directory.enqueue_history_replay("r1", request(requestId=params.requestId, startDate=date(2026, 8, 18)), "operator")
    batch = scheduler.prepare("news", END - timedelta(days=10), END, limit=1)
    put(user(identity_replay_pending=END + timedelta(seconds=1), created_at=END))
    assert not batch.current(directory)
    next_batch = scheduler.prepare("news", END - timedelta(days=10), END + timedelta(days=1), limit=1)
    assert not next_batch.targets[0].request_id and not directory.pending_replay_requests("news")
    assert directory.enqueue_history_replay("r1", params, "operator")["state"] == "superseded"


def test_dates_and_unbound_chat_are_checked_before_enqueuing(queue):
    directory, _, put = queue
    for params in (request(endDate=date(2026, 8, 18)), request(endDate=date(2100, 1, 1)), request(startDate=date(2024, 1, 1))):
        with pytest.raises(ValueError):
            directory.enqueue_history_replay("r1", params, "operator")
    put(user(created_at=END, user_id="", chat_user_id=""))
    with pytest.raises(ManagementError):
        directory.enqueue_history_replay("r1", request("chat"), "operator")
    assert directory.enqueue_history_replay("r1", request("news"), "operator")["state"] == "pending"


@pytest.mark.parametrize(("source", "chat_start", "news_start", "news_service", "expected"), [
    # Each source accepts its own first JST day, clipped only to its recorded start time.
    ("news", "2026-09-01T00:00:00Z", "2026-08-19T02:34:00Z", "lcs-rag-app", "2026-08-19T02:34:00+00:00"),
    ("chat", "2026-08-19T02:34:00Z", "2026-09-01T00:00:00Z", "lcs-rag-app", "2026-08-19T02:34:00+00:00"),
    ("chat", "2026-09-01T00:00:00Z", "2026-03-01T00:00:00Z", "lcs-rag-app", None),
    ("news", "2026-03-01T00:00:00Z", "2026-09-01T00:00:00Z", "lcs-rag-app", None),
    ("news", "", "2026-03-01T00:00:00Z", "lcs-rag-app", "2026-08-18T15:00:00+00:00"),
    ("chat", "2026-03-01T00:00:00Z", "", "", "2026-08-18T15:00:00+00:00"),
    ("news", "2026-03-01T00:00:00Z", "", "", None),
    ("news", "2026-03-01T00:00:00Z", "", "lcs-rag-app", None),
    ("news", "2026-03-01T00:00:00Z", "2026-03-01T00:00:00Z", "", None),
    ("chat", "invalid", "2026-03-01T00:00:00Z", "lcs-rag-app", None),
])
def test_new_replay_uses_requested_sources_measurement_configuration(queue, source, chat_start, news_start, news_service, expected):
    directory, _, _ = queue
    directory._settings = directory._settings.model_copy(update={
        "monitor_analytics_start_at": chat_start,
        "monitor_news_usage_start_at": news_start,
        "monitor_news_usage_source_service": news_service,
    })
    params = request(source)
    if expected is None:
        with pytest.raises(ValueError):
            directory.enqueue_history_replay("r1", params, "operator")
        assert not directory.pending_replay_requests(source)
    else:
        result = directory.enqueue_history_replay("r1", params, "operator")
        assert result["startAt"] == expected
        assert result["endAt"] == "2026-08-20T15:00:00+00:00"


def test_existing_news_command_is_readable_after_disconnect(queue):
    directory, _, _ = queue
    params = request("news")
    result = directory.enqueue_history_replay("r1", params, "operator")
    directory._settings = directory._settings.model_copy(update={
        "monitor_news_usage_start_at": "", "monitor_news_usage_source_service": "",
    })
    assert directory.enqueue_history_replay("r1", params, "operator") == result
    with pytest.raises(ValueError, match="接続されていません"):
        directory.enqueue_history_replay("r1", request("news"), "operator")
