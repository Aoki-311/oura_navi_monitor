"""Resolve verified production chat roots against stable roster identities."""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone


def email_attribution_since(user):
    """Earliest supported observation for using this address without a stable subject."""
    if user.get("identity_email_since") is not None or user.get("identity_email_history"):
        value = user.get("identity_email_since")
    elif user.get("user_id") or user.get("chat_user_id"):
        value = user.get("identity_bound_at")
    else:
        # On an old unbound row the last known roster write establishes the
        # current address. Later profile-only edits preserve this observation.
        value = user.get("updated_at") or user.get("created_at")
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        except ValueError:
            return None
    return value.astimezone(timezone.utc) if value.tzinfo is not None else None


def history_emails(user):
    """Return known addresses and flag malformed legacy evidence separately."""
    raw = user.get("identity_email_history")
    if raw is None:
        return set(), False
    if not isinstance(raw, list):
        return set(), True
    emails = set()
    invalid = False
    for entry in raw:
        address = entry.get("email") if isinstance(entry, dict) else None
        if not isinstance(address, str) or "@" not in address:
            invalid = True
        else:
            emails.add(address.strip().casefold())
    return emails, invalid


@dataclass(frozen=True, order=True)
class VerifiedRoot:
    space: str
    key: str
    subject: str
    email: str


@dataclass
class IdentityDecision:
    subject: str = ""
    root: str = ""
    email: str = ""
    review: dict = field(default_factory=dict)


def reconcile_identities(users, roots, *, issues=None):
    by_subject, by_email, by_key, aliases = (defaultdict(set) for _ in range(4))
    source = defaultdict(list)
    subjects_by_email = defaultdict(set)
    malformed_roots = []
    for root in roots:
        if not root.email or not root.subject or "@" in root.subject:
            malformed_roots.append(root)
            continue
        source[root.subject].append(root)
        subjects_by_email[root.email].add(root.subject)
    invalid_profiles = set()
    for rid, user in users.items():
        for key, index in (("email", by_email), ("user_id", by_subject), ("chat_user_id", by_key)):
            if value := user.get(key):
                if not isinstance(value, str):
                    invalid_profiles.add(rid)
                else:
                    index[value].add(rid)
        emails, invalid_history = history_emails(user)
        if invalid_history:
            invalid_profiles.add(rid)
        for address in emails:
            aliases[address].add(rid)

    decisions = {}
    def flag(ids, code, email=""):
        for rid in ids:
            candidate = {"code": code, "verified_email": email, "related_roster_ids": sorted(ids - {rid})}
            previous = decisions.get(rid)
            if previous and previous.review and previous.review != candidate:
                previous.review = {"code": "multiple_identity_conflicts", "verified_email": "",
                                   "related_roster_ids": sorted(set(previous.review["related_roster_ids"]) | (ids - {rid}))}
            else:
                decisions[rid] = IdentityDecision(review=candidate)

    for subject, group in sorted(source.items()):
        group = sorted(group)
        emails = {root.email for root in group}
        keys = {root.key for root in group}
        email = next(iter(emails)) if len(emails) == 1 else ""
        owners = set(by_subject[subject])
        key_owners = set().union(*(by_key[key] for key in keys))
        mail_owners = set().union(*(by_email[address] for address in emails))
        # A verified subject moving to a new address cannot be assigned to the
        # different subject now using its former address.
        mail_owners = {rid for rid in mail_owners if not (
            (known := users[rid].get("user_id")) and isinstance(known, str) and known != subject and source.get(known)
            and all(root.email != users[rid]["email"] for root in source[known])
        )}
        affected = owners | key_owners | mail_owners
        if not affected:
            # Count unrostered verified subjects once across production spaces.
            if issues is not None:
                issues["verified_chat_root_without_roster"] += 1
            continue
        if affected & invalid_profiles:
            flag(affected, "invalid_identity_metadata", email)
            continue
        if len(group) != len({root.space for root in group}):
            flag(affected, "duplicate_verified_root")
            continue
        if len(emails) != 1 or len(subjects_by_email[email]) != 1:
            flag(affected, "verified_identity_conflict")
            continue
        if len(affected) > 1:
            duplicate = mail_owners - owners
            mergeable = (len(owners) == len(duplicate) == 1 and key_owners <= owners
                         and users[next(iter(owners))].get("chat_user_id") in keys
                         and not any(users[next(iter(duplicate))].get(k) for k in ("user_id", "chat_user_id")))
            flag(affected, "new_email_already_registered" if mergeable else "roster_identity_conflict", email)
            continue
        rid = next(iter(affected))
        user = users[rid]
        if ((user.get("user_id") and user["user_id"] != subject)
                or (user.get("chat_user_id") and user["chat_user_id"] not in keys)
                or (user["email"] != email and not (owners and key_owners))):
            flag(affected, "verified_identity_conflict", email)
            continue
        if aliases.get(email, set()) - {rid}:
            flag(affected, "previous_employee_email", email)
            continue
        if rid not in decisions or not decisions[rid].review:
            decisions[rid] = IdentityDecision(subject, user.get("chat_user_id") or group[0].key, email)
    for root in malformed_roots:
        candidates = by_email[root.email] | by_subject[root.subject] | by_key[root.key]
        flag(candidates, "invalid_verified_root", root.email)
        if issues is not None and not candidates:
            issues["invalid_verified_root_without_roster"] += 1
    for email, prior_owners in aliases.items():
        for rid in by_email[email] - prior_owners:
            # Email-only News attribution also needs quarantine, even before
            # a reused address produces its first chat root.
            flag({rid}, "previous_employee_email", email)
    for rid in invalid_profiles:
        if rid not in decisions:
            flag({rid}, "invalid_identity_metadata")
    return decisions
