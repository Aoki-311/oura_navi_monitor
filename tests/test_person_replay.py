from datetime import timedelta
from hashlib import sha256
import re
import sqlite3

from google.api_core.exceptions import ServiceUnavailable

from app.jobs import backfill_roster_history as history
from app.jobs.person_replay import PersonReplay, generation_for
from app.jobs.refresh_analytics import render_publish_sql
from app.settings import Settings
from scripts.dry_run_monitor_sql import _publish_parameters
from test_roster_history_backfill import Directory, Firestore, user, settings, END


class QueueDirectory(Directory):
    def acknowledge_replay(self, rid, source, generation, through, receipt):
        row = next(item for item in self.users if item["roster_id"] == rid)
        if generation_for(row) != generation:
            return False
        prior = row.setdefault("identity_replay_result", {}).get(source) or {}
        if prior.get("generation") == generation and prior.get("through") != through:
            return False
        row["identity_replay_result"][source] = receipt
        return True


def test_duckdb_replay_offsets_identify_array_entries_even_when_event_ids_match():
    from app.jobs.rebuild_history import ANSWER_SCHEMA, QUESTION_SCHEMA
    from e2e.range_replay_fixture import LocalPublisher

    publisher = LocalPublisher([])
    publisher.dataset = "local.monitor"
    for request_ids in (["second", "first"], ["first", "second"], []):
        rows = [{"event_id": "shared", "request_id": rid} for rid in request_ids]
        publisher.stage_replay_inputs({"questions": rows, "answers": rows})
        for family, schema in (("questions", QUESTION_SCHEMA), ("answers", ANSWER_SCHEMA)):
            publisher.sql(f"""
                CREATE OR REPLACE TEMP TABLE positions AS
                SELECT a.*, input_offset FROM UNNEST(@replay_{family}) a WITH OFFSET AS input_offset;
                CREATE OR REPLACE TEMP TABLE plain AS SELECT a.* FROM UNNEST(@replay_{family}) a;
            """)
            payload_columns = [name for name, _ in schema]
            assert publisher.db.table("plain").columns == payload_columns
            assert publisher.db.table("positions").columns == [*payload_columns, "input_offset"]
            result = publisher.db.execute("SELECT input_offset, request_id FROM positions ORDER BY input_offset")
            assert result.fetchall() == list(enumerate(request_ids))


def evidence(batch, *, raw=1, fallback=0, blocked=0, available=True):
    return [dict(roster_id=t.key["roster_id"], raw_count=raw, fallback_count=fallback,
                 quarantined_count=blocked, oldest_partition=t.first if available else None,
                 first_observed=t.key["start_at"], expiration_days=90,
                 delivery_retained_micros=round((t.key.get("delivery_end", t.key["end_at"]) - t.key.get("delivery_start", t.key["start_at"])).total_seconds()*1_000_000) if available else 0,
                 retained_micros=round((t.key["end_at"]-t.key["start_at"]).total_seconds()*1_000_000) if available else 0)
            for t in batch.targets]


def test_dormant_chat_real_compiler_retry_after_commit_and_late_binding():
    first = END - timedelta(days=7)
    directory = QueueDirectory([user(identity_replay_pending=END), user("other", identity_replay_pending=END)])
    replay = PersonReplay(settings(), directory, Firestore())
    trusted = [dict(roster_id="r1", user_id="subject-r1")]
    a = replay.prepare("chat", first, END, trusted)
    assert [t.key["roster_id"] for t in a.targets] == ["r1"]
    assert [q["event_id"] for q in a.facts["questions"]] == ["question:req1"]
    assert [q["event_id"] for q in a.facts["answers"]] == ["answer:req1"]
    # No acknowledgement on transport failure: the same immutable facts get the same IDs.
    b = replay.prepare("chat", first, END, trusted)
    assert [row["event_id"] for row in b.facts["answers"]] == ["answer:req1"]
    assert b.finish(directory, evidence(b, raw=0, fallback=2, available=False), "second") == 1
    assert a.finish(directory, evidence(a), "stale") == 0
    receipt = directory.users[0]["identity_replay_result"]["chat"]
    assert (receipt["fallbackCount"], receipt["rawCount"], receipt["state"]) == (2, 0, "partial")
    assert receipt["verifiedSpaces"] == ["lcs"] and receipt["unavailableFields"]
    assert replay.prepare("chat", first, END, trusted).targets == []


