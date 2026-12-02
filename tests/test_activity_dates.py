"""All-source JST days and last use shared by both lists, detail and CSV."""
import csv
from datetime import date, datetime, timezone
from io import StringIO
import os
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException

from app.contracts.analytics import UserFilters
from app.domain.chat_usage import ChatUsage
from app.repositories.user_directory import UserDirectoryRepository
from app.routers.export import ExportJobRequest, _create_content
from app.settings import Settings
from app.time_window import MetricsTimeWindow
from person_number_fixtures import expected_number
from test_analytics_service import AnalyticsService, _Analytics, _Directory, _QualityPipeline


TOKYO = ZoneInfo("Asia/Tokyo")
OCTOBER = MetricsTimeWindow(
    datetime(2026, 10, 1, tzinfo=TOKYO).astimezone(timezone.utc),
    datetime(2026, 11, 1, tzinfo=TOKYO).astimezone(timezone.utc),
    "Asia/Tokyo", "custom", "", 31, 1440,
)
WATERMARK = datetime(2026, 11, 29, 12, tzinfo=TOKYO)
LAST_CHAT = datetime(2026, 11, 21, 3, tzinfo=TOKYO)
LAST_NEWS = datetime(2026, 11, 28, 3, tzinfo=TOKYO)


class StablePublication(_QualityPipeline):
    @staticmethod
    def publication_snapshot():
        return {**_QualityPipeline.publication_snapshot(), "data_through": WATERMARK}


def export(service, page, kind, *, number=""):
    request = ExportJobRequest(kind=kind, rosterId=number, idempotencyKey="shared-dates-test",
                               expectedUsageFingerprint=page.get("usageFingerprint", ""), **{
        "expected" + field[0].upper() + field[1:]: page[field]
        for field in ("publishedRunId", "rosterFingerprint", "contentFingerprint", "scopePolicyVersion",
                      "windowStart", "windowEnd", "windowTimezone")
    })
    _, content, _, _ = _create_content(request, service, Settings())
    return list(csv.DictReader(StringIO(content.lstrip("\ufeff"))))


@pytest.mark.parametrize("unavailable", [False, True])
def test_shared_operating_days_and_last_seen_in_both_lists_detail_and_csv(unavailable):
    directory = _Directory()
    directory.users[1] = {**directory.users[0], "roster_id": "news", "email": "news@example.test"}
    # First employee's published chat, answer action and News contribute two dates.
    # The second employee only read News, including on a later weekend.
    bq = {
        "field_1": {"business_usage_dates": [date(2026, 10, 5), date(2026, 10, 8)],
                    "last_used_at": datetime(2026, 11, 4, tzinfo=TOKYO)},
        "news": {"business_usage_dates": [date(2026, 10, 6)], "last_used_at": LAST_NEWS},
    }
    analytics = _Analytics([])
    reads = []
    def history(*, roster_ids, window, data_through, **_):
        assert (window.start_utc, window.end_utc, data_through) == (OCTOBER.start_utc, OCTOBER.end_utc, WATERMARK)
        reads.append(len(roster_ids))
        return [{"roster_id": rid, "has_history": True, "news_covered": not unavailable, **bq[rid]}
                for rid in roster_ids]
    analytics.activity_history = history
    directory.activity_chat_history = lambda people, **_: {
        "field_1": ChatUsage(True, LAST_CHAT, frozenset({date(2026, 10, 5), date(2026, 10, 7)}), True),
        "news": ChatUsage(False, complete=True),
    }
    service = AnalyticsService(analytics=analytics, directory=directory, pipeline=StablePublication(), settings=Settings())
    table = service.overview_users(window=OCTOBER, sort="last_desc")
    analysis = service.users(window=OCTOBER, sort="last_desc")
    expected = [(LAST_NEWS.isoformat(), None if unavailable else 1),
                (LAST_CHAT.isoformat(), None if unavailable else 3)]
    for page in (table, analysis):
        assert [(r["lastActiveAt"], r["activeDaysInPeriod"]) for r in page["users"]] == expected
    for row, expected_values in zip(table["users"], expected):
        number = row["rosterId"]
        detail = service.user_detail(number, window=OCTOBER)
        assert (detail["summary"]["lastActiveAt"], detail["summary"]["activeDays"]) == expected_values
        individual_csv = {r["項目"]:r["値"] for r in export(service, detail, "user_detail", number=number)
                          if r["セクション"] == "個人サマリー"}
        assert individual_csv["最終利用"] == expected_values[0]
        assert individual_csv["利用日数"] == ("" if unavailable else str(expected_values[1]))
    summary_csv = export(service, table, "overview_users")
    assert [(r["最終利用"], r["期間内利用日数"]) for r in summary_csv] == [
        (last, "" if days is None else str(days)) for last, days in expected]
    matches = service.overview_users(window=OCTOBER, filters=UserFilters(activeDays=["3"], lastDate=["2026-11-21"]))
    assert [row["rosterId"] for row in matches["users"]] == ([] if unavailable else [expected_number("field_1")])
    assert reads
    # The hourly chat snapshot is unchanged. A newly attributed News event changes
    # what the user saw; the old receipt must not silently print another value.
    old_detail = service.user_detail(expected_number("news"), window=OCTOBER)
    bq["news"]["last_used_at"] = WATERMARK.replace(hour=9)
    for page, kind, number in [(table, "overview_users", ""), (old_detail, "user_detail", expected_number("news"))]:
        with pytest.raises(HTTPException) as changed:
            export(service, page, kind, number=number)
        assert changed.value.status_code == 409
    fresh = service.overview_users(window=OCTOBER)
    assert export(service, fresh, "overview_users")[0]["最終利用"] == WATERMARK.replace(hour=9).isoformat()
    legacy = dict(table, usageFingerprint="")
    assert export(service, legacy, "overview_users")[0]["最終利用"] == WATERMARK.replace(hour=9).isoformat()


