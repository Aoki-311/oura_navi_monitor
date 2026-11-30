"""Publication-time scope evidence for quarantined roster rows. Contains no user identifiers."""

import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import Any

from app.domain.analysis_scopes import Department, SUMMARY_ROLES, SummaryCohort, employment_type, membership_for
from app.domain.roster_records import CanonicalRosterCollection
from app.domain.roster_values import BRANCH_AREAS, branch_key


_FIELD_COHORT = {
    Department.DM_FIELD: "dm",
    Department.HCS_FIELD: "hcs",
    Department.BLOCK_FIELD: "block",
}


def exclusion_receipt(records: CanonicalRosterCollection) -> tuple[str, str]:
    if not records.diagnostics.isolated_count:
        return "", records.diagnostics.fingerprint
    exclusions = []
    for record in records.isolated_records:
        row, issues = record.value, set(record.issues)
        uncertain_status = bool({"invalid_is_active", "invalid_is_deleted"} & issues)
        if (row.get("is_deleted") or not row.get("is_active")) and not uncertain_status:
            continue
        department = record.evaluation.department
        role = row.get("role") or ""
        area = BRANCH_AREAS.get(branch_key(row.get("workplace"))) or row.get("area_key") or ""
        if issues & {"invalid_area", "invalid_area_key", "missing_area", "missing_area_key", "invalid_headquarters_workplace"}:
            area = ""
        ambiguous_id = bool({"invalid_roster_record", "roster_id_document_mismatch", "missing_roster_id"} & issues)
        disputed_ids = []
        if ambiguous_id:
            disputed_ids = sorted({
                hashlib.sha256(value.encode()).hexdigest()
                for value in (record.document_id, record.stored_roster_id) if value
            })
        exclusions.append({
            "cohort": _FIELD_COHORT.get(department, "-" if department else ""),
            "area": area,
            "role": role,
            "userMap": department is None or membership_for(
                role=role, department=department, is_active=True,
            ).user_map_enabled,
            "membershipUnknown": uncertain_status or not department or not role or ambiguous_id,
            "idUnknown": ambiguous_id,
            "disputedIds": disputed_ids,
            "hireYear": "" if "invalid_hire_year" in issues else str(row.get("hire_year") or "未設定"),
            # Every possible Summary department uses the same field employment mapping.
            "employmentType": employment_type(role, Department.DM_FIELD) if role else "",
        })
    entries = {json.dumps(item, sort_keys=True, ensure_ascii=False) for item in exclusions}
    # Count identical scopes once regardless of how many users share them.
    material = json.dumps({
        "source": records.diagnostics.fingerprint,
        "scopes": [json.loads(item) for item in sorted(entries)],
    }, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return material, hashlib.sha256(material.encode()).hexdigest()


def export_scope_confirmed(
    scopes: list[dict[str, Any]] | None, *, cohort: SummaryCohort = SummaryCohort.ALL,
    area_key: str = "", filters: Mapping[str, list[str]] | None = None,
    roster_ids: Iterable[str], user: Mapping[str, Any] | None = None,
) -> bool:
    if scopes is None:
        return False
    # The quarantine receipt proves only roster attributes, never activity metrics.
    selected = {key: values for key, values in (filters or {}).items()
                if key in {"area", "role", "employmentType", "hireYear"}}
    selected_ids = {hashlib.sha256(value.encode()).hexdigest() for value in roster_ids}
    for row in scopes:
        if row["idUnknown"] and (not row["disputedIds"] or not selected_ids.isdisjoint(row["disputedIds"])):
            return False
        if user is not None:
            if not row["userMap"]:
                continue
            same_role = not row["role"] or row["role"] == user["role"]
            same_area = not row["area"] or row["area"] == user["area_key"]
            if ((same_role or same_area) and row["membershipUnknown"]) or (same_area and not row["area"]):
                return False
        else:
            if row["cohort"] == "-" or (row["role"] and row["role"] not in SUMMARY_ROLES):
                continue
            if cohort != SummaryCohort.ALL and row["cohort"] and row["cohort"] != cohort:
                continue
            if area_key and row["area"] and area_key != row["area"]:
                continue
            if any(row[field] and row[field] not in values for field, values in selected.items()):
                continue
            if row["membershipUnknown"] or (area_key and not row["area"]) or any(not row[field] for field in selected):
                return False
    return True
