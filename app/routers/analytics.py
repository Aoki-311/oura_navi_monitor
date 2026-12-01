from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query

from pydantic import ValidationError

from app.contracts.analytics import USER_SORT_PATTERN, UserFilters, ActivityResponse, ProductsResponse, EnvironmentResponse, TrendResponse, OverviewResponse, RegionsResponse, UserComparisonResponse, UserCoreResponse, UserDetailResponse, UsersResponse
from app.domain.analysis_scopes import SummaryCohort
from app.dependencies import get_analytics_service
from app.domain.user_identity import ROSTER_SEARCH_PATTERN
from app.security.auth import AdminIdentity, require_admin
from app.services.analytics_service import (
    AnalyticsService,
    AnalyticsSnapshotConflictError,
)
from app.settings import Settings, get_settings
from app.time_window import MetricsTimeWindow, TimeWindowValidationError, resolve_time_window

router = APIRouter(prefix="/api/analytics", tags=["analytics"])


def _snapshot_conflict(exc: AnalyticsSnapshotConflictError) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={
            "code": exc.code,
            "message": "公開済み分析スナップショットを一貫して確認できません。",
        },
    )


def analytics_window(
    *, settings: Settings, days: int, preset: str, start: str, end: str, as_of: str = ""
) -> MetricsTimeWindow:
    try:
        return resolve_time_window(
            settings=settings,
            days=days,
            preset=preset,
            start=start,
            end=end,
            as_of=as_of,
        )
    except TimeWindowValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/overview", response_model=OverviewResponse)
def overview(
    cohort: SummaryCohort = Query(default=SummaryCohort.ALL),
    days: int = Query(default=7, ge=1, le=365),
    preset: str = Query(default=""),
    start: str = Query(default=""),
    end: str = Query(default=""),
    as_of: str = Query(default="", max_length=80),
    area_key: str = Query(default="", max_length=80),
    _admin: AdminIdentity = Depends(require_admin),
    settings: Settings = Depends(get_settings),
    service: AnalyticsService = Depends(get_analytics_service),
) -> dict:
    window = analytics_window(settings=settings, days=days, preset=preset, start=start, end=end, as_of=as_of)
    try:
        return service.overview(window=window, area_key=area_key, cohort=cohort)
    except AnalyticsSnapshotConflictError as exc:
        raise _snapshot_conflict(exc) from exc


@router.get("/activity", response_model=ActivityResponse)
def activity(
    cohort: SummaryCohort = Query(default=SummaryCohort.ALL),
    days: int = Query(default=7, ge=1, le=365),
    preset: str = Query(default=""),
    start: str = Query(default=""),
    end: str = Query(default=""),
    as_of: str = Query(default="", max_length=80),
    area_key: str = Query(default="", max_length=80),
    _admin: AdminIdentity = Depends(require_admin),
    settings: Settings = Depends(get_settings),
    service: AnalyticsService = Depends(get_analytics_service),
) -> dict:
    window = analytics_window(settings=settings, days=days, preset=preset, start=start, end=end, as_of=as_of)
    try:
        return service.activity(window=window, area_key=area_key, cohort=cohort)
    except AnalyticsSnapshotConflictError as exc:
        raise _snapshot_conflict(exc) from exc


@router.get("/products", response_model=ProductsResponse)
def products(
    cohort: SummaryCohort = Query(default=SummaryCohort.ALL),
    days: int = Query(default=7, ge=1, le=365),
    preset: str = Query(default=""),
    start: str = Query(default=""),
    end: str = Query(default=""),
    as_of: str = Query(default="", max_length=80),
    area_key: str = Query(default="", max_length=80),
    _admin: AdminIdentity = Depends(require_admin),
    settings: Settings = Depends(get_settings),
    service: AnalyticsService = Depends(get_analytics_service),
) -> dict:
    window = analytics_window(settings=settings, days=days, preset=preset, start=start, end=end, as_of=as_of)
    try:
        return service.products(window=window, area_key=area_key, cohort=cohort)
    except AnalyticsSnapshotConflictError as exc:
        raise _snapshot_conflict(exc) from exc


@router.get("/environment", response_model=EnvironmentResponse)
def environment(
    cohort: SummaryCohort = Query(default=SummaryCohort.ALL),
    days: int = Query(default=7, ge=1, le=365),
    preset: str = Query(default=""),
    start: str = Query(default=""),
    end: str = Query(default=""),
    as_of: str = Query(default="", max_length=80),
    area_key: str = Query(default="", max_length=80),
    _admin: AdminIdentity = Depends(require_admin),
    settings: Settings = Depends(get_settings),
    service: AnalyticsService = Depends(get_analytics_service),
) -> dict:
    window = analytics_window(settings=settings, days=days, preset=preset, start=start, end=end, as_of=as_of)
    try:
        return service.environment(window=window, area_key=area_key, cohort=cohort)
    except AnalyticsSnapshotConflictError as exc:
        raise _snapshot_conflict(exc) from exc


@router.get("/trend", response_model=TrendResponse)
def trend(
    cohort: SummaryCohort = Query(default=SummaryCohort.ALL),
    days: int = Query(default=7, ge=1, le=365),
    preset: str = Query(default=""),
    start: str = Query(default=""),
    end: str = Query(default=""),
    as_of: str = Query(default="", max_length=80),
    area_key: str = Query(default="", max_length=80),
    _admin: AdminIdentity = Depends(require_admin),
    settings: Settings = Depends(get_settings),
    service: AnalyticsService = Depends(get_analytics_service),
) -> dict:
    window = analytics_window(settings=settings, days=days, preset=preset, start=start, end=end, as_of=as_of)
    try:
        return service.trend(window=window, area_key=area_key, cohort=cohort)
    except AnalyticsSnapshotConflictError as exc:
        raise _snapshot_conflict(exc) from exc


