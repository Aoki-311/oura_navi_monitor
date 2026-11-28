"""Synthetic historical inputs for real binding, replay, HTTP and browser download.

The Firestore emulator owns roster, messages and replay receipts. For this
loopback run a local fact store stands in for the BigQuery publisher.
"""
import hashlib
import json
import os
import sqlite3
import uuid
from datetime import timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.domain.analytics_snapshot import roster_fingerprint
from app.jobs.person_replay import PersonReplay
from app.jobs.project_firestore import FirestoreProjector
from app.jobs.rebuild_history import TelemetryIndex, compile_conversation_history
from app.repositories.news_usage_repository import NewsUsageConfiguration
from test_news_usage_service import _event


RID = "roster_11111111111111111111"
SUBJECT = "subject-synthetic"
ROOT = "synthetic-chat-root"


def seed_chat(client, root, now):
    start = now - timedelta(days=3)
    docs, telemetry = {}, []
    for i in range(11):
        # A retry on the following day and an edit reuse the first logical turn.
        at = start + timedelta(days=int(i > 0), minutes=2 * i)
        conv = "legacy" if i == 10 else "chat"
        turn = "" if i == 10 else ("t1" if i < 3 else f"t{i}")
        mode = "websearch" if i in (1, 2, 9) else "standard" if i == 3 else "internal" if i < 10 else ""
        req, trace = f"req-{i}", f"trace-{i}"
        uid, aid = "user-0" if i == 1 else f"user-{i}", f"answer-{i}"
        retained = docs.setdefault(conv, {"messages": {}, "attempts": [], "data": {
            "title": conv, "spaceId": "lcs", "createdAt": at, "attemptContractVersion": int(i != 10)}})
        retained["data"]["updatedAt"] = at + timedelta(seconds=20)
        if uid not in retained["messages"]:
            retained["messages"][uid] = {"id": uid, "role": "user", "turnId": turn, "requestId": req,
                "timestamp": at, "content": "synthetic input", "modeAtSend": mode}
        retained["messages"][aid] = {"id": aid, "role": "assistant", "turnId": turn, "requestId": req,
            "traceId": trace, "status": "done", "content": "synthetic output", "timestamp": at + timedelta(seconds=20)}
        if i == 10:
            continue
        retained["attempts"].append({"attemptId": f"try-{i}", "conversationId": conv, "turnId": turn,
            "requestId": req, "userMessageId": uid, "assistantMessageId": aid, "requestAcceptedAt": at, "mode": mode})
        terminal = {"request_id": req, "trace_id": trace, "terminal_event": "error" if i == 9 else "final",
                    "latency_ms": 1000 * (i + 1), "mode": mode}
        truth = {"request_id": req, "trace_id": trace, "status": "failed" if i == 9 else "completed",
                 "demand_delivery_state_counts": {"delivered": 1, "partial": 0, "omitted": 0},
                 "demand_system_fault_counts": {}}
        telemetry.extend([{"family": "stream_terminal_json", "payload": terminal, "source_ts": at},
                          {"family": "tmcs_stage_latency_json", "payload": truth, "source_ts": at}])
    batch = client.batch()
    for key, doc in docs.items():
        ref = root.collection("conversations").document(key)
        batch.set(ref, doc["data"])
        for mid, msg in doc["messages"].items():
            batch.set(ref.collection("messages").document(mid), msg)
        for receipt in doc["attempts"]:
            batch.set(ref.collection("message_attempts").document(receipt["attemptId"]), receipt)
    batch.commit()
    return docs, telemetry


class LocalNews:
    def __init__(self, user, events, start, now):
        self.start = start
        self.roster = [{**user, "snapshot_run_id": "browser-local", "user_map_scope_enabled": True,
                        "global_scope_enabled": True, "roster_diagnostic_fingerprint": "fixture",
                        "label_ids_json": json.dumps(user.get("label_ids") or []), "roster_isolated_count": 0, "roster_issue_counts_json": "{}"}]
        self.events = events
        self.publication = {"source": "news_usage", "status": "succeeded", "measurement_start_at": start,
            "data_through": now, "published_run_id": "news-local", "roster_snapshot_run_id": "browser-local",
            "source_service": "lcs-rag-app", "scope_policy_version": "summary_department_v2",
            "global_roster_fingerprint": roster_fingerprint(self.roster, diagnostic_fingerprint="fixture"),
            "global_content_fingerprint": "synthetic", "user_map_roster_fingerprint": roster_fingerprint(self.roster, diagnostic_fingerprint="fixture"),
            "user_map_content_fingerprint": "synthetic", "updated_at": now}

    def configuration(self):
        return NewsUsageConfiguration("enabled", "lcs-rag-app", self.start)

    def publication_snapshot(self, **_):
        return self.publication

    def published_roster_snapshot(self, **_):
        return self.roster

    def published_events(self, **_):
        return list(self.events.values())

    def unmatched_event_diagnostics(self, **_):
        return {"state": "available", "unmatched_event_count": 0, "error_code": ""}


