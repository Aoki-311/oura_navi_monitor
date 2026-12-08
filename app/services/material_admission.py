"""One admission per source version, shared by upload and existing-original registration.

The intent is the commit decision for the complete selection. Per-version claims
are acquired conditionally before that decision. A contender can fence an expired
preparation; a committed intent can recreate the normal receipt after a crash.
"""
from time import time
from uuid import UUID, uuid4
from re import fullmatch

from app.domain.rag_versions import VersionConflict, digest
from app.material_registration_protocol import REGISTRATION_PROTOCOL_VERSION
from app.repositories.material_catalog import CLOUD_ERRORS
from app.services.material_upload_batches import StoredOwner, UploadIssue, paths


PREPARATION_SECONDS = 120


def _folder_prefix(lib, path):
    return f"_monitor_uploads/v1/{lib.bu}/{lib.id}/version-claims/{digest(path.rsplit('/', 1)[0])}/"


def claim_path(lib, path, generation):
    return _folder_prefix(lib, path) + digest([path, generation]) + ".json"


def read_admission_claims(http, lib, rows, *, targeted=False):
    from app.repositories.material_storage import MaterialStorage
    storage = MaterialStorage(http, lib)
    wanted = {}
    result = {}
    def locator(obj, path):
        try:
            tag = storage._unpack(obj["metadata"]["monitor-summary"])
            if not fullmatch("[0-9a-f]{64}", tag["owner"]) or str(UUID(tag["batch"])) != tag["batch"]:
                raise ValueError("invalid scoped locator")
            result[path] = (tag["owner"], tag["batch"])
        except (ValueError, TypeError, KeyError, AttributeError):
            result[path] = None

    for row in rows:
        if targeted:
            obj = storage.metadata(claim_path(lib, row["path"], row["generation"]))
            if obj is not None:
                locator(obj, row["path"])
            continue
        prefix = _folder_prefix(lib, row["path"])
        wanted.setdefault(prefix, {})[claim_path(lib, row["path"], row["generation"])] = row["path"]
    for prefix, names in wanted.items():
        token, seen = "", set()
        while True:
            params = {"prefix": prefix, "maxResults": 1000, "fields": "items(name,metadata),nextPageToken"}
            if token:
                params["pageToken"] = token
            response = http.get(storage.root, params=params, timeout=(3, 8))
            response.raise_for_status()
            page = response.json()
            for obj in page.get("items", []):
                path = names.get(obj["name"])
                if path is None:
                    continue
                locator(obj, path)
            token = page.get("nextPageToken")
            if not token:
                break
            if token in seen:
                raise VersionConflict("受付の一覧を最後まで確認できません。")
            seen.add(token)
    return result


def intent_path(lib, actor, batch):
    return f"{paths(lib, actor)}/admissions/{UUID(str(batch))}.json"


def unconfirmed_claim(storage, lib, locator):
    """Read-only counterpart of the writer's decision on an existing reservation."""
    owner, batch = locator
    intent, _ = storage.receipt(intent_path(lib, StoredOwner(owner), batch))
    if not isinstance(intent, dict):
        return "unknown"
    state = intent.get("state")
    if state == "preparing":
        return "preparing" if time() < intent["until"] else "available"
    return "available" if state == "cancelled" else "unknown"


def _busy():
    return UploadIssue(409, "この版の資料はすでに受け付けています。元の受付で登録状況を確認してください。")


def _receipt_context(cloud, lib, actor, batch, record):
    from app.services.existing_material_registrations import KIND, ExistingRegistration
    from app.services.material_registrations import PER_FILE, RegistrationContext, UploadedFiles
    if record.get("kind") == KIND:
        return ExistingRegistration(lib, actor, batch, cloud)
    context = RegistrationContext(lib, actor, batch, cloud)
    return UploadedFiles(context) if record.get("kind") == PER_FILE else context


def recover_committed(cloud, lib, actor, batch, *, publish=True):
    intent, _ = cloud.storage.receipt(intent_path(lib, actor, batch))
    if not intent or intent["state"] != "committed":
        return None
    initial = intent["initial"]
    ctx = _receipt_context(cloud, lib, actor, batch, initial)
    ctx.validate(initial)
    if not publish:
        return initial
    if hasattr(ctx, "index_directory"):
        ctx.index_directory(initial)
    if ctx.write(initial, "0"):
        return initial
    return ctx.read()[0]


def _cancel(storage, receipt, intent, version):
    return storage.save_receipt(receipt, {**intent, "state": "cancelled"}, version, {})


