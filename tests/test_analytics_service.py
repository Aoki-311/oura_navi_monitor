from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from person_number_fixtures import TestNumberDirectory, expected_number

from app.domain.analysis_scopes import AnalysisScope, SCOPE_POLICY_VERSION
from app.jobs.project_firestore import FirestoreProjector
from app.services.analytics_service import (
    AnalyticsService as _ProductionAnalyticsService,
    AnalyticsSnapshotConflictError,
    _activity_level, _business_days,
    _published_hour_axis,
)
from app.domain.chat_usage import ChatUsage
from app.settings import Settings
from app.time_window import MetricsTimeWindow


class _Pipeline:
    @staticmethod
    def data_through():
        return datetime.now(timezone.utc)


class _StalePipeline:
    @staticmethod
    def data_through():
        return datetime.now(timezone.utc) - timedelta(days=2)


class _QualityPipeline:
    @staticmethod
    def publication_snapshot():
        return {
            "data_through": datetime.now(timezone.utc),
            "published_run_id": "run-1",
            "latest_run_id": "run-1",
            "latest_run_status": "succeeded",
            "latest_run_error_code": "",
            "latest_run_finished_at": datetime.now(timezone.utc),
            "quarantined_event_count": 2,
            "deduplicated_delivery_count": 3,
            "repaired_duplicate_fact_count": 1,
            "axis_unmeasured_finding_count": 4,
            "batch_blocking_failure_count": 0,
        }


class _UnavailableDiagnosticsPipeline:
    @staticmethod
    def publication_snapshot():
        return {
            "publication_state_available": True,
            "data_through": datetime.now(timezone.utc),
            "published_run_id": "last-known-good-run",
            "quality_diagnostics_available": False,
            "quality_diagnostics_error_code": "schema_unavailable",
        }


class _UnavailablePublicationStatePipeline:
    @staticmethod
    def publication_snapshot():
        return {
            "publication_state_available": False,
            "publication_state_error_code": "provider_unavailable",
            "quality_diagnostics_available": False,
            "quality_diagnostics_error_code": "publication_state_unavailable",
        }


class _Directory(TestNumberDirectory):
    def __init__(self) -> None:
        self.labels = []
        self.users = [
            {
                "roster_id": "field_1",
                "name": "利用者",
                "email": "field@example.com",
                "area": "関西",
                "area_key": "関西",
                "workplace": "大阪",
                "role": "本社MR",
                "department": "DM専任",
                "mr_experience": "10年",
                "label_ids": [],
                "is_active": True,
            },
            {
                "roster_id": "hq_1",
                "name": "本社利用者",
                "email": "hq@example.com",
                "area": "本社",
                "area_key": "本社・虎ノ門",
                "workplace": "虎ノ門",
                "role": "本部メンバー",
                "department": "DM本社",
                "mr_experience": "-",
                "label_ids": [],
                "is_active": True,
            },
        ]

    def list_users(self, *, include_inactive: bool = True):
        return list(self.users)

    def get_user(self, roster_id: str):
        return next((item for item in self.users if item["roster_id"] == roster_id), None)

    def list_labels(self, *, include_inactive: bool = True):
        return list(self.labels)


class _Analytics:
    def __init__(self, rows, metrics=None):
        # Each simple test fixture represents a separate accepted turn unless it
        # provides its own IDs, with the same duration flag as the fact reader.
        self.rows = [
            {"conversation_id": "fixture", "turn_id": f"turn-{i}", "space_id": "lcs",
             "latency_verified": isinstance(row.get("total_latency_ms"), int), **row}
            for i, row in enumerate(rows)
        ]
        self.metrics = list(metrics or [])
        self.metric_windows = []
        self.published_roster_rows = []

    def published_roster_snapshot(self, *, published_run_id):
        return [
            dict(item)
            for item in self.published_roster_rows
            if str(item.get("snapshot_run_id") or "") == published_run_id
        ]

    def overview_events(self, **_kwargs):
        return list(self.rows)

    def activity_history(self, *, window, roster_ids, data_through, **kwargs):
        from zoneinfo import ZoneInfo
        from app.services.analytics_service import _attempt_rows, _as_datetime
        records = []
        for rid in roster_ids:
            attempts = _attempt_rows([r for r in self.rows if r.get("roster_id") == rid and r.get("valid_question", True)])
            times = [dt for r in attempts if (dt := _as_datetime(r.get("question_ts"))) and data_through and dt < data_through]
            days = [stamp.astimezone(ZoneInfo("Asia/Tokyo")).date() for stamp in times if window.start_utc <= stamp < window.end_utc]
            weekdays = [day for day in days if day.weekday() < 5]
            records.append({"roster_id":rid, "business_question_days":len(set(weekdays)),
                            "business_question_count":len(weekdays), "weekend_question_count":len(days)-len(weekdays),
                            "business_usage_dates":sorted(set(weekdays)), "has_history":bool(times),
                            "last_used_at":max(times,default=None), "news_covered":True})
        return records

    def user_metrics(self, *, window, **_kwargs):
        self.metric_windows.append(window)
        return list(self.metrics)

    def user_detail_events(self, **_kwargs):
        return list(self.rows)


class _PublishedScopePipeline:
    """Test adapter for one atomically published BQ roster projection."""

    def __init__(self, source, *, run_id: str, fingerprints: dict[str, str]):
        self._source = source
        self._run_id = run_id
        self._fingerprints = dict(fingerprints)

    def publication_snapshot(self):
        reader = getattr(self._source, "publication_snapshot", None)
        if callable(reader):
            snapshot = dict(reader() or {})
        else:
            snapshot = {"data_through": self._source.data_through()}
        if snapshot.get("publication_state_available") is False:
            return snapshot
        snapshot.update(
            {
                "publication_state_available": True,
                "published_run_id": str(snapshot.get("published_run_id") or self._run_id),
                "scope_policy_version": SCOPE_POLICY_VERSION,
                **self._fingerprints,
            }
        )
        return snapshot


class _MissingScopeReceiptPipeline:
    @staticmethod
    def publication_snapshot():
        return {
            "publication_state_available": True,
            "data_through": datetime.now(timezone.utc),
            "published_run_id": "legacy-run",
        }


class _ContractRecordingAnalytics(_Analytics):
    def __init__(self):
        super().__init__([])
        self.query_run_ids: list[str | None] = []

    def overview_events(self, **kwargs):
        self.query_run_ids.append(kwargs.get("published_run_id"))
        return []

    def activity_history(self, **kwargs):
        self.query_run_ids.append(kwargs.get("published_run_id"))
        return []


def AnalyticsService(*, analytics, pipeline, directory, settings):
    """Build production service tests around a frozen published projection.

    This deliberately snapshots the directory once. Mutating the Firestore
    double after construction must not alter an analytics response.
    """

    projector = object.__new__(FirestoreProjector)
    projector._directory = directory
    projection = projector.user_scope_rows()
    base_snapshot_reader = getattr(pipeline, "publication_snapshot", None)
    base_snapshot = (
        dict(base_snapshot_reader() or {})
        if callable(base_snapshot_reader)
        else {}
    )
    run_id = str(base_snapshot.get("published_run_id") or "run-1")
    frozen_at = datetime(2026, 8, 30, tzinfo=timezone.utc)
    analytics.published_roster_rows = [
        {
            **dict(row),
            "snapshot_run_id": run_id,
            "snapshot_created_at": frozen_at,
        }
        for row in projection
    ]
    return _ProductionAnalyticsService(
        analytics=analytics,
        pipeline=_PublishedScopePipeline(
            pipeline,
            run_id=run_id,
            fingerprints=projection.fingerprints,
        ),
        directory=directory,
        settings=settings,
    )


def _window(now: datetime) -> MetricsTimeWindow:
    return MetricsTimeWindow(
        start_utc=now - timedelta(days=7),
        end_utc=now,
        timezone="Asia/Tokyo",
        source="days",
        preset="",
        requested_days=7,
        bucket_minutes=1440,
    )


def test_independent_usage_panels_share_overview_formulas_without_activity_query():
    now = datetime.now(timezone.utc)
    rows = [
        {"roster_id": "field_1", "valid_question": True,
         "question_ts": now - timedelta(hours=2), "question_date": now.date().isoformat(),
         "device_class": "desktop", "mode": "internal"},
        {"roster_id": "field_1", "valid_question": True,
         "question_ts": now - timedelta(hours=1), "question_date": now.date().isoformat(),
         "device_class": "mobile", "mode": "websearch"},
    ]
    analytics = _Analytics(rows)
    service = AnalyticsService(analytics=analytics, pipeline=_Pipeline(), directory=_Directory(), settings=Settings())
    expected = service.overview(window=_window(now))

    def unexpected_activity(**kwargs):
        raise AssertionError("independent usage panel must not reload activity")

    analytics.activity_history = unexpected_activity
    environment = service.environment(window=_window(now))
    trend = service.trend(window=_window(now))
    for key in ("hourlyQuestions", "deviceDistribution", "modeDistribution"):
        assert environment[key] == expected[key]
    assert "kpis" not in environment and "activityDistribution" not in environment
    assert trend["usageTrend"] == expected["usageTrend"]
    assert "deviceDistribution" not in trend


