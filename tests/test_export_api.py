import csv
import io
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
import pytest

from app.dependencies import get_analytics_service, get_export_history_factory, get_export_job_repository
from app.main import app
from app.repositories.export_jobs import ExportJobRepository
from app.settings import get_settings


_WINDOW_RESPONSE = {
    "windowStart": "2026-08-17T00:00:00Z",
    "windowEnd": "2026-08-24T00:00:00Z",
    "windowTimezone": "Asia/Tokyo",
}
_EXPORT_SNAPSHOT = {
    "expectedContentFingerprint": "content-fingerprint-1",
    "expectedWindowStart": _WINDOW_RESPONSE["windowStart"],
    "expectedWindowEnd": _WINDOW_RESPONSE["windowEnd"],
    "expectedWindowTimezone": _WINDOW_RESPONSE["windowTimezone"],
}


class _Analytics:
    def overview_users(self, **kwargs):
        assert kwargs["window"].start_utc.isoformat() == "2026-08-17T00:00:00+00:00"
        assert kwargs["window"].end_utc.isoformat() == "2026-08-24T00:00:00+00:00"
        return {
            "scope": "global",
            "scopePolicyVersion": "summary_department_v2",
            "rosterFingerprint": "roster-fingerprint-1",
            "contentFingerprint": "content-fingerprint-1",
            "publishedRunId": "run-1",
            **_WINDOW_RESPONSE,
            "contentDiagnostics": {
                "state": "complete",
                "labelCatalogStatus": "available",
                "rosterStatus": "available",
                "rosterIsolatedCount": 0,
                "rosterIssueCounts": {},
                "issues": [],
            },
            "scopeUserCount": 1,
            "freshness": {
                "state": "fresh",
                "dataThrough": "2026-08-24T00:00:00Z",
            },
            "users": [
                {
                    "rosterId": "roster_1",
                    "role": "本社MR",
                    "department": "MR(DM)",
                    "area": "関西",
                    "areaKey": "関西",
                    "workplace": "=危険な式",
                    "lastActiveAt": "2026-08-24T00:00:00Z",
                    "activeDays7": 2,
                    "userMessageCount7": 4,
                    "activeDaysInPeriod": 2,
                    "userMessageCountInPeriod": 4,
                    "completeDelivery": {
                        "value": 0.75,
                        "measuredCount": 3,
                        "totalCount": 4,
                        "measurementState": "partial",
                        "measurementReason": "historical_unavailable",
                    },
                    "activity": "middle",
                    "activityLabel": "中アクティブ",
                }
            ]
        }

    def user_detail(self, roster_id, **kwargs):
        assert kwargs["window"].start_utc.isoformat() == "2026-08-17T00:00:00+00:00"
        assert kwargs["window"].end_utc.isoformat() == "2026-08-24T00:00:00+00:00"
        no_usage = {
            "measuredCount": 0,
            "totalCount": 0,
            "measurementState": "no_usage",
            "measurementReason": "no_usage",
        }
        measured = {
            "measuredCount": 2,
            "totalCount": 2,
            "measurementState": "measured",
            "measurementReason": "complete",
        }
        axis = {**measured, "isolatedCount": 0}
        return {
            "scope": "user_map",
            "scopePolicyVersion": "summary_department_v2",
            "rosterFingerprint": "roster-fingerprint-1",
            "contentFingerprint": "content-fingerprint-1",
            "publishedRunId": "run-1",
            **_WINDOW_RESPONSE,
            "contentDiagnostics": {
                "state": "complete",
                "labelCatalogStatus": "available",
                "rosterStatus": "available",
                "rosterIsolatedCount": 0,
                "rosterIssueCounts": {},
                "issues": [],
            },
            "freshness": {"state": "fresh", "dataThrough": "2026-08-24T00:00:00Z"},
            "analyticsQuality": {
                "contractVersion": "dashboard_events_v2",
                "isolatedEventCount": 0,
                "totalEventCount": 2,
                "classification": dict(axis),
                "task": dict(axis),
                "product": dict(axis),
                "sourcePipeline": {
                    "publishedRunId": "run-1",
                    "latestRunId": "run-1",
                    "latestRunStatus": "succeeded",
                    "latestRunErrorCode": "",
                    "latestRunFinishedAt": "2026-08-24T00:00:00Z",
                    "state": "clean",
                    "quarantinedEventCount": 0,
                    "deduplicatedDeliveryCount": 0,
                    "repairedDuplicateFactCount": 0,
                    "axisUnmeasuredFindingCount": 0,
                    "batchBlockingFailureCount": 0,
                },
            },
            "profile": {
                "rosterId": roster_id,
                "area": "関西",
                "workplace": "大阪",
                "role": "本社MR",
                "department": "MR(DM)",
                "mrExperience": "8年",
            },
            "summary": {
                "lastActiveAt": "2026-08-24T00:00:00Z",
                "activeDays": 1,
                "questions": 2,
                "questionsPerActiveDay": 2.0,
                "completeDelivery": {"value": 1.0, **measured},
                "p95Latency": {"valueMs": 2500, **measured},
            },
            "comparisons": {
                "area": {"label": "関西", "peerCount": 3, "activeDaysPeerCount": 2, "averageQuestions": 1.0, "averageActiveDays": 0.5,
                         "averageCompleteDelivery": {"value": None, "measuredCount": 1, "totalCount": 3, "measurementState": "partial", "measurementReason": "population_without_usage"}},
                "role": {"label": "本社MR", "peerCount": 0, "activeDaysPeerCount": 0, "averageQuestions": None, "averageActiveDays": None,
                         "averageCompleteDelivery": {"value": None, **no_usage}},
            },
            "trend": [{"date": "2026-08-24", "questions": 2, "completeDelivery": {"value": 1.0, **measured}, "isPartial": False}],
            "products": [{"label": "テルフュージョン", "count": 2}],
            "productResolution": {"candidateCount": 2, "resolvedCount": 2, "unresolvedQuestions": 0, "resolutionRate": 1.0, **measured},
            "tasks": [{"key": "fact_lookup", "label": "情報確認", "count": 2, "rate": 1.0}],
            "taskMeasurement": measured,
            "questionCategories": [{"key": "product_information", "label": "製品情報・仕様", "count": 2, "rate": 1.0}],
            "questionCategoryMeasurement": measured,
            "modes": [{"key": "websearch", "label": "Web検索モード", "count": 2, "rate": 1.0}],
            "modeMeasurement": measured,
            "devices": [{"key": "desktop", "label": "PC", "count": 2, "rate": 1.0}],
            "deviceMeasurement": measured,
        }


