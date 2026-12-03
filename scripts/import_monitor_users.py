#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from openpyxl import load_workbook
from pydantic import ValidationError
from google.cloud import firestore
from google.oauth2 import service_account

from app.contracts.admin import ManagementRole, RosterEntry, UserCreate, UserPatch, normalize_email
from app.domain.analysis_scopes import AnalysisScope, Department, SCOPE_POLICY_VERSION, employment_type, field_department, membership_for
from app.domain.management_errors import revision_text
from app.domain.roster_records import read_canonical_roster_collection
from app.domain.roster_values import (
    BRANCH_AREAS, HEADQUARTERS_AREAS, HEADQUARTERS_AREA_KEY, HEADQUARTERS_WORKPLACE, UNASSIGNED_LOCATION, branch_key,
)
from app.domain.user_identity import available_roster_id, roster_id_for_email
from app.repositories.user_directory import UserDirectoryRepository
from app.services.user_management import UserManagementService, area_key_for, normalize_roster_text
from app.settings import get_settings
try:
    from scripts.credential_preflight import approved_credential_path
except ModuleNotFoundError:
    from credential_preflight import approved_credential_path


REMARK_TO_DEPARTMENT = {
    "MR": Department.DM_FIELD,
    "MR(DM)": Department.DM_FIELD,
    "MR(HCS)": Department.HCS_FIELD,
    "MR(ブロック)": Department.BLOCK_FIELD,
    "本社(HCS)": Department.HCS_HQ,
    "本社(DM)": Department.DM_HQ,
    "本社(ヘルスケア)": Department.HEALTHCARE_HQ,
    "本社(MisW)": Department.MISW_HQ,
    "本社(セールスマーケ)": Department.SALES_MARKETING_HQ,
    "システム管理者": Department.ADMIN,
}
EXPECTED_HEADERS = (
    "エリア",
    "勤務地",
    "社員名",
    "社員メールアドレス",
    "役割",
    "テルモMR経歴",
    "備考",
)


@dataclass(frozen=True)
class RosterPlan:
    users: list[dict[str, Any]]
    scope_counts: dict[str, int]
    department_counts: dict[str, int]
    source_rows: int = 0
    resolved_duplicate_rows: list[int] = field(default_factory=list)
    normalized_headquarters_rows: list[int] = field(default_factory=list)
    corrected_branch_rows: list[int] = field(default_factory=list)
    workbook_rows: dict[str, int] = field(default_factory=dict)


def _canonical_remark(value: Any) -> str:
    return normalize_roster_text(str(value or "")).replace("（", "(").replace("）", ")")