def read_turn_evidence(facts):
    """Run the production turn index on the actual question facts from replay."""
    body = (Path(__file__).parents[1] / "sql/create_api_views.sql").read_text()
    body = body.split(".dashboard_turn_index`(", 1)[1].split(") AS (", 1)[1].split("\n);", 1)[0]
    body = body.replace("`${PROJECT_ID}.${DATASET_ID}.monitor_question_read_facts`", "questions")
    body = body.replace("p_history_start", ":start").replace("p_end_date", ":end")
    keys = ("event_id", "request_id", "user_id", "roster_id", "space_id", "conversation_id", "turn_id",
            "question_ts", "question_date", "is_followup", "history_identity_pending")
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE questions (" + ", ".join(keys) + ", valid_question, endpoint_class)")
        for row in facts.values():
            values = [value.isoformat() if hasattr(value, "isoformat") else value for value in (row.get(k) for k in keys)]
            db.execute("INSERT INTO questions VALUES (?,?,?,?,?,?,?,?,?,?,?,1,'ask_stream')", values)
        for event_id, linked, first in db.execute("SELECT question_event_id,turn_linked,is_turn_start FROM (" + body + ")",
                                                  {"start": "2000-01-01", "end": "2100-12-31"}):
            facts[event_id].update(turn_linked=bool(linked), is_turn_start=bool(first))


def news_owners(batch, raw, arrivals=None):
    """Execute the publisher's owner lookup with parameter arrays materialized as local tables."""
    sql = (Path(__file__).parents[1] / "sql/publish_news_usage.sql").read_text()
    candidates = sql.split("), email_candidates AS (", 1)[1].split("), normalized AS (", 1)[0]
    cases = sql.split("AS normalized_actor_email_hash,", 1)[1].split("END AS roster_id,", 1)[0]
    attributed = sql.split("), attributed AS (", 1)[1].split("), ranked AS (", 1)[0]
    rejected = sql.split("'source_user_id_missing', 'row_quarantined'", 1)[1].split("UNION ALL", 1)[0]
    missing_subject = rejected.split("WHERE", 1)[1].strip()
    query = "WITH email_candidates AS (" + candidates + """), normalized AS (
        SELECT extracted.*, email.email_subject, COALESCE(email.email_match_count, 0) AS email_match_count,
        """ + cases + """END AS roster_id FROM extracted
        LEFT JOIN _news_usage_scope_by_subject subject ON subject.user_id = extracted.user_id
        LEFT JOIN email_for_event email USING (source_event_hash)
    ), attributed AS (""" + attributed + """)
        SELECT source_event_hash, roster_id, canonical_user_id FROM attributed
        WHERE roster_id IS NOT NULL AND NOT (""" + missing_subject + ")"
    query = query.replace("UNNEST(@replay_email_aliases)", "aliases")
    with sqlite3.connect(":memory:") as db:
        db.create_function("GREATEST", 2, max)
        db.executescript("""
            CREATE TABLE extracted(source_event_hash, actor_email_hash, occurred_at, source_ts, user_id);
            CREATE TABLE _news_usage_scope_by_email_hash(actor_email_hash, email_roster_id, email_subject, email_verified_since, email_match_count);
            CREATE TABLE aliases(roster_id, user_id, email_hash, valid_from, valid_until);
            CREATE TABLE _news_ready_replay_targets(roster_id, occurred_start, occurred_end, delivery_start, delivery_end);
            CREATE TABLE _news_usage_scope_by_subject(user_id, subject_match_count, subject_roster_id);
        """)
        for target in batch.targets:
            key = target.key
            db.execute("INSERT INTO _news_usage_scope_by_subject VALUES (?,1,?)", (key["user_id"], key["roster_id"]))
            bounds = [key[name].isoformat() for name in ("occurred_start", "occurred_end", "delivery_start", "delivery_end")]
            db.execute("INSERT INTO _news_ready_replay_targets VALUES (?,?,?,?,?)", [key["roster_id"], *bounds])
            db.execute("INSERT INTO _news_usage_scope_by_email_hash VALUES (?,?,?,?,1)",
                       (key["email_hash"], key["roster_id"], key["user_id"], key["email_since"].isoformat()))
            for alias in target.aliases:
                db.execute("INSERT INTO aliases VALUES (?,?,?,?,?)", (alias["roster_id"], alias["user_id"], alias["email_hash"],
                           alias["valid_from"].isoformat(), alias["valid_until"].isoformat()))
        for key, (at, subject, email) in raw.items():
            digest = hashlib.sha256(email.encode()).hexdigest() if email else None
            arrival = (arrivals or {}).get(key, at)
            db.execute("INSERT INTO extracted VALUES (?,?,?,?,?)", (key, digest, at.isoformat(), arrival.isoformat(), subject))
        return {name: (rid, subject) for name, rid, subject in db.execute(query)}


