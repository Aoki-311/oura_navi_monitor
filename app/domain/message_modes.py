"""Mode evidence local to one production chat owner and conversation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Mapping

MODE_LABELS = {"internal": "社内モード", "websearch": "社外モード", "standard": "旧・標準"}
UNKNOWN_MODE_LABEL = "モード判定不可"
VALID_MODES = frozenset(MODE_LABELS)


def _text(value: object) -> str:
    return str(value or "").strip()


def _instant(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(_text(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


@dataclass(frozen=True)
class MessageMode:
    value: str
    status: str
    source: str


def resolve_message_mode(
    message: Mapping, *, conversation_id: str, attempts: Iterable[Mapping] = (),
    request_mode: object = None,
) -> MessageMode:
    """Only the original acceptance can recover a question reused by a retry."""
    direct = _text(message.get("modeAtSend")).lower()
    message_id = _text(message.get("id") or message.get("messageId"))
    role = message.get("role")
    request_id = _text(message.get("requestId"))
    attempt_id = _text(message.get("attemptId"))
    created = _instant(message.get("timestamp"))
    turn = _text(message.get("turnId"))
    accepted_modes = set()
    for attempt in attempts:
        if (attempt.get("preAdmission") or not message_id or not turn
                or attempt.get("turnId") != turn or attempt.get("conversationId") != conversation_id
                or not _text(attempt.get("requestId")) or not _text(attempt.get("attemptId"))):
            continue
        if role == "assistant":
            if attempt.get("assistantMessageId") != message_id:
                continue
        elif role == "user":
            if attempt.get("userMessageId") != message_id:
                continue
        else:
            continue
        if request_id and attempt.get("requestId") != request_id:
            continue
        if attempt_id and attempt.get("attemptId") != attempt_id:
            continue
        if role == "user" and not (request_id or attempt_id):
            if created is None or created != _instant(attempt.get("requestAcceptedAt")):
                continue
        value = _text(attempt.get("mode")).lower()
        if value in VALID_MODES:
            accepted_modes.add(value)
    evidence = set(accepted_modes)
    exact_event_mode = _text(request_mode).lower()
    if exact_event_mode in VALID_MODES:
        evidence.add(exact_event_mode)
    if direct in VALID_MODES:
        evidence.add(direct)
    if len(evidence) > 1:
        return MessageMode("unknown", "conflicting", "")
    if direct in VALID_MODES:
        return MessageMode(direct, "recorded", "message")
    if evidence:
        return MessageMode(evidence.pop(), "recovered", "attempt" if accepted_modes else "request")
    return MessageMode("unknown", "invalid" if direct and direct != "unknown" else "missing", "")
