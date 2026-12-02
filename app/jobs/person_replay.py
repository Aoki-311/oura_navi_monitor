"""Identity-scoped history work co-published under the existing source's writer lease."""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from google.api_core.exceptions import GoogleAPICallError, RetryError

from app.domain.identity_reconciliation import email_attribution_since
from app.domain.legacy_lcs import TURN_ATTRIBUTION_POLICY_VERSION
from app.domain.production_chat import production_roots, source_profile
from app.domain.roster_records import normalize_roster_email, read_canonical_roster_collection
from app.refresh_policy import REFRESH_POLICY
from app.jobs.project_firestore import struct_array_parameter

LOG = logging.getLogger(__name__)
TARGET_SCHEMA = [("roster_id", "STRING"), ("user_id", "STRING"), ("email_hash", "STRING"),
                 ("email_since", "TIMESTAMP"), ("in_news_scope", "BOOL"), ("start_at", "TIMESTAMP"), ("end_at", "TIMESTAMP"),
                 ("occurred_start", "TIMESTAMP"), ("occurred_end", "TIMESTAMP"),
                 ("delivery_start", "TIMESTAMP"), ("delivery_end", "TIMESTAMP"), ("final_counts", "BOOL")]


ALIAS_SCHEMA = [("roster_id", "STRING"), ("user_id", "STRING"), ("email_hash", "STRING"),
                ("valid_from", "TIMESTAMP"), ("valid_until", "TIMESTAMP")]


def instant(value):
    if value is None:
        return None
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


def replay_results(user):
    value = user.get("identity_replay_result")
    return value if isinstance(value, dict) else {}


def valid_checkpoint(prior, start):
    if not isinstance(prior, dict):
        return False
    through, deadline = instant(prior.get("through")), instant(prior.get("targetEnd"))
    if through and through > datetime.now(timezone.utc) + timedelta(days=1):
        return False
    if prior.get("through") is not None and (not through or through < start or (deadline and through > max(deadline, start))):
        return False
    if prior.get("state") in ("completed", "partial") and (not through or (deadline and through < deadline)):
        return False
    horizon, delivered = instant(prior.get("deliveryHorizon")), instant(prior.get("deliveryThrough"))
    if (prior.get("deliveryHorizon") is not None and (not horizon or horizon > datetime.now(timezone.utc) + timedelta(days=1))
            or prior.get("deliveryThrough") is not None and (not delivered or not horizon or delivered > horizon
                or delivered < start - timedelta(minutes=REFRESH_POLICY.event_future_tolerance_minutes))):
        return False
    cursors = prior.get("pageAfter", {})
    if not isinstance(cursors, dict) or any(
            space not in {"lcs", "misw"} or (cursor is not None and (
                not isinstance(cursor, str) or "/" in cursor or cursor in (".", "..")
                or len(cursor.encode()) > 1500)) for space, cursor in cursors.items()):
        return False
    if cursors and not instant(prior.get("pageEnd")):
        return False
    fields = prior.get("rawFieldCoverage", {})
    if not isinstance(fields, dict) or any(type(value) is not int or value < 0 for value in fields.values()):
        return False
    for key in ("rawCount", "fallbackCount", "quarantinedCount", "retrySeconds", "retainedMicros", "requestedMicros", "pageFallback"):
        if key in prior and (type(prior[key]) is not int or prior[key] < 0):
            return False
    for key in ("reasons", "unavailableFields", "verifiedSpaces"):
        if key in prior and (not isinstance(prior[key], list) or any(not isinstance(v, str) for v in prior[key])):
            return False
    return all(not prior.get(key) or instant(prior[key]) for key in ("from", "targetEnd", "oldestAvailable", "lastChecked"))


def generation_for(user):
    requested = instant(user.get("identity_replay_pending"))
    if not requested:
        # Pre-queue roster entries are visited once. Stable dates avoid endless
        # re-queuing when an administrator edits unrelated labels.
        generations = [instant(entry.get("generation")) for entry in replay_results(user).values()
                       if isinstance(entry, dict)]
        requested = max((value for value in generations if value), default=None)
    if not requested:
        requested = instant(user.get("identity_bound_at")) or instant(user.get("created_at")) or instant(user.get("updated_at"))
    return requested.isoformat() if requested else None