def test_independent_product_and_activity_queries_match_their_overview_slice(monkeypatch):
    from app.contracts.analytics import ActivityResponse, ProductsResponse

    now = datetime.now(timezone.utc)
    window = _window(now)
    analytics = _Analytics([{
        "roster_id": "field_1", "question_ts": now - timedelta(hours=1),
        "question_date": now.date().isoformat(), "valid_question": True,
    }])
    pipeline = _Pipeline()
    monkeypatch.setattr(pipeline, "data_through", lambda: now)
    service = AnalyticsService(analytics=analytics, pipeline=pipeline, directory=_Directory(), settings=Settings())
    expected = service.overview(window=window)
    for handler, contract, unrelated_read in (
        (service.products, ProductsResponse, "activity_history"),
        (service.activity, ActivityResponse, "overview_events"),
    ):
        def forbidden(**_kwargs):
            pytest.fail(f"{handler.__name__} read unrelated {unrelated_read}")

        with monkeypatch.context() as m:
            m.setattr(analytics, unrelated_read, forbidden)
            payload = contract.model_validate(handler(window=window)).model_dump()
        assert {key: expected[key] for key in payload} == payload


def test_user_period_counts_come_from_selected_events_not_seven_day_metrics():
    now = datetime(2026, 11, 18, 2, tzinfo=timezone.utc)
    rows = [{"roster_id": "field_1", "valid_question": True,
             "question_ts": now - timedelta(hours=1), "question_date": now.date().isoformat()} for _ in range(2)]
    analytics = _Analytics(rows, metrics=[{"roster_id": "field_1", "active_days_7": 6, "user_message_count_7": 99}])
    service = AnalyticsService(analytics=analytics, pipeline=_Pipeline(), directory=_Directory(), settings=Settings())
    user = service.overview_users(window=_window(now))["users"][0]
    assert user["activeDaysInPeriod"] == 1
    assert user["userMessageCountInPeriod"] == 2
    assert user["userMessageCount7"] == 99


def test_missing_scope_receipt_never_selects_a_second_roster_or_reader() -> None:
    now = datetime.now(timezone.utc)
    directory = _Directory()
    for user in directory.users:
        user["updated_at"] = datetime(2026, 8, 30, tzinfo=timezone.utc)
    analytics = _ContractRecordingAnalytics()
    service = _ProductionAnalyticsService(
        analytics=analytics,
        pipeline=_MissingScopeReceiptPipeline(),
        directory=directory,
        settings=Settings(),
    )

    with pytest.raises(
        AnalyticsSnapshotConflictError,
        match="scope receipt is unavailable",
    ):
        service.overview(window=_window(now))

    assert analytics.query_run_ids == []


def test_partial_run_versioned_receipt_never_mixes_contracts() -> None:
    with pytest.raises(
        AnalyticsSnapshotConflictError,
        match="scope receipt is incomplete",
    ):
        _ProductionAnalyticsService._run_versioned_snapshot_id(
            {
                "published_run_id": "run-partial",
                "scope_policy_version": SCOPE_POLICY_VERSION,
            }
        )


def _single_day_window() -> MetricsTimeWindow:
    return MetricsTimeWindow(
        start_utc=datetime(2026, 8, 23, 15, 0, tzinfo=timezone.utc),
        end_utc=datetime(2026, 8, 24, 15, 0, tzinfo=timezone.utc),
        timezone="Asia/Tokyo",
        source="preset",
        preset="today",
        requested_days=1,
        bucket_minutes=1440,
    )


def test_hour_axis_never_fills_hours_beyond_the_published_watermark() -> None:
    window = MetricsTimeWindow(
        start_utc=datetime(2026, 8, 23, 15, 0, tzinfo=timezone.utc),
        end_utc=datetime(2026, 8, 25, 15, 0, tzinfo=timezone.utc),
        timezone="Asia/Tokyo",
        source="custom",
        preset="",
        requested_days=2,
        bucket_minutes=30,
    )

    assert _published_hour_axis(
        window,
        data_through=datetime(2026, 8, 23, 18, 0, tzinfo=timezone.utc),
    ) == ["00:00", "01:00", "02:00"]


def test_overview_publishes_representative_partial_measurement_with_coverage() -> None:
    now = datetime.now(timezone.utc)
    rows = [
        {
            "question_ts": now - timedelta(hours=2),
            "question_date": (now - timedelta(hours=2)).date().isoformat(),
            "roster_id": "field_1",
            "area_key": "関西",
            "valid_question": True,
            "measurement_available": True,
            "complete_delivery": True,
            "answer_measurement_profile": "runtime_truth_full",
            "total_latency_ms": 1000,
            "mode": "internal",
            "device_class": "desktop",
            "primary_question_category": "product_information",
        },
        {
            "question_ts": now - timedelta(hours=1),
            "question_date": (now - timedelta(hours=1)).date().isoformat(),
            "roster_id": "field_1",
            "area_key": "関西",
            "valid_question": True,
            "measurement_available": False,
            "complete_delivery": False,
            "total_latency_ms": 2000,
            "mode": "websearch",
            "device_class": "mobile",
            "primary_question_category": "institution_gpo_market",
        },
    ]
    service = AnalyticsService(
        analytics=_Analytics(rows),
        pipeline=_Pipeline(),
        directory=_Directory(),
        settings=Settings(),
    )

    payload = service.overview(window=_window(now))

    assert payload["kpis"]["completeDelivery"] == {
        "value": 1.0,
        "measuredCount": 1,
        "totalCount": 2,
        "measurementState": "partial",
        "measurementReason": "current_data_gap",
    }
    assert payload["kpis"]["p95Latency"] == {
        "valueMs": 2000,
        "measuredCount": 2,
        "totalCount": 2,
        "measurementState": "measured",
        "measurementReason": "complete",
    }


def test_confirmed_historical_failure_counts_as_one_measured_failed_attempt() -> None:
    now = datetime.now(timezone.utc)
    service = AnalyticsService(
        analytics=_Analytics([{
            "question_ts": now - timedelta(hours=1),
            "question_date": (now - timedelta(hours=1)).date().isoformat(),
            "roster_id": "field_1",
            "area_key": "関西",
            "valid_question": True,
            "measurement_available": True,
            "complete_delivery": False,
            "answer_measurement_profile": "terminal_outcome",
            "total_latency_ms": 1000,
            "mode": "internal",
            "device_class": "desktop",
            "classification_status": "not_measured",
            "record_origin": "legacy_audit_history",
        }]),
        pipeline=_Pipeline(),
        directory=_Directory(),
        settings=Settings(),
    )

    measurement = service.overview(window=_window(now))["kpis"]["completeDelivery"]
    assert measurement == {
        "value": 0.0,
        "measuredCount": 1,
        "totalCount": 1,
        "measurementState": "measured",
        "measurementReason": "complete",
    }


def test_current_terminal_failure_remains_in_the_answer_success_denominator() -> None:
    now = datetime.now(timezone.utc)
    service = AnalyticsService(
        analytics=_Analytics([{
            "question_ts": now - timedelta(hours=1),
            "question_date": (now - timedelta(hours=1)).date().isoformat(),
            "roster_id": "field_1",
            "area_key": "関西",
            "valid_question": True,
            "measurement_available": True,
            "complete_delivery": False,
            "answer_measurement_profile": "complete_delivery_full",
            "primary_failure_reason": "stream_failed",
            "total_latency_ms": 900,
            "mode": "internal",
            "device_class": "desktop",
            "primary_question_category": "product_information",
        }]),
        pipeline=_Pipeline(),
        directory=_Directory(),
        settings=Settings(),
    )

    assert service.overview(window=_window(now))["kpis"]["completeDelivery"] == {
        "value": 0.0,
        "measuredCount": 1,
        "totalCount": 1,
        "measurementState": "measured",
        "measurementReason": "complete",
    }


def test_measurement_state_distinguishes_no_usage_from_unmeasured_history() -> None:
    now = datetime.now(timezone.utc)
    service = AnalyticsService(
        analytics=_Analytics([]),
        pipeline=_Pipeline(),
        directory=_Directory(),
        settings=Settings(),
    )

    no_usage = service.overview(window=_window(now))
    assert no_usage["kpis"]["completeDelivery"]["measurementState"] == "no_usage"

    service = AnalyticsService(
        analytics=_Analytics([{
            "question_ts": now - timedelta(hours=1),
            "question_date": (now - timedelta(hours=1)).date().isoformat(),
            "roster_id": "field_1",
            "area_key": "関西",
            "valid_question": True,
            "measurement_available": False,
            "complete_delivery": None,
            "total_latency_ms": None,
            "mode": "internal",
            "device_class": "desktop",
            "primary_question_category": "unclassified",
            "classification_status": "not_measured",
            "record_origin": "firestore_history",
        }]),
        pipeline=_Pipeline(),
        directory=_Directory(),
        settings=Settings(),
    )
    historical = service.overview(window=_window(now))
    assert historical["kpis"]["completeDelivery"]["measurementState"] == "not_measured"
    assert historical["kpis"]["p95Latency"]["measurementState"] == "not_measured"
    assert historical["kpis"]["completeDelivery"]["measurementReason"] == "historical_unavailable"


