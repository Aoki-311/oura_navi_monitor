from __future__ import annotations

from collections.abc import Callable
from functools import lru_cache

from fastapi import HTTPException

from app.repositories.analytics_repository import AnalyticsRepository
from app.repositories.conversation_history import ConversationHistoryRepository
from app.repositories.export_jobs import ExportJobRepository
from app.repositories.pipeline_repository import PipelineRepository
from app.repositories.user_directory import UserDirectoryRepository
from app.services.analytics_service import AnalyticsService
from app.services.user_management import UserManagementService
from app.settings import get_settings


@lru_cache(maxsize=1)
def get_analytics_repository() -> AnalyticsRepository:
    return AnalyticsRepository(get_settings())


@lru_cache(maxsize=1)
def get_pipeline_repository() -> PipelineRepository:
    return PipelineRepository(get_settings())


@lru_cache(maxsize=1)
def get_user_directory_repository() -> UserDirectoryRepository:
    return UserDirectoryRepository(get_settings())


@lru_cache(maxsize=1)
def get_conversation_history_repository() -> ConversationHistoryRepository:
    return ConversationHistoryRepository(get_settings())


def get_export_history_factory() -> Callable[[], ConversationHistoryRepository]:
    """Only a log export with message columns needs a chat reader."""
    return get_conversation_history_repository


@lru_cache(maxsize=1)
def get_export_job_repository() -> ExportJobRepository:
    return ExportJobRepository(get_settings())


@lru_cache(maxsize=1)
def get_user_management_service() -> UserManagementService:
    from app.iap_warm_dispatch import WarmIapDispatcher
    from app.jobs.iap_access import verify_iap_job_ready, web_dispatcher
    settings = get_settings()
    try:
        wake = web_dispatcher(settings)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail={"code": "iap_job_unavailable", "message": str(exc)}) from exc
    readiness = None
    if wake:
        readiness = wake.check_ready if isinstance(wake, WarmIapDispatcher) else verify_iap_job_ready
    return UserManagementService(
        directory=get_user_directory_repository(),
        audit_retention_days=settings.monitor_admin_change_retention_days,
        iap_wake=wake,
        iap_readiness=readiness,
    )


@lru_cache(maxsize=1)
def get_analytics_service() -> AnalyticsService:
    return AnalyticsService(
        analytics=get_analytics_repository(),
        pipeline=get_pipeline_repository(),
        directory=get_user_directory_repository(),
        settings=get_settings(),
    )


def clear_dependency_caches() -> None:
    get_analytics_service.cache_clear()
    get_user_management_service.cache_clear()
    get_conversation_history_repository.cache_clear()
    get_export_job_repository.cache_clear()
    get_user_directory_repository.cache_clear()
    get_pipeline_repository.cache_clear()
    get_analytics_repository.cache_clear()
