"""Exercise the production SQL against old facts and duplicate or contradictory raw evidence."""
from datetime import datetime, timedelta, timezone

import duckdb
import sqlglot

from app.jobs.refresh_analytics import render_sql
from app.settings import Settings


def test_old_space_is_read_only_and_requires_matching_raw_evidence():
    db = duckdb.connect()
    settings = Settings(_env_file=None)
    source = render_sql("create_source_tables.sql", settings)
    api = render_sql("create_api_views.sql", settings)
    prefix = f"{settings.monitor_project_id}.{settings.monitor_bq_dataset}."
    clock = datetime(2026, 11, 20, tzinfo=timezone.utc)
    try:
        db.execute("""CREATE TABLE monitor_event_source(event_family VARCHAR,event_id VARCHAR,source_ts TIMESTAMPTZ,
            event_ts TIMESTAMPTZ,user_id VARCHAR,request_id VARCHAR,conversation_id VARCHAR,turn_id VARCHAR,
            space_id VARCHAR,legacy_lcs_proven BOOLEAN,trace_id VARCHAR,mode VARCHAR,endpoint_class VARCHAR,payload_json VARCHAR)""")
        for typ, family in (("question", "question_received"), ("answer", "answer_completed")):
            db.execute(f"""CREATE TABLE {typ}_events(event_id VARCHAR, source_event_ts TIMESTAMPTZ,
                {typ}_ts TIMESTAMPTZ, user_id VARCHAR, request_id VARCHAR, conversation_id VARCHAR, turn_id VARCHAR,
                space_id VARCHAR, record_origin VARCHAR, trace_id VARCHAR, mode VARCHAR)""")
            def raw(key, user, space, proven, *, endpoint="ask_stream"):
                return (family, key, clock, clock, user, "r", "c", "t", space, proven, "tr", "internal",
                        endpoint, '{"valid_question":true}')

            db.executemany("INSERT INTO monitor_event_source VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
                raw("good", "u", None, True), raw("good", "u", None, True),
                raw("conflict", "u", None, True), raw("conflict", "u", "invalid", True),
                raw("wrong-user", "v", None, True), raw("unverified", "u", None, False),
                raw("different-bu", "u", "misw", True), raw("history", "u", None, True),
                raw("wrong-turn", "u", None, True), raw("literal-unknown", "u", None, True),
                raw("history-proof", "u", None, True), raw("wrong-mode", "u", None, True),
                raw("wrong-date", "u", None, True), raw("debug", "u", None, True, endpoint="debug_ask"),
                raw("known-bu-missing-turn", "u", None, True), raw("future-untagged", "u", None, False),
            ])
            facts = [
                (key, clock, clock, "u", "r", "c", turn, space, origin, None, "internal")
                for key, turn, space, origin in (
                    ("good", None, None, "canonical_event"), ("conflict", "t", None, "canonical_event"),
                    ("wrong-user", "t", None, "canonical_event"), ("unverified", "t", None, "canonical_event"),
                    ("different-bu", "t", None, "canonical_event"), ("history", "t", None, "firestore_history"),
                    ("wrong-turn", "x", None, "canonical_event"), ("current", "n", "misw", "canonical_event"),
                    ("literal-unknown", "t", "unattributed", "canonical_event"),
                    ("future-untagged", "t", "unattributed", "canonical_event"),
                    ("known-bu-missing-turn", None, "lcs", "canonical_event"),
                )
            ]
            for key, delta, mode in (("history-proof", timedelta(seconds=1), "internal"),
                                     ("wrong-mode", timedelta(0), "websearch"), ("wrong-date", timedelta(days=1), "internal"),
                                     ("debug", timedelta(0), "internal")):
                facts.append((key, clock - delta, clock - delta, "u", "r", "c", "t", None, "firestore_history", "tr", mode))
            db.executemany(f"INSERT INTO {typ}_events VALUES (?,?,?,?,?,?,?,?,?,?,?)", facts)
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
            assert len(result) == 15
            assert {key: (space, turn) for key, space, turn in result if space is not None} == {
                "good": ("lcs", "t"),
                "current": ("misw", "n"),
                "literal-unknown": ("lcs", "t"),
                "history-proof": ("lcs", "t"),
                **({"debug": ("lcs", "t")} if typ == "answer" else {}),
                "known-bu-missing-turn": ("lcs", "t"),
                "future-untagged": ("unattributed", "t"),
            }
            assert db.execute(f"SELECT space_id,turn_id FROM {typ}_events WHERE event_id='good'").fetchone() == (None, None)
    finally:
        db.close()


