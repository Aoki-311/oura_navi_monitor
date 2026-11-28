#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from google.cloud import bigquery
from google.oauth2 import service_account

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.jobs.project_firestore import (
    ATTEMPT_EVIDENCE_SCHEMA,
    CITATION_SCHEMA,
    CONVERSATION_SCHEMA,
    TRUSTED_ROSTER_IDENTITY_SCHEMA,
    USER_SCOPE_SCHEMA,
    struct_array_parameter,
)
from app.jobs.person_replay import ReplayBatch
from app.jobs.rebuild_history import ANSWER_SCHEMA, QUESTION_SCHEMA
from app.jobs.refresh_analytics import render_publish_sql, render_sql
from app.settings import get_settings
from app.domain.analysis_scopes import SCOPE_POLICY_VERSION
from app.refresh_policy import REFRESH_POLICY
from scripts.credential_preflight import approved_credential_path


SQL_FILES = (
    "create_dataset.sql",
    "create_source_tables.sql",
    "create_fact_tables.sql",
    "create_aggregates.sql",
    "create_api_views.sql",
    "merge_firestore_projection.sql",
    "merge_incremental.sql",
    "merge_history.sql",
    "check_data_quality.sql",
)


def _analytics_start(settings, fallback: datetime) -> datetime:
    text = str(settings.monitor_analytics_start_at or "").strip()
    if not text:
        return fallback
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _publish_parameters(settings) -> list[Any]:
    window_start = datetime.now(timezone.utc) - timedelta(hours=1)
    window_end = datetime.now(timezone.utc)
    today = date.today()
    return [
        *ReplayBatch("chat").parameters(),
        bigquery.ScalarQueryParameter("raw_scan_start", "TIMESTAMP", window_start),
        bigquery.ScalarQueryParameter("raw_replay_end", "TIMESTAMP", window_start),
        struct_array_parameter("attempt_evidence", ATTEMPT_EVIDENCE_SCHEMA, []),
        bigquery.ScalarQueryParameter("replay_timezone", "STRING", settings.monitor_timezone),
        bigquery.ScalarQueryParameter("misw_logs_enabled", "BOOL", settings.misw_logs_enabled),
        bigquery.ScalarQueryParameter("run_id", "STRING", "dry-run"),
        bigquery.ScalarQueryParameter("lease_id", "STRING", "dry-run-lease"),
        bigquery.ScalarQueryParameter("expected_watermark", "TIMESTAMP", None),
        bigquery.ScalarQueryParameter(
            "scope_policy_version", "STRING", SCOPE_POLICY_VERSION
        ),
        bigquery.ScalarQueryParameter(
            "global_roster_fingerprint", "STRING", "dry-run-global-roster"
        ),
        bigquery.ScalarQueryParameter(
            "global_content_fingerprint", "STRING", "dry-run-global-content"
        ),
        bigquery.ScalarQueryParameter(
            "user_map_roster_fingerprint", "STRING", "dry-run-user-map-roster"
        ),
        bigquery.ScalarQueryParameter(
            "user_map_content_fingerprint", "STRING", "dry-run-user-map-content"
        ),
        struct_array_parameter("user_scope_rows", USER_SCOPE_SCHEMA, []),
        struct_array_parameter("trusted_roster_identities", TRUSTED_ROSTER_IDENTITY_SCHEMA, []),
        struct_array_parameter("conversation_rows", CONVERSATION_SCHEMA, []),
        struct_array_parameter("citation_rows", CITATION_SCHEMA, []),
        bigquery.ScalarQueryParameter("conversation_partition_start", "DATE", today),
        bigquery.ScalarQueryParameter("conversation_partition_end", "DATE", today),
        bigquery.ScalarQueryParameter("citation_partition_start", "DATE", today),
        bigquery.ScalarQueryParameter("citation_partition_end", "DATE", today),
        bigquery.ScalarQueryParameter("window_start", "TIMESTAMP", window_start),
        bigquery.ScalarQueryParameter("window_end", "TIMESTAMP", window_end),
        bigquery.ScalarQueryParameter(
            "analytics_start",
            "TIMESTAMP",
            _analytics_start(settings, window_start),
        ),
        bigquery.ScalarQueryParameter(
            "event_future_tolerance_minutes",
            "INT64",
            REFRESH_POLICY.event_future_tolerance_minutes,
        ),
    ]


