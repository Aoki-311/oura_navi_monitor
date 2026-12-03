from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from google.cloud import bigquery
from google.api_core.exceptions import Forbidden, NotFound

from app.domain.news_activity import ACTIVE_EVENT_NAMES
from app.refresh_policy import REFRESH_POLICY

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
                 WHERE facts.conversation_id IS NOT DISTINCT FROM turns.conversation_id
                   AND facts.question_ts < (
                     SELECT data_through FROM {self._view('pipeline_state')}
                     WHERE source = 'published' AND status = 'succeeded' AND published_run_id = @published_run_id
                   ))""",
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
        return [dict(row.items()) for row in self._client.query_and_wait(
            sql,
            job_config=config,
            location=self._settings.monitor_bq_location,
        )]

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
              JSON_VALUE(TO_JSON_STRING(scope_row), '$.team') AS team,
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
        roster_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        events_source, contract_parameters = self._events_source(
            published_run_id
        )
        # An employee's published area can change. Scoped charts select their
        # employees by the current snapshot rather than historical event areas.
        roster_filter = "AND roster_id IN UNNEST(@roster_ids)" if roster_ids is not None else ""
        roster_parameters = [bigquery.ArrayQueryParameter("roster_ids", "STRING", roster_ids)] if roster_ids is not None else []
        sql = f"""
        SELECT *
        FROM {events_source}
        WHERE question_date BETWEEN @start_date AND @end_date
          AND question_ts >= @start_ts
          AND question_ts < @end_ts
          AND valid_question = TRUE
          AND (@area_key = '' OR area_key = @area_key)
          {roster_filter}
        ORDER BY question_ts
        """
        return self._run(
            sql,
            [
                bigquery.ScalarQueryParameter("start_ts", "TIMESTAMP", window.start_utc),
                bigquery.ScalarQueryParameter("end_ts", "TIMESTAMP", window.end_utc),
                bigquery.ScalarQueryParameter("area_key", "STRING", area_key),
                *roster_parameters,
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

    def activity_history(self, *, window: MetricsTimeWindow, roster_ids: list[str],
                         published_run_id: str, data_through: datetime | None,
                         news_published_run_id: str | None = None) -> list[dict]:
        """Aggregate history through each source's publication, independent of the selected dates."""
        self._required_published_run_id(published_run_id)
        if not roster_ids or data_through is None:
            return []
        news_enabled = self._settings.news_usage_configuration_status == "enabled"
        args = (window, roster_ids, published_run_id, data_through, news_published_run_id)
        if news_enabled:
            try:
                return self._activity_history(*args, with_news=True)
            except (NotFound, Forbidden):
                # An unavailable optional publication cannot prove non-use.
                pass
        return self._activity_history(*args, with_news=False)

    def _activity_history(self, window, roster_ids, run, data_through, news_published_run_id, *, with_news):
        news = ""
        news_roster = ""
        news_join = ""
        news_data_through = "CAST(NULL AS TIMESTAMP)"
        news_coverage = "FALSE"
        news_period_coverage = "FALSE"
        if with_news:
            news = f"""
                UNION ALL
                SELECT roster_id, occurred_at, TRUE, FALSE FROM {self._view('news_usage_published_events')}
                WHERE roster_id IN UNNEST(@people) AND source_service = 'lcs-rag-app'
                  AND (@news_run IS NULL OR publication_run_id = @news_run)
                  AND usage_date_jst BETWEEN DATE(@news_start, 'Asia/Tokyo') AND DATE(publication_data_through, 'Asia/Tokyo')
                  AND occurred_at >= @news_start AND occurred_at < LEAST(publication_data_through, @through)
                  AND source_ts < @through
                  AND (event_name IN UNNEST(@news_actions) OR (event_name = 'summary_view' AND trigger = 'manual'))
            """
            news_roster = f""", news_people AS (
                SELECT r.roster_id, MAX(n.data_through) AS news_through
                FROM {self._view('news_usage_publication_state')} n
                JOIN {self._view('user_scope')} r ON r.snapshot_run_id = n.roster_snapshot_run_id
                WHERE n.source_service = 'lcs-rag-app' AND n.status = 'succeeded'
                  AND (@news_run IS NULL OR n.published_run_id = @news_run)
                  AND NULLIF(n.published_run_id, '') IS NOT NULL AND n.data_through IS NOT NULL
                  AND r.is_active AND r.user_map_scope_enabled AND r.roster_id IN UNNEST(@people)
                GROUP BY r.roster_id HAVING COUNT(*) = 1
            )"""
            news_join = "LEFT JOIN news_people n ON n.roster_id = p.roster_id"
            news_data_through = "MAX(n.news_through)"
            news_coverage = "COALESCE(MAX(n.news_through) >= @history_required_through, FALSE)"
            news_period_coverage = "COALESCE(MAX(n.news_through) >= @period_required_through, FALSE)"
        sql = f"""
            WITH people AS (
                SELECT roster_id FROM {self._view('user_scope')}
                WHERE snapshot_run_id = @published_run_id AND roster_id IN UNNEST(@people)
                GROUP BY roster_id HAVING COUNT(*) = 1
            ){news_roster}, actions AS (
                SELECT roster_id, question_ts AS used_at, TRUE AS counts_day, TRUE AS is_question
                FROM {self._view('monitor_question_read_facts')}
                WHERE question_date BETWEEN @history_start_date AND DATE(@through, 'Asia/Tokyo')
                  AND question_ts >= @history_start AND question_ts < @through AND valid_question
                  AND endpoint_class IN ('ask', 'ask_stream') AND NOT COALESCE(history_identity_pending, FALSE)
                  AND roster_id IN UNNEST(@people)
                QUALIFY ROW_NUMBER() OVER (
                    PARTITION BY COALESCE(space_id, 'unattributed'), user_id, roster_id, conversation_id,
                                 COALESCE(NULLIF(request_id,''), event_id)
                    ORDER BY question_ts, event_id
                ) = 1
                UNION ALL
                SELECT roster_id, action_ts, TRUE, FALSE FROM {self._view('answer_action_events')}
                WHERE action_date BETWEEN @history_start_date AND DATE(@through, 'Asia/Tokyo')
                  AND action_ts >= @history_start AND action_ts < @through AND roster_id IN UNNEST(@people)
                UNION ALL
                SELECT roster_id, last_active_at, FALSE, FALSE FROM {self._view('conversation_events')}
                WHERE updated_date BETWEEN DATE '0001-01-01' AND DATE(@through, 'Asia/Tokyo')
                  AND last_active_at < @through AND roster_id IN UNNEST(@people)
                  AND COALESCE(user_message_count,0) + COALESCE(assistant_message_count,0) > 0
                {news}
            )
            , dated AS (
                SELECT *, used_at >= @start_ts AND used_at < @end_ts AS in_period,
                       DATE(used_at, 'Asia/Tokyo') AS jst_day,
                       EXTRACT(DAYOFWEEK FROM DATE(used_at,'Asia/Tokyo')) BETWEEN 2 AND 6 AS weekday
                FROM actions
            )
            SELECT p.roster_id, MAX(a.used_at) AS last_used_at, COUNT(a.used_at)>0 AS has_history,
                COUNT(DISTINCT IF(a.is_question AND a.in_period AND a.weekday, a.jst_day, NULL)) AS business_question_days,
                COUNTIF(a.is_question AND a.in_period AND a.weekday) AS business_question_count,
                COUNTIF(a.is_question AND a.in_period AND NOT a.weekday) AS weekend_question_count,
                ARRAY_AGG(DISTINCT IF(a.counts_day AND a.in_period AND a.weekday, a.jst_day, NULL) IGNORE NULLS) AS business_usage_dates,
                {news_data_through} AS news_data_through,
                {news_coverage} AS news_covered, {news_period_coverage} AS news_period_covered
            FROM people p LEFT JOIN dated a USING (roster_id) {news_join} GROUP BY p.roster_id
        """
        parameters = [
            bigquery.ScalarQueryParameter("published_run_id", "STRING", run),
            bigquery.ArrayQueryParameter("people", "STRING", sorted(set(roster_ids))),
            bigquery.ScalarQueryParameter("history_start", "TIMESTAMP", datetime.fromisoformat(
                self._settings.monitor_analytics_start_at.replace("Z", "+00:00"))),
            bigquery.ScalarQueryParameter("history_start_date", "DATE", self._history_start_date()),
            bigquery.ScalarQueryParameter("through", "TIMESTAMP", data_through),
            bigquery.ScalarQueryParameter("start_ts", "TIMESTAMP", window.start_utc),
            bigquery.ScalarQueryParameter("end_ts", "TIMESTAMP", window.end_utc),
        ]
        if with_news:
            parameters.extend([
                bigquery.ScalarQueryParameter("news_run", "STRING", news_published_run_id),
                bigquery.ArrayQueryParameter("news_actions", "STRING", sorted(ACTIVE_EVENT_NAMES)),
                bigquery.ScalarQueryParameter("period_required_through", "TIMESTAMP",
                    window.end_utc - timedelta(minutes=REFRESH_POLICY.freshness_stale_after_minutes)),
                bigquery.ScalarQueryParameter("history_required_through", "TIMESTAMP",
                    max(window.end_utc, data_through) - timedelta(minutes=REFRESH_POLICY.freshness_stale_after_minutes)),
            ])
            parameters.append(bigquery.ScalarQueryParameter("news_start", "TIMESTAMP",
                                                           datetime.fromisoformat(self._settings.monitor_news_usage_start_at.replace("Z", "+00:00"))))
        return self._run(sql, parameters)

    def user_metrics(
        self,
        *,
        window: MetricsTimeWindow,
        published_run_id: str | None,
        data_through: datetime | None = None,
    ) -> list[dict[str, Any]]:
        run_id = self._required_published_run_id(published_run_id)
        as_of = min(window.end_utc, data_through or window.end_utc).astimezone(timezone.utc)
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
