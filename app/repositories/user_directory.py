from __future__ import annotations

import hashlib
from functools import cached_property
from time import monotonic
from concurrent.futures import ThreadPoolExecutor
from secrets import token_bytes
import unicodedata
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Any

from google.api_core.datetime_helpers import DatetimeWithNanoseconds
from google.protobuf.timestamp_pb2 import Timestamp
from google.api_core.exceptions import AlreadyExists, GoogleAPICallError, RetryError
from google.cloud import firestore
from google.cloud.firestore_v1.base_query import And, FieldFilter, Or

from app.domain.chat_usage import ChatUsage, TOKYO, business_dates, event_time
from app.domain.identity_reconciliation import email_attribution_since, history_emails, reconcile_identities
from app.domain.production_chat import accepts_child, matches_chat_source, confirmed_source_settings, production_roots, read_verified_root, source_profile
from app.domain.management_errors import ManagementError, revision_text
from app.domain.roster_records import normalize_roster_email
from app.repositories.iap_queue import IapQueue, public as public_iap, transitions
from app.repositories.person_numbers import PersonNumberRegistry
from app.repositories.trace_roster import LiveTraceRoster
from app.repositories.read_cache import PublishedReadCache
from app.settings import Settings


_USER_DOCUMENT_FIELDS = frozenset(
    {
        "roster_id",
        "user_id",
        "chat_user_id",
        "identity_bound_at",
        "name",
        "email",
        "area",
        "workplace",
        "area_key",
        "role",
        "department",
        "mr_experience",
        "hire_year",
        "team",
        "label_ids",
        "is_active",
        "is_deleted",
        "deleted_at",
        "deleted_by",
        "created_at",
        "updated_at",
        "updated_by",
    }
)

_IDENTITY_FIELDS = ("chat_user_id", "user_id", "identity_bound_at", "identity_review",
                    "identity_email_history", "identity_email_since", "identity_replay_pending", "identity_replay_result", "merged_into")
_DOCUMENT_ID_FIELD = "_document_id"
_LABEL_DOCUMENT_FIELDS = frozenset(
    {
        "label_id",
        "name",
        "color",
        "is_active",
        "created_at",
        "updated_at",
        "updated_by",
    }
)


def _published_replay(receipt, source, generation, watermark, configured_start):
    from app.jobs.person_replay import instant

    if not isinstance(receipt, dict) or receipt.get("state") != "completed" or receipt.get("source") != source:
        return False
    end = instant(receipt.get("through"))
    target = instant(receipt.get("targetEnd"))
    first = instant(receipt.get("from"))
    checked = instant(receipt.get("lastChecked"))
    if first is None or checked is None or end is None or not first <= end <= checked:
        return False
    # Automatic replay freezes the initial retained partition. At completion the
    # same policy's moving lower edge can only be later. A short manual interval
    # cannot stand in for the required retained history.
    retained_start = checked.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=179)
    required_start = max(retained_start, instant(configured_start) or retained_start)
    return (first <= required_start and instant(receipt.get("generation")) == generation and target is not None
            and watermark is not None and generation <= target <= end <= watermark)


