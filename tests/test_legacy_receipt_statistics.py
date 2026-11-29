"""Use the actual rendered source view and enrichment clauses on synthetic records."""
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.domain.legacy_lcs import REVIEWED_WRITERS, reviewed_log_time
from app.jobs.person_replay import render_fallback_sql
from app.jobs.rebuild_history import TelemetryIndex, compile_conversation_history
from app.jobs.refresh_analytics import render_sql
from app.settings import Settings


SETTINGS = Settings(_env_file=None)
DAY = "2026-11-18T01:00:00Z"
REV, SHA, FIRST = next(writer for writer in REVIEWED_WRITERS if writer.revision == "lcs-rag-app-00280-tey")
AFTER_OLD_CUTOFF = "2026-11-28T02:26:31Z"
SQL = Path(__file__).parents[1] / "sql"


def _value(raw, path, *, encoded=False):
    value = json.loads(raw) if raw is not None else None
    for part in path.removeprefix("$.").strip('"').split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    if encoded:
        return json.dumps(value)
    if value is None or isinstance(value, (dict, list)):
        return None
    return str(value).lower() if isinstance(value, bool) else str(value)


def _time(raw):
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
    except (ValueError, AttributeError):
        return None


def source_row(raw):
    """Translate only BQ's storage, timestamp and JSON functions for local execution."""
    source = render_sql("create_source_tables.sql", SETTINGS).split("CREATE OR REPLACE VIEW", 2)[1]
    source = "WITH reviewed_lcs_writers AS (" + source.split("WITH reviewed_lcs_writers AS (", 1)[1]
    source = re.sub(r"FROM `[^`]+` raw", "FROM logs raw", source).replace("TO_JSON_STRING(raw)", "raw.raw_json")
    source = source.replace("SAFE.PARSE_JSON(", "JSON(")
    source = re.sub(r"SAFE_CAST\((JSON_VALUE\([^)]*\)) AS TIMESTAMP\)", r"TIMESTAMP(\1)", source)
    source = source[:source.rfind(";")]
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.create_function("JSON_VALUE", 2, _value)
        db.create_function("JSON_QUERY", 2, lambda raw, path: _value(raw, path, encoded=True))
        db.create_function("TIMESTAMP", 1, _time)
        db.execute("CREATE TABLE logs(timestamp,raw_json)")
        db.execute("INSERT INTO logs VALUES(?,?)", (_time(raw["timestamp"]), json.dumps(raw)))
        row = db.execute(source).fetchone()
        return dict(row) if row is not None else None


def raw_event():
    return {"timestamp": DAY, "resource": {"type": "cloud_run_revision", "labels": {
        "revision_name": REV, "project_id": "lcs-developer-483404", "location": "us-central1",
        "service_name": "lcs-rag-app"}}, "jsonPayload": {
            "event_ts": DAY, "turn_id": "t", "revision_name": REV, "git_sha": SHA,
            "monitor_event": True, "event_family": "question_received"}}


def classified(raw):
    row = source_row(raw)
    if not row:
        return None
    merge = (SQL / "merge_incremental.sql").read_text()
    case = re.search(r"event\.\* REPLACE \((CASE.*?END) AS space_id", merge, re.DOTALL)[1]
    with sqlite3.connect(":memory:") as db:
        return db.execute(f"SELECT {case} FROM (SELECT ? AS space_id, ? AS legacy_lcs_proven) event",
                          (row["space_id"], row["legacy_lcs_proven"])).fetchone()[0]


@pytest.mark.parametrize(("key", "value", "expected"), [
    ("time", FIRST, "lcs"), ("time", AFTER_OLD_CUTOFF, "lcs"), ("time", "2026-03-01T00:00:00Z", None),
    ("event_ts", "2026-01-01T00:00:00Z", None), ("event_ts", None, None), ("timestamp", AFTER_OLD_CUTOFF, "lcs"),
    ("space_id", "misw", "invalid"), ("spaceId", "misw", "invalid"), ("space_id", {}, "invalid"),
    ("space_id", None, "invalid"), ("git_sha", "wrong", None), ("revision_name", "another", None),
    ("resource_revision", "unknown", None), ("location", "another", None), ("project_id", "wrong", None),
    ("service_name", "another", None), ("type", "global", None),
])
def test_untagged_attribution_requires_immutable_producer_evidence(key, value, expected):
    raw = raw_event()
    if key == "time":
        raw["timestamp"] = raw["jsonPayload"]["event_ts"] = value
    elif key == "timestamp":
        raw[key] = value
    elif key == "type":
        raw["resource"][key] = value
    elif key in {"project_id", "location", "service_name", "resource_revision"}:
        raw["resource"]["labels"]["revision_name" if key == "resource_revision" else key] = value
    else:
        raw["jsonPayload"][key] = value
    assert classified(raw) == expected


