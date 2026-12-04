"""Keep both the manifest and its live GCS content URIs stable during an import."""
from uuid import UUID, uuid4

from app.domain.rag_versions import VersionConflict
from app.repositories.material_catalog import CLOUD_ERRORS, InventoryUnavailable
from app.repositories.material_registration import ImportRejected
from app.services.material_dispatch import DispatchSuperseded, require_dispatch_worker


LEASE_SECONDS = 600


def validate_protection(entry):
    if "attemptToken" in entry:
        token = entry["attemptToken"]
        if not isinstance(token, str) or str(UUID(token)) != token:
            raise ValueError("invalid import attempt token")
    if "holdingSources" in entry and (entry["holdingSources"] is not True or "attemptToken" not in entry):
        raise ValueError("invalid import hold receipt")


def release_sources(storage, targets, entry):
    if not entry.get("holdingSources"):
        return
    first_error = None
    for path, generation in targets:
        try:
            storage.set_import_hold(path, generation, entry["attemptToken"], enabled=False)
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

    def persist():
        for _ in range(4):
            saved, version = ctx.read()
            if saved.get("lease") != record["lease"]:
                raise DispatchSuperseded
            require_dispatch_worker(saved, worker)
            if saved.get("dispatch"):
                record["dispatch"] = saved["dispatch"]
            if ctx.write(record, version):
                return
        raise InventoryUnavailable("import lease changed during submission")

    # Persist ownership before the first PATCH. A worker crash during acquisition
    # can be cleaned up from the original receipt, including a lost PATCH reply.
    uri = f"gs://{ctx.lib.bucket}/{manifest_path}"
    token = str(uuid4())
    entry.pop("operation", None)
    entry.update(holdingSources=True, attemptToken=token)
    persist()
    try:
        for path, generation in targets:
            # A large batch may span a lease. Renew before a bounded Storage
            # request so a superseded worker cannot install an orphaned hold.
            if record["leaseUntil"] - ctx.clock() < 120:
                record["leaseUntil"] = ctx.clock() + LEASE_SECONDS
                persist()
            ctx.storage.set_import_hold(path, generation, token, enabled=True)
        ctx.cloud.index.prepare_submission(uri, token)
    except (*CLOUD_ERRORS, VersionConflict, ImportRejected):
        release_sources(ctx.storage, targets, entry)
        raise
    entry[stage_key] = "submitting"
    persist()
    try:
        return ctx.cloud.index.submit_manifest(uri, attempt_token=token)
    except ImportRejected:
        # This precise 4xx response means the RPC was not accepted. Persist that
        # fact before GCS cleanup, so interrupted cleanup can be resumed safely.
        entry[stage_key] = start_stage
        persist()
        release_sources(ctx.storage, targets, entry)
        raise
