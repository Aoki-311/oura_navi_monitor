import csv
import io
from datetime import datetime, timedelta, timezone

import pytest
from google.api_core.exceptions import ServiceUnavailable

from app.contracts.analytics import UserFilters
from app.domain.legacy_lcs import TURN_ATTRIBUTION_POLICY_VERSION
from app.repositories.user_directory import UserDirectoryRepository
from app.routers.export import ExportJobRequest, _create_content
from app.settings import Settings
from test_analytics_service import AnalyticsService, _Analytics, _Directory, _Pipeline, _window
from test_user_directory_repository import _Client


GENERATION = datetime(2026, 10, 20, tzinfo=timezone.utc)
PUBLISHED = GENERATION + timedelta(days=1)


def receipt(source):
    return {"state": "completed", "source": source, "generation": GENERATION.isoformat(),
            "targetEnd": GENERATION.isoformat(), "through": GENERATION.isoformat(),
            "from": (GENERATION - timedelta(days=179)).isoformat(), "lastChecked": GENERATION.isoformat(),
            "sourceProfile": "lcs:chat_users", "verifiedSpaces": ["lcs"],
            "turnAttributionPolicy": TURN_ATTRIBUTION_POLICY_VERSION}


def person(roster_id):
    return {"roster_id": roster_id, "email": roster_id + "@example.invalid", "user_id": roster_id, "chat_user_id": "root_" + roster_id,
            "identity_bound_at": GENERATION, "identity_replay_result": {
                "chat": receipt("chat"), "news": receipt("news")}}


@pytest.mark.parametrize("change", [
    "pending_identity", "old_chat", "old_news", "missing_chat", "missing_news", "partial_news",
    "outside_news_scope", "old_policy", "old_profile", "missing_space", "unpublished_news",
    "unpublished_chat", "changed_email", "conflict", "missing_record", "read_unavailable", "bad_revision", "unbound",
    "short_chat", "short_news", "missing_from",
])
def test_negative_evidence_requires_both_current_published_replays_per_person(change):
    client = _Client()
    repo = UserDirectoryRepository(Settings(), client=client)
    first, second = person("changing"), person("verified")
    published = [dict(first), dict(second)]
    results = first["identity_replay_result"]
    news = {row["roster_id"]: PUBLISHED for row in published}
    if change == "pending_identity":
        first["identity_replay_pending"] = PUBLISHED
    elif change == "bad_revision":
        first["identity_replay_pending"] = "invalid"
    elif change == "unbound":
        first["chat_user_id"] = ""
    elif change in {"short_chat", "short_news"}:
        results[change.removeprefix("short_")]["from"] = (GENERATION - timedelta(days=1)).isoformat()
    elif change == "missing_from":
        del results["chat"]["from"]
    elif change in {"old_chat", "old_news"}:
        results[change.removeprefix("old_")]["generation"] = (GENERATION - timedelta(days=1)).isoformat()
    elif change in {"missing_chat", "missing_news"}:
        del results[change.removeprefix("missing_")]
    elif change in {"partial_news", "outside_news_scope"}:
        results["news"]["state"] = "partial" if change == "partial_news" else "outside_scope"
    elif change == "old_policy":
        results["chat"]["turnAttributionPolicy"] = "old"
    elif change == "old_profile":
        results["chat"]["sourceProfile"] = "lcs:old"
    elif change == "missing_space":
        results["chat"]["verifiedSpaces"] = []
    elif change == "unpublished_news":
        news[first["roster_id"]] = GENERATION - timedelta(seconds=1)
    elif change == "unpublished_chat":
        results["chat"]["through"] = (PUBLISHED + timedelta(hours=1)).isoformat()
    elif change == "changed_email":
        first["email"] = "new@example.invalid"
    elif change == "conflict":
        first["identity_review"] = {"code": "duplicate"}
    if change != "missing_record":
        repo._user_collection().document(first["roster_id"]).set(first)
    repo._user_collection().document(second["roster_id"]).set(second)
    if change == "read_unavailable":
        def unavailable(*args, **kwargs):
            raise ServiceUnavailable("offline")
        client.get_all = unavailable
    confirmed = repo.confirmed_activity_replays(published, chat_through=PUBLISHED, news_through=news)
    assert confirmed == (set() if change == "read_unavailable" else {"verified"})


