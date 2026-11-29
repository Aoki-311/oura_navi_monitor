"""Immutable production writers verified to use only the four LCS stores.

The Cloud Run revision's creation is the earliest possible event. Its config
cannot change, even if a different revision takes traffic. An observation date
therefore has no bearing on later deliveries or on historical replay. New
writers need an explicit BU or a reviewed single-BU deployment record.
"""
from datetime import datetime
from hashlib import sha256
from typing import NamedTuple


class ReviewedWriter(NamedTuple):
    revision: str
    git_sha: str
    created_at: str


# Cloud Run revision specs, including the Admin Activity revision responses
# for retired 00247/00257/00259. Build 32dfc38e-0e33-4315-afb3-080a8b7ce9da
# ties 00247's deployed digest to its Git SHA. Log resource labels must match
# the production project, region, service and revision.
REVIEWED_WRITERS = (
    ReviewedWriter("lcs-rag-app-00247-jug", "5395954defd3d6f398c29d43e07a631bef122955", "2026-08-24T15:48:59.528303Z"),
    ReviewedWriter("lcs-rag-app-00249-nuh", "4f2d3e4f32500970f0e4cd83b68ecbacd7aa6cd4", "2026-08-29T05:55:09.590874Z"),
    ReviewedWriter("lcs-rag-app-00257-lel", "c89740c603132e07da2ceb649422d9eda3c384f4", "2026-08-31T01:56:20.376133Z"),
    ReviewedWriter("lcs-rag-app-00259-sux", "ef19e35a93e7f91cfbde8297d3df14e358608b6f", "2026-08-31T13:49:23.730730Z"),
    ReviewedWriter("lcs-rag-app-00275-xox", "78222402512d25a67be27789f8388de6ccc12a87", "2026-09-07T01:16:18.888594Z"),
    ReviewedWriter("lcs-rag-app-00278-ted", "0be8dc9827b28de53df8f1c34cc5dabe2b8ef1e0", "2026-10-04T18:38:29.979505Z"),
    ReviewedWriter("lcs-rag-app-00280-tey", "e4e74d48c40638eba8d4216af082acea0adb05df", "2026-11-16T11:42:52.238229Z"),
)


# A new reviewed writer must invalidate older Chat receipts even when none of
# the employee's roster attributes changed.
_catalog = "\n".join("|".join(writer) for writer in REVIEWED_WRITERS).encode()
TURN_ATTRIBUTION_POLICY_VERSION = "immutable-lcs-v1-" + sha256(_catalog).hexdigest()[:16]


def reviewed_writer_sql() -> str:
    return "\nUNION ALL\n".join(
        f"SELECT '{writer.revision}' AS revision, '{writer.git_sha}' AS git_sha, "
        f"TIMESTAMP('{writer.created_at}') AS valid_from"
        for writer in REVIEWED_WRITERS
    )


def reviewed_log_time(revision: str | None, timestamp: datetime, payload: dict) -> bool:
    if not timestamp or not timestamp.tzinfo:
        return False
    for name, sha, start in REVIEWED_WRITERS:
        if name != revision:
            continue
        if (payload.get("revision_name") not in (None, "", name)
                or payload.get("git_sha") not in (None, "", sha, sha[:7])):
            return False
        first = datetime.fromisoformat(start.replace("Z", "+00:00"))
        if "event_ts" in payload:
            try:
                event_ts = datetime.fromisoformat(str(payload["event_ts"]).replace("Z", "+00:00"))
            except ValueError:
                return False
            if not event_ts.tzinfo or event_ts < first:
                return False
        return timestamp >= first
    return False
