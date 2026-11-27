"""Identity-scoped history work co-published under the existing source's writer lease."""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from google.api_core.exceptions import GoogleAPICallError, RetryError

from app.domain.identity_reconciliation import email_attribution_since
from app.domain.production_chat import production_roots, source_profile
from app.domain.roster_records import normalize_roster_email, read_canonical_roster_collection
from app.jobs.project_firestore import struct_array_parameter

LOG = logging.getLogger(__name__)
TARGET_SCHEMA = [("roster_id", "STRING"), ("user_id", "STRING"), ("email_hash", "STRING"),
                 ("email_since", "TIMESTAMP"), ("in_news_scope", "BOOL"), ("start_at", "TIMESTAMP"), ("end_at", "TIMESTAMP")]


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
    fields = prior.get("rawFieldCoverage", {})
    if not isinstance(fields, dict) or any(type(value) is not int or value < 0 for value in fields.values()):
        return False
    for key in ("rawCount", "fallbackCount", "quarantinedCount", "retrySeconds", "retainedMicros", "requestedMicros"):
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
    expected_through: str | None = None
    source_profile: str = ""
    verified_spaces: set = field(default_factory=set)


@dataclass
class ReplayBatch:
    source: str
    targets: list[ReplayTarget] = field(default_factory=list)
    facts: dict[str, list] = field(default_factory=lambda: {key: [] for key in
                                                           ("questions", "answers", "conversations", "citations")})

    def raw_scan_start(self, window_start):
        return min([window_start] + [item.key["start_at"] for item in self.targets])

    def parameters(self):
        parameters = [struct_array_parameter("replay_targets", TARGET_SCHEMA, [item.key for item in self.targets])]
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
            fallback = int(row.get("fallback_count") or 0)
            unavailable = set(prior.get("unavailableFields") or [])
            if fallback:
                unavailable.update(("classification_or_products_without_evidence", "latency_or_result_without_telemetry"))
            if reasons and self.source == "news":
                unavailable.add("news_actions_without_raw_event")
            final = end >= target.deadline
            previous_first = instant(prior.get("oldestAvailable"))
            observed = instant(row.get("first_observed"))
            dates = [value.isoformat() for value in (previous_first, observed) if value]
            receipt = {
                "state": ("partial" if reasons or unavailable else "completed") if final else "pending",
                "source": self.source, "generation": target.generation, "targetEnd": target.deadline.isoformat(), "from": target.first.isoformat(),
                "through": end.isoformat(), "runId": run_id, "lastChecked": datetime.now(timezone.utc).isoformat(),
                "rawCount": int(prior.get("rawCount") or 0) + int(row.get("raw_count") or 0),
                "fallbackCount": int(prior.get("fallbackCount") or 0) + fallback,
                "quarantinedCount": int(prior.get("quarantinedCount") or 0) + blocked,
                "oldestAvailable": min(dates) if dates else None, "oldestPartition": oldest.isoformat() if oldest else None,
                "partitionExpirationDays": row.get("expiration_days"), "unavailableFields": sorted(unavailable),
                "retainedMicros": covered, "requestedMicros": interval,
                "rawPartitionCoverage": (covered / interval) if interval else None,
                "reason": ", ".join(sorted(reasons)), "reasons": sorted(reasons),
            }
            if self.source == "chat":
                fields = prior.get("rawFieldCoverage") or {}
                receipt["rawFieldCoverage"] = {key: int(fields.get(key) or 0) + int(row.get(key) or 0)
                    for key in ("raw_turns", "raw_modes", "raw_answers", "raw_durations", "raw_terminals")}
                covered = set(prior.get("verifiedSpaces", target.verified_spaces)) & target.verified_spaces
                receipt.update(sourceProfile=target.source_profile, verifiedSpaces=sorted(covered))
            if row.get("snapshot_ready") is False:
                target.retry = True
                target.issues.append("awaiting_published_roster")
            if target.retry:
                # Retain the last durable cursor and cumulative counters. The raw
                # MERGE may safely run again when Firestore becomes readable.
                receipt = {**prior, "generation": target.generation, "state": "pending", "targetEnd": target.deadline.isoformat(),
                           "through": prior.get("through"), "sourceProfile": target.source_profile, "from": target.first.isoformat(),
                           "reason": ", ".join(target.issues), "lastChecked": receipt["lastChecked"],
                           "runId": run_id, "retrySeconds": max(60, int((end - start).total_seconds()) // 2)}
            if row.get("outside_scope") is True:
                receipt = {"state": "outside_scope", "generation": target.generation, "through": None,
                           "reason": "outside_published_news_scope", "rawCount": 0, "fallbackCount": 0, "runId": run_id}
            try:
                stored = directory.acknowledge_replay(key["roster_id"], self.source, target.generation,
                                                       target.expected_through, receipt)
                saved += bool(stored)
                if stored and news_disabled:
                    directory.acknowledge_replay(key["roster_id"], "news", target.generation, None,
                        {"state": "disabled", "generation": target.generation, "through": None,
                         "reason": "news_measurement_disabled", "rawCount": 0, "fallbackCount": 0})
            except Exception:
                # Facts are already committed. Keep the old cursor for another idempotent merge.
                LOG.exception("person replay acknowledgement deferred for source %s", self.source)
        return saved


class PersonReplay:
    def __init__(self, settings, directory, firestore_client):
        self.settings = settings
        self.directory = directory
        self.firestore = firestore_client

    def prepare(self, source, start, window_end, identity_rows=None):
        from app.jobs.backfill_roster_history import compile_selected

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
        candidates = []
        for record in records:
            user = record.value
            generation = generation_for(user)
            if not generation or not record.identity_eligible or user.get("identity_review") or user.get("is_deleted"):
                continue
            rid, subject = user["roster_id"], user.get("user_id") or ""
            if source == "chat" and (not subject or not user.get("chat_user_id") or
                                     (trusted is not None and (rid, subject) not in trusted)):
                continue
            previous = replay_results(user).get(source)
            if not isinstance(previous, dict) or previous.get("generation") != generation:
                previous = {}
            expected_through = previous.get("through")
            if not valid_checkpoint(previous, start) or (source == "chat" and previous and previous.get("sourceProfile") != profile):
                previous = {}
            if previous.get("state") in ("completed", "partial", "outside_scope"):
                continue
            after = instant(previous.get("through")) or start
            # Include logs that arrived after the admin operation up to generation,
            # subsequent deliveries remain owned by the ordinary rolling publisher.
            deadline = instant(previous.get("targetEnd")) or instant(user.get("identity_replay_pending")) or window_end
            if expected_through and not previous:  # The configured production sources changed.
                deadline = max(deadline, window_end)
            until = min(max(start, deadline), window_end)
            if until < after or (until == after and previous):
                continue
            before = min(until, after + timedelta(seconds=max(60, min(previous.get("retrySeconds", 30 * 86400), 30 * 86400))))
            key = dict(roster_id=rid, user_id=subject, start_at=after, end_at=before,
                       email_hash=hashlib.sha256(normalize_roster_email(user["email"]).encode()).hexdigest(),
                       email_since=email_attribution_since(user),
                       in_news_scope=record.evaluation.membership.user_map_enabled)
            target = ReplayTarget(key, generation, deadline, start, previous, expected_through=expected_through, source_profile=profile)
            if source == "news":
                for entry in user.get("identity_email_history") or []:
                    begin, finish = instant(entry.get("observed_from")), instant(entry.get("change_observed_at"))
                    if not subject or entry.get("subject") != subject or not begin or not finish or finish <= begin:
                        target.issues.append("historical_email_ownership_unconfirmed")
                        continue
                    try:
                        old_email = normalize_roster_email(entry["email"])
                    except ValueError:
                        target.issues.append("invalid_historical_email")
                        continue
                    target.aliases.append(dict(roster_id=rid, user_id=subject, valid_from=begin, valid_until=finish,
                                               email_hash=hashlib.sha256(old_email.encode()).hexdigest()))
            last_checked = instant(previous.get("lastChecked"))
            candidates.append((last_checked.isoformat() if last_checked else "", rid, target, user))
        for _, _, target, user in sorted(candidates, key=lambda entry: entry[:2])[:4]:
            result.targets.append(target)
            if source != "chat":
                continue
            for space in roots:
                try:
                    history = compile_selected(settings, self.firestore, [user], target.key["start_at"],
                                               target.key["end_at"], source_space=space, retain_issues=True)
                    # BQ request limits apply to the wire representation. Reserve a bounded
                    # share per person and space; another employee can still publish.
                    from app.jobs.backfill_roster_history import FAMILIES
                    serialized_size = sum(len(json.dumps(struct_array_parameter(name, schema, getattr(history, name))
                        .to_api_repr(), default=str).encode()) for name, (_, _, schema) in FAMILIES.items())
                    if serialized_size > 500_000:
                        raise ValueError("history replay shard exceeds the request budget")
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
                    if ("10000-row" in str(exc) or "request budget" in str(exc)) and (
                            target.key["end_at"] - target.key["start_at"] > timedelta(minutes=1)):
                        target.retry = True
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
CREATE TEMP TABLE _replay_{family} AS
SELECT a.* FROM UNNEST(@replay_{family}) a
JOIN _run_scope_by_user scope ON scope.user_id = a.user_id AND scope.roster_id = a.roster_id
  AND scope.roster_match_count = 1
WHERE NOT EXISTS (
  SELECT 1 FROM _history_attempt_decisions d WHERE d.family = '{kind}'
    AND d.old_id = a.event_id AND d.user_id = a.user_id AND d.roster_id = a.roster_id
    AND d.conversation_id = a.conversation_id AND d.space_id = COALESCE(a.space_id, 'unattributed')
) AND NOT EXISTS (
  SELECT 1 FROM _run_monitor_source b
  WHERE b.event_family = '{event_family}' AND (({match}) OR ({exact_trace}))
    AND (b.event_id = a.event_id OR {namespace})
    AND EXISTS (SELECT 1 FROM _run_event_issues issue
                WHERE issue.source_event_hash = b.source_event_hash AND issue.disposition = 'row_quarantined')
) AND NOT EXISTS (
  SELECT 1 FROM {table_id} b
  WHERE b.{date_column} BETWEEN DATE(@analytics_start, @replay_timezone) AND DATE(@window_end, @replay_timezone)
    AND ({match}) AND (b.event_id = a.event_id OR {namespace})
    AND (b.event_id != a.event_id OR b.user_id IS DISTINCT FROM a.user_id
      OR b.roster_id IS DISTINCT FROM a.roster_id OR b.conversation_id IS DISTINCT FROM a.conversation_id
      OR (NULLIF(b.turn_id, '') IS NOT NULL AND NULLIF(a.turn_id, '') IS NOT NULL AND b.turn_id != a.turn_id)
      OR (NULLIF(b.trace_id, '') IS NOT NULL AND NULLIF(a.trace_id, '') IS NOT NULL AND b.trace_id != a.trace_id)
      OR (NULLIF(b.message_id, '') IS NOT NULL AND NULLIF(a.message_id, '') IS NOT NULL AND b.message_id != a.message_id
          AND NOT COALESCE(({input_id_bridge}), FALSE))
      OR NOT ({namespace}))
)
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
  AND (NULLIF(target.trace_id, '') IS NULL OR target.trace_id = source.trace_id)
THEN UPDATE SET {updates}
{insert}
""")
    return "\n".join(statements)