class _DegradedAnalytics(_Analytics):
    @staticmethod
    def _degraded(payload: dict) -> dict:
        return {
            **payload,
            "contentDiagnostics": {
                "state": "degraded",
                "labelCatalogStatus": "unavailable",
                "rosterStatus": "available",
                "rosterIsolatedCount": 0,
                "rosterIssueCounts": {},
                "issues": ["label_catalog_unavailable"],
            },
        }

    def overview_users(self, **kwargs):
        return self._degraded(super().overview_users(**kwargs))

    def user_detail(self, roster_id, **kwargs):
        return self._degraded(super().user_detail(roster_id, **kwargs))


class _ScopedLabelFailure(_DegradedAnalytics):
    @staticmethod
    def _degraded(payload: dict) -> dict:
        result = _DegradedAnalytics._degraded(payload)
        result["contentDiagnostics"]["labelIssues"] = ["label_catalog_unavailable"]
        return result


class _MissingDiagnosticsAnalytics(_Analytics):
    def overview_users(self, **kwargs):
        payload = super().overview_users(**kwargs)
        payload.pop("contentDiagnostics")
        return payload


class _InvalidDiagnosticsAnalytics(_Analytics):
    def user_detail(self, roster_id, **kwargs):
        payload = super().user_detail(roster_id, **kwargs)
        payload["contentDiagnostics"] = {
            "state": "complete",
            "labelCatalogStatus": "available",
            "issues": "not-an-array",
        }
        return payload


class _ContradictoryRosterDiagnosticsAnalytics(_Analytics):
    def overview_users(self, **kwargs):
        payload = super().overview_users(**kwargs)
        payload["contentDiagnostics"] = {
            "state": "complete",
            "labelCatalogStatus": "available",
            "rosterStatus": "partial",
            "rosterIsolatedCount": 1,
            "rosterIssueCounts": {"duplicate_email": 2},
            "issues": [],
        }
        return payload


class _Exports(ExportJobRepository):
    def __init__(self) -> None:
        self.jobs = {}
        self.retry_ids = {}

    def put(self, job):
        self.jobs[job["job_id"]] = dict(job)
        return dict(job)

    def get_for_retry(self, retry_id):
        return self.get(self.retry_ids.get(retry_id, retry_id))

    def put_idempotent(self, job, *, retry_id):
        existing = self.get_for_retry(retry_id)
        if existing is not None and not self.is_expired(existing):
            return dict(existing)
        self.retry_ids[retry_id] = job["job_id"]
        return self.put(job)

    def cleanup_expired(self, *, limit=200):
        return 0

    def get(self, job_id):
        return self.jobs.get(job_id)

    def delete(self, job_id, *, expected=None):
        self.jobs.pop(job_id, None)