def load_roster_plan(
    path: Path, *, duplicate_departments: dict[str, str] | None = None,
) -> RosterPlan:
    """Read old/new rosters, resolving only explicitly selected duplicate identities."""
    resolutions = {
        normalize_email(email): Department(department)
        for email, department in (duplicate_departments or {}).items()
    }
    workbook = load_workbook(filename=path, read_only=True, data_only=True)
    try:
        candidates = [
            sheet for sheet in workbook
            if tuple(str(value or "").strip() for value in next(
                sheet.iter_rows(max_row=1, max_col=7, values_only=True), ()
            )) == EXPECTED_HEADERS
        ]
        if len(candidates) != 1:
            raise ValueError("expected exactly one roster sheet with the required A:G headers")
        sheet = candidates[0]
        headers = [str(value or "").strip() for value in next(sheet.values)]
        team_columns = [i for i, title in enumerate(headers) if title in ("チーム名", "HCSチーム")]
        if len(team_columns) != 1:
            raise ValueError("名簿には「チーム名」または「HCSチーム」の列を1つだけ用意してください。")
        team_column = team_columns[0]
        year_column = headers.index("入社年度") if "入社年度" in headers else None
        source = list(sheet.iter_rows(min_row=2, values_only=True))
        branch_sheets = [tab for tab in workbook if tab.title.strip() == "DMエリア追加 支店別対象管轄エリア"]
        branch_areas = dict(BRANCH_AREAS)
        if branch_sheets:
            # B:D uses vertically merged cells. Keep the last branch and area
            # while reading prefectures (Tokyo/Shimane each occur twice).
            tab = branch_sheets[0]
            if tuple(cell.value for cell in tab[2][1:4]) != ("支店名", "県名", "DMエリア区分"):
                raise ValueError("unexpected branch jurisdiction headers")
            branch_areas = {}
            branch = area = ""
            for index, (office, prefecture, region) in enumerate(
                tab.iter_rows(min_row=3, min_col=2, max_col=4, values_only=True), 3
            ):
                if not prefecture:
                    continue
                branch = branch_key(office) or branch
                area = normalize_roster_text(region) or area
                if not branch or area != BRANCH_AREAS.get(branch):
                    raise ValueError(f"jurisdiction row {index} differs from the configured branch list")
                if branch in branch_areas and branch_areas[branch] != area:
                    raise ValueError(f"conflicting business areas for branch at row {index}")
                branch_areas[branch] = area
    finally:
        workbook.close()

    grouped: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    normalized_headquarters_rows: list[int] = []
    corrected_branch_rows: list[int] = []
    problems: list[str] = []
    for row_number, values in enumerate(source, 2):
        if not any(value not in (None, "") for value in values):
            continue
        row = dict(zip(EXPECTED_HEADERS, values[:7]))
        try:
            remark = _canonical_remark(row["備考"])
            department = REMARK_TO_DEPARTMENT.get(remark) or Department(remark)
            area = normalize_roster_text(row["エリア"])
            workplace = normalize_roster_text(row["勤務地"])
            key = branch_key(workplace)
            if not area and not workplace:
                area = workplace = UNASSIGNED_LOCATION
            elif key == HEADQUARTERS_WORKPLACE and area in HEADQUARTERS_AREAS:
                if area == "東京":
                    normalized_headquarters_rows.append(row_number)
                workplace = HEADQUARTERS_WORKPLACE
            else:
                expected_area = branch_areas.get(key)
                if branch_sheets and not expected_area:
                    raise ValueError(f"unknown workplace {key}")
                if expected_area:
                    if expected_area != area:
                        corrected_branch_rows.append(row_number)
                    area, workplace = expected_area, key
            team = ""
            if field_department(department) and (headers[team_column] == "チーム名" or department is Department.HCS_FIELD):
                team = normalize_roster_text(values[team_column])
                if team in ("-", "ー"):
                    team = ""
            payload = RosterEntry(
                name=normalize_roster_text(row["社員名"]),
                email=str(row["社員メールアドレス"] or ""),
                area=area,
                workplace=workplace,
                role=normalize_roster_text(row["役割"]),
                department=department,
                mr_experience=(
                    normalize_roster_text(row["テルモMR経歴"])
                    if field_department(department)
                    else "-"
                ),
                team=team,
                hire_year=values[year_column] if year_column is not None and values[year_column] not in (None, "") else None,
                expected_scope_policy_version=SCOPE_POLICY_VERSION,
            )
            user = {
                "roster_id": roster_id_for_email(payload.email),
                "user_id": "",
                "name": payload.name,
                "email": payload.email,
                "area": payload.area,
                "workplace": payload.workplace,
                "area_key": area_key_for(area=payload.area, workplace=payload.workplace, department=department),
                "role": payload.role,
                "department": department.value,
                "mr_experience": payload.mr_experience or "-",
                "team": payload.team,
                "hire_year": payload.hire_year,
                "label_ids": [],
                "chat_user_id": "",
                "is_active": True,
            }
        except ValidationError as exc:
            fields = ", ".join(".".join(map(str, err["loc"])) for err in exc.errors())
            problems.append(f"row {row_number}: invalid {fields}")
            continue
        except ValueError as exc:
            problems.append(f"row {row_number}: {exc}")
            continue
        grouped.setdefault(payload.email, []).append((row_number, user))

    users: list[dict[str, Any]] = []
    resolved_duplicate_rows: list[int] = []
    used_resolutions: set[str] = set()
    workbook_rows: dict[str, int] = {}
    for email, entries in grouped.items():
        if len(entries) == 1:
            workbook_rows[email] = entries[0][0]
            users.append(entries[0][1])
            continue
        preferred = resolutions.get(email)
        selected = [entry for entry in entries if entry[1]["department"] == preferred]
        if preferred is None or len(selected) != 1:
            rows = ", ".join(str(entry[0]) for entry in entries)
            problems.append(f"duplicate email in roster rows {rows}; select one exact department explicitly")
            continue
        used_resolutions.add(email)
        workbook_rows[email] = selected[0][0]
        users.append(selected[0][1])
        resolved_duplicate_rows.extend(entry[0] for entry in entries if entry is not selected[0])
    if set(resolutions) != used_resolutions:
        problems.append("a duplicate resolution did not match a duplicated roster identity")
    if problems:
        raise ValueError("\n".join(problems))

    memberships = [
        membership_for(
            role=item["role"],
            department=item["department"],
            is_active=item["is_active"],
        )
        for item in users
    ]
    return RosterPlan(
        users=users,
        scope_counts={
            AnalysisScope.GLOBAL.value: sum(item.includes(AnalysisScope.GLOBAL) for item in memberships),
            AnalysisScope.USER_MAP.value: sum(item.includes(AnalysisScope.USER_MAP) for item in memberships),
            "management": len(users),
        },
        department_counts=dict(Counter(item["department"] for item in users)),
        source_rows=sum(len(entries) for entries in grouped.values()),
        resolved_duplicate_rows=sorted(resolved_duplicate_rows),
        normalized_headquarters_rows=normalized_headquarters_rows,
        corrected_branch_rows=corrected_branch_rows,
        workbook_rows=workbook_rows,
    )


