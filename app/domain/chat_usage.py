"""Verified chat usage in a published time range, without message text."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class ChatUsage:
    used: bool | None = None
    latest: datetime | None = None
    days: frozenset[date] = frozenset()
    complete: bool = False


TOKYO = ZoneInfo("Asia/Tokyo")


def business_dates(start, end):
    """JST weekdays touched by a nonempty half-open time range."""
    if end <= start:
        return set()
    first = start.astimezone(TOKYO).date()
    last = (end - timedelta(microseconds=1)).astimezone(TOKYO).date()
    return {day for offset in range((last - first).days + 1)
            if (day := first + timedelta(days=offset)).weekday() < 5}


def event_time(value):
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return None
    return value if value.tzinfo is not None else None
