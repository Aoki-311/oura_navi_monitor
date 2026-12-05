"""Version-bound pointers from a folder to the authoritative registration receipts.

Write a pointer before publishing consent. An interrupted write can leave only a
pointer, never a pending registration. Readers require the actual scoped receipt.
"""
from uuid import UUID
from time import monotonic
import re

from app.domain.material_paths import path_reservation
from app.domain.rag_versions import VersionConflict, digest


def version_prefix(lib, path, generation):
    return f"_monitor_uploads/v1/{lib.bu}/{lib.id}/folder-registrations/{digest([path, generation])}/"


def index_existing_consent(storage, lib, owner, batch, source):
    # A new pointer never masks a prior/concurrent request. GCS scope includes
    # the exact source version so unrelated folder history is never scanned.
    prefix = version_prefix(lib, source["path"], source["generation"])
    name = prefix + owner + "-" + batch + ".json"
    identity = {"path": source["path"], "generation": source["generation"]}
    if not storage.save_receipt(name, identity, "0", {}):
        prior, _ = storage.receipt(name)
        if prior != identity:
            raise VersionConflict("登録受付の原本または版が一致しません。登録内容を確認してください。")


def receipt_pointers(http, lib, row, tags, deadline):
    from app.repositories.material_storage import MaterialStorage

    storage = MaterialStorage(http, lib)
    prefix = version_prefix(lib, row["path"], row["generation"])
    params = {"prefix": prefix, "maxResults": 1000, "fields": "items(name),nextPageToken"}
    keys, seen_pages = set(), set()
    while True:
        reply = http.get(storage.root, params=params, timeout=(3, 5))
        reply.raise_for_status()
        page = reply.json()
        for obj in page.get("items", []):
            name = obj["name"]
            match = re.fullmatch(r"([a-f0-9]{64})-([a-f0-9-]{36})\.json", name.removeprefix(prefix))
            if not name.startswith(prefix) or not match or str(UUID(match[2])) != match[2]:
                raise ValueError("invalid registration pointer")
            keys.add((match[1], match[2]))
        token = page.get("nextPageToken")
        if not token:
            break
        if token in seen_pages or monotonic() >= deadline:
            raise VersionConflict("この版の登録履歴を最後まで確認できません。")
        seen_pages.add(token)
        params["pageToken"] = token

    # Ordinary uploads already have an immutable upload receipt. A pre-upgrade
    # existing-original Job has the path reservation instead of a version pointer.
    if tags.get("monitor-owner") and tags.get("monitor-batch"):
        owner, batch = tags["monitor-owner"], tags["monitor-batch"]
        if re.fullmatch(r"[0-9a-f]{64}", owner) and re.fullmatch(r"[0-9a-f-]{36}", batch):
            keys.add((owner, batch))
    marker_url = storage.object_url(path_reservation(lib, row["path"]))
    response = http.get(marker_url, params={"alt": "media"}, timeout=(3, 5))
    if response.status_code != 404:
        response.raise_for_status()
        marker = response.json()
        batch = marker.get("existingBatch") or marker.get("uploadRegistration") or marker.get("uploadBatch")
        if batch:
            keys.add((marker["owner"], batch))
    return keys


def receipt_files(http, lib, owner, batch):
    from app.repositories.material_registration import RegistrationCloud
    from app.services.existing_material_registrations import KIND, ExistingRegistration, file_registration_released
    from app.services.material_registrations import RegistrationContext, upload_path_released
    from app.services.material_registration_status import approved_row
    from app.services.material_upload_batches import StoredOwner, paths

    if str(UUID(batch)) != batch:
        raise ValueError("invalid registration batch")
    actor = StoredOwner(owner)
    cloud = RegistrationCloud(http, lib)
    record, _ = cloud.storage.receipt(f"{paths(lib, actor)}/registrations/{batch}.json")
    if record is None:
        from app.services.material_admission import recover_committed
        record = recover_committed(cloud, lib, actor, batch, publish=False)
        if record is None:
            return {}  # The directory pointer alone is not consent.
    if record.get("kind") == KIND:
        ctx = ExistingRegistration(lib, actor, batch, cloud)
    else:
        ctx = RegistrationContext(lib, actor, batch, cloud)
        if ctx.mode != "add":
            return {}
    ctx.validate(record)
    view = ctx.public(record)
    files = {}
    for f in view["files"]:
        key = f["fileId"]
        if f["status"] == "blocked":
            continue
        # A failed request may still own a submitted import or an object hold.
        # Use the worker's release rule before offering another registration.
        released = (file_registration_released(record["entries"][key]) if record.get("kind") == KIND
                    else upload_path_released(record, key))
        generation = f.get("generation") or ctx.items[f["fileId"]]["generation"]
        failed = f["status"] == "failed" or view["state"] == "failed" and f["status"] != "verified"
        files[(f["path"], generation)] = {
            "active": not released and f["status"] != "verified",
            "status": "failed" if failed else f["status"],
            "reason": f.get("error") or (view.get("error") if failed else "") or "",
            "approved_row": approved_row(ctx, record, key),
            "search_cursor": record["entries"][key].get("searchCursor"),
        }
    return files


def active_files(http, lib, owner, batch):
    return {key for key, value in receipt_files(http, lib, owner, batch).items() if value["active"]}
