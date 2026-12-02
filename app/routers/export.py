from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import secrets
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

import requests
from google.api_core import exceptions as google_errors
from google.api_core.exceptions import GoogleAPICallError
from google.auth.exceptions import GoogleAuthError

from fastapi import APIRouter, Body, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.analysis_scopes import AnalysisScope, display_department, display_employment
from app.domain.user_log_columns import USER_LOG_COLUMNS
from app.domain.report_columns import DETAIL_COLUMNS, SUMMARY_COLUMNS, column_choices, validate_columns
from app.domain.message_modes import MODE_LABELS, UNKNOWN_MODE_LABEL
from app.contracts.analytics import USER_SORT_PATTERN, DistributionRow, UserFilters, UserDetailResponse, UsersResponse
from app.csv_safety import safe_csv_cell
from app.export_download import CSV_PRIVACY_VERSION, download_filename, download_response, download_row_count
from app.dependencies import get_analytics_service, get_export_history_factory, get_export_job_repository
from app.repositories.conversation_history import ConversationHistoryRepository
from app.repositories.export_files import ExportStorageUnavailable
from app.repositories.export_jobs import ExportJobRepository
from app.domain.user_identity import ROSTER_SEARCH_PATTERN
from app.security.auth import AdminIdentity, require_admin
from app.services.analytics_service import (
    AnalyticsService,
    AnalyticsSnapshotConflictError,
)
from app.settings import Settings, get_settings
from app.time_window import TimeWindowValidationError, partial_local_days, resolve_time_window

router = APIRouter(prefix="/api/export", tags=["export"])


class _ExportSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rosterId: str = Field(default="", max_length=80)
    preset: str = Field(default="")
    q: str = Field(default="", pattern=ROSTER_SEARCH_PATTERN)
    cohort: Literal["all", "dm", "hcs", "block"] = "all"
    areaKey: str = Field(default="", max_length=80)
    activity: str = Field(default="", pattern="^(|high|middle|low|dormant|unused)$")
    sort: str = Field(default="last_desc", pattern=USER_SORT_PATTERN)
    filters: UserFilters = Field(default_factory=UserFilters)
    expectedNewsPublishedRunId: str | None = Field(default=None, max_length=160)
    expectedPublishedRunId: str = Field(min_length=1, max_length=160)
    expectedRosterFingerprint: str = Field(min_length=1, max_length=160)
    expectedContentFingerprint: str = Field(min_length=1, max_length=160)
    expectedUsageFingerprint: str = Field(default="", pattern=r"^(?:[a-f0-9]{64})?$")
    expectedScopePolicyVersion: str = Field(min_length=1, max_length=80)
    idempotencyKey: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")


class ExportJobRequest(_ExportSelection):
    kind: Literal["overview_users", "user_detail"]
    columns: list[str] | None = Field(default=None, min_length=1, max_length=64)
    expectedWindowStart: str = Field(min_length=1, max_length=80)
    expectedWindowEnd: str = Field(min_length=1, max_length=80)
    expectedWindowTimezone: str = Field(min_length=1, max_length=80)

    @model_validator(mode="after")
    def _detail_requires_roster(self) -> "ExportJobRequest":
        if self.kind == "user_detail" and not self.rosterId:
            raise ValueError("rosterId is required for user_detail")
        if self.columns is not None:
            validate_columns(self.kind, self.columns)
        return self


class UserLogExportRequest(_ExportSelection):
    kind: Literal["user_logs"]
    selectionWindowStart: str = Field(default="", max_length=80)
    selectionWindowEnd: str = Field(default="", max_length=80)
    startDate: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    endDate: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    columns: list[str] = Field(default_factory=lambda: list(USER_LOG_COLUMNS),
                               min_length=1, max_length=len(USER_LOG_COLUMNS))

    @model_validator(mode="after")
    def _validate_selection(self) -> "UserLogExportRequest":
        if bool(self.selectionWindowStart) != bool(self.selectionWindowEnd):
            raise ValueError("画面の集計期間を確認してください。")
        if len(set(self.columns)) != len(self.columns) or any(key not in USER_LOG_COLUMNS for key in self.columns):
            raise ValueError("出力項目には一覧から異なる項目を選んでください。")
        start, end = date.fromisoformat(self.startDate), date.fromisoformat(self.endDate)
        if start > end or end > datetime.now(ZoneInfo("Asia/Tokyo")).date():
            raise ValueError("開始日から今日までの範囲で終了日を指定してください。")
        return self


class ExportJobResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    jobId: str
    status: Literal["ready"]
    filename: str
    rowCount: int
    expiresAt: str
    downloadUrl: str
    emptyNotice: str = ""


_FRESHNESS_LABELS = {"fresh": "更新済み", "stale": "更新遅延", "unknown": "更新状態不明"}

_MEASUREMENT_LABELS = {
    "measured": "計測済み",
    "partial": "一部計測",
    "not_measured": "未計測",
    "no_usage": "利用なし",
}
_MEASUREMENT_REASON_LABELS = {
    "complete": "対象データを全件計測",
    "no_usage": "対象データなし",
    "population_without_usage": "期間内に利用がない対象者を含む",
    "historical_unavailable": "過去データに項目なし",
    "current_data_gap": "現行データの記録欠落",
    "mixed_history_and_current_gap": "過去未記録と現行欠落が混在",
    "mixed_no_usage_and_data_gap": "期間内未利用と記録欠落が混在",
}


def _csv_cell(value: object) -> str:
    return safe_csv_cell(value)


def _csv_text(headers: Sequence[str], rows: Iterable[list[object]], columns: list[str] | None = None) -> str:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    indices = [headers.index(key) for key in columns] if columns is not None else range(len(headers))
    writer.writerow([_csv_cell(headers[index]) for index in indices])
    writer.writerows([_csv_cell(row[index]) for index in indices] for row in rows)
    return "\ufeff" + stream.getvalue()


def _percent(value: object) -> str:
    return "" if value is None else f"{float(value) * 100:.1f}%"


def _safe_filename(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    cleaned = re.sub(r"[^0-9A-Za-z_.\-\u3040-\u30ff\u3400-\u9fff]+", "_", normalized)
    cleaned = cleaned.strip("._")
    return (cleaned or "monitor_export")[:160] + ("" if cleaned.endswith(".csv") else ".csv")


def _report_filename(prefix, window, *, row_count: int, data_through: str | None) -> str:
    # Windows have an exclusive end; a 00:00 end belongs to the preceding report day.
    jst = ZoneInfo("Asia/Tokyo")
    start = window.start_utc.astimezone(jst).date()
    end = (window.end_utc - timedelta(microseconds=1)).astimezone(jst).date()
    suffix = ""
    if not row_count:
        through = datetime.fromisoformat(data_through.replace("Z", "+00:00")) if data_through else None
        cutoff = through.astimezone(jst).strftime("%Y%m%dT%H%M%S") if through else "unknown"
        suffix = f"_0rows_asof-{cutoff}"
    return _safe_filename(f"{prefix}_{start}_{end}{suffix}_JST.csv")


def _measurement_fields(
    value: object,
    state: str,
    reason: str,
    measured: int,
    total: int,
) -> list[object]:
    return [
        value,
        state,
        _MEASUREMENT_LABELS[state],
        reason,
        _MEASUREMENT_REASON_LABELS[reason],
        measured,
        total,
    ]


def _assert_snapshot(
    *,
    actual_run: str,
    actual_news_run: str,
    actual_roster: str,
    actual_content: str,
    actual_usage: str = "",
    actual_policy: str,
    actual_window_start: str,
    actual_window_end: str,
    actual_window_timezone: str,
    request: ExportJobRequest,
) -> None:
    if (
        actual_run != request.expectedPublishedRunId
        or (request.expectedNewsPublishedRunId is not None and actual_news_run != request.expectedNewsPublishedRunId)
        or actual_roster != request.expectedRosterFingerprint
        or actual_content != request.expectedContentFingerprint
        or (request.expectedUsageFingerprint and actual_usage != request.expectedUsageFingerprint)
        or actual_policy != request.expectedScopePolicyVersion
        or actual_window_start != request.expectedWindowStart
        or actual_window_end != request.expectedWindowEnd
        or actual_window_timezone != request.expectedWindowTimezone
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "snapshot_changed",
                "message": "画面のデータ版が更新されました。再読込してからCSVを作成してください。",
            },
        )


