from __future__ import annotations

import hashlib
import logging
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

from google.cloud import bigquery, firestore
from google.api_core.exceptions import (
    DeadlineExceeded,
    InternalServerError,
    ServiceUnavailable,
    TooManyRequests,
)
from google.api_core.retry import Retry
from google.cloud.firestore_v1.base_query import FieldFilter
from google.cloud.firestore_v1.field_path import FieldPath

from app.domain.analytics_roster_projection import (
    UserScopeProjection,
    project_user_scope,
)
from app.domain.message_modes import VALID_MODES
from app.domain.identity_reconciliation import reconcile_identities
from app.domain.management_errors import ManagementError
from app.domain.production_chat import confirmed_source_settings, accepts_child, read_verified_root, conversation_space, matches_chat_source, production_roots, resolve_root, scoped_id
from app.domain.roster_records import read_canonical_roster_collection
from app.repositories.user_directory import UserDirectoryRepository
from app.services.user_management import UserManagementService
from app.settings import Settings


LOGGER = logging.getLogger(__name__)


class ProjectionDataError(ValueError):
    """A source document cannot be projected without inventing analytics data."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ProjectionReadError(RuntimeError):
    """A bounded canonical Firestore read could not be completed."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ChatRootRecord:
    root_id: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class ChatConversationRecord:
    root_id: str
    conversation_id: str
    conversation: dict[str, Any]
    messages: list[dict[str, Any]]
    attempts: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class FullChatSnapshot:
    roots: list[ChatRootRecord] = field(default_factory=list)
    conversations: list[ChatConversationRecord] = field(default_factory=list)
    issues: Counter[str] = field(default_factory=Counter)


ProgressCallback = Callable[[str, int], None]
NO_INTERNAL_RETRY = Retry(predicate=lambda _exc: False, deadline=0)


def _timestamp(value: Any) -> datetime | None:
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


def _firestore_iso(value: datetime) -> str:
    resolved = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return resolved.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _local_date(value: datetime, *, timezone_name: str):
    return value.astimezone(ZoneInfo(timezone_name)).date()


def _stable_id(*parts: str) -> str:
    seed = "|".join(str(part or "").strip() for part in parts)
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


def project_conversation(
    *, roster_id: str, user_id: str, conversation_id: str,
    conversation: dict[str, Any], messages: list[dict[str, Any]],
    timezone_name: str,
) -> dict[str, Any]:
    source = "misw" if conversation_space(conversation) == "misw" else "lcs"
    messages = [item for item in messages if accepts_child(item, source)]
    user_messages = [item for item in messages if str(item.get("role") or "").strip().lower() == "user"]
    assistant_messages = [item for item in messages if str(item.get("role") or "").strip().lower() == "assistant"]
    timestamps = [value for item in messages if (value := _timestamp(item.get("timestamp") or item.get("updatedAt"))) is not None]
    modes = Counter(mode for item in user_messages if (mode := str(item.get("modeAtSend") or "").strip().lower()) in VALID_MODES)
    conversation_updated_at = _timestamp(conversation.get("updatedAt"))
    if not timestamps and conversation_updated_at is None:
        raise ProjectionDataError("missing_conversation_timestamp")
    first_active_at = min(timestamps) if timestamps else conversation_updated_at
    last_active_at = max(timestamps) if timestamps else conversation_updated_at
    if first_active_at is None or last_active_at is None:
        raise ProjectionDataError("missing_conversation_timestamp")
    return {
        "space_id": conversation_space(conversation),
        "event_id": "conversation:" + scoped_id(_stable_id(roster_id, conversation_id), conversation_space(conversation)),
        "conversation_id": conversation_id,
        "user_id": user_id,
        "roster_id": roster_id,
        "first_active_at": first_active_at,
        "last_active_at": last_active_at,
        "updated_date": _local_date(last_active_at, timezone_name=timezone_name),
        "user_message_count": len(user_messages),
        "assistant_message_count": len(assistant_messages),
        "followup_count": max(0, len(user_messages) - 1),
        "active_days": len({_local_date(value, timezone_name=timezone_name) for value in timestamps}),
        "primary_mode": modes.most_common(1)[0][0] if modes else "unknown",
        "status": str(conversation.get("visibility") or "active"),
        "source_event_ts": last_active_at,
        "materialized_at": datetime.now(timezone.utc),
    }


