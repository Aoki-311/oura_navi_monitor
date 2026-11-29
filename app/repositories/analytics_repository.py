from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from google.cloud import bigquery

from app.settings import Settings
from app.time_window import MetricsTimeWindow
from app.repositories.read_cache import PublishedReadCache


class AnalyticsRepository:
    """Read only the partition-bounded canonical semantic functions."""

    def __init__(self, settings: Settings, *, client: Any | None = None) -> None:
        self._settings = settings
        self._client = client or bigquery.Client(project=settings.monitor_project_id)
        self._dataset = f"{settings.monitor_project_id}.{settings.monitor_bq_dataset}"
        self._reads = PublishedReadCache()

    def published_person_activity(self, family: str) -> tuple[str, dict, set[str]]:
        """Read only counts before the last successful production publication."""
        from google.api_core.exceptions import GoogleAPICallError

        if family == "chat":
            start = self._settings.monitor_analytics_start_at
            scope_condition = ""
            publication = f"""SELECT published_run_id, published_run_id AS roster_run_id, data_through FROM {self._view('pipeline_state')}
                WHERE source = 'published' AND status = 'succeeded' AND data_through IS NOT NULL
                QUALIFY ROW_NUMBER() OVER (ORDER BY updated_at DESC) = 1"""
            facts = f"""SELECT q.roster_id, COALESCE(NULLIF(q.space_id,''),'unattributed') AS space,
                    COUNT(DISTINCT q.event_id) AS events
                FROM {self._view('question_events')} q CROSS JOIN publication p
                WHERE q.question_date BETWEEN DATE(@start, 'Asia/Tokyo') AND CURRENT_DATE('Asia/Tokyo')
                  AND q.question_ts >= @start AND q.question_ts < p.data_through
                  AND q.valid_question AND NOT COALESCE(q.history_identity_pending, FALSE)
                  AND q.endpoint_class IN ('ask','ask_stream')
                GROUP BY q.roster_id, space"""
        elif family == "news":
            if not self._settings.monitor_news_usage_source_service:
                return "", {}, set()
            start = self._settings.monitor_news_usage_start_at
            scope_condition = "AND r.is_active AND r.user_map_scope_enabled"
            publication = f"""SELECT published_run_id, roster_snapshot_run_id AS roster_run_id, data_through FROM {self._view('news_usage_publication_state')}
                WHERE source = 'news_usage' AND status = 'succeeded' AND source_service = 'lcs-rag-app'
                  AND data_through IS NOT NULL
                QUALIFY ROW_NUMBER() OVER (ORDER BY updated_at DESC) = 1"""
            facts = f"""SELECT e.roster_id, 'news' AS space, COUNT(DISTINCT e.event_id) AS events
                FROM {self._view('news_usage_published_events')} e JOIN publication p
                  ON e.publication_run_id = p.published_run_id AND e.publication_data_through = p.data_through
                WHERE e.source_service = 'lcs-rag-app' AND e.occurred_at >= @start AND e.occurred_at < p.data_through
                GROUP BY e.roster_id"""
        else:
            raise ValueError("unsupported publication family")
        if not start:
            return "", {}, set()
        try:
            rows = self._run(f"""WITH publication AS ({publication}), counts AS ({facts}), roster AS (
                    SELECT r.roster_id FROM {self._view('user_scope')} r JOIN publication p ON r.snapshot_run_id = p.roster_run_id
                    WHERE r.roster_id IS NOT NULL {scope_condition} GROUP BY r.roster_id HAVING COUNT(*) = 1)
                SELECT p.data_through, r.roster_id, c.space, c.events FROM publication p LEFT JOIN roster r ON TRUE
                LEFT JOIN counts c ON c.roster_id = r.roster_id""",
                [bigquery.ScalarQueryParameter("start", "TIMESTAMP", start)])
        except GoogleAPICallError:
            return "", {}, set()
        if not rows or not rows[0].get("data_through"):
            return "", {}, set()
        return rows[0]["data_through"].isoformat(), {
            (row["roster_id"], row["space"]): int(row["events"]) for row in rows if row.get("roster_id") and row.get("space")
        }, {row["roster_id"] for row in rows if row.get("roster_id")}

    def _view(self, name: str) -> str:
        return f"`{self._dataset}.{name}`"

    def _events_source(
        self,
        published_run_id: str | None,
    ) -> tuple[str, list[Any]]:
        run_id = self._required_published_run_id(published_run_id)
        return (
            f"""(SELECT facts.*, turns.turn_linked, turns.is_turn_start
                 FROM {self._view('dashboard_events_v2')}(@start_date, @end_date, @published_run_id) facts
                 JOIN {self._view('dashboard_turn_index')}(@history_start_date, @end_date) turns
                   USING (question_event_id, question_ts, question_date, user_id, roster_id, space_id)
                 WHERE facts.conversation_id IS NOT DISTINCT FROM turns.conversation_id)""",
            [
                bigquery.ScalarQueryParameter("history_start_date", "DATE", self._history_start_date()),
                bigquery.ScalarQueryParameter(
                    "published_run_id", "STRING", run_id
                )
            ],
        )

    @staticmethod
    def _required_published_run_id(published_run_id: str | None) -> str:
        run_id = str(published_run_id or "").strip()
        if not run_id:
            raise ValueError("published_run_id is required")
        return run_id

    def _history_start_date(self):
        text = str(self._settings.monitor_analytics_start_at or "").strip()
        if not text:
            raise ValueError("MONITOR_ANALYTICS_START_AT is required for historical user metrics")
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        resolved = parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        return resolved.astimezone(ZoneInfo(self._settings.monitor_timezone)).date()

    def _run(self, sql: str, parameters: list[Any], *, immutable: bool = False) -> list[dict[str, Any]]:
        # Only roster snapshots are immutable. Mutable facts share in-flight
        # work, then are re-read; a pointer change cannot poison retained facts.
        run_id = next((item.value for item in parameters if item.name == "published_run_id"), None)
        key = (sql, json.dumps([item.to_api_repr() for item in parameters], sort_keys=True))
        return self._reads.read(key, lambda: self._query(sql, parameters), retain=immutable and bool(run_id))

    def _query(self, sql: str, parameters: list[Any]) -> list[dict[str, Any]]:
        config = bigquery.QueryJobConfig(
            query_parameters=parameters,
            maximum_bytes_billed=max(1, int(self._settings.monitor_query_maximum_bytes)),
            use_query_cache=True,
        )
        return [dict(row.items()) for row in self._client.query(
            sql,
            job_config=config,
            location=self._settings.monitor_bq_location,
        ).result()]

    @staticmethod
    def _partition_parameters(window: MetricsTimeWindow) -> list[Any]:
        local = ZoneInfo(window.timezone)
        return [
            bigquery.ScalarQueryParameter(
                "start_date", "DATE", window.start_utc.astimezone(local).date()
            ),
            bigquery.ScalarQueryParameter(
                "end_date",
                "DATE",
                (window.end_utc - timedelta(microseconds=1)).astimezone(local).date(),
            ),
        ]

    def published_roster_snapshot(self, *, published_run_id: str) -> list[dict[str, Any]]:
        run_id = str(published_run_id or "").strip()
        if not run_id:
            raise ValueError("published_run_id is required")
        return self._run(
            f"""
            SELECT
              snapshot_run_id, snapshot_created_at,
              roster_id, user_id, name, email, area, area_key, workplace,
              role, department, mr_experience, hire_year, label_ids_json, labels_json,
              is_active, global_scope_enabled, user_map_scope_enabled,
              is_admin, updated_at, roster_isolated_count,
              roster_issue_counts_json, roster_diagnostic_fingerprint,
              JSON_VALUE(TO_JSON_STRING(scope_row), '$.roster_export_scope_json') AS roster_export_scope_json,
              global_label_catalog_status, global_label_catalog_issues_json,
              user_map_label_catalog_status,
              user_map_label_catalog_issues_json
            FROM {self._view('user_scope')} AS scope_row
            WHERE snapshot_run_id = @published_run_id
            ORDER BY roster_id
            """,
            [
                bigquery.ScalarQueryParameter(
                    "published_run_id", "STRING", run_id
                )
            ],
            immutable=True,
        )

    def overview_events(
        self,
        *,
        window: MetricsTimeWindow,
        published_run_id: str | None,
        area_key: str = "",
    ) -> list[dict[str, Any]]:
        events_source, contract_parameters = self._events_source(
            published_run_id
        )
        sql = f"""
        SELECT *
        FROM {events_source}
        WHERE question_date BETWEEN @start_date AND @end_date
          AND question_ts >= @start_ts
          AND question_ts < @end_ts
          AND valid_question = TRUE
          AND (@area_key = '' OR area_key = @area_key)
        ORDER BY question_ts
        """
        return self._run(
            sql,
            [
                bigquery.ScalarQueryParameter("start_ts", "TIMESTAMP", window.start_utc),
                bigquery.ScalarQueryParameter("end_ts", "TIMESTAMP", window.end_utc),
                bigquery.ScalarQueryParameter("area_key", "STRING", area_key),
                *contract_parameters,
                *self._partition_parameters(window),
            ],
        )

    def user_log_events(
        self, *, window: MetricsTimeWindow, roster_ids: list[str],
        published_run_id: str, include_message_ids: bool,
    ) -> list[dict[str, Any]]:
        if not roster_ids:
            return []
        source, parameters = self._events_source(published_run_id)
        message_projection = ""
        message_join = ""
        if include_message_ids:
            # The reporting function deliberately does not return Firestore keys.
            # Recover only uniquely evidenced keys within the same bounded partitions.
            message_projection = ", keys.user_message_id, keys.event_message_id"
            message_join = f"""
              LEFT JOIN (
                SELECT event_id, question_ts, question_date, user_id, roster_id, conversation_id,
                  COALESCE(space_id, 'unattributed') AS space_id,
                  IF(COUNT(DISTINCT NULLIF(user_message_id, '')) = 1,
                     MAX(NULLIF(user_message_id, '')), NULL) AS user_message_id,
                  IF(COUNT(DISTINCT NULLIF(message_id, '')) = 1,
                     MAX(NULLIF(message_id, '')), NULL) AS event_message_id
                FROM {self._view('monitor_question_read_facts')}
                WHERE question_date BETWEEN @start_date AND @end_date
                  AND roster_id IN UNNEST(@roster_ids)
                GROUP BY event_id, question_ts, question_date, user_id, roster_id, conversation_id, space_id
              ) keys
                ON facts.question_event_id = keys.event_id AND facts.question_ts = keys.question_ts
                AND facts.question_date = keys.question_date AND facts.user_id = keys.user_id
                AND facts.roster_id = keys.roster_id AND facts.space_id = keys.space_id
                AND facts.conversation_id IS NOT DISTINCT FROM keys.conversation_id
            """
        return self._run(
            f"""SELECT facts.* {message_projection}
                FROM {source} facts {message_join}
                WHERE facts.question_date BETWEEN @start_date AND @end_date
                  AND facts.question_ts >= @start_ts AND facts.question_ts < @end_ts
                  AND facts.valid_question AND facts.roster_id IN UNNEST(@roster_ids)
                ORDER BY facts.question_ts, facts.roster_id, facts.space_id, facts.question_event_id""",
            [*parameters, *self._partition_parameters(window),
             bigquery.ArrayQueryParameter("roster_ids", "STRING", roster_ids),
             bigquery.ScalarQueryParameter("start_ts", "TIMESTAMP", window.start_utc),
             bigquery.ScalarQueryParameter("end_ts", "TIMESTAMP", window.end_utc)],
        )

    def activity_events(
        self,
        *,
        end: datetime,
        published_run_id: str | None,
        area_key: str = "",
    ) -> list[dict[str, Any]]:
        events_source, contract_parameters = self._events_source(
            published_run_id
        )
        sql = f"""
        SELECT roster_id, question_ts, question_date, area_key, area, role
        FROM {events_source}
        WHERE question_date BETWEEN @start_date AND @end_date
          AND question_ts >= @start_ts
          AND question_ts < @end_ts
          AND valid_question = TRUE
          AND (@area_key = '' OR area_key = @area_key)
        """
        window = MetricsTimeWindow(
            start_utc=end - timedelta(days=14),
            end_utc=end,
            timezone=self._settings.monitor_timezone,
            source="days",
            preset="",
            requested_days=14,
            bucket_minutes=1440,
        )
        return self._run(
            sql,
            [
                bigquery.ScalarQueryParameter("start_ts", "TIMESTAMP", window.start_utc),
                bigquery.ScalarQueryParameter("end_ts", "TIMESTAMP", end),
                bigquery.ScalarQueryParameter("area_key", "STRING", area_key),
                *contract_parameters,
                *self._partition_parameters(window),
            ],
        )

    def user_metrics(
        self,
        *,
        window: MetricsTimeWindow,
        published_run_id: str | None,
    ) -> list[dict[str, Any]]:
        run_id = self._required_published_run_id(published_run_id)
        as_of = window.end_utc.astimezone(timezone.utc)
        parameters = [
            bigquery.ScalarQueryParameter(
                "history_start_date", "DATE", self._history_start_date()
            ),
            bigquery.ScalarQueryParameter("as_of", "TIMESTAMP", as_of),
            bigquery.ScalarQueryParameter(
                "published_run_id", "STRING", run_id
            ),
        ]
        source = (
            f"{self._view('dashboard_user_list_v2')}"
            "(@history_start_date, @as_of, @published_run_id)"
        )
        return self._run(
            f"SELECT * FROM {source} ORDER BY last_active_at DESC",
            parameters,
        )

    def user_detail_events(
        self,
        *,
        roster_id: str,
        window: MetricsTimeWindow,
        published_run_id: str | None,
    ) -> list[dict[str, Any]]:
        events_source, contract_parameters = self._events_source(
            published_run_id
        )
        sql = f"""
        SELECT *
        FROM {events_source}
        WHERE roster_id = @roster_id
          AND question_date BETWEEN @start_date AND @end_date
          AND question_ts >= @start_ts
          AND question_ts < @end_ts
          AND valid_question = TRUE
        ORDER BY question_ts
        """
        return self._run(
            sql,
            [
                bigquery.ScalarQueryParameter("roster_id", "STRING", roster_id),
                bigquery.ScalarQueryParameter("start_ts", "TIMESTAMP", window.start_utc),
                bigquery.ScalarQueryParameter("end_ts", "TIMESTAMP", window.end_utc),
                *contract_parameters,
                *self._partition_parameters(window),
            ],
        )