def test_stale_pipeline_is_metadata_and_does_not_disable_available_analytics() -> None:
    now = datetime.now(timezone.utc)
    service = AnalyticsService(
        analytics=_Analytics([]),
        pipeline=_StalePipeline(),
        directory=_Directory(),
        settings=Settings(),
    )

    payload = service.overview(window=_window(now))

    assert "status" not in payload
    assert payload["freshness"]["state"] == "stale"
    assert payload["kpis"]["activeUsers"] == 0


def test_published_run_quality_is_exposed_separately_from_visible_axis_coverage() -> None:
    now = datetime.now(timezone.utc)
    service = AnalyticsService(
        analytics=_Analytics([]),
        pipeline=_QualityPipeline(),
        directory=_Directory(),
        settings=Settings(),
    )

    quality = service.overview(window=_window(now))["analyticsQuality"]

    assert quality["totalEventCount"] == 0
    assert quality["isolatedEventCount"] == 0
    assert quality["sourcePipeline"] == {
        "publishedRunId": "run-1",
        "latestRunId": "run-1",
        "latestRunStatus": "succeeded",
        "latestRunErrorCode": "",
        "latestRunFinishedAt": quality["sourcePipeline"]["latestRunFinishedAt"],
        "diagnosticsStatus": "available",
        "diagnosticsErrorCode": "",
        "state": "degraded",
        "quarantinedEventCount": 2,
        "deduplicatedDeliveryCount": 3,
        "repairedDuplicateFactCount": 1,
        "axisUnmeasuredFindingCount": 4,
        "unattributedQuestionCount": None,
        "batchBlockingFailureCount": 0,
    }


@pytest.mark.parametrize(("coverage", "state"), [(None, "clean"), (0, "clean"), (1, "degraded")])
def test_unattributed_question_diagnostic_keeps_published_run(coverage, state) -> None:
    quality = _ProductionAnalyticsService._source_pipeline_quality({
        "published_run_id": "published", "latest_run_status": "succeeded", "unattributed_question_count": coverage,
    })
    assert quality["unattributedQuestionCount"] == coverage
    assert quality["state"] == state
    assert quality["batchBlockingFailureCount"] == 0


def test_latest_failed_run_is_visible_without_replacing_last_published_data() -> None:
    quality = _ProductionAnalyticsService._source_pipeline_quality(
        {
            "published_run_id": "run-success",
            "latest_run_id": "run-failed",
            "latest_run_status": "failed",
            "latest_run_error_code": "DataQualityGateError",
            "latest_run_finished_at": datetime(2026, 8, 29, 4, tzinfo=timezone.utc),
            "batch_blocking_failure_count": 2,
        }
    )

    assert quality["publishedRunId"] == "run-success"
    assert quality["latestRunId"] == "run-failed"
    assert quality["state"] == "blocked"
    assert quality["batchBlockingFailureCount"] == 2


def test_missing_quality_diagnostics_never_erases_available_overview_facts() -> None:
    now = datetime.now(timezone.utc)
    question_at = now - timedelta(hours=1)
    service = AnalyticsService(
        analytics=_Analytics(
            [
                {
                    "question_ts": question_at,
                    "question_date": question_at.astimezone(
                        timezone.utc
                    ).date().isoformat(),
                    "roster_id": "field_1",
                    "area_key": "関西",
                    "valid_question": True,
                    "measurement_available": False,
                    "complete_delivery": None,
                    "total_latency_ms": None,
                    "classification_measurement_state": "not_measured",
                    "task_measurement_state": "not_measured",
                    "product_measurement_state": "not_measured",
                }
            ]
        ),
        pipeline=_UnavailableDiagnosticsPipeline(),
        directory=_Directory(),
        settings=Settings(),
    )

    payload = service.overview(window=_window(now))

    assert payload["kpis"]["activeUsers"] == 1
    assert sum(row["questions"] for row in payload["usageTrend"]) == 1
    assert sum(row["count"] for row in payload["hourlyQuestions"]) == 1
    assert payload["analyticsQuality"]["sourcePipeline"]["state"] == "unavailable"
    assert payload["analyticsQuality"]["sourcePipeline"]["diagnosticsStatus"] == "unavailable"
    assert payload["analyticsQuality"]["sourcePipeline"]["diagnosticsErrorCode"] == "schema_unavailable"


def test_missing_published_scope_receipt_fails_closed_instead_of_mixing_live_roster() -> None:
    now = datetime.now(timezone.utc)
    question_at = now - timedelta(hours=1)
    question_day = question_at.astimezone(ZoneInfo("Asia/Tokyo")).date().isoformat()
    service = AnalyticsService(
        analytics=_Analytics(
            [
                {
                    "question_ts": question_at,
                    "question_date": question_day,
                    "roster_id": "field_1",
                    "area_key": "関西",
                    "valid_question": True,
                    "measurement_available": False,
                    "complete_delivery": None,
                    "total_latency_ms": None,
                    "classification_measurement_state": "not_measured",
                    "task_measurement_state": "not_measured",
                    "product_measurement_state": "not_measured",
                }
            ]
        ),
        pipeline=_UnavailablePublicationStatePipeline(),
        directory=_Directory(),
        settings=Settings(),
    )

    with pytest.raises(AnalyticsSnapshotConflictError):
        service.overview(window=_window(now))
    with pytest.raises(AnalyticsSnapshotConflictError):
        service.user_detail("field_1", window=_window(now))


def test_missing_request_tasks_are_explicitly_unmeasured_without_hiding_other_metrics() -> None:
    now = datetime.now(timezone.utc)
    rows = [
        {
            "question_ts": now - timedelta(hours=1),
            "question_date": (now - timedelta(hours=1)).date().isoformat(),
            "roster_id": "field_1",
            "area_key": "関西",
            "valid_question": True,
            "measurement_available": False,
            "complete_delivery": None,
            "total_latency_ms": None,
            "mode": "internal",
            "device_class": "desktop",
            "primary_question_category": "legacy_unknown",
            "classification_status": "unclassified",
        }
    ]
    service = AnalyticsService(
        analytics=_Analytics(rows),
        pipeline=_Pipeline(),
        directory=_Directory(),
        settings=Settings(),
    )

    payload = service.overview(window=_window(now))

    assert payload["kpis"]["activeUsers"] == 1
    assert payload["requestTasks"] == []
    assert payload["taskMeasurement"] == {
        "measuredCount": 0,
        "totalCount": 1,
        "measurementState": "not_measured",
        "measurementReason": "current_data_gap",
    }


def test_historical_question_category_never_claims_request_task_measurement() -> None:
    now = datetime.now(timezone.utc)
    service = AnalyticsService(
        analytics=_Analytics([{
            "question_ts": now - timedelta(hours=1),
            "question_date": (now - timedelta(hours=1)).date().isoformat(),
            "roster_id": "field_1",
            "area_key": "関西",
            "valid_question": True,
            "primary_question_category": "product_information",
            "classification_status": "classified",
            "analytics_tasks": ["unclassified"],
            "record_origin": "legacy_audit_history",
        }]),
        pipeline=_Pipeline(),
        directory=_Directory(),
        settings=Settings(),
    )

    payload = service.overview(window=_window(now))

    assert payload["requestTasks"] == []
    assert payload["taskMeasurement"] == {
        "measuredCount": 0,
        "totalCount": 1,
        "measurementState": "not_measured",
        "measurementReason": "historical_unavailable",
    }


def test_current_multi_task_event_drives_distribution_and_product_matrix() -> None:
    now = datetime.now(timezone.utc)
    service = AnalyticsService(
        analytics=_Analytics([{
            "question_ts": now - timedelta(hours=1),
            "question_date": (now - timedelta(hours=1)).date().isoformat(),
            "roster_id": "field_1",
            "area_key": "関西",
            "valid_question": True,
            "analytics_tasks": ["fact_lookup", "comparison_selection"],
            "task_measurement_state": "measured",
            "record_origin": "canonical_event",
            "primary_product_name": "テルフュージョン",
            "product_candidate_count": 1,
            "product_resolved_count": 1,
            "product_measurement_state": "measured",
        }]),
        pipeline=_Pipeline(),
        directory=_Directory(),
        settings=Settings(),
    )

    payload = service.overview(window=_window(now))

    assert payload["taskMeasurement"] == {
        "measuredCount": 1,
        "totalCount": 1,
        "measurementState": "measured",
        "measurementReason": "complete",
    }
    assert {row["key"] for row in payload["requestTasks"]} == {
        "fact_lookup",
        "comparison_selection",
    }
    assert {
        (row["product"], row["task"], row["count"])
        for row in payload["productTaskMatrix"]
    } == {
        ("テルフュージョン", "fact_lookup", 1),
        ("テルフュージョン", "comparison_selection", 1),
    }


