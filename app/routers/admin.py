from __future__ import annotations

from datetime import datetime
from io import BytesIO
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from starlette.concurrency import run_in_threadpool

from app.contracts.admin import (
    LABEL_COLORS,
    HistoryReplayRequest,
    IdentityResolution,
    IapSync,
    LabelCreate,
    LabelDelete,
    LabelListResponse,
    LabelPatch,
    LabelView,
    ManagementIdentityResolution,
    ManagementMetadataResponse,
    ScopePreviewRequest,
    ScopePreviewResponse,
    UserCreate,
    UserDelete,
    UserListResponse,
    UserPatch,
    UserView,
)
from app.dependencies import get_analytics_repository, get_user_directory_repository, get_user_management_service
from app.domain.person_data_status import person_data_status
from app.domain.management_errors import ManagementError
from app.domain.analysis_scopes import SCOPE_POLICY_VERSION
from app.domain.roster_values import display_workplace
from app.domain.label_records import (
    CanonicalLabelRecord,
    read_canonical_label,
    read_canonical_label_collection,
)
from app.security.management_refs import ManagementRefs, management_refs
from app.security.auth import AdminIdentity, require_admin
from app.domain.roster_records import (
    CanonicalRosterRecord,
    read_canonical_roster,
    read_canonical_roster_collection,
)
from app.services.user_bulk_import import (
    MAX_IMPORT_BYTES,
    MAX_IMPORT_ROWS,
    apply_bulk_import,
    build_import_template_xlsx,
    preview_bulk_import,
)
from app.services.user_management import UserManagementService

router = APIRouter(prefix="/api/admin", tags=["admin"])


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def _user_payload(
    value: dict[str, Any] | CanonicalRosterRecord, refs: ManagementRefs,
) -> dict[str, Any]:
    record = (
        value
        if isinstance(value, CanonicalRosterRecord)
        else read_canonical_roster(value)
    )
    value = record.value
    review = value.get("identity_review")
    if review and not (isinstance(review, dict) and isinstance(review.get("code"), str)):
        review = {"code": "invalid_identity_metadata"}

    evaluation = record.evaluation
    return {
        "managementRef": refs.encode(str(value.get("roster_id") or "")),
        "name": str(value.get("name") or ""),
        "email": str(value.get("email") or ""),
        "area": str(value.get("area") or ""),
        "areaKey": str(value.get("area_key") or ""),
        "workplace": display_workplace(value.get("workplace")),
        "role": evaluation.normalized_role,
        "department": str(value.get("department") or ""),
        "employmentType": value["employment_type"],
        "hireYear": value["hire_year"],
        "mrExperience": value.get("mr_experience") or "-",
        "team": value.get("team") or "",
        "labelIds": list(value.get("label_ids") or []),
        "isActive": bool(value.get("is_active")),
        "isDeleted": value.get("is_deleted") is True,
        "deletedAt": _iso(value.get("deleted_at")),
        "deletedBy": str(value.get("deleted_by") or ""),
        "identityBound": bool(
            str(value.get("chat_user_id") or "").strip()
            or str(value.get("user_id") or "").strip()
        ),
        "identityReview": {"code": review["code"], "detectedAt": str(_iso(review.get("detected_at")) or ""),
                           "verifiedEmail": str(review.get("verified_email") or ""),
                           "relatedManagementRefs": [refs.encode(rid) for rid in review["related_roster_ids"] if isinstance(rid, str) and rid]
                           if isinstance(review.get("related_roster_ids"), list) else []} if review else None,
        "replayPending": bool(value.get("identity_replay_pending")),
        "globalScopeEnabled": bool(
            record.analytics_eligible and evaluation.membership.global_enabled
        ),
        "userMapScopeEnabled": bool(
            record.analytics_eligible and evaluation.membership.user_map_enabled
        ),
        "scopePolicyVersion": SCOPE_POLICY_VERSION,
        "rosterIssues": list(record.issues),
        "updatedAt": _iso(value.get("updated_at")),
        "updatedBy": value.get("updated_by") or "",
    }


