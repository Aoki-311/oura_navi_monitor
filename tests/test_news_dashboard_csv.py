import csv
import io
import json
from datetime import timedelta
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app.main import app
from app.routers.news_usage import get_news_usage_service
from app.settings import get_settings
from test_news_usage_api import _settings
from test_news_usage_service import _Repository, _event, _service


def dashboard_csv_events():
    rows = []
    for index in range(101):
        key = f"story-{index:03}"
        rows.append({
            **_event("detail_view", 1, content=True), "event_id": key, "usage_event_id": key,
            "channel": "news", "content_event_id": key, "content_event_type": "device",
        })
    # A repeat source log is deduplicated by the real reporting service.
    rows.append(dict(rows[0]))
    rows.extend([
        _event("tab_view", 2),
        {**_event("tab_view", 3), "channel": "news"},
        {**_event("outbound_click", 4, content=True), "link_kind": "primary"},
        {**_event("outbound_click", 5, content=True), "link_kind": "registration"},
        {**_event("detail_view", 6), "channel": "news"},
        {**_event("detail_view", 7, content=True), "roster_id": "outside-scope"},
    ])
    outside = _event("detail_view", 8, content=True)
    outside["occurred_at"] += timedelta(days=4)
    outside["usage_date_jst"] = outside["occurred_at"].astimezone(ZoneInfo("Asia/Tokyo")).date()
    return [*rows, outside]


def test_download_reconciles_with_every_news_panel_and_all_articles(monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_news_usage_service,
                        lambda: _service(_Repository(events=dashboard_csv_events())))
    monkeypatch.setitem(app.dependency_overrides, get_settings, _settings)
    client = TestClient(app, headers={"x-monitor-admin-email": "admin@example.com"})
    params = {"start": "2026-09-02", "end": "2026-09-04", "cohort": "dm", "area_key": "関西"}

    def dashboard_and_file(params):
        response = client.get("/api/news-usage/overview", params=params)
        response.raise_for_status()
        dashboard = response.json()
        receipt = {
            **params, "expected_published_run_id": dashboard["publishedRunId"],
            "expected_roster_fingerprint": dashboard["rosterFingerprint"],
        }
        response = client.get("/api/news-usage/report.csv", params=receipt)
        response.raise_for_status()
        assert response.content.startswith(b"\xef\xbb\xbf")
        return dashboard, receipt, list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))

    dashboard, receipt, rows = dashboard_and_file(params)
    assert dashboard["totals"]["tabViews"] == 2
    assert dashboard["totals"]["contentClicks"] == 103
    assert {row["data_through"] for row in rows} == {dashboard["state"]["dataThrough"]}
    for channel in ("news", "society"):
        totals = next(r for r in rows if r["record_type"] == "channel_total" and r["channel"] == channel)
        assert int(totals["tab_views"]) == dashboard["totals"][f"{channel}TabViews"]
        assert int(totals["content_clicks"]) == dashboard["totals"][f"{channel}ContentClicks"]
        daily = [r for r in rows if r["record_type"] == "daily_channel" and r["channel"] == channel]
        assert [(r["date"], int(r["tab_views"]), int(r["content_clicks"])) for r in daily] == [
            (day["date"], day[f"{channel}TabViews"], day[f"{channel}ContentClicks"]) for day in dashboard["trend"]
        ]
    news = [r for r in rows if r["record_type"] == "news_category"]
    assert [(r["key"], int(r["content_clicks"]), int(r["domestic_clicks"]), int(r["overseas_clicks"]),
             int(r["unknown_geography_clicks"])) for r in news] == [
        (c["key"], c["clicks"], c["domesticClicks"], c["overseasClicks"], c["unknownGeographyClicks"])
        for c in dashboard["newsCategories"]
    ]
    societies = [r for r in rows if r["record_type"] == "society_category"]
    assert [(r["key"], int(r["content_clicks"])) for r in societies] == [
        (c["key"], c["clicks"]) for c in dashboard["societyCategories"]
    ]
    sources = [r for r in rows if r["record_type"] == "society_source"]
    assert [(r["category"], r["source_id"], int(r["content_clicks"])) for r in sources] == [
        (c["key"], s["key"], s["clicks"]) for c in dashboard["societyCategories"] for s in c["sources"]
    ]
    articles = [r for r in rows if r["record_type"] == "article"]
    assert len(articles) == 103  # 101 News, one without metadata, one society article.
    assert sum(int(r["content_clicks"]) for r in articles) == dashboard["totals"]["contentClicks"]
    society = next(r for r in articles if r["channel"] == "society")
    assert (society["content_clicks"], society["outbound_clicks"]) == ("1", "2")
    cols = ["date", "content_clicks", "record_type"]
    projected = client.get("/api/news-usage/report.csv", params={**receipt, "columns": json.dumps(cols)})
    projected.raise_for_status()
    assert list(csv.reader(io.StringIO(projected.content.decode("utf-8-sig")))) == [
        cols, *[[r[c] for c in cols] for r in rows],
    ]
    for change in ({"start": "2026-09-03"}, {"area_key": "関東A"}, {"cohort": "hcs"}):
        other, _, file_rows = dashboard_and_file({**params, **change})
        assert other["totals"]["contentClicks"] == 0
        assert sum(int(r["content_clicks"]) for r in file_rows if r["record_type"] == "channel_total") == 0
    stale = client.get("/api/news-usage/report.csv", params={**receipt, "expected_published_run_id": "previous"})
    assert stale.status_code == 409