def test_new_writer_uses_its_explicit_bu_only_on_the_production_resource():
    raw = raw_event()
    raw["resource"]["labels"]["revision_name"] = raw["jsonPayload"]["revision_name"] = "future-revision"
    raw["jsonPayload"]["space_id"] = "misw"
    assert classified(raw) == "misw"
    raw["resource"]["labels"]["project_id"] = "other-project"
    assert classified(raw) is None


def test_other_recorded_revision_and_conflicting_explicit_tags():
    raw = raw_event()
    name, sha, start = REVIEWED_WRITERS[0]
    raw["resource"]["labels"]["revision_name"] = raw["jsonPayload"]["revision_name"] = name
    raw["timestamp"] = raw["jsonPayload"]["event_ts"] = start
    raw["jsonPayload"]["git_sha"] = sha
    assert classified(raw) == "lcs"
    raw["jsonPayload"].update(space_id="lcs", spaceId="misw")
    assert classified(raw) == "invalid"


def compiled_receipt(*, duplicate=False, conflicting=False, embedded_conflict=False):
    receipt = {"attemptId":"attempt", "requestId":"req", "turnId":"turn", "userMessageId":"input",
               "assistantMessageId":"response", "conversationId":"chat", "requestAcceptedAt":DAY, "mode":"internal"}
    message = {"id":"input", "role":"user", "timestamp":DAY, "requestId":"req"}
    answer = {"id":"response", "role":"assistant", "requestId":"req", "turnId":"wrong" if conflicting else "turn",
              "timestamp":DAY}
    if embedded_conflict:
        answer.pop("requestId")
        answer["grounded"] = {"requestId": "other"}
    questions, _ = compile_conversation_history(user_id="member", roster_id="roster", conversation_id="chat",
        conversation={}, messages=[message,answer], attempts=[receipt]*(2 if duplicate else 1),
        telemetry=TelemetryIndex(), timezone_name="Asia/Tokyo")
    return questions[0]


def test_receipt_requires_unique_acceptance_and_consistent_messages():
    good = compiled_receipt()
    assert (good["space_id"], good["turn_id"],good["turn_receipt_verified"]) == ("unattributed","turn",True)
    assert not compiled_receipt(duplicate=True)["turn_receipt_verified"]
    for issue in (compiled_receipt(conflicting=True), compiled_receipt(embedded_conflict=True)):
        assert not issue["turn_receipt_verified"]
        assert issue["turn_id"] == ""
        assert issue["request_id"] == "req"


@pytest.mark.parametrize("path", ["hourly","replay","operator"])
@pytest.mark.parametrize(("target_space","other_turn","expected"), [
    ("lcs",None,"turn"), ("lcs","occupied","occupied"), ("misw",None,None), ("unattributed",None,None),
])
def test_exact_untagged_receipt_can_only_repair_an_independently_scoped_target(path,target_space,other_turn,expected):
    row = compiled_receipt()
    row.update(family="question",question_date=2)
    with sqlite3.connect(":memory:") as db:
        db.create_function("IF", 3, lambda p,a,b: a if p else b)
        db.execute("CREATE TABLE facts(question_date,event_id,request_id,user_id,roster_id,space_id,conversation_id,"
                   "message_id,turn_id,trace_id,mode,is_followup,receipt_failure,record_origin)")
        db.execute("INSERT INTO facts VALUES(2,'question:req','req','member','roster',?,'chat','response',?,'','internal',NULL,NULL,'canonical_event')",
                   (target_space,other_turn))
        keys = list(row)
        db.execute("CREATE TABLE evidence(" + ",".join(keys) + ")")
        db.execute("INSERT INTO evidence VALUES (" + ",".join("?" for _ in keys) + ")",
                   tuple(v.isoformat() if hasattr(v,"isoformat") else v for v in row.values()))
        if path == "hourly":
            statement = render_sql("enrich_attempt_evidence.sql",SETTINGS).split("question_events` target",1)[1].split(";",1)[0]
            statement = statement.replace("DATE_SUB(event_partition_start, INTERVAL 1 DAY)", "1").replace(
                "DATE_ADD(event_partition_end, INTERVAL 1 DAY)", "3").replace("_accepted_attempt_evidence proof","evidence proof")
            update = "UPDATE facts AS target " + statement
        elif path == "operator":
            statement = render_sql("merge_history.sql", SETTINGS).split("WHEN MATCHED AND target.record_origin =", 1)[1]
            match, updates = statement.split("WHEN MATCHED", 1)[0].split("THEN UPDATE SET")
            update = ("UPDATE facts AS target SET " + updates + " FROM evidence source WHERE target.event_id=source.event_id"
                      " AND target.record_origin = " + match)
        else:
            statement = render_fallback_sql(render_sql("merge_history.sql",SETTINGS),
                SETTINGS.monitor_project_id + "." + SETTINGS.monitor_bq_dataset).split("WHEN MATCHED AND ",1)[1]
            match,updates = statement.split("WHEN NOT MATCHED",1)[0].split("THEN UPDATE SET ")
            update = "UPDATE facts AS target SET " + updates + " FROM evidence source WHERE target.event_id=source.event_id AND " + match
        db.execute(update)
        db.execute(update)
        assert db.execute("SELECT turn_id FROM facts").fetchall()==[(expected,)]


