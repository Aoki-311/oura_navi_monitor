from __future__ import annotations

from collections.abc import Callable
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from uuid import uuid4

from app.contracts.admin import (
    LabelCreate,
    LabelPatch,
    ManagementRole,
    UserCreate,
    UserDelete,
    UserPatch,
    normalize_email,
)
from app.domain.analysis_scopes import (
    Department,
    SCOPE_POLICY_VERSION,
    SUMMARY_ROLES,
    field_department,
    membership_for,
)
from app.domain.management_errors import ManagementError, revision_text
from app.domain.label_records import (
    normalize_label_name_claim,
    read_canonical_label_collection,
)
from app.domain.roster_records import read_canonical_roster
from app.domain.roster_values import (
    BRANCH_AREAS,
    CANONICAL_AREAS,
    branch_key,
    display_workplace,
    HEADQUARTERS_AREAS,
    HEADQUARTERS_AREA_KEY,
    HEADQUARTERS_WORKPLACE,
    UNASSIGNED_LOCATION,
)
from app.domain.user_identity import available_roster_id
from app.iap_warm_dispatch import WarmIapDispatcher
from app.repositories.iap_queue import transitions


def _next_revision_timestamp(previous: Any) -> datetime:
    now = datetime.now(timezone.utc)
    if isinstance(previous, datetime):
        prev = previous if previous.tzinfo is not None else previous.replace(tzinfo=timezone.utc)
        if now <= prev:
            return prev + timedelta(microseconds=1)
    return now


class UserDirectory(Protocol):
    def list_users(self, *, include_inactive: bool = True, include_deleted: bool = False) -> list[dict[str, Any]]: ...
    def get_user(self, roster_id: str) -> dict[str, Any] | None: ...
    def find_user_by_email(self, email: str) -> dict[str, Any] | None: ...
    def confirm_registered_access(self, roster_id, email, change, *, request_active): ...
    def put_user(self, user: dict[str, Any]) -> dict[str, Any]: ...
    def put_user_and_change(
        self,
        user: dict[str, Any],
        change: dict[str, Any],
        *,
        expected_updated_at: str = "",
    ) -> dict[str, Any]: ...
    def bind_user_identity(
        self,
        roster_id: str,
        *,
        chat_user_id: str,
        user_id: str,
        bound_at: Any,
        change: dict[str, Any],
        expected_email: str = "",
    ) -> dict[str, Any]: ...
    def adopt_verified_email(self, roster_id: str, email: str, *, expected_revision: str,
                            change: dict[str, Any], duplicate_id: str, duplicate_revision: str) -> dict[str, Any]: ...
    def archive_user_and_change(
        self, roster_id: str, change: dict[str, Any], *, expected_updated_at: str,
    ) -> dict[str, Any]: ...
    def list_labels(self, *, include_inactive: bool = True) -> list[dict[str, Any]]: ...
    def get_label(self, label_id: str) -> dict[str, Any] | None: ...
    def put_label(self, label: dict[str, Any]) -> dict[str, Any]: ...
    def put_label_and_change(
        self,
        label: dict[str, Any],
        change: dict[str, Any],
        *,
        expected_updated_at: str = "",
    ) -> dict[str, Any]: ...
    def delete_label(self, label_id: str) -> None: ...
    def delete_label_and_change(
        self,
        label_id: str,
        change: dict[str, Any],
        *,
        expected_updated_at: str,
    ) -> None: ...
    def label_usage_count(self, label_id: str) -> int: ...


def normalize_roster_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).split())


# Retired departments remain valid in historical roster and analytics records.
RETIRED_DEPARTMENTS = (Department.SALES_MARKETING_HQ,)


def department_for_assignment(value: object, current: dict[str, Any] | None = None) -> Department:
    department = Department(value)
    if department in RETIRED_DEPARTMENTS and (
        current is None or read_canonical_roster(current).value["department"] != department.value
    ):
        raise ManagementError("invalid_roster_value", "この部門は新しく選択できません。現在の部門を選んでください。")
    return department


def canonical_area(value: str) -> str:
    area = normalize_roster_text(value)
    if area not in CANONICAL_AREAS:
        raise ManagementError("invalid_roster_value", "unsupported roster area")
    return area


