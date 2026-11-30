"""Interleave a committing publisher with normal HTTP page reads and CSV downloads."""
import csv
from datetime import datetime, timedelta, timezone
from io import StringIO

import pytest
from fastapi.testclient import TestClient

from app.dependencies import get_analytics_service, get_export_job_repository
from app.main import app
from app.settings import get_settings
from test_analytics_service import AnalyticsService, _Analytics, _Directory
from test_export_api import _Exports, _settings


NOW = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)


class Publication:
    chat = "run-1"
    news = "news-1"
    through = NOW

    def publication_snapshot(self):
        return {"published_run_id": self.chat, "news_published_run_id": self.news, "data_through": self.through}


@pytest.mark.parametrize("commit", ["hourly", "same_watermark_replay", "news_only_replay"])
def test_publication_during_page_read_reconciles_overview_detail_and_delivered_csv(monkeypatch, commit):
    settings = _settings()
    source, facts = Publication(), _Analytics([])
    service = AnalyticsService(analytics=facts, pipeline=source, directory=_Directory(), settings=settings)
    exports = _Exports()
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    monkeypatch.setitem(app.dependency_overrides, get_analytics_service, lambda: service)
    monkeypatch.setitem(app.dependency_overrides, get_export_job_repository, lambda: exports)
    client = TestClient(app, headers={"x-monitor-admin-email": "admin@example.com"})
    params = {"start": "2026-11-27T00:00:00+09:00", "end": "2026-11-28T00:00:00+09:00"}
    def fetch(path):
        res = client.get("/api/analytics/" + path, params=params)
        assert res.status_code == 200, res.text
        return res.json()

    def csv_request(page, key):
        return {"kind": "overview_users", "idempotencyKey": key, **{
            "expected" + field[0].upper() + field[1:]: page[field]
            for field in ("publishedRunId", "newsPublishedRunId", "rosterFingerprint", "contentFingerprint",
                          "scopePolicyVersion", "windowStart", "windowEnd", "windowTimezone")
        }}

    prior = fetch("overview/users")
    assert prior["users"][0]["userMessageCountInPeriod"] == 0
    issue = csv_request(prior, "old-page-download")
    original = facts.overview_events
    reads = []
    def interleaved(**kwargs):
        reads.append(kwargs["published_run_id"])
        if len(reads) == 1:
            if commit == "news_only_replay":
                source.news = "news-2"
            else:
                source.chat = "run-2"
                stamp = NOW + timedelta(minutes=5) if commit == "hourly" else NOW - timedelta(hours=1)
                if commit == "hourly":
                    source.through += timedelta(hours=1)
                facts.rows = _Analytics([{"roster_id": "field_1", "request_id": "event", "question_ts": stamp,
                                         "question_date": stamp.date().isoformat(), "turn_id": "t"}]).rows
                facts.published_roster_rows += [dict(r, snapshot_run_id=source.chat) for r in facts.published_roster_rows]
        return original(**kwargs)
    monkeypatch.setattr(facts, "overview_events", interleaved)
    overview = fetch("overview")
    assert reads == ["run-1", source.chat]
    table = fetch("overview/users")
    detail = fetch("users/" + table["users"][0]["rosterId"])
    count = int(commit != "news_only_replay")
    for page in [overview, table, detail]:
        assert (page["publishedRunId"], page["newsPublishedRunId"]) == (source.chat, source.news)
        assert datetime.fromisoformat(page["freshness"]["dataThrough"].replace("Z","+00:00")) == source.through
    assert overview["kpis"]["questions"] == table["users"][0]["userMessageCountInPeriod"] == detail["summary"]["questions"] == count
    assert client.post("/api/export/jobs", json=issue).status_code == 409
    job = client.post("/api/export/jobs", json=csv_request(table, "checked-download"))
    assert job.status_code == 201, job.text
    file = client.get(job.json()["downloadUrl"])
    assert file.status_code == 200
    assert [int(row["期間内質問数"]) for row in csv.DictReader(StringIO(file.content.decode("utf-8-sig")))] == [count]


def test_two_overlapping_commits_yield_retryable_error_without_serving_mixed_counts(monkeypatch):
    source, facts = Publication(), _Analytics([])
    service = AnalyticsService(analytics=facts, pipeline=source, directory=_Directory(), settings=_settings())
    read = facts.overview_events
    attempts = []
    def commit_on_each_attempt(**kwargs):
        attempts.append(kwargs["published_run_id"])
        source.news = f"news-replay-{len(attempts)}"
        return read(**kwargs)
    monkeypatch.setattr(facts, "overview_events", commit_on_each_attempt)
    monkeypatch.setitem(app.dependency_overrides, get_settings, _settings)
    monkeypatch.setitem(app.dependency_overrides, get_analytics_service, lambda: service)
    client = TestClient(app, headers={"x-monitor-admin-email": "admin@example.com"})
    res = client.get("/api/analytics/overview")
    assert res.status_code == 503 and res.json()["detail"]["code"] == "analytics_snapshot_conflict"
    assert attempts == [source.chat, source.chat]
    monkeypatch.setattr(facts, "overview_events", read)
    assert client.get("/api/analytics/overview").json()["newsPublishedRunId"] == "news-replay-2"
