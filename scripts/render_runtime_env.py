#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path


_UTC_SECOND_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
# BigQuery bills every statement in the hourly publication against one script cap.
REFRESH_QUERY_MAXIMUM_BYTES = 1536 * 1024**2
NEWS_USAGE_ENV_KEYS = (
    "MONITOR_NEWS_USAGE_SOURCE_SERVICE",
    "MONITOR_NEWS_USAGE_START_AT",
)


def news_usage_environment(source: Path | None = None) -> dict[str, str]:
    """Read the news release expectation from the existing flat env owner.

    Cloud SDK build images run this module without application dependencies.
    The deployment file uses JSON-quoted string scalars for environment values.
    """
    source = source or Path(__file__).resolve().parents[1] / "deploy/cloudrun.env.yaml"
    text = source.read_text(encoding="utf-8")
    values: dict[str, str] = {}
    for key in NEWS_USAGE_ENV_KEYS:
        matches = re.findall(rf"^{key}:[ \t]*(.*)$", text, re.MULTILINE)
        if len(matches) > 1:
            raise ValueError(f"{key} must have one source owner")
        value = json.loads(matches[0]) if matches else ""
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string")
        values[key] = value
    if not any(values.values()):
        return {}
    if not all(values.values()):
        raise ValueError("news release requires both source service and measurement start")
    return values


def verify_chat_source_environment(entries, source: Path | None = None, *, rendered_project: str | None = None) -> None:
    """Compare both deployed runtimes to the same source-owner configuration."""
    source = source or Path(__file__).resolve().parents[1] / "deploy/cloudrun.env.yaml"
    text = source.read_text(encoding="utf-8")
    # Omitted settings use these application defaults in both Web and Job.
    defaults = {"MONITOR_SOURCE_SERVICE": "lcs-rag-app", "MONITOR_PROJECT_ID": "lcs-developer-483404",
                "MONITOR_FIRESTORE_DATABASE": "lcs-user-data", "MONITOR_FIRESTORE_CHAT_COLLECTION": "chat_users",
                "MONITOR_FIRESTORE_USER_COLLECTION": "monitor_users", "MONITOR_MISW_CHAT_COLLECTION": "",
                "MONITOR_MISW_SOURCE_EVIDENCE": ""}
    for key, default in defaults.items():
        matches = re.findall(rf"^{key}:[ \t]*(.*)$", text, re.MULTILINE)
        expected = json.loads(matches[0]) if len(matches) == 1 else default
        # The refresh renderer explicitly replaces the template project with
        # the release inventory's project. Compare to its rendered value.
        if key == "MONITOR_PROJECT_ID" and rendered_project:
            expected = rendered_project
        actual = [item for item in entries if isinstance(item, dict) and item.get("name") == key]
        if (len(matches) > 1 or len(actual) > 1 or
                (actual[0].get("value") if actual else default) != expected):
            raise ValueError(f"runtime {key} differs from the production source configuration")


def render_refresh_env(
    *,
    source: Path,
    output: Path,
    analytics_start_at: str,
    project_id: str,
    dataset_id: str,
    location: str,
    source_service: str,
) -> None:
    start = str(analytics_start_at or "").strip()
    if not _UTC_SECOND_RE.fullmatch(start):
        raise ValueError("exact UTC analytics start is required")
    text = source.read_text(encoding="utf-8").rstrip() + "\n"
    # Older templates can omit the query cap and rely on the application default.
    budget_key = "MONITOR_QUERY_MAXIMUM_BYTES"
    if not re.search(rf"^{budget_key}:", text, re.MULTILINE):
        text += f"{budget_key}:\n"
    replacements = {
        "MONITOR_PROJECT_ID": str(project_id or "").strip(),
        "MONITOR_BQ_DATASET": str(dataset_id or "").strip(),
        "MONITOR_BQ_LOCATION": str(location or "").strip(),
        "MONITOR_SOURCE_SERVICE": str(source_service or "").strip(),
        "MONITOR_ANALYTICS_START_AT": start,
        budget_key: str(REFRESH_QUERY_MAXIMUM_BYTES),
    }
    if any(not value for value in replacements.values()):
        raise ValueError("refresh runtime identity values cannot be empty")
    rendered = text
    for key, value in replacements.items():
        owner = f"{key}:"
        if rendered.count(owner) != 1:
            raise ValueError(f"{key} must have one source owner")
        rendered = re.sub(
            rf"^{re.escape(key)}:.*$",
            f"{key}: {json.dumps(value)}",
            rendered,
            count=1,
            flags=re.MULTILINE,
        )
    output.write_text(rendered, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Render the refresh job environment")
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--analytics-start-at", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--location", required=True)
    parser.add_argument("--source-service", required=True)
    args = parser.parse_args()
    render_refresh_env(
        source=args.source,
        output=args.output,
        analytics_start_at=args.analytics_start_at,
        project_id=args.project,
        dataset_id=args.dataset,
        location=args.location,
        source_service=args.source_service,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