def _settings():
    return get_settings().model_copy(
        update={
            "monitor_admin_allowlist": "admin@example.com",
            "monitor_allow_unverified_local": True,
        }
    )


@pytest.fixture
def user_log_client(monkeypatch):
    from app.domain.user_log_columns import USER_LOG_COLUMNS

    calls = []
    history = object()
    monkeypatch.setitem(app.dependency_overrides, get_export_history_factory, lambda: lambda: history)

    class LogService:
        def user_log_rows(self, **kwargs):
            calls.append(kwargs)
            row = {key: "" for key in USER_LOG_COLUMNS}
            row.update(questionAt="2026-08-24 23:59:59", team="関西チーム", questionText="=数式,質問", answerText="回答\n続き")
            return {"rows": [row], "publishedRunId": "pub", "rosterFingerprint": "roster",
                    "contentFingerprint": "content", "scopePolicyVersion": "policy",
                    "freshness": {"dataThrough": "2026-08-25T00:00:00Z"}}

    monkeypatch.setitem(app.dependency_overrides, get_settings, _settings)
    monkeypatch.setitem(app.dependency_overrides, get_analytics_service, LogService)
    exports = _Exports()
    monkeypatch.setitem(app.dependency_overrides, get_export_job_repository, lambda: exports)
    request = {"kind": "user_logs", "startDate": "2026-08-24", "endDate": "2026-08-24",
               "idempotencyKey": "log-csv-1", "expectedPublishedRunId": "pub",
               "expectedRosterFingerprint": "roster", "expectedContentFingerprint": "content",
               "expectedScopePolicyVersion": "policy"}
    with TestClient(app, headers={"x-monitor-admin-email": "admin@example.com"}) as client:
        yield client, request, calls, history


@pytest.mark.parametrize("phase", ["cleanup", "lookup", "uncommitted", "committed"])
def test_same_key_recovers_after_uncertain_firestore_receipt(user_log_client, monkeypatch, phase):
    from google.api_core import exceptions

    client, request, _, _ = user_log_client
    repo = app.dependency_overrides[get_export_job_repository]()
    method = {"cleanup": "cleanup_expired", "lookup": "get_for_retry"}.get(phase, "put_idempotent")
    original = getattr(repo, method)
    def interrupted(*args, **kwargs):
        if phase == "committed":
            original(*args, **kwargs)
        if phase == "uncommitted":
            raise ValueError("transaction retries exhausted") from exceptions.Aborted("busy")
        if phase == "lookup":
            raise exceptions.RetryError("retry timeout", exceptions.ServiceUnavailable("offline"))
        raise exceptions.DeadlineExceeded("response lost")

    monkeypatch.setattr(repo, method, interrupted)
    failed = client.post("/api/export/jobs", json=request)
    assert failed.status_code == 503
    assert failed.json()["detail"]["code"] == "export_receipt_unavailable"
    assert failed.headers["retry-after"] == "2"
    before = set(repo.jobs)
    assert len(before) == int(phase == "committed")
    monkeypatch.setattr(repo, method, original)
    recovered = client.post("/api/export/jobs", json=request)
    assert recovered.status_code == 201
    job = recovered.json()
    assert set(repo.jobs) == {job["jobId"]}
    if before:
        assert before == {job["jobId"]}
    assert client.get(job["downloadUrl"]).content.startswith(b"\xef\xbb\xbf")
    assert client.post("/api/export/jobs", json=request).json()["downloadUrl"] == job["downloadUrl"]


def test_firestore_receipt_permission_denial_is_distinct_from_retryable_failure(user_log_client, monkeypatch):
    from google.api_core.exceptions import PermissionDenied

    client, request, _, _ = user_log_client
    repo = app.dependency_overrides[get_export_job_repository]()
    def denied(*args, **kwargs):
        raise PermissionDenied("configured database is unreadable")
    monkeypatch.setattr(repo, "get_for_retry", denied)
    result = client.post("/api/export/jobs", json=request)
    assert result.status_code == 503
    assert result.json()["detail"]["code"] == "export_receipt_configuration"
    assert "retry-after" not in result.headers
    assert not repo.jobs