def test_new_source_can_cover_a_shorter_configured_history():
    first = GENERATION - timedelta(days=1)
    settings = Settings(monitor_news_usage_start_at=first.isoformat(),
                        monitor_news_usage_source_service="lcs-rag-app")
    repo = UserDirectoryRepository(settings, client=_Client())
    row = person("verified")
    row["identity_replay_result"]["news"]["from"] = first.isoformat()
    repo._user_collection().document("verified").set(row)
    assert repo.confirmed_activity_replays([row], chat_through=PUBLISHED,
                                           news_through={"verified": PUBLISHED}) == {"verified"}


def test_activity_overview_both_lists_and_export_separate_pending_unused_and_positive():
    now = datetime.now(timezone.utc)
    window = _window(now)
    directory = _Directory()
    base = directory.users[0]
    directory.users = [{**base, "roster_id": key, "user_id": key, "email": key + "@example.invalid"}
                       for key in ("pending", "verified", "has_news", "coverage_gap")]
    storage = _Client()
    repo = UserDirectoryRepository(Settings(), client=storage)
    for row in directory.users:
        live = person(row["roster_id"])
        if live["roster_id"] != "verified":
            del live["identity_replay_result"]["news"]
        repo._user_collection().document(row["roster_id"]).set(live)
    directory.confirmed_activity_replays = repo.confirmed_activity_replays
    analytics = _Analytics([])
    analytics.activity_history = lambda **kw: [{"roster_id": key, "has_history": key == "has_news",
        "news_covered": True, "news_data_through": now} for key in kw["roster_ids"] if key != "coverage_gap"]
    settings = Settings(monitor_analytics_start_at="2026-03-16T00:00:00+09:00")
    service = AnalyticsService(analytics=analytics, directory=directory, pipeline=_Pipeline(), settings=settings)
    overview = service.overview(window=window)
    assert overview["activityUnclassified"] == 2
    for segments in [overview["activityDistribution"], *(g["segments"] for g in overview["activityByArea"] + overview["activityByRole"])]:
        pending_segment = next(item for item in segments if item["key"] == "pending")
        assert pending_segment["label"] == "記録なし・集計データ不足"
        assert pending_segment["count"] == 2
    totals = {row["key"]: row["count"] for row in overview["activityDistribution"]}
    assert totals["unused"] == totals["dormant"] == 1
    summary = service.overview_users(window=window)
    expected = sorted(["休眠ユーザー", "記録なし", "未利用ユーザー", "集計データ不足"])
    assert sorted(row["activityLabel"] for row in summary["users"]) == expected
    assert sorted(row["activityLabel"] for row in service.users(window=window)["users"]) == expected
    request = ExportJobRequest(kind="overview_users", idempotencyKey="activity-replay-coverage",
        expectedPublishedRunId=summary["publishedRunId"], expectedRosterFingerprint=summary["rosterFingerprint"],
        expectedContentFingerprint=summary["contentFingerprint"], expectedScopePolicyVersion=summary["scopePolicyVersion"],
        expectedWindowStart=summary["windowStart"], expectedWindowEnd=summary["windowEnd"],
        expectedWindowTimezone=summary["windowTimezone"])
    _, contents, _, _ = _create_content(request, service, settings)
    assert sorted(row["活性度"] for row in csv.DictReader(io.StringIO(contents.lstrip("\ufeff")))) == expected
    pending = UserFilters(activityLevel=["-"])
    filtered = service.overview_users(window=window, filters=pending)
    assert sorted(row["activityLabel"] for row in filtered["users"]) == sorted(["記録なし", "集計データ不足"])
    _, selected_csv, _, _ = _create_content(request.model_copy(update={"filters": pending}), service, settings)
    assert sorted(row["活性度"] for row in csv.DictReader(io.StringIO(selected_csv.lstrip("\ufeff")))) == sorted(["記録なし", "集計データ不足"])
    assert {"no_record", "data_gap"}.issubset(summary["filterOptions"]["activityLevel"])
    for value, label in (("no_record", "記録なし"), ("data_gap", "集計データ不足")):
        filters = UserFilters(activityLevel=[value])
        assert [r["activityLabel"] for r in service.users(window=window, filters=filters)["users"]] == [label]
        _, contents, _, _ = _create_content(request.model_copy(update={"filters": filters}), service, settings)
        assert [r["活性度"] for r in csv.DictReader(io.StringIO(contents.lstrip("\ufeff")))] == [label]