def test_generation_changes_between_commit_and_ack_and_does_not_consume_new_work():
    directory = QueueDirectory([user(identity_replay_pending=END)])
    replay = PersonReplay(settings(), directory, Firestore())
    a = replay.prepare("news", END - timedelta(days=6), END)
    directory.users[0]["identity_replay_pending"] = END + timedelta(days=1)
    assert a.finish(directory, evidence(a), "old") == 0
    b = replay.prepare("news", END - timedelta(days=6), END + timedelta(days=1))
    assert b.targets[0].generation != a.targets[0].generation


def test_old_generation_visits_full_retained_window_and_advances_after_each_commit():
    start = END - timedelta(days=70)
    directory = QueueDirectory([user(created_at=start - timedelta(days=350))])
    replay = PersonReplay(settings(), directory, Firestore())
    first = replay.prepare("news", start, END)
    assert first.targets[0].key["end_at"] == start + timedelta(days=30)
    first.finish(directory, evidence(first), "1")
    second = replay.prepare("news", start, END + timedelta(days=1))
    assert second.targets[0].key["start_at"] == start + timedelta(days=30)
    second.finish(directory, evidence(second), "2")
    last = replay.prepare("news", start, END + timedelta(days=2))
    assert last.targets[0].key["end_at"] == END
    last.finish(directory, evidence(last), "3")
    assert not replay.prepare("news", start, END + timedelta(days=3)).targets
    assert directory.users[0]["identity_replay_result"]["news"]["rawCount"] == 3


def test_firestore_outage_is_per_person_retries_and_retains_previous_counters(monkeypatch):
    original = history.compile_selected
    def read(settings, client, users, *args, **kwargs):
        if users[0]["roster_id"] == "unavailable":
            raise ServiceUnavailable("offline fixture")
        return original(settings, client, users, *args, **kwargs)
    monkeypatch.setattr(history, "compile_selected", read)
    directory = QueueDirectory([user(identity_replay_pending=END), user("unavailable", identity_replay_pending=END)])
    replay = PersonReplay(settings(), directory, Firestore())
    first = replay.prepare("chat", END - timedelta(days=6), END)
    assert first.finish(directory, evidence(first), "first") == 2
    receipts = [row["identity_replay_result"]["chat"] for row in directory.users]
    assert receipts[0]["state"] == "completed"
    assert receipts[1]["state"] == "pending" and receipts[1]["through"] is None
    retry = replay.prepare("chat", END - timedelta(days=6), END)
    assert [item.key["roster_id"] for item in retry.targets] == ["unavailable"]
    assert retry.targets[0].key["end_at"] - retry.targets[0].key["start_at"] == timedelta(days=3)


def test_news_email_windows_are_period_bound_not_guesses():
    start = END - timedelta(days=10)
    user_row = user(identity_replay_pending=END, identity_email_since=END - timedelta(days=2),
                    identity_email_history=[dict(email="old@example.com", subject="subject-r1",
                                                 observed_from=start, change_observed_at=END - timedelta(days=2)),
                                            dict(email="unproven@example.com", subject="wrong-owner")])
    result = PersonReplay(settings(), QueueDirectory([user_row]), Firestore()).prepare("news", start, END)
    alias, = result.targets[0].aliases
    assert alias["valid_from"] == start and alias["valid_until"] == END - timedelta(days=2)
    assert alias["email_hash"] == sha256(b"old@example.com").hexdigest()
    assert result.targets[0].issues == ["historical_email_ownership_unconfirmed"]
    # Execute the same temporal ownership predicates the News publisher uses.
    from app.jobs.news_usage_ingestion import render_news_usage_sql
    sql = render_news_usage_sql("publish_news_usage.sql", Settings())
    predicates = re.search(r"JOIN UNNEST\(@replay_email_aliases\) alias ON (.*?)\n  JOIN _news_ready_replay_targets", sql, re.S)[1]
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE alias(email_hash,valid_from,valid_until)")
    db.execute("INSERT INTO alias VALUES(?,?,?)", (alias["email_hash"], start.timestamp(), alias["valid_until"].timestamp()))
    db.execute("CREATE TABLE e(actor_email_hash, occurred_at)")
    db.executemany("INSERT INTO e VALUES(?,?)", [(alias["email_hash"], ts.timestamp()) for ts in
                       (start - timedelta(seconds=1), start, alias["valid_until"], END)])
    assert db.execute("SELECT occurred_at FROM e JOIN alias ON " + predicates).fetchall() == [(start.timestamp(),)]