def test_user_log_catalog_default_and_selected_columns(user_log_client, monkeypatch):
    from app.domain.user_log_columns import USER_LOG_COLUMNS

    client, request, calls, history = user_log_client
    catalog = client.get("/api/export/user-log-columns").json()["columns"]
    assert [c["key"] for c in catalog] == list(USER_LOG_COLUMNS)
    assert client.get("/api/export/user-log-columns", headers={"x-monitor-admin-email": ""}).status_code in (401, 403)
    response = client.post("/api/export/jobs", json=request)
    assert response.status_code == 201, response.text
    data = response.json()
    assert data["filename"] == "monitor_user_logs_2026-08-24_2026-08-24_JST.csv" and data["rowCount"] == 1
    assert calls[-1]["history"] is history and calls[-1]["scope"] == "global"
    assert calls[-1]["window"].start_utc.isoformat() == "2026-08-23T15:00:00+00:00"
    assert calls[-1]["window"].end_utc.isoformat() == "2026-08-24T15:00:00+00:00"
    download = client.get(data["downloadUrl"])
    assert download.status_code == 200 and download.content.startswith(b"\xef\xbb\xbf")
    reader = csv.DictReader(io.StringIO(download.content.decode("utf-8-sig"), newline=""))
    assert reader.fieldnames == [c["label"] for c in catalog]
    row, = reader
    assert row["チーム名"] == "関西チーム"
    assert row["質問本文"] == "'=数式,質問" and row["回答本文"] == "回答\n続き"

    monkeypatch.setitem(app.dependency_overrides, get_export_history_factory,
                        lambda: lambda: pytest.fail("metadata-only export opened Firestore chat"))
    selected = dict(request, idempotencyKey="log-csv-2", columns=["mode", "questionAt"], rosterId="roster_1")
    result = client.post("/api/export/jobs", json=selected)
    assert result.status_code == 201, result.text
    assert calls[-1]["scope"] == "user_map" and calls[-1]["roster_id"] == "roster_1"
    assert calls[-1]["history"] is None
    rows = list(csv.reader(io.StringIO(client.get(result.json()["downloadUrl"]).content.decode("utf-8-sig"))))
    assert rows == [["利用モード", "質問日時（日本時間）"], ["", "2026-08-24 23:59:59"]]
    assert client.post("/api/export/jobs", json=dict(selected, columns=["area"])).status_code == 409
    assert client.post("/api/export/jobs", json=dict(selected, idempotencyKey="log-csv-3",
                                                    expectedContentFingerprint="changed")).status_code == 409


@pytest.mark.parametrize("overrides", [
    {"columns": []}, {"columns": ["area", "area"]}, {"columns": ["personNumber"]},
    {"columns": ["email"]}, {"startDate": "2026-02-30"}, {"endDate": "2026-08-23"},
    {"startDate": "2026-08-24T00:00:00Z"}, {"endDate": "9999-12-31"},
])
def test_user_log_rejects_invalid_selection_before_reading(user_log_client, overrides):
    client, request, calls, _ = user_log_client
    assert client.post("/api/export/jobs", json=dict(request, **overrides)).status_code == 422
    assert not calls


def test_summary_export_with_unknown_watermark_does_not_claim_a_partial_day() -> None:
    from app.routers.export import ExportJobRequest, _create_content

    class MissingWatermark(_Analytics):
        def overview_users(self, **kwargs):
            payload = super().overview_users(**kwargs)
            payload["freshness"] = {"state": "unknown", "dataThrough": ""}
            return payload

    request = ExportJobRequest(
        kind="overview_users", preset="last_7d", expectedPublishedRunId="run-1",
        expectedRosterFingerprint="roster-fingerprint-1", expectedScopePolicyVersion="summary_department_v2",
        **_EXPORT_SNAPSHOT, idempotencyKey="unknown-watermark",
    )
    _, contents, _, _ = _create_content(request, MissingWatermark(), _settings())
    row = next(csv.DictReader(io.StringIO(contents.lstrip("\ufeff"))))
    assert row["更新状態"] == "更新状態不明"
    assert row["途中集計日"] == ""


