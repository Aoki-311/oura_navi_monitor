"""Administrator reconciliation of roster, identity, publication and replay evidence."""

from collections import defaultdict

from app.domain.identity_reconciliation import history_emails, reconcile_identities
from app.domain.legacy_lcs import TURN_ATTRIBUTION_POLICY_VERSION
from app.domain.roster_records import read_canonical_roster_collection


def person_data_status(raw_users, roots, source_states, publications, source_profile):
    records = read_canonical_roster_collection(raw_users)
    users = {record.value["roster_id"]: record.value for record in records if record.value["roster_id"]}
    decisions = reconcile_identities({rid: user for rid, user in users.items() if not user.get("is_deleted")}, roots)
    known_ids = set()
    known_roots = set()
    known_emails = set()
    for user in users.values():
        if isinstance(user.get("user_id"), str):
            known_ids.add(user["user_id"])
        if isinstance(user.get("chat_user_id"), str):
            known_roots.add(user["chat_user_id"])
        known_emails.add(user.get("email") or "")
        known_emails.update(history_emails(user)[0])

    output = []
    for record in records:
        user = record.value
        if user.get("is_deleted"):
            continue
        rid = user["roster_id"]
        decision = decisions.get(rid)
        review = user.get("identity_review") or (decision and decision.review)
        bound = bool(user.get("user_id") and user.get("chat_user_id"))
        conflicts = {"duplicate_identity", "duplicate_email", "invalid_identity_metadata"}
        if review or conflicts.intersection(record.issues):
            identity = "identity_conflict"
        elif not bound:
            identity = "unbound"
        elif decision and decision.subject == user["user_id"] and decision.email == user["email"]:
            identity = "bound"
        else:
            identity = "unverified"
        stored = user.get("identity_replay_result")
        receipts = stored if isinstance(stored, dict) else {}
        chat = receipts.get("chat")
        replay_pending = bool(user.get("identity_replay_pending"))
        if bound and isinstance(chat, dict) and (
                chat.get("turnAttributionPolicy") != TURN_ATTRIBUTION_POLICY_VERSION or chat.get("sourceProfile") != source_profile):
            receipts = {**receipts, "chat": {"state": "pending", "reason": "turn_attribution_changed"}}
            replay_pending = True
        activity = {}
        for space in ("lcs", "misw", "unattributed", "news"):
            family = "news" if space == "news" else "chat"
            through, counts, published_roster = publications[family]
            count = counts.get((rid, space), 0)
            source_ready = space not in source_states or source_states[space] == "ready"
            receipt = receipts.get(family)
            replay = receipt.get("state") if isinstance(receipt, dict) else None
            verified_spaces = receipt.get("verifiedSpaces") if isinstance(receipt, dict) else None
            scoped_coverage = family == "news" or (isinstance(verified_spaces, list) and space in verified_spaces
                                                   and receipt.get("sourceProfile") == source_profile)
            has_unattributed = space in ("misw", "lcs") and counts.get((rid, "unattributed"), 0)
            if not through or not source_ready:
                state = "source_pending"
            elif space == "news" and not record.evaluation.membership.user_map_enabled:
                state = "outside_scope"
            elif rid not in published_roster:
                state = "publication_pending"
            elif count:
                state = "used"
            elif identity != "bound" or user.get("identity_replay_pending") or replay != "completed" or has_unattributed or not scoped_coverage:
                state = "no_confirmed_activity"
            else:
                state = "unused_in_period"
            activity[space] = {"state": state, "publishedEvents": count if state in ("used", "unused_in_period") else None}
        output.append({"rosterId": rid, "email": user["email"], "identity": identity,
                       "replayPending": replay_pending,
                       "replay": receipts, "activity": activity})

    # A person without a roster has no archive ID. Keep the verified email only
    # in this administrator view; separate distinct production subjects.
    unrostered = defaultdict(set)
    for root in roots:
        if (root.subject and root.email and "@" not in root.subject and root.subject not in known_ids
                and root.key not in known_roots and root.email not in known_emails):
            unrostered[(root.subject, root.email)].add(root.space)
    for (_, email), spaces in sorted(unrostered.items()):
        output.append({"rosterId": "", "email": email, "identity": "unrostered", "spaces": sorted(spaces),
                       "replayPending": False, "replay": {}, "activity": {}})
    return {"people": output, "sources": source_states, "publishedThrough": {
        family: evidence[0] for family, evidence in publications.items()}}