def _parameters(name: str, settings) -> list[Any]:
    today = date.today()
    if name == "merge_firestore_projection.sql":
        return [
            bigquery.ScalarQueryParameter("run_id", "STRING", "dry-run"),
            struct_array_parameter("user_scope_rows", USER_SCOPE_SCHEMA, []),
            struct_array_parameter("conversation_rows", CONVERSATION_SCHEMA, []),
            struct_array_parameter("citation_rows", CITATION_SCHEMA, []),
            bigquery.ScalarQueryParameter(
                "conversation_partition_start", "DATE", today
            ),
            bigquery.ScalarQueryParameter(
                "conversation_partition_end", "DATE", today
            ),
            bigquery.ScalarQueryParameter(
                "citation_partition_start", "DATE", today
            ),
            bigquery.ScalarQueryParameter(
                "citation_partition_end", "DATE", today
            ),
        ]
    if name == "merge_history.sql":
        return [
            bigquery.ScalarQueryParameter(
                "history_partition_date", "DATE", today
            ),
            struct_array_parameter("history_questions", QUESTION_SCHEMA, []),
            struct_array_parameter("history_answers", ANSWER_SCHEMA, []),
            struct_array_parameter(
                "history_conversations", CONVERSATION_SCHEMA, []
            ),
            struct_array_parameter("history_citations", CITATION_SCHEMA, []),
        ]
    return []


def _cutover_sequence(settings) -> tuple[str, list[Any]]:
    names = (
        "create_fact_tables.sql",
        "create_aggregates.sql",
        "create_source_tables.sql",
        "merge_history.sql",
    )
    today = date.today()
    parameters = [
        bigquery.ScalarQueryParameter(
            "history_partition_date", "DATE", today
        ),
        struct_array_parameter("history_questions", QUESTION_SCHEMA, []),
        struct_array_parameter("history_answers", ANSWER_SCHEMA, []),
        struct_array_parameter(
            "history_conversations", CONVERSATION_SCHEMA, []
        ),
        struct_array_parameter("history_citations", CITATION_SCHEMA, []),
    ]
    parameters.extend(_publish_parameters(settings))
    publish_sql = render_publish_sql(settings)
    publish_declarations, publish_body = publish_sql.split(
        "BEGIN TRANSACTION;", maxsplit=1
    )
    sql_parts = [publish_declarations]
    sql_parts.extend(render_sql(name, settings) for name in names)
    sql_parts.append("BEGIN TRANSACTION;" + publish_body)
    sql_parts.append(render_sql("create_api_views.sql", settings))
    return "\n".join(sql_parts), parameters


def _dry_run(client, settings, *, label: str, sql: str, parameters: list[Any]):
    config = bigquery.QueryJobConfig(
        dry_run=True,
        use_query_cache=False,
        query_parameters=parameters,
        maximum_bytes_billed=max(1, int(settings.monitor_query_maximum_bytes)),
    )
    try:
        job = client.query(
            sql,
            job_config=config,
            location=settings.monitor_bq_location,
        )
        return {
            "file": label,
            "status": "passed",
            "bytes": int(job.total_bytes_processed or 0),
        }
    except Exception as exc:
        return {
            "file": label,
            "status": "failed",
            "errorType": type(exc).__name__,
            "message": str(exc)[:1000],
        }


def _statement(sql: str, header: str) -> str:
    """Extract one top-level statement from the rendered writer, failing on drift."""
    pattern = rf"^{re.escape(header)}(?=[ \n(])(.*?);[ \t]*$"
    matches = re.findall(pattern, sql, re.MULTILINE | re.DOTALL)
    if len(matches) != 1:
        raise ValueError(f"expected exactly one writer statement starting with {header}")
    return matches[0].strip()


def _writer_probes(settings, chat_sql, news_sql, parameters):
    # BigQuery stops a multi-statement dry run at control flow. Compile the exact
    # snapshot insert and the source SELECTs on their own against live schemas.
    dataset = f"{settings.monitor_project_id}.{settings.monitor_bq_dataset}"
    insert = f"INSERT INTO `{dataset}.user_scope`"
    roster = insert + " " + _statement(chat_sql, insert)
    identities = _statement(chat_sql, "CREATE TEMP TABLE _run_scope_by_user AS")
    events = _statement(chat_sql, "CREATE TEMP TABLE _run_monitor_source AS")
    news_roster = _statement(news_sql, "CREATE TEMP TABLE _news_usage_roster_snapshot AS")
    for name, sql in (
        ("chat_roster_insert", roster),
        ("chat_event_source", f"WITH _run_scope_by_user AS ({identities}) SELECT * FROM ({events})"),
        ("news_roster_read", news_roster),
    ):
        names = set(re.findall(r"(?<!@)@(\w+)", sql))
        yield name, sql, [parameters[key] for key in sorted(names)]


