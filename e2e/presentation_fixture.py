"""Published local facts with opposite mode majorities on two complete JST days."""
from datetime import timedelta
from zoneinfo import ZoneInfo

from e2e.replay_browser_fixture import LocalNews
from test_news_usage_service import _event


def presentation_facts(seed, user, now, watermark):
    jst = ZoneInfo("Asia/Tokyo")
    midnight = now.astimezone(jst).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = []
    for age, modes in [(2, ["internal"] * 4 + ["websearch"]),
                       (1, ["internal"] + ["websearch"] * 6 + ["standard", None])]:
        day = midnight - timedelta(days=age)
        for i, mode in enumerate(modes):
            key = f"day-{age}-q-{i}"
            at = day + timedelta(minutes=10 + i)
            rows.append({**seed, "question_ts": at, "question_date": day.date().isoformat(),
                         "mode": mode, "turn_id": key, "request_id": key, "question_event_id": key})

    at = midnight - timedelta(days=1) + timedelta(minutes=10)
    news_event = {**_event("detail_view", 1, content=True),
                  "occurred_at": at, "usage_date_jst": at.date(), "user_id": user["user_id"],
                  "roster_id": seed["roster_id"], "ingested_roster_id": seed["roster_id"],
                  "source_service": "lcs-rag-app", "publication_run_id": "news-local",
                  "roster_snapshot_run_id": "browser-local", "publication_data_through": watermark}
    return rows, LocalNews(user, {news_event["event_id"]: news_event}, midnight - timedelta(days=6), watermark)
