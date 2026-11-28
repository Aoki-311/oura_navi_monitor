"""Exercise the production SQL against old facts and duplicate or contradictory raw evidence."""
from datetime import datetime, timezone

import pytest

from app.jobs.refresh_analytics import render_sql
from app.settings import Settings


def test_old_space_is_read_only_and_requires_matching_raw_evidence():
    duckdb = pytest.importorskip("duckdb")
    sqlglot = pytest.importorskip("sqlglot")
    db = duckdb.connect()
    settings = Settings(_env_file=None)
    source = render_sql("create_source_tables.sql", settings)
    api = render_sql("create_api_views.sql", settings)
    prefix = f"{settings.monitor_project_id}.{settings.monitor_bq_dataset}."
    clock = datetime(2026, 11, 20, tzinfo=timezone.utc)
    try:
        db.execute("""CREATE TABLE monitor_event_source(event_family VARCHAR,event_id VARCHAR,source_ts TIMESTAMPTZ,
            event_ts TIMESTAMPTZ,user_id VARCHAR,request_id VARCHAR,conversation_id VARCHAR,turn_id VARCHAR,
            space_id VARCHAR,legacy_lcs_proven BOOLEAN)""")
        for typ, family in (("question", "question_received"), ("answer", "answer_completed")):
            db.execute(f"""CREATE TABLE {typ}_events(event_id VARCHAR, source_event_ts TIMESTAMPTZ,
                {typ}_ts TIMESTAMPTZ, user_id VARCHAR, request_id VARCHAR, conversation_id VARCHAR, turn_id VARCHAR,
                space_id VARCHAR, record_origin VARCHAR)""")
            def raw(key, user, space, proven):
                return (family, key, clock, clock, user, "r", "c", "t", space, proven)

            db.executemany("INSERT INTO monitor_event_source VALUES (?,?,?,?,?,?,?,?,?,?)", [
                raw("good", "u", None, True), raw("good", "u", None, True),
                raw("conflict", "u", None, True), raw("conflict", "u", "invalid", True),
                raw("wrong-user", "v", None, True), raw("unverified", "u", None, False),
                raw("different-bu", "u", "misw", True), raw("history", "u", None, True),
                raw("wrong-turn", "u", None, True),
            ])
            facts = [
                (key, clock, clock, "u", "r", "c", turn, space, origin)
                for key, turn, space, origin in (
                    ("good", None, None, "canonical_event"), ("conflict", "t", None, "canonical_event"),
                    ("wrong-user", "t", None, "canonical_event"), ("unverified", "t", None, "canonical_event"),
                    ("different-bu", "t", None, "canonical_event"), ("history", "t", None, "firestore_history"),
                    ("wrong-turn", "x", None, "canonical_event"), ("current", "n", "misw", "canonical_event"),
                )
            ]
            db.executemany(f"INSERT INTO {typ}_events VALUES (?,?,?,?,?,?,?,?,?)", facts)
        for sql, name in (
            (source, "monitor_legacy_event_identity"),
            (api, "monitor_question_read_facts"),
            (api, "monitor_answer_read_facts"),
        ):
            body = sql.split(f"CREATE OR REPLACE VIEW `{prefix}{name}` AS\n", 1)[1].split(";", 1)[0]
            body = body.replace(f"`{prefix}", "`")
            body = sqlglot.transpile(body, read="bigquery", write="duckdb")[0]
            db.execute(f"CREATE VIEW {name} AS {body}")
        for typ in ("question", "answer"):
            result = db.execute(f"SELECT event_id,space_id,turn_id FROM monitor_{typ}_read_facts ORDER BY 1").fetchall()
            assert len(result) == 8
            assert {key: (space, turn) for key, space, turn in result if space is not None} == {
                "good": ("lcs", "t"),
                "current": ("misw", "n"),
            }
            assert db.execute(f"SELECT space_id,turn_id FROM {typ}_events WHERE event_id='good'").fetchone() == (None, None)
    finally:
        db.close()