def _validated_export_payload(
    model: type[UsersResponse] | type[UserDetailResponse],
    raw: Any,
) -> UsersResponse | UserDetailResponse:
    diagnostics = raw.get("contentDiagnostics") if isinstance(raw, dict) else None
    issues = diagnostics.get("issues") if isinstance(diagnostics, dict) else None
    roster_isolated_count = (
        diagnostics.get("rosterIsolatedCount")
        if isinstance(diagnostics, dict)
        else None
    )
    counts = diagnostics.get("rosterIssueCounts") if isinstance(diagnostics, dict) else None
    counts_valid = isinstance(counts, dict) and all(
        isinstance(key, str) and key and type(value) is int and value > 0
        for key, value in counts.items()
    )
    # These files contain usage and roster metrics. Only independently identified
    # catalog issues can be omitted when checking the scope of those metrics.
    labels = diagnostics.get("labelIssues", []) if isinstance(diagnostics, dict) else []
    label_status = diagnostics.get("labelCatalogStatus") if isinstance(diagnostics, dict) else None
    label_only = (
        isinstance(labels, list)
        and all(isinstance(issue, str) and issue and not issue.startswith("roster_") for issue in labels)
        and ((label_status == "available" and not labels)
             or (label_status in ("partial", "unavailable") and bool(labels)))
    )
    scope_valid = (
        isinstance(diagnostics, dict) and counts_valid
        and type(roster_isolated_count) is int
        and (
            (diagnostics.get("rosterStatus") == "available" and roster_isolated_count == 0 and not counts)
            or (diagnostics.get("rosterStatus") == "partial" and roster_isolated_count > 0 and counts
                and diagnostics.get("exportScopeConfirmed") is True
                and all(value <= roster_isolated_count for value in counts.values()))
        )
    )
    explained = (
        label_only and scope_valid and isinstance(issues, list)
        and all(isinstance(issue, str) for issue in issues)
        and set(issues) == set(labels) | {f"roster_{key}" for key in counts}
        and diagnostics.get("state") == ("degraded" if labels or counts else "complete")
    )
    if not explained:
        safe_issues = (
            [str(issue) for issue in issues if str(issue)]
            if isinstance(issues, list)
            else ["invalid_content_diagnostics"]
        )
        message = "公開データの対象範囲を確認できないため、CSVを作成できません。"
        if safe_issues and all(issue.startswith("roster_") for issue in safe_issues):
            message = "隔離された名簿行が対象者または比較範囲に影響するため、CSVを作成できません。"
        raise HTTPException(
            status_code=503,
            detail={
                "code": "content_snapshot_incomplete",
                "message": message,
                "issues": safe_issues or ["invalid_content_diagnostics"],
            },
        )
    return model.model_validate(raw)


