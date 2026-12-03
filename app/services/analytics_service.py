from __future__ import annotations

import hashlib
import math
import json
import logging
from functools import partial, wraps
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app.domain.user_identity import analytics_person_number, attach_person_numbers, matches_person_number
from app.contracts.analytics import MINIMUM_COMPARISON_PEERS, UserFilters
from app.domain.export_scope import export_scope_confirmed
from app.domain.roster_values import display_workplace
from app.domain.message_modes import MODE_LABELS, VALID_MODES
from app.domain.analytics_tasks import analytics_task, analytics_task_label
from app.domain.analytics_snapshot import content_fingerprint, roster_fingerprint
from app.domain.analysis_scopes import (
    AnalysisScope,
    SCOPE_POLICY_VERSION,
    LEGACY_SCOPE_POLICY_VERSION,
    READABLE_SCOPE_POLICY_VERSIONS,
    SummaryCohort,
    summary_cohort_matches,
    display_area,
    display_department,
    employment_type,
)
from app.domain.question_categories import (
    analytics_question_category,
    question_category_label,
)
from app.domain.chat_usage import ChatUsage
from app.domain.roster_records import read_canonical_roster_collection
from app.domain.label_records import read_canonical_label_collection
from app.domain.published_roster import (
    current_scope_rows, published_scope_rows, validated_published_roster,
)
from app.settings import Settings
from app.refresh_policy import REFRESH_POLICY
from app.time_window import MetricsTimeWindow, partial_local_days


LOGGER = logging.getLogger(__name__)


_ACTIVITY_ORDER = ("high", "middle", "low", "dormant", "unused")
_ACTIVITY_LABELS = {
    "high": "ヘビーユーザー", "middle": "コアユーザー", "low": "ライトユーザー",
    "dormant": "休眠ユーザー", "unused": "未利用ユーザー",
}
_ACTIVITY_DATA_GAP = "集計データ不足"
_REPRESENTATIVE_DELIVERY_PROFILES = {
    "complete_delivery_full",
    "runtime_truth_full",
}


@dataclass(frozen=True)
class _RosterSnapshot:
    rows: list[dict[str, Any]]
    isolated_count: int
    issue_counts: dict[str, int]
    diagnostic_fingerprint: str
    labels: list[dict[str, Any]]
    label_catalog_status: str
    label_catalog_issues: list[str]
    export_scopes: list[dict[str, Any]] | None = None


class AnalyticsSnapshotConflictError(RuntimeError):
    """The published pointer and its run-versioned BQ projection disagree."""

    code = "analytics_snapshot_conflict"


def _publication_versions(publication: dict[str, Any]) -> tuple[str, str]:
    return str(publication.get("published_run_id") or ""), str(publication.get("news_published_run_id") or "")


def _consistent_publication(read=None, *, diagnostics=True):
    """Read one committed generation, retrying once if a publisher commits mid-read.

    The production refresh and replay publishers commit facts and their new run
    ID atomically, even for a replay that keeps the same watermark.
    """
    if read is None:
        return partial(_consistent_publication, diagnostics=diagnostics)
    @wraps(read)
    def checked(self, *args, **kwargs):
        for _ in range(2):
            publication = self._publication_snapshot(diagnostics=diagnostics)
            opened = _publication_versions(publication)
            try:
                result = read(self, *args, publication=publication, **kwargs)
            except (AnalyticsSnapshotConflictError, KeyError):
                # If the selected person or their receipt changed during the
                # read, try the new roster. A stable error keeps its own status.
                if not opened[0] or self._current_publication_versions() == opened:
                    raise
                continue
            if self._current_publication_versions() == opened:
                return result
        raise AnalyticsSnapshotConflictError("The analytics publication changed during the read")

    return checked


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _rate(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator > 0 else None


def _p95(values: list[int]) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(len(ordered) * 0.95) - 1)
    return int(ordered[index])


def _measurement_state(measured_count: int, total_count: int) -> str:
    if total_count == 0:
        return "no_usage"
    if measured_count == 0:
        return "not_measured"
    if measured_count < total_count:
        return "partial"
    return "measured"


def _historical_measurement_row(item: dict[str, Any]) -> bool:
    origin = str(item.get("record_origin") or "").strip()
    contract = str(item.get("analytics_contract_version") or "").strip()
    return origin in {"firestore_history", "legacy_audit_history"} or contract == "request_spec_analytics_v1"


def _measurement_reason(
    measured_count: int,
    total_count: int,
    *,
    unmeasured_rows: list[dict[str, Any]] | None = None,
    unmeasured_reasons: list[str] | None = None,
) -> str:
    if total_count == 0:
        return "no_usage"
    if measured_count >= total_count:
        return "complete"
    historical_gap = False
    current_gap = False
    no_usage_gap = False
    for item in unmeasured_rows or []:
        if _historical_measurement_row(item):
            historical_gap = True
        else:
            current_gap = True
    for reason in unmeasured_reasons or []:
        no_usage_gap = no_usage_gap or reason in {
            "no_usage",
            "population_without_usage",
        }
        historical_gap = historical_gap or reason in {
            "historical_unavailable",
            "mixed_history_and_current_gap",
        }
        current_gap = current_gap or reason in {
            "current_data_gap",
            "mixed_history_and_current_gap",
        }
    if no_usage_gap and (historical_gap or current_gap):
        return "mixed_no_usage_and_data_gap"
    if no_usage_gap:
        return "population_without_usage"
    if not historical_gap and not current_gap:
        current_gap = True
    if historical_gap and current_gap:
        return "mixed_history_and_current_gap"
    return "historical_unavailable" if historical_gap else "current_data_gap"


def _measurement_coverage(
    measured_count: int,
    total_count: int,
    *,
    unmeasured_rows: list[dict[str, Any]] | None = None,
    unmeasured_reasons: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "measuredCount": measured_count,
        "totalCount": total_count,
        "measurementState": _measurement_state(measured_count, total_count),
        "measurementReason": _measurement_reason(
            measured_count,
            total_count,
            unmeasured_rows=unmeasured_rows,
            unmeasured_reasons=unmeasured_reasons,
        ),
    }


def _filter_facets(user: dict) -> dict[str, str]:
    return {
        "area": str(user["area"]), "role": str(user.get("role") or "未設定"),
        "employmentType": employment_type(user.get("role"), user.get("department")),
        "hireYear": str(user.get("hire_year") or "未設定"),
    }


_USAGE_FILTER_FIELDS = {"lastDate", "activeDays", "questions", "successRate", "activityLevel"}


def _usage_facets(row: dict[str, Any], timezone_name: str) -> dict[str, str]:
    last = _as_datetime(row["lastActiveAt"])
    rate = row["completeDelivery"]["value"]
    return {
        "lastDate": last.astimezone(ZoneInfo(timezone_name)).date().isoformat() if last else "-",
        "activeDays": str(row["activeDaysInPeriod"]) if row["activeDaysInPeriod"] is not None else "-",
        "questions": str(row["userMessageCountInPeriod"]),
        "successRate": str(int(rate * 1000 + 0.5)) if rate is not None else "-",
        "activityLevel": row["activity"] or "data_gap",
    }