def _directory_for(credential_file: str) -> UserDirectoryRepository:
    settings = get_settings()
    credentials = service_account.Credentials.from_service_account_file(
        str(approved_credential_path(credential_file))
    )
    database = str(settings.monitor_firestore_database or "(default)").strip()
    client = firestore.Client(
        project=settings.monitor_project_id,
        database=database,
        credentials=credentials,
    )
    return UserDirectoryRepository(settings, client=client)


def _check_roles_before_writing(plan: RosterPlan, rows: Iterable[dict[str, Any]]) -> None:
    roles = set(ManagementRole)
    invalid = [
        str(plan.workbook_rows[normalize_email(row["email"])])
        for row in rows if row.get("role") not in roles
    ]
    if invalid:
        raise ValueError(f"名簿の役割を選択してください（行 {', '.join(invalid)}）。")


def _apply_plan(plan: RosterPlan, *, actor: str, credential_file: str) -> dict[str, Any]:
    directory = _directory_for(credential_file)
    existing = directory.list_users(include_inactive=True, include_deleted=True)
    if any(item.get("is_deleted") is True for item in existing):
        raise RuntimeError("bootstrap import cannot run with deleted roster identities; use --sync to preserve them")
    planned_by_id = {str(item["roster_id"]): item for item in plan.users}
    existing_by_id = {
        str(item.get("roster_id") or ""): item
        for item in existing
    }
    unexpected_ids = sorted(set(existing_by_id) - set(planned_by_id))
    if unexpected_ids:
        raise RuntimeError(
            "roster import is bootstrap-only; unrelated production roster rows exist"
        )
    bootstrap_fields = (
        "roster_id", "user_id", "chat_user_id", "name", "email", "area",
        "workplace", "area_key", "role", "department", "mr_experience",
        "label_ids", "is_active", "team", "hire_year",
    )
    for roster_id, current in existing_by_id.items():
        planned = planned_by_id[roster_id]
        mismatched = [
            field
            for field in bootstrap_fields
            if (field != "hire_year" or planned.get(field) is not None)
            and current.get(field, "" if field == "team" else None) != planned.get(field)
        ]
        if mismatched:
            raise RuntimeError(
                "roster import is bootstrap-only; existing rows differ from the plan"
            )
    creates = [row for row in plan.users if row["roster_id"] not in existing_by_id]
    _check_roles_before_writing(plan, creates)
    manager = UserManagementService(directory=directory)
    created = 0
    for item in creates:
        manager.create_user(
            UserCreate(
                name=item["name"],
                email=item["email"],
                area=item["area"],
                workplace=item["workplace"],
                role=item["role"],
                department=item["department"],
                mr_experience=item["mr_experience"],
                team=item["team"],
                hire_year=item.get("hire_year"),
                expected_scope_policy_version=SCOPE_POLICY_VERSION,
            ),
            actor=actor,
        )
        created += 1
    applied = directory.list_users(include_inactive=True, include_deleted=True)
    expected_ids = {str(item["roster_id"]) for item in plan.users}
    applied_ids = {str(item.get("roster_id") or "") for item in applied}
    if applied_ids != expected_ids:
        raise RuntimeError("bootstrap readback does not match the planned roster")
    for current in applied:
        planned = planned_by_id[str(current.get("roster_id") or "")]
        if any(
            current.get(field, "" if field == "team" else None) != planned.get(field)
            for field in bootstrap_fields if field != "hire_year" or planned.get(field) is not None
        ):
            raise RuntimeError("bootstrap field readback does not match the planned roster")
    return {
        "appliedUsers": len(applied),
        "createdUsers": created,
        "resumedFromUsers": len(existing),
        "readbackMatched": True,
    }


