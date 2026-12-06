"""Service-promotion lock shared by Monitor command submission and its release tooling."""
from __future__ import annotations

import hashlib
import re
from typing import Any

MATERIAL_INGRESS_COLLECTION = "material_ingress"
LOCK_CONTRACT_VERSION = "monitor.promotion-lock.v1"
LOCK_TOMBSTONE_STATE = "retired"
INTENT_DISPOSITIONS = frozenset(("aborted_pre", "authorized_post_recovery"))
LOCK_IDENTITY_FIELDS = (
    "contractVersion",
    "project",
    "region",
    "service",
    "targetRevision",
    "intentPayloadSha256",
    "staticContractSha256",
    "firestoreDatabase",
    "releaseLockCollection",
)


MONITOR_RELEASE_OWNER = {
    "contractVersion": LOCK_CONTRACT_VERSION,
    "project": "lcs-developer-483404",
    "region": "us-central1",
    "service": "oura-navi-monitor",
    "firestoreDatabase": "lcs-user-data",
    "releaseLockCollection": "monitor_release_locks",
}


def service_lock_document_id(identity: dict[str, str]) -> str:
    owner = "|".join(
        (identity["project"], identity["region"], identity["service"])
    )
    return hashlib.sha256(owner.encode("utf-8")).hexdigest()


def validated_tombstone_disposition(
    observed: Any,
    *,
    expected_owner: dict[str, str],
) -> str | None:
    if not isinstance(observed, dict) or observed.get("lockState") != LOCK_TOMBSTONE_STATE:
        return None
    allowed = set(LOCK_IDENTITY_FIELDS) | {"lockState", "disposition", "releasedAt"}
    if set(observed) - allowed:
        return None
    if "releasedAt" not in observed or observed.get("releasedAt") is None:
        return None
    for key in (
        "contractVersion",
        "project",
        "region",
        "service",
        "firestoreDatabase",
        "releaseLockCollection",
    ):
        if observed.get(key) != expected_owner.get(key):
            return None
    if not isinstance(observed.get("targetRevision"), str) or not observed.get(
        "targetRevision"
    ):
        return None
    if not all(
        isinstance(observed.get(key), str)
        and re.fullmatch(r"[0-9a-f]{64}", observed[key])
        for key in ("intentPayloadSha256", "staticContractSha256")
    ):
        return None
    disposition = observed.get("disposition")
    return disposition if disposition in INTENT_DISPOSITIONS else None