def _reclaimable(ctx, held, now):
    """CAS fencing prevents a late preparer from publishing after its claim moves."""
    actor = StoredOwner(held["owner"])
    receipt = intent_path(ctx.lib, actor, held["batch"])
    intent, version = ctx.storage.receipt(receipt)
    if not intent:
        raise VersionConflict("原本の受付情報を確認できません。時間をおいて確認してください。")
    if intent["token"] != held["token"] or intent["state"] == "cancelled":
        return True
    if intent["state"] == "preparing":
        if now < intent["until"]:
            return False
        return _cancel(ctx.storage, receipt, intent, version)
    if intent["state"] != "committed":
        raise VersionConflict("原本の受付状態を確認できません。")
    # A terminal worker releases its execution lock, not the version's consent.
    # Even a contender whose precheck predates completion must use the original
    # receipt. A genuinely new GCS generation has a separate claim.
    return False


def _claim(ctx, holder, source, now):
    name = claim_path(ctx.lib, *source)
    for _ in range(8):
        held, version = ctx.storage.receipt(name)
        if held == holder:
            return
        if held is not None and not _reclaimable(ctx, held, now):
            raise _busy()
        if ctx.storage.save_receipt(name, holder, version, {"owner": holder["owner"], "batch": holder["batch"]}):
            return
    raise _busy()


def admit(ctx, record, files):
    """Persist consent once, only after every exact version belongs to this request."""
    from app.services.material_admission_migration import migrated_versions
    selection = sorted((path, generation, key) for key, path, generation in files)
    historical, uncertain = migrated_versions(ctx.storage, ctx.lib, [
        {"path": path, "generation": generation} for path, generation, _ in selection
    ], require_complete=True)
    if uncertain:
        path = sorted(uncertain)[0]
        raise UploadIssue(409, f"{path}：旧受付のGCSバージョンを確認できません。登録内容を確認してください。")
    if any(owners - {(ctx.owner, ctx.batch_id)} for owners in historical.values()):
        raise _busy()
    binding = digest([ctx.base, ctx.batch_id, record.get("kind"), selection])
    receipt = intent_path(ctx.lib, StoredOwner(ctx.owner), ctx.batch_id)
    now = time()
    for _ in range(8):
        prior, version = ctx.storage.receipt(receipt)
        if prior:
            if prior["binding"] != binding:
                raise UploadIssue(409, "この受付は別の資料に使用されています。元の受付を確認してください。")
            if prior["state"] == "committed":
                restored = recover_committed(ctx.cloud, ctx.lib, StoredOwner(ctx.owner), ctx.batch_id)
                return ctx.public(restored), False
            if prior["state"] == "preparing" and prior["until"] > now:
                intent = prior
                break
        intent = {"state": "preparing", "token": str(uuid4()), "binding": binding,
                  "until": now + PREPARATION_SECONDS}
        if ctx.storage.save_receipt(receipt, intent, version, {}):
            # Read the storage generation supplied by GCS, never assume +1.
            continue
    else:
        raise UploadIssue(503, "登録受付の保存が混み合っています。同じ画面から再試行してください。")
    owner = {"owner": ctx.owner, "batch": ctx.batch_id, "token": intent["token"]}
    try:
        for path, generation, key in selection:
            now = time()
            if now >= intent["until"] - PREPARATION_SECONDS / 2:
                ctx.storage.save_receipt(receipt, {**intent, "until": now + PREPARATION_SECONDS}, version, {})
                refreshed, refreshed_version = ctx.storage.receipt(receipt)
                if refreshed["token"] != intent["token"] or refreshed["state"] == "cancelled":
                    raise _busy()
                if refreshed["state"] == "committed":
                    restored = recover_committed(ctx.cloud, ctx.lib, StoredOwner(ctx.owner), ctx.batch_id)
                    return ctx.public(restored), False
                intent, version = refreshed, refreshed_version
            _claim(ctx, {**owner, "file": key}, (path, generation), now)
        record = {**record, "registrationProtocol": REGISTRATION_PROTOCOL_VERSION}
        committed = {**intent, "state": "committed", "initial": record}
        if not ctx.storage.save_receipt(receipt, committed, version, {}):
            other, _ = ctx.storage.receipt(receipt)
            if not other or other["state"] != "committed" or other["token"] != intent["token"]:
                raise _busy()
            record = other["initial"]
            ctx.validate(record)
    except Exception:
        # A lost commit acknowledgement is safe: this cancellation uses only the
        # preparing generation. A successful commit cannot be revoked here.
        try:
            _cancel(ctx.storage, receipt, intent, version)
        except CLOUD_ERRORS:
            pass  # A crashed/unavailable writer is fenced when its preparation expires.
        raise
    if hasattr(ctx, "index_directory"):
        ctx.index_directory(record)
    created = ctx.write(record, "0")
    return ctx.public(record if created else ctx.read()[0]), created
