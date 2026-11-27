"""Preview selected production receipt-backed fixes; apply only an explicitly approved plan."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from google.oauth2 import service_account

from app.domain.message_modes import resolve_message_mode
from app.domain.production_chat import accepts_child, confirmed_source_settings, matches_chat_source, production_roots, resolve_root
from app.jobs.backfill_roster_history import check_root, select_users
from app.repositories.user_directory import UserDirectoryRepository
from app.settings import get_settings
from scripts.credential_preflight import approved_credential_path


def digest(plan: dict) -> str:
    return hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def preview(client, settings, users, space="lcs") -> dict:
    roots = production_roots(confirmed_source_settings(settings, client))
    if space not in roots:
        raise ValueError("production chat source pending")
    counts = Counter()
    repairs = []
    unresolved = []
    for user in users:
        state, root = resolve_root(client.collection(roots[space]), user, alternate=len(roots) > 1)
        if state != "ready":
            counts[state] += 1
            continue
        for conversation in root.collection("conversations").stream():
            if not matches_chat_source(conversation.to_dict() or {}, space):
                counts["foreign_conversation"] += 1
                continue
            reference = conversation.reference
            receipts = [data for item in reference.collection("message_attempts").stream()
                        if accepts_child((data := item.to_dict() or {}), space)]
            for message in reference.collection("messages").where(filter=FieldFilter("role", "==", "user")).stream():
                payload = message.to_dict() or {}
                if not accepts_child(payload, space):
                    counts["foreign_message"] += 1
                    continue
                mode = resolve_message_mode({**payload, "id": message.id}, conversation_id=conversation.id, attempts=receipts)
                counts[mode.status] += 1
                if mode.status in {"missing", "invalid", "conflicting"}:
                    unresolved.append({"rosterId": user["roster_id"], "conversationId": conversation.id,
                                       "messageId": message.id, "status": mode.status})
                if mode.status == "recovered":
                    repairs.append({"rosterId": user["roster_id"], "conversationId": conversation.id,
                                    "messageId": message.id, "oldMode": payload.get("modeAtSend"),
                                    "mode": mode.value, "evidence": mode.source})
    for rows in (repairs, unresolved):
        rows.sort(key=lambda row: (row["rosterId"], row["conversationId"], row["messageId"]))
    return {"sourceService": settings.monitor_source_service, "project": settings.monitor_project_id,
            "database": settings.monitor_firestore_database, "root": roots[space], "space": space,
            "rosterIds": sorted(user["roster_id"] for user in users), "counts": dict(counts), "repairs": repairs, "unresolved": unresolved}


def repair_in_transaction(transaction, root, user, row, space) -> str:
    conversation = root.collection("conversations").document(row["conversationId"])
    message = conversation.collection("messages").document(row["messageId"])
    check_root(user, root.get(transaction=transaction).to_dict() or {})
    owner = conversation.get(transaction=transaction)
    if not owner.exists or not matches_chat_source(owner.to_dict() or {}, space):
        raise ValueError("conversation source changed since preview")
    record = message.get(transaction=transaction)
    data = record.to_dict() or {}
    if not record.exists or data.get("role") != "user" or not accepts_child(data, space):
        raise ValueError("planned input no longer exists")
    # Reread acceptance evidence transactionally, even when another run already applied the value.
    query = conversation.collection("message_attempts").where(filter=FieldFilter("userMessageId", "==", message.id))
    receipts = [receipt for item in query.stream(transaction=transaction)
                if accepts_child((receipt := item.to_dict() or {}), space)]
    proof = resolve_message_mode({**data, "id": message.id, "modeAtSend": None},
                                 conversation_id=conversation.id, attempts=receipts)
    if proof.status != "recovered" or proof.value != row["mode"] or proof.source != row["evidence"]:
        raise ValueError("approved acceptance evidence changed")
    if data.get("modeAtSend") == row["mode"]:
        return "already_applied"
    if data.get("modeAtSend") != row["oldMode"]:
        raise ValueError("message changed since preview")
    transaction.update(message, {"modeAtSend": proof.value})
    return "applied"


apply_one = firestore.transactional(repair_in_transaction)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credential-file", required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--preview", type=Path, help="new local output file")
    action.add_argument("--apply-plan", type=Path)
    parser.add_argument("--space", choices=("lcs", "misw"), default="lcs")
    parser.add_argument("--roster-id", action="append", required=True)
    parser.add_argument("--expected-plan-digest")
    args = parser.parse_args()
    settings = get_settings()
    path = approved_credential_path(args.credential_file)
    credentials = service_account.Credentials.from_service_account_file(str(path))
    client = firestore.Client(project=settings.monitor_project_id, database=settings.monitor_firestore_database,
                              credentials=credentials)
    settings = confirmed_source_settings(settings, client)
    roots = production_roots(settings)
    if args.space not in roots:
        raise ValueError("production chat source pending")
    users = select_users(UserDirectoryRepository(settings, client=client), args.roster_id)
    if args.preview:
        plan = preview(client, settings, users, args.space)
        with args.preview.open("x", encoding="utf-8") as handle:
            json.dump(plan, handle, ensure_ascii=False, indent=2, sort_keys=True)
        print(json.dumps({"counts": plan["counts"], "digest": digest(plan)}, sort_keys=True))
        return 0
    plan = json.loads(args.apply_plan.read_text(encoding="utf-8"))
    if (digest(plan) != args.expected_plan_digest or plan["rosterIds"] != sorted(args.roster_id)
            or plan["space"] != args.space
            or (plan["sourceService"], plan["project"], plan["database"], plan["root"]) != (
                settings.monitor_source_service, settings.monitor_project_id, settings.monitor_firestore_database,
                roots[args.space])):
        raise ValueError("plan digest, target or selection changed")
    selected = {user["roster_id"]: user for user in users}
    outcomes = Counter()
    for row in plan["repairs"]:
        if any(not row[key] or "/" in row[key] for key in ("conversationId", "messageId")):
            raise ValueError("invalid planned document ID")
        user = selected[row["rosterId"]]
        state, root = resolve_root(client.collection(roots[args.space]), user, alternate=len(roots) > 1)
        if state != "ready":
            raise ValueError("planned root no longer matches employee")
        outcomes[apply_one(client.transaction(), root, user, row, args.space)] += 1
    print(json.dumps({"digest": digest(plan), "outcomes": outcomes}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