def test_complete_publication_and_preflight_parameters_cover_replay():
    configuration = Settings(monitor_analytics_start_at="2026-08-02T00:00:00Z")
    sql = render_publish_sql(configuration)
    references = set(re.findall(r"(?<!@)@(\w+)", re.sub(r"--[^\n]*", "", sql)))
    assert references <= {param.name for param in _publish_parameters(configuration)}
    assert sql.index("publisher lease or expected watermark changed") < sql.index("_replay_questions")
    assert sql.index("_replay_questions") < sql.index("ROLLBACK TRANSACTION")


def test_dated_replay_conflicts_block_only_the_matching_input_offset():
    sql = render_publish_sql(Settings())
    for family, kind, day_column in (("questions", "question", "question_date"),
                                     ("answers", "answer", "answer_date")):
        start = f"CREATE TEMP TABLE _replay_blocked_{family} AS"
        block = sql.split(start, 1)[1].split(";", 1)[0]
        block = block.replace(f"UNNEST(@replay_{family}) a WITH OFFSET AS input_offset", "incoming a")
        block = re.sub(r"`[^`]+\." + kind + r"_events`", "facts", block)
        block = block.replace("DATE(@analytics_start, @replay_timezone)", "10").replace(
            "DATE(@window_end, @replay_timezone)", "20")
        columns = "event_id,user_id,conversation_id,message_id,request_id,space_id,roster_id,turn_id,trace_id"
        shared = ("event", "u", "conversation", "message", "request", "lcs", "roster", "turn", "trace")
        with sqlite3.connect(":memory:") as db:
            db.execute(f"CREATE TABLE incoming(input_offset, user_message_id, {columns})")
            db.execute(f"CREATE TABLE facts({day_column}, {columns})")
            db.execute(f"CREATE TABLE _run_monitor_source(event_family, source_event_hash, {columns})")
            db.execute("CREATE TABLE _run_event_issues(source_event_hash, disposition)")
            db.execute("INSERT INTO facts VALUES (15,?,?,?,?,?,?,?,?,?)", shared)
            # A contradicting turn blocks only this copy of the ID; a second exact copy stays eligible.
            db.executemany("INSERT INTO incoming VALUES(?,NULL,?,?,?,?,?,?,?,?,?)", [
                (0, *shared[:7], "other", shared[8]), (1, *shared)])
            # Out-of-range collisions cannot exclude an otherwise valid input.
            db.execute("INSERT INTO facts VALUES (9,?,?,?,?,?,?,?,?,?)", (*shared[:7], "outside", shared[8]))
            # The namespace guard on reused request IDs also applies to quarantined raw events.
            other = ("another-event","other","chat","m","request","misw","other","t","other-trace")
            event_family = "question_received" if family == "questions" else "answer_completed"
            db.execute("INSERT INTO _run_monitor_source VALUES(?,?,?,?,?,?,?,?,?,?,?)", (event_family, "raw", *other))
            db.execute("INSERT INTO _run_event_issues VALUES('raw','row_quarantined')")
            db.execute(start + block)
            predicate = sql.split(f") AND NOT EXISTS (SELECT 1 FROM _replay_blocked_{family} ", 1)[1].split(")\n", 1)[0]
            assert db.execute(f"SELECT candidate_offset FROM (SELECT input_offset AS candidate_offset FROM incoming) "
                              f"WHERE NOT EXISTS (SELECT 1 FROM _replay_blocked_{family} " + predicate + ")").fetchall() == [(1,)]
            db.execute("UPDATE _run_monitor_source SET space_id='lcs'")
            assert set(db.execute(block)) == {(0,), (1,)}