@pytest.mark.parametrize(("kind", "columns"), [
    ("overview_users", ["期間内質問数", "雇用区分"]),
    ("user_detail", ["値", "セクション"]),
])
def test_selected_report_columns_match_full_download_and_retry_identity(monkeypatch, kind, columns):
    exports = _Exports()
    monkeypatch.setitem(app.dependency_overrides, get_settings, _settings)
    monkeypatch.setitem(app.dependency_overrides, get_analytics_service, _Analytics)
    monkeypatch.setitem(app.dependency_overrides, get_export_job_repository, lambda: exports)
    client = TestClient(app, headers={"x-monitor-admin-email": "admin@example.com"})
    catalog = client.get("/api/export/report-columns", params={"kind": kind})
    assert set(columns) <= {item["key"] for item in catalog.json()["columns"]}
    body = {"kind": kind, "preset": "last_7d", "expectedPublishedRunId": "run-1",
            "expectedRosterFingerprint": "roster-fingerprint-1", "expectedScopePolicyVersion": "summary_department_v2",
            **_EXPORT_SNAPSHOT, "idempotencyKey": "full-report-columns"}
    if kind == "user_detail":
        body["rosterId"] = "roster_1"
    def download(request):
        result = client.post("/api/export/jobs", json=request)
        assert result.status_code == 201, result.text
        file = client.get(result.json()["downloadUrl"])
        assert file.status_code == 200
        return list(csv.reader(io.StringIO(file.content.decode("utf-8-sig"))))
    full = download(body)
    all_columns = [item["key"] for item in catalog.json()["columns"]]
    assert download({**body, "columns": all_columns, "idempotencyKey": "explicit-all-columns"}) == full
    assert client.post("/api/export/jobs", json={**body, "columns": columns}).status_code == 409
    subset = download({**body, "columns": columns, "idempotencyKey": "selected-report-columns"})
    assert subset[0] == columns
    assert subset[1:] == [[row[full[0].index(key)] for key in columns] for row in full[1:]]
    for invalid in ([], columns[:1] * 2, ["email"]):
        assert client.post("/api/export/jobs", json={**body, "columns": invalid}).status_code == 422


def test_exports_keep_each_download_generation_and_expire_relative_dates_at_tokyo_midnight(monkeypatch):
    clock = datetime(2026, 11, 30, 14, 58, tzinfo=timezone.utc)
    midnight = clock.replace(hour=15, minute=0)
    monkeypatch.setattr(_Exports, "now", staticmethod(lambda: clock))
    exports = _Exports()
    monkeypatch.setitem(app.dependency_overrides, get_settings, _settings)
    monkeypatch.setitem(app.dependency_overrides, get_analytics_service, _Analytics)
    monkeypatch.setitem(app.dependency_overrides, get_export_job_repository, lambda: exports)
    body = {"kind": "overview_users", **_EXPORT_SNAPSHOT, "expectedPublishedRunId": "run-1",
            "expectedRosterFingerprint": "roster-fingerprint-1", "expectedScopePolicyVersion": "summary_department_v2",
            "idempotencyKey": "relative-key", "preset": "today"}
    with TestClient(app, headers={"x-monitor-admin-email": "admin@example.com"}) as client:
        def issue(payload):
            result = client.post("/api/export/jobs", json=payload)
            assert result.status_code == 201, result.text
            return result.json()

        first = issue(body)
        absolute = issue({**body, "idempotencyKey": "absolute-key", "preset": "custom"})
        assert datetime.fromisoformat(first["expiresAt"]) == midnight
        assert datetime.fromisoformat(absolute["expiresAt"]) == clock + timedelta(hours=1)
        assert issue(body) == first
        assert client.get(first["downloadUrl"]).status_code == 200
        clock = midnight
        assert client.get(first["downloadUrl"]).status_code == 410
        assert client.get(absolute["downloadUrl"]).status_code == 200
        second = issue(body)
        assert second["jobId"] != first["jobId"]
        assert client.get(first["downloadUrl"]).status_code == 410
        assert client.get(second["downloadUrl"]).status_code == 200
        assert client.delete(first["downloadUrl"].removesuffix("/download")).status_code == 410
        assert client.get(second["downloadUrl"]).status_code == 200
        clock = datetime.fromisoformat(absolute["expiresAt"])
        assert client.get(absolute["downloadUrl"]).status_code == 410


