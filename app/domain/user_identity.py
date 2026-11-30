from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Callable

from app.contracts.admin import normalize_email


# Public analytics searches accept exact numbers and known numeric legacy keys.
# The 40-hex namespace is reserved for public aliases of older Firestore keys.
_SHORT = r"[a-f0-9]{5}"
_PUBLIC_HASH = r"roster_(?:[a-f0-9]{20}|[a-f0-9]{40})"
ROSTER_LINK_PATTERN = rf"^(?:{_SHORT}|{_PUBLIC_HASH}|roster_[0-9]{{1,19}})$"
_STORED_NUMBER = re.compile(r"roster_(?:[a-f0-9]{20}|[0-9]{1,19})")
_LEGACY_NUMBER = re.compile(r"(?:local|field|roster|user|member|staff|mr|hq)[_-][0-9]{1,19}")
ROSTER_SEARCH_PATTERN = rf"^(?:{_SHORT}|{_PUBLIC_HASH}|{_LEGACY_NUMBER.pattern})?$"


def legacy_person_number(row: dict) -> str:
    key = str(row.get("roster_id") or "")
    if not key or _STORED_NUMBER.fullmatch(key):
        return key
    if _LEGACY_NUMBER.fullmatch(key):
        name = "".join(unicodedata.normalize("NFKC", str(row.get("name") or "")).casefold().split())
        if not name or name not in key.casefold():
            return key
    digest = hashlib.sha256(b"monitor-legacy-person-v1\0" + key.encode("utf-8")).hexdigest()
    return "roster_" + digest[:40]


def person_number_candidates(storage_key: str):
    """Use an odd step to visit every five-hex code once, even for shared prefixes."""
    if not storage_key:
        raise ValueError("empty roster identity")
    digest = (storage_key[7:] if re.fullmatch(r"roster_[a-f0-9]{20}", storage_key)
              else hashlib.sha256(storage_key.encode("utf-8")).hexdigest())
    start = int(digest[:5], 16)
    step = int.from_bytes(hashlib.sha256(storage_key.encode("utf-8")).digest()[-3:], "big") | 1
    for offset in range(1 << 20):
        yield format((start + offset * step) % (1 << 20), "05x")


def analytics_person_number(row: dict) -> str:
    number = row["analytics_number"]
    if not isinstance(number, str) or not re.fullmatch(_SHORT, number):
        raise ValueError("invalid analytics number")
    return number


def matches_person_number(row: dict, value: str) -> bool:
    return bool(value and value in (analytics_person_number(row), legacy_person_number(row)))


def attach_person_numbers(rows: list[dict], directory) -> None:
    if not rows:
        return
    numbers = directory.ensure_analytics_numbers([row["roster_id"] for row in rows])
    for row in rows:
        row["analytics_number"] = numbers[row["roster_id"]]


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