def test_environment_dimensions_distinguish_partial_measurement_from_unknown_history() -> None:
    now = datetime.now(timezone.utc)
    rows = [
        {
            "question_ts": now - timedelta(hours=2),
            "question_date": (now - timedelta(hours=2)).date().isoformat(),
            "roster_id": "field_1",
            "area_key": "関西",
            "valid_question": True,
            "mode": "internal",
            "device_class": "desktop",
        },
        {
            "question_ts": now - timedelta(hours=1),
            "question_date": (now - timedelta(hours=1)).date().isoformat(),
            "roster_id": "field_1",
            "area_key": "関西",
            "valid_question": True,
            "mode": "unknown",
            "device_class": "unknown",
            "record_origin": "firestore_history",
        },
    ]
    service = AnalyticsService(
        analytics=_Analytics(rows),
        pipeline=_Pipeline(),
        directory=_Directory(),
        settings=Settings(),
    )

    payload = service.overview(window=_window(now))

    assert payload["modeDistribution"] == [
        {"key": "internal", "label": "社内モード", "count": 1, "rate": 1.0}
    ]
    assert payload["deviceDistribution"] == [
        {"key": "desktop", "label": "PC", "count": 1, "rate": 1.0}
    ]
    assert payload["modeMeasurement"] == {
        "measuredCount": 1,
        "totalCount": 2,
        "measurementState": "partial",
        "measurementReason": "historical_unavailable",
    }
    assert payload["deviceMeasurement"] == {
        "measuredCount": 1,
        "totalCount": 2,
        "measurementState": "partial",
        "measurementReason": "historical_unavailable",
    }


def test_single_day_overview_does_not_define_return_rate() -> None:
    window = _single_day_window()
    question_ts = datetime(2026, 8, 24, 1, 0, tzinfo=timezone.utc)
    service = AnalyticsService(
        analytics=_Analytics([{
            "question_ts": question_ts,
            "question_date": "2026-08-24",
            "roster_id": "field_1",
            "area_key": "関西",
            "valid_question": True,
        }]),
        pipeline=_Pipeline(),
        directory=_Directory(),
        settings=Settings(),
    )

    assert service.overview(window=window)["kpis"]["returnRate"] is None


def test_regions_exclude_non_summary_roles_even_when_their_location_is_valid() -> None:
    now = datetime.now(timezone.utc)
    service = AnalyticsService(
        analytics=_Analytics([]),
        pipeline=_Pipeline(),
        directory=_Directory(),
        settings=Settings(),
    )

    payload = service.regions(window=_window(now))

    assert {row["areaKey"] for row in payload["regions"]} == {"関西"}


def test_summary_snapshot_identity_is_stable_across_area_filters() -> None:
    now = datetime.now(timezone.utc)
    directory = _Directory()
    directory.users.append(
        {
            "roster_id": "field_2",
            "name": "別地域利用者",
            "email": "field2@example.com",
            "area": "九州",
            "area_key": "九州",
            "workplace": "福岡",
            "role": "コントラクトMR",
            "department": "DM専任",
            "mr_experience": "5年",
            "label_ids": [],
            "is_active": True,
        }
    )
    service = AnalyticsService(
        analytics=_Analytics([]),
        pipeline=_QualityPipeline(),
        directory=directory,
        settings=Settings(),
    )

    unfiltered = service.overview(window=_window(now))
    filtered = service.overview(window=_window(now), area_key="関西")
    filtered_users = service.overview_users(
        window=_window(now),
        area_key="関西",
    )
    regions = service.regions(window=_window(now))

    assert filtered["scopeUserCount"] == 1
    assert filtered_users["scopeUserCount"] == 1
    assert regions["scopeUserCount"] == 2
    assert {
        unfiltered["rosterFingerprint"],
        filtered["rosterFingerprint"],
        filtered_users["rosterFingerprint"],
        regions["rosterFingerprint"],
    } == {unfiltered["rosterFingerprint"]}


def test_user_metrics_reuses_the_exact_page_window_for_list_and_detail() -> None:
    window = _single_day_window()
    analytics = _Analytics([])
    service = AnalyticsService(
        analytics=analytics,
        pipeline=_QualityPipeline(),
        directory=_Directory(),
        settings=Settings(),
    )

    service.overview_users(window=window)
    service.user_detail("field_1", window=window)

    assert analytics.metric_windows == [window]  # Detail uses the all-source activity reader.


def test_label_catalog_failure_cannot_erase_summary_or_region_bodies() -> None:
    now = datetime.now(timezone.utc)
    directory = _Directory()

    def fail_labels(*, include_inactive: bool = True):
        raise RuntimeError("label catalog unavailable")

    directory.list_labels = fail_labels
    service = AnalyticsService(
        analytics=_Analytics([]),
        pipeline=_QualityPipeline(),
        directory=directory,
        settings=Settings(),
    )

    assert service.overview(window=_window(now))["scopeUserCount"] == 1
    assert service.regions(window=_window(now))["scopeUserCount"] == 1


def test_label_catalog_failure_preserves_user_bodies_with_explicit_diagnostics() -> None:
    now = datetime.now(timezone.utc)
    directory = _Directory()
    directory.users[0]["label_ids"] = ["label_unavailable"]

    def fail_labels(*, include_inactive: bool = True):
        raise RuntimeError("label catalog unavailable")

    directory.list_labels = fail_labels
    service = AnalyticsService(
        analytics=_Analytics([]),
        pipeline=_QualityPipeline(),
        directory=directory,
        settings=Settings(),
    )

    users = service.overview_users(window=_window(now))
    detail = service.user_detail("field_1", window=_window(now))

    assert not {"name", "email", "labels"}.intersection(users["users"][0])
    assert users["contentDiagnostics"] == {
        "state": "degraded",
        "labelCatalogStatus": "unavailable",
        "rosterStatus": "available",
        "rosterIsolatedCount": 0,
        "rosterIssueCounts": {},
        "labelIssues": ["label_catalog_unavailable"],
        "issues": ["label_catalog_unavailable"],
    }
    assert not {"name", "email", "labels"}.intersection(detail["profile"])
    assert detail["summary"]["questions"] == 0
    assert detail["contentDiagnostics"] == users["contentDiagnostics"]


def test_unknown_and_duplicate_label_references_keep_diagnostics_without_revealing_labels() -> None:
    now = datetime.now(timezone.utc)
    directory = _Directory()
    directory.users[0]["label_ids"] = [
        "label_inactive",
        "label_unknown",
        "label_inactive",
    ]
    directory.labels = [
        {
            "label_id": "label_inactive",
            "name": "過去ラベル",
            "color": "#23d28f",
            "is_active": False,
        }
    ]
    service = AnalyticsService(
        analytics=_Analytics([]),
        pipeline=_QualityPipeline(),
        directory=directory,
        settings=Settings(),
    )

    payload = service.overview_users(window=_window(now))

    assert "labels" not in payload["users"][0]
    assert payload["contentDiagnostics"] == {
        "state": "degraded",
        "labelCatalogStatus": "partial",
        "rosterStatus": "available",
        "rosterIsolatedCount": 0,
        "rosterIssueCounts": {},
        "labelIssues": ["unknown_label_reference", "duplicate_label_reference"],
        "issues": ["unknown_label_reference", "duplicate_label_reference"],
    }
    directory.users[0]["label_ids"] = ["label_inactive", "label_unknown"]
    repaired_duplicate = service.overview_users(window=_window(now))
    assert repaired_duplicate["users"] == payload["users"]
    assert repaired_duplicate["contentDiagnostics"] == payload["contentDiagnostics"]
    assert repaired_duplicate["contentFingerprint"] == payload["contentFingerprint"]

    next_service = AnalyticsService(
        analytics=_Analytics([]),
        pipeline=_QualityPipeline(),
        directory=directory,
        settings=Settings(),
    )
    next_published = next_service.overview_users(window=_window(now))
    assert next_published["contentDiagnostics"]["issues"] == [
        "unknown_label_reference"
    ]
    assert next_published["contentFingerprint"] != payload["contentFingerprint"]


def test_invalid_label_row_is_isolated_without_coercing_string_false_to_active() -> None:
    now = datetime.now(timezone.utc)
    directory = _Directory()
    directory.users[0]["label_ids"] = ["label_bad"]
    directory.labels = [
        {
            "label_id": "label_bad",
            "name": "不正ラベル",
            "color": "#23d28f",
            "is_active": "false",
        }
    ]
    service = AnalyticsService(
        analytics=_Analytics([]),
        pipeline=_QualityPipeline(),
        directory=directory,
        settings=Settings(),
    )

    payload = service.overview_users(window=_window(now))

    assert not {"name", "email", "labels"}.intersection(payload["users"][0])
    assert payload["contentDiagnostics"] == {
        "state": "degraded",
        "labelCatalogStatus": "partial",
        "rosterStatus": "available",
        "rosterIsolatedCount": 0,
        "rosterIssueCounts": {},
        "labelIssues": ["invalid_label_is_active", "unknown_label_reference"],
        "issues": ["invalid_label_is_active", "unknown_label_reference"],
    }