def test_export_is_job_only_owner_scoped_and_not_legacy_get_csv() -> None:
    exports = _Exports()
    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_analytics_service] = _Analytics
    app.dependency_overrides[get_export_job_repository] = lambda: exports
    client = TestClient(app)
    headers = {"x-monitor-admin-email": "admin@example.com"}
    try:
        response = client.post(
            "/api/export/jobs",
            json={
                "kind": "overview_users",
                "preset": "last_7d",
                "expectedPublishedRunId": "run-1",
                "expectedRosterFingerprint": "roster-fingerprint-1",
                "expectedScopePolicyVersion": "summary_department_v2",
                **_EXPORT_SNAPSHOT,
                "idempotencyKey": "csv-test-key-1",
            },
            headers=headers,
        )
        assert response.status_code == 201
        job_id = response.json()["jobId"]
        download = client.get(f"/api/export/jobs/{job_id}/download", headers=headers)
        assert download.status_code == 200
        assert "set-cookie" not in download.headers
        token = "4" * 32
        receipt = client.get(response.json()["downloadUrl"], params={"transfer": token}, headers=headers)
        assert receipt.cookies[f"monitor_csv_{token}"] == "200"
        assert "Path=/dashboard" in receipt.headers["set-cookie"]
        assert "set-cookie" not in client.get(response.json()["downloadUrl"], params={"transfer": "invalid"}, headers=headers).headers
        denied = client.get(response.json()["downloadUrl"], params={"transfer": token},
                            headers={"x-monitor-admin-email": "second@example.com"})
        assert denied.status_code in (403, 404)
        assert denied.cookies[f"monitor_csv_{token}"] == str(denied.status_code)
        assert "利用者" not in download.text
        assert "roster_1" not in download.text and "user@example.com" not in download.text
        assert "'=危険な式" in download.text
        assert "過去データに項目なし" in download.text
        assert "no-store" in download.headers["cache-control"]
        csv_rows = list(csv.DictReader(io.StringIO(download.text.lstrip("\ufeff"))))
        assert csv_rows[0]["初回質問・モード判定不可"] == "4"
        assert csv_rows[0]["回答試行・モード判定不可"] == ""
        assert csv_rows[0]["初回質問・社外モード"] == "0"
        assert csv_rows[0]["更新状態"] == "更新済み"
        assert csv_rows[0]["途中集計日"] == "2026-08-17; 2026-08-24"
        assert csv_rows[0]["分析開始時刻"] == _WINDOW_RESPONSE["windowStart"]
        assert csv_rows[0]["分析終了時刻"] == _WINDOW_RESPONSE["windowEnd"]
        assert csv_rows[0]["分析タイムゾーン"] == _WINDOW_RESPONSE["windowTimezone"]
        assert client.get("/api/export/users.csv", headers=headers).status_code == 404

        changed_snapshot = client.post(
            "/api/export/jobs",
            json={
                "kind": "overview_users",
                "preset": "last_7d",
                "expectedPublishedRunId": "older-run",
                "expectedRosterFingerprint": "roster-fingerprint-1",
                "expectedScopePolicyVersion": "summary_department_v2",
                **_EXPORT_SNAPSHOT,
                "idempotencyKey": "csv-test-key-snapshot",
            },
            headers=headers,
        )
        assert changed_snapshot.status_code == 409
        assert changed_snapshot.json()["detail"]["code"] == "snapshot_changed"

        changed_roster = client.post(
            "/api/export/jobs",
            json={
                "kind": "overview_users",
                "preset": "last_7d",
                "expectedPublishedRunId": "run-1",
                "expectedRosterFingerprint": "older-roster",
                "expectedScopePolicyVersion": "summary_department_v2",
                **_EXPORT_SNAPSHOT,
                "idempotencyKey": "csv-test-key-roster",
            },
            headers=headers,
        )
        assert changed_roster.status_code == 409
        assert changed_roster.json()["detail"]["code"] == "snapshot_changed"

        changed_content = client.post(
            "/api/export/jobs",
            json={
                "kind": "overview_users",
                "preset": "last_7d",
                "expectedPublishedRunId": "run-1",
                "expectedRosterFingerprint": "roster-fingerprint-1",
                "expectedScopePolicyVersion": "summary_department_v2",
                **{
                    **_EXPORT_SNAPSHOT,
                    "expectedContentFingerprint": "older-content",
                },
                "idempotencyKey": "csv-test-key-content",
            },
            headers=headers,
        )
        assert changed_content.status_code == 409
        assert changed_content.json()["detail"]["code"] == "snapshot_changed"

        changed_window = client.post(
            "/api/export/jobs",
            json={
                "kind": "overview_users",
                "preset": "last_7d",
                "expectedPublishedRunId": "run-1",
                "expectedRosterFingerprint": "roster-fingerprint-1",
                "expectedScopePolicyVersion": "summary_department_v2",
                **{**_EXPORT_SNAPSHOT, "expectedWindowTimezone": "UTC"},
                "idempotencyKey": "csv-test-key-window",
            },
            headers=headers,
        )
        assert changed_window.status_code == 409
        assert changed_window.json()["detail"]["code"] == "snapshot_changed"

        retried = client.post(
            "/api/export/jobs",
            json={
                "kind": "overview_users",
                "preset": "last_7d",
                "expectedPublishedRunId": "run-1",
                "expectedRosterFingerprint": "roster-fingerprint-1",
                "expectedScopePolicyVersion": "summary_department_v2",
                **_EXPORT_SNAPSHOT,
                "idempotencyKey": "csv-test-key-1",
            },
            headers=headers,
        )
        assert retried.status_code == 201
        assert retried.json()["jobId"] == job_id

        conflict = client.post(
            "/api/export/jobs",
            json={
                "kind": "overview_users",
                "preset": "last_7d",
                "q": "roster_0123456789abcdef0123",
                "expectedPublishedRunId": "run-1",
                "expectedRosterFingerprint": "roster-fingerprint-1",
                "expectedScopePolicyVersion": "summary_department_v2",
                **_EXPORT_SNAPSHOT,
                "idempotencyKey": "csv-test-key-1",
            },
            headers=headers,
        )
        assert conflict.status_code == 409

        exports.jobs[job_id]["created_by"] = "other@example.com"
        assert client.get(f"/api/export/jobs/{job_id}", headers=headers).status_code == 404
        exports.jobs[job_id]["created_by"] = "admin@example.com"
        assert client.delete(f"/api/export/jobs/{job_id}", headers=headers).status_code == 204
        assert client.get(f"/api/export/jobs/{job_id}", headers=headers).status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_user_detail_csv_contains_all_analytics_axes_without_conversation_text() -> None:
    exports = _Exports()
    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_analytics_service] = _Analytics
    app.dependency_overrides[get_export_job_repository] = lambda: exports
    client = TestClient(app)
    headers = {"x-monitor-admin-email": "admin@example.com"}
    try:
        response = client.post(
            "/api/export/jobs",
            json={
                "kind": "user_detail",
                "rosterId": "roster_1",
                "preset": "last_7d",
                "expectedPublishedRunId": "run-1",
                "expectedRosterFingerprint": "roster-fingerprint-1",
                "expectedScopePolicyVersion": "summary_department_v2",
                **_EXPORT_SNAPSHOT,
                "idempotencyKey": "csv-user-detail-1",
            },
            headers=headers,
        )
        assert response.status_code == 201
        download = client.get(response.json()["downloadUrl"], headers=headers)
        assert download.status_code == 200
        assert "roster_1" not in download.text + download.headers["content-disposition"] + response.json()["filename"]
        assert "利用者" not in download.text.replace("の利用者との比較", "") and "user@example.com" not in download.text
        for expected in (
            "P95応答時間",
            "回答成功率",
            "テルフュージョン",
            "質問種類",
            "質問テーマ",
            "利用モード",
            "デバイス",
        ):
            assert expected in download.text
        records = list(csv.DictReader(io.StringIO(download.text.lstrip("\ufeff"))))
        modes = {row["項目"]: row["値"] for row in records if row["セクション"] == "利用モード"}
        comparisons = {row["項目"]: row["値"] for row in records if row["セクション"] == "比較"}
        assert comparisons["同じエリアの利用者との比較・平均回答成功率"] == "比較人数不足"
        assert comparisons["同じエリアの利用者との比較・回答成功率の集計人数"] == "1"
        assert comparisons["同じエリアの利用者との比較・利用日数（平日）の集計人数"] == "2"
        assert comparisons["同じエリアの利用者との比較・平均利用日数（平日）"] == "0.5"
        assert comparisons["同じ役割の利用者との比較・平均質問数"] == "比較人数不足"
        assert "利用した平日1日あたりの質問数" in download.text
        assert modes["社内モード"] == modes["旧・標準"] == modes["モード判定不可"] == "0"
        assert modes["社外モード"] == "2" and modes["社外モードの割合"] == "100.0%"
        assert "Web検索モード" not in modes
        assert "製品の仕様を教えてください" not in download.text
        assert "通常の分析CSVには含めません" in download.text
    finally:
        app.dependency_overrides.clear()


