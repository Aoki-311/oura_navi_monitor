"""Run with MONITOR_ARCHIVE_FIXTURE and a loopback Firestore emulator."""
from datetime import datetime, timezone
from ipaddress import ip_address
import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.contracts.admin import HistoryReplayRequest
from app.services.analytics_service import _attempt_counts, _attempt_rows, _turns


@pytest.mark.parametrize("initially_partial", [False, True])
def test_full_publication_measures_the_same_outcomes_in_both_arrival_orders(initially_partial, record_property):
    archived = os.getenv("MONITOR_ARCHIVE_FIXTURE")
    if not archived or not os.getenv("FIRESTORE_EMULATOR_HOST"):
        pytest.skip("Requires synthetic production envelopes and a loopback Firestore emulator")
    assert ip_address(os.environ["FIRESTORE_EMULATOR_HOST"].split(":")[0]).is_loopback
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import firestore
    from app.repositories.user_directory import UserDirectoryRepository
    from app.settings import Settings
    from e2e.range_replay_fixture import LocalPublisher
    from e2e.replay_browser_fixture import RID, SUBJECT

    project = "demo-replay-order-" + uuid4().hex[:10]
    db = firestore.Client(project=project, credentials=AnonymousCredentials())
    records = json.loads(Path(archived).read_text())
    publisher = LocalPublisher(list(reversed(records)) if initially_partial else records)
    settings = Settings(
        _env_file=None, monitor_analytics_start_at=publisher.start.isoformat(),
        monitor_news_usage_source_service="lcs-rag-app", monitor_news_usage_start_at=publisher.start.isoformat(),
    )
    cutoff = datetime(2026, 12, 5, tzinfo=timezone.utc)
    publisher.seed(settings, UserDirectoryRepository(settings, client=db), db, cutoff)
    publisher.facts = SimpleNamespace(rows=[])
    publications = []
    for available in ([False, True, True] if initially_partial else [True, True]):
        publisher.available = available
        request = HistoryReplayRequest(requestId=uuid4(), source="chat", startDate="2026-11-15", endDate="2026-11-18")
        publisher.directory.enqueue_history_replay(RID, request, "local-admin")
        for step in range(20):
            batch = publisher.replay.prepare("chat", publisher.start, publisher.now, [{"user_id": SUBJECT, "roster_id": RID}],
                                             limit=1, paged=True)
            publisher.questions(batch)
            key = batch.targets[0].key
            def micros(start, end):
                return round((key[end] - key[start]).total_seconds() * 1_000_000) if available else 0
            receipt = dict(publisher.chat_receipt, snapshot_ready=True, oldest_partition=publisher.start if available else None,
                           retained_micros=micros("start_at", "end_at"), delivery_retained_micros=micros("delivery_start", "delivery_end"))
            assert batch.finish(publisher.directory, [receipt], f"local-{step}") == 1
            if not publisher.directory.pending_replay_requests("chat"):
                break
        result = publisher.directory.enqueue_history_replay(RID, request, "local-admin")
        assert result["state"] == ("completed" if available else "partial")
        attempts = _attempt_rows(publisher.facts.rows)
        counts = {"questionTurns": len(_turns(attempts)), **_attempt_counts(attempts)}
        publications.append({"state": result["state"], **counts})
        if available:
            assert {(r["user_id"], r["roster_id"]) for r in attempts} == {(SUBJECT, RID)}
            assert counts == {"questionTurns": 2, "answerAttempts": 4, "unlinkedAttempts": 1}
            assert [(r["request_id"], r["turn_linked"], r["is_turn_start"]) for r in attempts] == [
                ("r0", False, False), ("r1", True, True), ("r2", True, False), ("r3", True, True)]
            assert (result["progress"]["canonicalCount"], result["progress"]["fallbackCount"]) == (8, 0)
            assert [(r["request_id"], r["measurement_available"], r["complete_delivery"], r["total_latency_ms"])
                    for r in publisher.facts.rows] == [
                ("r0", False, None, None), ("r1", True, False, 1000),
                ("r2", True, True, 2000), ("r3", True, True, 3000)]
    assert publications[-1] == publications[-2]
    record_property("replay_counts", json.dumps(publications))
