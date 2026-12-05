"""Loopback acceptance fixture. Firestore is an emulator; DuckDB executes translated Monitor SQL."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
from zoneinfo import ZoneInfo

import duckdb
import sqlglot
from sqlglot import exp
import uvicorn

from app.jobs.person_replay import PersonReplay, render_fallback_sql
from app.jobs.rebuild_history import ANSWER_SCHEMA, QUESTION_SCHEMA
from app.jobs.news_usage_ingestion import render_news_usage_sql
from app.jobs.refresh_analytics import render_sql
from e2e.local_browser_server import local_app
from e2e.replay_browser_fixture import LocalNews, RID, ROOT, SUBJECT, news_owners, read_turn_evidence
from test_news_usage_service import _event

TZ = ZoneInfo("Asia/Tokyo")
DB_TYPES = {"STRING": "VARCHAR", "TIMESTAMP": "TIMESTAMPTZ", "INT64": "BIGINT", "BOOL": "BOOLEAN", "DATE": "DATE"}


def instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value


def bind_replay_input(node):
    """Bind the two array parameters to their typed local rows, preserving input positions."""
    if not isinstance(node, exp.Unnest) or len(node.expressions) != 1:
        return node
    param = node.expressions[0]
    if not isinstance(param, exp.Parameter) or param.name not in {"replay_questions", "replay_answers"}:
        return node
    table = "input_" + param.name.removeprefix("replay_")
    element = next(iter(node.alias_column_names), None)
    offset = node.args.get("offset")
    if not offset:
        return exp.select("payload.*").from_(table).subquery(alias=element)
    # BigQuery's a.* contains only the payload. The offset is a separate binding.
    fields = exp.alias_("payload", element) if element else "payload.*"
    return exp.select(fields, exp.alias_("input_position", offset.name)).from_(table).subquery()


class LocalPublisher:
    start = datetime(2026, 11, 14, tzinfo=timezone.utc)

    def __init__(self, records):
        self.records = records
        self.db = duckdb.connect()
        self.db.execute("SET TimeZone='UTC'")
        self.db.execute("CREATE SCHEMA safe; CREATE MACRO safe.json(x) AS TRY_CAST(x AS JSON)")
        self.available = False
        self.calls = 0
        self.snapshots = []

    def sql(self, text):
        text = text.replace(self.dataset + ".", "")
        for statement in sqlglot.parse(text, read="bigquery"):
            if statement is not None:
                self.db.execute(statement.transform(bind_replay_input, copy=False).sql(dialect="duckdb"))

    def stage_replay_inputs(self, facts):
        for family, schema in (("questions", QUESTION_SCHEMA), ("answers", ANSWER_SCHEMA)):
            # A worker slice starts a new BigQuery script. DuckDB reuses one connection.
            self.db.execute(f"DROP TABLE IF EXISTS _replay_{family}")
            self.db.execute(f"DROP TABLE IF EXISTS _replay_blocked_{family}")
            columns = ", ".join(f"{col} {DB_TYPES[typ]}" for col, typ in schema)
            self.db.execute(f"CREATE OR REPLACE TEMP TABLE input_{family} (input_position BIGINT, payload STRUCT({columns}))")
            for position, row in enumerate(facts[family]):
                self.db.execute(f"INSERT INTO input_{family} VALUES (?, ?)",
                                [position, {col: row.get(col) for col, _ in schema}])

    def seed(self, settings, directory, client, now):
        self.directory = directory
        self.settings = settings
        self.replay = PersonReplay(settings, directory, client)
        self.dataset = f"{settings.monitor_project_id}.{settings.monitor_bq_dataset}"
        self.now = now
        root = client.collection(settings.monitor_firestore_chat_collection).document(ROOT)
        old = self.start - timedelta(days=1)
        directory.put_user({"roster_id": RID, "name": "検証社員", "email": "local-01@example.invalid", "area": "関西",
                            "area_key": "関西", "workplace": "大阪", "role": "社員MR", "department": "MR(DM)",
                            "mr_experience": "1年", "label_ids": [], "is_active": True, "created_at": old,
                            "updated_at": old, "user_id": SUBJECT, "chat_user_id": ROOT, "identity_bound_at": old})
        root.set({"identityVerified": True, "subject": SUBJECT, "userEmail": "local-01@example.invalid"})
        chat = root.collection("conversations").document("annual")
        chat.set({"createdAt": self.start + timedelta(days=1), "updatedAt": self.start + timedelta(days=5),
                  "title": "過去の質問", "attemptContractVersion": 1})
        # The same Firestore receipts must exist regardless of Cloud Logging delivery order.
        questions = (r["jsonPayload"] for r in self.records if r["jsonPayload"].get("event_family") == "question_received")
        for i, q in enumerate(sorted(questions, key=lambda q: (instant(q["event_ts"]), q["event_id"]))):
            at = instant(q["event_ts"])
            turn = q["turn_id"] or "t1"
            user_msg = f"u{i}"
            # All stored messages and receipts are also legacy records without BU fields.
            for mid, role in ((user_msg, "user"), (q["message_id"], "assistant")):
                chat.collection("messages").document(mid).set({"id": mid, "turnId": turn, "role": role, "status": "done",
                    "timestamp": at, "requestId": q["request_id"], "traceId": q["trace_id"], "modeAtSend": "internal",
                    "content": "合成資料"})
            chat.collection("message_attempts").document(f"attempt-{i}").set({"attemptId": f"attempt-{i}",
                "conversationId": "annual", "turnId": turn, "requestId": q["request_id"], "userMessageId": user_msg,
                "assistantMessageId": q["message_id"], "requestAcceptedAt": at, "mode": "internal"})
        self.news = LocalNews(directory.get_user(RID), {}, self.start, now)
        self.db.execute("CREATE TABLE run_googleapis_com_stdout(timestamp TIMESTAMPTZ, insertId VARCHAR, resource JSON, jsonPayload JSON)")
        for rec in self.records + self.records:  # redelivery of identical producer IDs
            self.db.execute("INSERT INTO run_googleapis_com_stdout VALUES (?, ?, ?, ?)",
                            [rec["timestamp"], rec["insertId"], json.dumps(rec["resource"]), json.dumps(rec["jsonPayload"])])
        source_views = render_sql("create_source_tables.sql", settings).split("CREATE OR REPLACE VIEW")[1:]
        for view in source_views:
            if view.startswith(f" `{self.dataset}.http_request_source`"):
                continue  # This fixture seeds application logs only.
            self.sql("CREATE OR REPLACE VIEW" + view)
        self.sql(render_news_usage_sql("create_news_usage_source.sql", settings))
        ddl = render_sql("create_fact_tables.sql", settings)
        for table, extras in (
                ("question_events", {"space_id":"VARCHAR", "user_message_id":"VARCHAR", "history_identity_pending":"BOOLEAN"}),
                ("answer_events", {"space_id":"VARCHAR", "latency_evidence":"VARCHAR", "history_identity_pending":"BOOLEAN"}),
                ("answer_action_events", {})):
            cols = re.search(rf"\.{table}` (\(.*?\n\))", ddl, re.S).group(1)
            self.sql(f"CREATE TABLE {table} " + cols)
            for column, dtype in extras.items():
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {dtype}")
            self.db.execute(f"CREATE UNIQUE INDEX idx_{table} ON {table}(event_id)")
        read_views = render_sql("create_api_views.sql", settings).split("CREATE OR REPLACE TABLE FUNCTION", 1)[0]
        self.sql(read_views)
        self.db.execute("CREATE TABLE _run_scope_by_user (user_id VARCHAR,roster_id VARCHAR,roster_match_count INTEGER)")
        self.db.execute("INSERT INTO _run_scope_by_user VALUES (?,?,1)", [SUBJECT,RID])
        self.db.execute("CREATE TABLE _history_attempt_decisions (family VARCHAR,old_id VARCHAR,user_id VARCHAR,"
                        "roster_id VARCHAR,conversation_id VARCHAR,space_id VARCHAR,resolved BOOLEAN,fact_date DATE)")
        self.db.execute("CREATE TABLE _run_event_issues (source_event_hash VARCHAR,disposition VARCHAR,issue_code VARCHAR)")
        self.db.execute("CREATE TABLE _conversation_repair_issues (roster_id VARCHAR, event_id VARCHAR)")
        return [], self.news

    def attach(self, app, facts):
        self.facts = facts

        @app.post("/_fixture/worker/{source}")
        def work(source: str, available: bool):
            assert source in {"chat","news"}
            from app.jobs.history_replay import run_replay_slice
            self.available = available
            result = run_replay_slice(self.replay, source, self.start, self.now, self.publish,
                                      identity_rows=[{"user_id": SUBJECT,"roster_id": RID}])
            return {"worker": result, "snapshot": self.snapshots[-1] if self.snapshots else {}}

    def questions(self, batch):
        key = batch.targets[0].key
        merge = render_sql("merge_incremental.sql", self.settings)
        case = re.search(r"event\.\* REPLACE \(\s*(CASE.*?END) AS space_id", merge, re.S).group(1)
        # Raw availability is the only fault injection. Both the occurrence date and
        # the received partition must match the selected person's current worker slice.
        self.db.execute(f"""
            CREATE OR REPLACE TEMP TABLE _run_monitor_source AS
            SELECT DISTINCT event.* REPLACE (({case}) AS space_id), ? AS roster_id,
                   sha256(event.event_id || '/' || event.insert_id) AS source_event_hash,
                   event_ts AS replay_occurred_ts
            FROM monitor_event_source event WHERE event_ts >= ? AND event_ts < ?
              AND source_ts >= ? AND source_ts < ? AND user_id = ? AND (? OR request_id = 'r1')""",
            [key["roster_id"], key["occurred_start"], key["occurred_end"], key["delivery_start"], key["delivery_end"],
             key["user_id"], self.available])
        self.db.execute("CREATE OR REPLACE TEMP TABLE _run_admissible_monitor_events AS SELECT * FROM _run_monitor_source")
        date_start = self.start.astimezone(TZ).date()
        date_end = self.now.astimezone(TZ).date()
        def partitions(sql):
            for name in ("event_partition_start", "affected_answer_partition_start", "DATE(@analytics_start, @replay_timezone)", "DATE(@replay_count_start, @replay_timezone)"):
                sql = sql.replace(name, f"DATE '{date_start}'")
            for name in ("event_partition_end", "affected_answer_partition_end", "DATE(@window_end, @replay_timezone)", "DATE(@replay_count_end, @replay_timezone)"):
                sql = sql.replace(name, f"DATE '{date_end}'")
            return sql
        for table in ("question_events","answer_events"):
            canonical = merge.split(f"MERGE `{self.dataset}.{table}` target", 1)[1].split(";", 1)[0]
            self.sql(partitions(f"MERGE {table} target" + canonical))
        observed = self.db.execute("SELECT turn_id FROM question_events WHERE request_id='r1'").fetchone()
        self.raw_turn = observed[0] if observed else None
        self.stage_replay_inputs(batch.facts)
        self.sql(partitions(render_fallback_sql(render_sql("merge_history.sql", self.settings), self.dataset)))
        affected = merge.split("CREATE TEMP TABLE _run_affected_request_ids AS", 1)[1].split(";", 1)[0]
        self.sql("CREATE OR REPLACE TEMP TABLE _run_affected_request_ids AS " + affected)
        outcome_script = render_sql("finalize_answer_measurement.sql", self.settings)
        # This adapter supplies the replay half of the same union as production.
        self.db.execute("CREATE OR REPLACE TEMP TABLE empty_hourly_answers AS SELECT payload.*, 'answer' AS family "
                        "FROM input_answers WHERE FALSE")
        prepare, recovery = outcome_script.split("IF EXISTS (SELECT 1 FROM _stored_answer_receipts) THEN", 1)
        for table in ("_matched_stored_answers", "_stored_answer_receipts"):
            self.db.execute(f"DROP TABLE IF EXISTS {table}")
        self.sql(partitions(prepare).replace("UNNEST(@attempt_evidence)", "empty_hourly_answers")
                 .replace("_admitted_persistence_replay", "_replay_answers"))
        matches, evaluate = recovery.split("CREATE TEMP TABLE _matched_stored_answers AS", 1)[1].split("END IF;", 1)
        self.sql(partitions("CREATE TEMP TABLE _matched_stored_answers AS" + matches))
        self.sql(partitions(evaluate))
        # Exercise the same per-person receipt SQL the actual BigQuery publication returns.
        self.db.execute("CREATE OR REPLACE TEMP TABLE targets AS SELECT ? AS roster_id, ? AS user_id,"
                        "? AS occurred_start, ? AS occurred_end, ? AS delivery_start, ? AS delivery_end,"
                        "? AS start_at, ? AS end_at, ? AS final_counts", [key[k] for k in ("roster_id", "user_id", "occurred_start",
                            "occurred_end", "delivery_start", "delivery_end", "start_at", "end_at")]
                        + [batch.parameters()[0].values[0].struct_values["final_counts"]])
        receipt = render_sql("person_replay_chat_receipt.sql", self.settings)
        receipt = receipt.split("ARRAY(", 1)[1].rsplit(");", 1)[0].replace("UNNEST(@replay_targets)", "targets")
        receipt = partitions(receipt).replace("SELECT AS STRUCT counts.roster_id", "SELECT counts.roster_id")
        receipt = receipt.replace("DATE(t.start_at, @replay_timezone)", "DATE(t.start_at, 'Asia/Tokyo')").replace(
            "DATE(t.end_at, @replay_timezone)", "DATE(t.end_at, 'Asia/Tokyo')")
        # Retention comes from the synthetic partition-availability fixture in publish().
        receipt = receipt.replace("replay_oldest_partition, replay_expiration_days,", "").replace(
            "coverage.retained_micros, coverage.delivery_retained_micros,", "").replace(
            "JOIN _person_replay_retention coverage USING (roster_id)", "")
        self.sql("CREATE OR REPLACE TEMP TABLE chat_receipt AS " + receipt)
        result = self.db.execute("SELECT * FROM chat_receipt")
        self.chat_receipt = dict(zip([c[0] for c in result.description], result.fetchone()))
        api = render_sql("create_api_views.sql", self.settings)
        fields = api.split("AS question_measurement_profile,",1)[1].split("  FROM axis_owned_questions",1)[0]
        join = api.split("LEFT JOIN canonical_answers answer",1)[1].split("  LEFT JOIN `",1)[0]
        self.sql("CREATE OR REPLACE TEMP VIEW local_activity AS SELECT q.*, " + fields
                 + " FROM monitor_question_read_facts q LEFT JOIN monitor_answer_read_facts answer " + join)
        rows = self.db.execute("SELECT * FROM local_activity ORDER BY event_id")
        names = [c[0] for c in rows.description]
        events = {}
        for values in rows.fetchall():
            row = dict(zip(names, values))
            row.update(question_event_id=row["event_id"], area_key="関西")
            events[row["event_id"]] = row
        read_turn_evidence(events)
        self.facts.rows = list(events.values())

    def clicks(self, batch):
        key = batch.targets[0].key
        bounds = [key[name] for name in ("occurred_start", "occurred_end", "delivery_start", "delivery_end")]
        source = self.db.execute("""
            SELECT DISTINCT event_id, user_id, event_ts, source_ts, payload_json
            FROM news_usage_event_source
            WHERE COALESCE(event_ts, source_ts) >= ? AND COALESCE(event_ts, source_ts) < ?
              AND source_ts >= ? AND source_ts < ?
            """, bounds).fetchall() if self.available else []
        raw = {eid: (at, user, "") for eid, user, at, _, _ in source}
        arrivals = {eid: arrival for eid, _, _, arrival, _ in source}
        data = {eid: json.loads(payload) for eid, _, _, _, payload in source}
        owners = news_owners(batch, raw, arrivals)
        for eid, (rid, subject) in owners.items():
            at = raw[eid][0]
            self.news.events[eid] = {
                **_event("detail_view", 1, content=True), **data[eid],
                "event_id": eid, "occurred_at": at, "usage_date_jst": at.astimezone(TZ).date(),
                "user_id": subject, "roster_id": rid, "ingested_roster_id": rid,
                "source_service": "lcs-rag-app", "publication_run_id": "news-local",
                "roster_snapshot_run_id": "browser-local", "publication_data_through": self.now,
            }
        target = batch.parameters()[0].values[0]
        confirmed = sum(event["ingested_roster_id"] == key["roster_id"]
                        and key["occurred_start"] <= event["occurred_at"] < key["occurred_end"]
                        for event in self.news.events.values())
        return {"raw_count": len(owners), "fallback_count": 0,
                "confirmed_canonical": confirmed if target.struct_values["final_counts"] else None}

    def publish(self, batch):
        self.calls += 1
        if batch.source == "chat":
            self.questions(batch)
            counts = self.chat_receipt
        else:
            counts = self.clicks(batch)
        key = batch.targets[0].key
        snapshot = {
            "source": batch.source,
            "available": self.available,
            "facts": [(r["request_id"], r["space_id"], r["turn_id"]) for r in self.facts.rows],
            "newsCount": len(self.news.events),
            "rawTurnBeforeReceipt": getattr(self, "raw_turn", None),
            "from": key["start_at"], "to": key["end_at"],
            "arrivalFrom": key["delivery_start"], "arrivalTo": key["delivery_end"],
        }
        self.snapshots.append(snapshot)

        def retained_micros(start, end):
            return int((key[end] - key[start]).total_seconds() * 1_000_000) if self.available else 0

        receipt = {
            **counts, "roster_id": RID, "snapshot_ready": True,
            "oldest_partition": self.start if self.available else None,
            "retained_micros": retained_micros("start_at", "end_at"),
            "delivery_retained_micros": retained_micros("delivery_start", "delivery_end"),
        }
        return {"status": "succeeded", "runId": f"local-range-{self.calls}", "personReplayReceipts": [receipt]}


if __name__ == "__main__":
    events = json.loads(Path(os.environ["MONITOR_ARCHIVE_FIXTURE"]).read_text())
    uvicorn.run(local_app(history_fixture=LocalPublisher(events)), host="127.0.0.1",
                port=int(os.environ["MONITOR_LOCAL_PORT"]))