def test_export_refuses_to_claim_a_degraded_label_snapshot_is_complete() -> None:
    exports = _Exports()
    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_analytics_service] = _DegradedAnalytics
    app.dependency_overrides[get_export_job_repository] = lambda: exports
    client = TestClient(app)
    headers = {"x-monitor-admin-email": "admin@example.com"}
    try:
        for kind, roster_id in (
            ("overview_users", ""),
            ("user_detail", "roster_1"),
        ):
            response = client.post(
                "/api/export/jobs",
                json={
                    "kind": kind,
                    "rosterId": roster_id,
                    "preset": "last_7d",
                    "expectedPublishedRunId": "run-1",
                    "expectedRosterFingerprint": "roster-fingerprint-1",
                    "expectedScopePolicyVersion": "summary_department_v2",
                    **_EXPORT_SNAPSHOT,
                    "idempotencyKey": f"degraded-{kind}",
                },
                headers=headers,
            )
            assert response.status_code == 503
            assert response.json()["detail"]["code"] == "content_snapshot_incomplete"
            assert response.json()["detail"]["issues"] == [
                "label_catalog_unavailable"
            ]
        assert exports.jobs == {}
        app.dependency_overrides[get_analytics_service] = _ScopedLabelFailure
        for kind, roster in (("overview_users", ""), ("user_detail", "roster_1")):
            created = client.post("/api/export/jobs", json={
                "kind": kind, "rosterId": roster, "preset": "last_7d",
                "expectedPublishedRunId": "run-1", "expectedRosterFingerprint": "roster-fingerprint-1",
                "expectedScopePolicyVersion": "summary_department_v2", **_EXPORT_SNAPSHOT,
                "idempotencyKey": f"metrics-only-{kind}",
            }, headers=headers)
            assert created.status_code == 201, created.text
    finally:
        app.dependency_overrides.clear()