def writer_dry_runs(client, settings):
    """Check the actual Chat and News writers without submitting any mutations."""
    from app.jobs.news_usage_ingestion import render_news_usage_sql
    chat = _publish_parameters(settings)
    params = {p.name: p for p in chat}
    news = [*ReplayBatch("news").parameters(), *(params[k] for k in (
        "raw_replay_end", "raw_scan_start", "run_id", "lease_id", "expected_watermark",
        "window_start", "window_end", "event_future_tolerance_minutes", "scope_policy_version",
        "global_roster_fingerprint", "global_content_fingerprint", "user_map_roster_fingerprint",
        "user_map_content_fingerprint"))]
    news.extend([
        bigquery.ScalarQueryParameter("source_service", "STRING", settings.monitor_news_usage_source_service),
        bigquery.ScalarQueryParameter("measurement_start", "TIMESTAMP", settings.monitor_news_usage_start_at),
        bigquery.ScalarQueryParameter("roster_snapshot_run_id", "STRING", "dry-run"),
    ])
    from app.repositories.analytics_repository import AnalyticsRepository
    chat_sql = render_publish_sql(settings)
    news_sql = render_news_usage_sql("publish_news_usage.sql", settings)
    parameters = {p.name: p for p in [*chat, *news]}
    # Limit this schema probe to the same small window as the two writer dry runs.
    read_settings = settings.model_copy(update={"monitor_analytics_start_at": params["window_start"].value.isoformat()})
    repository = AnalyticsRepository(read_settings, client=client)
    source, read_parameters = repository._events_source("dry-run")
    day = params["window_end"].value.astimezone(ZoneInfo(settings.monitor_timezone)).date()
    probes = [
        ("chat", chat_sql, chat), ("news", news_sql, news),
        *_writer_probes(settings, chat_sql, news_sql, parameters),
        ("dashboard_turn_read",
         f"SELECT user_id, space_id, latency_verified, turn_linked, is_turn_start FROM {source} "
         "WHERE question_date BETWEEN @start_date AND @end_date LIMIT 1",
         [*read_parameters, bigquery.ScalarQueryParameter("start_date", "DATE", day),
          bigquery.ScalarQueryParameter("end_date", "DATE", day)]),
    ]
    receipts = [_dry_run(client, settings, label=label, sql=sql, parameters=bound)
                for label, sql, bound in probes]
    failures = [item for item in receipts if item["status"] != "passed"]
    if failures:
        raise ValueError("writer SQL preflight failed: " + json.dumps(failures))
    return receipts


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only BigQuery validation for the canonical Monitor SQL"
    )
    parser.add_argument("--file", action="append", choices=SQL_FILES)
    parser.add_argument("--credential-file", required=True)
    args = parser.parse_args()
    credentials = service_account.Credentials.from_service_account_file(
        str(approved_credential_path(args.credential_file))
    )
    settings = get_settings()
    client = bigquery.Client(
        project=settings.monitor_project_id, credentials=credentials
    )
    selected = tuple(args.file or SQL_FILES)
    current_state_results = []
    atomic_publish_added = False
    for name in selected:
        if name in {"merge_incremental.sql", "check_data_quality.sql"}:
            if atomic_publish_added:
                continue
            atomic_publish_added = True
            label = "atomic_publish_contract"
            sql = render_publish_sql(settings)
            parameters = _publish_parameters(settings)
        else:
            label = name
            sql = render_sql(name, settings)
            parameters = _parameters(name, settings)
        current_state_results.append(
            _dry_run(
                client,
                settings,
                label=label,
                sql=sql,
                parameters=parameters,
            )
        )
    if args.file:
        failed = any(item["status"] != "passed" for item in current_state_results)
        print(
            json.dumps(
                {"dryRun": True, "currentStateResults": current_state_results},
                ensure_ascii=False,
            )
        )
        return 1 if failed else 0

    sequence_sql, sequence_parameters = _cutover_sequence(settings)
    sequence_result = _dry_run(
        client,
        settings,
        label="planned_cutover_sequence",
        sql=sequence_sql,
        parameters=sequence_parameters,
    )
    print(
        json.dumps(
            {
                "dryRun": True,
                "plannedSequence": sequence_result,
                "currentStateResults": current_state_results,
            },
            ensure_ascii=False,
        )
    )
    return 0 if sequence_result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
