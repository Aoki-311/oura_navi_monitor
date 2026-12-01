from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from google.api_core.exceptions import (
    BadRequest,
    DeadlineExceeded,
    Forbidden,
    GatewayTimeout,
    GoogleAPICallError,
    InternalServerError,
    NotFound,
    ServiceUnavailable,
    TooManyRequests,
)
from google.cloud import bigquery

from app.settings import Settings
from app.repositories.read_cache import PublishedReadCache


logger = logging.getLogger(__name__)


class PipelineRepository:
    def __init__(self, settings: Settings, *, client: Any | None = None) -> None:
        self._settings = settings
        self._client = client or bigquery.Client(project=settings.monitor_project_id)
        dataset = f"{settings.monitor_project_id}.{settings.monitor_bq_dataset}"
        self._table = f"`{dataset}.pipeline_state`"
        self._runs_table = f"`{dataset}.pipeline_runs`"
        self._quality_table = f"`{dataset}.pipeline_quality_events`"
        self._issue_table = f"`{dataset}.pipeline_event_issues`"
        self._reads = PublishedReadCache()

    def _query_config(
        self,
        *,
        parameters: list[bigquery.ScalarQueryParameter] | None = None,
    ) -> bigquery.QueryJobConfig:
        return bigquery.QueryJobConfig(
            maximum_bytes_billed=max(
                1,
                int(self._settings.monitor_query_maximum_bytes),
            ),
            use_query_cache=True,
            query_parameters=list(parameters or []),
        )

    @staticmethod
    def _provider_error_code(error: GoogleAPICallError) -> str:
        if isinstance(error, NotFound):
            return "schema_unavailable"
        if isinstance(error, Forbidden):
            return "permission_denied"
        if isinstance(
            error,
            (
                DeadlineExceeded,
                GatewayTimeout,
                InternalServerError,
                ServiceUnavailable,
                TooManyRequests,
            ),
        ):
            return "provider_unavailable"
        if isinstance(error, BadRequest):
            # A rolling additive schema can make a newly referenced column or
            # field temporarily unavailable. Only that known provider shape is
            # recoverable; syntax and other invalid-query defects must surface.
            messages = [str(error)]
            reasons: list[str] = []
            for detail in getattr(error, "errors", ()) or ():
                if isinstance(detail, dict):
                    messages.append(str(detail.get("message") or ""))
                    reasons.append(str(detail.get("reason") or "").lower())
            normalized = " ".join(messages).lower()
            schema_markers = (
                "unrecognized name",
                "not found inside",
                "no such field",
                "cannot access field",
            )
            if any(marker in normalized for marker in schema_markers):
                return "schema_unavailable"
            provider_markers = (
                "quota exceeded",
                "rate limit exceeded",
                "resources exceeded",
                "query exceeded limit for bytes billed",
                "billing tier limit exceeded",
            )
            provider_reasons = {
                "quotaexceeded",
                "ratelimitexceeded",
                "resourcesexceeded",
                "billingtierlimitexceeded",
            }
            if any(marker in normalized for marker in provider_markers) or any(
                reason in provider_reasons for reason in reasons
            ):
                return "provider_unavailable"
            return "query_invalid"
        return "provider_unavailable"

    @staticmethod
    def _values(row: Any) -> dict[str, Any]:
        values = dict(row.items()) if hasattr(row, "items") else dict(row)
        for field in (
            "data_through",
            "updated_at",
            "latest_run_finished_at",
        ):
            value = values.get(field)
            if isinstance(value, datetime) and value.tzinfo is None:
                values[field] = value.replace(tzinfo=timezone.utc)
        return values

    def _news_published_run(self) -> str:
        return f"""(SELECT published_run_id FROM {self._table}
                    WHERE source = 'news_usage' AND status = 'succeeded'
                    ORDER BY updated_at DESC LIMIT 1)"""

    def publication_versions(self) -> tuple[str, str]:
        """Fresh completion fence; never join a lookup started before the fact reads."""
        try:
            config = self._query_config()
            config.use_query_cache = False
            rows = self._client.query(
                f"""SELECT published_run_id, {self._news_published_run()} AS news_published_run_id
                FROM {self._table} WHERE source = 'published' AND status = 'succeeded'
                ORDER BY updated_at DESC LIMIT 1""",
                job_config=config, location=self._settings.monitor_bq_location,
            ).result()
            row = next(iter(rows), None)
        except GoogleAPICallError as error:
            logger.warning("Could not verify the current analytics publication",
                           extra={"monitor_error_code": self._provider_error_code(error)})
            return "", ""
        return (str(row["published_run_id"] or ""), str(row["news_published_run_id"] or "")) if row else ("", "")

    def publication_snapshot(self) -> dict[str, Any]:
        # Parallel page modules share only an in-flight lookup. A later refresh
        # re-reads the pointer and latest-run diagnostics even after a failure.
        return self._reads.read("publication", self._publication_snapshot, retain=False)

    def published_scope(self) -> dict[str, Any]:
        """Read the publication and roster receipt without unrelated diagnostics."""
        return self._reads.read("published-scope", self._read_pointer, retain=False)

    def _read_pointer(self) -> dict[str, Any]:
        snapshot: dict[str, Any] = {
            "publication_state_available": True,
            "publication_state_error_code": "",
        }
        try:
            publication_rows = list(
                self._client.query(
                    f"""
                    SELECT
                      data_through,
                      published_run_id,
                      {self._news_published_run()} AS news_published_run_id,
                      JSON_VALUE(
                        TO_JSON_STRING(publication),
                        '$.scope_policy_version'
                      ) AS scope_policy_version,
                      JSON_VALUE(
                        TO_JSON_STRING(publication),
                        '$.global_roster_fingerprint'
                      ) AS global_roster_fingerprint,
                      JSON_VALUE(
                        TO_JSON_STRING(publication),
                        '$.global_content_fingerprint'
                      ) AS global_content_fingerprint,
                      JSON_VALUE(
                        TO_JSON_STRING(publication),
                        '$.user_map_roster_fingerprint'
                      ) AS user_map_roster_fingerprint,
                      JSON_VALUE(
                        TO_JSON_STRING(publication),
                        '$.user_map_content_fingerprint'
                      ) AS user_map_content_fingerprint,
                      updated_at
                    FROM {self._table} AS publication
                    WHERE source = 'published' AND status = 'succeeded'
                    ORDER BY updated_at DESC
                    LIMIT 1
                    """,
                    job_config=self._query_config(),
                    location=self._settings.monitor_bq_location,
                ).result()
            )
        except GoogleAPICallError as error:
            error_code = self._provider_error_code(error)
            logger.warning(
                "Monitor publication state is unavailable",
                extra={
                    "monitor_metadata_component": "publication_state",
                    "monitor_error_code": error_code,
                    "provider_exception_type": type(error).__name__,
                },
            )
            return {
                "publication_state_available": False,
                "publication_state_error_code": error_code,
                "quality_diagnostics_available": False,
                "quality_diagnostics_error_code": "publication_state_unavailable",
            }

        if publication_rows:
            snapshot.update(self._values(publication_rows[0]))

        return snapshot

    def _publication_snapshot(self) -> dict[str, Any]:
        snapshot = self.published_scope()
        if snapshot.get("publication_state_available") is False:
            return snapshot
        published_run_id = str(snapshot.get("published_run_id") or "")
        published_updated_at = snapshot.get("updated_at")
        try:
            diagnostic_rows = list(
                self._client.query(
                    f"""
                    WITH latest_run AS (
                  SELECT run_id, status, error_code, started_at, finished_at
                  FROM {self._runs_table}
                  WHERE DATE(started_at) BETWEEN
                    DATE_SUB(CURRENT_DATE(), INTERVAL 2 DAY) AND CURRENT_DATE()
                    AND source = 'published'
                  ORDER BY started_at DESC
                  LIMIT 1
                )
                SELECT
                  latest_run.run_id AS latest_run_id,
                  latest_run.status AS latest_run_status,
                  latest_run.error_code AS latest_run_error_code,
                  latest_run.finished_at AS latest_run_finished_at,
                  COALESCE((
                    SELECT COUNT(DISTINCT issue.source_event_hash)
                    FROM {self._issue_table} issue
                    WHERE issue.last_run_id = @published_run_id
                      AND issue.disposition = 'row_quarantined'
                      AND issue.resolution_status = 'open'
                  ), 0) AS quarantined_event_count,
                  COALESCE((
                    SELECT COUNT(DISTINCT issue.source_event_hash)
                    FROM {self._issue_table} issue
                    WHERE issue.last_run_id = @published_run_id
                      AND issue.issue_code = 'duplicate_delivery_deduplicated'
                  ), 0) AS deduplicated_delivery_count,
                  COALESCE((
                    SELECT SUM(quality.failure_count)
                    FROM {self._quality_table} quality
                    WHERE quality.run_id = @published_run_id
                      AND quality.disposition = 'repaired'
                      AND @published_updated_at IS NOT NULL
                      AND DATE(quality.observed_at) BETWEEN
                        DATE_SUB(DATE(@published_updated_at), INTERVAL 1 DAY)
                        AND DATE_ADD(DATE(@published_updated_at), INTERVAL 1 DAY)
                  ), 0) AS repaired_duplicate_fact_count,
                  COALESCE((
                    SELECT SUM(quality.failure_count)
                    FROM {self._quality_table} quality
                    WHERE quality.run_id = @published_run_id
                      AND quality.disposition = 'axis_unmeasured'
                      AND @published_updated_at IS NOT NULL
                      AND DATE(quality.observed_at) BETWEEN
                        DATE_SUB(DATE(@published_updated_at), INTERVAL 1 DAY)
                        AND DATE_ADD(DATE(@published_updated_at), INTERVAL 1 DAY)
                  ), 0) AS axis_unmeasured_finding_count,
                  (
                    SELECT SUM(quality.failure_count)
                    FROM {self._quality_table} quality
                    WHERE quality.run_id = @published_run_id
                      AND quality.check_name = 'accepted_question_without_business_space'
                      AND DATE(quality.observed_at) BETWEEN
                        DATE_SUB(DATE(@published_updated_at), INTERVAL 1 DAY)
                        AND DATE_ADD(DATE(@published_updated_at), INTERVAL 1 DAY)
                  ) AS unattributed_question_count,
                  COALESCE((
                    SELECT SUM(quality.failure_count)
                    FROM {self._quality_table} quality
                    WHERE quality.run_id = latest_run.run_id
                      AND quality.disposition = 'batch_blocking'
                      AND quality.passed IS NOT TRUE
                      AND DATE(quality.observed_at) BETWEEN
                        DATE_SUB(DATE(latest_run.started_at), INTERVAL 1 DAY)
                        AND DATE_ADD(DATE(latest_run.started_at), INTERVAL 1 DAY)
                  ), 0) AS batch_blocking_failure_count
                FROM (SELECT 1) anchor
                LEFT JOIN latest_run ON TRUE
                """,
                    job_config=self._query_config(
                        parameters=[
                            bigquery.ScalarQueryParameter(
                                "published_run_id",
                                "STRING",
                                published_run_id,
                            ),
                            bigquery.ScalarQueryParameter(
                                "published_updated_at",
                                "TIMESTAMP",
                                published_updated_at,
                            ),
                        ]
                    ),
                    location=self._settings.monitor_bq_location,
                ).result()
            )
        except GoogleAPICallError as error:
            error_code = self._provider_error_code(error)
            logger.warning(
                "Monitor pipeline diagnostics are unavailable; preserving published facts",
                extra={
                    "monitor_metadata_component": "pipeline_diagnostics",
                    "monitor_error_code": error_code,
                    "provider_exception_type": type(error).__name__,
                },
            )
            snapshot.update(
                {
                    "quality_diagnostics_available": False,
                    "quality_diagnostics_error_code": error_code,
                }
            )
            return snapshot

        snapshot.update(
            {
                "quality_diagnostics_available": True,
                "quality_diagnostics_error_code": "",
            }
        )
        if diagnostic_rows:
            snapshot.update(self._values(diagnostic_rows[0]))
        return snapshot

    def data_through(self) -> datetime | None:
        value = self.publication_snapshot().get("data_through")
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return None