def test_news_stale_snapshot_defers_old_email_until_published_roster_matches():
    from app.jobs.news_usage_ingestion import render_news_usage_sql
    start = END - timedelta(days=5)
    directory = QueueDirectory([user(identity_replay_pending=END, identity_email_since=start)])
    replay = PersonReplay(settings(), directory, Firestore())
    sql = render_news_usage_sql("publish_news_usage.sql", Settings())
    predicate = sql.split("JOIN _news_usage_roster_snapshot scope ON ", 1)[1].split(";", 1)[0]
    db = sqlite3.connect(":memory:")
    columns = "(roster_id,user_id,actor_email_hash,email_verified_since,user_map_scope_enabled)"
    db.execute("CREATE TABLE scope " + columns)
    db.execute("CREATE TABLE t(roster_id,user_id,email_hash,email_since,in_news_scope)")
    first = replay.prepare("news", start, END)
    key = first.targets[0].key
    db.execute("INSERT INTO t VALUES(?,?,?,?,1)", (key["roster_id"], key["user_id"], key["email_hash"], start.timestamp()))
    db.execute("INSERT INTO scope VALUES(?,?,?,?,1)", (key["roster_id"], key["user_id"], "prior-address", start.timestamp()))
    count = lambda: db.execute("SELECT count(*) FROM t JOIN scope ON " + predicate).fetchone()[0]
    assert count() == 0
    first.finish(directory, [{**evidence(first)[0], "snapshot_ready": False}], "old-roster")
    waiting = directory.users[0]["identity_replay_result"]["news"]
    assert waiting["state"] == "pending" and waiting["through"] is None and "awaiting_published_roster" in waiting["reason"]
    db.execute("UPDATE scope SET actor_email_hash=?", (key["email_hash"],))
    assert count() == 1
    second = replay.prepare("news", start, END)
    assert second.targets[0].key["start_at"] == start
    second.finish(directory, [{**evidence(second)[0], "snapshot_ready": True}], "new-roster")
    assert directory.users[0]["identity_replay_result"]["news"]["rawCount"] == 1


def test_invalid_person_checkpoint_restarts_only_that_person():
    start = END - timedelta(days=3)
    generation = END.isoformat()
    users = [user(identity_replay_pending=END, identity_replay_result=["legacy bad shape"]),
             user("bad", identity_replay_pending=END, identity_replay_result={"news":
                 {"generation": generation, "state": "completed", "through": "not-a-date", "targetEnd": generation}}),
             user("future", identity_replay_pending=END, identity_replay_result={"news":
                 {"generation": generation, "state": "completed", "through": "2200-01-01T00:00:00Z", "targetEnd": generation}})]
    batch = PersonReplay(settings(), QueueDirectory(users), Firestore()).prepare("news", start, END)
    assert {item.key["roster_id"] for item in batch.targets} == {"r1", "bad", "future"}
    assert all(item.key["start_at"] == start for item in batch.targets)


