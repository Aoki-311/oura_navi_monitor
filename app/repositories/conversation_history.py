from __future__ import annotations

import base64
from collections import Counter
from copy import copy
import hashlib
import json
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from google.api_core.datetime_helpers import DatetimeWithNanoseconds

from app.settings import Settings
from app.domain.production_chat import accepts_child, conversation_space, matches_chat_source, production_roots, resolve_root
from app.domain.message_modes import resolve_message_mode


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _nonnegative_count(value: Any) -> int | None:
    if isinstance(value, bool) or value is None or isinstance(value, float) and not value.is_integer():
        return None
    try:
        resolved = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return resolved if resolved >= 0 else None


class ConversationHistoryRepository:
    """The sole Monitor reader for an already resolved LCS chat user."""

    def __init__(self, settings: Settings, *, client: Any | None = None) -> None:
        database = str(settings.monitor_firestore_database or "(default)").strip() or "(default)"
        self._client = client or firestore.Client(project=settings.monitor_project_id, database=database)
        self._roots = production_roots(settings)
        self._space = "lcs"
        self._root_collection = self._roots["lcs"]
        self._legacy_window = settings.lcs_exclusive_window
        self._timezone = ZoneInfo(settings.monitor_timezone)

    def for_space(self, space: str):
        if space not in self._roots:
            return None
        scoped = copy(self)
        scoped._space = space
        scoped._root_collection = self._roots[space]
        if space != "lcs":
            scoped._legacy_window = None
        return scoped

    def _root(self):
        return self._client.collection(self._root_collection)

    def _local_text(self, value: Any) -> str:
        parsed = _parse_datetime(value)
        return parsed.astimezone(self._timezone).strftime("%Y-%m-%d %H:%M:%S") if parsed else ""

    def list_conversations(self, *, chat_user_id: str, limit: int = 200) -> list[dict[str, Any]]:
        if not str(chat_user_id or "").strip():
            return []
        return self.conversation_page(chat_user_id=chat_user_id, limit=limit)["conversations"]

    def resolve_owner(self, user: dict) -> tuple[str, str]:
        status, root = resolve_root(self._root(), user, alternate=len(self._roots) > 1)
        return status, root.id if root else ""

    def conversation_page(self, *, chat_user_id: str, limit: int, cursor: str = "") -> dict:
        size = max(1, min(int(limit), 500))
        collection = self._root().document(chat_user_id).collection("conversations")
        query = (collection.order_by("updatedAt", direction=firestore.Query.DESCENDING)
                 .order_by("__name__", direction=firestore.Query.DESCENDING))
        scope = hashlib.sha256((getattr(self, "_space", "lcs") + ":" + chat_user_id).encode()).hexdigest()[:20]
        if cursor:
            try:
                owner, position, timestamp_type, value = json.loads(base64.urlsafe_b64decode(cursor))
                if (owner != scope or not isinstance(value, str) or not isinstance(position, str)
                        or not position or "/" in position):
                    raise ValueError
                if timestamp_type == "datetime":
                    value = DatetimeWithNanoseconds.from_rfc3339(value)
                elif timestamp_type != "string" or not isinstance(value, str):
                    raise ValueError
                query = query.start_after({"updatedAt": value, "__name__": collection.document(position)})
            except (ValueError, TypeError, KeyError, UnicodeError) as exc:
                raise ValueError("invalid conversation cursor") from exc

        rows = []
        warnings = Counter()

        def result(next_cursor: str, status: str) -> dict:
            return {"conversations": rows, "page": {"nextCursor": next_cursor}, "status": status,
                    "sourceWarnings": [{"code": code, "count": count} for code, count in sorted(warnings.items())]}

        next_cursor = ""
        scanned = 0
        scan_query = query
        batch_size = max(50, size + 1)
        while True:
            documents = list(scan_query.limit(batch_size).stream())
            for document in documents:
                scanned += 1
                payload = document.to_dict() or {}
                if str(payload.get("visibility") or "active").lower() == "hidden":
                    continue
                count = _nonnegative_count(payload.get("messageCount"))
                space = conversation_space(payload, getattr(self, "_legacy_window", None))
                if not matches_chat_source(payload, getattr(self, "_space", "lcs")):
                    warnings["space_mismatch"] += 1
                    continue
                if len(rows) == size:
                    return result(next_cursor, "ready")
                if count is None:
                    warnings["invalid_message_count"] += 1
                updated = payload.get("updatedAt")
                rows.append({"conversationId": document.id, "title": str(payload.get("title") or ""),
                             "messageCount": count, "updatedAt": str(updated or ""),
                             "updatedAtJst": self._local_text(updated), "spaceId": space})
                if len(rows) == size:
                    native = isinstance(updated, datetime)
                    timestamp = (updated.rfc3339() if hasattr(updated, "rfc3339") else
                                 updated.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")) if native else str(updated or "")
                    next_cursor = base64.urlsafe_b64encode(json.dumps(
                        [scope, document.id, "datetime" if native else "string", timestamp]
                    ).encode()).decode()
            if len(documents) < batch_size:
                break
            scan_query = query.start_after(documents[-1])
        status = "ready" if rows or cursor or scanned else "never_used"
        return result("", status)

    def list_messages(
        self,
        *,
        chat_user_id: str,
        conversation_id: str,
        limit: int = 100,
        cursor: str = "",
    ) -> dict[str, Any]:
        if not chat_user_id or not conversation_id:
            return {"messages": [], "page": {"nextCursor": ""}}
        conversation_ref = (
            self._root()
            .document(chat_user_id)
            .collection("conversations")
            .document(conversation_id)
        )
        conversation = conversation_ref.get()
        conversation_payload = dict(conversation.to_dict() or {}) if conversation.exists else {}
        if not conversation.exists or not matches_chat_source(conversation_payload, getattr(self, "_space", "lcs")) or str(
            conversation_payload.get("visibility") or "active"
        ).lower() == "hidden":
            raise ValueError("conversation not found")
        messages_ref = conversation_ref.collection("messages")
        query = messages_ref.order_by(
            "timestamp", direction=firestore.Query.ASCENDING
        )
        cursor_scope = hashlib.sha256(json.dumps(
            [getattr(self, "_space", "lcs"), chat_user_id, conversation_id]
        ).encode()).hexdigest()[:20]
        if cursor:
            try:
                cursor_id = base64.urlsafe_b64decode(
                    cursor.encode("ascii")
                ).decode("utf-8")
                if cursor_id.startswith("["):
                    scope, cursor_id = json.loads(cursor_id)
                    if scope != cursor_scope or not isinstance(cursor_id, str):
                        raise ValueError
                elif getattr(self, "_space", "lcs") != "lcs":
                    raise ValueError
            except Exception as exc:
                raise ValueError("invalid message cursor") from exc
            if not cursor_id or "/" in cursor_id:
                raise ValueError("invalid message cursor")
            cursor_document = messages_ref.document(cursor_id).get()
            if not cursor_document.exists:
                raise ValueError("invalid message cursor")
            query = query.start_after(cursor_document)
        page_size = max(1, min(int(limit), 500))
        documents = list(query.limit(page_size + 1).stream())
        selected = documents[:page_size]
        messages = []
        attempts = []
        # Page only the receipts belonging to its inputs or outputs, including retries.
        for role, field in (("user", "userMessageId"), ("assistant", "assistantMessageId")):
            ids = [doc.id for doc in selected if (doc.to_dict() or {}).get("role") == role
                   and (doc.to_dict() or {}).get("turnId")]
            for start in range(0, len(ids), 30):
                receipts = conversation_ref.collection("message_attempts").where(
                    filter=FieldFilter(field, "in", ids[start:start + 30]))
                attempts.extend(data for item in receipts.stream() if accepts_child(
                    (data := item.to_dict() or {}), getattr(self, "_space", "lcs")))
        for document in selected:
            payload = document.to_dict() or {}
            role = str(payload.get("role") or "").lower()
            if role not in {"user", "assistant"} or not accepts_child(payload, getattr(self, "_space", "lcs")):
                continue
            resolved = resolve_message_mode({**payload, "id": document.id}, conversation_id=conversation_id, attempts=attempts)
            messages.append(
                {
                    "messageId": document.id,
                    "timestampJst": self._local_text(payload.get("timestamp") or payload.get("updatedAt")),
                    "role": role,
                    "roleLabel": "ユーザー" if role == "user" else "アシスタント",
                    "content": str(payload.get("content") or ""),
                    "mode": resolved.value,
                    "modeStatus": resolved.status,
                    "modeSource": resolved.source,
                    "feedback": str(payload.get("feedback") or "none"),
                    "status": str(payload.get("status") or ""),
                }
            )
        next_cursor = (
            base64.urlsafe_b64encode(json.dumps([cursor_scope, selected[-1].id]).encode()).decode("ascii")
            if len(documents) > page_size and selected
            else ""
        )
        return {"messages": messages, "page": {"nextCursor": next_cursor}}