def area_key_for(*, area: str, workplace: str, department: object) -> str:
    normalized_area = canonical_area(area)
    normalized_workplace = normalize_roster_text(workplace)
    if UNASSIGNED_LOCATION in (normalized_area, normalized_workplace):
        if normalized_area == normalized_workplace:
            return UNASSIGNED_LOCATION
        raise ManagementError("invalid_roster_value", "エリアと勤務地は両方を指定するか、両方を未設定にしてください。")
    if normalized_area in HEADQUARTERS_AREAS:
        if field_department(department):
            raise ManagementError("unknown_branch", "現場MRの勤務地は管理対象の支店から選択してください")
        if normalized_workplace != HEADQUARTERS_WORKPLACE:
            raise ManagementError(
                "invalid_roster_value",
                "headquarters workplace must be Toranomon",
            )
        return HEADQUARTERS_AREA_KEY
    branch_area = BRANCH_AREAS.get(branch_key(normalized_workplace))
    if field_department(department) and not branch_area:
        raise ManagementError("unknown_branch", "管理対象の支店を選択してください")
    if branch_area and branch_area != normalized_area:
        raise ManagementError("invalid_roster_value", f"勤務地の業務エリアは{branch_area}です")
    return normalized_area


class UserManagementService:
    def __init__(
        self,
        *,
        directory: UserDirectory,
        audit_retention_days: int = 180,
        iap_wake: Callable[[str, int], None] | None = None,
        iap_readiness: Callable[[], None] | None = None,
    ) -> None:
        if (iap_wake is None) != (iap_readiness is None):
            raise ValueError("IAP dispatch and its readiness check must be configured together")
        self._directory = directory
        self._iap_wake = iap_wake
        self._iap_readiness = iap_readiness
        self._audit_retention_days = max(1, int(audit_retention_days))

    def _change(
        self,
        *,
        action: str,
        target_type: str,
        target_id: str,
        actor: str,
        before: dict[str, Any] | None = None,
        after: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        changed_at = datetime.now(timezone.utc)
        before = dict(before or {})
        after = dict(after or {})
        tracked_fields = (
            ("role", "department", "is_active", "is_deleted", "deleted_at", "deleted_by", "label_ids", "area", "workplace", "mr_experience", "team", "hire_year")
            if target_type == "user"
            else ("name", "color", "is_active")
        )
        before_values = {key: before.get(key) for key in tracked_fields if key in before}
        after_values = {key: after.get(key) for key in tracked_fields if key in after}
        changed_fields = [
            key
            for key in tracked_fields
            if before.get(key) != after.get(key)
            and (key in before or key in after)
        ]
        change = {
            "change_id": f"change_{uuid4().hex}",
            "action": action,
            "target_type": target_type,
            "target_id": target_id,
            "updated_at": changed_at,
            "expires_at": changed_at + timedelta(days=self._audit_retention_days),
            "updated_by": normalize_email(actor),
            "changed_fields": changed_fields,
            "before": before_values,
            "after": after_values,
        }
        if target_type == "user":
            def scope(record: dict[str, Any]) -> dict[str, bool]:
                evaluation = read_canonical_roster(record).evaluation
                return {
                    "global_scope_enabled": evaluation.membership.global_enabled,
                    "user_map_scope_enabled": evaluation.membership.user_map_enabled,
                }

            change.update(
                {
                    "scope_policy_version": SCOPE_POLICY_VERSION,
                    "scope_before": scope(before),
                    "scope_after": scope(after),
                }
            )
        if self._iap_wake and target_type == "user" and (
            action in {"identity_email_merge", "identity_email_update"}
            or (action in {"create", "update", "delete"} and transitions(before, after, action))
        ):
            self._prepare_iap_change(change)
        return change

    def _prepare_iap_change(self, change):
        self._require_iap_ready()
        change["interactive_iap"] = True
        if isinstance(self._iap_wake, WarmIapDispatcher):
            change["warm_iap_outbox"] = True

    def _require_iap_ready(self):
        try:
            self._iap_readiness()
        except RuntimeError as exc:
            raise ManagementError("iap_job_unavailable", str(exc)) from exc

    def _dispatch_access(self, stored):
        if stored.get("iapSync") and self._iap_wake:
            stored["iapSync"] = self._directory.iap_queue.dispatch(stored["iapSync"], self._iap_wake)
        return stored

    def iap_operations(self, *, open_only):
        return self._directory.iap_queue.operations(open_only=open_only) if self._iap_wake else []

    def latest_iap(self, ids):
        return self._directory.iap_queue.latest(ids) if self._iap_wake else {}

    def iap_operation(self, op, *, retry=False):
        if not self._iap_wake:
            raise KeyError("IAP の操作が見つかりません。")
        queue = self._directory.iap_queue
        if retry:
            self._require_iap_ready()
            return queue.retry(op, self._iap_wake)
        return queue.status(op)

    def _validate_labels(self, label_ids: list[str]) -> list[str]:
        unique = list(dict.fromkeys(str(value or "").strip() for value in label_ids if str(value or "").strip()))
        if not unique:
            return []
        records = read_canonical_label_collection(
            self._directory.list_labels(include_inactive=True)
        )
        if any(not record.catalog_eligible for record in records):
            raise ManagementError(
                "invalid_label_catalog",
                "label catalog must be repaired before editing relationships",
            )
        labels = {
            str(record.value.get("label_id") or ""): record.value
            for record in records
        }
        missing: list[str] = []
        for label_id in unique:
            label = labels.get(label_id)
            if label is None or label.get("is_active") is not True:
                missing.append(label_id)
        if missing:
            raise ManagementError("invalid_roster_value", "unknown or inactive labels")
        return unique

    def _editable_label_catalog(self) -> list[dict[str, Any]]:
        records = read_canonical_label_collection(
            self._directory.list_labels(include_inactive=True)
        )
        if any(not record.catalog_eligible for record in records):
            raise ManagementError(
                "invalid_label_catalog",
                "label catalog must be repaired before editing",
            )
        return [record.value for record in records]

    def _label_catalog_for_update(
        self,
        *,
        label_id: str,
        replacement: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Allow one-row repair only when the resulting full catalog is valid."""

        raw_rows = self._directory.list_labels(include_inactive=True)
        records = read_canonical_label_collection(raw_rows)
        if all(record.catalog_eligible for record in records):
            return [record.value for record in records]

        matching_indexes = [
            index
            for index, record in enumerate(records)
            if str(record.document_id or record.value.get("label_id") or "")
            == label_id
        ]
        if len(matching_indexes) != 1:
            raise ManagementError(
                "invalid_label_catalog",
                "label catalog must be repaired before editing",
            )
        candidate_rows = list(raw_rows)
        candidate_rows[matching_indexes[0]] = replacement
        candidate_records = read_canonical_label_collection(candidate_rows)
        if any(not record.catalog_eligible for record in candidate_records):
            raise ManagementError(
                "invalid_label_catalog",
                "label catalog must be repaired before editing",
            )
        return [record.value for record in candidate_records]

    @staticmethod
    def _require_scope_policy_version(expected_version: str) -> None:
        if str(expected_version or "").strip() != SCOPE_POLICY_VERSION:
            raise ManagementError(
                "scope_policy_conflict",
                "scope policy changed; reload management metadata and preview again",
            )

    def _labels_for_update(
        self,
        *,
        current_ids: list[str],
        requested_ids: list[str],
    ) -> list[str]:
        current = list(dict.fromkeys(str(value) for value in current_ids if str(value)))
        requested = list(dict.fromkeys(str(value) for value in requested_ids if str(value)))
        current_set = set(current)
        records = read_canonical_label_collection(
            self._directory.list_labels(include_inactive=True)
        )
        if any(not record.catalog_eligible for record in records):
            raise ManagementError(
                "invalid_label_catalog",
                "label catalog must be repaired before editing relationships",
            )
        labels = {
            str(record.value.get("label_id") or ""): record.value
            for record in records
        }
        preserved_inactive: list[str] = []
        for label_id in current:
            label = labels.get(label_id)
            if label is not None and label.get("is_active") is not True:
                preserved_inactive.append(label_id)
        for label_id in requested:
            label = labels.get(label_id)
            if label is None or (
                label.get("is_active") is not True
                and label_id not in current_set
            ):
                raise ManagementError("invalid_roster_value", "unknown or inactive labels")
        return list(dict.fromkeys([*requested, *preserved_inactive]))

    def list_users(self, *, include_inactive: bool = True, include_deleted: bool = False) -> list[dict[str, Any]]:
        return self._directory.list_users(include_inactive=include_inactive, include_deleted=include_deleted)

    def metadata(self) -> dict[str, Any]:
        users = self._directory.list_users(include_inactive=True)
        return {
            "areas": list(CANONICAL_AREAS),
            "branchAreas": dict(BRANCH_AREAS),
            "iapRosterSyncEnabled": self._iap_wake is not None,
            "workplaces": sorted(
                set(BRANCH_AREAS) | {HEADQUARTERS_WORKPLACE, UNASSIGNED_LOCATION} | {
                    display_workplace(normalize_roster_text(item.get("workplace", "")))
                    for item in users
                    if normalize_roster_text(item.get("workplace", ""))
                }
            ),
            "roles": [role.value for role in ManagementRole],
            "summaryRoles": list(SUMMARY_ROLES),
            "departments": [member.value for member in Department if member not in RETIRED_DEPARTMENTS],
            "retiredDepartments": [member.value for member in RETIRED_DEPARTMENTS],
            "scopeChoices": {
                role.value: {
                    department.value: {
                        "active": self.scope_preview(role=role, department=department, is_active=True),
                        "inactive": self.scope_preview(role=role, department=department, is_active=False),
                    }
                    for department in Department
                }
                for role in ManagementRole
            },
            "scopePolicyVersion": SCOPE_POLICY_VERSION,
        }

    @staticmethod
    def scope_preview(
        *,
        role: str,
        department: Department | str,
        is_active: bool,
    ) -> dict[str, Any]:
        membership = membership_for(
            role=role,
            department=department,
            is_active=is_active,
        )
        return {
            "globalScopeEnabled": membership.global_enabled,
            "userMapScopeEnabled": membership.user_map_enabled,
            "scopePolicyVersion": SCOPE_POLICY_VERSION,
        }

    def create_user(self, payload: UserCreate, *, actor: str) -> dict[str, Any]:
        self._require_scope_policy_version(payload.expected_scope_policy_version)
        email = normalize_email(payload.email)
        def existing_result(row):
            if not self._iap_wake:
                raise ManagementError("duplicate_email", "email already exists")
            roster_id = row.get("_document_id") or row["roster_id"]
            audit = self._change(action="confirm_access", target_type="user", target_id=roster_id,
                                 actor=actor, before=row, after=row)
            request_active = payload.is_active and row.get("is_active") is True and not row.get("is_deleted")
            if request_active:
                self._prepare_iap_change(audit)
            stored = self._directory.confirm_registered_access(roster_id, email, audit, request_active=request_active)
            return self._dispatch_access(stored)

        existing = self._directory.find_user_by_email(email)
        if existing is not None:
            return existing_result(existing)
        label_ids = self._validate_labels(payload.label_ids)
        department = department_for_assignment(payload.department)
        area = canonical_area(payload.area)
        workplace = display_workplace(normalize_roster_text(payload.workplace))
        now = datetime.now(timezone.utc)
        user = {
            "roster_id": available_roster_id(email, lambda key: self._directory.get_user(key) is not None),
            "user_id": "",
            "name": normalize_roster_text(payload.name),
            "email": email,
            "area": area,
            "workplace": workplace,
            "area_key": area_key_for(area=area, workplace=workplace, department=department),
            "role": ManagementRole(payload.role).value,
            "department": department.value,
            "hire_year": payload.hire_year,
            "mr_experience": (
                normalize_roster_text(payload.mr_experience) or "-"
                if field_department(department)
                else "-"
            ),
            "team": (
                normalize_roster_text(payload.team)
                if field_department(department)
                else ""
            ),
            "label_ids": label_ids,
            "chat_user_id": "",
            "is_active": bool(payload.is_active),
            "is_deleted": False,
            "created_at": now,
            "updated_at": now,
            "updated_by": normalize_email(actor),
        }
        try:
            stored = self._directory.put_user_and_change(
                user,
                self._change(
                    action="create",
                    target_type="user",
                    target_id=user["roster_id"],
                    actor=actor,
                    after=user,
                ),
            )
        except ManagementError as exc:
            if self._iap_wake and exc.code == "duplicate_email":
                existing = self._directory.find_user_by_email(email)
                if existing is not None:
                    return existing_result(existing)
            raise
        return self._dispatch_access(stored)

    def update_user(self, roster_id: str, payload: UserPatch, *, actor: str) -> dict[str, Any]:
        current = self._directory.get_user(roster_id)
        if current is None:
            raise KeyError("user not found")
        if current.get("is_deleted") is True:
            raise ManagementError("user_deleted", "deleted user cannot be edited")
        changes = payload.model_dump(exclude_unset=True, exclude_none=True)
        if "hire_year" in payload.model_fields_set:
            changes["hire_year"] = payload.hire_year
        expected_scope_policy_version = str(
            changes.pop("expected_scope_policy_version", "") or ""
        ).strip()
        self._require_scope_policy_version(expected_scope_policy_version)
        expected_updated_at = str(changes.pop("expected_updated_at", "") or "").strip()
        current_revision = revision_text(current.get("updated_at"))
        if current_revision and expected_updated_at != current_revision:
            raise ManagementError("update_conflict", "user update conflict")
        now = datetime.now(timezone.utc)
        if "email" in changes:
            email = normalize_email(str(changes["email"]))
            if email != normalize_email(str(current.get("email") or "")) and (
                str(current.get("chat_user_id") or "").strip()
                or str(current.get("user_id") or "").strip()
            ):
                raise ManagementError("bound_email", "bound email cannot be changed")
            existing = self._directory.find_user_by_email(email)
            existing_document_id = str(
                (existing or {}).get("_document_id")
                or (existing or {}).get("roster_id")
                or ""
            )
            if existing is not None and existing_document_id != roster_id:
                raise ManagementError("duplicate_email", "email already exists")
            changes["email"] = email
        for key in ("name", "area", "workplace", "role", "mr_experience", "team"):
            if key in changes:
                changes[key] = normalize_roster_text(str(changes[key]))
        if "workplace" in changes:
            changes["workplace"] = display_workplace(changes["workplace"])
        if "department" in changes:
            changes["department"] = department_for_assignment(changes["department"], current).value
        if "area" in changes:
            changes["area"] = canonical_area(str(changes["area"]))
        if "label_ids" in changes:
            changes["label_ids"] = self._labels_for_update(
                current_ids=list(current.get("label_ids") or []),
                requested_ids=list(changes["label_ids"] or []),
            )
        updated = {**current, **changes}
        try:
            updated["role"] = ManagementRole(updated.get("role")).value
        except ValueError as exc:
            raise ManagementError("invalid_roster_role", "現在の役割を確認し、一覧から選択してください。") from exc
        # The route id is the actual Firestore repair address.  Persisting it
        # repairs legacy documents whose internal roster_id is absent or stale.
        updated["roster_id"] = str(current.get("_document_id") or roster_id)
        if "area" not in changes and "workplace" not in changes:
            canonical = read_canonical_roster(current).value
            updated["area"] = canonical["area"]
            updated["workplace"] = canonical["workplace"]
        updated["area_key"] = area_key_for(area=updated["area"], workplace=updated["workplace"], department=updated["department"])
        department = Department(updated["department"])
        updated["department"] = department.value
        if not field_department(department):
            updated["mr_experience"] = "-"
        if "department" in changes and "team" not in changes:
            previous = read_canonical_roster(current).value.get("department")
            if previous != department.value:
                updated["team"] = ""
        updated["team"] = (
            normalize_roster_text(updated.get("team", ""))
            if field_department(department)
            else ""
        )
        if updated["department"] == current.get("department"):
            # Older forms submit default display values even when only access changes.
            for key, empty_display in (("team", ""), ("mr_experience", "-"), ("hire_year", None)):
                if key not in current and updated.get(key) == empty_display:
                    updated.pop(key, None)
        updated.update({"updated_at": _next_revision_timestamp(current.get("updated_at")), "updated_by": normalize_email(actor)})
        stored = self._directory.put_user_and_change(
            updated,
            self._change(
                action="update",
                target_type="user",
                target_id=roster_id,
                actor=actor,
                before=current,
                after=updated,
            ),
            expected_updated_at=expected_updated_at,
        )
        return self._dispatch_access(stored)

    def delete_user(self, roster_id: str, payload: UserDelete, *, actor: str) -> dict[str, Any]:
        """Archive a roster identity without removing its history or claims."""

        self._require_scope_policy_version(payload.expected_scope_policy_version)
        current = self._directory.get_user(roster_id)
        if current is None:
            raise KeyError("user not found")
        if current.get("is_deleted") is True:
            raise ManagementError("user_deleted", "user is already deleted")
        if revision_text(current.get("updated_at")) != payload.expected_updated_at:
            raise ManagementError("update_conflict", "user delete conflict")
        now = datetime.now(timezone.utc)
        actor_email = normalize_email(actor)
        archived = {
            **current, "is_deleted": True, "is_active": False,
            "deleted_at": now, "deleted_by": actor_email,
        }
        change = self._change(
            action="delete", target_type="user", target_id=roster_id,
            actor=actor_email, before=current, after=archived,
        )
        # A single timestamp owns both the archive marker and the audit receipt.
        change["updated_at"] = now
        stored = self._directory.archive_user_and_change(
            roster_id, change, expected_updated_at=payload.expected_updated_at,
        )
        return self._dispatch_access(stored)

    def bind_chat_identity(
        self,
        roster_id: str,
        *,
        chat_user_id: str,
        user_id: str,
        actor: str = "monitor-refresh@system.local",
        expected_email: str = "",
    ) -> dict[str, Any]:
        """Persist the verified LCS root-document binding without exposing it as a label."""

        current = self._directory.get_user(roster_id)
        if current is None:
            raise ManagementError("user_deleted", "user no longer exists")
        if current.get("is_deleted") is True:
            raise ManagementError("user_deleted", "deleted user cannot be bound")
        resolved_chat_user_id = str(chat_user_id or "").strip()
        resolved_user_id = str(user_id or "").strip()
        if not resolved_chat_user_id or not resolved_user_id:
            raise ValueError("verified chat identity is required")
        if "@" in resolved_user_id:
            raise ValueError("verified user identity must not be an email")
        current_chat_user_id = str(current.get("chat_user_id") or "").strip()
        current_user_id = str(current.get("user_id") or "").strip()
        if current_chat_user_id and current_chat_user_id != resolved_chat_user_id:
            raise ManagementError("duplicate_identity", "chat identity cannot be rebound")
        if current_user_id and current_user_id != resolved_user_id:
            raise ManagementError("duplicate_identity", "user identity cannot be rebound")
        bound_at = datetime.now(timezone.utc)
        audit_before = {**current, "identity_binding": bool(current_chat_user_id or current_user_id)}
        audit_after = {**current, "identity_binding": True}
        change = self._change(
            action="identity_bind",
            target_type="user",
            target_id=roster_id,
            actor=actor,
            before=audit_before,
            after=audit_after,
        )
        change["changed_fields"] = ["identity_binding"]
        change["before"] = {"identity_binding": audit_before["identity_binding"]}
        change["after"] = {"identity_binding": True}
        return self._directory.bind_user_identity(
            roster_id,
            chat_user_id=resolved_chat_user_id,
            user_id=resolved_user_id,
            bound_at=bound_at,
            change=change,
            **({"expected_email": expected_email} if expected_email else {}),
        )

    def adopt_verified_email(self, user, email, *, actor="monitor-refresh@system.local",
                            duplicate_id="", duplicate_revision=""):
        change = self._change(action="identity_email_merge" if duplicate_id else "identity_email_update",
                              target_type="user", target_id=user["roster_id"], actor=actor)
        stored = self._directory.adopt_verified_email(user["roster_id"], email,
            expected_revision=revision_text(user.get("updated_at")), duplicate_id=duplicate_id,
            duplicate_revision=duplicate_revision, change=change)
        return self._dispatch_access(stored)

    def resolve_identity(self, roster_id, payload, *, actor):
        self._require_scope_policy_version(payload.expected_scope_policy_version)
        user = self._directory.get_user(roster_id)
        if not user or user.get("is_deleted"):
            raise KeyError("user not found")
        if revision_text(user.get("updated_at")) != payload.expected_updated_at:
            raise ManagementError("update_conflict", "ユーザー情報が更新されています。再読込してください。")
        review = user.get("identity_review") or {}
        if (not isinstance(review, dict) or review.get("code") != "new_email_already_registered"
                or review.get("related_roster_ids") != [payload.duplicate_roster_id]
                or not user.get("user_id") or not user.get("chat_user_id")):
            raise ManagementError("verified_identity_conflict", "本人と重複名簿の対応を再確認してください。")
        return self.adopt_verified_email(user, review["verified_email"], actor=actor,
            duplicate_id=payload.duplicate_roster_id, duplicate_revision=payload.duplicate_updated_at)

    def list_labels(self, *, include_inactive: bool = True) -> list[dict[str, Any]]:
        return self._directory.list_labels(include_inactive=include_inactive)

    def create_label(self, payload: LabelCreate, *, actor: str) -> dict[str, Any]:
        name = normalize_roster_text(payload.name)
        if any(
            normalize_label_name_claim(item["name"])
            == normalize_label_name_claim(name)
            for item in self._editable_label_catalog()
        ):
            raise ManagementError("duplicate_label", "label name already exists")
        now = datetime.now(timezone.utc)
        label = {
            "label_id": f"label_{uuid4().hex[:16]}",
            "name": name,
            "color": payload.color,
            "is_active": True,
            "usage_count": 0,
            "created_at": now,
            "updated_at": now,
            "updated_by": normalize_email(actor),
        }
        stored = self._directory.put_label_and_change(
            label,
            self._change(
                action="create",
                target_type="label",
                target_id=label["label_id"],
                actor=actor,
                after=label,
            ),
        )
        return stored

    def update_label(self, label_id: str, payload: LabelPatch, *, actor: str) -> dict[str, Any]:
        current = self._directory.get_label(label_id)
        if current is None:
            raise KeyError("label not found")
        changes = payload.model_dump(exclude_unset=True, exclude_none=True)
        expected_updated_at = str(changes.pop("expected_updated_at", "") or "").strip()
        if revision_text(current.get("updated_at")) != expected_updated_at:
            raise ManagementError("update_conflict", "label update conflict")
        if "name" in changes:
            changes["name"] = normalize_roster_text(str(changes["name"]))
        candidate = {**current, **changes}
        candidate["label_id"] = str(current.get("_document_id") or label_id)
        catalog = self._label_catalog_for_update(
            label_id=label_id,
            replacement=candidate,
        )
        if "name" in changes and any(
            normalize_label_name_claim(item["name"])
            == normalize_label_name_claim(changes["name"])
            and item["label_id"] != label_id
            for item in catalog
        ):
            raise ManagementError("duplicate_label", "label name already exists")
        updated = {
            **current,
            **changes,
            "usage_count": self._directory.label_usage_count(label_id),
            "updated_at": _next_revision_timestamp(current.get("updated_at")),
            "updated_by": normalize_email(actor),
        }
        updated["label_id"] = str(current.get("_document_id") or label_id)
        stored = self._directory.put_label_and_change(
            updated,
            self._change(
                action="update",
                target_type="label",
                target_id=label_id,
                actor=actor,
                before=current,
                after=updated,
            ),
            expected_updated_at=expected_updated_at,
        )
        return stored

    def delete_label(
        self,
        label_id: str,
        *,
        actor: str,
        expected_updated_at: str,
    ) -> None:
        self._editable_label_catalog()
        current = self._directory.get_label(label_id)
        if current is None:
            raise KeyError("label not found")
        expected = str(expected_updated_at or "").strip()
        if revision_text(current.get("updated_at")) != expected:
            raise ManagementError("update_conflict", "label delete conflict")
        if self._directory.label_usage_count(label_id) > 0:
            raise ManagementError("label_in_use", "label is in use")
        self._directory.delete_label_and_change(
            label_id,
            self._change(
                action="delete",
                target_type="label",
                target_id=label_id,
                actor=actor,
                before=current,
            ),
            expected_updated_at=expected,
        )