@router.get("/regions", response_model=RegionsResponse)
def regions(
    cohort: SummaryCohort = Query(default=SummaryCohort.ALL),
    days: int = Query(default=7, ge=1, le=365),
    preset: str = Query(default=""),
    start: str = Query(default=""),
    end: str = Query(default=""),
    as_of: str = Query(default="", max_length=80),
    _admin: AdminIdentity = Depends(require_admin),
    settings: Settings = Depends(get_settings),
    service: AnalyticsService = Depends(get_analytics_service),
) -> dict:
    window = analytics_window(settings=settings, days=days, preset=preset, start=start, end=end, as_of=as_of)
    try:
        return service.regions(window=window, cohort=cohort)
    except AnalyticsSnapshotConflictError as exc:
        raise _snapshot_conflict(exc) from exc


def user_filters(filters: str = Query(default="{}", max_length=12000)) -> UserFilters:
    try:
        return UserFilters.model_validate_json(filters)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="一覧の絞り込み条件が不正です。") from exc


@router.get("/users", response_model=UsersResponse)
def users(
    days: int = Query(default=30, ge=1, le=365),
    preset: str = Query(default=""),
    start: str = Query(default=""),
    end: str = Query(default=""),
    as_of: str = Query(default="", max_length=80),
    q: str = Query(default="", pattern=ROSTER_SEARCH_PATTERN),
    area_key: str = Query(default="", max_length=80),
    activity: str = Query(default="", pattern="^(|high|middle|low|dormant|unused)$"),
    sort: str = Query(default="last_desc", pattern=USER_SORT_PATTERN),
    filters: UserFilters = Depends(user_filters),
    _admin: AdminIdentity = Depends(require_admin),
    settings: Settings = Depends(get_settings),
    service: AnalyticsService = Depends(get_analytics_service),
) -> dict:
    window = analytics_window(settings=settings, days=days, preset=preset, start=start, end=end, as_of=as_of)
    try:
        return service.users(q=q, area_key=area_key, activity=activity, sort=sort, filters=filters, window=window)
    except AnalyticsSnapshotConflictError as exc:
        raise _snapshot_conflict(exc) from exc


@router.get("/overview/users", response_model=UsersResponse)
def overview_users(
    cohort: SummaryCohort = Query(default=SummaryCohort.ALL),
    days: int = Query(default=30, ge=1, le=365),
    preset: str = Query(default=""),
    start: str = Query(default=""),
    end: str = Query(default=""),
    as_of: str = Query(default="", max_length=80),
    q: str = Query(default="", pattern=ROSTER_SEARCH_PATTERN),
    area_key: str = Query(default="", max_length=80),
    activity: str = Query(default="", pattern="^(|high|middle|low|dormant|unused)$"),
    sort: str = Query(default="last_desc", pattern=USER_SORT_PATTERN),
    filters: UserFilters = Depends(user_filters),
    _admin: AdminIdentity = Depends(require_admin),
    settings: Settings = Depends(get_settings),
    service: AnalyticsService = Depends(get_analytics_service),
) -> dict:
    window = analytics_window(settings=settings, days=days, preset=preset, start=start, end=end, as_of=as_of)
    try:
        return service.overview_users(
            cohort=cohort,
            q=q,
            area_key=area_key,
            activity=activity,
            sort=sort,
            filters=filters,
            window=window,
        )
    except AnalyticsSnapshotConflictError as exc:
        raise _snapshot_conflict(exc) from exc


@router.get("/users/{roster_id}", response_model=UserDetailResponse | UserCoreResponse)
def user_detail(
    roster_id: str,
    defer_comparisons: bool = Query(default=False),
    days: int = Query(default=30, ge=1, le=365),
    preset: str = Query(default=""),
    start: str = Query(default=""),
    end: str = Query(default=""),
    as_of: str = Query(default="", max_length=80),
    _admin: AdminIdentity = Depends(require_admin),
    settings: Settings = Depends(get_settings),
    service: AnalyticsService = Depends(get_analytics_service),
) -> dict:
    window = analytics_window(settings=settings, days=days, preset=preset, start=start, end=end, as_of=as_of)
    try:
        return service.user_detail(roster_id, window=window, defer_comparisons=defer_comparisons)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="user not found") from exc
    except AnalyticsSnapshotConflictError as exc:
        raise _snapshot_conflict(exc) from exc

@router.get("/users/{roster_id}/comparisons", response_model=UserComparisonResponse)
def user_comparisons(
    roster_id: str,
    published_run: str = Query(min_length=1, max_length=200),
    news_published_run: str = Query(default="", max_length=200),
    days: int = Query(default=30, ge=1, le=365),
    preset: str = Query(default=""),
    start: str = Query(default=""),
    end: str = Query(default=""),
    as_of: str = Query(default="", max_length=80),
    _admin: AdminIdentity = Depends(require_admin),
    settings: Settings = Depends(get_settings),
    service: AnalyticsService = Depends(get_analytics_service),
) -> dict:
    window = analytics_window(settings=settings, days=days, preset=preset, start=start, end=end, as_of=as_of)
    try:
        return service.user_comparisons(roster_id, window=window, expected_run=published_run,
                                        expected_news_run=news_published_run)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="user not found") from exc
    except AnalyticsSnapshotConflictError as exc:
        raise _snapshot_conflict(exc) from exc