def _usage_fingerprint(metrics):
    """Bind cross-source numbers to the displayed rows, independent of sort order."""
    canonical = json.dumps(sorted(metrics), separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _attempt_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep one accepted request per owner. SQL also supplies the all-history turn anchor."""
    unique = {}
    for index, row in enumerate(rows):
        owner = (row.get("space_id") or "unattributed", row.get("user_id") or row.get("roster_id"),
                 row.get("roster_id"), row.get("conversation_id"))
        attempt = row.get("request_id") or row.get("question_event_id")
        key = (*owner, attempt or ("unlinked", index))
        if key not in unique:
            unique[key] = row
    # Non-BigQuery readers may provide the whole history directly.
    first = {}
    for key, row in unique.items():
        if row.get("is_turn_start") is not None or key[0] not in {"lcs", "misw"}:
            continue
        if not row.get("turn_id") or not all(key[1:4]):
            continue
        turn = (*key[:4], row["turn_id"])
        order = (_as_datetime(row.get("question_ts")) or datetime.max.replace(tzinfo=timezone.utc),
                 str(row.get("question_event_id") or key[-1]))
        if turn not in first or order < first[turn][0]:
            first[turn] = (order, key)
    linked = {turn: key for turn, (_, key) in first.items() if unique[key].get("is_followup") is not True}
    attempts = []
    for key, row in unique.items():
        turn = (*key[:4], row.get("turn_id"))
        attempts.append({**row, "turn_linked": row.get("turn_linked", turn in linked),
                         "is_turn_start": row.get("is_turn_start", linked.get(turn) == key)})
    return attempts


def _turns(attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in attempts if row["is_turn_start"] and row["turn_linked"]]


def _attempt_counts(attempts: list[dict[str, Any]]) -> dict[str, int]:
    return {"answerAttempts": len(attempts),
            "unlinkedAttempts": sum(not row["turn_linked"] for row in attempts)}


def _complete_delivery_measurement(rows: list[dict[str, Any]]) -> dict[str, Any]:
    success = 0
    missing = []
    for item in rows:
        outcome = item.get("complete_delivery")
        profile = item.get("answer_measurement_profile") or item.get("measurement_profile")
        known_failure = outcome is False and profile in ("terminal_outcome", "message_outcome", "runtime_failure")
        if item.get("measurement_available") is True and isinstance(outcome, bool) and (
            profile in _REPRESENTATIVE_DELIVERY_PROFILES or known_failure
        ):
            success += int(outcome)
        else:
            missing.append(item)
    measured = len(rows) - len(missing)
    return {"value": _rate(success, measured),
            **_measurement_coverage(measured, len(rows), unmeasured_rows=missing)}


def _complete_latency_measurement(rows: list[dict[str, Any]]) -> dict[str, Any]:
    values = []
    missing = []
    for item in rows:
        value = item.get("total_latency_ms")
        if item.get("latency_verified") is True and type(value) is int and value > 0:
            values.append(value)
        else:
            missing.append(item)
    return {"valueMs": _p95(values),
            **_measurement_coverage(len(values), len(rows), unmeasured_rows=missing)}


def _distribution(counter: Counter[str], labels: dict[str, str] | None = None) -> list[dict[str, Any]]:
    total = sum(counter.values())
    rows = []
    for key, count in counter.most_common():
        row = {
            "key": key,
            "count": count,
            "rate": _rate(count, total),
        }
        if labels is not None:
            row["label"] = labels.get(key, key)
        rows.append(row)
    return rows


def _mode_distribution(counts: Counter[str]) -> list[dict[str, Any]]:
    rows = _distribution(counts, MODE_LABELS)
    current_questions = counts["internal"] + counts["websearch"]
    for row in rows:
        row["rate"] = _rate(row["count"], current_questions) if row["key"] != "standard" else None
    return rows


def _local_date_axis(window: MetricsTimeWindow) -> list[str]:
    timezone_value = ZoneInfo(window.timezone)
    first = window.start_utc.astimezone(timezone_value).date()
    last = (window.end_utc - timedelta(microseconds=1)).astimezone(timezone_value).date()
    values: list[str] = []
    current = first
    while current <= last:
        values.append(current.isoformat())
        current += timedelta(days=1)
    return values


def _published_date_axis(
    window: MetricsTimeWindow,
    *,
    data_through: datetime | None,
) -> list[str]:
    if data_through is None:
        return []
    effective_end = min(window.end_utc, data_through.astimezone(timezone.utc))
    if effective_end <= window.start_utc:
        return []
    bounded = MetricsTimeWindow(
        start_utc=window.start_utc,
        end_utc=effective_end,
        timezone=window.timezone,
        source=window.source,
        preset=window.preset,
        requested_days=window.requested_days,
        bucket_minutes=window.bucket_minutes,
    )
    return _local_date_axis(bounded)


def _published_hour_axis(
    window: MetricsTimeWindow,
    *,
    data_through: datetime | None,
) -> list[str]:
    if data_through is None:
        return []
    effective_end = min(window.end_utc, data_through.astimezone(timezone.utc))
    if effective_end <= window.start_utc:
        return []
    bounded = MetricsTimeWindow(
        start_utc=window.start_utc,
        end_utc=effective_end,
        timezone=window.timezone,
        source=window.source,
        preset=window.preset,
        requested_days=window.requested_days,
        bucket_minutes=window.bucket_minutes,
    )
    if len(_local_date_axis(bounded)) > 1:
        return [f"{hour:02d}:00" for hour in range(24)]
    local_zone = ZoneInfo(window.timezone)
    cursor = window.start_utc.astimezone(local_zone).replace(
        minute=0,
        second=0,
        microsecond=0,
    )
    if cursor.astimezone(timezone.utc) < window.start_utc:
        cursor += timedelta(hours=1)
    labels: list[str] = []
    while cursor.astimezone(timezone.utc) < effective_end:
        labels.append(f"{cursor.hour:02d}:00")
        cursor += timedelta(hours=1)
    return labels


def _visible_date_axis(
    window: MetricsTimeWindow,
    *,
    data_through: datetime | None,
    observed_dates: set[str],
) -> list[str]:
    if data_through is not None:
        return _published_date_axis(window, data_through=data_through)
    allowed = set(_local_date_axis(window))
    return sorted(day for day in observed_dates if day in allowed)


def _visible_hour_axis(
    window: MetricsTimeWindow,
    *,
    data_through: datetime | None,
    observed_hours: set[str],
) -> list[str]:
    if data_through is not None:
        return _published_hour_axis(window, data_through=data_through)
    allowed = {f"{hour:02d}:00" for hour in range(24)}
    return sorted(
        (hour for hour in observed_hours if hour in allowed),
        key=lambda value: int(value[:2]),
    )


def _partial_published_days(window: MetricsTimeWindow, data_through: datetime | None) -> list[str]:
    if data_through is None:
        return []
    return partial_local_days(window.start_utc, min(window.end_utc, data_through), window.timezone)


def _return_rate(days_by_user: dict[str, set[str]], *, window: MetricsTimeWindow) -> float | None:
    active_users = len(days_by_user)
    if active_users == 0 or len(_local_date_axis(window)) < 2:
        return None
    return _rate(sum(len(days) >= 2 for days in days_by_user.values()), active_users)


def _business_days(window: MetricsTimeWindow) -> int:
    tokyo = ZoneInfo("Asia/Tokyo")
    first = window.start_utc.astimezone(tokyo).date()
    last = (window.end_utc - timedelta(microseconds=1)).astimezone(tokyo).date()
    weeks, remainder = divmod(max(0, (last - first).days + 1), 7)
    return weeks * 5 + sum((first.weekday() + offset) % 7 < 5 for offset in range(remainder))


def _activity_level(question_days: int, business_days: int, has_history: bool | None) -> str:
    if question_days:
        if question_days >= (business_days + 1) // 2:
            return "high"
        if question_days >= (business_days + 3) // 4:
            return "middle"
        return "low"
    # Only a completed history check can establish that an employee has never used the service.
    return "unused" if has_history is False else "dormant"


def _classification_is_measured(item: dict[str, Any]) -> bool:
    return str(item.get("classification_measurement_state") or "").strip() == "measured"


def _tasks_for_measured_item(item: dict[str, Any]) -> list[str]:
    if str(item.get("task_measurement_state") or "").strip() != "measured":
        return []
    source = item.get("analytics_tasks")
    if not isinstance(source, list) or not source:
        return []
    return [analytics_task(task).value for task in source]


def _product_is_measured(item: dict[str, Any]) -> bool:
    return str(item.get("product_measurement_state") or "").strip() == "measured"


def _overview_products(attempts: list[dict], first_questions: list[dict]) -> dict:
    products = Counter()
    product_tasks: dict[str, Counter] = defaultdict(Counter)
    missing_product = dict.fromkeys(("unmeasured", "noCandidate", "unresolved", "noPrimary"), 0)
    missing_type = dict.fromkeys(("unmeasured", "empty", "unclassified"), 0)
    candidate_count = resolved_count = questions_with_unresolved_candidates = 0
    typed_questions = task_assignments = 0
    unmeasured = []
    for question in first_questions:
        if not _product_is_measured(question):
            unmeasured.append(question)
            missing_product["unmeasured"] += 1
            continue
        candidates = int(question.get("product_candidate_count") or 0)
        resolved = int(question.get("product_resolved_count") or 0)
        candidate_count += candidates
        resolved_count += resolved
        questions_with_unresolved_candidates += resolved < candidates
        product = str(question.get("primary_product_name") or "").strip()
        if not product:
            if resolved:
                missing_product["noPrimary"] += 1
            elif candidates:
                missing_product["unresolved"] += 1
            else:
                missing_product["noCandidate"] += 1
            continue

        products[product] += 1
        tasks = set(_tasks_for_measured_item(question))
        tasks.discard("unclassified")
        if tasks:
            product_tasks[product].update(tasks)
            typed_questions += 1
            task_assignments += len(tasks)
        else:
            product_tasks[product]["type_not_recorded"] += 1
            if question.get("task_measurement_state") != "measured":
                missing_type["unmeasured"] += 1
            elif not question.get("analytics_tasks"):
                missing_type["empty"] += 1
            else:
                missing_type["unclassified"] += 1

    ranking = [
        {"label": product, "count": count}
        for product, count in sorted(products.items(), key=lambda entry: (-entry[1], entry[0]))
    ]
    top_ten = ranking[:10]
    question_count = len(first_questions)
    unlinked_attempts = sum(not item["turn_linked"] for item in attempts)
    return {
        "topProducts": top_ten,
        "productRanking": ranking,
        "productTaskMatrix": [
            {"product": row["label"], "task": task,
             "taskLabel": "種類未判定" if task == "type_not_recorded" else analytics_task_label(task),
             "count": count}
            for row in ranking for task, count in sorted(product_tasks[row["label"]].items())
        ],
        "productBreakdown": {
            "answerAttempts": len(attempts),
            "firstQuestions": question_count,
            "linkedExtraAttempts": len(attempts) - question_count - unlinked_attempts,
            "unlinkedAttempts": unlinked_attempts,
            "primaryProductQuestions": sum(products.values()),
            "topTenQuestions": sum(row["count"] for row in top_ten),
            "typedProductQuestions": typed_questions,
            "untypedProductQuestions": sum(missing_type.values()),
            "taskAssignments": task_assignments,
            "missingProductReasons": missing_product,
            "missingTypeReasons": missing_type,
        },
        "productResolution": {
            "candidateCount": candidate_count,
            "resolvedCount": resolved_count,
            "unresolvedQuestions": questions_with_unresolved_candidates,
            "resolutionRate": _rate(resolved_count, candidate_count),
            **_measurement_coverage(question_count - len(unmeasured), question_count, unmeasured_rows=unmeasured),
        },
    }


def _analytics_quality(
    rows: list[dict[str, Any]],
    *,
    source_pipeline: dict[str, Any],
) -> dict[str, Any]:
    def axis(field: str) -> dict[str, Any]:
        unmeasured_rows = [
            item
            for item in rows
            if str(item.get(field) or "").strip() != "measured"
        ]
        measured = len(rows) - len(unmeasured_rows)
        coverage = _measurement_coverage(
            measured,
            len(rows),
            unmeasured_rows=unmeasured_rows,
        )
        return {
            **coverage,
            "isolatedCount": len(rows) - measured,
        }

    return {
        "contractVersion": "dashboard_events_v2",
        "isolatedEventCount": sum(
            any(
                str(item.get(field) or "").strip() != "measured"
                for field in (
                    "classification_measurement_state",
                    "task_measurement_state",
                    "product_measurement_state",
                )
            )
            for item in rows
        ),
        "totalEventCount": len(rows),
        "classification": axis("classification_measurement_state"),
        "task": axis("task_measurement_state"),
        "product": axis("product_measurement_state"),
        "sourcePipeline": source_pipeline,
    }


def _measured_dimension(item: dict[str, Any], field: str) -> str | None:
    value = str(item.get(field) or "").strip().lower()
    if field == "mode" and value not in VALID_MODES:
        return None
    return value if value and value != "unknown" else None


def _attempt_modes(attempts: list[dict[str, Any]]) -> dict[str, Any]:
    modes = Counter()
    missing = []
    for row in attempts:
        mode = _measured_dimension(row, "mode")
        if mode:
            modes[mode] += 1
        else:
            missing.append(row)
    return {
        "attemptModes": _mode_distribution(modes),
        "attemptModeMeasurement": _measurement_coverage(len(attempts) - len(missing), len(attempts), unmeasured_rows=missing),
    }


def _usage_axes(
    events: list[dict[str, Any]], *, attempts: list[dict[str, Any]], window: MetricsTimeWindow,
    data_through: datetime | None,
) -> dict[str, Any]:
    """The shared formulas for overview and independently dated usage panels."""
    hourly: Counter[str] = Counter()
    date_users: dict[str, set[str]] = defaultdict(set)
    date_questions: Counter[str] = Counter()
    tasks: Counter[str] = Counter()
    devices: Counter[str] = Counter()
    modes: Counter[str] = Counter()
    task_measured = device_measured = mode_measured = 0
    display_timezone = ZoneInfo(window.timezone)
    for item in attempts:
        date_users[str(item.get("question_date") or "")].add(str(item.get("roster_id") or ""))
    for item in events:
        timestamp = _as_datetime(item.get("question_ts"))
        if timestamp is not None:
            hourly[f"{timestamp.astimezone(display_timezone).hour:02d}:00"] += 1
        day = str(item.get("question_date") or "")
        date_questions[day] += 1
        item_tasks = _tasks_for_measured_item(item)
        if item_tasks:
            task_measured += 1
            tasks.update(item_tasks)
        if device := _measured_dimension(item, "device_class"):
            devices[device] += 1
            device_measured += 1
        if mode := _measured_dimension(item, "mode"):
            modes[mode] += 1
            mode_measured += 1
    partial_days = _partial_published_days(window, data_through=data_through)
    return {
        "hourlyQuestions": [
            {"hour": hour, "count": hourly.get(hour, 0)}
            for hour in _visible_hour_axis(window, data_through=data_through, observed_hours=set(hourly))
        ],
        "deviceDistribution": _distribution(devices, {"desktop": "PC", "mobile": "モバイル"}),
        "deviceMeasurement": _measurement_coverage(
            device_measured, len(events),
            unmeasured_rows=[item for item in events if _measured_dimension(item, "device_class") is None],
        ),
        "modeDistribution": _mode_distribution(modes),
        "modeMeasurement": _measurement_coverage(
            mode_measured, len(events),
            unmeasured_rows=[item for item in events if _measured_dimension(item, "mode") is None],
        ),
        "usageTrend": [
            {"date": day, "activeUsers": len(date_users[day]), "questions": date_questions[day], "isPartial": day in partial_days}
            for day in _visible_date_axis(window, data_through=data_through, observed_dates=set(date_users))
        ],
        "requestTasks": _distribution(tasks, {key: analytics_task_label(key) for key in tasks}),
        "taskMeasurement": _measurement_coverage(
            task_measured, len(events),
            unmeasured_rows=[item for item in events if not _tasks_for_measured_item(item)],
        ),
    }


class AnalyticsService:
    def __init__(
        self,
        *,
        analytics: Any,
        pipeline: Any,
        directory: Any,
        settings: Settings,
    ) -> None:
        self._analytics = analytics
        self._pipeline = pipeline
        self._directory = directory
        self._settings = settings

    def _publication_snapshot(self, *, diagnostics=True) -> dict[str, Any]:
        snapshot_reader = getattr(self._pipeline, "published_scope", None) if not diagnostics else None
        if not callable(snapshot_reader):
            snapshot_reader = getattr(self._pipeline, "publication_snapshot", None)
        if callable(snapshot_reader):
            snapshot = snapshot_reader()
            return dict(snapshot) if isinstance(snapshot, dict) else {}
        return {"data_through": self._pipeline.data_through()}

    def _current_publication_versions(self) -> tuple[str, str]:
        reader = getattr(self._pipeline, "publication_versions", None)
        if callable(reader):
            return reader()
        return _publication_versions(self._publication_snapshot())

    @staticmethod
    def _run_versioned_snapshot_id(
        publication: dict[str, Any],
    ) -> str:
        receipt_fields = (
            "scope_policy_version",
            "global_roster_fingerprint",
            "global_content_fingerprint",
            "user_map_roster_fingerprint",
            "user_map_content_fingerprint",
        )
        receipt_values = {
            field: str(publication.get(field) or "").strip()
            for field in receipt_fields
        }
        if not any(receipt_values.values()):
            raise AnalyticsSnapshotConflictError(
                "published analytics scope receipt is unavailable"
            )
        published_run_id = str(
            publication.get("published_run_id") or ""
        ).strip()
        if (
            receipt_values["scope_policy_version"] not in READABLE_SCOPE_POLICY_VERSIONS
            or not published_run_id
            or any(not receipt_values[field] for field in receipt_fields[1:])
        ):
            raise AnalyticsSnapshotConflictError(
                "published analytics scope receipt is incomplete"
            )
        return published_run_id

    @staticmethod
    def _source_pipeline_quality(snapshot: dict[str, Any]) -> dict[str, Any]:
        def count(name: str) -> int:
            try:
                return max(0, int(snapshot.get(name) or 0))
            except (TypeError, ValueError):
                return 0

        published_run_id = str(snapshot.get("published_run_id") or "")
        latest_run_id = str(snapshot.get("latest_run_id") or "")
        latest_run_status = str(snapshot.get("latest_run_status") or "")
        latest_run_error_code = str(snapshot.get("latest_run_error_code") or "")
        latest_run_finished_at = _as_datetime(
            snapshot.get("latest_run_finished_at")
        )
        quarantined = count("quarantined_event_count")
        axis_findings = count("axis_unmeasured_finding_count")
        # Older publishers have no receipt for this check.
        unattributed = (count("unattributed_question_count")
                        if snapshot.get("unattributed_question_count") is not None else None)
        blocking = count("batch_blocking_failure_count")
        diagnostics_marker = snapshot.get("quality_diagnostics_available")
        if isinstance(diagnostics_marker, bool):
            diagnostics_available = diagnostics_marker
        else:
            diagnostics_available = any(
                key in snapshot
                for key in (
                    "latest_run_id",
                    "latest_run_status",
                    "quarantined_event_count",
                    "deduplicated_delivery_count",
                    "repaired_duplicate_fact_count",
                    "axis_unmeasured_finding_count",
                    "unattributed_question_count",
                    "batch_blocking_failure_count",
                )
            )
        diagnostics_error_code = str(
            snapshot.get("quality_diagnostics_error_code") or ""
        )
        if not diagnostics_available:
            state = "unavailable"
        elif latest_run_status == "failed":
            state = "blocked"
        elif not published_run_id:
            state = "unknown"
        elif quarantined or axis_findings or unattributed:
            state = "degraded"
        else:
            state = "clean"
        return {
            "publishedRunId": published_run_id,
            "latestRunId": latest_run_id,
            "latestRunStatus": latest_run_status,
            "latestRunErrorCode": latest_run_error_code,
            "latestRunFinishedAt": (
                latest_run_finished_at.astimezone(timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
                if latest_run_finished_at
                else ""
            ),
            "diagnosticsStatus": (
                "available" if diagnostics_available else "unavailable"
            ),
            "diagnosticsErrorCode": diagnostics_error_code,
            "state": state,
            "quarantinedEventCount": quarantined,
            "deduplicatedDeliveryCount": count("deduplicated_delivery_count"),
            "repairedDuplicateFactCount": count("repaired_duplicate_fact_count"),
            "axisUnmeasuredFindingCount": axis_findings,
            "unattributedQuestionCount": unattributed,
            "batchBlockingFailureCount": blocking,
        }

    def _freshness(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        value = _as_datetime(snapshot.get("data_through"))
        published_at = _as_datetime(snapshot.get("updated_at"))
        now = datetime.now(timezone.utc)
        if value is None:
            return {"state": "unknown", "dataThrough": ""}
        fresh_until = REFRESH_POLICY.fresh_until(value)
        return {
            "state": "fresh" if now <= fresh_until else "stale",
            "freshUntil": fresh_until.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "dataThrough": value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "publishedAt": published_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if published_at else "",
        }

    @staticmethod
    def _roster_fingerprint(
        roster: list[dict[str, Any]],
        *,
        diagnostic_fingerprint: str = "",
    ) -> str:
        return roster_fingerprint(
            roster,
            diagnostic_fingerprint=diagnostic_fingerprint,
        )

    @staticmethod
    def _content_fingerprint(
        *,
        roster_fingerprint: str,
        roster: list[dict[str, Any]],
        labels: list[dict[str, Any]],
        label_catalog_status: str,
        label_catalog_issues: list[str],
    ) -> str:
        return content_fingerprint(
            roster_fingerprint_value=roster_fingerprint,
            roster=roster,
            labels=labels,
            label_catalog_status=label_catalog_status,
            label_catalog_issues=label_catalog_issues,
        )

    def _scope_metadata(
        self,
        *,
        scope: AnalysisScope,
        snapshot: _RosterSnapshot,
        publication: dict[str, Any],
        window: MetricsTimeWindow,
    ) -> dict[str, str]:
        roster_fingerprint = self._roster_fingerprint(
            snapshot.rows,
            diagnostic_fingerprint=snapshot.diagnostic_fingerprint,
        )
        content_fingerprint_value = self._content_fingerprint(
            roster_fingerprint=roster_fingerprint,
            roster=snapshot.rows,
            labels=snapshot.labels,
            label_catalog_status=snapshot.label_catalog_status,
            label_catalog_issues=snapshot.label_catalog_issues,
        )
        return {
            "scope": scope.value,
            "scopePolicyVersion": SCOPE_POLICY_VERSION,
            "rosterFingerprint": roster_fingerprint,
            "contentFingerprint": content_fingerprint_value,
            "publishedRunId": str(publication.get("published_run_id") or ""),
            "newsPublishedRunId": str(publication.get("news_published_run_id") or ""),
            "windowStart": window.start_utc.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "windowEnd": window.end_utc.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "windowTimezone": window.timezone,
        }

    def _roster_snapshot(
        self,
        scope: AnalysisScope,
        *,
        publication: dict[str, Any],
    ) -> _RosterSnapshot:
        if publication.get("publication_state_available") is False:
            raise AnalyticsSnapshotConflictError(
                "published analytics scope receipt is unavailable"
            )
        published_run_id = self._run_versioned_snapshot_id(publication)
        raw_rows = self._analytics.published_roster_snapshot(
            published_run_id=published_run_id
        )
        if not isinstance(raw_rows, list) or not raw_rows:
            raise AnalyticsSnapshotConflictError(
                "published roster projection is unavailable"
            )

        def uniform_text(field: str) -> str:
            values = {str(row.get(field) or "") for row in raw_rows}
            if len(values) != 1:
                raise AnalyticsSnapshotConflictError(
                    f"published roster projection has mixed {field}"
                )
            return values.pop()

        if uniform_text("snapshot_run_id") != published_run_id:
            raise AnalyticsSnapshotConflictError(
                "published roster projection run does not match pointer"
            )

        def json_list(value: Any, field: str) -> list[Any]:
            try:
                parsed = json.loads(str(value or "[]"))
            except (TypeError, ValueError) as exc:
                raise AnalyticsSnapshotConflictError(
                    f"published roster projection has invalid {field}"
                ) from exc
            if not isinstance(parsed, list):
                raise AnalyticsSnapshotConflictError(
                    f"published roster projection has invalid {field}"
                )
            return parsed

        def json_object(value: Any, field: str) -> dict[str, Any]:
            try:
                parsed = json.loads(str(value or "{}"))
            except (TypeError, ValueError) as exc:
                raise AnalyticsSnapshotConflictError(
                    f"published roster projection has invalid {field}"
                ) from exc
            if not isinstance(parsed, dict):
                raise AnalyticsSnapshotConflictError(
                    f"published roster projection has invalid {field}"
                )
            return parsed

        projected_rows: list[dict[str, Any]] = []
        labels_by_id: dict[str, dict[str, Any]] = {}
        for raw in raw_rows:
            label_ids = [
                str(value).strip()
                for value in json_list(raw.get("label_ids_json"), "label_ids_json")
                if str(value).strip()
            ]
            projected_rows.append({**raw, "label_ids": label_ids})
            for label in json_list(raw.get("labels_json"), "labels_json"):
                if not isinstance(label, dict):
                    raise AnalyticsSnapshotConflictError(
                        "published roster projection has invalid label row"
                    )
                label_id = str(label.get("label_id") or "").strip()
                if not label_id:
                    raise AnalyticsSnapshotConflictError(
                        "published roster projection has label without id"
                    )
                previous = labels_by_id.get(label_id)
                if previous is not None and json.dumps(
                    previous, ensure_ascii=False, sort_keys=True, default=str
                ) != json.dumps(label, ensure_ascii=False, sort_keys=True, default=str):
                    raise AnalyticsSnapshotConflictError(
                        "published roster projection has conflicting label rows"
                    )
                labels_by_id[label_id] = label

        policy_version = str(publication.get("scope_policy_version") or "")
        try:
            canonical_rows = validated_published_roster(
                projected_rows, policy_version=policy_version,
            )
        except ValueError as exc:
            raise AnalyticsSnapshotConflictError(str(exc)) from exc

        isolated_values = {
            int(row.get("roster_isolated_count") or 0) for row in raw_rows
        }
        if len(isolated_values) != 1:
            raise AnalyticsSnapshotConflictError(
                "published roster projection has mixed isolation metadata"
            )
        isolated_count = isolated_values.pop()
        issue_counts_raw = uniform_text("roster_issue_counts_json")
        issue_counts = {
            str(key): int(value)
            for key, value in json_object(
                issue_counts_raw, "roster_issue_counts_json"
            ).items()
        }
        diagnostic_fingerprint = uniform_text("roster_diagnostic_fingerprint")
        scope_json = uniform_text("roster_export_scope_json")
        export_scopes = None
        if scope_json:
            if hashlib.sha256(scope_json.encode()).hexdigest() != diagnostic_fingerprint:
                raise AnalyticsSnapshotConflictError("published export scope differs from roster receipt")
            export_scopes = json_object(scope_json, "roster_export_scope_json").get("scopes")
            if not isinstance(export_scopes, list):
                raise AnalyticsSnapshotConflictError("published export scope is invalid")
        status_field = f"{scope.value}_label_catalog_status"
        issues_field = f"{scope.value}_label_catalog_issues_json"
        label_catalog_status = uniform_text(status_field)
        label_catalog_issues = [
            str(value)
            for value in json_list(uniform_text(issues_field), issues_field)
        ]
        label_records = read_canonical_label_collection(labels_by_id.values())
        if any(not record.catalog_eligible for record in label_records):
            raise AnalyticsSnapshotConflictError(
                "published roster projection contains invalid labels"
            )
        label_rows = [record.value for record in label_records]
        # Verify the writer's unchanged rows and membership before normalizing
        # departments or applying today's scope. A legacy global publication
        # can contain HQ users and omit 社員MR, so also verify USER_MAP before
        # deriving the new summary population from that complete roster.
        receipt_scopes = (
            (AnalysisScope.GLOBAL, AnalysisScope.USER_MAP)
            if policy_version == LEGACY_SCOPE_POLICY_VERSION else (scope,)
        )
        for receipt_scope in receipt_scopes:
            receipt_rows = published_scope_rows(projected_rows, receipt_scope)
            receipt_status = uniform_text(f"{receipt_scope.value}_label_catalog_status")
            receipt_issues_field = f"{receipt_scope.value}_label_catalog_issues_json"
            receipt_issues = [str(value) for value in json_list(
                uniform_text(receipt_issues_field), receipt_issues_field,
            )]
            try:
                roster_receipt = self._roster_fingerprint(
                    receipt_rows,
                    diagnostic_fingerprint=diagnostic_fingerprint,
                )
                content_receipt = self._content_fingerprint(
                    roster_fingerprint=roster_receipt,
                    roster=receipt_rows,
                    labels=label_rows,
                    label_catalog_status=receipt_status,
                    label_catalog_issues=receipt_issues,
                )
            except ValueError as exc:
                raise AnalyticsSnapshotConflictError(
                    "published roster projection has invalid receipt input"
                ) from exc
            if (
                roster_receipt
                != str(publication.get(f"{receipt_scope.value}_roster_fingerprint") or "")
                or content_receipt
                != str(publication.get(f"{receipt_scope.value}_content_fingerprint") or "")
            ):
                raise AnalyticsSnapshotConflictError(
                    "published roster projection fingerprint does not match pointer"
                )
        scope_rows = current_scope_rows(canonical_rows, scope)
        if policy_version == LEGACY_SCOPE_POLICY_VERSION and scope is AnalysisScope.GLOBAL:
            # 社員MR may be newly included from the verified USER_MAP source.
            # Its catalog diagnostics cover labels absent from the old global
            # scope; retain them conservatively rather than claiming complete.
            label_catalog_status = uniform_text("user_map_label_catalog_status")
            label_catalog_issues = [str(value) for value in json_list(
                uniform_text("user_map_label_catalog_issues_json"),
                "user_map_label_catalog_issues_json",
            )]
        return _RosterSnapshot(
            rows=scope_rows,
            export_scopes=export_scopes,
            isolated_count=isolated_count,
            issue_counts=issue_counts,
            diagnostic_fingerprint=diagnostic_fingerprint,
            labels=label_rows,
            label_catalog_status=label_catalog_status,
            label_catalog_issues=label_catalog_issues,
        )

    @staticmethod
    def _content_diagnostics(
        *,
        roster: _RosterSnapshot,
        labels: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        label_diagnostics = labels or {
            "state": "complete",
            "labelCatalogStatus": "not_applicable",
            "issues": [],
        }
        roster_issues = [
            f"roster_{issue}" for issue in sorted(roster.issue_counts)
        ]
        issues = list(
            dict.fromkeys(
                [*list(label_diagnostics.get("issues") or []), *roster_issues]
            )
        )
        return {
            "state": (
                "degraded"
                if roster.isolated_count
                or label_diagnostics.get("state") != "complete"
                or issues
                else "complete"
            ),
            "labelCatalogStatus": str(
                label_diagnostics.get("labelCatalogStatus") or "not_applicable"
            ),
            "rosterStatus": (
                "partial" if roster.isolated_count else "available"
            ),
            **({"labelIssues": list(label_diagnostics["issues"])} if label_diagnostics.get("issues") else {}),
            "rosterIsolatedCount": roster.isolated_count,
            "rosterIssueCounts": dict(roster.issue_counts),
            "issues": issues,
        }

    @staticmethod
    def _label_diagnostics(
        *,
        snapshot: _RosterSnapshot,
    ) -> dict[str, Any]:
        issues = list(snapshot.label_catalog_issues)
        status = snapshot.label_catalog_status
        return {
            "state": (
                "complete" if status == "available" and not issues else "degraded"
            ),
            "labelCatalogStatus": status,
            "issues": issues,
        }

    def _summary_panel_scope(self, window, area_key, cohort, publication):
        snapshot = self._roster_snapshot(AnalysisScope.GLOBAL, publication=publication)
        roster = [row for row in snapshot.rows if summary_cohort_matches(row, cohort)
                  and (not area_key or str(row.get("area_key") or "") == area_key)]
        # The publication receipt covers the full roster, even on a filtered chart.
        metadata = {
            **self._scope_metadata(scope=AnalysisScope.GLOBAL, snapshot=snapshot, publication=publication, window=window),
            "cohort": SummaryCohort(cohort).value,
            "scopeUserCount": len(roster),
            "freshness": self._freshness(publication),
        }
        return snapshot, roster, metadata

    def _period_attempts(self, window, publication, roster):
        roster_ids = {str(person["roster_id"]) for person in roster}
        if not roster_ids:
            return []
        events = [
            row for row in self._analytics.overview_events(
                window=window, roster_ids=sorted(roster_ids),
                published_run_id=self._run_versioned_snapshot_id(publication),
            )
            if str(row.get("roster_id") or "") in roster_ids and bool(row.get("valid_question", True))
        ]
        return _attempt_rows(events)

    @_consistent_publication
    def _usage_panel(self, *, publication, window: MetricsTimeWindow, area_key: str = "", cohort: SummaryCohort = SummaryCohort.ALL) -> dict[str, Any]:
        _, roster, metadata = self._summary_panel_scope(window, area_key, cohort, publication)
        attempts = self._period_attempts(window, publication, roster)
        return {
            **metadata,
            **_usage_axes(_turns(attempts), attempts=attempts, window=window, data_through=_as_datetime(metadata["freshness"]["dataThrough"])),
            **_attempt_modes(attempts),
        }

    def environment(self, *, window: MetricsTimeWindow, area_key: str = "", cohort: SummaryCohort = SummaryCohort.ALL) -> dict[str, Any]:
        payload = self._usage_panel(window=window, area_key=area_key, cohort=cohort)
        for field in ("usageTrend", "requestTasks", "taskMeasurement"):
            payload.pop(field)
        return payload

    def trend(self, *, window: MetricsTimeWindow, area_key: str = "", cohort: SummaryCohort = SummaryCohort.ALL) -> dict[str, Any]:
        payload = self._usage_panel(window=window, area_key=area_key, cohort=cohort)
        for field in ("hourlyQuestions", "deviceDistribution", "deviceMeasurement", "modeDistribution", "modeMeasurement", "attemptModes", "attemptModeMeasurement"):
            payload.pop(field)
        return payload

    def _activity_rows(self, roster, window, publication):
        through = _as_datetime(publication.get("data_through"))
        history = {item["roster_id"]: item for item in self._analytics.activity_history(
            window=window, roster_ids=[person["roster_id"] for person in roster],
            published_run_id=self._run_versioned_snapshot_id(publication), data_through=through,
            news_published_run_id=str(publication.get("news_published_run_id") or ""),
        )} if roster else {}
        live = self._directory.activity_chat_history(roster, through=through, window=window, published=history) if roster and through else {}
        negatives = [person for person in roster
                     if (facts := history.get(person["roster_id"], {})).get("news_covered")
                     and not facts.get("has_history") and not facts.get("business_question_days")
                     and live.get(person["roster_id"], ChatUsage()).used is False]
        confirmed = self._directory.confirmed_activity_replays(
            negatives, chat_through=through,
            news_through={p["roster_id"]: _as_datetime(history[p["roster_id"]].get("news_data_through"))
                          for p in negatives},
        ) if negatives else set()
        business_days = _business_days(window)
        tokyo = ZoneInfo("Asia/Tokyo")
        rows = {}
        for person in roster:
            rid = person["roster_id"]
            facts = history.get(rid, {})
            chat = live.get(rid, ChatUsage())
            firestore_used = chat.used
            last = max((stamp for stamp in (_as_datetime(facts.get("last_used_at")), chat.latest)
                        if stamp is not None), default=None)
            usage_dates = set(facts.get("business_usage_dates") or [])
            usage_dates.update(chat.days)
            chat_covered = bool(through and REFRESH_POLICY.fresh_until(through) >= window.end_utc and facts)
            usage_covered = chat_covered and facts.get("news_period_covered", facts.get("news_covered"))
            used = bool(facts.get("has_history") or firestore_used)
            if not used and rid not in confirmed:
                used = None
            days = int(facts.get("business_question_days") or 0)
            level = _activity_level(days, business_days, used) if chat_covered else None
            rows[rid] = {
                "activity": level,
                "activityLabel": _ACTIVITY_LABELS[level] if level is not None else _ACTIVITY_DATA_GAP,
                "businessQuestionDays": days if chat_covered else None,
                "businessQuestionCount": int(facts.get("business_question_count") or 0) if chat_covered else None,
                "businessUsageDays": (len(usage_dates) if usage_covered and chat.complete
                                      and (usage_dates or used is not None) else None),
                "weekendQuestionCount": int(facts.get("weekend_question_count") or 0) if chat_covered else None,
                "activityLastUsedAt": last.astimezone(tokyo).isoformat() if last else None,
            }
        return rows

    @_consistent_publication
    def overview(self, *, publication, window: MetricsTimeWindow, area_key: str = "", cohort: SummaryCohort = SummaryCohort.ALL) -> dict[str, Any]:
        scope_snapshot, roster, metadata = self._summary_panel_scope(window, area_key, cohort, publication)
        data_through = _as_datetime(metadata["freshness"]["dataThrough"])
        attempts = self._period_attempts(window, publication, roster)
        events = _turns(attempts)
        active_ids = {str(item.get("roster_id") or "") for item in attempts}
        days_by_user: dict[str, set[str]] = defaultdict(set)
        for item in attempts:
            roster_id = str(item.get("roster_id") or "")
            days_by_user[roster_id].add(str(item.get("question_date") or ""))
        return {
            **metadata,
            "contentDiagnostics": self._content_diagnostics(roster=scope_snapshot),
            "analyticsQuality": _analytics_quality(
                events,
                source_pipeline=self._source_pipeline_quality(publication),
            ),
            "kpis": {
                "activeUsers": len(active_ids),
                "adoptionRate": _rate(len(active_ids), len(roster)),
                "returnRate": _return_rate(days_by_user, window=window),
                "questions": len(events),
                **_attempt_counts(attempts),
                "questionsPerActiveUser": _rate(len(events), len(active_ids)),
                "completeDelivery": _complete_delivery_measurement(attempts),
                "p95Latency": _complete_latency_measurement(attempts),
            },
            **_usage_axes(events, attempts=attempts, window=window, data_through=data_through),
            **_attempt_modes(attempts),
            **self._activity_distribution(roster, window, publication),
            **_overview_products(attempts, events),
        }

    @_consistent_publication
    def products(self, *, publication, window: MetricsTimeWindow, area_key: str = "", cohort: SummaryCohort = SummaryCohort.ALL) -> dict[str, Any]:
        _, roster, metadata = self._summary_panel_scope(window, area_key, cohort, publication)
        attempts = self._period_attempts(window, publication, roster)
        return {**metadata, **_overview_products(attempts, _turns(attempts))}

    @_consistent_publication
    def activity(self, *, publication, window: MetricsTimeWindow, area_key: str = "", cohort: SummaryCohort = SummaryCohort.ALL) -> dict[str, Any]:
        _, roster, metadata = self._summary_panel_scope(window, area_key, cohort, publication)
        return {**metadata, **self._activity_distribution(roster, window, publication)}

    def _activity_distribution(self, roster, window, publication):
        business_days = _business_days(window)
        activity_rows = self._activity_rows(roster, window, publication)
        levels = {rid: row["activity"] or "pending" for rid, row in activity_rows.items()}
        activity_counter = Counter(levels.values())
        by_area: dict[str, Counter[str]] = defaultdict(Counter)
        by_role: dict[str, Counter[str]] = defaultdict(Counter)
        roster_by_id = {str(item["roster_id"]): item for item in roster}
        for roster_id, level in levels.items():
            roster_user = roster_by_id[roster_id]
            by_area[
                display_area(str(roster_user.get("area_key") or ""))
            ][level] += 1
            by_role[str(roster_by_id[roster_id].get("role") or "-")][level] += 1
        return {
            "activityBusinessDays": business_days, "activityHeavyMinDays": (business_days + 1) // 2,
            "activityCoreMinDays": (business_days + 3) // 4, "activityUnclassified": activity_counter["pending"],
            "activityPendingReasons": {"question_coverage": activity_counter["pending"]} if activity_counter["pending"] else {},
            "activityDistribution": self._stacked_activity("", activity_counter)["segments"],
            "activityByArea": [self._stacked_activity(label, values) for label, values in sorted(by_area.items())],
            "activityByRole": [self._stacked_activity(label, values) for label, values in sorted(by_role.items())],
        }

    @staticmethod
    def _stacked_activity(label: str, values: Counter[str]) -> dict[str, Any]:
        total = sum(values.values())
        segments = [
            {"key": key, "label": _ACTIVITY_LABELS[key], "count": values[key], "rate": _rate(values[key], total)}
            for key in _ACTIVITY_ORDER
        ]
        if pending := values["pending"]:
            segments.append({"key": "pending", "label": _ACTIVITY_DATA_GAP, "count": pending, "rate": _rate(pending, total)})
        return {
            "label": label,
            "total": total,
            "segments": segments,
        }

    @_consistent_publication
    def regions(self, *, publication, window: MetricsTimeWindow, cohort: SummaryCohort = SummaryCohort.ALL) -> dict[str, Any]:
        freshness = self._freshness(publication)
        roster_snapshot = self._roster_snapshot(
            AnalysisScope.GLOBAL,
            publication=publication,
        )
        roster = [item for item in roster_snapshot.rows if summary_cohort_matches(item, cohort)]
        roster_ids = {str(item["roster_id"]) for item in roster}
        events = [
            item for item in self._analytics.overview_events(
                window=window, roster_ids=sorted(roster_ids),
                published_run_id=self._run_versioned_snapshot_id(publication),
            )
            if str(item.get("roster_id") or "") in roster_ids and bool(item.get("valid_question", True))
        ]
        by_area_users: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for user in roster:
            by_area_users[str(user.get("area_key") or "")].append(user)
        events_by_area: dict[str, list[dict[str, Any]]] = defaultdict(list)
        area_by_user = {str(user["roster_id"]): str(user["area_key"]) for user in roster}
        for event in events:
            events_by_area[area_by_user[str(event["roster_id"])]].append(event)
        regions = []
        for area_key, users in sorted(by_area_users.items()):
            area_events = events_by_area.get(area_key, [])
            active = {str(item.get("roster_id") or "") for item in area_events}
            days: dict[str, set[str]] = defaultdict(set)
            for item in area_events:
                days[str(item.get("roster_id") or "")].add(str(item.get("question_date") or ""))
            regions.append({
                "areaKey": area_key,
                "area": display_area(area_key),
                "rosterUsers": len(users),
                "activeUsers": len(active),
                "questions": len(_turns(_attempt_rows(area_events))),
                "adoptionRate": _rate(len(active), len(users)),
                "returnRate": _return_rate(days, window=window),
            })
        regions.sort(
            key=lambda item: (
                item["adoptionRate"] if item["adoptionRate"] is not None else -1,
                item["activeUsers"],
                item["questions"],
            ),
            reverse=True,
        )
        return {
            **self._scope_metadata(
                scope=AnalysisScope.GLOBAL,
                snapshot=roster_snapshot,
                publication=publication,
                window=window,
            ),
            "contentDiagnostics": self._content_diagnostics(
                roster=roster_snapshot
            ),
            "cohort": SummaryCohort(cohort).value,
            "scopeUserCount": len(roster),
            "freshness": freshness,
            "regions": regions,
        }

    def _users_for_scope(
        self,
        *,
        publication,
        scope: AnalysisScope,
        cohort: SummaryCohort = SummaryCohort.ALL,
        q: str = "",
        area_key: str = "",
        activity: str = "",
        sort: str = "last_desc",
        filters: UserFilters | None = None,
        window: MetricsTimeWindow,
    ) -> dict[str, Any]:
        freshness = self._freshness(publication)
        scope_snapshot = self._roster_snapshot(
            scope,
            publication=publication,
        )
        scope_roster = [
            item for item in scope_snapshot.rows
            if scope is not AnalysisScope.GLOBAL or summary_cohort_matches(item, cohort)
        ]
        roster = [
            item
            for item in scope_roster
            if not area_key or str(item.get("area_key") or "") == area_key
        ]
        run_id = self._run_versioned_snapshot_id(publication)
        roster_ids = {str(item["roster_id"]) for item in roster}
        # These reads all use the same publication. Overlap their network waits
        # instead of making the list wait for three consecutive round trips.
        with ThreadPoolExecutor(max_workers=2) as pool:
            metric_read = pool.submit(
                self._analytics.user_metrics, window=window,
                data_through=_as_datetime(publication.get("data_through")), published_run_id=run_id,
            )
            event_read = pool.submit(
                self._analytics.overview_events, window=window,
                roster_ids=sorted(roster_ids), published_run_id=run_id,
            )
            activity_rows = self._activity_rows(roster, window, publication)
            metrics = {str(item.get("roster_id") or ""): item for item in metric_read.result()}
            completion_by_user: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for item in event_read.result():
                person = str(item.get("roster_id") or "")
                if person in roster_ids and bool(item.get("valid_question", True)):
                    completion_by_user[person].append(item)
        attempts_by_user = {rid: _attempt_rows(items) for rid, items in completion_by_user.items()}
        label_diagnostics = self._label_diagnostics(
            snapshot=scope_snapshot
        )
        content_diagnostics = self._content_diagnostics(
            roster=scope_snapshot,
            labels=label_diagnostics,
        )
        attach_person_numbers(roster, self._directory)
        keyword = str(q or "").strip().lower()
        rows = []
        selected_storage_keys = set()
        selected_filters = (filters or UserFilters()).model_dump(exclude_defaults=True)
        activity_filters = selected_filters.get("activityLevel", [])
        if "no_record" in activity_filters or "-" in activity_filters:
            # Map saved filters to the current public activity bands.
            selected_filters["activityLevel"] = [*activity_filters, "dormant"]
            if "-" in activity_filters:
                selected_filters["activityLevel"].append("data_gap")
        options: dict[str, set[str]] = {key: set() for key in UserFilters.model_fields}
        for user in roster:
            facets = _filter_facets(user)
            metric = metrics.get(str(user["roster_id"]), {})
            person_activity = activity_rows[user["roster_id"]]
            level = person_activity["activity"]
            if activity and activity != level:
                continue
            number = analytics_person_number(user)
            if keyword and not matches_person_number(user, keyword):
                continue
            selected_events = attempts_by_user.get(str(user["roster_id"]), [])
            row = {
                "rosterId": number,
                "area": user["area"],
                "areaKey": user["area_key"],
                "employmentType": facets["employmentType"],
                "hireYear": user.get("hire_year"),
                "workplace": display_workplace(user.get("workplace")),
                "role": str(user.get("role") or ""),
                "department": str(user.get("department") or ""),
                "lastActiveAt": person_activity["activityLastUsedAt"] or "",
                "activeDays7": int(metric.get("active_days_7") or 0),
                "userMessageCount7": int(metric.get("user_message_count_7") or 0),
                "activeDaysInPeriod": person_activity["businessUsageDays"],
                "userMessageCountInPeriod": len(_turns(selected_events)),
                "modes": _attempt_modes(_turns(selected_events))["attemptModes"],
                "attemptModes": _attempt_modes(selected_events)["attemptModes"],
                **_attempt_counts(selected_events),
                "p95Latency": _complete_latency_measurement(selected_events),
                "completeDelivery": _complete_delivery_measurement(selected_events),
                **person_activity,
            }
            facets.update(_usage_facets(row, window.timezone))
            for key, value in facets.items():
                options[key].add(value)
            if any(facets[key] not in values for key, values in selected_filters.items() if values):
                continue
            selected_storage_keys.add(str(user["roster_id"]))
            rows.append(row)
        if scope_snapshot.isolated_count and scope is AnalysisScope.GLOBAL:
            content_diagnostics["exportScopeConfirmed"] = export_scope_confirmed(
                scope_snapshot.export_scopes, cohort=cohort, area_key=area_key,
                filters=selected_filters, roster_ids=selected_storage_keys,
            )
        # Stable secondary key, including rows with missing measurements.
        rows.sort(key=lambda row: row["rosterId"])
        column, direction = sort.rsplit("_", 1)
        columns = {
            "id": "rosterId", "name": "rosterId", "area": "area", "role": "role",
            "employment": "employmentType", "year": "hireYear", "last": "lastActiveAt",
            "days": "activeDaysInPeriod", "messages": "userMessageCountInPeriod",
            "activity": "activity",
        }

        def sort_value(row: dict[str, Any]) -> Any:
            if column == "success":
                return row["completeDelivery"]["value"]
            if column == "activity":
                return -_ACTIVITY_ORDER.index(row["activity"]) if row["activity"] else None
            return row[columns[column]]

        measured = [row for row in rows if sort_value(row) not in (None, "")]
        missing = [row for row in rows if sort_value(row) in (None, "")]
        rows = sorted(measured, key=sort_value, reverse=direction == "desc") + missing
        return {
            **self._scope_metadata(
                scope=scope,
                snapshot=scope_snapshot,
                publication=publication,
                window=window,
            ),
            "contentDiagnostics": content_diagnostics,
            "cohort": SummaryCohort(cohort).value,
            "scopeUserCount": len(roster),
            "freshness": freshness,
            "usageFingerprint": _usage_fingerprint(
                (row["rosterId"], row["lastActiveAt"], row["activeDaysInPeriod"], row["activity"])
                for row in rows
            ),
            "filterOptions": {key: sorted(values) for key, values in options.items()},
            "users": rows,
        }

    @_consistent_publication(diagnostics=False)
    def overview_users(
        self,
        *,
        publication,
        cohort: SummaryCohort = SummaryCohort.ALL,
        q: str = "",
        area_key: str = "",
        activity: str = "",
        sort: str = "last_desc",
        filters: UserFilters | None = None,
        window: MetricsTimeWindow,
    ) -> dict[str, Any]:
        return self._users_for_scope(
            publication=publication, scope=AnalysisScope.GLOBAL,
            cohort=cohort,
            q=q,
            area_key=area_key,
            activity=activity,
            sort=sort,
            filters=filters,
            window=window,
        )

    @_consistent_publication(diagnostics=False)
    def users(
        self,
        *,
        publication,
        q: str = "",
        area_key: str = "",
        activity: str = "",
        sort: str = "last_desc",
        filters: UserFilters | None = None,
        window: MetricsTimeWindow,
    ) -> dict[str, Any]:
        return self._users_for_scope(
            publication=publication, scope=AnalysisScope.USER_MAP,
            q=q,
            area_key=area_key,
            activity=activity,
            sort=sort,
            filters=filters,
            window=window,
        )

    @_consistent_publication
    def user_log_rows(
        self, *, publication, window: MetricsTimeWindow, scope: AnalysisScope, columns, history=None,
        selection_window: MetricsTimeWindow | None = None,
        roster_id: str = "", cohort: SummaryCohort = SummaryCohort.ALL, q: str = "",
        area_key: str = "", activity: str = "", filters: UserFilters | None = None, expected_run: str = "",
    ) -> dict[str, Any]:
        run = self._run_versioned_snapshot_id(publication)
        if expected_run and expected_run != run:
            raise AnalyticsSnapshotConflictError("The displayed publication has changed")
        snapshot = self._roster_snapshot(scope, publication=publication)
        scoped = snapshot.rows
        attach_person_numbers(scoped, self._directory)
        user = None
        if scope == AnalysisScope.USER_MAP:
            matches = [row for row in scoped if matches_person_number(row, roster_id)]
            if len(matches) != 1:
                raise KeyError("user not found")
            user, = matches
            scoped = matches
        elif scope == AnalysisScope.GLOBAL and not roster_id:
            scoped = [row for row in scoped if summary_cohort_matches(row, cohort)]
        else:
            raise ValueError("invalid log export scope")

        selected_filters = (filters or UserFilters()).model_dump(exclude_defaults=True)
        usage_filtered = bool(_USAGE_FILTER_FIELDS.intersection(selected_filters))
        selection_window = selection_window or window
        matched_numbers = None
        usage_fingerprint = ""
        if usage_filtered or activity:
            table = self._users_for_scope(publication=publication, scope=scope, cohort=cohort, q=q, area_key=area_key,
                                          activity=activity, filters=filters, window=selection_window)
            matched_numbers = {row["rosterId"] for row in table["users"]}
            usage_fingerprint = table["usageFingerprint"]
        selected = {}
        for row in scoped:
            if area_key and row["area_key"] != area_key or q and not matches_person_number(row, q.lower()):
                continue
            if matched_numbers is not None and analytics_person_number(row) not in matched_numbers:
                continue
            facets = _filter_facets(row)
            if any(values and facets[key] not in values for key, values in selected_filters.items() if key in facets):
                continue
            selected[row["roster_id"]] = row
        if snapshot.isolated_count and not export_scope_confirmed(
            snapshot.export_scopes, roster_ids=selected, user=user, cohort=cohort, area_key=area_key, filters=selected_filters,
        ):
            raise AnalyticsSnapshotConflictError("公開名簿の出力対象を確認できません。")
        with_text = bool({"questionText", "answerText"}.intersection(columns))
        events = self._analytics.user_log_events(window=window, roster_ids=list(selected), published_run_id=run,
                                                 include_message_ids=with_text) if selected else []
        attempts = _attempt_rows([event for event in events if event.get("roster_id") in selected and event.get("valid_question")])
        result = []
        text_groups = defaultdict(list)
        for event in attempts:
            at = _as_datetime(event.get("question_ts"))
            if at is None or not window.start_utc <= at < window.end_utc:
                continue
            owner = selected[event["roster_id"]]
            if owner.get("user_id") and event.get("user_id") != owner["user_id"]:
                raise AnalyticsSnapshotConflictError("公開名簿と質問ログの所有者が一致しません。")
            outcome = _complete_delivery_measurement([event])["value"]
            space = event.get("space_id")
            values = {
                "questionAt": at.astimezone(ZoneInfo(window.timezone)).strftime("%Y-%m-%d %H:%M:%S"),
                "department": display_department(owner["department"]), "area": owner["area"],
                "team": (owner.get("team") or "") if summary_cohort_matches(owner) else "",
                "space": {"lcs": "LCS", "misw": "MisW"}.get(space, "帰属未確認"),
                "attemptType": ("初回質問" if event["is_turn_start"] else "同一質問の追加試行")
                               if event["turn_linked"] else "質問との対応未確認",
                "mode": MODE_LABELS.get(_measured_dimension(event, "mode"), "モード判定不可"),
                "product": "、".join(dict.fromkeys(event.get("product_names") or [event.get("primary_product_name") or ""]))
                           if _product_is_measured(event) else "",
                "taskTypes": "、".join(analytics_task_label(task) for task in _tasks_for_measured_item(event)),
                "category": question_category_label(event["primary_question_category"])
                            if _classification_is_measured(event) and event.get("primary_question_category") else "",
                "device": {"desktop": "PC", "mobile": "モバイル"}.get(_measured_dimension(event, "device_class"), ""),
                "outcome": "未計測" if outcome is None else "成功" if outcome else "不成功",
                "latencyMs": _complete_latency_measurement([event])["valueMs"],
                "questionText": "", "answerText": "",
            }
            output = {col: values[col] for col in columns}
            result.append(output)
            if with_text and space in ("lcs", "misw") and event.get("conversation_id"):
                text_groups[(owner["roster_id"], space, event["conversation_id"])].append((event, output))
        if text_groups:
            if history is None:
                raise RuntimeError("conversation reader required for question/answer text")
            self._fill_log_text(text_groups, scope=scope, history=history, columns=columns)
        return {**self._scope_metadata(scope=scope, snapshot=snapshot, publication=publication, window=window),
                "freshness": self._freshness(publication), "usageFingerprint": usage_fingerprint, "rows": result}

    def _fill_log_text(self, groups, *, scope, history, columns):
        # The published roster provides the report population. Verify today's binding and
        # membership before loading any live message, including re-used or revoked identities.
        records = read_canonical_roster_collection(self._directory.list_users(include_inactive=True))
        people = {item.value["roster_id"]: item.value for item in records
                  if item.identity_eligible and item.evaluation.membership.includes(scope)}
        eligible_groups = {}
        for group, pairs in groups.items():
            person = people.get(group[0])
            if person and person.get("user_id"):
                eligible = [(event, row) for event, row in pairs if event.get("user_id") == person["user_id"]]
                if eligible:
                    eligible_groups[group] = eligible
        sources = {space: history.for_space(space) for space in {key[1] for key in eligible_groups}}
        owner_keys = {(person, space) for person, space, _ in eligible_groups if sources[space] is not None}

        def resolve(key):
            person, space = key
            status, root = sources[space].resolve_owner(people[person])
            return root if status == "ready" else ""

        def read(group):
            person, space, conversation_id = group
            pairs = eligible_groups[group]
            texts = sources[space].log_texts(chat_user_id=owners[person, space], conversation_id=conversation_id,
                                            events=[event for event, _ in pairs], columns=columns)
            return pairs, texts

        # Each conversation has its own read transaction. Limit both types of RPC
        # concurrently; fill the already ordered output rows on the calling thread.
        with ThreadPoolExecutor(max_workers=4) as pool:
            keys = sorted(owner_keys)
            owners = dict(zip(keys, pool.map(resolve, keys)))
            work = (group for group in eligible_groups if owners.get(group[:2]))
            for pairs, texts in pool.map(read, work):
                for (_, output), bodies in zip(pairs, texts, strict=True):
                    output.update(bodies)

    def _personal_roster(self, number, publication):
        snapshot = self._roster_snapshot(AnalysisScope.USER_MAP, publication=publication)
        attach_person_numbers(snapshot.rows, self._directory)
        user = next((row for row in snapshot.rows if matches_person_number(row, number)), None)
        if user is None:
            raise KeyError("user not found")
        return user, snapshot

    @staticmethod
    def _same_peer_group(user, row, field):
        value = user[field]
        if str(value or "").strip() in ("", "-", "未設定"):
            return False
        return row[field] == value

    def _comparison_population(self, roster, user):
        return [row for row in roster if row["roster_id"] == user["roster_id"]
                or self._same_peer_group(user, row, "area") or self._same_peer_group(user, row, "role")]

    def _personal_metrics(self, population, window, publication):
        ids = {str(row["roster_id"]) for row in population}
        grouped = defaultdict(list)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(
                self._analytics.overview_events, window=window, roster_ids=sorted(ids),
                published_run_id=self._run_versioned_snapshot_id(publication),
            )
            usage = self._activity_rows(population, window, publication)
            for item in pending.result():
                person = str(item.get("roster_id") or "")
                if person in ids and bool(item.get("valid_question", True)):
                    grouped[person].append(item)
        return grouped, usage

    @staticmethod
    def _personal_usage_fingerprint(usage):
        return _usage_fingerprint(
            (rid, row["activityLastUsedAt"], row["businessUsageDays"], row["activity"])
            for rid, row in usage.items()
        )

    def _personal_comparisons(self, user, population, events, usage):
        return {field: self._peer_comparison(user=user, roster=population, events=events, usage=usage, field=field)
                for field in ("area", "role")}

    @_consistent_publication(diagnostics=False)
    def user_comparisons(self, roster_id, *, publication, window, expected_run, expected_news_run):
        if _publication_versions(publication) != (expected_run, expected_news_run):
            raise AnalyticsSnapshotConflictError("The displayed publication has changed")
        user, snapshot = self._personal_roster(roster_id, publication)
        population = self._comparison_population(snapshot.rows, user)
        events, usage = self._personal_metrics(population, window, publication)
        return {
            **self._scope_metadata(scope=AnalysisScope.USER_MAP, snapshot=snapshot,
                                   publication=publication, window=window),
            "rosterId": analytics_person_number(user),
            "personalUsageFingerprint": self._personal_usage_fingerprint({user["roster_id"]: usage[user["roster_id"]]}),
            "usageFingerprint": self._personal_usage_fingerprint(usage),
            "comparisons": self._personal_comparisons(user, population, events, usage),
        }

    @_consistent_publication
    def user_detail(self, roster_id: str, *, publication, window: MetricsTimeWindow,
                    export_receipt: bool = False, defer_comparisons: bool = False) -> dict[str, Any]:
        freshness = self._freshness(publication)
        data_through = _as_datetime(freshness.get("dataThrough"))
        user, peer_snapshot = self._personal_roster(roster_id, publication)
        # Exports and older clients keep the full peer population and original receipt.
        number = roster_id if export_receipt else analytics_person_number(user)
        roster_id = str(user["roster_id"])
        compared = self._comparison_population(peer_snapshot.rows, user)
        population = [user] if defer_comparisons else compared
        peer_events, person_usage = self._personal_metrics(population, window, publication)
        events = peer_events[roster_id]
        label_diagnostics = self._label_diagnostics(
            snapshot=peer_snapshot
        )
        content_diagnostics = self._content_diagnostics(
            roster=peer_snapshot,
            labels=label_diagnostics,
        )
        if peer_snapshot.isolated_count:
            comparison_ids = [row["roster_id"] for row in compared]
            content_diagnostics["exportScopeConfirmed"] = export_scope_confirmed(
                peer_snapshot.export_scopes, roster_ids=comparison_ids, user=user,
            )
        attempts = _attempt_rows(events)
        events = _turns(attempts)
        day_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in attempts:
            day_rows[str(item.get("question_date") or "")].append(item)
        measured_product_rows = [item for item in events if _product_is_measured(item)]
        products = Counter(
            str(item.get("primary_product_name") or "")
            for item in measured_product_rows
            if str(item.get("primary_product_name") or "")
        )
        product_candidate_count = sum(
            int(item.get("product_candidate_count") or 0)
            for item in measured_product_rows
        )
        product_resolved_count = sum(
            int(item.get("product_resolved_count") or 0)
            for item in measured_product_rows
        )
        product_unresolved_questions = sum(
            int(item.get("product_resolved_count") or 0)
            < int(item.get("product_candidate_count") or 0)
            for item in measured_product_rows
        )
        tasks = Counter()
        task_measured_count = 0
        for item in events:
            source_tasks = _tasks_for_measured_item(item)
            if source_tasks:
                task_measured_count += 1
            for task in source_tasks:
                tasks[task] += 1
        measured_category_rows = [item for item in events if _classification_is_measured(item)]
        categories = Counter(
            analytics_question_category(item.get("primary_question_category")).value
            for item in measured_category_rows
        )
        product_measured_count = len(measured_product_rows)
        measured_modes = [
            value
            for item in events
            if (value := _measured_dimension(item, "mode")) is not None
        ]
        measured_devices = [
            value
            for item in events
            if (value := _measured_dimension(item, "device_class")) is not None
        ]
        modes = Counter(measured_modes)
        devices = Counter(measured_devices)
        usage = person_usage[roster_id]
        active_days = usage["businessUsageDays"]
        weekday_questions = sum(
            stamp.astimezone(ZoneInfo("Asia/Tokyo")).weekday() < 5
            for item in events if (stamp := _as_datetime(item.get("question_ts"))) is not None
        )
        partial_days = _partial_published_days(
            window,
            data_through=data_through,
        )
        return {
            **self._scope_metadata(
                scope=AnalysisScope.USER_MAP,
                snapshot=peer_snapshot,
                publication=publication,
                window=window,
            ),
            "contentDiagnostics": content_diagnostics,
            "freshness": freshness,
            "analyticsQuality": _analytics_quality(
                events,
                source_pipeline=self._source_pipeline_quality(publication),
            ),
            "usageFingerprint": self._personal_usage_fingerprint(person_usage),
            "profile": {
                "rosterId": number,
                "area": user["area"],
                "workplace": display_workplace(user["workplace"]),
                "role": user["role"],
                "department": user["department"],
                "hireYear": user.get("hire_year"),
                "employmentType": employment_type(user.get("role"), user.get("department")),
                "mrExperience": user.get("mr_experience") or "-",
            },
            "summary": {
                "lastActiveAt": usage["activityLastUsedAt"] or "",
                "activeDays": active_days,
                "questions": len(events),
                **_attempt_counts(attempts),
                "questionsPerActiveDay": _rate(weekday_questions, active_days) if active_days is not None else None,
                "completeDelivery": _complete_delivery_measurement(attempts),
                "p95Latency": _complete_latency_measurement(attempts),
            },
            **({"comparisonsDeferred": True} if defer_comparisons else {
                "comparisons": self._personal_comparisons(user, population, peer_events, person_usage),
            }),
            "trend": [
                {
                    "date": day,
                    "questions": len(_turns(day_rows.get(day, []))),
                    **_attempt_counts(day_rows.get(day, [])),
                    "completeDelivery": _complete_delivery_measurement(
                        day_rows.get(day, [])
                    ),
                    "isPartial": day in partial_days,
                }
                for day in _visible_date_axis(
                    window,
                    data_through=data_through,
                    observed_dates=set(day_rows),
                )
            ],
            "products": [{"label": key, "count": value} for key, value in products.most_common(10)],
            "productResolution": {
                "primaryProductQuestionCount": sum(products.values()),
                "candidateCount": product_candidate_count,
                "resolvedCount": product_resolved_count,
                "unresolvedQuestions": product_unresolved_questions,
                "resolutionRate": _rate(
                    product_resolved_count,
                    product_candidate_count,
                ),
                **_measurement_coverage(
                    product_measured_count,
                    len(events),
                    unmeasured_rows=[item for item in events if not _product_is_measured(item)],
                ),
            },
            "tasks": _distribution(
                tasks,
                {key: analytics_task_label(key) for key in tasks},
            ),
            "taskMeasurement": _measurement_coverage(
                task_measured_count,
                len(events),
                unmeasured_rows=[item for item in events if not _tasks_for_measured_item(item)],
            ),
            "questionCategories": _distribution(
                categories,
                {key: question_category_label(key) for key in categories},
            ),
            "questionCategoryMeasurement": _measurement_coverage(
                len(measured_category_rows),
                len(events),
                unmeasured_rows=[item for item in events if not _classification_is_measured(item)],
            ),
            **_attempt_modes(attempts),
            "modes": _mode_distribution(modes),
            "modeMeasurement": _measurement_coverage(
                len(measured_modes),
                len(events),
                unmeasured_rows=[
                    item
                    for item in events
                    if _measured_dimension(item, "mode") is None
                ],
            ),
            "devices": _distribution(devices, {"desktop": "PC", "mobile": "モバイル"}),
            "deviceMeasurement": _measurement_coverage(
                len(measured_devices),
                len(events),
                unmeasured_rows=[
                    item
                    for item in events
                    if _measured_dimension(item, "device_class") is None
                ],
            ),
        }

    @staticmethod
    def _peer_comparison(
        *,
        user: dict[str, Any],
        roster: list[dict[str, Any]],
        events: dict[str, list[dict[str, Any]]],
        usage: dict[str, dict[str, Any]],
        field: str,
    ) -> dict[str, Any]:
        label = str(user.get(field) or "-")
        selected_roster_id = str(user.get("roster_id") or "")
        peers = [
            item
            for item in roster
            if str(item.get("roster_id") or "") != selected_roster_id
            and AnalyticsService._same_peer_group(user, item, field)
        ]
        questions = [len(_turns(_attempt_rows(events.get(str(item["roster_id"]), [])))) for item in peers]
        active_days = [days for item in peers
                       if (days := usage[item["roster_id"]]["businessUsageDays"]) is not None]
        complete_rates: list[float] = []
        unmeasured_reasons: list[str] = []
        for item in peers:
            peer_rows = _attempt_rows(events.get(str(item["roster_id"]), []))
            if not peer_rows:
                unmeasured_reasons.append("no_usage")
                continue
            measurement = _complete_delivery_measurement(peer_rows)
            if measurement["value"] is not None:
                complete_rates.append(float(measurement["value"]))
            else:
                unmeasured_reasons.append(str(measurement["measurementReason"]))
        complete_delivery_coverage = _measurement_coverage(
            len(complete_rates),
            len(peers),
            unmeasured_reasons=unmeasured_reasons,
        )
        return {
            "label": label,
            "peerCount": len(peers),
            "minimumPeerCount": MINIMUM_COMPARISON_PEERS,
            "activeDaysPeerCount": len(active_days),
            "averageQuestions": sum(questions) / len(questions) if len(questions) >= MINIMUM_COMPARISON_PEERS else None,
            "averageActiveDays": sum(active_days) / len(active_days) if len(active_days) >= MINIMUM_COMPARISON_PEERS else None,
            "averageCompleteDelivery": {
                "value": (
                    sum(complete_rates) / len(complete_rates)
                    if len(complete_rates) >= MINIMUM_COMPARISON_PEERS
                    else None
                ),
                **complete_delivery_coverage,
            },
        }