@dataclass
class ReplayTarget:
    key: dict
    generation: str
    deadline: datetime
    first: datetime
    previous: dict
    issues: list[str] = field(default_factory=list)
    aliases: list[dict] = field(default_factory=list)
    retry: bool = False
    restart_interval: bool = False
    expected_through: str | None = None
    expected_run_id: str | None = None
    source_profile: str = ""
    request_id: str | None = None
    request_revision: int = 0
    delivery_horizon: datetime | None = None
    page_after: dict = field(default_factory=dict)
    paged: bool = False
    verified_spaces: set = field(default_factory=set)


@dataclass
class ReplayBatch:
    source: str
    targets: list[ReplayTarget] = field(default_factory=list)
    facts: dict[str, list] = field(default_factory=lambda: {key: [] for key in
                                                           ("questions", "answers", "conversations", "citations")})

    def current(self, directory):
        for target in self.targets:
            user = directory.get_user(target.key["roster_id"]) or {}
            if (user.get("is_deleted") or user.get("identity_review") or generation_for(user) != target.generation
                    or (user.get("user_id") or "") != target.key["user_id"]):
                return False
            if target.request_id:
                if not directory.replay_request_current(target.request_id, target.request_revision):
                    return False
            else:
                raw_prior = replay_results(user).get(self.source)
                prior = raw_prior if isinstance(raw_prior, dict) else {}
                through = prior.get("through") if prior.get("generation") == target.generation else None
                current_run = prior.get("runId") if prior.get("generation") == target.generation else None
                if through != target.expected_through or (target.paged and current_run != target.expected_run_id):
                    return False
        return True

    def raw_scan_start(self, window_start):
        return min([window_start] + [item.key.get("delivery_start", item.key["start_at"]) for item in self.targets])

    def raw_replay_end(self, window_start):
        return max((item.key.get("delivery_end", item.key["end_at"]) for item in self.targets), default=window_start)

    def parameters(self):
        from google.cloud import bigquery

        rows = []
        for item in self.targets:
            key = item.key
            final = (item.delivery_horizon is not None and key["end_at"] >= item.deadline
                     and key["delivery_end"] >= item.delivery_horizon and not item.retry
                     and not any(cursor is not None for cursor in item.page_after.values()))
            rows.append(dict(key, final_counts=final))
        final_rows = [row for row in rows if row["final_counts"]]
        empty = datetime(1970, 1, 1, tzinfo=timezone.utc)
        parameters = [struct_array_parameter("replay_targets", TARGET_SCHEMA, rows),
                      bigquery.ScalarQueryParameter("replay_count_start", "TIMESTAMP",
                          min((row["occurred_start"] for row in final_rows), default=empty)),
                      bigquery.ScalarQueryParameter("replay_count_end", "TIMESTAMP",
                          max((row["occurred_end"] for row in final_rows), default=empty))]
        if self.source == "news":
            parameters.append(struct_array_parameter("replay_email_aliases", ALIAS_SCHEMA,
                              [alias for item in self.targets for alias in item.aliases]))
        if self.source == "chat":
            from app.jobs.rebuild_history import QUESTION_SCHEMA, ANSWER_SCHEMA
            parameters.extend(struct_array_parameter("replay_" + key, schema, self.facts[key])
                              for key, schema in (("questions", QUESTION_SCHEMA), ("answers", ANSWER_SCHEMA)))
        return parameters

    def finish(self, directory, rows, run_id, *, news_disabled=False):
        """Only the successful committing publisher can advance a person's cursor."""
        by_id = {row["roster_id"]: row for row in rows}
        saved = 0
        for target in self.targets:
            key = target.key
            row = by_id.get(key["roster_id"])
            if row is None:
                continue
            prior = target.previous
            start, end = key["start_at"], key["end_at"]
            reasons = set(prior.get("reasons") or []) | set(target.issues)
            oldest = instant(row.get("oldest_partition"))
            if not oldest or oldest.date() > start.date():
                reasons.add("source_retention_unconfirmed" if not oldest else "source_partitions_start_later")
            blocked = int(row.get("quarantined_count") or 0)
            if blocked:
                reasons.add("unattributable_or_conflicting_evidence")
            requested = max(0, round((end - start).total_seconds() * 1_000_000))
            retained = min(requested, int(row.get("retained_micros") or 0))
            covered = int(prior.get("retainedMicros") or 0) + retained
            interval = int(prior.get("requestedMicros") or 0) + requested
            if retained < requested:
                reasons.add("raw_partition_coverage_incomplete")
            fallback = int(row.get("fallback_count") or 0) + int(prior.get("pageFallback", 0))
            unavailable = set(prior.get("unavailableFields") or [])
            missing_telemetry = {"classification_or_products_without_evidence", "latency_or_result_without_telemetry"}
            fallback_total = int(prior.get("fallbackCount") or 0) + fallback
            if row.get("confirmed_fallback") is not None:
                fallback_total = int(row["confirmed_fallback"])
                unavailable.difference_update(missing_telemetry)
            if fallback_total:
                unavailable.update(missing_telemetry)
            final = end >= target.deadline
            if target.delivery_horizon is not None:
                final = final and key["delivery_end"] >= target.delivery_horizon
                delivery_length = round((key["delivery_end"] - key["delivery_start"]).total_seconds() * 1_000_000)
                if int(row.get("delivery_retained_micros") or 0) < delivery_length:
                    reasons.add("delivery_partition_coverage_incomplete")
            if reasons and self.source == "news":
                unavailable.add("news_actions_without_raw_event")
            previous_first = instant(prior.get("oldestAvailable"))
            observed = instant(row.get("first_observed"))
            dates = [value.isoformat() for value in (previous_first, observed) if value]
            receipt = {
                "state": ("partial" if reasons or unavailable else "completed") if final else "pending",
                "source": self.source, "generation": target.generation, "targetEnd": target.deadline.isoformat(), "from": target.first.isoformat(),
                "through": end.isoformat(), "runId": run_id, "lastChecked": datetime.now(timezone.utc).isoformat(),
                "rawCount": int(prior.get("rawCount") or 0) + int(row.get("raw_count") or 0),
                "fallbackCount": fallback_total,
                "quarantinedCount": int(prior.get("quarantinedCount") or 0) + blocked,
                "oldestAvailable": min(dates) if dates else None, "oldestPartition": oldest.isoformat() if oldest else None,
                "partitionExpirationDays": row.get("expiration_days"), "unavailableFields": sorted(unavailable),
                "retainedMicros": covered, "requestedMicros": interval,
                "rawPartitionCoverage": (covered / interval) if interval else None,
                "reason": ", ".join(sorted(reasons)), "reasons": sorted(reasons),
            }
            if row.get("confirmed_canonical") is not None:
                receipt["canonicalCount"] = int(row["confirmed_canonical"])
            if target.delivery_horizon is not None:
                receipt.update(deliveryThrough=key["delivery_end"].isoformat(), deliveryHorizon=target.delivery_horizon.isoformat())
            if self.source == "chat":
                fields = prior.get("rawFieldCoverage") or {}
                receipt["rawFieldCoverage"] = {key: int(fields.get(key) or 0) + int(row.get(key) or 0)
                    for key in ("raw_turns", "raw_modes", "raw_answers", "raw_durations", "raw_terminals")}
                covered = set(prior.get("verifiedSpaces", target.verified_spaces)) & target.verified_spaces
                receipt.update(sourceProfile=target.source_profile, verifiedSpaces=sorted(covered))
            more_documents = target.paged and any(cursor is not None for cursor in target.page_after.values())
            if more_documents:
                # Raw coverage is for the entire time slice. Count it only after
                # all conversation pages commit; each page contributes its own fallbacks.
                receipt = {**prior, "from": target.first.isoformat(), "targetEnd": target.deadline.isoformat(),
                           "state": "pending", "generation": target.generation, "sourceProfile": target.source_profile,
                           "runId": run_id, "lastChecked": receipt["lastChecked"], "through": prior.get("through"),
                           "pageAfter": target.page_after, "pageEnd": end.isoformat(), "pageFallback": fallback,
                           "reasons": sorted(reasons), "verifiedSpaces": receipt.get("verifiedSpaces", [])}
            if row.get("snapshot_ready") is False:
                target.retry = True
                target.issues.append("awaiting_published_roster")
            if target.retry:
                # Retain the last durable cursor and cumulative counters. The raw
                # MERGE may safely run again when Firestore becomes readable.
                attempted_span = max(end - start, key.get("delivery_end", end) - key.get("delivery_start", start))
                receipt = {**prior, "generation": target.generation, "state": "pending", "targetEnd": target.deadline.isoformat(),
                           "through": prior.get("through"), "sourceProfile": target.source_profile, "from": target.first.isoformat(),
                           "reason": ", ".join(target.issues), "lastChecked": receipt["lastChecked"],
                           "runId": run_id, "retrySeconds": max(60, int(attempted_span.total_seconds()) // 2)}
                if target.restart_interval:
                    # A previously committed page can be reread with a smaller time
                    # window. Raw/fallback event IDs deduplicate in SQL; discard
                    # only unfinished-interval counters and document cursors.
                    for field_name in ("pageAfter", "pageEnd", "pageFallback"):
                        receipt.pop(field_name, None)
            if target.delivery_horizon is not None:
                receipt["deliveryHorizon"] = target.delivery_horizon.isoformat()
            if row.get("outside_scope") is True:
                receipt = {"state": "outside_scope", "generation": target.generation, "through": None,
                           "reason": "outside_published_news_scope", "rawCount": 0, "fallbackCount": 0, "runId": run_id}
            if self.source == "chat":
                receipt["turnAttributionPolicy"] = TURN_ATTRIBUTION_POLICY_VERSION
            try:
                if target.request_id:
                    stored = directory.acknowledge_requested_replay(target, self.source, receipt)
                else:
                    stored = directory.acknowledge_replay(key["roster_id"], self.source, target.generation,
                                                           target.expected_through, receipt,
                                                           **({"expected_run_id": target.expected_run_id} if target.paged else {}))
                saved += bool(stored)
                if stored and news_disabled and not target.request_id:
                    directory.acknowledge_replay(key["roster_id"], "news", target.generation, None,
                        {"state": "disabled", "generation": target.generation, "through": None,
                         "reason": "news_measurement_disabled", "rawCount": 0, "fallbackCount": 0})
            except Exception:
                # Facts are already committed. Keep the old cursor for another idempotent merge.
                LOG.exception("person replay acknowledgement deferred for source %s", self.source)
        return saved


class PersonReplay:
    def __init__(self, settings, directory, firestore_client, *, track_dispatch=False):
        self.settings = settings
        self.directory = directory
        self.firestore = firestore_client
        self.track_dispatch = track_dispatch

    def prepare(self, source, start, window_end, identity_rows=None, *, limit=4, skip_roster_ids=(), paged=False):
        from app.jobs.backfill_roster_history import ConversationPage, compile_selected

        result = ReplayBatch(source)
        if source == "chat":
            from app.domain.production_chat import confirmed_source_settings
            settings = confirmed_source_settings(self.settings, self.firestore)
            roots = production_roots(settings)
            profile = source_profile(roots)
        else:
            settings, roots, profile = self.settings, {}, ""
        records = read_canonical_roster_collection(self.directory.list_users(include_inactive=True))
        trusted = None if identity_rows is None else {(row["roster_id"], row["user_id"]) for row in identity_rows}
        by_id = {record.value["roster_id"]: record for record in records}
        work = [(record, None) for record in records]
        # Automatic identity catch-up and explicit ranges have independent cursors.
        # Local providers predating the admin queue can still run automatic replay.
        for manual in (self.directory.pending_replay_requests(source)
                       if hasattr(self.directory, "pending_replay_requests") else []):
            if (not isinstance(manual, dict) or not all(isinstance(manual.get(key), str) and manual[key]
                    for key in ("rosterId", "requestId", "generation")) or type(manual.get("revision")) is not int
                    or not instant(manual.get("startAt")) or not instant(manual.get("endAt"))
                    or not instant(manual.get("createdAt")) or instant(manual["endAt"]) <= instant(manual["startAt"])):
                LOG.warning("ignoring malformed %s replay request", source)
                continue
            record = by_id.get(manual["rosterId"])
            if (not record or not record.identity_eligible or record.value.get("identity_review")
                    or generation_for(record.value) != manual["generation"]):
                stale = ReplayTarget({"roster_id": manual["rosterId"]}, manual["generation"], window_end,
                                     start, {}, request_id=manual["requestId"], request_revision=manual["revision"])
                self.directory.acknowledge_requested_replay(stale, source, {"state": "superseded", "reason": "identity_changed"})
                continue
            work.append((record, manual))
        dispatches = self.directory.replay_dispatches(source) if self.track_dispatch else {}
        candidates = []
        for record, manual in work:
            user = record.value
            generation = generation_for(user)
            if not generation or not record.identity_eligible or user.get("identity_review") or user.get("is_deleted"):
                continue
            rid, subject = user["roster_id"], user.get("user_id") or ""
            if rid in skip_roster_ids:
                continue
            if source == "chat" and (not subject or not user.get("chat_user_id") or
                                     (trusted is not None and (rid, subject) not in trusted)):
                continue
            previous = manual.get("progress") if manual else replay_results(user).get(source)
            if not isinstance(previous, dict) or previous.get("generation") != generation:
                previous = {}
            expected_through = previous.get("through")
            expected_run_id = previous.get("runId")
            stale_chat_policy = bool(source == "chat" and previous and (
                previous.get("sourceProfile") != profile or
                previous.get("turnAttributionPolicy") != TURN_ATTRIBUTION_POLICY_VERSION))
            if stale_chat_policy:
                previous = {}
            # New automatic catch-up starts inside the production raw partitions'
            # 180-day lifetime. Freeze the selected lower edge across pages and
            # retries, including ongoing checkpoints created by an earlier image.
            if manual:
                first = instant(manual["startAt"])
            else:
                retained_start = window_end.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=179)
                saved_start = instant(previous.get("from"))
                first = max(start, saved_start if saved_start and start <= saved_start <= window_end else retained_start)
            if not valid_checkpoint(previous, first):
                previous = {}
            if previous.get("state") in ("completed", "partial", "outside_scope"):
                continue
            after = instant(previous.get("through")) or first
            # Include logs that arrived after the admin operation up to generation,
            # subsequent deliveries remain owned by the ordinary rolling publisher.
            deadline = instant(previous.get("targetEnd")) or instant(user.get("identity_replay_pending")) or window_end
            if manual:
                deadline = instant(manual["endAt"])
            elif stale_chat_policy or (expected_through and not previous):
                deadline = max(deadline, window_end)
            until = min(max(first, deadline), window_end)
            # A date selection is about occurrence time. Exported events can be logged
            # on a later date; scan retained delivery partitions to a frozen publication
            # boundary in independent slices. The first lower edge matches the existing
            # producer clock-skew admission policy.
            delivery_horizon = None
            delivery_start, delivery_end = after, until
            if paged:
                delivery_horizon = instant(previous.get("deliveryHorizon")) or max(deadline, window_end)
                delivery_start = instant(previous.get("deliveryThrough")) or (
                    first - timedelta(minutes=REFRESH_POLICY.event_future_tolerance_minutes))
                delivery_end = min(window_end, delivery_horizon, delivery_start + timedelta(
                    seconds=max(60, min(previous.get("retrySeconds", 7 * 86400), 7 * 86400))))
            if until < after or (until == after and previous and (not paged or delivery_end <= delivery_start)):
                continue
            before = min(until, after + timedelta(seconds=max(60, min(previous.get("retrySeconds", 30 * 86400), 30 * 86400))))
            if paged:
                # Keep each mutation small and preserve the exact interval across pages.
                before = min(before, after + timedelta(days=7))
                page_end = instant(previous.get("pageEnd"))
                if page_end and after < page_end <= until:
                    before = page_end
            key = dict(roster_id=rid, user_id=subject, start_at=after, end_at=before,
                       email_hash=hashlib.sha256(normalize_roster_email(user["email"]).encode()).hexdigest(),
                       email_since=email_attribution_since(user),
                       in_news_scope=record.evaluation.membership.user_map_enabled)
            key.update(occurred_start=first if paged else after, occurred_end=deadline if paged else before,
                       delivery_start=delivery_start if paged else after, delivery_end=delivery_end if paged else before)
            target = ReplayTarget(key, generation, deadline, first, previous, expected_through=expected_through,
                                  paged=paged, delivery_horizon=delivery_horizon,
                                  expected_run_id=expected_run_id, source_profile=profile, request_id=manual["requestId"] if manual else None,
                                  request_revision=manual["revision"] if manual else 0)
            if source == "news":
                historical_emails = user.get("identity_email_history") or []
                if not isinstance(historical_emails, list):
                    target.issues.append("historical_email_ownership_unconfirmed")
                    historical_emails = []
                for entry in historical_emails:
                    if not isinstance(entry, dict):
                        target.issues.append("historical_email_ownership_unconfirmed")
                        continue
                    begin, finish = instant(entry.get("observed_from")), instant(entry.get("change_observed_at"))
                    if not subject or entry.get("subject") != subject or not begin or not finish or finish <= begin:
                        target.issues.append("historical_email_ownership_unconfirmed")
                        continue
                    try:
                        old_email = normalize_roster_email(entry["email"])
                    except (KeyError, ValueError):
                        target.issues.append("invalid_historical_email")
                        continue
                    target.aliases.append(dict(roster_id=rid, user_id=subject, valid_from=begin, valid_until=finish,
                                               email_hash=hashlib.sha256(old_email.encode()).hexdigest()))
            last_checked = instant(previous.get("lastChecked"))
            dispatch = dispatches.get(rid, {})
            attempted = instant(dispatch.get("attemptedAt"))
            if dispatch.get("generation") == generation and attempted and (not last_checked or attempted > last_checked):
                last_checked = attempted
            # Never-attempted work gets a turn before a retry. Within this queue,
            # process explicit changes before the one-time legacy population sweep.
            priority = 0 if manual else 1 if user.get("identity_replay_pending") else 2
            candidates.append((last_checked.isoformat() if last_checked else "", priority,
                               instant(manual["createdAt"]).isoformat() if manual else "", rid, target, user))
        selected = set()
        for *_, target, user in sorted(candidates, key=lambda entry: entry[:4]):
            if len(selected) >= limit:
                break
            if user["roster_id"] in selected:
                continue
            selected.add(user["roster_id"])
            result.targets.append(target)
            if self.track_dispatch:
                self.directory.mark_replay_dispatch(source, target)
            if source != "chat":
                continue
            if target.key["start_at"] == target.key["end_at"]:
                # Only later delivery partitions remain; the conversation history is already committed.
                target.verified_spaces.update(target.previous.get("verifiedSpaces", []))
                continue
            previous_page = target.previous.get("pageAfter") or {}
            for space in roots:
                if paged and space in previous_page and previous_page[space] is None:
                    target.page_after[space] = None
                    if space in target.previous.get("verifiedSpaces", []):
                        target.verified_spaces.add(space)
                    continue
                page = ConversationPage(previous_page.get(space, "")) if paged else None
                try:
                    history = compile_selected(settings, self.firestore, [user], target.key["start_at"],
                                               target.key["end_at"], source_space=space, retain_issues=True,
                                               **({"page": page} if page is not None else {}))
                    if page is not None:
                        target.page_after[space] = page.next_after
                    # BQ request limits apply to the wire representation. Reserve a bounded
                    # share per person and space; another employee can still publish.
                    from app.jobs.backfill_roster_history import FAMILIES
                    serialized_size = sum(len(json.dumps(struct_array_parameter(name, schema, getattr(history, name))
                        .to_api_repr(), default=str).encode()) for name, (_, _, schema) in FAMILIES.items())
                    if paged and serialized_size > 2_000_000:
                        if target.key["end_at"] - target.key["start_at"] > timedelta(minutes=1):
                            target.retry = target.restart_interval = True
                            target.issues.append(space + "_retry_shorter_date_interval")
                        else:
                            target.issues.append(space + "_conversation_payload_budget_exceeded")
                        continue
                    if not paged and serialized_size > 500_000:
                        raise ValueError("history replay shard exceeds the request budget")
                    if history.issues.get("conversation_read_budget_exceeded"):
                        target.issues.append(space + "_conversation_read_budget_exceeded")
                    if history.issues:
                        target.issues.append(space + "_invalid_firestore_evidence")
                    else:
                        target.verified_spaces.add(space)
                    for key in result.facts:
                        result.facts[key].extend(getattr(history, key))
                except (GoogleAPICallError, RetryError, TimeoutError, ConnectionError):
                    target.retry = True
                    target.issues.append(space + "_firestore_temporarily_unavailable")
                except (ValueError, KeyError, TypeError, OverflowError) as exc:
                    if page is not None:
                        # One malformed/irreducible conversation is a partial
                        # source, not the end of the collection.
                        target.page_after[space] = page.next_after
                    if ("10000-row" in str(exc) or "request budget" in str(exc)) and (
                            target.key["end_at"] - target.key["start_at"] > timedelta(minutes=1)):
                        target.retry = True
                        target.restart_interval = paged
                    # Ambiguous or absent roots never authorize reading another employee's history.
                    LOG.info("person replay skipped historical Firestore evidence: %s", str(exc))
                    target.issues.append(space + "_unavailable_firestore_evidence")
        return result


def render_fallback_sql(history_sql, dataset):
    """Use the governed history writer's actual column mappings for inserts."""
    statements = []
    for family, table, date_column, event_family in (
            ("questions", "question_events", "question_date", "question_received"),
            ("answers", "answer_events", "answer_date", "answer_completed")):
        table_id = f"`{dataset}.{table}`"
        existing_merge = history_sql.split(f"MERGE {table_id} target", 1)[1].split("\nMERGE ", 1)[0]
        insert = existing_merge[existing_merge.index("WHEN NOT MATCHED THEN INSERT"):].strip()
        match = """b.event_id = a.event_id OR (
          (b.user_id = a.user_id AND b.conversation_id = a.conversation_id
           AND NULLIF(b.message_id, '') = a.message_id) OR NULLIF(b.request_id, '') = a.request_id)"""
        kind = "question" if family == "questions" else "answer"
        exact_trace = "NULLIF(b.trace_id, '') = a.trace_id AND b.user_id = a.user_id AND b.conversation_id = a.conversation_id"
        # The question logger stores the assistant-side ID. An older Firestore
        # row may store the input-side ID for the very same, fully identified request.
        input_id_bridge = ("NULLIF(a.message_id, '') = a.user_message_id AND NULLIF(b.trace_id, '') = a.trace_id "
                           "AND b.request_id = a.request_id AND NULLIF(b.turn_id, '') = a.turn_id"
                           if family == "questions" else "FALSE")
        matched_input_bridge = input_id_bridge.replace("a.", "source.").replace("b.", "target.")
        namespace = "(COALESCE(b.space_id, 'unattributed') = 'misw') = (COALESCE(a.space_id, 'unattributed') = 'misw')"
        # A previous raw publication may already carry a mode while missing
        # lineage. A verified follow-up flag or measured duration has its own
        # admission criteria, independent from whether mode needs repair.
        update = ["mode = CASE WHEN COALESCE(target.mode, '') NOT IN ('internal', 'websearch', 'standard') "
                  "AND source.mode IN ('internal', 'websearch', 'standard') THEN source.mode ELSE target.mode END"]
        update.append("turn_id = IF(source.turn_receipt_verified AND NULLIF(target.turn_id, '') IS NULL "
                      "AND target.space_id IN ('lcs', 'misw') AND (target.space_id = source.space_id "
                      "OR (target.space_id = 'lcs' AND source.space_id = 'unattributed')), "
                      "COALESCE(NULLIF(source.turn_id, ''), target.turn_id), target.turn_id)")
        if family == "questions":
            update.append("is_followup = COALESCE(target.is_followup, source.is_followup)")
            update.append("receipt_failure = COALESCE(target.receipt_failure, "
                          "IF(source.receipt_failure IN ('failed', 'cancelled'), source.receipt_failure, NULL))")
        else:
            verified_latency = ("target.record_origin IN ('firestore_history', 'legacy_audit_history') "
                                "AND COALESCE(target.latency_evidence, '') != 'terminal_duration' "
                                "AND source.latency_evidence = 'terminal_duration' AND source.total_latency_ms > 0")
            update += [f"{field} = IF({verified_latency}, source.{field}, target.{field})"
                       for field in ("latency_evidence", "total_latency_ms")]
        updates = ",\n  ".join(update)
        statements.append(f"""
-- Match conflicts before anti-joining. BigQuery can prune the independent fact
-- scan, and each result identifies the exact input even for duplicate event IDs.
CREATE TEMP TABLE _replay_blocked_{family} AS
SELECT input_offset FROM UNNEST(@replay_{family}) a WITH OFFSET AS input_offset
JOIN _run_monitor_source b ON (({match}) OR ({exact_trace}))
    AND (b.event_id = a.event_id OR {namespace})
JOIN _run_event_issues issue ON issue.source_event_hash = b.source_event_hash
WHERE b.event_family = '{event_family}' AND issue.disposition = 'row_quarantined'
UNION ALL
SELECT input_offset FROM UNNEST(@replay_{family}) a WITH OFFSET AS input_offset
JOIN {table_id} b ON ({match}) AND (b.event_id = a.event_id OR {namespace})
WHERE b.{date_column} BETWEEN DATE(@analytics_start, @replay_timezone) AND DATE(@window_end, @replay_timezone)
    AND (b.event_id != a.event_id OR b.user_id IS DISTINCT FROM a.user_id
      OR b.roster_id IS DISTINCT FROM a.roster_id OR b.conversation_id IS DISTINCT FROM a.conversation_id
      OR (NULLIF(b.turn_id, '') IS NOT NULL AND NULLIF(a.turn_id, '') IS NOT NULL AND b.turn_id != a.turn_id)
      OR (NULLIF(b.trace_id, '') IS NOT NULL AND NULLIF(a.trace_id, '') IS NOT NULL AND b.trace_id != a.trace_id)
      OR (NULLIF(b.message_id, '') IS NOT NULL AND NULLIF(a.message_id, '') IS NOT NULL AND b.message_id != a.message_id
          AND NOT COALESCE(({input_id_bridge}), FALSE))
      OR NOT ({namespace}));
CREATE TEMP TABLE _replay_{family} AS
SELECT a.* FROM UNNEST(@replay_{family}) a WITH OFFSET AS candidate_offset
JOIN _run_scope_by_user scope ON scope.user_id = a.user_id AND scope.roster_id = a.roster_id
  AND scope.roster_match_count = 1
WHERE NOT EXISTS (
  SELECT 1 FROM _history_attempt_decisions d WHERE d.family = '{kind}'
    AND d.old_id = a.event_id AND d.user_id = a.user_id AND d.roster_id = a.roster_id
    AND d.conversation_id = a.conversation_id AND d.space_id = COALESCE(a.space_id, 'unattributed')
) AND NOT EXISTS (SELECT 1 FROM _replay_blocked_{family} b WHERE b.input_offset = candidate_offset)
QUALIFY COUNT(*) OVER (PARTITION BY a.event_id) = 1;
MERGE {table_id} target USING _replay_{family} source
ON target.event_id = source.event_id
  AND target.{date_column} BETWEEN DATE(@analytics_start, @replay_timezone) AND DATE(@window_end, @replay_timezone)
WHEN MATCHED AND source.mode_evidence_exact IS TRUE
  AND target.roster_id = source.roster_id AND target.user_id = source.user_id
  AND target.request_id = source.request_id AND target.conversation_id = source.conversation_id
  AND (NULLIF(target.message_id, '') = source.message_id OR ({matched_input_bridge}) OR
       (NULLIF(target.message_id, '') IS NULL AND NULLIF(target.turn_id, '') = source.turn_id))
  AND (NULLIF(target.turn_id, '') IS NULL OR target.turn_id = source.turn_id)
  AND (NULLIF(target.trace_id, '') IS NULL OR NULLIF(source.trace_id, '') IS NULL OR target.trace_id = source.trace_id)
  AND (COALESCE(target.mode, '') NOT IN ('internal', 'websearch', 'standard')
       OR COALESCE(source.mode, '') NOT IN ('internal', 'websearch', 'standard') OR target.mode = source.mode)
THEN UPDATE SET {updates}
{insert}
""")
    return "\n".join(statements)