@pytest.mark.parametrize("table", ["question_events", "answer_events", "demand_events", "answer_action_events"])
def test_reobserving_original_authoritative_raw_corrects_stale_space(table):
    raw = raw_event()
    raw["resource"]["labels"]["revision_name"] = "outside-review"
    assert classified(raw) is None
    match = (SQL / "merge_incremental.sql").read_text().split(f".{table}` target\nUSING", 1)[1]
    expression = re.search(r"space_id = (.*?),\n", match.split("WHEN MATCHED THEN UPDATE SET", 1)[1])[1]
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE facts(space_id)")
        db.execute("INSERT INTO facts VALUES('lcs')")
        for space in (None, None, "lcs", "lcs"):
            db.execute("UPDATE facts AS target SET space_id = " + expression + " FROM (SELECT ? AS space_id) source",
                       (space,))
            assert db.execute("SELECT space_id FROM facts").fetchone() == (space or "unattributed",)


def test_legacy_text_logger_needs_reviewed_resource_and_consistent_payload():
    stamp = datetime.fromisoformat(DAY.replace("Z", "+00:00"))
    assert reviewed_log_time(REV, stamp, {"git_sha": SHA[:7]})
    assert reviewed_log_time(REV, datetime.fromisoformat(AFTER_OLD_CUTOFF.replace("Z", "+00:00")), {})
    assert not reviewed_log_time("unknown", stamp, {})
    for inconsistent in ({"event_ts": "2026-01-01T00:00:00Z"}, {"event_ts": "invalid"}, {"revision_name": "another"}, {"git_sha": "wrong"}):
        assert not reviewed_log_time(REV, stamp, inconsistent)


@pytest.mark.parametrize(("field", "replacement", "allowed"), [
    ("message_persisted", None, True), ("message_persisted", False, False),
    ("assistant_error_present", True, False), ("request_id", "other", False),
    ("conversation_id", "other", False), ("message_id", "other", False),
    ("turn_id", None, False), ("user_id", "other", False), ("roster_id", "other", False),
    ("trace_id", "different", False), ("space_id", "unattributed", False), ("space_id", "misw", False),
    ("mode", "websearch", False), ("record_origin", "firestore_history", False),
])
def test_only_exact_stored_assistant_can_supply_missing_canonical_persistence(field, replacement, allowed):
    columns = dict(event_id="answer:r", request_id="r", conversation_id="c", message_id="a", turn_id="t",
                   user_id="u", roster_id="rid", trace_id="trace", mode="internal", space_id="lcs",
                   answer_date=10, record_origin="canonical_event", message_persisted=None, assistant_error_present=None)
    proof = dict(columns, space_id="unattributed", assistant_error_present=False)
    columns[field] = replacement
    sql = (SQL / "finalize_answer_measurement.sql").read_text().split("CREATE TEMP TABLE _matched_stored_answers AS", 1)[1].split(";", 1)[0]
    sql = (sql.replace("`${PROJECT_ID}.${DATASET_ID}.answer_events`", "answers")
           .replace("affected_answer_partition_start", "9").replace("affected_answer_partition_end", "11")
           .replace("DATE_SUB(proof.answer_date, INTERVAL 1 DAY)", "proof.answer_date - 1")
           .replace("DATE_ADD(proof.answer_date, INTERVAL 1 DAY)", "proof.answer_date + 1"))
    with sqlite3.connect(":memory:") as db:
        for table, row in (("answers", columns), ("_stored_answer_receipts", proof)):
            db.execute(f"CREATE TABLE {table} (" + ",".join(row) + ")")
            db.execute(f"INSERT INTO {table} VALUES (" + ",".join("?" for _ in row) + ")", tuple(row.values()))
        assert bool(db.execute(sql).fetchall()) == allowed