@pytest.mark.skipif(not os.getenv("FIRESTORE_EMULATOR_HOST", "").startswith(("127.0.0.1:", "localhost:")),
                    reason="local Firestore emulator required")
def test_verified_firestore_date_union_and_strict_bounds_with_real_messages():
    from google.cloud import firestore

    client = firestore.Client(project="demo-monitor-activity-dates", database="(default)")
    repo = UserDirectoryRepository(Settings(), client=client)
    tag = uuid4().hex
    subject, email = "subject-" + tag, tag + "@example.test"
    root = client.collection("chat_users").document(tag)
    root.set({"identityVerified": True, "subject": subject, "userEmail": email})
    chat = root.collection("conversations").document("chat")
    chat.set({})  # older writer has no reliable parent timestamps
    messages = chat.collection("messages")
    times = [
        ("user", "2026-10-04T15:00:00Z"), ("user", "2026-10-05T14:59:59Z"),  # Monday JST
        ("user", "2026-10-05T15:00:00Z"), ("assistant", "2026-10-06T15:00:00Z"),  # Tue and Wed JST
        ("user", "2026-10-09T15:00:00Z"),  # Saturday JST
        ("user", LAST_CHAT), ("user", WATERMARK),  # exclude exactly at cutoff
    ]
    for i, (role, at) in enumerate(times):
        messages.document(str(i)).set({"role": role, "timestamp": at})
    messages.document("misw").set({"role":"user","timestamp":"2026-10-07T15:00:00Z","space_id":"misw"})
    person = {"user_id":subject, "email":email, "roster_id":tag}
    result = repo.activity_chat_history([person], through=WATERMARK, window=OCTOBER, published={})[tag]
    assert result.complete and result.latest == LAST_CHAT
    assert result.days == {date(2026,10,5), date(2026,10,6)}


def test_cold_reader_skips_covered_conversations_and_one_persons_retry_is_isolated():
    from unittest.mock import Mock

    from google.api_core.exceptions import RetryError, ServiceUnavailable
    from app.domain.identity_reconciliation import VerifiedRoot

    directory = UserDirectoryRepository(Settings(), client=Mock())
    roots = [VerifiedRoot("lcs", actor, actor, actor + "@example.test") for actor in ("good", "retry")]
    directory.connection_roots = lambda: (roots, {"lcs": "ready"}, "lcs:chat_users")

    def chat_doc(label, latest):
        chat = Mock(update_time=latest)
        chat.reference.path = "chat_users/good/conversations/" + label
        chat.to_dict.return_value = {"syncToken": "t", "revision": 1, "updatedAt": latest}
        return chat

    older = [chat_doc(str(i), datetime(2026, 9, 1, tzinfo=TOKYO)) for i in range(48)]
    newest = chat_doc("new", LAST_CHAT)
    message = Mock()
    message.to_dict.return_value = {"role": "user", "timestamp": LAST_CHAT}
    newest.reference.collection.return_value.select.return_value.stream.return_value = [message]
    roots_collection = directory._client.collection.return_value
    source = {root.key: Mock() for root in roots}
    roots_collection.document.side_effect = source.get
    queries = {key: who.collection.return_value.select.return_value.stream for key, who in source.items()}
    queries["good"].return_value = [*older, newest]
    queries["retry"].side_effect = RetryError("read timed out", ServiceUnavailable("temporarily unavailable"))
    people = [{"roster_id": r.key, "user_id": r.subject, "email": r.email} for r in roots]
    published = {"good": {"business_usage_dates": [], "last_used_at": datetime(2026, 11, 2, tzinfo=TOKYO)}}
    for _ in range(2):
        result = directory.activity_chat_history(people, through=WATERMARK, window=OCTOBER, published=published)
        assert result["good"].complete and result["good"].latest == LAST_CHAT
        assert result["retry"] == ChatUsage()
    assert queries["good"].call_count == 1
    assert sum(doc.reference.collection.call_count for doc in older) == 0
    assert newest.reference.collection.call_count == 1


def test_batched_activity_headers_preserve_exact_owner_and_fallback_failed_chunk():
    from unittest.mock import Mock

    from google.api_core.exceptions import ServiceUnavailable
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import firestore

    client = firestore.Client(project="demo-monitor-activity", credentials=AnonymousCredentials())
    repo = UserDirectoryRepository(Settings(), client=client)
    roots = [client.collection("chat_users").document(f"person{i}") for i in range(31)]
    docs = [Mock(reference=r.collection("conversations").document("one")) for r in roots[:2]]
    outside = Mock(reference=client.collection("other_source").document("person0")
                   .collection("conversations").document("one"))
    stream = Mock(side_effect=[[outside, *docs], ServiceUnavailable("temporary failure")])
    query = Mock()
    query.select.return_value.where.return_value.stream = stream
    client.collection_group = Mock(return_value=query)
    result = repo._activity_conversation_headers(roots, ["spaceId"], timeout=5)
    assert result[roots[0].path] == [docs[0]]
    assert result[roots[1].path] == [docs[1]]
    assert result[roots[2].path] == []
    assert set(result) == {r.path for r in roots[:30]}
    assert stream.call_count == 2
