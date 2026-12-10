from __future__ import annotations

from datetime import date
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.domain.analysis_scopes import Department
from app.domain.label_records import LABEL_COLORS
from app.domain.roster_records import normalize_roster_email


def normalize_email(value: str) -> str:
    return normalize_roster_email(value)


class ManagementRole(StrEnum):
    EMPLOYEE_MR = "社員MR"
    CONTRACT_MR = "コントラクトMR"
    HEADQUARTERS = "本部メンバー"


class RosterEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=120)
    email: str
    area: str = Field(min_length=1, max_length=80)
    workplace: str = Field(min_length=1, max_length=80)
    role: str = Field(min_length=1, max_length=80)
    department: Department
    mr_experience: str = Field(default="-", max_length=80)
    hire_year: int | None = Field(default=None, strict=True, ge=1000, le=9999)
    team: str = Field(default="", max_length=120)
    label_ids: list[str] = Field(default_factory=list, max_length=30)
    is_active: bool = True
    expected_scope_policy_version: str = Field(min_length=1, max_length=80)

    _email = field_validator("email")(normalize_email)


class UserCreate(RosterEntry):
    role: ManagementRole


class UserPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=1, max_length=120)
    email: str | None = None
    area: str | None = Field(default=None, min_length=1, max_length=80)
    workplace: str | None = Field(default=None, min_length=1, max_length=80)
    role: ManagementRole | None = None
    department: Department | None = None
    mr_experience: str | None = Field(default=None, max_length=80)
    hire_year: int | None = Field(default=None, strict=True, ge=1000, le=9999)
    team: str | None = Field(default=None, max_length=120)
    label_ids: list[str] | None = Field(default=None, max_length=30)
    is_active: bool | None = None
    expected_updated_at: str = Field(default="", max_length=80)
    expected_scope_policy_version: str = Field(min_length=1, max_length=80)

    @field_validator("role")
    @classmethod
    def _submitted_role(cls, value: ManagementRole | None) -> ManagementRole:
        if value is None:
            raise ValueError("役割を選択してください。")
        return value

    @field_validator("email")
    @classmethod
    def _normalize_optional_email(cls, value: str | None) -> str | None:
        return normalize_email(value) if value is not None else None


class HistoryReplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Literal["chat", "news"]
    startDate: date
    endDate: date
    requestId: UUID


class IdentityResolution(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    expected_updated_at: str = Field(max_length=80)
    expected_scope_policy_version: str = Field(min_length=1, max_length=80)
    duplicate_roster_id: str = Field(min_length=1, max_length=256, pattern=r"^[^/]+$")
    duplicate_updated_at: str = Field(max_length=80)


class ManagementIdentityResolution(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    expected_updated_at: str = Field(max_length=80)
    expected_scope_policy_version: str = Field(min_length=1, max_length=80)
    duplicate_ref: str = Field(min_length=1, max_length=2048)
    duplicate_updated_at: str = Field(max_length=80)


class IdentityReview(BaseModel):
    code: str
    detectedAt: str
    verifiedEmail: str
    relatedManagementRefs: list[str]


class UserDelete(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    expected_updated_at: str = Field(max_length=80)
    expected_scope_policy_version: str = Field(min_length=1, max_length=80)


class LabelCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=40)
    color: str

    @field_validator("color")
    @classmethod
    def _fixed_color(cls, value: str) -> str:
        color = str(value or "").strip().lower()
        if color not in LABEL_COLORS:
            raise ValueError("unsupported label color")
        return color


class LabelPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str | None = Field(default=None, min_length=1, max_length=40)
    color: str | None = None
    is_active: bool | None = None
    expected_updated_at: str = Field(default="", max_length=80)

    @field_validator("color")
    @classmethod
    def _fixed_optional_color(cls, value: str | None) -> str | None:
        if value is None:
            return None
        color = str(value).strip().lower()
        if color not in LABEL_COLORS:
            raise ValueError("unsupported label color")
        return color


class LabelDelete(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expected_updated_at: str = Field(default="", max_length=80)


class IapAction(BaseModel):
    email: str
    grant: bool
    state: Literal["pending", "running", "done", "failed", "superseded"]
    outcome: Literal[
        "granted", "already_granted", "already_conditional", "already_listed", "revoked", "already_absent"
    ] | None = None
    message: str | None = None


class IapSync(BaseModel):
    id: str
    state: Literal["pending", "running", "done", "failed", "superseded"]
    actions: list[IapAction]
    message: str | None = None
    retryReason: Literal["dispatch_unconfirmed", "no_recent_progress"] | None = None
    updatedAt: str | None = None


class UserView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    managementRef: str
    iapSync: IapSync | None = None
    registrationOutcome: Literal["already_registered", "already_inactive", "already_archived"] | None = None
    name: str
    email: str
    area: str
    areaKey: str
    workplace: str
    role: str
    department: str
    mrExperience: str
    employmentType: str
    hireYear: int | None
    team: str
    labelIds: list[str]
    isActive: bool
    isDeleted: bool
    deletedAt: str | None
    deletedBy: str
    identityBound: bool
    identityReview: IdentityReview | None = None
    replayPending: bool = False
    globalScopeEnabled: bool
    userMapScopeEnabled: bool
    scopePolicyVersion: str
    rosterIssues: list[str]
    updatedAt: str | None
    updatedBy: str


class UserListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    users: list[UserView]


class LabelView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    labelId: str
    name: str
    color: str
    usageCount: int
    isActive: bool
    labelIssues: list[str]
    updatedAt: str | None
    updatedBy: str


class LabelListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    labels: list[LabelView]


class ScopePreviewResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    globalScopeEnabled: bool
    userMapScopeEnabled: bool
    scopePolicyVersion: str


class ScopeChoices(BaseModel):
    active: ScopePreviewResponse
    inactive: ScopePreviewResponse


class ManagementMetadataResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    areas: list[str]
    workplaces: list[str]
    branchAreas: dict[str, str] = Field(default_factory=dict)
    iapRosterSyncEnabled: bool = False
    roles: list[ManagementRole]
    summaryRoles: list[str]
    departments: list[Department]
    retiredDepartments: list[Department] = Field(default_factory=list)
    scopeChoices: dict[ManagementRole, dict[Department, ScopeChoices]] = Field(default_factory=dict)
    scopePolicyVersion: str
    labelColors: list[str]


class ScopePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    role: ManagementRole
    department: Department
    is_active: bool = True
