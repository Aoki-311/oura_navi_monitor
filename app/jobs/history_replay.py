"""Dedicated, low-priority worker for retained, identity-scoped Chat and News history."""
from __future__ import annotations

import argparse
import json
import logging
import os
from datetime import datetime, timezone
from uuid import uuid4

from google.cloud import firestore

from app.jobs.news_usage_ingestion import NewsUsageLeaseUnavailableError, NewsUsageRefreshJob
from app.jobs.person_replay import PersonReplay, instant
from app.jobs.project_firestore import FirestoreProjector
from app.jobs.refresh_analytics import AnalyticsRefreshJob, LeaseUnavailableError
from app.repositories.user_directory import UserDirectoryRepository
from app.settings import get_settings

LOG = logging.getLogger(__name__)


def run_replay_slice(replay, source, start, through, publish, *, identity_rows=None,
                     skip_roster_ids=(), news_disabled=False):
    """Prepare one person's slice outside the writer lease; acknowledge a committed receipt only."""
    if source not in ("chat", "news") or through is None or through <= start:
        return {"status": "awaiting_publication", "personReplayAcknowledged": 0}
    batch = replay.prepare(source, start, through, identity_rows, limit=1,
                           skip_roster_ids=skip_roster_ids, paged=True)
    if not batch.targets:
        return {"status": "idle", "personReplayAcknowledged": 0}
    target = batch.targets[0]
    rid = target.key["roster_id"]
    result = {"rosterId": rid, "personReplayAcknowledged": 0}
    if not batch.current(replay.directory):
        return {**result, "status": "selection_changed"}
    def defer(reason):
        # Scheduling metadata only. A later retry can safely see any facts a
        # previous execution committed without returning its individual receipt.
        target.retry = True
        target.issues.append(reason)
        batch.finish(replay.directory, [{"roster_id": rid}], "deferred_" + uuid4().hex)

    try:
        publication = publish(batch)
    except (LeaseUnavailableError, NewsUsageLeaseUnavailableError):
        return {**result, "status": "skipped_locked"}
    except Exception as exc:
        # Deprioritize this person without recording a successful range or
        # advancing a page. Other identities must get a turn after an individual
        # request exceeds BQ limits. An uncertain commit may be safely retried.
        defer("publication_retry")
        LOG.exception("history publication deferred: %s", type(exc).__name__)
        return {**result, "status": "retry_pending"}
    result.update(status=publication["status"], runId=publication.get("runId"))
    if result["status"] != "succeeded":
        return result
    receipts = publication.get("personReplayReceipts") or []
    if not result["runId"] or len(receipts) != 1 or receipts[0].get("roster_id") != rid:
        # A transport loss may confirm the global commit without recovering the
        # per-person receipt. No person checkpoint is safe to acknowledge yet.
        defer("awaiting_person_receipt")
        return {**result, "status": "awaiting_person_receipt"}
    result["personReplayAcknowledged"] = batch.finish(
        replay.directory, receipts, result["runId"], news_disabled=news_disabled)
    return result


def run_configured_replay(settings):
    client = firestore.Client(project=settings.monitor_project_id, database=settings.monitor_firestore_database)
    directory = UserDirectoryRepository(settings, client=client)
    replay = PersonReplay(settings, directory, client, track_dispatch=True)
    result = {}
    execution = (os.getenv("CLOUD_RUN_EXECUTION") or "history") + "-" + uuid4().hex
    news_enabled = settings.news_usage_configuration_status != "disabled"
    try:
        projector = FirestoreProjector(settings, firestore_client=client, directory=directory)
        chat = AnalyticsRefreshJob(settings, projector=projector, execution_id=execution, trigger_source="person_replay")
        result["chat"] = run_replay_slice(
            replay, "chat", instant(settings.monitor_analytics_start_at), chat._read_watermark(),
            lambda batch: chat.run(prepared_batch=batch, replay_directory=directory),
            identity_rows=projector.user_scope_rows().identity_rows, news_disabled=not news_enabled,
        )
    except Exception:
        LOG.exception("Chat replay initialization failed")
        result["chat"] = {"status": "worker_error"}
    if news_enabled:
        try:
            news = NewsUsageRefreshJob(settings, execution_id=execution, trigger_source="person_replay")
            result["news"] = run_replay_slice(
                replay, "news", instant(settings.monitor_news_usage_start_at), news._read_watermark(),
                lambda batch: news.run(prepared_batch=batch, replay_directory=directory))
            if result["news"]["status"] == "idle" and result["chat"].get("status") == "succeeded":
                # News is pinned to the last published roster snapshot. Rebind at
                # its previously committed time when Chat produced a new snapshot.
                result["newsRosterSync"] = news.run()
        except (LeaseUnavailableError, NewsUsageLeaseUnavailableError):
            result["news"] = {"status": "skipped_locked"}
        except Exception:
            LOG.exception("News replay initialization failed")
            result["news"] = {"status": "worker_error"}
    return result


def probe_history_sources(settings):
    """Read the same identity and publication inputs as the worker without selecting or acknowledging work."""
    from app.domain.analysis_scopes import SCOPE_POLICY_VERSION

    client = firestore.Client(project=settings.monitor_project_id, database=settings.monitor_firestore_database)
    directory = UserDirectoryRepository(settings, client=client)
    projector = FirestoreProjector(settings, firestore_client=client, directory=directory)
    if not projector.user_scope_rows().identity_rows:
        raise ValueError("no verified production roster identities available to replay")
    if settings.news_usage_configuration_status != "enabled":
        raise ValueError("production News replay is not configured")
    chat = AnalyticsRefreshJob(settings, projector=projector, trigger_source="person_replay")
    news = NewsUsageRefreshJob(settings, trigger_source="person_replay")
    watermarks = {"chat": chat._read_watermark(), "news": news._read_watermark()}
    if any(value is None for value in watermarks.values()):
        raise ValueError("Chat and News must each have a successful hourly publication")
    if news._read_roster_pointer()["scope_policy_version"] != SCOPE_POLICY_VERSION:
        raise ValueError("roster snapshot must be published by the released hourly scope policy")
    for source in watermarks:
        directory.pending_replay_requests(source)
        directory.replay_dispatches(source)
    return {"mode": "probe", "publishedThrough": {key: value.isoformat() for key, value in watermarks.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="publish one bounded slice per source")
    mode.add_argument("--probe", action="store_true", help="read worker sources and published boundaries without writes")
    args = parser.parse_args()
    if args.probe:
        print(json.dumps(probe_history_sources(get_settings())))
        return 0
    if not args.apply:
        print(json.dumps({"mode": "plan", "sources": ["chat", "news"], "maxPeoplePerSource": 1}))
        return 0
    result = run_configured_replay(get_settings())
    print(json.dumps({"monitor_history_worker": True, "at": datetime.now(timezone.utc).isoformat(),
                      "sources": result}, default=str), flush=True)
    return int(any(item.get("status") == "worker_error" for item in result.values()))


if __name__ == "__main__":
    raise SystemExit(main())
