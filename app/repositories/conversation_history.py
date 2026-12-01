from __future__ import annotations

import base64
from collections import Counter, defaultdict
from copy import copy
import hashlib
import json
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import And, FieldFilter, Or
from google.cloud.firestore_v1.query import CollectionGroup
from google.api_core.datetime_helpers import DatetimeWithNanoseconds

from app.settings import Settings
from app.domain.production_chat import accepts_child, confirmed_source_settings, conversation_space, matches_chat_source, production_roots, resolve_root
from app.domain.log_message_keys import request_message_keys
from app.domain.message_modes import resolve_message_mode
from app.domain.selected_turns import selected_message_ids


class MessageHistoryChanged(ValueError):
    """A newer branch replaced previously displayed history between pages."""


def _message_cursor(cursor: str, scope: str, space: str) -> tuple[str, str]:
    if not cursor:
        return "", ""
    try:
        decoded = base64.urlsafe_b64decode(cursor.encode("ascii")).decode()
        if decoded.startswith("["):
            parts = json.loads(decoded)
            if not isinstance(parts, list) or len(parts) not in (2, 3) or parts[0] != scope:
                raise ValueError
            last, revision = parts[1], parts[2] if len(parts) == 3 else ""
        elif space == "lcs":
            last, revision = decoded, ""
        else:
            raise ValueError
        if not isinstance(last, str) or not last or "/" in last or not isinstance(revision, str):
            raise ValueError
        return last, revision
    except (ValueError, TypeError, UnicodeError) as exc:
        raise ValueError("invalid message cursor") from exc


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
        self._settings = settings
        self._roots = production_roots(settings)
        self._space = "lcs"
        self._root_collection = self._roots["lcs"]
        self._timezone = ZoneInfo(settings.monitor_timezone)

    def for_space(self, space: str):
        if space not in self._roots or (space == "misw" and space not in production_roots(
                confirmed_source_settings(self._settings, self._client))):
            return None
        scoped = copy(self)
        scoped._space = space
        scoped._root_collection = self._roots[space]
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

    def conversation_page(self, *, chat_user_id: str, limit: int, cursor: str = "", include_modes: bool = False) -> dict:
        if include_modes:
            # The parent list, selected turns, tombstones and mode receipts must describe one snapshot.
            return firestore.transactional(self._conversation_page)(
                self._client.transaction(read_only=True), chat_user_id, limit, cursor, include_modes=True,
            )
        return self._conversation_page(None, chat_user_id, limit, cursor, include_modes=False)

    def _conversation_page(self, transaction, chat_user_id, limit, cursor, *, include_modes):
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
        branched = set()
        warnings = Counter()

        def result(next_cursor: str, status: str) -> dict:
            if include_modes and rows:
                modes = self._page_modes(collection, [row["conversationId"] for row in rows], branched, transaction)
                for row in rows:
                    row["modes"] = modes[row["conversationId"]]
            return {"conversations": rows, "page": {"nextCursor": next_cursor}, "status": status,
                    "sourceWarnings": [{"code": code, "count": count} for code, count in sorted(warnings.items())]}

        next_cursor = ""
        scanned = 0
        scan_query = query
        batch_size = max(50, size + 1)
        while True:
            read_options = {"transaction": transaction} if include_modes else {}
            documents = list(scan_query.limit(batch_size).stream(**read_options))
            for document in documents:
                scanned += 1
                payload = document.to_dict() or {}
                if str(payload.get("visibility") or "active").strip().lower() == "hidden":
                    continue
                count = _nonnegative_count(payload.get("messageCount"))
                space = conversation_space(payload)
                if not matches_chat_source(payload, getattr(self, "_space", "lcs")):
                    warnings["space_mismatch"] += 1
                    continue
                if len(rows) == size:
                    return result(next_cursor, "ready")
                if count is None:
                    warnings["invalid_message_count"] += 1
                if payload.get("attemptContractVersion") == 1:
                    branched.add(document.id)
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

    def _child_headers(self, collection, ids, child, fields, transaction):
        """Read only metadata from this owner's selected conversations, in batches."""
        owner = collection.parent
        for offset in range(0, len(ids), 30):
            batch = [collection.document(cid) for cid in ids[offset:offset + 30]]
            paths = {ref.path for ref in batch}
            # Firestore orders references by path segments. These bounds enclose the
            # child collection within each exact conversation, even for prefix-related IDs.
            bounds = [And([FieldFilter("__name__", ">", ref),
                           FieldFilter("__name__", "<", ref.collection(child + "~").document("end"))])
                      for ref in batch]
            query = CollectionGroup(owner.collection(child)).select(fields).where(filter=Or(bounds))
            for doc in query.stream(transaction=transaction):
                parent = doc.reference.parent.parent
                if parent.path in paths:
                    yield parent.id, doc.id, doc.to_dict() or {}

    def _page_modes(self, collection, ids, branched, transaction):
        """Known modes of the visible user questions; never fetch chat text for badges."""
        space = self._space
        deleted = {(cid, mid) for cid, mid, _ in self._child_headers(
            collection, ids, "message_tombstones", [], transaction)}
        headers = defaultdict(list)
        fields = ["role", "timestamp", "turnId", "status", "parentTurnId", "spaceId", "space_id",
                  "modeAtSend", "requestId", "attemptId"]
        for cid, mid, data in self._child_headers(collection, ids, "messages", fields, transaction):
            if ((cid, mid) not in deleted and accepts_child(data, space)
                    and data.get("role") in ("user", "assistant")
                    and (cid in branched or "timestamp" in data)):
                headers[cid].append({**data, "id": mid})

        turns = defaultdict(dict)
        fields = ["acceptedAssistantMessageId", "acceptedUserMessageId", "acceptedVersion", "latestUserMessageId",
                  "parentAnchor", "sequence", "spaceId", "space_id"]
        for cid, tid, data in self._child_headers(collection, sorted(branched), "turns", fields, transaction):
            turns[cid][tid] = data if accepts_child(data, space) else {}
        questions = {}
        for cid in ids:
            rows = headers[cid]
            try:
                visible = set(selected_message_ids(rows, turns[cid])) if cid in branched else None
            except (TypeError, AttributeError, ValueError):
                # Inconsistent turn metadata cannot establish a visible mode for this conversation.
                visible = set()
            questions[cid] = [row for row in rows if row["role"] == "user"
                              and (visible is None or row["id"] in visible)]

        receipts = defaultdict(list)
        needed = [cid for cid, rows in questions.items() if any(q.get("turnId") for q in rows)]
        fields = ["mode", "userMessageId", "turnId", "conversationId", "attemptId", "requestId",
                  "requestAcceptedAt", "preAdmission", "spaceId", "space_id"]
        for cid, _, data in self._child_headers(collection, needed, "message_attempts", fields, transaction):
            if accepts_child(data, space):
                receipts[cid, data.get("userMessageId")].append(data)
        result = {}
        for cid, rows in questions.items():
            modes = {resolve_message_mode(row, conversation_id=cid, attempts=receipts[cid, row["id"]]).value
                     for row in rows}
            result[cid] = [mode for mode in ("internal", "websearch") if mode in modes]
        return result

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
        transaction = self._client.transaction(read_only=True)
        return firestore.transactional(self._message_page)(
            transaction, conversation_ref, chat_user_id, conversation_id, limit, cursor
        )

    def _message_page(
        self, transaction, conversation_ref, chat_user_id: str, conversation_id: str, limit: int, cursor: str,
    ) -> dict[str, Any]:
        space = getattr(self, "_space", "lcs")
        conversation = conversation_ref.get(transaction=transaction)
        parent = conversation.to_dict() or {}
        if (not conversation.exists or not matches_chat_source(parent, space)
                or str(parent.get("visibility") or "").strip().lower() == "hidden"):
            raise ValueError("conversation not found")

        scope = hashlib.sha256(json.dumps([space, chat_user_id, conversation_id]).encode()).hexdigest()[:20]
        last, revision = _message_cursor(cursor, scope, space)
        size = max(1, min(int(limit), 500))
        if parent.get("attemptContractVersion") == 1:
            selected, more, revision = self._current_branch_page(conversation_ref, transaction, space, last, revision, size)
        else:
            selected, more = self._legacy_page(conversation_ref, transaction, space, last, revision, size)
            revision = "legacy"
        messages = []
        attempts = []
        # Page only the receipts belonging to its inputs or outputs, including retries.
        for role, field in (("user", "userMessageId"), ("assistant", "assistantMessageId")):
            ids = [doc.id for doc in selected if (doc.to_dict() or {}).get("role") == role
                   and (doc.to_dict() or {}).get("turnId")]
            for offset in range(0, len(ids), 30):
                receipts = conversation_ref.collection("message_attempts").where(
                    filter=FieldFilter(field, "in", ids[offset:offset + 30]))
                attempts.extend(data for item in receipts.stream(transaction=transaction) if accepts_child(
                    (data := item.to_dict() or {}), space))
        for document in selected:
            payload = document.to_dict() or {}
            role = str(payload.get("role") or "").lower()
            if role not in {"user", "assistant"} or not accepts_child(payload, space):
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
            base64.urlsafe_b64encode(json.dumps([scope, selected[-1].id, revision]).encode()).decode("ascii")
            if more
            else ""
        )
        return {"messages": messages, "page": {"nextCursor": next_cursor}}

    def _legacy_page(self, conversation_ref, transaction, space, last, revision, size):
        """Old conversations have chronological rows; scan only as far as the next visible page."""
        if revision and revision != "legacy":
            raise MessageHistoryChanged("会話が更新されました。先頭から読み直してください。")
        messages = conversation_ref.collection("messages")
        tombstones = conversation_ref.collection("message_tombstones")
        query = messages.order_by("timestamp")
        if last:
            previous = messages.document(last).get(transaction=transaction)
            if not previous.exists:
                raise MessageHistoryChanged("会話が更新されました。先頭から読み直してください。")
            query = query.start_after(previous)
        selected = []
        batch_size = min(500, max(20, size + 1))
        while len(selected) <= size:
            batch = list(query.limit(batch_size).stream(transaction=transaction))
            candidates = [doc for doc in batch if (row := doc.to_dict() or {}).get("role") in ("user", "assistant")
                          and accepts_child(row, space)]
            if candidates:
                receipts = self._client.get_all([tombstones.document(doc.id) for doc in candidates],
                                                transaction=transaction, field_paths=[])
                deleted = {doc.id for doc in receipts if doc.exists}
                selected.extend(doc for doc in candidates if doc.id not in deleted)
            if len(batch) < batch_size:
                break
            query = query.start_after(batch[-1])
        return selected[:size], len(selected) > size

    def _message_headers(self, conversation_ref, transaction, space, *, branched, extra_fields=()):
        fields = ["role", "timestamp", "turnId", "status", "parentTurnId", "spaceId", "space_id", *extra_fields]
        tombstones = {doc.id for doc in conversation_ref.collection("message_tombstones")
                      .select([]).stream(transaction=transaction)}
        headers = []
        for doc in conversation_ref.collection("messages").select(fields).stream(transaction=transaction):
            row = doc.to_dict() or {}
            if doc.id not in tombstones and row.get("role") in ("user", "assistant") and accepts_child(row, space):
                headers.append({**row, "id": doc.id})
        turns = {}
        if branched:
            for doc in conversation_ref.collection("turns").stream(transaction=transaction):
                turn = doc.to_dict() or {}
                # A mismatched turn must suppress even untagged physical messages.
                turns[doc.id] = turn if accepts_child(turn, space) else {}
        return headers, turns

    def log_texts(self, *, chat_user_id, conversation_id, events, columns):
        """Read selected message bodies for an entire conversation in one read snapshot."""
        if not conversation_id or "/" in conversation_id or conversation_id in (".", ".."):
            return [{} for _ in events]
        ref = self._root().document(chat_user_id).collection("conversations").document(conversation_id)

        @firestore.transactional
        def read(tx):
            doc = ref.get(transaction=tx)
            parent = doc.to_dict() or {}
            if (not doc.exists or not matches_chat_source(parent, self._space)
                    or str(parent.get("visibility") or "").strip().lower() == "hidden"):
                return [{} for _ in events]
            branched = parent.get("attemptContractVersion") == 1
            headers, turns = self._message_headers(ref, tx, self._space, branched=branched,
                                                   extra_fields=("requestId", "grounded.requestId"))
            try:
                visible = set(selected_message_ids(headers, turns) if branched else (row["id"] for row in headers))
            except (AttributeError, TypeError, ValueError):
                # An invalid stored turn cannot establish the visible branch. Database
                # read errors propagate rather than pretending the text was missing.
                visible = set()
            if not visible:
                return [{} for _ in events]
            receipts = [r for item in ref.collection("message_attempts").select([
                "requestId", "attemptId", "conversationId", "turnId", "userMessageId",
                "assistantMessageId", "preAdmission", "spaceId", "space_id",
            ]).stream(transaction=tx) if accepts_child((r := item.to_dict() or {}), self._space)]
            keys = request_message_keys(events, headers, receipts, space=self._space,
                                        conversation_id=conversation_id, visible=visible, turns=turns)
            roles = {role: column for role, column in (("user", "questionText"), ("assistant", "answerText"))
                     if column in columns}
            ids = sorted({mid for match in keys for role, mid in match.items() if role in roles})
            messages = ref.collection("messages")
            content = {}
            for offset in range(0, len(ids), 200):
                refs = [messages.document(mid) for mid in ids[offset:offset + 200]]
                for item in self._client.get_all(refs, field_paths=["content"], transaction=tx):
                    if item.exists:
                        value = (item.to_dict() or {}).get("content")
                        if isinstance(value, str):
                            content[item.id] = value
            return [{roles[role]: content[mid] for role, mid in match.items()
                     if role in roles and mid in content} for match in keys]

        return read(self._client.transaction(read_only=True))

    def _current_branch_page(self, conversation_ref, transaction, space, last, revision, size):
        messages = conversation_ref.collection("messages")
        headers, turns = self._message_headers(conversation_ref, transaction, space, branched=True)
        visible = selected_message_ids(headers, turns)
        current_revision = hashlib.sha256(json.dumps(visible).encode()).hexdigest()[:24]
        if revision and revision != current_revision:
            raise MessageHistoryChanged("会話が更新されました。先頭から読み直してください。")
        try:
            start = visible.index(last) + 1 if last else 0
        except ValueError as exc:
            raise ValueError("invalid message cursor") from exc
        page = visible[start:start + size]
        selected = []
        if page:
            snapshots = self._client.get_all([messages.document(mid) for mid in page], transaction=transaction)
            by_id = {doc.id: doc for doc in snapshots}
            selected = [by_id[mid] for mid in page]
        return selected, start + size < len(visible), current_revision
