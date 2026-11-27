"""Bounded evidence for production revisions whose immutable catalog contained only LCS.

00278 and 00280 were inspected in lcs-production-280-vs278-20261118-01
(revision-A/B, binding-A/B and discovery-window). The later 00280 observation
is from monitor-multibu-roster-logs-plan-20261127/nine-stores-and-job-access.
A known revision on a different service or outside its recorded span proves nothing.
"""
from datetime import datetime


# (Cloud Run revision, release Git commit, creation timestamp, last verified observation).
REVIEWED_WRITERS = (
    ("lcs-rag-app-00278-ted", "0be8dc9827b28de53df8f1c34cc5dabe2b8ef1e0",
     "2026-10-04T18:38:29.979505Z", "2026-11-17T15:53:59.609646Z"),
    ("lcs-rag-app-00280-tey", "e4e74d48c40638eba8d4216af082acea0adb05df",
     "2026-11-16T11:42:52.238229Z", "2026-11-26T17:26:31.219538Z"),
)


def reviewed_writer_sql() -> str:
    # SQL literals come exclusively from the reviewed source-code constants.
    return "\nUNION ALL\n".join(
        f"SELECT '{revision}' AS revision, '{sha}' AS git_sha, "
        f"TIMESTAMP('{start}') AS valid_from, TIMESTAMP('{end}') AS valid_until"
        for revision, sha, start, end in REVIEWED_WRITERS
    )


def reviewed_log_time(revision: str | None, timestamp: datetime, payload: dict) -> bool:
    if not timestamp or not timestamp.tzinfo:
        return False
    for name, sha, start, end in REVIEWED_WRITERS:
        if name != revision:
            continue
        if (payload.get("revision_name") not in (None, "", name)
                or payload.get("git_sha") not in (None, "", sha, sha[:7])):
            return False
        first = datetime.fromisoformat(start.replace("Z", "+00:00"))
        last = datetime.fromisoformat(end.replace("Z", "+00:00"))
        if "event_ts" in payload:
            try:
                event_ts = datetime.fromisoformat(str(payload["event_ts"]).replace("Z", "+00:00"))
            except ValueError:
                return False
            if not event_ts.tzinfo or not first <= event_ts < last:
                return False
        return first <= timestamp < last
    return False
