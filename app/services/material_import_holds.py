"""Protect registration progress and its source objects during an import."""
import logging
from time import sleep
from uuid import UUID, uuid4

from app.domain.rag_versions import VersionConflict, digest
from app.repositories.material_catalog import CLOUD_ERRORS, InventoryUnavailable
from app.repositories.material_registration import ImportRejected
from app.services.material_dispatch import DispatchSuperseded, require_dispatch_worker


LEASE_SECONDS = 600
log = logging.getLogger(__name__)
MANUAL_CONFIRMATION = "manual_confirmation_required"
MANUAL_MESSAGE = "登録結果を確定できませんでした。管理者が検索結果と処理履歴を確認してください。確認が済むまでファイルは再送しません。"
PENDING_MESSAGE = "登録処理が続いています。しばらくしてから、この受付で状況を確認してください。"


def recovery_details(entry):
    if not (entry.get("uncertain") or entry.get("unknown")):
        return {}
    details = {"recoveryNote": "前回の登録結果を確認しています。同じファイルは再送しません。"}
    if entry.get("reasonCode") == MANUAL_CONFIRMATION:
        details.update(reasonCode=MANUAL_CONFIRMATION, recoveryNote=MANUAL_MESSAGE)
    if entry.get("attemptToken"):
        details["recoveryReference"] = entry["attemptToken"]
    return details


def recovered_import_proof(uri, entry):
    return digest([uri, entry["manifestGeneration"], entry.get("attemptToken"), entry.get("recoveredParseLines", [])])


def save_recovered_import(ctx, record, entry, uri, worker, *, parse_lines):
    # Persist the witnessed result under the lease before releasing either hold.
    # If cleanup is interrupted, the next worker can finish releasing our token.
    entry["recoveredParseLines"] = parse_lines
    entry["recoveredImport"] = recovered_import_proof(uri, entry)
    save_progress(ctx, record, worker)


def next_lease(record, job_lease, now):
    if record.get("leaseUntil", 0) > now:
        if not job_lease or record["lease"] != job_lease:
            return None
        # Only the same sequential Job process knows this nonce. Its previous
        # call returned or raised; another process still has to wait for expiry.
        log.info("Resuming a registration step from its own saved lease")
    return job_lease or str(uuid4())


def save_progress(ctx, record, worker, *, finish=False):
    """Retry the receipt write, never the Vertex RPC that preceded it."""
    for attempt in range(4):
        try:
            saved, version = ctx.read()
            if saved.get("lease") != record["lease"]:
                if finish:
                    # Includes a committed final write whose response was lost.
                    return saved
                raise DispatchSuperseded
            require_dispatch_worker(saved, worker)
            update = record.copy()
            if saved.get("dispatch"):
                update["dispatch"] = saved["dispatch"]
            if finish:
                del update["lease"], update["leaseUntil"]
            if saved == update or ctx.write(update, version):
                return update
            problem = "generation_conflict"
        except CLOUD_ERRORS as exc:
            problem = getattr(getattr(exc, "response", None), "status_code", None) or type(exc).__name__
        log.warning("Registration progress save failed batch=%s operation=%s cause=%s attempt=%d",
                    ctx.batch_id, "finish" if finish else "checkpoint", problem, attempt+1)
        if attempt < 3:
            sleep(0.25 * 2**attempt)
    raise InventoryUnavailable("Registration progress could not be saved")


def validate_protection(entry):
    if "attemptToken" in entry:
        token = entry["attemptToken"]
        if not isinstance(token, str) or str(UUID(token)) != token:
            raise ValueError("invalid import attempt token")
    if "holdingSources" in entry and (entry["holdingSources"] is not True or "attemptToken" not in entry):
        raise ValueError("invalid import hold receipt")


def release_sources(storage, targets, entry, *, metagenerations=None):
    if not entry.get("holdingSources"):
        return
    first_error = None
    for path, generation in targets:
        try:
            conditions = {} if metagenerations is None else {"expected_metageneration": metagenerations[path]}
            storage.set_import_hold(path, generation, entry["attemptToken"], enabled=False, **conditions)
        except (*CLOUD_ERRORS, VersionConflict) as exc:
            # A legacy batch can hold several originals. Unlock the rest even if
            # one object is temporarily unavailable, then retry via this receipt.
            if first_error is None:
                first_error = exc
    if first_error is not None:
        raise first_error
    del entry["holdingSources"]


def submit_protected(ctx, record, entry, stage_key, targets, manifest_path, worker):
    start_stage = entry[stage_key]

    # Persist ownership before the first PATCH. A worker crash during acquisition
    # can be cleaned up from the original receipt, including a lost PATCH reply.
    uri = f"gs://{ctx.lib.bucket}/{manifest_path}"
    token = str(uuid4())
    entry.pop("operation", None)
    entry.update(holdingSources=True, attemptToken=token)
    save_progress(ctx, record, worker)
    try:
        for path, generation in targets:
            # A large batch may span a lease. Renew before a bounded Storage
            # request so a superseded worker cannot install an orphaned hold.
            if record["leaseUntil"] - ctx.clock() < 120:
                record["leaseUntil"] = ctx.clock() + LEASE_SECONDS
                save_progress(ctx, record, worker)
            ctx.storage.set_import_hold(path, generation, token, enabled=True)
        ctx.cloud.index.prepare_submission(uri, token)
    except (*CLOUD_ERRORS, VersionConflict, ImportRejected):
        release_sources(ctx.storage, targets, entry)
        raise
    entry[stage_key] = "submitting"
    save_progress(ctx, record, worker)
    try:
        return ctx.cloud.index.submit_manifest(uri, attempt_token=token)
    except ImportRejected:
        # This precise 4xx response means the RPC was not accepted. Persist that
        # fact before GCS cleanup, so interrupted cleanup can be resumed safely.
        entry[stage_key] = start_stage
        save_progress(ctx, record, worker)
        release_sources(ctx.storage, targets, entry)
        raise