def test_export_fails_closed_when_content_diagnostics_are_missing_or_invalid() -> None:
    exports = _Exports()
    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_export_job_repository] = lambda: exports
    client = TestClient(app)
    headers = {"x-monitor-admin-email": "admin@example.com"}
    try:
        cases = (
            (_MissingDiagnosticsAnalytics, "overview_users", ""),
            (_InvalidDiagnosticsAnalytics, "user_detail", "roster_1"),
            (_ContradictoryRosterDiagnosticsAnalytics, "overview_users", ""),
        )
        for analytics, kind, roster_id in cases:
            app.dependency_overrides[get_analytics_service] = analytics
            response = client.post(
                "/api/export/jobs",
                json={
                    "kind": kind,
                    "rosterId": roster_id,
                    "preset": "last_7d",
                    "expectedPublishedRunId": "run-1",
                    "expectedRosterFingerprint": "roster-fingerprint-1",
                    "expectedScopePolicyVersion": "summary_department_v2",
                    **_EXPORT_SNAPSHOT,
                    "idempotencyKey": f"invalid-diagnostics-{kind}",
                },
                headers=headers,
            )
            assert response.status_code == 503
            assert response.json()["detail"] == {
                "code": "content_snapshot_incomplete",
                "message": "公開データの対象範囲を確認できないため、CSVを作成できません。",
                "issues": ["invalid_content_diagnostics"],
            }
        assert exports.jobs == {}
    finally:
        app.dependency_overrides.clear()


def test_custom_export_range_uses_inclusive_jst_date_and_empty_csv_stays_machine_readable():
    from datetime import timedelta
    from app.routers.export import _job_response, _report_filename, _csv_text
    from app.time_window import resolve_time_window

    settings = _settings().model_copy(update={"monitor_analytics_start_at": ""})
    window = resolve_time_window(settings=settings, days=7, preset="", start="2026-08-16T15:00:00Z",
                                 end="2026-08-18T15:00:00Z", as_of="2026-08-20T00:00:00Z",
                                 require_current_as_of=False)
    filename = _report_filename("monitor_summary_all", window, row_count=0, data_through="2026-08-18T14:11:03Z")
    assert filename == "monitor_summary_all_2026-08-17_2026-08-18_0rows_asof-20260818T231103_JST.csv"
    job = {"job_id": "export_" + "0" * 40, "kind": "overview_users", "filename": filename, "row_count": 0,
           "expires_at": datetime.now(timezone.utc) + timedelta(hours=1),
           "snapshot_metadata": {"window_start": "2026-08-16T15:00:00Z", "window_end": "2026-08-18T15:00:00Z",
                                 "data_through": "2026-08-18T14:11:03Z"}}
    assert "対象者は0件" in _job_response(job, _Exports(), job["job_id"])["emptyNotice"]
    assert "2026-08-18 23:11:03" in _job_response(job, _Exports(), job["job_id"])["emptyNotice"]
    assert list(csv.DictReader(io.StringIO(_csv_text(["roster_id"], []).lstrip("\ufeff")))) == []
