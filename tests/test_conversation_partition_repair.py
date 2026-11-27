"""Execute the publisher's cross-day repair with local tables replacing cloud parameters."""
import sqlite3
from pathlib import Path


def test_republication_moves_only_the_latest_owned_conversation_and_preserves_ambiguous_ones():
    sql = (Path(__file__).parents[1] / "sql/merge_firestore_projection.sql").read_text()
    source = sql.split("DECLARE previous_days ARRAY<DATE> DEFAULT ARRAY(", 1)[1].split("  END;", 1)[0]
    dates, source = source.split("    );", 1)
    local_sql = "CREATE TEMP TABLE previous_days AS " + dates + ";\n" + source
    translations = {
        "`${PROJECT_ID}.${DATASET_ID}.conversation_events`": "facts",
        "UNNEST(@conversation_rows)": "incoming_rows", "IN UNNEST(previous_days)": "IN (SELECT updated_date FROM previous_days)",
        "DATE '": "'", "UNION DISTINCT": "UNION", "COUNTIF(": "SUM(", "IF(": "IIF(",
        "NULLIIF(": "NULLIF(", "TO_JSON_STRING(STRUCT(": "json_array(", "))) > 1": ")) > 1",
    }
    # Parameter arrays become local tables; window, key and ownership logic is unchanged.
    for literal, replacement in translations.items():
        local_sql = local_sql.replace(literal, replacement)
    db = sqlite3.connect(":memory:")
    schema = """(space_id, event_id, conversation_id, user_id, roster_id, first_active_at,
        last_active_at, updated_date, user_message_count, assistant_message_count,
        followup_count, active_days, primary_mode, status, source_event_ts, materialized_at)"""
    db.execute("CREATE TABLE facts " + schema)
    db.execute("CREATE TABLE incoming_rows " + schema)

    def row(event, day, *, owner="a", space="lcs", count=1, ts=None):
        return (space, event, event, owner, owner, "2026-08-01", day, day, count, count, 0, 1,
                "internal", "active", ts or day, day)

    def run(rows):
        for table in ("previous_days", "conversation_candidates", "latest_conversations", "_conversation_repair_issues"):
            db.execute("DROP TABLE IF EXISTS " + table)
        db.execute("CREATE TEMP TABLE _conversation_repair_issues(event_id, roster_id)")
        db.execute("DELETE FROM incoming_rows")
        db.executemany("INSERT INTO incoming_rows VALUES (" + ",".join("?" * 16) + ")", rows)
        db.executescript(local_sql)

    d1, d2, d3 = ("2026-08-01", "2026-08-02", "2026-08-03")
    db.executemany("INSERT INTO facts VALUES (" + ",".join("?" * 16) + ")", [
        row("move", d1), row("move", d2, space="unattributed"), row("stay", d1),
        row("foreign", d1, owner="b"), row("tie", d3), row("tie", d3, count=3),
    ])
    current = [row("move", d3, space="unattributed", count=5), row("foreign", d2), row("tie", d1)]
    run(current)
    run(current)
    run([row("move", d1)])
    assert db.execute("SELECT space_id, updated_date, user_message_count FROM facts WHERE event_id='move'").fetchall() == [
        ("lcs", d3, 5)]
    assert db.execute("SELECT event_id, COUNT(*) FROM facts GROUP BY event_id ORDER BY event_id").fetchall() == [
        ("foreign", 1), ("move", 1), ("stay", 1), ("tie", 2)]
    run(current)
    assert db.execute("SELECT event_id FROM _conversation_repair_issues ORDER BY 1").fetchall() == [("foreign",), ("tie",)]
    assert db.execute("SELECT user_id FROM facts WHERE event_id='foreign'").fetchone() == ("b",)