def test_one_structurally_invalid_roster_row_cannot_erase_valid_analytics() -> None:
    now = datetime.now(timezone.utc)
    directory = _Directory()
    directory.users.insert(
        0,
        {
            **directory.users[0],
            "roster_id": "broken_1",
            "name": "壊れた行",
            "email": "broken@example.com",
            "area_key": "",
        },
    )
    service = AnalyticsService(
        analytics=_Analytics([]),
        pipeline=_QualityPipeline(),
        directory=directory,
        settings=Settings(),
    )

    overview = service.overview(window=_window(now))
    users = service.overview_users(window=_window(now))
    regions = service.regions(window=_window(now))
    detail = service.user_detail("field_1", window=_window(now))

    assert overview["scopeUserCount"] == 1
    assert [row["rosterId"] for row in users["users"]] == [expected_number("field_1")]
    assert [row["areaKey"] for row in regions["regions"]] == ["関西"]
    assert not {"name", "email", "labels"}.intersection(detail["profile"])
    for payload in (overview, users, regions, detail):
        diagnostics = payload["contentDiagnostics"]
        assert diagnostics["state"] == "degraded"
        assert diagnostics["rosterStatus"] == "partial"
        assert diagnostics["rosterIsolatedCount"] == 1
        assert diagnostics["rosterIssueCounts"] == {"missing_area_key": 1}
        assert diagnostics["issues"] == ["roster_missing_area_key"]


def test_normalized_duplicate_label_names_isolate_only_the_conflicting_labels() -> None:
    now = datetime.now(timezone.utc)
    directory = _Directory()
    directory.users[0]["label_ids"] = ["label_safe"]
    directory.labels = [
        {
            "label_id": "label_a",
            "name": " ＴＥＳＴ ",
            "color": "#23d28f",
            "is_active": True,
        },
        {
            "label_id": "label_b",
            "name": "test",
            "color": "#386dff",
            "is_active": True,
        },
        {
            "label_id": "label_safe",
            "name": "安全",
            "color": "#ffb340",
            "is_active": True,
        },
    ]
    service = AnalyticsService(
        analytics=_Analytics([]),
        pipeline=_QualityPipeline(),
        directory=directory,
        settings=Settings(),
    )

    users = service.overview_users(window=_window(now))
    detail = service.user_detail("field_1", window=_window(now))

    assert "labels" not in users["users"][0]
    assert "labels" not in detail["profile"]
    assert users["contentDiagnostics"]["state"] == "degraded"
    assert users["contentDiagnostics"]["labelCatalogStatus"] == "partial"
    assert users["contentDiagnostics"]["issues"] == [
        "duplicate_label_name"
    ]
    assert detail["contentDiagnostics"] == users["contentDiagnostics"]


def test_duplicate_roster_identities_are_excluded_from_global_and_user_map_scopes() -> None:
    directory = _Directory()
    directory.users.extend(
        [
            {
                **directory.users[0],
                "roster_id": "field_duplicate",
                "name": "重複利用者",
                "email": " FIELD@EXAMPLE.COM ",
            },
            {
                **directory.users[0],
                "roster_id": "safe_summary",
                "name": "安全な利用者",
                "email": "safe-summary@example.com",
            },
        ]
    )
    service = AnalyticsService(
        analytics=_Analytics([]),
        pipeline=_QualityPipeline(),
        directory=directory,
        settings=Settings(),
    )

    publication = service._publication_snapshot()
    global_roster = service._roster_snapshot(
        AnalysisScope.GLOBAL,
        publication=publication,
    ).rows
    user_map_roster = service._roster_snapshot(
        AnalysisScope.USER_MAP,
        publication=publication,
    ).rows

    assert [row["roster_id"] for row in global_roster] == ["safe_summary"]
    assert [row["roster_id"] for row in user_map_roster] == ["hq_1", "safe_summary"]


def test_private_label_definition_remains_part_of_the_published_receipt_only() -> None:
    now = datetime.now(timezone.utc)
    directory = _Directory()
    directory.users[0]["updated_at"] = "2026-08-29T00:00:00Z"
    directory.users[0]["label_ids"] = ["label_1"]
    directory.labels = [
        {
            "label_id": "label_1",
            "name": "重点",
            "color": "#23d28f",
            "is_active": True,
            "updated_at": "2026-08-29T00:00:00Z",
        }
    ]
    service = AnalyticsService(
        analytics=_Analytics([]),
        pipeline=_QualityPipeline(),
        directory=directory,
        settings=Settings(),
    )

    before = service.overview_users(window=_window(now))
    directory.labels[0] = {
        **directory.labels[0],
        "name": "最重点",
        "updated_at": "2026-08-29T01:00:00Z",
    }
    after = service.overview_users(window=_window(now))

    assert "labels" not in before["users"][0]
    assert after["users"] == before["users"]
    assert after["contentFingerprint"] == before["contentFingerprint"]

    next_service = AnalyticsService(
        analytics=_Analytics([]),
        pipeline=_QualityPipeline(),
        directory=directory,
        settings=Settings(),
    )
    next_published = next_service.overview_users(window=_window(now))
    assert "labels" not in next_published["users"][0]
    assert before["rosterFingerprint"] == next_published["rosterFingerprint"]
    assert before["contentFingerprint"] != next_published["contentFingerprint"]


def test_product_ranking_discloses_unresolved_governed_product_candidates() -> None:
    now = datetime.now(timezone.utc)
    rows = [
        {
            "question_ts": now - timedelta(hours=1),
            "question_date": (now - timedelta(hours=1)).date().isoformat(),
            "roster_id": "field_1",
            "area_key": "関西",
            "valid_question": True,
            "measurement_available": True,
            "complete_delivery": True,
            "total_latency_ms": 1000,
            "mode": "internal",
            "device_class": "desktop",
            "primary_question_category": "product_information",
            "primary_product_name": "テルフュージョン",
            "product_candidate_count": 2,
            "product_resolved_count": 1,
            "product_measurement_state": "measured",
        }
    ]
    service = AnalyticsService(
        analytics=_Analytics(rows),
        pipeline=_Pipeline(),
        directory=_Directory(),
        settings=Settings(),
    )

    payload = service.overview(window=_window(now))

    assert payload["topProducts"] == [
        {"label": "テルフュージョン", "count": 1}
    ]
    assert payload["productResolution"] == {
        "candidateCount": 2,
        "resolvedCount": 1,
        "unresolvedQuestions": 1,
        "resolutionRate": 0.5,
        "measuredCount": 1,
        "totalCount": 1,
        "measurementState": "measured",
        "measurementReason": "complete",
    }


def test_product_ranking_and_matrix_account_for_every_first_question() -> None:
    now = datetime.now(timezone.utc)
    base = {
        "question_ts": now - timedelta(hours=1), "question_date": now.date().isoformat(),
        "area_key": "関西", "roster_id": "field_1", "valid_question": True,
        "product_measurement_state": "measured", "product_candidate_count": 1, "product_resolved_count": 1,
        "task_measurement_state": "measured", "analytics_tasks": ["fact_lookup"],
    }
    # Reverse order makes equal-count ranks independent of input order.
    rows = [{**base, "primary_product_name": f"Product {i:02}"} for i in range(11, 0, -1)]
    rows[0]["analytics_tasks"] = ["fact_lookup", "explanation", "fact_lookup", "unclassified"]
    rows[1]["analytics_tasks"] = []
    rows[2]["analytics_tasks"] = ["unclassified"]
    rows[3]["task_measurement_state"] = "unmeasured"
    rows.extend([
        {**base, "product_measurement_state": "unmeasured", "primary_product_name": "stale"},
        {**base, "product_candidate_count": 0, "product_resolved_count": 0},
        {**base, "product_resolved_count": 0},
        {**base, "product_candidate_count": 2, "product_names": ["possible secondary"]},
        {**base, "is_turn_start": False, "turn_linked": True, "primary_product_name": "later attempt"},
        {**base, "is_turn_start": False, "turn_linked": False, "primary_product_name": "unlinked attempt"},
    ])
    rows[0]["request_id"] = "same-request"
    rows.append(dict(rows[0]))
    service = AnalyticsService(
        analytics=_Analytics(rows), pipeline=_Pipeline(), directory=_Directory(), settings=Settings(),
    )
    result = service.overview(window=_window(now))
    assert result["productBreakdown"] == {
        "answerAttempts": 17, "firstQuestions": 15, "linkedExtraAttempts": 1, "unlinkedAttempts": 1,
        "primaryProductQuestions": 11, "topTenQuestions": 10, "typedProductQuestions": 8,
        "untypedProductQuestions": 3, "taskAssignments": 9,
        "missingProductReasons": {"unmeasured": 1, "noCandidate": 1, "unresolved": 1, "noPrimary": 1},
        "missingTypeReasons": {"unmeasured": 1, "empty": 1, "unclassified": 1},
    }
    assert result["productRanking"] == [{"label": f"Product {i:02}", "count": 1} for i in range(1, 12)]
    assert result["topProducts"] == result["productRanking"][:10]
    matrix = result["productTaskMatrix"]
    assert {cell["product"] for cell in matrix} == {row["label"] for row in result["productRanking"]}
    assert {(cell["task"], cell["count"]) for cell in matrix if cell["product"] == "Product 11"} == {
        ("fact_lookup", 1), ("explanation", 1),
    }
    unknown = [cell for cell in matrix if cell["task"] == "type_not_recorded"]
    assert [cell["product"] for cell in unknown] == ["Product 08", "Product 09", "Product 10"]
    assert all(cell["count"] == 1 and cell["taskLabel"] == "種類未判定" for cell in unknown)


