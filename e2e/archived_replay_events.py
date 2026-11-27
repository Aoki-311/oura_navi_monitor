"""Generate synthetic Cloud Logging inputs using the archived production serializers.

Usage: python -m e2e.archived_replay_events LCS_CHECKOUT OUTPUT_JSON
Only reads the published Git objects. No workload or Google client is started.
"""
import argparse
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from types import ModuleType
from unittest.mock import patch
from uuid import NAMESPACE_DNS, uuid5

RELEASE = "e4e74d48c40638eba8d4216af082acea0adb05df"
REVISION = "lcs-rag-app-00280-tey"
RESOURCE = {"type": "cloud_run_revision", "labels": {
    "service_name": "lcs-rag-app", "project_id": "lcs-developer-483404",
    "revision_name": REVISION, "location": "us-central1",
}}


def load_release_module(repo, name, file):
    source = subprocess.check_output(["git", "-C", str(repo), "show", f"{RELEASE}:{file}"])
    module = ModuleType(name)
    sys.modules[name] = module
    exec(compile(source, file, "exec"), module.__dict__)
    return module


def emit_inputs(repo):
    load_release_module(repo, "lcs_core.governance.structured_log", "backend/src/lcs_core/governance/structured_log.py")
    chat = load_release_module(repo, "archived_chat", "backend/src/lcs_core/governance/monitor_telemetry.py")
    news = load_release_module(repo, "archived_news", "backend/deploy/news_usage.py")
    records = []

    def capture(stamp, callback, **kwargs):
        stream = StringIO()
        with redirect_stdout(stream):
            callback(**kwargs)
        body = json.loads(stream.getvalue())
        records.append({"timestamp": stamp, "insertId": f"local-{len(records)}",
                        "resource": RESOURCE, "jsonPayload": body})

    with patch.dict("os.environ", {"K_SERVICE": "lcs-rag-app", "K_REVISION": REVISION,
                                   "GOOGLE_CLOUD_PROJECT": "lcs-developer-483404", "APP_GIT_SHA": RELEASE}):
        # Old records on both sides of the certified release interval. No BU is invented.
        for i, (stamp, turn) in enumerate((("2026-11-15T00:00:00Z", "outside"),
                                           ("2026-11-18T00:00:00Z", ""),
                                           ("2026-11-18T00:02:00Z", "t1"),
                                           ("2026-11-18T00:04:00Z", "t2"))):
            key = f"r{i}"
            capture(stamp, chat.emit_monitor_event, event_family="question_received", event_id=f"question:{key}",
                    user_id="subject-synthetic", request_id=key, trace_id=f"trace-{i}", conversation_id="annual",
                    turn_id=turn, message_id=f"a{i}", mode="internal", device_class="desktop",
                    endpoint_class="ask_stream", event_ts=stamp, payload={"valid_question": True, "attachment_count": 0})
        for i in range(2):
            at = datetime(2026, 11, 18, 0, 10 + i, tzinfo=timezone.utc)
            payload, issues = news.parse_usage_event({
                "schema_version": "news_usage_v1", "usage_event_id": str(uuid5(NAMESPACE_DNS, f"local-news-{i}")),
                "page_view_id": str(uuid5(NAMESPACE_DNS, "local-news-page")), "event_name": "detail_view",
                "channel": "news", "surface": "list", "occurred_at": at.isoformat(), "content_event_id": f"article-{i}",
                "content_event_version": "v1", "content_source_id": "jds", "content_domain_key": "diabetes",
                "content_geography_scope": "domestic", "source_catalog_version": "local-1",
            }, now=at)
            capture(at.isoformat(), news.emit_news_usage_event, payload=payload, user_id="subject-synthetic",
                    received_at=at, metadata_issues=issues, verified_email="local-01@example.invalid")
        for i, question in enumerate(records[:4]):
            q = question["jsonPayload"]
            fields = {} if i == 0 else {
                "terminal": "final", "runtime_status": "completed", "total_latency_ms": 1000 * i,
                "demand_total": 1, "delivered_demand_count": int(i != 1), "partial_demand_count": int(i == 1),
                "omitted_demand_count": 0, "system_fault_count": 0,
            }
            capture(q["event_ts"], chat.emit_monitor_event, event_family="answer_completed",
                    event_id=f"answer:{q['request_id']}", user_id=q["user_id"], request_id=q["request_id"],
                    trace_id=q["trace_id"], conversation_id=q["conversation_id"], turn_id=q["turn_id"],
                    message_id=q["message_id"], mode=q["mode"], device_class=q["device_class"],
                    endpoint_class=q["endpoint_class"], event_ts=q["event_ts"], payload=fields)
    # Arrival on a later Japanese calendar day must not move either activity
    # out of the employee's selected Nov 18 reporting date.
    for delayed in (records[3], records[5], records[9]):
        delayed["timestamp"] = "2026-11-20T02:00:00+00:00"
    assert all("space_id" not in r["jsonPayload"] for r in records)
    return records


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(emit_inputs(args.repo), ensure_ascii=False, indent=2) + "\n")
