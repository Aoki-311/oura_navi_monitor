from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Callable

from app.contracts.admin import normalize_email


# Public analytics searches accept exact numbers and known numeric legacy keys.
# The 40-hex namespace is reserved for public aliases of older Firestore keys.
_PUBLIC_HASH = r"roster_(?:[a-f0-9]{20}|[a-f0-9]{40})"
ROSTER_LINK_PATTERN = rf"^(?:{_PUBLIC_HASH}|roster_[0-9]{{1,19}})$"
_STORED_NUMBER = re.compile(r"roster_(?:[a-f0-9]{20}|[0-9]{1,19})")
_LEGACY_NUMBER = re.compile(r"(?:local|field|roster|user|member|staff|mr|hq)[_-][0-9]{1,19}")
ROSTER_SEARCH_PATTERN = rf"^(?:{_PUBLIC_HASH}|{_LEGACY_NUMBER.pattern})?$"


def analytics_person_number(row: dict) -> str:
    key = str(row.get("roster_id") or "")
    if not key or _STORED_NUMBER.fullmatch(key):
        return key
    if _LEGACY_NUMBER.fullmatch(key):
        name = "".join(unicodedata.normalize("NFKC", str(row.get("name") or "")).casefold().split())
        if not name or name not in key.casefold():
            return key
    digest = hashlib.sha256(b"monitor-legacy-person-v1\0" + key.encode("utf-8")).hexdigest()
    return "roster_" + digest[:40]


def is_analytics_person_number(value: str) -> bool:
    return bool(value and re.fullmatch(ROSTER_SEARCH_PATTERN, value))


def roster_id_for_email(email: str) -> str:
    normalized = normalize_email(email)
    return "roster_" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:20]


def available_roster_id(email: str, occupied: Callable[[str], bool]) -> str:
    """A reused email may have named an earlier employee's immutable document."""
    normalized = normalize_email(email)
    candidate = roster_id_for_email(normalized)
    successor = 0
    while occupied(candidate):
        successor += 1
        # The namespace marker cannot occur in the UTF-8 input of a legacy ID.
        key = b"\xff" + str(successor).encode("ascii") + b":" + normalized.encode("utf-8")
        candidate = "roster_" + hashlib.sha256(key).hexdigest()[:20]
    return candidate