def test_user_detail_uses_actual_last_seen_even_when_outside_selected_window() -> None:
    now = datetime.now(timezone.utc)
    last_seen = now - timedelta(days=30, hours=3)
    analytics = _Analytics([])
    analytics.activity_history = lambda **kw: [{"roster_id": "field_1", "last_used_at": last_seen,
                                                "has_history": True, "news_covered": True}]
    service = AnalyticsService(
        analytics=analytics,
        pipeline=_Pipeline(),
        directory=_Directory(),
        settings=Settings(),
    )

    payload = service.user_detail("field_1", window=_window(now))

    assert datetime.fromisoformat(payload["summary"]["lastActiveAt"]) == last_seen
    assert payload["summary"]["questions"] == 0


def test_inactive_user_cannot_be_opened_through_direct_detail_route() -> None:
    now = datetime.now(timezone.utc)
    directory = _Directory()
    directory.users[0]["is_active"] = False
    service = AnalyticsService(
        analytics=_Analytics([]),
        pipeline=_Pipeline(),
        directory=directory,
        settings=Settings(),
    )

    with pytest.raises(KeyError, match="user not found"):
        service.user_detail("field_1", window=_window(now))


def test_peer_comparison_excludes_the_selected_user_and_discloses_coverage() -> None:
    roster = [
        {"roster_id": "one", "area": "関西"},
        {"roster_id": "two", "area": "関西"},
    ]
    comparison = _ProductionAnalyticsService._peer_comparison(
        user=roster[0],
        roster=roster,
        field="area", usage={"one": {"businessUsageDays": 0}, "two": {"businessUsageDays": 0}},
        events={
            "one": [{"question_date": "2026-08-23", "measurement_available": True, "complete_delivery": True}],
            "two": [{"space_id": "lcs", "roster_id": "two", "conversation_id": "c", "turn_id": "t", "question_date": "2026-08-23", "measurement_available": False, "complete_delivery": False}],
        },
    )

    assert comparison["peerCount"] == 1
    assert comparison["averageQuestions"] is None
    assert comparison["activeDaysPeerCount"] == 1
    assert comparison["averageActiveDays"] is None
    assert comparison["averageCompleteDelivery"] == {
        "value": None,
        "measuredCount": 0,
        "totalCount": 1,
        "measurementState": "not_measured",
        "measurementReason": "current_data_gap",
    }


@pytest.mark.parametrize("field", ["area", "role"])
def test_peer_averages_require_two_measured_people_per_metric(field):
    selected, first, second, third = roster = [
        {"roster_id": rid, field: "group"} for rid in ("self", "one", "two", "three")
    ]
    events = {"one": [{"space_id": "lcs", "roster_id": "one", "conversation_id": "c", "turn_id": "t",
                       "measurement_available": True, "measurement_profile": "runtime_truth_full", "complete_delivery": True}]}
    usage = {person["roster_id"]: {"businessUsageDays": days} for person, days in
             ((selected, 50), (first, 0), (second, 2), (third, None))}
    comp = _ProductionAnalyticsService._peer_comparison(
        user=selected, roster=roster, field=field, events=events, usage=usage)
    assert comp["peerCount"] == 3 and comp["averageQuestions"] == pytest.approx(1 / 3)
    assert comp["activeDaysPeerCount"] == 2 and comp["averageActiveDays"] == 1
    assert comp["averageCompleteDelivery"]["measuredCount"] == 1
    assert comp["averageCompleteDelivery"]["value"] is None


@pytest.mark.parametrize(("question_days", "business_days", "history", "expected"), [
    (11, 22, True, "high"), (10, 22, True, "middle"), (6, 22, True, "middle"),
    (5, 22, True, "low"), (1, 22, True, "low"), (0, 22, True, "dormant"),
    (0, 22, False, "unused"), (0, 22, None, "dormant"),
    (1, 2, True, "high"), (1, 1, True, "high"), (0, 0, True, "dormant"),
    (0, 0, False, "unused"),
])
def test_activity_level_boundaries(question_days, business_days, history, expected):
    assert _activity_level(question_days, business_days, history) == expected


def test_activity_business_days_use_jst_weekdays_including_holidays():
    from dataclasses import replace
    october = replace(_window(datetime.now(timezone.utc)),
                      start_utc=datetime.fromisoformat("2026-09-30T15:00:00+00:00"),
                      end_utc=datetime.fromisoformat("2026-10-31T15:00:00+00:00"))
    assert _business_days(october) == 22
    assert _business_days(replace(october,start_utc=datetime.fromisoformat("2026-10-30T15:00:00+00:00"))) == 0


@pytest.mark.parametrize(
    "days, history, news_covered, firestore, stale, expected, usage_days",
    [
        (3, True, False, None, False, "high", None),
        (0, False, False, False, False, "dormant", None),
        (0, False, True, None, False, "dormant", None),
        (0, False, True, True, False, "dormant", 0),
        (0, False, True, False, False, "unused", 0),
        (0, False, True, False, True, None, None),
        (0, True, True, True, True, None, None),
    ],
)
def test_activity_classification_requires_published_coverage_and_verified_history(
    days, history, news_covered, firestore, stale, expected, usage_days,
):
    now = datetime.now(timezone.utc)
    window = _window(now)
    directory = _Directory()
    analytics = _Analytics([])
    service = AnalyticsService(analytics=analytics, directory=directory, pipeline=_Pipeline(), settings=Settings())
    facts = {
        "roster_id": "field_1", "business_question_days": days, "business_question_count": days + 1 if days else 0,
        "business_usage_dates": [], "weekend_question_count": 0, "last_used_at": None,
        "has_history": history, "news_covered": news_covered,
    }
    directory.completed_activity_replays = {"field_1"}
    read_people = []
    analytics.activity_history = lambda **kw: [facts]

    def chat_lookup(people, *, through, window, published):
        read_people.extend(p["roster_id"] for p in people)
        return {"field_1": ChatUsage(used=firestore, complete=firestore is not None)}

    directory.activity_chat_history = chat_lookup
    cutoff = now - timedelta(days=2) if stale else now
    record = service._activity_rows(directory.users[:1], window, {
        **service._publication_snapshot(), "data_through": cutoff,
    })["field_1"]
    assert read_people == ["field_1"]
    assert record["activity"] == expected
    if expected is None:
        assert record["activityLabel"] == "集計データ不足"
    assert record["businessUsageDays"] == usage_days
    assert record["activityLastUsedAt"] is None


def test_unbound_person_with_no_trace_does_not_get_zero_days_from_publication_alone():
    now = datetime.now(timezone.utc)
    analytics = _Analytics([])
    directory = _Directory()
    service = AnalyticsService(analytics=analytics, directory=directory, pipeline=_Pipeline(), settings=Settings())
    analytics.activity_history = lambda **kw: [{
        "roster_id": "field_1", "has_history": False, "news_covered": False,
        "news_period_covered": True, "business_usage_dates": [],
    }]
    record = service._activity_rows(directory.users[:1], _window(now - timedelta(days=30)),
                                    service._publication_snapshot())["field_1"]
    assert record["activity"] == "dormant"
    assert record["businessUsageDays"] is None
    assert record["activityLastUsedAt"] is None


@pytest.mark.parametrize("measured", [True, False])
def test_activity_percentages_include_every_selected_person(measured):
    directory = _Directory()
    directory.users.append({
        **directory.users[0], "roster_id": "field_2", "name": "別利用者", "email": "field2@example.com",
    })
    analytics = _Analytics([])
    service = AnalyticsService(analytics=analytics, directory=directory, pipeline=_Pipeline(), settings=Settings())
    analytics.activity_history = lambda **kw: [
        {"roster_id": rid, "has_history": measured and rid == "field_1", "news_covered": False}
        for rid in kw["roster_ids"]
    ]
    response = service.overview(window=_window(datetime.now(timezone.utc)))
    assert response["scopeUserCount"] == 2
    assert response["activityUnclassified"] == 0
    grouped = response["activityByArea"] + response["activityByRole"]
    assert all(row["total"] == 2 for row in grouped)
    assert sum(response["activityPendingReasons"].values()) == response["activityUnclassified"]
    for segments in [response["activityDistribution"], *(row["segments"] for row in grouped)]:
        assert sum(item["count"] for item in segments) == 2
        assert sum(item["rate"] for item in segments) == 1
        assert all(item["rate"] == item["count"] / 2 for item in segments)
        assert next(item["count"] for item in segments if item["key"] == "dormant") == 2
        assert all(item["key"] != "pending" for item in segments)