def _label_payload(
    value: dict[str, Any] | CanonicalLabelRecord,
) -> dict[str, Any]:
    record = (
        value
        if isinstance(value, CanonicalLabelRecord)
        else read_canonical_label(value)
    )
    value = record.value
    return {
        "labelId": value.get("label_id"),
        "name": value.get("name"),
        "color": value.get("color"),
        "usageCount": int(value.get("usage_count") or 0),
        "isActive": bool(value.get("is_active")),
        "labelIssues": list(record.issues),
        "updatedAt": _iso(value.get("updated_at")),
        "updatedBy": value.get("updated_by") or "",
    }


def _post_write_user_record(
    service: UserManagementService,
    stored: dict[str, Any],
) -> CanonicalRosterRecord:
    """Resolve a mutation response only from the post-write full snapshot."""

    target_id = str(
        stored.get("_document_id") or stored.get("roster_id") or ""
    ).strip()
    if not target_id:
        raise ManagementError(
            "readback_conflict",
            "written user has no stable roster id",
        )
    try:
        records = read_canonical_roster_collection(
            service.list_users(include_inactive=True, include_deleted=True)
        )
    except Exception as exc:
        raise ManagementError(
            "readback_conflict",
            "could not read the post-write roster snapshot",
        ) from exc
    matches = [
        record
        for record in records
        if str(record.document_id or record.value.get("roster_id") or "")
        == target_id
    ]
    if len(matches) != 1:
        raise ManagementError(
            "readback_conflict",
            "post-write roster snapshot did not contain one target record",
        )
    return matches[0]


def _post_write_label_record(
    service: UserManagementService,
    stored: dict[str, Any],
) -> CanonicalLabelRecord:
    """Resolve a label mutation from the full canonical post-write catalog."""

    target_id = str(
        stored.get("_document_id") or stored.get("label_id") or ""
    ).strip()
    if not target_id:
        raise ManagementError(
            "readback_conflict",
            "written label has no stable label id",
        )
    try:
        records = read_canonical_label_collection(
            service.list_labels(include_inactive=True)
        )
    except Exception as exc:
        raise ManagementError(
            "readback_conflict",
            "could not read the post-write label snapshot",
        ) from exc
    matches = [
        record
        for record in records
        if str(record.document_id or record.value.get("label_id") or "")
        == target_id
    ]
    if len(matches) != 1:
        raise ManagementError(
            "readback_conflict",
            "post-write label snapshot did not contain one target record",
        )
    return matches[0]


def _translated(exc: Exception) -> HTTPException:
    if isinstance(exc, KeyError):
        return HTTPException(
            status_code=404,
            detail={"code": "not_found", "message": "対象のデータが見つかりません。"},
        )
    if isinstance(exc, ManagementError):
        if exc.code == "iap_job_unavailable":
            return HTTPException(status_code=503, detail={"code": exc.code, "message": str(exc)})
        status_code = 409 if exc.code in {
            "verified_identity_conflict",
            "bound_email",
            "duplicate_email",
            "duplicate_identity",
            "duplicate_label",
            "label_in_use",
            "readback_conflict",
            "scope_policy_conflict",
            "update_conflict",
            "user_deleted",
        } else 422
        return HTTPException(
            status_code=status_code,
            detail={"code": exc.code, "message": str(exc)},
        )
    return HTTPException(
        status_code=422,
        detail={"code": "invalid_request", "message": str(exc)},
    )


@router.get("/users", response_model=UserListResponse)
def list_users(
    include_inactive: bool = Query(default=True),
    include_deleted: bool = Query(default=False),
    refs: ManagementRefs = Depends(management_refs),
    service: UserManagementService = Depends(get_user_management_service),
) -> dict[str, Any]:
    records = read_canonical_roster_collection(
        service.list_users(include_inactive=include_inactive, include_deleted=include_deleted)
    )
    operation_ids = {record.value["iap_operation"] for record in records if record.value.get("iap_operation")}
    operations = service.latest_iap(operation_ids) if operation_ids else {}
    return {"users": [{**_user_payload(record, refs), "iapSync": operations.get(record.value.get("iap_operation"))}
                      for record in records]}


class BulkImportApplyRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rowNumber: int = Field(ge=1)
    action: Literal["create", "update"]
    name: str = Field(min_length=1, max_length=120)
    email: str = Field(min_length=3, max_length=254)
    area: str = Field(min_length=1, max_length=80)
    workplace: str = Field(min_length=1, max_length=80)
    role: str = Field(min_length=1, max_length=80)
    department: str = Field(min_length=1, max_length=80)
    mrExperience: str = Field(default="-", max_length=80)
    team: str = Field(default="", max_length=120)
    hireYear: int | None = Field(default=None, strict=True, ge=1000, le=9999)
    expectedUpdatedAt: str = Field(default="", max_length=80)


class BulkImportApplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmed: StrictBool
    updateExisting: StrictBool = False
    expectedScopePolicyVersion: str = Field(min_length=1, max_length=80)
    rows: list[BulkImportApplyRow] = Field(min_length=1, max_length=MAX_IMPORT_ROWS)


@router.get("/users/import-template")
def download_user_import_template(_admin: AdminIdentity = Depends(require_admin)) -> Response:
    payload = build_import_template_xlsx()
    return Response(
        content=payload,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": 'attachment; filename="oura_navi_users_template.xlsx"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/users/import-preview")
async def preview_user_bulk_import(
    request: Request,
    filename: str = Query(min_length=1, max_length=255),
    update_existing: bool = Query(default=False),
    _admin: AdminIdentity = Depends(require_admin),
    service: UserManagementService = Depends(get_user_management_service),
) -> dict[str, Any]:
    length = request.headers.get("content-length")
    if length and (len(length) > 12 or not length.isdecimal() or int(length) > MAX_IMPORT_BYTES):
        raise HTTPException(
            status_code=413,
            detail={"code": "file_too_large", "message": "ファイルサイズは 5 MB 以下にしてください。"},
        )
    with BytesIO() as buf:
        async for chunk in request.stream():
            if buf.tell() + len(chunk) > MAX_IMPORT_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail={"code": "file_too_large", "message": "ファイルサイズは 5 MB 以下にしてください。"},
                )
            buf.write(chunk)
        data = buf.getvalue()
    try:
        return await run_in_threadpool(
            preview_bulk_import,
            service,
            filename=filename,
            data=data,
            update_existing=update_existing,
        )
    except (ValueError, ManagementError) as exc:
        raise _translated(exc) from exc


@router.post("/users/import-apply")
def apply_user_bulk_import(
    body: BulkImportApplyRequest,
    admin: AdminIdentity = Depends(require_admin),
    service: UserManagementService = Depends(get_user_management_service),
) -> dict[str, Any]:
    if not body.confirmed:
        raise HTTPException(
            status_code=400,
            detail={"code": "confirmation_required", "message": "インポート内容を確認してから実行してください。"},
        )
    try:
        return apply_bulk_import(
            service,
            actor=admin.email,
            rows=[row.model_dump() for row in body.rows],
            update_existing=body.updateExisting,
            expected_scope_policy_version=body.expectedScopePolicyVersion,
        )
    except (KeyError, ValueError, ManagementError) as exc:
        raise _translated(exc) from exc


_REPLAY_DISPLAY_FIELDS = (
    "state", "from", "through", "canonicalCount", "fallbackCount", "rawCount",
    "quarantinedCount", "rawPartitionCoverage", "deliveryThrough", "deliveryHorizon",
    "reason", "unavailableFields",
)


def _replay_progress(progress):
    if not isinstance(progress, dict):
        return {}
    return {field: progress[field] for field in _REPLAY_DISPLAY_FIELDS if field in progress}


def _replay_payload(row, refs):
    return {
        **{field: row[field] for field in ("requestId", "source", "startDate", "endDate", "startAt", "endAt", "state", "createdAt") if field in row},
        "managementRef": refs.encode(row["rosterId"]),
        "progress": _replay_progress(row.get("progress")),
    }