def _create_content(
    request: ExportJobRequest,
    service: AnalyticsService,
    settings: Settings,
) -> tuple[str, str, int, dict[str, str]]:
    if request.kind == "overview_users":
        try:
            window = resolve_time_window(
                settings=settings,
                days=settings.monitor_default_days,
                preset="",
                start=request.expectedWindowStart,
                end=request.expectedWindowEnd,
                as_of=request.expectedWindowEnd,
                require_current_as_of=False,
            )
        except TimeWindowValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        payload = _validated_export_payload(
            UsersResponse,
            service.overview_users(
                cohort=request.cohort,
                q=request.q,
                area_key=request.areaKey,
                activity=request.activity,
                sort=request.sort,
                filters=request.filters,
                window=window,
            ),
        )
        _assert_snapshot(
            actual_run=payload.publishedRunId, actual_news_run=payload.newsPublishedRunId,
            actual_roster=payload.rosterFingerprint,
            actual_content=payload.contentFingerprint, actual_usage=payload.usageFingerprint,
            actual_policy=payload.scopePolicyVersion,
            actual_window_start=payload.windowStart,
            actual_window_end=payload.windowEnd,
            actual_window_timezone=payload.windowTimezone,
            request=request,
        )
        if payload.cohort != request.cohort:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "cohort_changed",
                    "message": "対象の所属が一致しません。再読込してからCSVを作成してください。",
                },
            )
        through = payload.freshness.dataThrough
        partial_days = ""
        if through and payload.freshness.state != "unknown":
            end = min(window.end_utc, datetime.fromisoformat(through.replace("Z", "+00:00")))
            partial_days = "; ".join(partial_local_days(window.start_utc, end, window.timezone))
        rows = [
            [
                display_employment(item.role, item.department),
                display_department(item.department),
                item.area, item.workplace,
                item.lastActiveAt,
                item.activeDaysInPeriod, item.userMessageCountInPeriod,
                _percent(item.completeDelivery.value),
                item.completeDelivery.measurementState,
                _MEASUREMENT_LABELS[item.completeDelivery.measurementState],
                item.completeDelivery.measurementReason,
                _MEASUREMENT_REASON_LABELS[item.completeDelivery.measurementReason],
                item.completeDelivery.measuredCount,
                item.completeDelivery.totalCount,
                item.activityLabel,
                payload.freshness.dataThrough,
                payload.publishedRunId,
                payload.scopePolicyVersion,
                payload.windowStart,
                payload.windowEnd,
                payload.windowTimezone,
                payload.cohort,
                item.answerAttempts, item.unlinkedAttempts,
                item.p95Latency.valueMs if item.p95Latency else None,
                item.p95Latency.measuredCount if item.p95Latency else None,
                *_mode_counts(item.modes, item.userMessageCountInPeriod),
                *_mode_counts(item.attemptModes, item.answerAttempts),
                _FRESHNESS_LABELS[payload.freshness.state], partial_days,
                payload.contentDiagnostics.rosterIsolatedCount,
            ]
            for item in payload.users
        ]
        return (
            _report_filename(f"monitor_summary_{request.cohort}", window, row_count=len(rows), data_through=through),
            _csv_text(SUMMARY_COLUMNS, rows, request.columns),
            len(rows),
            {
                "published_run_id": payload.publishedRunId,
                "data_through": payload.freshness.dataThrough,
                "scope_policy_version": payload.scopePolicyVersion,
                "roster_fingerprint": payload.rosterFingerprint,
                "content_fingerprint": payload.contentFingerprint,
                "window_start": payload.windowStart,
                "window_end": payload.windowEnd,
                "window_timezone": payload.windowTimezone,
                "cohort": payload.cohort,
            },
        )
    try:
        window = resolve_time_window(
            settings=settings,
            days=settings.monitor_default_days,
            preset="",
            start=request.expectedWindowStart,
            end=request.expectedWindowEnd,
            as_of=request.expectedWindowEnd,
            require_current_as_of=False,
        )
    except TimeWindowValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        payload = _validated_export_payload(
            UserDetailResponse,
            service.user_detail(request.rosterId, window=window, export_receipt=True),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="user not found") from exc
    _assert_snapshot(
        actual_run=payload.publishedRunId, actual_news_run=payload.newsPublishedRunId,
        actual_roster=payload.rosterFingerprint,
        actual_content=payload.contentFingerprint, actual_usage=payload.usageFingerprint,
        actual_policy=payload.scopePolicyVersion,
        actual_window_start=payload.windowStart,
        actual_window_end=payload.windowEnd,
        actual_window_timezone=payload.windowTimezone,
        request=request,
    )
    profile, summary = payload.profile, payload.summary
    rows: list[list[object]] = []

    def add(section: str, item: str, value: object, note: str = "") -> None:
        rows.append([section, item, value, "", "", "", "", "", "", note])

    def add_measurement(section: str, item: str, value: object, measurement: object, note: str = "") -> None:
        rows.append([
            section,
            item,
            *_measurement_fields(
                value,
                measurement.measurementState,
                measurement.measurementReason,
                measurement.measuredCount,
                measurement.totalCount,
            ),
            note,
        ])

    for item, value in (
        ("役割", profile.role),
        ("雇用区分", profile.employmentType),
        ("入社年度", profile.hireYear), ("部門", display_department(profile.department)), ("エリア", profile.area), ("勤務地", profile.workplace),
        ("MR経験", profile.mrExperience),
    ):
        add("プロフィール", item, value)
    if profile.rosterId != request.rosterId:
        raise HTTPException(status_code=409, detail="表示中の利用者とCSVの利用者が一致しません。")
    if payload.contentDiagnostics.rosterIsolatedCount:
        add("除外事項", "公開名簿の隔離件数", payload.contentDiagnostics.rosterIsolatedCount, "対象・比較とも適格な名簿行のみを集計")
    add("集計情報", "更新状態", _FRESHNESS_LABELS[payload.freshness.state])
    add("集計情報", "データ反映時点", payload.freshness.dataThrough)
    add("集計情報", "公開Run", payload.publishedRunId)
    add("集計情報", "対象ポリシー", payload.scopePolicyVersion)
    add("集計情報", "分析開始時刻", payload.windowStart)
    add("集計情報", "分析終了時刻", payload.windowEnd)
    add("集計情報", "分析タイムゾーン", payload.windowTimezone)
    add("個人サマリー", "最終利用", summary.lastActiveAt)
    add("個人サマリー", "利用日数", summary.activeDays)
    add("個人サマリー", "質問数", summary.questions)
    add("個人サマリー", "回答試行数", summary.answerAttempts)
    add("個人サマリー", "質問との対応未確認", summary.unlinkedAttempts)
    add("個人サマリー", "利用した平日1日あたりの質問数", summary.questionsPerActiveDay)
    add_measurement("個人サマリー", "回答成功率", _percent(summary.completeDelivery.value), summary.completeDelivery)
    add_measurement("個人サマリー", "P95応答時間", summary.p95Latency.valueMs, summary.p95Latency, "ミリ秒")
    for label, comparison in (("同じエリアの利用者との比較", payload.comparisons.area), ("同じ役割の利用者との比較", payload.comparisons.role)):
        add("比較", f"{label}・対象", comparison.label)
        add("比較", f"{label}・本人を除く人数", comparison.peerCount)
        for metric, average, count in (
            ("質問数", comparison.averageQuestions, comparison.peerCount),
            ("利用日数（平日）", comparison.averageActiveDays, comparison.activeDaysPeerCount),
        ):
            add("比較", f"{label}・{metric}の集計人数", count)
            add("比較", f"{label}・平均{metric}", "比較人数不足" if count < comparison.minimumPeerCount else average)
        success = comparison.averageCompleteDelivery
        add("比較", f"{label}・回答成功率の集計人数", success.measuredCount)
        add_measurement("比較", f"{label}・平均回答成功率",
                        "比較人数不足" if success.measuredCount < comparison.minimumPeerCount else _percent(success.value), success)
    for trend in payload.trend:
        note = "途中集計" if trend.isPartial else ""
        add("利用推移", f"{trend.date}・質問数", trend.questions, note)
        add("利用推移", f"{trend.date}・回答試行数", trend.answerAttempts, note)
        add_measurement("利用推移", f"{trend.date}・回答成功率", _percent(trend.completeDelivery.value), trend.completeDelivery, note)
    for row in payload.products:
        add("製品ニーズ", row.label, row.count)
    add_measurement("製品ニーズ", "製品判定", _percent(payload.productResolution.resolutionRate), payload.productResolution)
    for section, values, measurement in (
        ("質問種類", payload.tasks, payload.taskMeasurement),
        ("質問テーマ", payload.questionCategories, payload.questionCategoryMeasurement),
        ("利用モード", payload.modes, payload.modeMeasurement),
        *((("回答試行モード", payload.attemptModes, payload.attemptModeMeasurement),)
          if payload.attemptModeMeasurement else ()),
        ("デバイス", payload.devices, payload.deviceMeasurement),
    ):
        if section in ("利用モード", "回答試行モード"):
            counts = {row.key: row.count for row in values}
            denominator = counts.get("internal", 0) + counts.get("websearch", 0)
            for key, label in MODE_LABELS.items():
                add(section, label, counts.get(key, 0))
            add(section, UNKNOWN_MODE_LABEL, measurement.totalCount - measurement.measuredCount)
            add(section, "社内・社外の割合の分母", denominator)
            for key in ("internal", "websearch"):
                rate = counts.get(key, 0) / denominator if denominator else None
                add(section, f"{MODE_LABELS[key]}の割合", _percent(rate), f"分母 {denominator}件")
        else:
            for row in values:
                add(section, row.label or row.key, row.count)
        add_measurement(section, "計測範囲", "", measurement)
    add("除外事項", "会話本文", "通常の分析CSVには含めません")
    return (
        _report_filename("monitor_user", window, row_count=len(rows), data_through=payload.freshness.dataThrough),
        _csv_text(DETAIL_COLUMNS, rows, request.columns),
        len(rows),
        {
            "published_run_id": payload.publishedRunId,
            "data_through": payload.freshness.dataThrough,
            "scope_policy_version": payload.scopePolicyVersion,
            "roster_fingerprint": payload.rosterFingerprint,
            "content_fingerprint": payload.contentFingerprint,
            "window_start": payload.windowStart,
            "window_end": payload.windowEnd,
            "window_timezone": payload.windowTimezone,
        },
    )


