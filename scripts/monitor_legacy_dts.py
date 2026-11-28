"""Production identity and single-field DTS update shared by the two guarded pause paths."""

from __future__ import annotations

import hashlib
import json

TRANSFER = "projects/643644246736/locations/us/transferConfigs/6a1d2e24-0000-22fe-b534-582429aee120"
DTS = f"https://bigquerydatatransfer.googleapis.com/v1/{TRANSFER}"
LEGACY_QUERY_SHA256 = "8fa7ca443652060121c26c566caeb585ea1166769cb2e3804aeb7da7a0751024"
OWNER = "lcs-agent@lcs-developer-483404.iam.gserviceaccount.com"
DATASET = "oura_navi_monitor"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def transfer_state(value):
    disabled = value.get("disabled", False)  # Protobuf JSON omits a false scalar.
    require(type(disabled) is bool, "invalid transfer disabled flag")
    require(
        value.get("name") == TRANSFER
        and value.get("displayName") == "oura_navi_monitor_aggregate_refresh"
        and value.get("dataSourceId") == "scheduled_query",
        "unexpected transfer",
    )
    require(
        value.get("schedule") == "every 15 minutes"
        and not (value.get("scheduleOptions") or {}).get("disableAutoScheduling")
        and "manualSchedule" not in (value.get("scheduleOptionsV2") or {})
        and (value.get("destinationDatasetId") or DATASET) == DATASET,
        "unexpected transfer schedule or dataset",
    )
    require(
        hashlib.sha256(value["params"]["query"].encode()).hexdigest() == LEGACY_QUERY_SHA256,
        "transfer SQL differs from the reviewed four-table writer",
    )
    owner = value.get("serviceAccountName") or (value.get("ownerInfo") or {}).get("email")
    require(owner == OWNER, "unexpected DTS owner")
    # Persist the fingerprint, rather than the large SQL text or principal metadata.
    changes_with_execution = {"state", "nextRunTime", "error", "updateTime", "disabled"}
    stable = {k: v for k, v in value.items() if k not in changes_with_execution}
    return {"disabled": disabled, "contract": digest(stable), "updatedAt": value["updateTime"]}


def disable(session, resource, expected_before):
    """The caller has verified its pause intent. Re-read identity immediately before the patch."""
    require(resource == TRANSFER, "refusing an unreviewed DTS resource")
    current = session.get(DTS, timeout=45)
    current.raise_for_status()
    before = transfer_state(current.json())
    require(
        not before["disabled"] and before == expected_before, "transfer no longer matches enabled intent"
    )
    response = session.patch(
        DTS, params={"updateMask": "disabled"}, json={"name": TRANSFER, "disabled": True}, timeout=45
    )
    response.raise_for_status()