_SOURCE_FIELDS = ("name", "email", "area", "workplace", "role", "department", "mr_experience", "team")
_PRESERVED_FIELDS = ("label_ids", "is_active", "created_at", "is_deleted", "deleted_at", "deleted_by")
_IDENTITY_FIELDS = ("user_id", "chat_user_id", "identity_bound_at")


def _sync_diff(plan: RosterPlan, existing: list[dict[str, Any]]) -> dict[str, Any]:
    """Build an additive/update-only plan before any write; email owns matching."""
    by_email: dict[str, dict[str, Any]] = {}
    ids: set[str] = set()
    for item in existing:
        email = normalize_email(str(item.get("email") or ""))
        roster_id = str(item.get("_document_id") or item.get("roster_id") or "").strip()
        if not roster_id or roster_id in ids or email in by_email:
            raise RuntimeError("existing roster has an ambiguous identity; repair it before sync")
        if item.get("roster_id") != roster_id:
            raise RuntimeError("existing roster document identity needs repair before sync")
        ids.add(roster_id)
        by_email[email] = item
    creates: list[dict[str, Any]] = []
    updates: list[dict[str, Any]] = []
    unchanged = 0
    deleted_in_workbook = 0
    for planned in plan.users:
        current = by_email.get(planned["email"])
        if current is not None and current.get("is_deleted") is True:
            # An administrator's deletion takes precedence over a stale Excel
            # row. Keep the reserved identity; never recreate or reactivate it.
            deleted_in_workbook += 1
            continue
        if current is None:
            roster_id = available_roster_id(planned["email"], ids.__contains__)
            creates.append({**planned, "roster_id": roster_id})
            ids.add(roster_id)
            continue
        changes = {
            key: planned[key] for key in _SOURCE_FIELDS
            if current.get(key, "" if key == "team" else None) != planned[key]
        }
        # Empty cells and legacy HCS-only workbooks cannot erase an existing MR team.
        if field_department(planned["department"]):
            same_department = (
                field_department(current.get("department"))
                and Department(current["department"]).value == planned["department"]
            )
            if same_department and not planned["team"]:
                changes.pop("team", None)
            elif not same_department and planned["team"]:
                changes["team"] = planned["team"]
        # A previous import stored 東京 / 虎ノ門 as 本社 / 虎ノ門. Keep that
        # existing personnel value when it already has the same reporting key.
        if (current.get("area") == "本社" and planned["area"] == "東京"
                and current.get("workplace") == planned["workplace"] == HEADQUARTERS_WORKPLACE
                and current.get("area_key") == planned["area_key"] == HEADQUARTERS_AREA_KEY):
            changes.pop("area", None)
        # Excel uses typographic spaces in branch names such as 新　潟.
        if "workplace" in changes and branch_key(current.get("workplace")) == branch_key(planned["workplace"]):
            changes.pop("workplace")
        if planned.get("hire_year") is not None and current.get("hire_year") != planned["hire_year"]:
            changes["hire_year"] = planned["hire_year"]
        if current.get("area_key") != planned["area_key"]:
            # area_key is derived by the existing service, never directly written.
            changes.update(area=planned["area"], workplace=planned["workplace"])
        if changes:
            updates.append({"roster_id": current["roster_id"], "current": current, "changes": changes})
        else:
            unchanged += 1
    updates_by_id = {item["roster_id"]: item["changes"] for item in updates}
    candidates = []
    for current in existing:
        candidate = {**current, **updates_by_id.get(current["roster_id"], {})}
        if current["roster_id"] in updates_by_id:
            candidate["area_key"] = area_key_for(area=candidate["area"], workplace=candidate["workplace"], department=candidate["department"])
        candidates.append(candidate)
    candidates.extend(creates)
    records = read_canonical_roster_collection(candidates)
    planned_emails = {item["email"] for item in plan.users}
    invalid = [
        record for record in records
        if "duplicate_identity" in record.issues
        or (
            record.value.get("email") in planned_emails
            and record.value.get("is_deleted") is not True
            and not record.analytics_eligible
        )
    ]
    if invalid:
        issues = sorted({issue for record in invalid for issue in record.issues})
        raise RuntimeError("sync candidate roster is invalid: " + ", ".join(issues))
    retained = [record for record in records if record.value.get("is_deleted") is not True]
    digest_source = {
        "policy": SCOPE_POLICY_VERSION,
        "planned": sorted(plan.users, key=lambda item: item["email"]),
        "existing": sorted(existing, key=lambda item: str(item.get("roster_id") or "")),
    }
    digest = hashlib.sha256(json.dumps(digest_source, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()
    return {
        "creates": creates,
        "updates": updates,
        "summary": {
            "createUsers": len(creates),
            "updateUsers": len(updates),
            "unchangedUsers": unchanged,
            "outsideWorkbookUsers": len(existing) - len(updates) - unchanged - deleted_in_workbook,
            "deletedWorkbookUsers": deleted_in_workbook,
            "resultingRosterCounts": {
                "registered": len(retained),
                "active": sum(record.value.get("is_active") is True for record in retained),
                "inactive": sum(record.value.get("is_active") is False for record in retained),
                "deleted": len(records) - len(retained),
            },
            "resultingScopeCounts": {
                "global": sum(record.analytics_eligible and record.evaluation.membership.global_enabled for record in retained),
                "user_map": sum(record.analytics_eligible and record.evaluation.membership.user_map_enabled for record in retained),
            },
            "changedFieldCounts": dict(Counter(key for item in updates for key in item["changes"])),
            "syncDigest": digest,
        },
    }


def _apply_sync(
    plan: RosterPlan, *, directory: UserDirectoryRepository, actor: str,
    expected_sync_digest: str,
) -> dict[str, Any]:
    before = directory.list_users(include_inactive=True, include_deleted=True)
    diff = _sync_diff(plan, before)
    if not expected_sync_digest or expected_sync_digest != diff["summary"]["syncDigest"]:
        raise RuntimeError("sync plan changed; compare the current roster and use its exact syncDigest")
    rows_to_write = list(diff["creates"])
    rows_to_write.extend({**item["current"], **item["changes"]} for item in diff["updates"])
    _check_roles_before_writing(plan, rows_to_write)
    referenced_labels = {
        label for item in diff["updates"]
        for label in item["current"].get("label_ids", [])
    }
    if referenced_labels:
        known_labels = {str(item.get("label_id") or "") for item in directory.list_labels(include_inactive=True)}
        if referenced_labels - known_labels:
            raise RuntimeError("sync references missing labels; repair the label catalog before writing")
    manager = UserManagementService(directory=directory)
    for item in diff["updates"]:
        manager.update_user(
            item["roster_id"],
            UserPatch(
                **item["changes"],
                expected_updated_at=revision_text(item["current"].get("updated_at")),
                expected_scope_policy_version=SCOPE_POLICY_VERSION,
            ),
            actor=actor,
        )
    for item in diff["creates"]:
        manager.create_user(
            UserCreate(**{key: item[key] for key in _SOURCE_FIELDS}, hire_year=item.get("hire_year"), expected_scope_policy_version=SCOPE_POLICY_VERSION),
            actor=actor,
        )
    after = directory.list_users(include_inactive=True, include_deleted=True)
    remaining = _sync_diff(plan, after)
    if remaining["creates"] or remaining["updates"]:
        raise RuntimeError("sync readback differs from the workbook")
    by_email = {normalize_email(str(item["email"])): item for item in after}
    for old in before:
        current = by_email.get(normalize_email(str(old["email"])))
        if current is None or current.get("roster_id") != old.get("roster_id"):
            raise RuntimeError("sync did not preserve stable roster identity")
        if any(current.get(key) != old.get(key) for key in _PRESERVED_FIELDS):
            raise RuntimeError("sync readback did not preserve existing labels/status/creation time")
        if any(old.get(key) and current.get(key) != old.get(key) for key in _IDENTITY_FIELDS):
            raise RuntimeError("sync readback did not preserve a bound identity")
    return {
        **diff["summary"],
        "appliedUsers": len(plan.users) - diff["summary"]["deletedWorkbookUsers"],
        "readbackMatched": True,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Plan or apply the canonical Monitor roster import")
    parser.add_argument("workbook", type=Path)
    parser.add_argument("--actor", default="")
    parser.add_argument("--credential-file")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--sync", action="store_true", help="update matched users and add new users; preserve users outside workbook")
    parser.add_argument("--compare-current", action="store_true", help="read current Firestore roster with explicit credentials, without writes")
    parser.add_argument("--expected-sync-digest", default="", help="exact digest from --sync --compare-current, required for sync apply")
    parser.add_argument("--resolve-duplicate", action="append", default=[], metavar="EMAIL=DEPARTMENT", help="explicitly retain one department for a duplicated email")
    args = parser.parse_args()
    resolutions: dict[str, str] = {}
    for value in args.resolve_duplicate:
        email, separator, department = value.partition("=")
        if not separator or normalize_email(email) in resolutions:
            parser.error("each --resolve-duplicate must uniquely specify EMAIL=DEPARTMENT")
        resolutions[normalize_email(email)] = department
    if args.compare_current and (not args.sync or args.apply):
        parser.error("--compare-current requires --sync and cannot be combined with --apply")
    plan = load_roster_plan(args.workbook, duplicate_departments=resolutions)
    summary = {
        "mode": "apply" if args.apply else "plan",
        "users": len(plan.users),
        "scopeCounts": plan.scope_counts,
        "employmentCounts": dict(Counter(employment_type(row["role"], row["department"]) for row in plan.users)),
        "departmentCounts": plan.department_counts,
        "sourceRows": plan.source_rows,
        "resolvedDuplicateRows": plan.resolved_duplicate_rows,
        "normalizedHeadquartersRows": plan.normalized_headquarters_rows,
        "correctedBranchRows": plan.corrected_branch_rows,
        "areaCounts": dict(Counter(row["area_key"] for row in plan.users)),
        "knownHireYears": sum(row.get("hire_year") is not None for row in plan.users),
        "scopePolicyVersion": SCOPE_POLICY_VERSION,
    }
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    if args.compare_current:
        directory = _directory_for(args.credential_file or "")
        comparison = _sync_diff(plan, directory.list_users(include_inactive=True, include_deleted=True))
        # Row numbers connect this one-time operator preview to the workbook.
        # Never log names, emails, or values of changed HR attributes.
        differences = [
            {"action": "create", "workbookRow": plan.workbook_rows[item["email"]],
             "rosterId": item["roster_id"]} for item in comparison["creates"]
        ] + [
            {"action": "update", "workbookRow": plan.workbook_rows[normalize_email(item["current"]["email"])],
             "rosterId": item["roster_id"], "fields": sorted(item["changes"])}
            for item in comparison["updates"]
        ]
        print(json.dumps({"syncPlan": comparison["summary"], "differences": differences},
                         ensure_ascii=False, sort_keys=True))
        return 0
    if not args.apply:
        return 0
    if not args.actor:
        raise SystemExit("--actor is required with --apply")
    if args.sync:
        if not args.expected_sync_digest:
            raise SystemExit("--expected-sync-digest is required with --sync --apply")
        receipt = _apply_sync(
            plan, directory=_directory_for(args.credential_file or ""), actor=args.actor,
            expected_sync_digest=args.expected_sync_digest,
        )
    else:
        receipt = _apply_plan(plan, actor=args.actor, credential_file=args.credential_file or "")
    print(json.dumps({"applyReceipt": receipt}, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