@pytest.mark.parametrize(("previous", "previous_origin", "new_raw", "expected"), [
    (True, "stored_assistant", False, False),
    (True, "stored_assistant", True, True),
    (True, "canonical_persistence", False, True),
    (True, None, False, True),  # Existing, previously authoritative production row.
    (False, "canonical_persistence", True, True),
])
def test_raw_persistence_keeps_authority_over_historical_observations(previous, previous_origin, new_raw, expected):
    sql = (SQL / "merge_incremental.sql").read_text().split("  message_persisted = CASE", 1)[1]
    expression = "CASE " + sql.split("END,", 1)[0] + "END"
    with sqlite3.connect(":memory:") as db:
        value = db.execute("SELECT " + expression + " FROM (SELECT ? AS message_persisted, ? AS persistence_evidence) answer,"
                           "(SELECT ? AS persisted) persistence", (previous, previous_origin, new_raw)).fetchone()[0]
        assert bool(value) is expected


@pytest.mark.parametrize("field", ["requestId", "userMessageId", "attemptId", "assistantMessageId", "turnId"])
def test_malformed_firestore_receipt_does_not_stop_publication(field):
    from collections import Counter
    issues = Counter()
    receipt = {"requestId": "r", "userMessageId": "u", "attemptId": "attempt", "assistantMessageId": "a", "turnId": "t",
               "conversationId": "c", "requestAcceptedAt": DAY, field: ["bad"]}
    q, _ = compile_conversation_history(user_id="member", roster_id="roster", conversation_id="c",
        conversation={}, messages=[{"id":"u","role":"user","timestamp":DAY}], attempts=[receipt],
        telemetry=TelemetryIndex(), timezone_name="Asia/Tokyo", issues=issues)
    assert issues["unresolved_acceptance_receipt"] == 1 and not q[0]["turn_receipt_verified"]


def test_unproven_preupgrade_true_is_flagged_for_review_until_confirmed():
    sql = (SQL / "merge_incremental.sql").read_text().split("  persistence_evidence = CASE", 1)[1]
    expression = "CASE " + sql.split("END,", 1)[0] + "END"
    with sqlite3.connect(":memory:") as db:
        prior = None
        for incoming, expected in [(False, "legacy_true_conflicting_false"), (False, "legacy_true_conflicting_false"),
                                   (True, "canonical_persistence"), (False, "canonical_persistence")]:
            prior = db.execute("SELECT " + expression + " FROM (SELECT TRUE AS message_persisted, ? AS persistence_evidence) answer,"
                               "(SELECT ? AS persisted) persistence", (prior, incoming)).fetchone()[0]
            assert prior == expected


@pytest.mark.parametrize(("evidence", "omitted", "terminal", "error", "expected"), [
    ("legacy_true_conflicting_false", 0, "final", False, (0, None, "measurement_missing")),
    ("legacy_true_conflicting_false", 0, "final", True, (0, None, "measurement_missing")),
    ("legacy_true_conflicting_false", 1, "final", False, (1, 0, "demand_omitted")),
    ("legacy_true_conflicting_false", 0, "error", False, (1, 0, "stream_failed")),
    ("canonical_persistence", 0, "final", False, (1, 1, None)),
])
def test_old_unproven_persistence_never_becomes_a_measured_success(evidence, omitted, terminal, error, expected):
    sql = (SQL / "finalize_answer_measurement.sql").read_text()
    set_values = sql.split("-- One official complete-delivery", 1)[1].split("\nSET\n", 1)[1].split(",\n  materialized_at", 1)[0]
    source = dict(terminal=terminal, runtime_status="completed", message_persisted=True, assistant_error_present=error,
                  writer_error_code="", system_fault_count=0, partial_demand_count=0, omitted_demand_count=omitted,
                  demand_total=1, persistence_evidence=evidence, measurement_available=None, complete_delivery=None,
                  primary_failure_reason=None)
    with sqlite3.connect(":memory:") as db:
        db.create_function("IF", 3, lambda check, yes, no: yes if check else no)
        db.execute("CREATE TABLE facts (" + ",".join(source) + ")")
        db.execute("INSERT INTO facts VALUES (" + ",".join("?" for _ in source) + ")", tuple(source.values()))
        db.execute("UPDATE facts SET " + set_values)
        assert db.execute("SELECT measurement_available,complete_delivery,primary_failure_reason FROM facts").fetchone() == expected