def _mode_counts(rows: list[DistributionRow], total: int | None) -> list[int | None]:
    counts = {row.key: row.count for row in rows}
    known = [counts.get(key, 0) for key in MODE_LABELS]
    unknown = total - sum(known) if total is not None else None
    return [*known, unknown]


@router.get("/user-log-columns")
def user_log_columns(admin: AdminIdentity = Depends(require_admin)) -> dict:
    return {"columns": [{"key": key, "label": label} for key, label in USER_LOG_COLUMNS.items()]}


@router.get("/report-columns")
def report_columns(kind: Literal["overview_users", "user_detail", "news"], admin: AdminIdentity = Depends(require_admin)) -> dict:
    return {"columns": column_choices(kind)}


def _create_user_log_content(request: UserLogExportRequest, service: AnalyticsService, settings: Settings,
                             history_factory: Callable[[], ConversationHistoryRepository]):
    jst = ZoneInfo("Asia/Tokyo")
    start = datetime.fromisoformat(request.startDate).replace(tzinfo=jst)
    end = datetime.fromisoformat(request.endDate).replace(tzinfo=jst) + timedelta(days=1)
    try:
        window = resolve_time_window(settings=settings, days=settings.monitor_default_days, preset="",
                                     start=start.isoformat(), end=end.isoformat())
        selection_window = resolve_time_window(settings=settings, days=settings.monitor_default_days, preset="",
            start=request.selectionWindowStart, end=request.selectionWindowEnd) if request.selectionWindowStart else window
    except TimeWindowValidationError as exc:
        raise HTTPException(422, "指定期間が分析対象期間に含まれていません。") from exc

    needs_text = bool({"questionText", "answerText"}.intersection(request.columns))
    try:
        data = service.user_log_rows(
            window=window, columns=request.columns, selection_window=selection_window, expected_run=request.expectedPublishedRunId,
            scope=AnalysisScope.USER_MAP if request.rosterId else AnalysisScope.GLOBAL,
            roster_id=request.rosterId, cohort=request.cohort, q=request.q,
            area_key=request.areaKey, activity=request.activity, filters=request.filters,
            history=history_factory() if needs_text else None,
        )
    except KeyError as exc:
        if exc.args != ("user not found",):
            raise
        raise HTTPException(404, "指定された利用者が見つかりません。") from exc
    except (GoogleAPICallError, GoogleAuthError) as exc:
        raise HTTPException(503, "ログの取得に失敗しました。時間をおいて再実行してください。") from exc
    if (data["publishedRunId"] != request.expectedPublishedRunId
            or (request.expectedNewsPublishedRunId is not None and data.get("newsPublishedRunId", "") != request.expectedNewsPublishedRunId)
            or data["rosterFingerprint"] != request.expectedRosterFingerprint
            or data["contentFingerprint"] != request.expectedContentFingerprint
            or (request.expectedUsageFingerprint and data.get("usageFingerprint") != request.expectedUsageFingerprint)
            or data["scopePolicyVersion"] != request.expectedScopePolicyVersion):
        raise HTTPException(409, detail={"code": "snapshot_changed",
                                       "message": "公開データが更新されました。画面を再読込してください。"})
    rows = data["rows"]
    through = data["freshness"]["dataThrough"]
    return (
        _report_filename("monitor_user_logs", window, row_count=len(rows), data_through=through),
        _csv_text([USER_LOG_COLUMNS[key] for key in request.columns],
                  ([row[key] for key in request.columns] for row in rows)),
        len(rows),
        {"published_run_id": data["publishedRunId"], "data_through": through,
         "scope_policy_version": data["scopePolicyVersion"], "roster_fingerprint": data["rosterFingerprint"],
         "content_fingerprint": data["contentFingerprint"], "window_start": window.start_utc.isoformat(),
         "window_end": window.end_utc.isoformat(), "window_timezone": window.timezone},
    )


