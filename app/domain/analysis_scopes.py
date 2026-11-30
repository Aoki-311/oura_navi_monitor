from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Iterable, Mapping


class Department(StrEnum):
    """Closed roster departments used for administration and USER_MAP access."""

    DM_FIELD = "MR(DM)"
    HCS_FIELD = "MR(HCS)"
    BLOCK_FIELD = "MR(ブロック)"
    HEALTHCARE_HQ = "ヘルスケア本社"
    DM_HQ = "DM本社"
    HCS_HQ = "HCS本社"
    MISW_HQ = "MisW本社"
    SALES_MARKETING_HQ = "セールスマーケ本社"
    ADMIN = "管理者"

    @classmethod
    def _missing_(cls, value: object) -> Department | None:
        normalized = unicodedata.normalize("NFKC", str(value or "")).strip()
        if normalized == "DM専任":
            return cls.DM_FIELD
        if normalized.startswith("本社(") and normalized.endswith(")"):
            normalized = normalized[3:-1] + "本社"
        return next((member for member in cls if member.value == normalized), None)


def display_department(value: object) -> str:
    """Human-readable spelling; storage and immutable receipts keep their keys."""
    try:
        key = Department(value).value
    except ValueError:
        return str(value or "")
    if key.endswith("本社"):
        return f"本社（{key[:-2]}）"
    return key.replace("(", "（").replace(")", "）")


def field_department(value: object) -> bool:
    try:
        return Department(value) in _SUMMARY_DEPARTMENTS
    except ValueError:
        return False


def employment_type(role: object, department: object) -> str:
    role = normalize_role(role)
    if role in ("本部メンバー", "本社メンバー"):
        return "-"
    if field_department(department):
        return {"社員MR": "社員", "本社MR": "社員", "コントラクトMR": "コントラクト", "": "未設定"}.get(role, "要確認")
    return "-"


def display_employment(role: object, department: object) -> str:
    category = employment_type(role, department)
    return {"社員": "社員MR", "コントラクト": "コントラクトMR"}.get(category, category)


class AnalysisScope(StrEnum):
    GLOBAL = "global"
    USER_MAP = "user_map"


class SummaryCohort(StrEnum):
    ALL = "all"
    DM = "dm"
    HCS = "hcs"
    BLOCK = "block"


SUMMARY_ROLES: Final[tuple[str, ...]] = ("社員MR", "本社MR", "コントラクトMR")
SCOPE_POLICY_VERSION: Final[str] = "summary_department_v3"
PREVIOUS_SCOPE_POLICY_VERSION: Final[str] = "summary_department_v2"
LEGACY_SCOPE_POLICY_VERSION: Final[str] = "summary_role_v1"
READABLE_SCOPE_POLICY_VERSIONS: Final[frozenset[str]] = frozenset(
    {SCOPE_POLICY_VERSION, PREVIOUS_SCOPE_POLICY_VERSION, LEGACY_SCOPE_POLICY_VERSION}
)
_SUMMARY_DEPARTMENTS: Final[frozenset[Department]] = frozenset(
    {Department.DM_FIELD, Department.HCS_FIELD, Department.BLOCK_FIELD}
)
_USER_MAP_DEPARTMENTS: Final[frozenset[Department]] = frozenset(
    {*_SUMMARY_DEPARTMENTS, Department.HEALTHCARE_HQ, Department.DM_HQ,
     Department.SALES_MARKETING_HQ}
)


def normalize_role(value: object) -> str:
    """Normalize roster text without introducing fuzzy role matching."""

    return " ".join(unicodedata.normalize("NFKC", str(value or "")).split())


@dataclass(frozen=True)
class ScopeMembership:
    global_enabled: bool
    user_map_enabled: bool

    def includes(self, scope: AnalysisScope) -> bool:
        if scope is AnalysisScope.GLOBAL:
            return self.global_enabled
        return self.user_map_enabled


@dataclass(frozen=True)
class ScopeEvaluation:
    membership: ScopeMembership
    normalized_role: str
    department: Department | None
    issues: tuple[str, ...]


def evaluate_membership(
    *,
    role: object,
    department: Department | str,
    is_active: bool,
    label_ids: Iterable[str] = (),
    is_deleted: bool = False,
) -> ScopeEvaluation:
    """Safely derive scopes for both valid and legacy roster rows.

    Summary membership requires a field department and an exact MR role.
    DM, healthcare and sales-marketing headquarters remain eligible for USER_MAP.
    MisW headquarters are management-only. Monitor labels never grant scopes.
    """

    del label_ids
    normalized_role = normalize_role(role)
    issues: list[str] = []
    if not normalized_role:
        issues.append("missing_role")
    try:
        resolved_department = Department(department)
    except (TypeError, ValueError):
        resolved_department = None
        issues.append("invalid_department")

    user_map_enabled = bool(
        resolved_department is not None
        and is_active
        and not is_deleted
        and resolved_department in _USER_MAP_DEPARTMENTS
    )
    global_enabled = bool(
        user_map_enabled
        and resolved_department in _SUMMARY_DEPARTMENTS
        and normalized_role in SUMMARY_ROLES
    )
    return ScopeEvaluation(
        membership=ScopeMembership(
            global_enabled=global_enabled,
            user_map_enabled=user_map_enabled,
        ),
        normalized_role=normalized_role,
        department=resolved_department,
        issues=tuple(issues),
    )


def membership_for(
    *,
    role: object,
    department: Department | str,
    is_active: bool,
    label_ids: Iterable[str] = (),
    is_deleted: bool = False,
) -> ScopeMembership:
    """Return the single governed membership projection."""

    return evaluate_membership(
        role=role,
        department=department,
        is_active=is_active,
        label_ids=label_ids,
        is_deleted=is_deleted,
    ).membership


def summary_cohort_matches(
    row: Mapping[str, object],
    cohort: SummaryCohort | str = SummaryCohort.ALL,
) -> bool:
    """Select a summary cohort from the same governed roster membership."""

    selected = SummaryCohort(cohort)
    evaluation = evaluate_membership(
        role=row.get("role"),
        department=str(row.get("department") or ""),
        is_active=row.get("is_active") is True,
        is_deleted=row.get("is_deleted") is True,
    )
    if not evaluation.membership.global_enabled:
        return False
    return selected is SummaryCohort.ALL or evaluation.department is {
        SummaryCohort.DM: Department.DM_FIELD,
        SummaryCohort.HCS: Department.HCS_FIELD,
        SummaryCohort.BLOCK: Department.BLOCK_FIELD,
    }[selected]


def display_area(area_key: str) -> str:
    """Display the one canonical area identity stored on the roster row."""

    value = str(area_key or "").strip()
    if not value:
        raise ValueError("canonical area key is required")
    return value