def test_later_canonical_event_repairs_only_its_own_dated_history():
    from pathlib import Path
    from app.jobs.person_replay import render_fallback_sql
    root = Path(__file__).parents[1] / "sql"
    merge = (root / "merge_incremental.sql").read_text()
    decision = merge.split("CREATE TEMP TABLE _history_attempt_decisions AS", 1)[1].split(";", 1)[0]
    decision = (decision.replace("LOGICAL_AND(", "MIN(")
                .replace("COUNTIF(strong)", "SUM(CASE WHEN strong THEN 1 ELSE 0 END)")
                .replace("COUNTIF(strong AND originals = 1 AND placeholders = 1)",
                         "SUM(CASE WHEN strong AND originals = 1 AND placeholders = 1 THEN 1 ELSE 0 END)")
                .replace("TIMESTAMP_TRUNC(h.event_ts, SECOND)", "SUBSTR(h.event_ts,1,19)")
                .replace("TIMESTAMP_TRUNC(c.event_ts, SECOND)", "SUBSTR(c.event_ts,1,19)"))
    family = "question"
    dataset = "example.monitor"
    history = (root / "merge_history.sql").read_text().replace("${PROJECT_ID}.${DATASET_ID}", dataset)
    reverse = render_fallback_sql(history, dataset).split("WHERE NOT EXISTS (", 1)[1].split(") AND NOT EXISTS", 1)[0]
    physical = merge.split("DELETE FROM `${PROJECT_ID}.${DATASET_ID}.question_events` target WHERE ", 1)[1].split(";", 1)[0]
    physical = physical.replace("event_partition_start", "'01'").replace("event_partition_end", "'04'")
    pending = merge.split("UPDATE `${PROJECT_ID}.${DATASET_ID}.question_events` target SET ", 1)[1].split(";", 1)[0]
    pending = pending.replace("event_partition_start", "'01'").replace("event_partition_end", "'04'")
    columns = ["family", "user_id", "roster_id", "conversation_id", "space_id", "event_id", "request_id",
               "message_id", "trace_id", "turn_id", "event_ts", "fact_date", "record_origin"]
    t = dict(zip(columns, [family, "u", "p", "c", "lcs", "question:old", "history:old", "user-message",
                           "trace", "turn", "late-evening", "01", "firestore_history"]))
    raw = dict(t, event_id="question:r", request_id="r", message_id="assistant-message",
               event_ts="next-morning", fact_date="02", record_origin="canonical_event")
    cases = [
        ([raw], True),  # same trace connects user-side and assistant-side message IDs across partitions.
        ([dict(raw, trace_id=None, message_id=t["message_id"])], True),
        ([dict(raw, trace_id=None)], False),  # same turn is insufficient.
        ([dict(raw, turn_id="other")], False),  # same trace, contradictory turn.
        ([raw, dict(raw, event_id="question:r2", request_id="r2")], False),  # trace is not unique.
        ([dict(raw, user_id="other")], None), ([dict(raw, roster_id="other")], None),
        ([dict(raw, space_id="misw")], None), ([dict(raw, conversation_id="other")], None),
        ([dict(raw, trace_id="another", turn_id="other")], None),
    ]
    for current, resolved in cases:
        with sqlite3.connect(":memory:") as db:
            db.create_function("STARTS_WITH", 2, lambda value, prefix: int((value or "").startswith(prefix)))
            db.execute("CREATE TABLE _history_attempt_inputs(" + ", ".join(columns) + ")")
            db.execute("CREATE TABLE facts AS SELECT *, fact_date AS question_date, 0 AS history_identity_pending FROM _history_attempt_inputs")
            db.executemany("INSERT INTO _history_attempt_inputs VALUES (" + ",".join("?" for _ in columns) + ")",
                           [[row[k] for k in columns] for row in (t, *current, current[0])])
            # Production union and pair grouping discard duplicate deliveries of the same request.
            db.execute("CREATE TEMP TABLE _history_attempt_decisions AS " + decision)
            verdict = db.execute("SELECT resolved FROM _history_attempt_decisions").fetchone()
            assert verdict == (None if resolved is None else (int(resolved),)), (current, verdict)

            # Raw first: exact and ambiguous placeholders never enter the canonical fact count.
            db.execute("INSERT INTO facts SELECT *, fact_date,0 FROM _history_attempt_inputs WHERE record_origin='firestore_history' AND NOT EXISTS (" +
                       reverse.replace("a.", "_history_attempt_inputs.") + ")")
            assert db.execute("SELECT COUNT(*) FROM facts").fetchone() == (int(resolved is None),)
            db.execute("DELETE FROM facts")
            # Fallback first: proven originals retire; ambiguous rows stay available for review only.
            db.execute("INSERT INTO facts SELECT *, fact_date,0 FROM _history_attempt_inputs WHERE record_origin='firestore_history'")
            for _ in range(2):
                db.execute("DELETE FROM facts AS target WHERE " + physical)
                db.execute("UPDATE facts AS target SET " + pending)
            assert db.execute("SELECT history_identity_pending FROM facts").fetchall() == (
                [] if resolved is True else [(1 if resolved is False else 0,)]
            )



