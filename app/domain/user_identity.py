from __future__ import annotations

import hashlib
from collections.abc import Callable

from app.contracts.admin import normalize_email


# Public analytics searches use only complete generated personnel numbers.
ROSTER_LINK_PATTERN = r"^roster_(?:[a-f0-9]{20}|[0-9]{1,19})$"
ROSTER_SEARCH_PATTERN = r"^(?:roster_[a-f0-9]{20})?$"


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