def _job_response(job: dict[str, object], repository: ExportJobRepository, job_id: str) -> dict[str, object]:
    if job.get("job_id") != job_id or not re.fullmatch(r"export_[0-9a-f]{40}", job_id):
        raise HTTPException(409, "保存済みCSVの参照を確認できません。画面から再作成してください。")
    expires_at = job["expires_at"]
    if not isinstance(expires_at, datetime):
        raise RuntimeError("export job has an invalid expiration")
    notice = ""
    if int(job["row_count"]) == 0:
        metadata = job.get("snapshot_metadata") or {}
        jst = ZoneInfo("Asia/Tokyo")
        def local_text(key, *, end=False):
            raw = metadata.get(key)
            if not raw:
                return "不明"
            at = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if end:
                at -= timedelta(microseconds=1)
            return at.astimezone(jst).strftime("%Y-%m-%d %H:%M:%S")
        subject = "対象ログ" if job.get("kind") == "user_logs" else "対象者"
        notice = (f"{subject}は0件です。期間 {local_text('window_start')} ～ {local_text('window_end', end=True)}、"
                  f"データ反映時点 {local_text('data_through')}（日本時間）。CSVには見出し行のみを出力しました。")
    return {
        "jobId": job_id,
        "status": "ready",
        "filename": download_filename(job),
        "emptyNotice": notice,
        "rowCount": download_row_count(job, repository),
        "expiresAt": expires_at.isoformat(),
        "downloadUrl": f"/api/export/jobs/{job_id}/download",
    }