def test_news_subjectless_envelope_must_pass_identity_and_event_hash_filters():
    from app.jobs.news_usage_ingestion import render_news_usage_sql
    sql = render_news_usage_sql("publish_news_usage.sql", Settings())
    owner_case = sql.split("AS normalized_actor_email_hash,\n", 1)[1].split("END AS roster_id", 1)[0] + "END"
    actor_case = sql.split("SELECT n.*, CASE", 1)[1].split("END AS canonical_user_id", 1)[0]
    identity_guard = sql.split("'source_user_id_missing', 'row_quarantined'\nFROM _news_usage_source WHERE ", 1)[1].split("\nUNION", 1)[0]
    event_guard = sql.split("'source_event_identity_mismatch', 'row_quarantined'\nFROM _news_usage_source\nWHERE ", 1)[1].split("\nUNION", 1)[0]
    db = sqlite3.connect(":memory:")
    db.create_function("concat", -1, lambda *args: "".join(args))
    db.create_function("sha256", 1, lambda val: sha256(val.encode()).digest())
    db.create_function("to_hex", 1, bytes.hex)
    db.execute("CREATE TABLE subject(subject_match_count, subject_roster_id)")
    db.execute("INSERT INTO subject VALUES(0,NULL)")
    db.execute("CREATE TABLE email(email_match_count,email_verified_since,email_subject,email_roster_id)")
    db.execute("INSERT INTO email VALUES(1,100,'subject-1','rid')")
    db.execute("CREATE TABLE owner(subject_match_count,subject_roster_id,user_id)")
    db.execute("INSERT INTO owner VALUES(1,'rid','subject-1')")
    db.execute("CREATE TABLE extracted(user_id,occurred_at,event_id,usage_event_id)")
    def admit(raw_subject, when, digest_subject):
        db.execute("DELETE FROM extracted")
        event_id = "news_usage:" + sha256((digest_subject + "\nuid").encode()).hexdigest()
        db.execute("INSERT INTO extracted VALUES(?,?,?,'uid')", (raw_subject, when, event_id))
        query = ("WITH n AS (SELECT extracted.*,email.email_match_count," + owner_case +
                 " AS roster_id FROM extracted, email, subject), facts AS (SELECT n.*,CASE" + actor_case +
                 "END AS canonical_user_id FROM n, owner) SELECT canonical_user_id,roster_id FROM facts "
                 "WHERE NOT (" + identity_guard + ") AND NOT (" + event_guard.replace(r"'\n'", "CHAR(10)") +
                 ") AND roster_id IS NOT NULL")
        return db.execute(query).fetchall()
    assert admit(None, 101, "") == [("subject-1", "rid")]
    assert admit(None, 99, "") == []       # before confirmed address ownership
    assert admit(None, 101, "forged") == []  # source identity digest is still immutable
    assert admit("different", 101, "different") == []
    db.execute("UPDATE email SET email_match_count=2")
    assert admit(None, 101, "") == []


def test_news_outside_published_scope_is_terminal_and_normal_scan_stays_bounded():
    start = END - timedelta(days=4)
    directory = QueueDirectory([user(identity_replay_pending=END)])
    replay = PersonReplay(settings(), directory, Firestore())
    batch = replay.prepare("news", start, END)
    assert batch.raw_scan_start(END - timedelta(hours=4)) == start
    batch.finish(directory, [{**evidence(batch, raw=0)[0], "snapshot_ready": True, "outside_scope": True}], "excluded")
    assert directory.users[0]["identity_replay_result"]["news"]["state"] == "outside_scope"
    empty = replay.prepare("news", start, END)
    assert not empty.targets
    assert empty.raw_scan_start(END - timedelta(hours=4)) == END - timedelta(hours=4)


def test_middle_partition_gap_cannot_certify_zero_and_field_coverage_has_own_denominator():
    start = END - timedelta(days=3)
    directory = QueueDirectory([user(identity_replay_pending=END)])
    batch = PersonReplay(settings(), directory, Firestore()).prepare("chat", start, END)
    row, = evidence(batch, raw=5)
    row.update(retained_micros=172800 * 1_000_000, raw_turns=2, raw_modes=4, raw_answers=3,
               raw_durations=1, raw_terminals=2)
    batch.finish(directory, [row], "gap")
    receipt = directory.users[0]["identity_replay_result"]["chat"]
    assert receipt["state"] == "partial" and receipt["rawPartitionCoverage"] == 2/3
    assert receipt["rawFieldCoverage"]["raw_durations"] == 1
    assert receipt["rawFieldCoverage"]["raw_answers"] == 3


def test_pre_migration_bound_person_uses_profile_date_for_scheduling_only():
    start = END - timedelta(days=8)
    account = user(updated_at=start - timedelta(days=1))
    directory = QueueDirectory([account])
    replay = PersonReplay(settings(), directory, Firestore())
    first = replay.prepare("news", start, END)
    assert first.targets[0].generation == account["updated_at"].isoformat()
    # No evidence dates survived for this bound address. The schedule seed
    # does not prove ownership of any historical email-only event.
    assert first.targets[0].key["email_since"] is None
    first.finish(directory, evidence(first), "initial")
    account.update(label_ids=["changed"], updated_at=END + timedelta(hours=1))
    assert not replay.prepare("news", start, END + timedelta(hours=1)).targets
    assert generation_for(account) == first.targets[0].generation