def test_current_mode_denominator_excludes_standard_missing_and_invalid_modes():
    now = datetime.now(timezone.utc)
    events = [
        {"roster_id": "field_1", "valid_question": True, "question_ts": now - timedelta(hours=1),
         "question_date": now.date().isoformat(), "mode": mode}
        for mode in ("internal", "internal", "websearch", "standard", "unknown", "unexpected")
    ]
    service = AnalyticsService(analytics=_Analytics(events), pipeline=_Pipeline(), directory=_Directory(), settings=Settings())
    overview = service.overview(window=_window(now))
    detail = service.user_detail("field_1", window=_window(now))
    assert overview["modeDistribution"] == detail["modes"]
    modes = {row["key"]: row for row in detail["modes"]}
    assert set(modes) == {"internal", "websearch", "standard"}
    assert modes["standard"]["count"] == 1 and modes["standard"]["rate"] is None
    assert modes["websearch"]["rate"] == pytest.approx(1 / 3, abs=.0001)
    assert modes["internal"]["rate"] == pytest.approx(2 / 3, abs=.0001)
    assert detail["modeMeasurement"]["measuredCount"] == 4
    assert detail["modeMeasurement"]["totalCount"] == 6


def test_quarantined_roster_csv_uses_scope_evidence_from_the_same_run():
    """An unknown department cannot change a different region's governed population."""
    from app.domain.analysis_scopes import SummaryCohort
    from app.contracts.analytics import UserFilters
    from app.routers.export import _validated_export_payload
    from app.contracts.analytics import UsersResponse, UserDetailResponse
    from fastapi import HTTPException

    directory = _Directory()
    directory.users.append({
        **directory.users[0], "roster_id": "bad_hokkaido", "name": "隔離用", "email": "unrelated@example.com",
        "area": "北海道東北", "area_key": "北海道東北", "workplace": "札幌", "role": "社員MR", "department": "未確定",
    })
    analytics = _Analytics([])
    service = AnalyticsService(analytics=analytics, pipeline=_QualityPipeline(), directory=directory, settings=Settings())
    window = _window(datetime.now(timezone.utc))
    params = {"window": window, "cohort": SummaryCohort.DM}

    global_users = service.overview_users(**params)
    with pytest.raises(HTTPException):
        _validated_export_payload(UsersResponse, global_users)

    for selected in ({"area_key": "関西"}, {"filters": UserFilters(area=["関西"])}, {"filters": UserFilters(role=["本社MR"])}):
        scoped = service.overview_users(**params, **selected)
        assert _validated_export_payload(UsersResponse, scoped).contentDiagnostics.exportScopeConfirmed
        assert [row["rosterId"] for row in scoped["users"]] == [expected_number("field_1")]
    selected_user = service.user_detail("field_1", window=window)
    assert _validated_export_payload(UserDetailResponse, selected_user).contentDiagnostics.exportScopeConfirmed

    # Missing evidence on an older publication cannot authorize an incomplete CSV.
    for row in analytics.published_roster_rows:
        row.pop("roster_export_scope_json", None)
    assert not service.overview_users(**params, area_key="関西")["contentDiagnostics"]["exportScopeConfirmed"]
    for row in analytics.published_roster_rows:
        row["roster_export_scope_json"] = '{"scopes":[]}'
    with pytest.raises(AnalyticsSnapshotConflictError):
        service.overview_users(**params, area_key="関西")


def test_csv_disputed_stored_id_follows_the_employee_across_area_filters():
    from app.domain.roster_records import DOCUMENT_ID_FIELD

    directory = _Directory()
    bad = {
        **directory.users[0], DOCUMENT_ID_FIELD: "unrelated_doc", "name": "検証用",
        "email": "claim@example.com", "area": "北海道東北", "area_key": "北海道東北",
        "workplace": "札幌", "role": "社員MR", "department": "MR(HCS)",
    }
    directory.users.append(bad)
    window = _window(datetime.now(timezone.utc))

    def diagnostics():
        service = AnalyticsService(analytics=_Analytics([]), pipeline=_QualityPipeline(), directory=directory, settings=Settings())
        return [
            service.overview_users(area_key="関西", window=window)["contentDiagnostics"],
            service.user_detail("field_1", window=window)["contentDiagnostics"],
        ]

    assert all(not diag["exportScopeConfirmed"] for diag in diagnostics())
    bad["roster_id"] = "another_claim"
    assert all(diag["exportScopeConfirmed"] for diag in diagnostics())


def test_retry_edit_unlinked_modes_failures_latency_cover_the_same_person_at_each_entry_point():
    now = datetime.now(timezone.utc)
    base = {"roster_id": "field_1", "user_id": "user", "space_id": "lcs", "conversation_id": "chat",
            "turn_id": "t", "valid_question": True, "question_date": now.date().isoformat(),
            "area_key": "関西", "measurement_available": True, "complete_delivery": True,
            "answer_measurement_profile": "runtime_truth_full", "mode": "internal", "latency_verified": True}
    rows = [
        {**base, "request_id": "original", "question_ts": now - timedelta(minutes=7), "total_latency_ms": 1000},
        {**base, "request_id": "edit", "question_ts": now - timedelta(minutes=6), "mode": "websearch",
         "complete_delivery": False, "answer_measurement_profile": "terminal_outcome", "total_latency_ms": 0},
        {**base, "request_id": "retry", "question_ts": now - timedelta(minutes=5), "mode": "websearch",
         "total_latency_ms": 999000, "latency_verified": False},
        {**base, "request_id": "earlier-turn-retry", "question_ts": now - timedelta(minutes=4),
         "turn_id": "previous-period", "is_turn_start": False, "turn_linked": True,
         "answer_measurement_profile": "message_outcome", "complete_delivery": False},
        {**base, "request_id": "unlinked", "question_ts": now - timedelta(minutes=1), "turn_id": None,
         "measurement_available": False, "mode": "unknown"},
    ]
    svc = AnalyticsService(analytics=_Analytics([*rows, rows[1]]), directory=_Directory(),
                           pipeline=_Pipeline(), settings=Settings())
    week = _window(now)
    overview = svc.overview(window=week)
    detail = svc.user_detail("field_1", window=week)
    listing = svc.overview_users(window=week)["users"][0]
    assert overview["kpis"]["questions"] == detail["summary"]["questions"] == listing["userMessageCountInPeriod"] == 1
    for metric in (overview["kpis"], detail["summary"], listing):
        assert (metric["answerAttempts"], metric["unlinkedAttempts"]) == (5, 1)
        assert (metric["completeDelivery"]["value"], metric["completeDelivery"]["measuredCount"]) == (.5, 4)
        assert (metric["p95Latency"]["valueMs"], metric["p95Latency"]["measuredCount"]) == (1000, 1)
    assert [(m["key"], m["count"]) for m in detail["modes"]] == [("internal", 1)]
    assert {m["key"]: m["count"] for m in detail["attemptModes"]} == {"internal": 2, "websearch": 2}
    assert detail["attemptModeMeasurement"]["totalCount"] == 5


def test_missing_role_remains_a_selectable_value_in_the_real_user_response():
    from app.contracts.analytics import UserFilters, UsersResponse

    directory = _Directory()
    directory.users[0]["role"] = ""
    service = AnalyticsService(analytics=_Analytics([]), pipeline=_Pipeline(), directory=directory, settings=Settings())
    response = UsersResponse.model_validate(service.users(window=_window(datetime.now(timezone.utc)),
                                                          filters=UserFilters(role=["未設定"])))
    assert "未設定" in response.filterOptions.role
    assert [user.rosterId for user in response.users] == [expected_number("field_1")]
    assert response.users[0].employmentType == "未設定"