@contextmanager
def _receipt_errors():
    """Translate Firestore receipt errors without changing the idempotent operation."""
    try:
        yield
    except (GoogleAPICallError, google_errors.RetryError, ValueError) as exc:
        cause = exc.cause if isinstance(exc, google_errors.RetryError) else exc
        if isinstance(exc, ValueError):
            # Firestore wraps an exhausted transaction-conflict retry in ValueError.
            cause = exc.__cause__
        if isinstance(cause, (google_errors.Forbidden, google_errors.Unauthorized,
                              google_errors.NotFound, google_errors.FailedPrecondition)):
            raise HTTPException(503, detail={"code": "export_receipt_configuration",
                "message": "CSVの作成記録にアクセスできません。管理者に保存先と権限の確認を依頼してください。"}) from exc
        if isinstance(exc, google_errors.RetryError) or isinstance(cause, (
                google_errors.Aborted, google_errors.TooManyRequests, google_errors.ServiceUnavailable,
                google_errors.InternalServerError, google_errors.GatewayTimeout, google_errors.BadGateway)):
            raise HTTPException(503, headers={"Retry-After": "2"}, detail={"code": "export_receipt_unavailable",
                "message": "CSVの作成結果を確認できません。少し待って、同じ条件で再試行してください。"}) from exc
        raise


