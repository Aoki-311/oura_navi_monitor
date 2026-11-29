"""Correlate a published request to visible Firestore messages without positional pairing."""
from collections import defaultdict

from app.domain.production_chat import scoped_id


def _request_keys(raw, space):
    if not isinstance(raw, str) or not raw.strip():
        return set()
    return {scoped_id(raw, space)}


def request_message_keys(events, headers, receipts, *, space, conversation_id, visible, turns):
    by_id = {row["id"]: row for row in headers}
    direct = {}
    by_request = defaultdict(set)
    for row in headers:
        grounded = row.get("grounded")
        claims = (row.get("requestId"), grounded.get("requestId") if isinstance(grounded, dict) else None)
        raw_ids = {value for value in claims if isinstance(value, str) and value}
        # An internally contradictory message is unusable even if a BQ fact refers to its ID.
        valid = len(raw_ids) <= 1 and all(value is None or isinstance(value, str) for value in claims)
        direct[row["id"]] = _request_keys(next(iter(raw_ids), ""), space) if valid else None
        for request in direct[row["id"]] or ():
            by_request[request].add(row["id"])

    receipts_by_request = defaultdict(list)
    for receipt in receipts:
        if receipt.get("preAdmission") or receipt.get("conversationId") != conversation_id:
            continue
        for request in _request_keys(receipt.get("requestId"), space):
            receipts_by_request[request].append(receipt)
    matches = []
    for event in events:
        request, turn = event.get("request_id"), event.get("turn_id")
        # Older published records can retain exact message IDs without a request key.
        request = request if isinstance(request, str) else ""
        admitted = receipts_by_request.get(request, [])
        if len(admitted) > 1:
            matches.append({})
            continue
        receipt = admitted[0] if admitted else {}
        fields = ("attemptId", "turnId", "userMessageId", "assistantMessageId")
        if (not all(isinstance(receipt.get(key), str) and receipt[key] for key in fields)
                or (turn and receipt.get("turnId") != turn)):
            receipt = {}
        candidates = {"user": set(), "assistant": set()}

        def add(mid, expected_role=None):
            if not isinstance(mid, str) or not mid:
                return
            row = by_id.get(mid)
            if not row or (turn and row.get("turnId") and turn != row["turnId"]):
                return
            role = row["role"]
            if role not in candidates or expected_role and expected_role != role:
                return
            claimed = direct[mid]
            # A regenerate attempt can explicitly reuse the earlier question only.
            reused_input = role == "user" and receipt.get("userMessageId") == mid
            if claimed is None or (claimed and request not in claimed and not reused_input):
                return
            candidates[role].add(mid)

        for mid in by_request.get(request, ()):
            add(mid)
        add(event.get("user_message_id"), "user")
        add(event.get("event_message_id"))
        add(receipt.get("userMessageId"), "user")
        add(receipt.get("assistantMessageId"), "assistant")
        if len(candidates["assistant"]) == 1:
            assistant = next(iter(candidates["assistant"]))
            turn_key = by_id[assistant].get("turnId")
            selected_turn = turns.get(turn_key, {}) if isinstance(turn_key, str) else {}
            if selected_turn.get("acceptedAssistantMessageId") == assistant:
                add(selected_turn.get("acceptedUserMessageId"), "user")
        matches.append({role: next(iter(ids)) for role, ids in candidates.items()
                        if len(ids) == 1 and ids <= visible})
    return matches