def replay_facts(settings, directory, client, now):
    root = client.collection(settings.monitor_firestore_chat_collection).document(ROOT)
    root.set({"identityVerified": True, "subject": SUBJECT, "userEmail": "original@example.invalid"})
    docs, telemetry = seed_chat(client, root, now)
    start = now - timedelta(days=6)
    replay = PersonReplay(settings, directory, client)
    assert not replay.prepare("chat", start, now).targets
    directory.put_user({"roster_id": RID, "name": "検証社員", "email": "original@example.invalid",
        "area": "関西", "area_key": "関西", "workplace": "大阪", "role": "社員MR", "department": "MR(DM)",
        "mr_experience": "1年", "is_active": True, "label_ids": [], "created_at": now - timedelta(days=1), "updated_at": now - timedelta(days=1)})
    projector = FirestoreProjector(settings, firestore_client=client, directory=directory)
    projector.resolve_chat_identities()
    assert directory.get_user(RID)["user_id"] == SUBJECT
    # Replay again after an actual verified address change on the same stable subject.
    facts, news = {}, {}
    runs = []
    for rename in (False, True):
        if rename:
            root.update({"userEmail": "current@example.invalid"})
            projector.resolve_chat_identities()
            assert directory.get_user(RID)["email"] == "current@example.invalid"
        end = now + timedelta(minutes=1)
        history = replay.prepare("chat", start, end, identity_rows=[{"user_id": SUBJECT, "roster_id": RID}])
        assert len(history.targets) == 1
        assert len(history.facts["questions"]) == 11, (len(history.facts["questions"]), history.targets[0].issues)
        assert len(history.facts["answers"]) == 11
        # Rehydrate measured attempts from retained, exact raw traces, including
        # duplicate deliveries. The eleventh has only Firestore history.
        measured = {}
        index = TelemetryIndex.from_records(telemetry + telemetry)
        for conv, doc in docs.items():
            _, answers = compile_conversation_history(roster_id=RID, user_id=SUBJECT, conversation_id=conv,
                conversation=doc["data"], messages=list(doc["messages"].values()), attempts=doc["attempts"],
                telemetry=index, timezone_name=settings.monitor_timezone)
            measured.update((a["request_id"], a) for a in answers)
        for q in history.facts["questions"]:
            answer = measured[q["request_id"]]
            facts[q["event_id"]] = {**q, "question_event_id": q["event_id"], "valid_question": True, "area_key": "関西",
                "measurement_available": answer["measurement_available"], "complete_delivery": answer["complete_delivery"],
                "answer_measurement_profile": answer["measurement_profile"], "total_latency_ms": answer["total_latency_ms"],
                "latency_verified": answer["latency_evidence"] == "terminal_duration"}
        batch = replay.prepare("news", start, end)
        assert len(batch.targets) == 1
        raw = {"by-subject": (now - timedelta(days=2), SUBJECT, ""),
               "before-ownership": (now - timedelta(days=2), "", "original@example.invalid"),
               "contradictory-subject": (now - timedelta(hours=1), "other-subject", "original@example.invalid")}
        if rename:
            # Late delivery under the old address, within its observed ownership interval.
            raw["by-prior-email"] = (now - timedelta(hours=1), "", "original@example.invalid")
        owners = news_owners(batch, raw)
        assert "before-ownership" not in owners and "contradictory-subject" not in owners
        for key, (owner, canonical_subject) in owners.items():
            assert canonical_subject == SUBJECT and owner == RID
            at, raw_subject, _ = raw[key]
            usage_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "https://example.invalid/" + key))
            immutable_id = "news_usage:" + hashlib.sha256((raw_subject + "\n" + usage_id).encode()).hexdigest()
            news[immutable_id] = {**_event("detail_view", 1, content=True), "event_id": immutable_id, "usage_event_id": usage_id,
                "page_view_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "https://example.invalid/page")),
                "occurred_at": at, "usage_date_jst": at.astimezone(ZoneInfo("Asia/Tokyo")).date(),
                "user_id": canonical_subject, "roster_id": owner, "ingested_roster_id": owner,
                "source_service": "lcs-rag-app", "publication_run_id": "news-local",
                "roster_snapshot_run_id": "browser-local", "publication_data_through": now}
        assert len(news) == (2 if rename else 1)
        for work in (history, batch):
            evidence = [{"roster_id": RID, "oldest_partition": start, "first_observed": now - timedelta(days=3),
                         "snapshot_ready": True, "retained_micros": round((work.targets[0].key["end_at"] - start).total_seconds() * 1_000_000),
                         "raw_count": 10 if work.source == "chat" else len(news), "fallback_count": int(work.source == "chat")}]
            assert work.finish(directory, evidence, "browser-local") == 1
            assert work.finish(directory, evidence, "duplicate-publish") == 0
            assert not replay.prepare(work.source, start, end).targets
        runs.append({"emailChanged": rename, "questionEvents": len(facts), "newsEvents": len(news),
                     "conversationFacts": len(history.facts["conversations"]), "repeatAcknowledged": 0})
    output = os.environ.get("MONITOR_BROWSER_EVIDENCE")
    if output:
        Path(output, "person-replay.json").write_text(json.dumps(runs, indent=2))
    read_turn_evidence(facts)
    return list(facts.values()), LocalNews(directory.get_user(RID), news, start, now)