@router.post("/jobs", status_code=201, response_model=ExportJobResponse)
def create_export_job(
    request: Annotated[ExportJobRequest | UserLogExportRequest, Body(discriminator="kind")],
    admin: AdminIdentity = Depends(require_admin),
    service: AnalyticsService = Depends(get_analytics_service),
    repository: ExportJobRepository = Depends(get_export_job_repository),
    settings: Settings = Depends(get_settings),
    history_factory: Callable[[], ConversationHistoryRepository] = Depends(get_export_history_factory),
) -> dict:
    started_at = repository.now()
    owner = admin.email.strip().lower()
    request_shape = request.model_dump(exclude={"idempotencyKey"}, mode="json")
    if isinstance(request, ExportJobRequest) and request.columns is None:
        # Preserve the retry identity of existing full-report downloads.
        request_shape.pop("columns")
    if request.expectedNewsPublishedRunId is None:
        request_shape.pop("expectedNewsPublishedRunId", None)
    if not request.expectedUsageFingerprint:
        request_shape.pop("expectedUsageFingerprint")
    request_hash = hashlib.sha256(
        json.dumps(
            request_shape,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    retry_id = "export_" + hashlib.sha256(
        f"{owner}\0{request.idempotencyKey}".encode("utf-8")
    ).hexdigest()[:40]
    with _receipt_errors():
        repository.cleanup_expired(limit=10)
        existing = repository.get_for_retry(retry_id)
    if existing is not None and not repository.is_expired(existing):
        if (
            existing.get("created_by") != owner
            or existing.get("request_hash") != request_hash
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "idempotency_conflict",
                    "message": "同じCSV作成キーが別の条件で使われました。画面を再読込してください。",
                },
            )
        return _job_response(existing, repository, existing["job_id"])

    try:
        if isinstance(request, UserLogExportRequest):
            filename, content, row_count, snapshot_metadata = _create_user_log_content(request, service, settings, history_factory)
        else:
            filename, content, row_count, snapshot_metadata = _create_content(request, service, settings)
    except AnalyticsSnapshotConflictError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": exc.code,
                "message": "公開済み分析スナップショットを一貫して確認できないため、CSVを作成できません。",
            },
        ) from exc
    now = repository.now()
    expires_at = now + timedelta(hours=1)
    if isinstance(request, ExportJobRequest) and request.preset not in ("", "custom"):
        local_start = started_at.astimezone(ZoneInfo("Asia/Tokyo"))
        midnight = (local_start + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        expires_at = min(expires_at, midnight.astimezone(timezone.utc))
        if expires_at <= now:
            raise HTTPException(409, "日本時間の日付が変わりました。画面を更新してCSVを再作成してください。")
    job_data = {
        "job_id": "export_" + secrets.token_hex(20),
        "status": "ready",
        "filename": filename,
        "content": content,
        "row_count": row_count,
        "created_by": owner,
        "created_at": now,
        "expires_at": expires_at,
        "kind": request.kind,
        "csv_privacy_version": CSV_PRIVACY_VERSION,
        "request_hash": request_hash,
        "snapshot_metadata": snapshot_metadata,
    }
    try:
        with _receipt_errors():
            job = repository.put_idempotent(job_data, retry_id=retry_id)
    except (ExportStorageUnavailable, GoogleAuthError, requests.RequestException) as exc:
        raise HTTPException(503, "CSVを保管できませんでした。保存先の設定と権限を確認してください。") from exc
    if job.get("created_by") != owner or job.get("request_hash") != request_hash:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "idempotency_conflict",
                "message": "同じCSV作成キーが別の条件で使われました。画面を再読込してください。",
            },
        )
    if repository.is_expired(job):
        raise HTTPException(409, "CSVの有効期限を過ぎました。画面を更新してCSVを再作成してください。")
    return _job_response(job, repository, job["job_id"])


def _owned_job(job_id: str, *, admin: AdminIdentity, repository: ExportJobRepository) -> dict:
    if not re.fullmatch(r"export_[0-9a-f]{40}", job_id):
        raise HTTPException(404, "export job not found")
    job = repository.get(job_id)
    owner = admin.email.strip().lower()
    if job is None or job.get("job_id") != job_id or str(job.get("created_by") or "").strip().lower() != owner:
        raise HTTPException(status_code=404, detail="export job not found")
    if repository.is_expired(job):
        raise HTTPException(status_code=410, detail="export job expired")
    return job


@router.get("/jobs/{job_id}", response_model=ExportJobResponse)
def get_export_job(job_id: str, admin: AdminIdentity = Depends(require_admin), repository: ExportJobRepository = Depends(get_export_job_repository)) -> dict:
    job = _owned_job(job_id, admin=admin, repository=repository)
    return _job_response(job, repository, job_id)


@router.get("/jobs/{job_id}/download")
def download_export_job(job_id: str, admin: AdminIdentity = Depends(require_admin), repository: ExportJobRepository = Depends(get_export_job_repository)) -> Response:
    job = _owned_job(job_id, admin=admin, repository=repository)
    return download_response(job, repository)


@router.delete("/jobs/{job_id}", status_code=204)
def delete_export_job(
    job_id: str,
    admin: AdminIdentity = Depends(require_admin),
    repository: ExportJobRepository = Depends(get_export_job_repository),
) -> Response:
    job = _owned_job(job_id, admin=admin, repository=repository)
    repository.delete(job_id, expected=job)
    return Response(status_code=204)