@router.post("/users/{management_ref}/history-replays", status_code=202)
def schedule_history_replay(management_ref: str, payload: HistoryReplayRequest,
                            admin: AdminIdentity = Depends(require_admin),
                            refs: ManagementRefs = Depends(management_refs),
                            directory=Depends(get_user_directory_repository)):
    roster_id = refs.resolve(management_ref)
    try:
        result = directory.enqueue_history_replay(roster_id, payload, admin.email)
        return _replay_payload(result, refs)
    except (ValueError, KeyError) as exc:
        raise _translated(exc) from exc


@router.get("/users/{management_ref}/history-replays")
def list_history_replays(management_ref: str, before: UUID | None = None,
                         refs: ManagementRefs = Depends(management_refs),
                         directory=Depends(get_user_directory_repository)):
    roster_id = refs.resolve(management_ref)
    if directory.get_user(roster_id) is None:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません。")
    try:
        rows = directory.history_replays(roster_id, before=before, limit=51)
    except ValueError as exc:
        raise _translated(exc) from exc
    return {"requests": [_replay_payload(row, refs) for row in rows[:50]],
            "nextCursor": rows[49]["requestId"] if len(rows) > 50 else None}


@router.get("/metadata", response_model=ManagementMetadataResponse)
def management_metadata(
    _admin: AdminIdentity = Depends(require_admin),
    service: UserManagementService = Depends(get_user_management_service),
) -> dict[str, Any]:
    metadata = service.metadata()
    return {**metadata, "labelColors": sorted(LABEL_COLORS)}


@router.get("/person-data-status")
def get_person_data_status(
    _admin: AdminIdentity = Depends(require_admin),
    directory=Depends(get_user_directory_repository),
    analytics=Depends(get_analytics_repository),
) -> dict[str, Any]:
    users = directory.list_users(include_inactive=True, include_deleted=True)
    roots, states, source_profile = directory.connection_roots()
    publications = {family: analytics.published_person_activity(family) for family in ("chat", "news")}
    result = person_data_status(users, roots, states, publications, source_profile)
    for person in result["people"]:
        person.pop("rosterId")
        person["replay"] = {family: _replay_progress(progress) for family, progress in person["replay"].items()
                            if family in {"chat", "news"}}
    return result


@router.post("/scope-preview", response_model=ScopePreviewResponse)
def scope_preview(
    payload: ScopePreviewRequest,
    _admin: AdminIdentity = Depends(require_admin),
    service: UserManagementService = Depends(get_user_management_service),
) -> dict[str, Any]:
    return service.scope_preview(
        role=payload.role,
        department=payload.department,
        is_active=payload.is_active,
    )


@router.post("/users", status_code=status.HTTP_201_CREATED, response_model=UserView)
def create_user(payload: UserCreate, response: Response, admin: AdminIdentity = Depends(require_admin), refs: ManagementRefs = Depends(management_refs), service: UserManagementService = Depends(get_user_management_service)) -> dict[str, Any]:
    try:
        stored = service.create_user(payload, actor=admin.email)
        if stored.get("registrationOutcome"):
            response.status_code = status.HTTP_200_OK
        return {**_user_payload(_post_write_user_record(service, stored), refs), "iapSync": stored.get("iapSync"),
                "registrationOutcome": stored.get("registrationOutcome")}
    except (KeyError, ValueError) as exc:
        raise _translated(exc) from exc


@router.patch("/users/{management_ref}", response_model=UserView)
def update_user(management_ref: str, payload: UserPatch, admin: AdminIdentity = Depends(require_admin), refs: ManagementRefs = Depends(management_refs), service: UserManagementService = Depends(get_user_management_service)) -> dict[str, Any]:
    try:
        stored = service.update_user(refs.resolve(management_ref), payload, actor=admin.email)
        return {**_user_payload(_post_write_user_record(service, stored), refs), "iapSync": stored.get("iapSync")}
    except (KeyError, ValueError) as exc:
        raise _translated(exc) from exc


