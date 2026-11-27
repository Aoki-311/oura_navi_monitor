"""A replay date is a JST activity date. Log delivery can cross midnight or be much later."""
from datetime import datetime, timedelta, timezone
import re
import sqlite3

import pytest

from app.jobs import backfill_roster_history
from app.jobs.rebuild_history import HistoryRows
from app.jobs.news_usage_ingestion import render_news_usage_sql
from app.jobs.person_replay import PersonReplay
from app.jobs.refresh_analytics import render_sql
from app.settings import Settings
from test_person_replay import QueueDirectory, evidence
from test_roster_history_backfill import Firestore, settings, user


class CursorDirectory(QueueDirectory):
    def acknowledge_replay(self, rid, source, generation, through, receipt, *, expected_run_id=None):
        prior = self.users[0].get("identity_replay_result", {}).get(source, {})
        return prior.get("runId") == expected_run_id and super().acknowledge_replay(rid, source, generation, through, receipt)


@pytest.mark.parametrize("source", ["chat", "news"])
def test_late_delivery_day_rerun_and_coverage(source, monkeypatch):
    firestore_reads = []

    def history_read(_settings, _client, _users, start_at, end_at, **kwargs):
        firestore_reads.append((start_at, end_at))
        return HistoryRows()

    monkeypatch.setattr(backfill_roster_history, "compile_selected", history_read)
    start = datetime(2026, 8, 18, 15, tzinfo=timezone.utc)  # 8/19 00:00 JST
    end = start + timedelta(days=1)
    cutoff = end + timedelta(days=12)
    employee = user(identity_replay_pending=end)
    directory = CursorDirectory([employee])
    processor = PersonReplay(settings(), directory, Firestore())
    sql = (render_sql("merge_incremental.sql", Settings()) if source == "chat" else
           render_news_usage_sql("publish_news_usage.sql", Settings()))
    predicate = re.search(
        r"((?:event|source)\.source_ts >= replay\.delivery_start.*? < replay\.occurred_end)", sql, re.S)[1]
    predicate = predicate.replace("event.", "src.").replace("source.", "src.")
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
          CREATE TABLE src(id TEXT, source_ts, event_ts, replay_occurred_ts);
          CREATE TABLE replay(occurred_start, occurred_end, delivery_start, delivery_end);
          CREATE TABLE facts(id TEXT PRIMARY KEY);
        """)
        event = end - timedelta(milliseconds=5)
        for key, active, written in [
            ("at-midnight", event, end + timedelta(milliseconds=1)),
            ("at-midnight", event, end + timedelta(days=8)),  # same immutable event, later delivery
            ("late-week", event, end + timedelta(days=9)),
            ("skew", start, start - timedelta(minutes=3)),
            ("next-jst-day", end, end + timedelta(milliseconds=1)),
            ("future-publication", event, cutoff + timedelta(seconds=1)),
        ]:
            db.execute("INSERT INTO src VALUES(?,?,?,?)", (key, written.timestamp(), active.timestamp(), active.timestamp()))
        cursor = start - timedelta(minutes=10)
        for index in range(2):
            batch = processor.prepare(source, start, cutoff + timedelta(days=index), paged=True, limit=1)
            target, = batch.targets
            k = target.key
            assert target.delivery_horizon == cutoff
            assert k["delivery_start"] == cursor
            assert k["delivery_end"] - cursor <= timedelta(days=7)
            assert (k["occurred_start"], k["occurred_end"]) == (start, end)
            if index:
                assert k["start_at"] == k["end_at"] == end and not any(batch.facts.values())
            cursor = k["delivery_end"]
            db.execute("DELETE FROM replay")
            db.execute("INSERT INTO replay VALUES(?,?,?,?)", tuple(k[f].timestamp() for f in
                       ("occurred_start", "occurred_end", "delivery_start", "delivery_end")))
            for _ in range(2):
                db.execute("INSERT OR IGNORE INTO facts SELECT id FROM src CROSS JOIN replay WHERE " + predicate)
            row, = evidence(batch, raw=2, fallback=1 if source == "chat" and index == 0 else 0)
            if index:
                row["confirmed_canonical"] = db.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
                row["confirmed_fallback"] = 0
            duration = round((k["delivery_end"] - k["delivery_start"]).total_seconds() * 1_000_000)
            row["delivery_retained_micros"] = duration - index  # retained data has a gap in the late partition.
            assert batch.finish(directory, [row], str(index)) == 1
            assert batch.finish(directory, [row], "duplicate") == 0
        assert cursor == cutoff
        assert not processor.prepare(source, start, cutoff + timedelta(days=5), paged=True).targets
        assert db.execute("SELECT id FROM facts ORDER BY id").fetchall() == [("at-midnight",), ("late-week",), ("skew",)]
        assert firestore_reads == ([(start, end)] if source == "chat" else [])
        progress = employee["identity_replay_result"][source]
        assert progress["deliveryThrough"] == progress["deliveryHorizon"] == cutoff.isoformat()
        assert progress["canonicalCount"] == 3 and progress["rawCount"] == 4
        assert progress["fallbackCount"] == 0
        assert "latency_or_result_without_telemetry" not in progress["unavailableFields"]
        assert progress["state"] == "partial" and "delivery_partition_coverage_incomplete" in progress["reasons"]


def test_final_receipt_counts_unique_committed_facts_after_late_replacement():
    cfg = Settings(monitor_project_id="project", monitor_bq_dataset="dataset")
    chat = render_sql("person_replay_chat_receipt.sql", cfg)
    fields = chat.split("), confirmed_facts AS (", 1)[1].split("), rejected AS (", 1)[0]
    select = "WITH confirmed_facts AS (" + fields + ") SELECT * FROM final_counts"
    news = render_news_usage_sql("publish_news_usage.sql", cfg)
    news_select = news.split("CREATE TEMP TABLE _replay_news_totals AS", 1)[1].split(";", 1)[0]
    params = {"replay_count_start": "2026-08-19", "replay_count_end": "2026-08-20", "replay_timezone": "Asia/Tokyo"}
    def local(sql):
        return sql.replace("`project.dataset.", "").replace("`", "").replace("IF(", "IIF(")
    with sqlite3.connect(":memory:") as db:
        db.create_function("DATE", 2, lambda stamp, _zone: stamp[:10])
        db.executescript("""
          CREATE TABLE final_targets(roster_id, user_id, occurred_start, occurred_end, final_counts);
          INSERT INTO final_targets VALUES ('r1','sub','2026-08-19','2026-08-20',1);
          CREATE VIEW _news_ready_replay_targets AS SELECT * FROM final_targets;
          CREATE TABLE news_usage_events(ingested_roster_id, event_id, occurred_at, usage_date_jst);
          INSERT INTO news_usage_events VALUES ('r1','click','2026-08-19','2026-08-19'),
            ('r1','click','2026-08-19','2026-08-19'),('r1','next','2026-08-20','2026-08-20'),
            ('other','another','2026-08-19','2026-08-19');
        """)
        for table, prefix in [("question_events", "question"), ("answer_events", "answer"), ("answer_action_events", "action")]:
            db.execute(f"CREATE TABLE {table}(roster_id, user_id, event_id, {prefix}_ts, {prefix}_date, record_origin)")
        db.executemany("INSERT INTO question_events VALUES(?,?,?,?,?,?)", [
            ("r1","sub","q1","2026-08-19","2026-08-19","firestore_history"),
            ("r1","sub","q2","2026-08-19","2026-08-19","firestore_history"),
            ("other","sub","foreign","2026-08-19","2026-08-19","canonical_event")])
        assert db.execute(local(select), params).fetchone() == ("r1",0,2)
        db.execute("UPDATE question_events SET record_origin='canonical_event' WHERE event_id='q1'")
        db.execute("INSERT INTO question_events SELECT * FROM question_events WHERE event_id='q1'")
        assert db.execute(local(select), params).fetchone() == ("r1",1,1)
        assert db.execute(local(news_select), params).fetchone() == ("r1",1)


def test_chat_replay_quarantine_counts_real_issues_once_without_runtime_family_notices():
    sql = render_sql("person_replay_chat_receipt.sql", Settings())
    expr = sql.split(" AS quarantined_count", 1)[0].rsplit("COUNT(DISTINCT IF(", 1)[1]
    expr = "COUNT(DISTINCT IIF(" + expr
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            CREATE TABLE events(source_event_hash, event_family);
            CREATE TABLE issues(source_event_hash, disposition, issue_code);
            INSERT INTO events VALUES ('step','runtime_operation'), ('bad-step','runtime_operation'),
              ('new','future_family'), ('q','question_received'), ('null-family',NULL);
            INSERT INTO issues VALUES
              ('step','row_quarantined','unsupported_event_family'),
              ('bad-step','row_quarantined','unsupported_event_family'),
              ('bad-step','row_quarantined','source_event_ambiguous_roster'),
              ('new','row_quarantined','unsupported_event_family'),
              ('q','row_quarantined','source_event_without_roster'),
              ('q','row_quarantined','source_event_without_roster'),
              ('null-family','row_quarantined','source_event_missing_event_family');
        """)
        counts = dict(db.execute(f"SELECT s.source_event_hash, {expr} FROM events s "
                                 "JOIN issues i USING(source_event_hash) GROUP BY s.source_event_hash"))
        assert counts == {"step": 0, "bad-step": 1, "new": 1, "q": 1, "null-family": 1}