def test_user_log_exports_attempts_at_inclusive_start_and_exclusive_end_and_never_reads_bodies_for_metadata():
    now = datetime(2026, 10, 31, 15, tzinfo=timezone.utc)
    window = _window(now)
    base = {"roster_id": "field_1", "question_ts": window.start_utc, "space_id": "lcs",
            "turn_id": "turn", "conversation_id": "conversation", "user_id": "sub", "valid_question": True,
            "turn_linked": True, "is_turn_start": True, "mode": "internal",
            "task_measurement_state": "measured", "analytics_tasks": ["fact_lookup", "explanation"]}
    rows = [
        dict(base, request_id="1", question_event_id="q1"), dict(base, request_id="1", question_event_id="q1"),
        dict(base, request_id="2", question_event_id="q2", is_turn_start=False),
        dict(base, request_id="3", question_event_id="q3", question_ts=now),
        dict(base, roster_id="hq_1", request_id="other", question_event_id="q4"),
    ]
    analytics, directory = _Analytics(rows), _Directory()
    directory.users[0].update(user_id="sub", chat_user_id="chat")
    service = AnalyticsService(analytics=analytics, directory=directory, pipeline=_Pipeline(), settings=Settings())
    def get_rows(**kwargs):
        assert kwargs["roster_ids"] == ["field_1"] and not kwargs["include_message_ids"]
        return analytics.rows
    analytics.user_log_events = get_rows
    directory.list_users = lambda **kw: pytest.fail("metadata-only export read live Firestore")
    result = service.user_log_rows(window=window, scope=AnalysisScope.GLOBAL,
                                   columns=["questionAt", "attemptType", "taskTypes", "category"])
    assert result["rows"] == [
        {"questionAt": "2026-10-25 00:00:00", "attemptType": "初回質問", "taskTypes": "情報確認、説明依頼", "category": ""},
        {"questionAt": "2026-10-25 00:00:00", "attemptType": "同一質問の追加試行", "taskTypes": "情報確認、説明依頼", "category": ""},
    ]
    assert service.user_log_rows(window=window, scope=AnalysisScope.GLOBAL,
                                 area_key="other", columns=["questionAt"])["rows"] == []
    with pytest.raises(AnalyticsSnapshotConflictError):
        service.user_log_rows(window=window, scope=AnalysisScope.GLOBAL, columns=["questionAt"], expected_run="old")


@pytest.mark.parametrize("department,role,team,expected", [
    ("MR(DM)", "社員MR", "大阪営業", "大阪営業"),
    ("MR(HCS)", "コントラクトMR", "関西A", "関西A"),
    ("MR(ブロック)", "社員MR", "関西B", "関西B"),
    ("MR(DM)", "社員MR", None, ""),
    ("MR(DM)", "本部メンバー", "旧所属", ""),
    ("DM本社", "本部メンバー", "旧所属", ""),
])
def test_log_team_uses_published_roster_not_live_profile_or_event(department, role, team, expected):
    window = _window(datetime.now(timezone.utc))
    directory = _Directory()
    person = directory.users[1] if department == "DM本社" else directory.users[0]
    person.update(department=department, role=role, user_id="sub", team=team)
    event = {
        "roster_id": person["roster_id"], "user_id": "sub", "valid_question": True,
        "question_ts": window.start_utc, "request_id": "1", "question_event_id": "q1",
        "team": "質問時の所属",
    }
    analytics = _Analytics([event])
    service = AnalyticsService(analytics=analytics, directory=directory, pipeline=_Pipeline(), settings=Settings())
    analytics.user_log_events = lambda **kw: analytics.rows
    person["team"] = "集計後の変更"
    result = service.user_log_rows(window=window, scope=AnalysisScope.USER_MAP,
                                   roster_id=expected_number(person["roster_id"]), columns=["team"])
    assert result["rows"] == [{"team": expected}]


def test_user_log_groups_text_by_verified_person_space_and_conversation_and_keeps_expired_rows():
    now = datetime.now(timezone.utc)
    directory = _Directory()
    directory.users[0].update(user_id="sub", chat_user_id="chat")
    rows = [
        {"roster_id": "field_1", "user_id": "sub", "valid_question": True,
         "question_ts": now - timedelta(days=1), "request_id": req, "space_id": space,
         "question_event_id": req, "conversation_id": "conversation", "turn_id": req}
        for req, space in (("one", "lcs"), ("two", "lcs"), ("three", "unattributed"))]
    analytics = _Analytics(rows)
    analytics.user_log_events = lambda **kw: analytics.rows
    service = AnalyticsService(analytics=analytics, directory=directory, pipeline=_Pipeline(), settings=Settings())

    class History:
        calls = []
        def for_space(self, space):
            assert space == "lcs"
            return self
        def resolve_owner(self, person):
            assert person["user_id"] == "sub"
            return "ready", "chat"
        def log_texts(self, *, chat_user_id, conversation_id, events, columns):
            self.calls.append((chat_user_id, conversation_id, len(events)))
            return [{"answerText": "保管中"}, {}]
    history = History()
    options = dict(window=_window(now), scope=AnalysisScope.USER_MAP, roster_id="field_1",
                   columns=["answerText"], history=history)
    assert service.user_log_rows(**options)["rows"] == [{"answerText": "保管中"}, {"answerText": ""}, {"answerText": ""}]
    assert history.calls == [("chat", "conversation", 2)]
    directory.users[0]["is_active"] = False
    assert service.user_log_rows(**options)["rows"] == [{"answerText": ""}] * 3
    assert len(history.calls) == 1


def test_log_export_uses_the_table_period_for_metric_filters_and_the_chosen_dates_for_events():
    from app.contracts.analytics import UserFilters

    chart = _window(datetime(2026, 11, 18, 15, tzinfo=timezone.utc))
    log = _window(datetime(2026, 11, 28, 15, tzinfo=timezone.utc))
    record = {
        "roster_id": "field_1", "space_id": "lcs", "conversation_id": "chat",
        "turn_id": "turn-1", "request_id": "req-1", "question_event_id": "req-1",
        "valid_question": True, "turn_linked": True, "is_turn_start": True,
        "question_date": "2026-11-18", "question_ts": chart.end_utc - timedelta(hours=1),
    }
    directory, analytics = _Directory(), _Analytics([record])
    service = AnalyticsService(analytics=analytics, pipeline=_Pipeline(), directory=directory, settings=Settings())
    analytics.overview_events = lambda *, window, **_: [record] if window == chart else []
    calls = []

    def log_events(*, window, roster_ids, **_):
        calls.append((window, roster_ids))
        return [{**record, "question_ts": log.start_utc}]

    analytics.user_log_events = log_events
    filters = UserFilters(activeDays=["1"], questions=["1"], successRate=["-"])
    listing = service.overview_users(window=chart, filters=filters)
    assert len(listing["users"]) == 1
    assert "1" in listing["filterOptions"]["questions"]
    result = service.user_log_rows(window=log, selection_window=chart, scope=AnalysisScope.GLOBAL,
                                  filters=filters, columns=["questionAt"])
    assert len(result["rows"]) == 1 and calls == [(log, ["field_1"])]
    assert service.user_log_rows(window=log, selection_window=log, scope=AnalysisScope.GLOBAL,
                                 filters=filters, columns=["questionAt"])["rows"] == []
    assert len(calls) == 1


def test_personal_core_scopes_reads_and_peer_receipt_rejoins_existing_export():
    from app.contracts.analytics import UserCoreResponse, UserComparisonResponse
    now = datetime.now(timezone.utc)
    directory = _Directory()
    teammate = {**directory.users[0], "roster_id": "colleague", "email": "p2@example.com", "name": "同僚"}
    directory.users.append(teammate)
    class ReadRecorder(_Analytics):
        def __init__(self):
            super().__init__([{"roster_id": "field_1", "question_ts": now - timedelta(hours=1),
                              "question_date": now.date().isoformat(), "valid_question": True,
                              "product_measurement_state": "measured", "primary_product_name": "製品A"}])
            self.populations = []

        def overview_events(self, **kwargs):
            self.populations.append(set(kwargs["roster_ids"]))
            return super().overview_events(**kwargs)

    source = ReadRecorder()
    svc = AnalyticsService(analytics=source, pipeline=_Pipeline(), directory=directory, settings=Settings())
    window = _window(now)
    core = UserCoreResponse.model_validate(svc.user_detail("field_1", window=window, defer_comparisons=True))
    assert core.comparisonsDeferred and source.populations == [{"field_1"}]
    assert core.productResolution.primaryProductQuestionCount == 1
    runs = {"expected_run": core.publishedRunId, "expected_news_run": core.newsPublishedRunId}
    peer = UserComparisonResponse.model_validate(svc.user_comparisons("field_1", window=window, **runs))
    assert source.populations[-1] == {"field_1", "colleague"}
    complete = svc.user_detail("field_1", window=window)
    assert peer.comparisons.model_dump() == complete["comparisons"]
    assert peer.personalUsageFingerprint == core.usageFingerprint
    assert peer.usageFingerprint == complete["usageFingerprint"]
    for key in runs:
        with pytest.raises(AnalyticsSnapshotConflictError):
            svc.user_comparisons("field_1", window=window, **{**runs, key: "other-publication"})
    with pytest.raises(KeyError):
        svc.user_comparisons("absent", window=window, **runs)


def test_unknown_area_never_forms_a_comparison_group():
    missing = {"roster_id": "a", "area": "未設定", "role": "社員MR"}
    others = [{**missing, "roster_id": "b"}, {**missing, "roster_id": "c"}]
    assert all(not _ProductionAnalyticsService._same_peer_group(missing, row, "area") for row in others)
    assert all(_ProductionAnalyticsService._same_peer_group(missing, row, "role") for row in others)