@router.post("/users/{management_ref}/resolve-identity", response_model=UserView)
def resolve_identity(management_ref: str, payload: ManagementIdentityResolution, admin: AdminIdentity = Depends(require_admin),
                     refs: ManagementRefs = Depends(management_refs), service: UserManagementService = Depends(get_user_management_service)) -> dict[str, Any]:
    try:
        request = IdentityResolution(**payload.model_dump(exclude={"duplicate_ref"}),
                                     duplicate_roster_id=refs.resolve(payload.duplicate_ref))
        stored = service.resolve_identity(refs.resolve(management_ref), request, actor=admin.email)
        return {**_user_payload(_post_write_user_record(service, stored), refs), "iapSync": stored.get("iapSync")}
    except (KeyError, ValueError) as exc:
        raise _translated(exc) from exc


@router.delete("/users/{management_ref}", response_model=UserView)
def delete_user(management_ref: str, payload: UserDelete, admin: AdminIdentity = Depends(require_admin), refs: ManagementRefs = Depends(management_refs), service: UserManagementService = Depends(get_user_management_service)) -> dict[str, Any]:
    try:
        stored = service.delete_user(refs.resolve(management_ref), payload, actor=admin.email)
        return {**_user_payload(_post_write_user_record(service, stored), refs), "iapSync": stored.get("iapSync")}
    except (KeyError, ValueError) as exc:
        raise _translated(exc) from exc


@router.get("/iap-sync")
def open_iap_operations(open_only: bool = True, _admin: AdminIdentity = Depends(require_admin),
                        service: UserManagementService = Depends(get_user_management_service)):
    return {"operations": service.iap_operations(open_only=open_only)}


@router.get("/iap-sync/{operation_id}", response_model=IapSync)
def iap_operation(operation_id: str = Path(pattern=r"^[0-9a-f]{32}$"),
                  _admin: AdminIdentity = Depends(require_admin),
                  service: UserManagementService = Depends(get_user_management_service)):
    try:
        return service.iap_operation(operation_id)
    except KeyError as exc:
        raise _translated(exc) from exc


@router.post("/iap-sync/{operation_id}/retry", response_model=IapSync)
def retry_iap_operation(operation_id: str = Path(pattern=r"^[0-9a-f]{32}$"),
                        _admin: AdminIdentity = Depends(require_admin),
                        service: UserManagementService = Depends(get_user_management_service)):
    try:
        return service.iap_operation(operation_id, retry=True)
    except (KeyError, ManagementError) as exc:
        raise _translated(exc) from exc


@router.get("/labels", response_model=LabelListResponse)
def list_labels(include_inactive: bool = Query(default=True), _admin: AdminIdentity = Depends(require_admin), service: UserManagementService = Depends(get_user_management_service)) -> dict[str, Any]:
    records = read_canonical_label_collection(
        service.list_labels(include_inactive=include_inactive)
    )
    return {"labels": [_label_payload(record) for record in records]}


@router.post("/labels", status_code=status.HTTP_201_CREATED, response_model=LabelView)
def create_label(payload: LabelCreate, admin: AdminIdentity = Depends(require_admin), service: UserManagementService = Depends(get_user_management_service)) -> dict[str, Any]:
    try:
        stored = service.create_label(payload, actor=admin.email)
        return _label_payload(_post_write_label_record(service, stored))
    except (KeyError, ValueError) as exc:
        raise _translated(exc) from exc


@router.patch("/labels/{label_id}", response_model=LabelView)
def update_label(label_id: str, payload: LabelPatch, admin: AdminIdentity = Depends(require_admin), service: UserManagementService = Depends(get_user_management_service)) -> dict[str, Any]:
    try:
        stored = service.update_label(label_id, payload, actor=admin.email)
        return _label_payload(_post_write_label_record(service, stored))
    except (KeyError, ValueError) as exc:
        raise _translated(exc) from exc


@router.delete("/labels/{label_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_label(label_id: str, payload: LabelDelete, admin: AdminIdentity = Depends(require_admin), service: UserManagementService = Depends(get_user_management_service)) -> Response:
    try:
        service.delete_label(
            label_id,
            actor=admin.email,
            expected_updated_at=payload.expected_updated_at,
        )
    except (KeyError, ValueError) as exc:
        raise _translated(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)