def test_replayed_facts_keep_their_turn_and_answer_after_raw_expires():
    """Execute the writer's actual MERGE matching/update/insert and both real readers."""
    import re

    settings = Settings(_env_file=None)
    dataset = f"{settings.monitor_project_id}.{settings.monitor_bq_dataset}."

    def render(name):
        return render_sql(name, settings).replace(f"`{dataset}", "`")

    def run(db, sql):
        return db.execute(sqlglot.transpile(sql, read="bigquery", write="duckdb")[0])

    ddl = render("create_fact_tables.sql")
    publisher = render("merge_incremental.sql")
    readers = render("create_api_views.sql")
    day = datetime(2026, 11, 28, 9, tzinfo=timezone.utc)
    db = duckdb.connect()
    try:
        db.execute("""CREATE TABLE monitor_legacy_event_identity (event_family VARCHAR, event_id VARCHAR,
            space_id VARCHAR, turn_id VARCHAR, user_id VARCHAR, request_id VARCHAR, conversation_id VARCHAR,
            trace_id VARCHAR, mode VARCHAR, valid_business_question BOOLEAN, source_ts TIMESTAMPTZ, event_ts TIMESTAMPTZ)""")
        for family in ("question", "answer"):
            name = f"{family}_events"
            definition = ddl.split(f"CREATE TABLE IF NOT EXISTS `{name}`", 1)[1].split("\nPARTITION BY", 1)[0]
            run(db, f"CREATE TABLE {name}" + definition)
            for field, kind in [("space_id", "VARCHAR"), ("history_identity_pending", "BOOLEAN")]:
                db.execute(f"ALTER TABLE {name} ADD COLUMN {field} {kind}")
            if family == "question":
                db.execute("ALTER TABLE question_events ADD COLUMN user_message_id VARCHAR")
            db.execute(f"CREATE TABLE incoming AS SELECT * FROM {name} WHERE FALSE")

            def insert(table, request, space, turn, origin):
                db.execute(f"""INSERT INTO {table} (event_id,user_id,roster_id,conversation_id,request_id,
                    space_id,turn_id,mode,trace_id,message_id,record_origin,{family}_date,{family}_ts,source_event_ts)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (f"{family}:{request}", "u", "r", "c", request, space, turn,
                    "internal", request, "m", origin, day.date(), day, day))

            for request, space, turn, origin in [
                ("old", None, None, "canonical_event"), ("retry", "unattributed", "t", "canonical_event"),
                ("history", None, "other", "firestore_history"), ("unknown", None, "?", "firestore_history"),
            ]:
                insert(name, request, space, turn, origin)
            for request, turn in [("old", "t"), ("retry", "t"), ("history", "other"), ("new", "new")]:
                insert("incoming", request, "lcs", turn, "canonical_event")
            # Feed admitted receipt rows directly. Keep the production MERGE key,
            # partition fence and every UPDATE/INSERT clause intact.
            statement = publisher.split(f"MERGE `{name}` target\n", 1)[1].split(";", 1)[0]
            clauses = statement.split(") source\nON target.event_id", 1)[1]
            clauses = re.sub("event_partition_(start|end)", "DATE '2026-11-28'", clauses)
            merge_sql = f"MERGE `{name}` target USING incoming source ON target.event_id" + clauses
            run(db, merge_sql)
            run(db, merge_sql)
            db.execute("DROP TABLE incoming")
            reader = readers.split(f"CREATE OR REPLACE VIEW `monitor_{family}_read_facts` AS\n", 1)[1].split(";", 1)[0]
            run(db, f"CREATE VIEW read_{family} AS " + reader)
            assert db.execute(f"SELECT COUNT(*) FROM read_{family}").fetchone() == (5,)

        assert db.execute("""SELECT COUNT(*), COUNT(DISTINCT q.turn_id)
              FROM read_question q JOIN read_answer a USING (user_id,roster_id,conversation_id,space_id,request_id,turn_id)
              WHERE q.space_id='lcs' AND q.record_origin='canonical_event' AND a.record_origin='canonical_event'
              """).fetchone() == (4, 3)
        assert db.execute("SELECT space_id FROM read_question WHERE request_id='unknown'").fetchone() == (None,)
    finally:
        db.close()