def project_citations(
    *, roster_id: str, user_id: str, conversation_id: str,
    messages: Iterable[dict[str, Any]], timezone_name: str, space_id: str = "unattributed",
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for message in messages:
        if str(message.get("role") or "").lower() != "assistant" or not accepts_child(message, "misw" if space_id == "misw" else "lcs"):
            continue
        grounded = message.get("grounded") if isinstance(message.get("grounded"), dict) else {}
        citations = grounded.get("citations") if isinstance(grounded.get("citations"), list) else []
        request_id = str(grounded.get("requestId") or message.get("requestId") or "").strip()
        request_id = scoped_id(request_id, space_id)
        message_id = str(message.get("id") or message.get("messageId") or "").strip()
        answer_ts = _timestamp(message.get("timestamp") or message.get("updatedAt"))
        if answer_ts is None:
            continue
        for index, citation in enumerate(citations):
            if not isinstance(citation, dict):
                continue
            citation_id = str(citation.get("citation_id") or "").strip()
            rows.append(
                {
                    "event_id": "citation:" + scoped_id(_stable_id(roster_id, conversation_id, message_id, citation_id, str(index)), space_id),
                    "space_id": space_id,
                    "answer_event_id": f"answer:{request_id}" if request_id else "",
                    "answer_ts": answer_ts,
                    "answer_date": _local_date(answer_ts, timezone_name=timezone_name),
                    "user_id": user_id,
                    "roster_id": roster_id,
                    "message_id": message_id,
                    "citation_order": index,
                    "source_type": str(citation.get("source_type") or ""),
                    "source_system": "",
                    "document_key": citation_id,
                    "display_title": str(citation.get("display_title") or citation.get("title") or "")[:500],
                    "page_number": int(citation["page"]) if str(citation.get("page") or "").isdigit() else None,
                    "access_status": str(citation.get("access_status") or ""),
                    "trust_tier": "",
                    "primary_product_key": "",
                    "source_event_ts": answer_ts,
                    "materialized_at": datetime.now(timezone.utc),
                }
            )
    return rows


ATTEMPT_EVIDENCE_SCHEMA = [
    (name, "STRING") for name in ("family", "event_id", "space_id", "user_id", "roster_id",
                                   "conversation_id", "turn_id", "request_id", "trace_id", "message_id", "mode", "receipt_failure")
] + [("is_followup", "BOOL"), ("turn_receipt_verified", "BOOL"), ("message_persisted", "BOOL"),
     ("assistant_error_present", "BOOL"), ("answer_date", "DATE")]


TRUSTED_ROSTER_IDENTITY_SCHEMA = [("roster_id", "STRING"), ("user_id", "STRING")]

USER_SCOPE_SCHEMA = [
    ("snapshot_run_id", "STRING"), ("snapshot_created_at", "TIMESTAMP"),
    ("roster_id", "STRING"), ("user_id", "STRING"), ("name", "STRING"), ("email", "STRING"), ("email_verified_since", "TIMESTAMP"),
    ("area", "STRING"), ("area_key", "STRING"),
    ("workplace", "STRING"), ("role", "STRING"), ("department", "STRING"), ("mr_experience", "STRING"), ("hire_year", "INT64"),
    ("team", "STRING"),
    ("label_ids_json", "STRING"), ("labels_json", "STRING"),
    ("is_active", "BOOL"), ("global_scope_enabled", "BOOL"), ("user_map_scope_enabled", "BOOL"),
    ("is_admin", "BOOL"), ("updated_at", "TIMESTAMP"),
    ("roster_isolated_count", "INT64"), ("roster_issue_counts_json", "STRING"), ("roster_export_scope_json", "STRING"),
    ("roster_diagnostic_fingerprint", "STRING"),
    ("global_label_catalog_status", "STRING"), ("global_label_catalog_issues_json", "STRING"),
    ("user_map_label_catalog_status", "STRING"), ("user_map_label_catalog_issues_json", "STRING"),
]


CONVERSATION_SCHEMA = [
    ("space_id", "STRING"),
    ("event_id", "STRING"), ("conversation_id", "STRING"), ("user_id", "STRING"), ("roster_id", "STRING"),
    ("first_active_at", "TIMESTAMP"), ("last_active_at", "TIMESTAMP"), ("updated_date", "DATE"),
    ("user_message_count", "INT64"), ("assistant_message_count", "INT64"), ("followup_count", "INT64"),
    ("active_days", "INT64"), ("primary_mode", "STRING"), ("status", "STRING"),
    ("source_event_ts", "TIMESTAMP"), ("materialized_at", "TIMESTAMP"),
]
CITATION_SCHEMA = [
    ("space_id", "STRING"),
    ("event_id", "STRING"), ("answer_event_id", "STRING"), ("answer_ts", "TIMESTAMP"), ("answer_date", "DATE"),
    ("user_id", "STRING"), ("roster_id", "STRING"), ("message_id", "STRING"), ("citation_order", "INT64"),
    ("source_type", "STRING"), ("source_system", "STRING"), ("document_key", "STRING"), ("display_title", "STRING"),
    ("page_number", "INT64"), ("access_status", "STRING"), ("trust_tier", "STRING"),
    ("primary_product_key", "STRING"), ("source_event_ts", "TIMESTAMP"), ("materialized_at", "TIMESTAMP"),
]


def struct_array_parameter(
    name: str,
    schema: list[tuple[str, str]],
    rows: list[dict[str, Any]],
) -> bigquery.ArrayQueryParameter:
    row_type = bigquery.StructQueryParameterType(
        *(bigquery.ScalarQueryParameterType(kind, name=field) for field, kind in schema)
    )
    values = [
        bigquery.StructQueryParameter(
            None,
            *(bigquery.ScalarQueryParameter(field, kind, row.get(field)) for field, kind in schema),
        )
        for row in rows
    ]
    return bigquery.ArrayQueryParameter(name, row_type, values)


def _conversation_owner(path: str, *, root_collection: str) -> tuple[str, str] | None:
    parts = str(path or "").split("/")
    if (
        len(parts) == 4
        and parts[0] == root_collection
        and parts[2] == "conversations"
        and all(parts)
    ):
        return parts[1], parts[3]
    return None


def _message_owner(path: str, *, root_collection: str, child: str = "messages") -> tuple[str, str] | None:
    parts = str(path or "").split("/")
    if (
        len(parts) == 6
        and parts[0] == root_collection
        and parts[2] == "conversations"
        and parts[4] == child
        and all(parts)
    ):
        return parts[1], parts[3]
    return None


class FirestoreChatReader:
    """The only reader for a complete persisted chat snapshot.

    A full rebuild uses one root stream, one conversations collection-group
    stream, and one messages collection-group stream.  It never performs one
    messages RPC per conversation.
    """

    def __init__(
        self,
        client: Any,
        *,
        root_collection: str,
        read_timeout_seconds: int,
        read_page_size: int = 1000,
    ) -> None:
        self._client = client
        self._root_collection = str(root_collection or "").strip()
        self.other_roots = frozenset()
        self._read_timeout_seconds = max(1, int(read_timeout_seconds))
        self._read_page_size = max(1, int(read_page_size))

    def _paged_collection_group(
        self,
        name: str,
        *,
        progress: ProgressCallback | None,
    ):
        cursor = None
        total = 0
        empty_failures = 0
        while True:
            query = (
                self._client.collection_group(name)
                .order_by(FieldPath.document_id())
                .limit(self._read_page_size)
            )
            if cursor is not None:
                query = query.start_after(cursor)
            page_count = 0
            interrupted = None
            try:
                for document in query.stream(
                    retry=NO_INTERNAL_RETRY,
                    timeout=self._read_timeout_seconds,
                ):
                    page_count += 1
                    total += 1
                    cursor = document
                    yield document
                    if progress is not None and total % 250 == 0:
                        progress(f"firestore_{name}_read", total)
            except (
                DeadlineExceeded,
                InternalServerError,
                ServiceUnavailable,
                TooManyRequests,
            ) as exc:
                interrupted = exc

            if page_count > 0:
                empty_failures = 0
                if progress is not None and total % 250:
                    progress(f"firestore_{name}_read", total)
                if interrupted is not None:
                    if progress is not None:
                        progress(f"firestore_{name}_resume", total)
                    continue
            elif interrupted is not None:
                empty_failures += 1
                if progress is not None:
                    progress(f"firestore_{name}_retry", empty_failures)
                if empty_failures >= 3:
                    raise ProjectionReadError(
                        f"firestore_{name}_read_failed"
                    ) from interrupted
                time.sleep(empty_failures)
                continue

            if page_count == 0 or page_count < self._read_page_size:
                return

    def full_snapshot(
        self,
        *,
        progress: ProgressCallback | None = None,
    ) -> FullChatSnapshot:
        snapshot = FullChatSnapshot()

        for document in self._client.collection(self._root_collection).stream(
            retry=NO_INTERNAL_RETRY,
            timeout=self._read_timeout_seconds,
        ):
            snapshot.roots.append(
                ChatRootRecord(root_id=document.id, payload=document.to_dict() or {})
            )
        if progress is not None:
            progress("firestore_roots_read", len(snapshot.roots))

        conversations: dict[tuple[str, str], dict[str, Any]] = {}
        for document in self._paged_collection_group(
            "conversations", progress=progress
        ):
            owner = _conversation_owner(
                document.reference.path, root_collection=self._root_collection
            )
            if owner is None:
                if document.reference.path.split("/", 1)[0] not in self.other_roots:
                    snapshot.issues["unexpected_conversation_path"] += 1
                continue
            if owner in conversations:
                snapshot.issues["duplicate_conversation_path"] += 1
                continue
            conversations[owner] = document.to_dict() or {}
        if progress is not None:
            progress("firestore_conversations_read", len(conversations))

        messages: dict[tuple[str, str], list[dict[str, Any]]] = {}
        message_count = 0
        for document in self._paged_collection_group("messages", progress=progress):
            owner = _message_owner(
                document.reference.path, root_collection=self._root_collection
            )
            if owner is None:
                if document.reference.path.split("/", 1)[0] not in self.other_roots:
                    snapshot.issues["unexpected_message_path"] += 1
                continue
            payload = document.to_dict() or {}
            messages.setdefault(owner, []).append({**payload, "id": document.id})
            message_count += 1

        attempts = defaultdict(list)
        if any(item.get("attemptContractVersion") for item in conversations.values()):
            for document in self._paged_collection_group("message_attempts", progress=progress):
                owner = _message_owner(document.reference.path, root_collection=self._root_collection, child="message_attempts")
                if owner in conversations:
                    attempts[owner].append(document.to_dict() or {})
        for owner, conversation in conversations.items():
            conversation_messages = messages.pop(owner, [])
            snapshot.conversations.append(
                ChatConversationRecord(
                    root_id=owner[0],
                    conversation_id=owner[1],
                    conversation=conversation,
                    messages=conversation_messages,
                    attempts=attempts[owner],
                )
            )
        snapshot.issues["orphan_message_conversation"] += sum(
            len(items) for items in messages.values()
        )
        if snapshot.issues["orphan_message_conversation"] == 0:
            del snapshot.issues["orphan_message_conversation"]
        return snapshot


class FirestoreProjector:
    """Single bounded projector for roster identity, conversations, and citations."""

    def __init__(
        self,
        settings: Settings,
        *,
        firestore_client: Any | None = None,
        directory: UserDirectoryRepository | None = None,
    ) -> None:
        database = str(settings.monitor_firestore_database or "(default)").strip() or "(default)"
        self._firestore = firestore_client or firestore.Client(project=settings.monitor_project_id, database=database)
        self._settings = confirmed_source_settings(settings, self._firestore)
        self._chat_reader = FirestoreChatReader(
            self._firestore,
            root_collection=settings.monitor_firestore_chat_collection,
            read_timeout_seconds=settings.monitor_firestore_read_timeout_seconds,
            read_page_size=settings.monitor_firestore_read_page_size,
        )
        self._directory = directory or UserDirectoryRepository(settings, client=self._firestore)
        self._manager = UserManagementService(
            directory=self._directory,
            audit_retention_days=settings.monitor_admin_change_retention_days,
        )

    @property
    def misw_logs_enabled(self) -> bool:
        return self._settings.misw_logs_enabled

    def resolve_chat_identities(self) -> int:
        raw = self._directory.list_users(include_inactive=True)
        # Rerun ownership checks on pending rows as well. All downstream
        # consumers still read their persisted quarantine through canonical roster.
        records = read_canonical_roster_collection([{**row, "identity_review": None} for row in raw])
        users = {record.value["roster_id"]: record.value for record in records
                 if record.identity_eligible or set(record.issues) & {"duplicate_identity", "duplicate_email", "invalid_identity_metadata"}}
        trusted = []
        for space, collection in production_roots(self._settings).items():
            for document in self._firestore.collection(collection).stream(
                retry=NO_INTERNAL_RETRY, timeout=self._settings.monitor_firestore_read_timeout_seconds,
            ):
                root = read_verified_root(space, document.id, document.to_dict() or {})
                if root:
                    trusted.append(root)
        issues = Counter()
        decisions = reconcile_identities(users, trusted, issues=issues)
        matched = 0
        previous = {row.get("_document_id") or row.get("roster_id"): row.get("identity_review") for row in raw}
        for record in records:
            user = record.value
            rid = user["roster_id"]
            decision = decisions.get(rid)
            if not decision:
                if previous.get(rid):
                    issues["identity_review_pending"] += 1
                continue
            review = decision.review
            try:
                if not record.identity_eligible and not review:
                    continue
                if not review:
                    if user["email"] != decision.email:
                        self._manager.adopt_verified_email(user, decision.email)
                    elif not user.get("chat_user_id") or not user.get("user_id"):
                        self._manager.bind_chat_identity(rid, chat_user_id=decision.root,
                                                         user_id=decision.subject, expected_email=decision.email)
                    if previous.get(rid):
                        self._directory.set_identity_review(rid, None, expected_review=previous[rid])
                    matched += 1
                    continue
            except ManagementError as exc:
                if exc.code not in {"bound_email", "duplicate_email", "duplicate_identity",
                                    "update_conflict", "user_deleted", "verified_identity_conflict"}:
                    raise
                review = {"code": exc.code, "verified_email": decision.email, "related_roster_ids": []}
            self._directory.set_identity_review(rid, review)
            issues[review["code"]] += 1
        self._binding_issues = issues
        return matched

    def user_scope_rows(self) -> UserScopeProjection:
        return project_user_scope(self._directory)

    def changed_conversation_rows(
        self,
        *,
        window_start: datetime,
        window_end: datetime,
        attempt_evidence: list[dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
        conversation_rows: list[dict[str, Any]] = []
        citation_rows: list[dict[str, Any]] = []
        issues = Counter(getattr(self, "_binding_issues", {}))
        # Read the full collection before filtering active rows so an inactive
        # duplicate identity cannot make the active row look unambiguous.  This
        # is the same collection-level authority used by scope projection,
        # identity binding, trace, and historical rebuild.
        records = read_canonical_roster_collection(
            self._directory.list_users(include_inactive=True)
        )
        for record in records:
            if not record.identity_eligible:
                for issue in record.issues:
                    issues[f"roster_{issue}"] += 1
                continue
            user = record.value
            chat_user_id = str(user.get("chat_user_id") or "").strip()
            user_id = str(user.get("user_id") or "").strip()
            if not chat_user_id or not user_id:
                continue
            for space, collection in production_roots(self._settings).items():
                state, root = resolve_root(self._firestore.collection(collection), user, alternate=getattr(self._settings, "misw_logs_enabled", False),
                                           read_args={"timeout": self._settings.monitor_firestore_read_timeout_seconds})
                if state != "ready":
                    if state != "never_used":
                        issues[f"{space}_{state}"] += 1
                    continue
                conversations = root.collection("conversations")
                read_args = {"retry": NO_INTERNAL_RETRY, "timeout": self._settings.monitor_firestore_read_timeout_seconds}
                changed = {}
                for lower, upper in ((_firestore_iso(window_start), _firestore_iso(window_end)), (window_start, window_end)):
                    query = (conversations.where(filter=FieldFilter("updatedAt", ">=", lower))
                             .where(filter=FieldFilter("updatedAt", "<", upper)))
                    for snapshot in query.stream(**read_args):
                        changed[snapshot.id] = snapshot
                for conversation_doc in changed.values():
                    conversation = conversation_doc.to_dict() or {}
                    if not matches_chat_source(conversation, space):
                        issues[f"invalid_{space}_conversation_tag"] += 1
                        continue
                    message_docs = list(
                        conversation_doc.reference.collection("messages")
                        .order_by("timestamp")
                        .stream(
                            retry=NO_INTERNAL_RETRY,
                            timeout=self._settings.monitor_firestore_read_timeout_seconds,
                        )
                    )
                    messages = [{**(item.to_dict() or {}), "id": item.id} for item in message_docs]
                    try:
                        conversation_rows.append(project_conversation(
                            roster_id=user["roster_id"], user_id=user_id, conversation_id=conversation_doc.id,
                            conversation=conversation, messages=messages,
                            timezone_name=self._settings.monitor_timezone,
                        ))
                    except ProjectionDataError as exc:
                        issues[exc.code] += 1
                        continue
                    if attempt_evidence is not None:
                        # The same evidence resolver is used by initial historical replay.
                        from app.jobs.rebuild_history import TelemetryIndex, compile_conversation_history

                        receipts = ([doc.to_dict() or {} for doc in conversation_doc.reference
                                     .collection("message_attempts").stream(**read_args)]
                                    if conversation.get("attemptContractVersion") else [])
                        questions, answers = compile_conversation_history(
                            roster_id=user["roster_id"], user_id=user_id, conversation_id=conversation_doc.id,
                            conversation=conversation, messages=messages, attempts=receipts, telemetry=TelemetryIndex(),
                            timezone_name=self._settings.monitor_timezone,
                        )
                        for family, rows in (("question", questions), ("answer", answers)):
                            for row in rows:
                                verified_turn = row.get("turn_receipt_verified") is True
                                # A receipt from the verified legacy root may corroborate a
                                # known LCS fact; the receipt itself does not establish a BU.
                                matches_space = (row.get("space_id") == space or
                                    (space == "lcs" and row.get("space_id") == "unattributed" and verified_turn))
                                if (row.get("mode_evidence_exact") is True and matches_space
                                        and window_start <= row[f"{family}_ts"] < window_end
                                        and (verified_turn or row.get("mode") in VALID_MODES or row.get("is_followup") is not None)):
                                    attempt_evidence.append({"family": family, **{
                                        key: row.get(key) for key, _ in ATTEMPT_EVIDENCE_SCHEMA if key != "family"}})
                    citation_rows.extend(project_citations(
                        roster_id=user["roster_id"], user_id=user_id, conversation_id=conversation_doc.id,
                        messages=messages, timezone_name=self._settings.monitor_timezone,
                        space_id=conversation_rows[-1]["space_id"],
                    ))
        return conversation_rows, citation_rows, dict(sorted(issues.items()))