class UserDirectoryRepository:
    def __init__(self, settings: Settings, *, client: Any | None = None) -> None:
        database = str(settings.monitor_firestore_database or "(default)").strip() or "(default)"
        self._client = client or firestore.Client(project=settings.monitor_project_id, database=database)
        self._settings = settings
        self._users = settings.monitor_firestore_user_collection
        self._labels = settings.monitor_firestore_label_collection
        self._changes = settings.monitor_firestore_admin_change_collection
        self._claims = settings.monitor_firestore_unique_claim_collection

    @cached_property
    def management_reference_key(self) -> bytes:
        # One database-wide key survives restarts and simultaneous first access.
        ref = self._client.collection("monitor_web_configuration").document("management_refs_v1")
        snapshot = ref.get()
        if not snapshot.exists:
            candidate = token_bytes(32)
            try:
                ref.create({"key": candidate})
            except AlreadyExists:
                snapshot = ref.get()
            else:
                return candidate
        key = (snapshot.to_dict() or {}).get("key")
        if not isinstance(key, bytes) or len(key) != 32:
            raise ValueError("invalid management reference configuration")
        return key

    def _user_collection(self):
        return self._client.collection(self._users)

    def _label_collection(self):
        return self._client.collection(self._labels)

    def _claim_collection(self):
        return self._client.collection(self._claims)

    @cached_property
    def iap_queue(self):
        return IapQueue(self._client)

    @cached_property
    def _numbers(self):
        return PersonNumberRegistry(self._client, self._claim_collection())

    @cached_property
    def _trace_roster(self):
        return LiveTraceRoster(self, self._client, self._users, self._settings.monitor_firestore_read_timeout_seconds)

    def trace_user(self, key, view):
        return self._trace_roster.get(key, view)

    def ensure_analytics_numbers(self, roster_ids: list[str]) -> dict[str, str]:
        return self._numbers.ensure(roster_ids)

    @staticmethod
    def _claim_document_id(kind: str, value: str) -> str:
        normalized = str(value or "").strip()
        digest = hashlib.sha256(
            f"{kind}|{normalized}".encode("utf-8")
        ).hexdigest()
        return f"{kind}_{digest}"

    @staticmethod
    def _user_claim_values(payload: dict[str, Any]) -> set[tuple[str, str]]:
        values: set[tuple[str, str]] = set()
        try:
            email = normalize_roster_email(payload.get("email"))
        except ValueError:
            email = ""
        if email:
            values.add(("email", email))
        for kind, field in (
            ("chat_user_id", "chat_user_id"),
            ("user_id", "user_id"),
        ):
            value = str(payload.get(field) or "").strip()
            if value:
                values.add((kind, value))
        return values

    @staticmethod
    def _label_claim_value(payload: dict[str, Any]) -> str:
        return unicodedata.normalize(
            "NFKC", str(payload.get("name") or "")
        ).strip().casefold()

    @staticmethod
    def _payload(
        document: Any,
        *,
        preserve_document_id: bool = False,
    ) -> dict[str, Any]:
        payload = dict(document.to_dict() or {})
        document_id = str(getattr(document, "id", "") or "").strip()
        if preserve_document_id and document_id:
            payload[_DOCUMENT_ID_FIELD] = document_id
        return payload

    def list_users(self, *, include_inactive: bool = True, include_deleted: bool = False) -> list[dict[str, Any]]:
        query = self._user_collection()
        if not include_inactive:
            query = query.where(filter=FieldFilter("is_active", "==", True))
        users = [
            self._payload(document, preserve_document_id=True)
            for document in query.stream()
        ]
        # Legacy documents omit is_deleted; a Firestore equality filter would
        # accidentally hide all of them, so apply this additive field in memory.
        if not include_deleted:
            users = [user for user in users if user.get("is_deleted") is not True]
        return sorted(users, key=lambda item: (str(item.get("area") or ""), str(item.get("name") or "")))

    def _replay_requests(self):
        return self._client.collection("monitor_person_replay_requests")

    @staticmethod
    def _public_replay(item):
        return {key: item[key] for key in ("requestId", "rosterId", "source", "startDate", "endDate",
                "startAt", "endAt", "state", "createdAt", "progress")}

    def enqueue_history_replay(self, roster_id, payload, actor):
        from app.jobs.person_replay import generation_for, instant
        from app.domain.roster_records import read_canonical_roster

        now = datetime.now(timezone.utc)
        tz = ZoneInfo("Asia/Tokyo")
        if payload.startDate > payload.endDate or payload.endDate > now.astimezone(tz).date():
            raise ValueError("日本時間で開始日から本日までの期間を指定してください。")
        first = datetime.combine(payload.startDate, time.min, tz).astimezone(timezone.utc)
        last = min(now, datetime.combine(payload.endDate + timedelta(days=1), time.min, tz).astimezone(timezone.utc))

        source, request_id = payload.source, str(payload.requestId)
        who = self._user_collection().document(roster_id)
        requests = self._replay_requests()
        ref = requests.document(request_id)
        start_date, end_date = payload.startDate.isoformat(), payload.endDate.isoformat()
        prefix = hashlib.sha256(roster_id.encode()).hexdigest()
        slot = requests.document(f"range_{prefix}_{source}_{start_date}_{end_date}")

        @firestore.transactional
        def enqueue(tx):
            existing = ref.get(transaction=tx).to_dict() or {}
            if existing:
                if (existing["rosterId"], existing["source"], existing["startDate"], existing["endDate"], existing["actor"]) != (
                        roster_id, source, start_date, end_date, actor):
                    raise ManagementError("update_conflict", "操作番号は他の再集計依頼に使われています。")
                return existing
            if source == "news":
                if self._settings.news_usage_configuration_status != "enabled":
                    raise ValueError("News の計測元が接続されていません。")
                source_start = instant(self._settings.monitor_news_usage_start_at)
            else:
                source_start = instant(self._settings.monitor_analytics_start_at)
            if source_start is None:
                raise ValueError("計測開始時刻が設定されていません。")
            if payload.startDate < source_start.astimezone(tz).date():
                raise ValueError(f"記録開始日（{source_start.astimezone(tz).date()}）以降を指定してください。")
            effective_start = max(first, source_start)
            if effective_start >= last:
                raise ValueError("指定した期間には計測対象の時刻がありません。")
            user_doc = who.get(transaction=tx)
            if not user_doc.exists:
                raise KeyError("ユーザーが見つかりません。")
            user = self._payload(user_doc, preserve_document_id=True)
            record = read_canonical_roster(user)
            generation = generation_for(user)
            if not generation or user.get("is_deleted") or user.get("identity_review") or not record.identity_eligible:
                raise ManagementError("verified_identity_conflict", "名簿と本人確認情報を確認してください。")
            if source == "chat" and not (user.get("user_id") and user.get("chat_user_id")):
                raise ManagementError("verified_identity_conflict", "問答の依頼には確認済みの会話連携が必要です。")
            if source == "news" and not record.evaluation.membership.user_map_enabled:
                raise ValueError("このユーザーは News 集計の対象外です。")
            previous_id = (slot.get(transaction=tx).to_dict() or {}).get("requestId")
            previous = requests.document(previous_id).get(transaction=tx).to_dict() if previous_id else None
            if previous and previous.get("pendingSource") == source and previous.get("generation") == generation:
                raise ManagementError("update_conflict", "同じ期間の再集計を受付済みです。依頼一覧を更新してください。")
            # A single-field prefix range retrieves this employee's recent requests without a composite index.
            item = {"rosterId": roster_id, "source": source, "requestId": request_id, "actor": actor,
                    "generation": generation, "state": "pending", "pendingSource": source,
                    "startDate": start_date, "endDate": end_date,
                    "startAt": effective_start.isoformat(), "endAt": last.isoformat(),
                    "createdAt": now.isoformat(), "historyKey": f"{prefix}/{now.isoformat()}/{request_id}",
                    "revision": 0, "progress": {}}
            tx.set(ref, item)
            tx.set(slot, {"requestId": request_id})
            return item
        return self._public_replay(enqueue(self._client.transaction()))

    def history_replays(self, roster_id, *, before=None, limit=50):
        prefix = hashlib.sha256(roster_id.encode()).hexdigest() + "/"
        until = prefix + "~"
        if before:
            cursor = self._replay_requests().document(str(before)).get().to_dict() or {}
            if cursor.get("rosterId") != roster_id:
                raise ValueError("指定されたユーザーの依頼履歴を再読込してください。")
            until = cursor["historyKey"]
        query = (self._replay_requests().where(filter=FieldFilter("historyKey", ">=", prefix))
                 .where(filter=FieldFilter("historyKey", "<", until))
                 .order_by("historyKey", direction=firestore.Query.DESCENDING).limit(limit))
        return [self._public_replay(row.to_dict()) for row in query.stream()]

    def pending_replay_requests(self, source):
        query = self._replay_requests().where(filter=FieldFilter("pendingSource", "==", source))
        return [row.to_dict() for row in query.stream()]

    def replay_dispatches(self, source):
        query = self._replay_requests().where(filter=FieldFilter("dispatchSource", "==", source))
        rows = {}
        for item in query.stream():
            data = item.to_dict() or {}
            if isinstance(data.get("rosterId"), str):
                rows[data["rosterId"]] = data
        return rows

    def mark_replay_dispatch(self, source, target):
        rid = target.key["roster_id"]
        # A bounded, independent marker per person/source. A full or unwritable
        # roster document can lose its checkpoint without monopolizing the queue.
        key = hashlib.sha256(f"{source}:{rid}".encode()).hexdigest()
        self._replay_requests().document("dispatch_" + key).set({
            "dispatchSource": source, "rosterId": rid, "generation": target.generation,
            "attemptedAt": datetime.now(timezone.utc)})

    def replay_request_current(self, request_id, revision):
        row = self._replay_requests().document(request_id).get().to_dict() or {}
        return row.get("state") == "pending" and row.get("revision") == revision

    def acknowledge_requested_replay(self, target, source, receipt):
        from app.jobs.person_replay import generation_for

        who = self._user_collection().document(target.key["roster_id"])
        ref = self._replay_requests().document(target.request_id)

        @firestore.transactional
        def commit(tx):
            stored = ref.get(transaction=tx).to_dict() or {}
            if (stored.get("pendingSource"), stored.get("revision"), stored.get("rosterId"), stored.get("generation")) != (
                    source, target.request_revision, target.key["roster_id"], target.generation):
                return False
            user = who.get(transaction=tx).to_dict() or {}
            final = receipt
            if not user or user.get("is_deleted") or user.get("identity_review") or generation_for(user) != target.generation:
                final = {"state": "superseded", "reason": "identity_changed"}
            tx.update(ref, {"state": final["state"], "revision": target.request_revision + 1,
                            "progress": final, "pendingSource": source if final["state"] == "pending" else None})
            return True
        return commit(self._client.transaction())

    def acknowledge_replay(self, roster_id, source, generation, previous_through, receipt, *, expected_run_id=...):
        """CAS against both the identity revision and the per-source cursor after BQ commit."""
        from app.jobs.person_replay import generation_for, replay_results

        ref = self._user_collection().document(roster_id)

        @firestore.transactional
        def commit(tx):
            snapshot = ref.get(transaction=tx)
            user = snapshot.to_dict() or {}
            if (not snapshot.exists or user.get("is_deleted") or user.get("identity_review")
                    or generation_for(user) != generation):
                return False
            results = dict(replay_results(user))
            prior = results.get(source) if isinstance(results.get(source), dict) else {}
            current_through = prior.get("through") if prior.get("generation") == generation else None
            current_run = prior.get("runId") if prior.get("generation") == generation else None
            if current_through != previous_through or (expected_run_id is not ... and current_run != expected_run_id):
                return False
            results[source] = receipt
            patch = {"identity_replay_result": results}
            if all(isinstance(results.get(key), dict) and results[key].get("generation") == generation
                   and results[key].get("state") in ("completed", "partial", "disabled", "outside_scope")
                   for key in ("chat", "news")):
                patch["identity_replay_pending"] = None
            tx.update(ref, patch)
            return True

        return commit(self._client.transaction())

    def get_user(self, roster_id: str) -> dict[str, Any] | None:
        document = self._user_collection().document(str(roster_id)).get()
        return (
            self._payload(document, preserve_document_id=True)
            if document.exists
            else None
        )

    def find_user_by_email(self, email: str) -> dict[str, Any] | None:
        normalized = normalize_roster_email(email)
        matches = []
        for user in self.list_users(include_inactive=True, include_deleted=True):
            try:
                candidate = normalize_roster_email(user.get("email"))
            except ValueError:
                continue
            if candidate == normalized and not user.get("merged_into"):
                matches.append(user)
        if len(matches) > 1:
            raise ManagementError("duplicate_email", "email identity is ambiguous")
        return matches[0] if matches else None

    def _stage_access(self, tx, before, after, change):
        desired = transitions(before, after, change["action"])
        if not desired:
            return None
        owner = change.get("target_id") or after.get("roster_id")
        current = {before.get("email"), after.get("email")}
        # Older hourly jobs recorded verified renames and reserved both email
        # claims, but did not record which address the administrator last managed.
        # Recover those addresses only when this exact roster still owns them.
        historical = set()
        managed = before.get("iap_managed_email")
        if managed and managed not in current:
            historical.add(managed)
        elif not managed and before.get("user_id"):
            history = before.get("identity_email_history")
            for entry in history if isinstance(history, list) else []:
                if isinstance(entry, dict) and entry.get("subject") == before["user_id"]:
                    try:
                        address = normalize_roster_email(entry.get("email"))
                    except ValueError:
                        continue
                    if address not in current:
                        historical.add(address)
        for address in sorted(historical):
            ref = self._claim_collection().document(self._claim_document_id("email", address))
            claim = ref.get(transaction=tx).to_dict() or {}
            # An explicit prior managed address predates claims on some rows.
            # Refuse any conflicting current owner, including a newer IAP receipt.
            if claim.get("target_id") == owner or (address == managed and not claim):
                desired[address] = False
            else:
                desired.pop(address, None)
        return self.iap_queue.stage(tx, before, after, change, desired=desired)

    def confirm_registered_access(self, roster_id, email, change, *, request_active):
        ref = self._user_collection().document(roster_id)

        @firestore.transactional
        def commit(tx):
            row = ref.get(transaction=tx).to_dict()
            if (not row or row.get("merged_into") or normalize_roster_email(row.get("email")) != email):
                raise ManagementError("update_conflict", "対象の名簿が変更されました。再読込してください。")
            result = {**row, _DOCUMENT_ID_FIELD: roster_id, "registrationOutcome": "already_registered"}
            if row.get("is_deleted") or row.get("is_active") is not True:
                result["registrationOutcome"] = "already_archived" if row.get("is_deleted") else "already_inactive"
                return result
            if not request_active:
                return result
            op_id = row.get("iap_operation")
            prior = self.iap_queue.ops.document(op_id).get(transaction=tx).to_dict() if op_id else {}
            if (prior and prior.get("state") in {"pending", "running"}
                    and (not change.get("warm_iap_outbox") or prior.get("warmOutbox") is True)
                    and any(a["grant"] and a["email"] == email for a in prior["actions"])):
                return {**result, "iapSync": public_iap(prior, op_id)}
            receipt = self._stage_access(tx, row, row, change)
            tx.update(ref, {"iap_operation": receipt["id"], "iap_managed_email": email})
            tx.set(self._client.collection(self._changes).document(change["change_id"]), change)
            return {**result, "iapSync": receipt}
        return commit(self._client.transaction())

    def put_user(self, user: dict[str, Any]) -> dict[str, Any]:
        return self._put_user_transaction(user, change=None)

    def _put_user_transaction(
        self,
        user: dict[str, Any],
        *,
        change: dict[str, Any] | None,
        expected_updated_at: str = "",
    ) -> dict[str, Any]:
        roster_id = str(user.get("roster_id") or "").strip()
        if not roster_id:
            raise ValueError("roster_id is required")
        payload = {
            key: value
            for key, value in dict(user).items()
            if key in _USER_DOCUMENT_FIELDS
        }
        user_ref = self._user_collection().document(roster_id)
        change_id = str((change or {}).get("change_id") or "").strip()
        action = str((change or {}).get("action") or "").strip()
        if change is not None and not change_id:
            raise ValueError("change_id is required")

        @firestore.transactional
        def commit(transaction: Any) -> dict[str, Any]:
            current = user_ref.get(transaction=transaction)
            current_payload = dict(current.to_dict() or {}) if current.exists else {}
            if current_payload.get("is_deleted") is True:
                raise ManagementError("user_deleted", "deleted user cannot be overwritten")
            if action == "create" and current.exists:
                raise ManagementError("duplicate_email", "user already exists")
            if action == "update" and not current.exists:
                raise ValueError("user not found")
            if action == "update" and revision_text(current_payload.get("updated_at")) != str(
                expected_updated_at or ""
            ).strip():
                raise ManagementError("update_conflict", "user update conflict")

            effective_payload = dict(payload)
            for field in _IDENTITY_FIELDS[3:]:
                if field in current_payload:
                    effective_payload[field] = current_payload[field]
            if action == "update":
                current_email = normalize_roster_email(current_payload.get("email"))
                requested_email = normalize_roster_email(effective_payload.get("email"))
                identity_is_bound = any(
                    str(current_payload.get(field) or "").strip()
                    for field in ("chat_user_id", "user_id")
                )
                if identity_is_bound and requested_email != current_email:
                    raise ManagementError("bound_email", "bound email cannot be changed")
                # Identity binding has one writer.  An admin payload may have
                # been assembled before a concurrent bind, so never copy its
                # stale identity fields back over the transactional snapshot.
                for field in _IDENTITY_FIELDS:
                    if field in current_payload:
                        effective_payload[field] = current_payload[field]
                    else:
                        effective_payload.pop(field, None)

            new_email = normalize_roster_email(effective_payload.get("email"))
            try:
                previous_email = normalize_roster_email(current_payload.get("email"))
            except ValueError:
                previous_email = ""
            if (not current.exists or new_email != previous_email
                    or (current_payload.get("is_active") != effective_payload.get("is_active"))
                    or any(current_payload.get(key) != effective_payload.get(key)
                           for key in ("name", "department", "area", "area_key", "workplace", "role")
                           if action == "update")):
                effective_payload["identity_replay_pending"] = effective_payload.get("updated_at") or datetime.now(timezone.utc)
            if new_email != previous_email:
                effective_payload["identity_email_since"] = effective_payload.get("updated_at")
            elif "identity_email_since" not in current_payload:
                effective_payload["identity_email_since"] = email_attribution_since(current_payload)

            new_claim_refs = {
                (kind, value): self._claim_collection().document(
                    self._claim_document_id(kind, value)
                )
                for kind, value in self._user_claim_values(effective_payload)
            }
            old_claim_refs = {
                (kind, value): self._claim_collection().document(
                    self._claim_document_id(kind, value)
                )
                for kind, value in self._user_claim_values(current_payload)
            }
            all_claim_refs = {**old_claim_refs, **new_claim_refs}
            claim_snapshots = {
                key: ref.get(transaction=transaction)
                for key, ref in all_claim_refs.items()
            }
            current_labels = current_payload.get("label_ids") or []
            requested_labels = effective_payload.get("label_ids") or []
            # An ordinary personnel edit preserves existing associations, including
            # inactive or orphaned legacy labels. Only new assignments need a lookup.
            if requested_labels != current_labels:
                for label_id in requested_labels:
                    if label_id in current_labels:
                        continue
                    label_ref = self._label_collection().document(label_id)
                    label = label_ref.get(transaction=transaction).to_dict() or {}
                    if label.get("label_id") != label_id or label.get("is_active") is not True:
                        raise ManagementError("invalid_roster_value", "unknown or inactive labels")
            for (kind, value), snapshot in claim_snapshots.items():
                if (kind, value) not in new_claim_refs:
                    continue
                claim = dict(snapshot.to_dict() or {}) if snapshot.exists else {}
                if snapshot.exists and str(claim.get("target_id") or "") != roster_id:
                    code = "duplicate_email" if kind == "email" else "duplicate_identity"
                    raise ManagementError(code, f"{kind} already exists")
            _, number_writes = self._numbers.prepare(transaction, roster_id)
            for key in ("iap_managed_email", "iap_operation"):
                if key in current_payload:
                    effective_payload[key] = current_payload[key]
            receipt = None
            if change and change.get("interactive_iap"):
                receipt = self._stage_access(transaction, current_payload, effective_payload, change)
                if receipt:
                    effective_payload.update(iap_managed_email=new_email, iap_operation=receipt["id"])
            for ref, values in number_writes:
                transaction.set(ref, values)
            for claim_key, ref in old_claim_refs.items():
                if claim_key in new_claim_refs:
                    continue
                snapshot = claim_snapshots[claim_key]
                claim = dict(snapshot.to_dict() or {}) if snapshot.exists else {}
                if snapshot.exists and str(claim.get("target_id") or "") == roster_id:
                    transaction.delete(ref)
            for (kind, _value), ref in new_claim_refs.items():
                transaction.set(
                    ref,
                    {
                        "claim_type": kind,
                        "target_id": roster_id,
                        "updated_at": effective_payload.get("updated_at"),
                    },
                )
            # A roster edit can update only the managed fields. Preserve any
            # other existing fields from this transaction's Firestore snapshot.
            stored_payload = {**current_payload, **effective_payload} if action == "update" else effective_payload
            transaction.set(user_ref, stored_payload)
            if change is not None:
                transaction.set(
                    self._client.collection(self._changes).document(change_id),
                    dict(change),
                )
            return {**effective_payload, **({"iapSync": receipt} if receipt else {})}

        return commit(self._client.transaction())

    def put_user_and_change(
        self,
        user: dict[str, Any],
        change: dict[str, Any],
        *,
        expected_updated_at: str = "",
    ) -> dict[str, Any]:
        return self._put_user_transaction(
            user,
            change=change,
            expected_updated_at=expected_updated_at,
        )

    @cached_property
    def _chat_history_reads(self):
        return PublishedReadCache(max_entries=512)

    def confirmed_activity_replays(self, people, *, chat_through, news_through):
        """Find employees whose current identity was reconciled by both published writers."""
        from app.domain.legacy_lcs import TURN_ATTRIBUTION_POLICY_VERSION
        from app.jobs.person_replay import generation_for, instant, replay_results

        roster = {person["roster_id"]: person for person in people}
        roots = production_roots(self._settings)
        profile = source_profile(roots)
        confirmed = set()
        fields = ("roster_id", "user_id", "chat_user_id", "email", "is_deleted", "identity_review",
                  "identity_replay_pending", "identity_replay_result", "identity_bound_at",
                  "identity_email_since", "created_at", "updated_at")
        references = [self._user_collection().document(key) for key in roster]
        for offset in range(0, len(references), 100):
            try:
                documents = self._client.get_all(references[offset:offset + 100], field_paths=fields)
                for document in documents:
                    if not document.exists or document.id not in roster:
                        continue
                    current = document.to_dict() or {}
                    published = roster[document.id]
                    if (current.get("roster_id") != document.id or current.get("is_deleted")
                            or current.get("identity_review") or not current.get("user_id") or not current.get("chat_user_id")
                            or (current.get("user_id") or "") != (published.get("user_id") or "")
                            or str(current.get("email") or "").strip().casefold() != published["email"].strip().casefold()):
                        continue
                    generation = instant(generation_for(current))
                    revisions = [instant(current[key]) for key in ("identity_replay_pending", "identity_bound_at",
                                 "identity_email_since") if current.get(key) is not None]
                    if generation is None or any(when is None or when > generation for when in revisions):
                        continue
                    receipts = replay_results(current)
                    if not (_published_replay(receipts.get("chat"), "chat", generation, chat_through,
                                              self._settings.monitor_analytics_start_at)
                            and _published_replay(receipts.get("news"), "news", generation, news_through.get(document.id),
                                                  self._settings.monitor_news_usage_start_at)):
                        continue
                    chat = receipts["chat"]
                    spaces = chat.get("verifiedSpaces")
                    if (chat.get("turnAttributionPolicy") == TURN_ATTRIBUTION_POLICY_VERSION
                            and chat.get("sourceProfile") == profile and isinstance(spaces, list)
                            and all(space in spaces for space in roots)):
                        confirmed.add(document.id)
            except (GoogleAPICallError, RetryError):
                # Missing proof for this batch does not erase other people's verified activity.
                continue
        return confirmed

    def _activity_conversation_headers(self, references, fields, timeout):
        """Batch direct children of the verified owners; a failed batch falls back to point reads."""
        grouped = {}
        retained = 0
        for offset in range(0, len(references), 30):
            refs = references[offset:offset + 30]
            by_owner = {ref.path: [] for ref in refs}
            bounds = [And([FieldFilter("__name__", ">", ref),
                           FieldFilter("__name__", "<", ref.collection("conversations~").document("end"))])
                      for ref in refs]
            query = self._client.collection_group("conversations").select(fields).where(filter=Or(bounds))
            try:
                for chat in query.stream(timeout=timeout):
                    owner = chat.reference.parent.parent
                    if owner and owner.path in by_owner:
                        # Very large rosters keep the existing per-owner streaming footprint.
                        if retained >= 4096:
                            return grouped
                        by_owner[owner.path].append(chat)
                        retained += 1
            except (GoogleAPICallError, RetryError):
                continue
            grouped.update(by_owner)
        return grouped

    def activity_chat_history(self, people, *, through, window, published):
        """Supplement the published days and last date from verified chat roots."""
        epoch = int(monotonic() // 300)
        verified, states, profile = self._chat_history_reads.read(("roots", epoch), self.connection_roots)
        collections = production_roots(self._settings)
        sources_ready = all(states.get(space) == "ready" for space in collections)
        period_end = min(window.end_utc, through)
        period_days = business_dates(window.start_utc, period_end)
        read_args = {"timeout": self._settings.monitor_firestore_read_timeout_seconds}

        def message_days(chat, space):
            latest = None
            dates = set()
            undated = False
            complete = True
            fields = ["role", "timestamp", "updatedAt", "space_id", "spaceId"]
            for doc in chat.reference.collection("messages").select(fields).stream(**read_args):
                payload = doc.to_dict() or {}
                role = payload.get("role")
                if role not in {"user", "assistant"} or not accepts_child(payload, space):
                    continue
                stamp = event_time(payload.get("timestamp") or payload.get("updatedAt"))
                if stamp is None:
                    undated = True
                    if role == "user":
                        complete = False
                elif stamp < through:
                    latest = max(latest, stamp) if latest else stamp
                    if role == "user" and window.start_utc <= stamp < period_end:
                        day = stamp.astimezone(TOKYO).date()
                        if day.weekday() < 5:
                            dates.add(day)
            return ChatUsage(True if latest or undated else False, latest, frozenset(dates), complete)

        fields = ["space_id", "spaceId", "updatedAt", "syncToken", "revision"]
        verified_people = []
        cold_owners = {}
        for person in people:
            rid = person["roster_id"]
            facts = published.get(rid, {})
            latest = event_time(facts.get("last_used_at"))
            missing = period_days.difference(facts.get("business_usage_dates") or ())
            email = person["email"].strip().casefold()
            subject = person.get("user_id")
            candidates = [r for r in verified if (subject and r.subject == subject) or r.email == email]
            if (len({r.space for r in candidates}) != len(candidates)
                    or any(not subject or r.subject != subject or r.email != email for r in candidates)):
                candidates = None
            key = ("person", epoch, through, profile, rid, subject, email, latest,
                   window.start_utc, period_end, tuple(sorted(missing)))
            verified_people.append((rid, key, candidates, latest, missing))
            if candidates and not self._chat_history_reads.contains(key):
                for root in candidates:
                    ref = self._client.collection(collections[root.space]).document(root.key)
                    cold_owners[ref.path] = ref
        headers = (self._activity_conversation_headers(list(cold_owners.values()), fields, read_args["timeout"])
                   if len(cold_owners) > 4 else {})

        def read(candidates, known_latest, missing_days):
            if candidates is None:
                return ChatUsage()
            dates = set()
            latest = known_latest
            used = latest is not None
            complete = sources_ready
            for root in candidates:
                uid = self._client.collection(collections[root.space]).document(root.key)
                try:
                    # A message upsert also writes its parent, even when the writer
                    # does not advance the business updatedAt field. Its Firestore
                    # version is therefore the conservative bound for live writes.
                    # An imported older message may precede the parent's createdAt.
                    chats = headers.get(uid.path)
                    if chats is None:
                        chats = uid.collection("conversations").select(fields).stream(**read_args)
                    candidates_by_date = []
                    for chat in chats:
                        payload = chat.to_dict() or {}
                        if not matches_chat_source(payload, root.space):
                            continue
                        revision = chat.update_time
                        if isinstance(revision, Timestamp):
                            revision = DatetimeWithNanoseconds.from_timestamp_pb(revision)
                        business_updated = event_time(payload.get("updatedAt"))
                        upper = (max(business_updated, revision) if revision and business_updated
                                 and payload.get("syncToken") and payload.get("revision") else None)
                        candidates_by_date.append((upper, revision, chat))
                    candidates_by_date.sort(key=lambda row: row[0] or datetime.min.replace(tzinfo=timezone.utc),
                                            reverse=True)
                    for upper, revision, chat in candidates_by_date:
                        if upper and latest and upper <= latest:
                            remaining = missing_days - dates
                            if not any(day <= upper.astimezone(TOKYO).date() for day in remaining):
                                continue
                        # Incomplete legacy metadata always takes the header path.
                        # Keep a strict upper endpoint to distinguish an exactly
                        # excluded midnight from the first instant after it.
                        cutoff = through if upper is None or upper >= through else None
                        end_key = min(period_end, upper + timedelta(microseconds=1)) if upper else period_end
                        key = ("chat-days", root.space, chat.reference.path, revision, cutoff,
                               window.start_utc, end_key, None if upper else epoch)
                        result = self._chat_history_reads.read(key, lambda: message_days(chat, root.space))
                        used = used or result.used is True
                        if result.latest is not None:
                            latest = max(latest, result.latest) if latest else result.latest
                        dates.update(result.days)
                        complete = complete and result.complete
                except (GoogleAPICallError, RetryError):
                    complete = False
            return ChatUsage(True if used else (False if complete else None), latest, frozenset(dates), complete)

        def cached_read(entry):
            rid, key, candidates, latest, missing = entry
            return rid, self._chat_history_reads.read(key, lambda: read(candidates, latest, missing))

        with ThreadPoolExecutor(max_workers=4) as pool:
            return dict(pool.map(cached_read, verified_people))

    def connection_roots(self):
        """Read the production root identity index without message bodies."""
        from google.api_core.exceptions import GoogleAPICallError

        verified, states = [], {"lcs": "source_pending", "misw": "source_pending"}
        collections = production_roots(confirmed_source_settings(self._settings, self._client))
        for space, collection in collections.items():
            try:
                rows = self._client.collection(collection).select(["identityVerified", "subject", "userEmail"]).stream()
                found = [root for row in rows if (root := read_verified_root(space, row.id, row.to_dict() or {}))]
            except (GoogleAPICallError, RetryError):
                continue
            if any(root.email and root.subject and "@" not in root.subject for root in found):
                states[space] = "ready"
            verified.extend(found)
        return verified, states, source_profile(collections)

    def _verified_chat_roots(self, transaction):
        # Only first bindings or address changes need this transactional scan.
        # Legacy userEmail values are mixed-case and have no normalized index.
        roots = []
        for space, collection in production_roots(confirmed_source_settings(self._settings, self._client)).items():
            for row in self._client.collection(collection).stream(transaction=transaction):
                root = read_verified_root(space, row.id, row.to_dict() or {})
                if root:
                    roots.append(root)
        return roots

    def bind_user_identity(
        self,
        roster_id: str,
        *,
        chat_user_id: str,
        user_id: str,
        bound_at: Any,
        change: dict[str, Any],
        expected_email: str = "",
    ) -> dict[str, Any]:
        """Atomically patch identity fields without replacing roster fields."""

        resolved_roster_id = str(roster_id or "").strip()
        resolved_chat_user_id = str(chat_user_id or "").strip()
        resolved_user_id = str(user_id or "").strip()
        change_id = str(change.get("change_id") or "").strip()
        if not all((resolved_roster_id, resolved_chat_user_id, resolved_user_id, change_id)):
            raise ValueError("roster identity and change_id are required")
        user_ref = self._user_collection().document(resolved_roster_id)
        identity_claims = {
            ("chat_user_id", resolved_chat_user_id): self._claim_collection().document(
                self._claim_document_id("chat_user_id", resolved_chat_user_id)
            ),
            ("user_id", resolved_user_id): self._claim_collection().document(
                self._claim_document_id("user_id", resolved_user_id)
            ),
        }

        if expected_email:
            identity_claims["email", expected_email] = self._claim_collection().document(
                self._claim_document_id("email", expected_email))

        @firestore.transactional
        def commit(transaction: Any) -> dict[str, Any]:
            current = user_ref.get(transaction=transaction)
            if not current.exists:
                raise ManagementError("user_deleted", "user no longer exists")
            current_payload = dict(current.to_dict() or {})
            if expected_email and normalize_roster_email(current_payload.get("email")) != expected_email:
                raise ManagementError("update_conflict", "email changed before binding")
            if current_payload.get("is_deleted") is True:
                raise ManagementError("user_deleted", "deleted user cannot be bound")
            current_chat_user_id = str(current_payload.get("chat_user_id") or "").strip()
            current_user_id = str(current_payload.get("user_id") or "").strip()
            if current_chat_user_id and current_chat_user_id != resolved_chat_user_id:
                raise ManagementError("duplicate_identity", "chat identity cannot be rebound")
            if current_user_id and current_user_id != resolved_user_id:
                raise ManagementError("duplicate_identity", "user identity cannot be rebound")
            if expected_email:
                verified = self._verified_chat_roots(transaction)
                decision = reconcile_identities({resolved_roster_id: {**current_payload, "email": expected_email}},
                                                verified).get(resolved_roster_id)
                if (not decision or decision.review or decision.subject != resolved_user_id or
                        decision.root != resolved_chat_user_id or decision.email != expected_email):
                    raise ManagementError("verified_identity_conflict", "本番の本人確認情報が変わりました。")
            snapshots = {
                key: ref.get(transaction=transaction)
                for key, ref in identity_claims.items()
            }
            legacy_identity_snapshots = {
                (kind, value): transaction.get(
                    self._user_collection()
                    .where(filter=FieldFilter(kind, "==", value))
                    .limit(2)
                )
                for kind, value in identity_claims
            }
            for (kind, _value), snapshot in snapshots.items():
                claim = dict(snapshot.to_dict() or {}) if snapshot.exists else {}
                if snapshot.exists and str(claim.get("target_id") or "") != resolved_roster_id:
                    raise ManagementError("duplicate_identity", f"{kind} already exists")
            for (kind, _value), matches in legacy_identity_snapshots.items():
                for match in matches:
                    payload = dict(match.to_dict() or {})
                    matched_roster_id = str(
                        payload.get("roster_id") or getattr(match, "id", "")
                    ).strip()
                    if payload.get("is_deleted") and payload.get("merged_into") == resolved_roster_id:
                        continue
                    if matched_roster_id != resolved_roster_id:
                        raise ManagementError(
                            "duplicate_identity", f"{kind} already exists"
                        )
            patch = {
                "chat_user_id": resolved_chat_user_id,
                "user_id": resolved_user_id,
                "identity_bound_at": bound_at,
                "identity_email_since": email_attribution_since(current_payload) or bound_at,
                "identity_replay_pending": bound_at,
                "updated_at": bound_at,
                "updated_by": str(change.get("updated_by") or current_payload.get("updated_by") or ""),
            }
            transaction.update(user_ref, patch)
            for (kind, _value), ref in identity_claims.items():
                transaction.set(
                    ref,
                    {
                        "claim_type": kind,
                        "target_id": resolved_roster_id,
                        "updated_at": bound_at,
                    },
                )
            transaction.set(
                self._client.collection(self._changes).document(change_id),
                dict(change),
            )
            return {**current_payload, **patch}

        return commit(self._client.transaction())

    def set_identity_review(self, roster_id, review, *, expected_review=None):
        ref = self._user_collection().document(roster_id)

        @firestore.transactional
        def commit(tx):
            snapshot = ref.get(transaction=tx)
            user = snapshot.to_dict() or {}
            if not snapshot.exists or user.get("is_deleted"):
                return
            prior = user.get("identity_review")
            prior = prior if isinstance(prior, dict) else {}
            now = datetime.now(timezone.utc)
            if review:
                if all(prior.get(key) == value for key, value in review.items()):
                    return
                patch = {"identity_review": {**review, "detected_at": prior.get("detected_at") or now}}
            elif user.get("identity_review") and user.get("identity_review") == expected_review:
                patch = {"identity_review": None,
                         "identity_replay_pending": now}
            else:
                return
            tx.update(ref, {**patch, "updated_at": now, "updated_by": "monitor-refresh@system.local"})

        commit(self._client.transaction())

    def adopt_verified_email(self, roster_id, email, *, expected_revision, change,
                             duplicate_id="", duplicate_revision=""):
        """Check production evidence again inside the same transaction as the claim transfer."""
        users_ref = self._user_collection()
        now = change["updated_at"]

        @firestore.transactional
        def commit(tx):
            # Renames are rare. Old rows predate normalized email claims; a
            # complete roster read also catches archived and mixed-case owners.
            users = {}
            for row in users_ref.stream(transaction=tx):
                data = dict(row.to_dict() or {})
                try:
                    data["email"] = normalize_roster_email(data.get("email"))
                except ValueError:
                    data["email"] = ""
                users[row.id] = data
            current = users.get(roster_id, {})
            if (not current or current.get("is_deleted") or
                    revision_text(current.get("updated_at")) != expected_revision):
                raise ManagementError("update_conflict", "名簿が更新されています。再読込してください。")
            subject = current.get("user_id")
            original = current.get("chat_user_id")
            old_email = current["email"]
            if not subject or not original or email == old_email:
                raise ManagementError("verified_identity_conflict", "既存の本人確認情報が一致しません。")
            roots = self._verified_chat_roots(tx)
            decision = reconcile_identities({rid: row for rid, row in users.items()
                                            if not row.get("is_deleted")}, roots).get(roster_id)
            duplicate = users.get(duplicate_id) or {}
            if duplicate_id:
                expected = {"code": "new_email_already_registered", "verified_email": email,
                            "related_roster_ids": [duplicate_id]}
                if (not decision or decision.review != expected or
                        any((current.get("identity_review") or {}).get(k) != v for k, v in expected.items()) or
                        duplicate.get("is_deleted") or duplicate.get("user_id") or duplicate.get("chat_user_id") or
                        duplicate.get("email") != email or revision_text(duplicate.get("updated_at")) != duplicate_revision):
                    raise ManagementError("update_conflict", "統合候補または本人確認情報が変わりました。再読込してください。")
            elif not decision or decision.review or decision.subject != subject or decision.email != email:
                raise ManagementError("verified_identity_conflict", "本番の確認済み情報が変わりました。")
            # Claims outlive archived users. Only this explicitly confirmed,
            # never-bound duplicate may relinquish its current email claim.
            for rid, row in users.items():
                if rid in (roster_id, duplicate_id) or row.get("merged_into") == roster_id:
                    continue
                if row["email"] == email or email in history_emails(row)[0]:
                    raise ManagementError("duplicate_email", "別の名簿にこのメールの利用記録があります。")
            refs = {address: self._claim_collection().document(self._claim_document_id("email", address))
                    for address in (old_email, email)}
            for address, ref in refs.items():
                claim = ref.get(transaction=tx)
                allowed = {roster_id}
                if address == email and duplicate_id:
                    allowed.add(duplicate_id)
                if claim.exists and (claim.to_dict() or {}).get("target_id") not in allowed:
                    raise ManagementError("duplicate_email", "メールが別のユーザーに予約されています。")
            history = list(current.get("identity_email_history") or [])
            history.append({"email": old_email, "subject": subject, "observed_from": current.get("identity_email_since")
                            or current.get("identity_bound_at"), "change_observed_at": now})
            patch = {"email": email, "identity_email_since": now, "identity_email_history": history,
                     "identity_review": None, "identity_replay_pending": now,
                     "updated_at": now, "updated_by": change["updated_by"]}
            # A refresh may adopt a verified email for analytics. Only the admin
            # workflow changes access; keep the last managed address otherwise.
            receipt = None
            if change.get("interactive_iap"):
                receipt = self._stage_access(tx, current, {**current, **patch}, change)
                if receipt:
                    patch.update(iap_managed_email=email, iap_operation=receipt["id"])
            if duplicate_id:
                tx.update(users_ref.document(duplicate_id), {"is_active": False, "is_deleted": True, "merged_into": roster_id,
                    "deleted_by": change["updated_by"], "deleted_at": now, "updated_at": now, "updated_by": change["updated_by"],
                    "identity_review": None})
            tx.update(users_ref.document(roster_id), patch)
            for address, ref in refs.items():
                tx.set(ref, {"claim_type": "email", "target_id": roster_id, "updated_at": now})
            tx.set(self._client.collection(self._changes).document(change["change_id"]), {
                **change, "changed_fields": ["email", "identity_replay_pending"],
                "before": {"email": old_email}, "after": {"email": email, "merged_roster_id": duplicate_id,
                "verified_roots": [{"space": r.space, "root": r.key} for r in roots if r.subject == subject]}})
            return {**current, **patch, **({"iapSync": receipt} if receipt else {})}

        return commit(self._client.transaction())

    def archive_user_and_change(
        self,
        roster_id: str,
        change: dict[str, Any],
        *,
        expected_updated_at: str,
    ) -> dict[str, Any]:
        """CAS archive and audit atomically, retaining every identity claim."""

        resolved_id = str(roster_id or "").strip()
        change_id = str(change.get("change_id") or "").strip()
        if not resolved_id or not change_id or change.get("action") != "delete":
            raise ValueError("roster id and delete audit are required")
        user_ref = self._user_collection().document(resolved_id)

        @firestore.transactional
        def commit(transaction: Any) -> dict[str, Any]:
            current = user_ref.get(transaction=transaction)
            if not current.exists:
                raise KeyError("user not found")
            current_payload = dict(current.to_dict() or {})
            if current_payload.get("is_deleted") is True:
                raise ManagementError("user_deleted", "user is already deleted")
            if revision_text(current_payload.get("updated_at")) != str(expected_updated_at or "").strip():
                raise ManagementError("update_conflict", "user delete conflict")
            patch = {
                "is_deleted": True,
                "is_active": False,
                "deleted_at": change["updated_at"],
                "deleted_by": change["updated_by"],
                "updated_at": change["updated_at"],
                "updated_by": change["updated_by"],
            }
            receipt = None
            if change.get("interactive_iap"):
                receipt = self._stage_access(transaction, current_payload, {**current_payload, **patch}, change)
                if receipt:
                    patch["iap_operation"] = receipt["id"]
            # Do not replace the document or touch label/identity claim rows.
            # A malformed legacy profile must still be safe to archive.
            transaction.update(user_ref, patch)
            transaction.set(
                self._client.collection(self._changes).document(change_id),
                dict(change),
            )
            return {**current_payload, **patch, _DOCUMENT_ID_FIELD: resolved_id, **({"iapSync": receipt} if receipt else {})}

        return commit(self._client.transaction())

    def list_labels(self, *, include_inactive: bool = True) -> list[dict[str, Any]]:
        query = self._label_collection()
        if not include_inactive:
            query = query.where(filter=FieldFilter("is_active", "==", True))
        labels = [
            self._payload(document, preserve_document_id=True)
            for document in query.stream()
        ]
        for label in labels:
            label["usage_count"] = self.label_usage_count(str(label.get("label_id") or ""))
        return sorted(labels, key=lambda item: str(item.get("name") or ""))

    def get_label(self, label_id: str) -> dict[str, Any] | None:
        document = self._label_collection().document(str(label_id)).get()
        return (
            self._payload(document, preserve_document_id=True)
            if document.exists
            else None
        )

    def put_label(self, label: dict[str, Any]) -> dict[str, Any]:
        return self._put_label_transaction(label, change=None)

    def _put_label_transaction(
        self,
        label: dict[str, Any],
        *,
        change: dict[str, Any] | None,
        expected_updated_at: str = "",
    ) -> dict[str, Any]:
        label_id = str(label.get("label_id") or "").strip()
        if not label_id:
            raise ValueError("label_id is required")
        payload = {
            key: value
            for key, value in dict(label).items()
            if key in _LABEL_DOCUMENT_FIELDS
        }
        name_claim = self._label_claim_value(payload)
        if not name_claim:
            raise ValueError("label name is required")
        label_ref = self._label_collection().document(label_id)
        new_claim_ref = self._claim_collection().document(
            self._claim_document_id("label_name", name_claim)
        )
        change_id = str((change or {}).get("change_id") or "").strip()
        action = str((change or {}).get("action") or "").strip()
        if change is not None and not change_id:
            raise ValueError("change_id is required")

        @firestore.transactional
        def commit(transaction: Any) -> None:
            current = label_ref.get(transaction=transaction)
            new_claim = new_claim_ref.get(transaction=transaction)
            current_payload = dict(current.to_dict() or {}) if current.exists else {}
            old_name_claim = self._label_claim_value(current_payload)
            old_claim_ref = (
                self._claim_collection().document(
                    self._claim_document_id("label_name", old_name_claim)
                )
                if old_name_claim and old_name_claim != name_claim
                else None
            )
            old_claim = (
                old_claim_ref.get(transaction=transaction)
                if old_claim_ref is not None
                else None
            )
            if action == "create" and current.exists:
                raise ValueError("label already exists")
            if action == "update" and not current.exists:
                raise ValueError("label not found")
            if action == "update" and revision_text(current_payload.get("updated_at")) != str(
                expected_updated_at or ""
            ).strip():
                raise ManagementError("update_conflict", "label update conflict")
            if new_claim.exists and str((new_claim.to_dict() or {}).get("target_id") or "") != label_id:
                raise ManagementError("duplicate_label", "label name already exists")
            if old_claim_ref is not None and old_claim is not None and old_claim.exists:
                if str((old_claim.to_dict() or {}).get("target_id") or "") == label_id:
                    transaction.delete(old_claim_ref)
            transaction.set(
                new_claim_ref,
                {
                    "claim_type": "label_name",
                    "target_id": label_id,
                    "updated_at": payload.get("updated_at"),
                },
            )
            transaction.set(label_ref, payload)
            if change is not None:
                transaction.set(
                    self._client.collection(self._changes).document(change_id),
                    dict(change),
                )

        commit(self._client.transaction())
        return payload

    def put_label_and_change(
        self,
        label: dict[str, Any],
        change: dict[str, Any],
        *,
        expected_updated_at: str = "",
    ) -> dict[str, Any]:
        return self._put_label_transaction(
            label,
            change=change,
            expected_updated_at=expected_updated_at,
        )

    def delete_label(self, label_id: str) -> None:
        self._label_collection().document(str(label_id)).delete()

    def delete_label_and_change(
        self,
        label_id: str,
        change: dict[str, Any],
        *,
        expected_updated_at: str,
    ) -> None:
        resolved_label_id = str(label_id or "").strip()
        change_id = str(change.get("change_id") or "").strip()
        if not resolved_label_id or not change_id:
            raise ValueError("label_id and change_id are required")
        label_ref = self._label_collection().document(resolved_label_id)

        @firestore.transactional
        def commit(transaction: Any) -> None:
            current = label_ref.get(transaction=transaction)
            if not current.exists:
                raise ValueError("label not found")
            payload = dict(current.to_dict() or {})
            if revision_text(payload.get("updated_at")) != str(
                expected_updated_at or ""
            ).strip():
                raise ManagementError("update_conflict", "label delete conflict")
            name_claim = self._label_claim_value(payload)
            claim_ref = self._claim_collection().document(
                self._claim_document_id("label_name", name_claim)
            )
            claim = claim_ref.get(transaction=transaction)
            usage_query = self._user_collection().where(
                filter=FieldFilter(
                    "label_ids", "array_contains", resolved_label_id
                )
            ).limit(1)
            if any(True for _document in transaction.get(usage_query)):
                raise ManagementError("label_in_use", "label is in use")
            transaction.delete(label_ref)
            if claim.exists and str((claim.to_dict() or {}).get("target_id") or "") == resolved_label_id:
                transaction.delete(claim_ref)
            transaction.set(
                self._client.collection(self._changes).document(change_id),
                dict(change),
            )

        commit(self._client.transaction())

    def label_usage_count(self, label_id: str) -> int:
        if not str(label_id or "").strip():
            return 0
        query = self._user_collection().where(filter=FieldFilter("label_ids", "array_contains", str(label_id)))
        return sum(1 for _document in query.stream())
