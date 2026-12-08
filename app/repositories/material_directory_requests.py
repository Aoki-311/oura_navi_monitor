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


def deletion_prefix(lib, folder, path=None):
    prefix = f"_monitor_uploads/v1/{lib.bu}/{lib.id}/folder-deletions/{digest(folder)}/"
    return prefix + digest(path) + "/" if path else prefix


def deletion_pointer(lib, owner, operation, old, folder):
    path = old["path"]
    operation = str(UUID(str(operation)))
    name = deletion_prefix(lib, folder, path) + owner + "-" + operation + ".json"
    return name, {**old, "owner": owner, "operation": operation}


def deletion_folders(lib, path):
    # GCS virtual folders disappear when their last object is removed. Direct
    # ancestor locators keep that request reachable without scanning the BU.
    parts = path.split("/")
    if parts[0] != lib.folder:
        raise VersionConflict("対象資料庫の保存先と一致しません。")
    for depth in range(1, len(parts)):
        yield "/".join(parts[:depth])


def index_deletion(storage, lib, owner, operation, old):
    # Even without its source or index, an unfinished file must be discoverable
    # from an empty folder. A pointer on its own never authorizes work.
    for folder in deletion_folders(lib, old["path"]):
        name, identity = deletion_pointer(lib, owner, operation, old, folder)
        if not storage.save_receipt(name, identity, "0", identity):
            prior, _ = storage.receipt(name)
            if prior != identity:
                raise VersionConflict("削除受付とGCSバージョンが一致しません。")


def retire_deletion(storage, lib, owner, operation, old):
    # A settled locator proves there was a committed request. An orphaned
    # preparation does not. Both still require the actual scoped receipt.
    for folder in deletion_folders(lib, old["path"]):
        name, identity = deletion_pointer(lib, owner, operation, old, folder)
        prior, generation = storage.receipt(name)
        if prior is not None:
            if prior != identity:
                raise VersionConflict("削除受付の対象を照合できません。")
            storage.save_receipt(name, identity, generation, {**identity, "settled": True})


def deletion_locators(http, lib, folder, paths=None):
    from app.repositories.material_catalog import InventoryUnavailable, business_file
    from app.repositories.material_storage import MaterialStorage
    from app.domain.material_originals import GENERATION, DOCUMENT_ID

    storage = MaterialStorage(http, lib)
    result = {}
    # A row refresh reads only the selected paths. Folder navigation can find
    # missing descendants from these compact, folder-scoped locators.
    prefixes = [deletion_prefix(lib, folder)] if paths is None else [deletion_prefix(lib, folder, path) for path in paths]
    for prefix in prefixes:
        params = {"prefix": prefix, "maxResults": 1000, "fields": "items(name,metadata),nextPageToken"}
        seen = set()
        while True:
            reply = http.get(storage.root, params=params, timeout=(3, 8))
            reply.raise_for_status()
            page = reply.json()
            for obj in page.get("items", []):
                try:
                    locator = storage._unpack(obj["metadata"]["monitor-summary"])
                    path, owner = locator["path"], locator["owner"]
                    if (not business_file(lib, path) or not path.startswith(folder + "/")
                            or not re.fullmatch("[0-9a-f]{64}", owner) or not GENERATION.fullmatch(locator["generation"])
                            or not DOCUMENT_ID.fullmatch(locator["docId"])
                            or deletion_pointer(lib, owner, locator["operation"], locator, folder)[0] != obj["name"]
                            or (paths is not None and path not in paths)):
                        raise ValueError
                except (ValueError, TypeError, KeyError, AttributeError) as exc:
                    raise InventoryUnavailable("削除受付の保存先を照合できません。") from exc
                result.setdefault(path, []).append(locator)
            token = page.get("nextPageToken")
            if not token:
                break
            if token in seen:
                raise InventoryUnavailable("削除受付の一覧を最後まで確認できません。")
            seen.add(token)
            params["pageToken"] = token
    return result


def delete_facts(http, lib, owner, operation):
    from app.repositories.material_mutations import MutationCloud
    from app.services.material_mutations import MaterialMutations
    from app.services.material_upload_batches import StoredOwner

    cloud = MutationCloud(http, lib)
    record, _ = MaterialMutations().read(cloud, lib, StoredOwner(owner), operation)
    if not record or record["action"] != "delete":
        return {}
    return {entry["old"]["path"]: entry for entry in record["files"]}


def deletion_view(cloud, lib, entry):
    from app.domain.rag_versions import SearchObservationPending
    from app.repositories.material_catalog import CLOUD_ERRORS
    from app.services.material_mutations import row_status
    from app.services.material_registration_status import observation_cursor

    old = entry["old"]
    state = {"stage": entry["stage"], "status": row_status(entry), "error": entry.get("error", "")}
    if entry.get("errorKind"):
        state["errorKind"] = entry["errorKind"]
    if entry["stage"] == "completed":
        with observation_cursor((lib.id, "deleted", old["path"], old["generation"], old["docId"]),
                                entry.get("oldSearchCursor")) as cursor:
            try:
                state.update(cloud.delete_observation(entry, cursor) or {})
            except (SearchObservationPending, *CLOUD_ERRORS):
                state.update(stage="verifying_absence", status="running", error="", observationOnly=True)
            except VersionConflict as exc:
                state.update(stage="verifying_absence", status="failed", error=str(exc), errorKind="delete_conflict",
                             observationOnly=True)
    return state


def deletion_status(old, view, source_present):
    return {"registrationStatus": "review" if view["status"] == "failed" else "waiting",
            "mutationAction": "delete", "mutationStage": view["stage"], "mutationStatus": view["status"],
            "approvedDocumentId": old["docId"], "approvedGeneration": old["generation"],
            "sourceStatus": "present" if source_present else "missing",
            "reasonCode": view.get("errorKind") or "delete_in_progress", "reason": view.get("error") or "",
            "retryable": view["status"] != "failed", "documentId": None, "docIds": []}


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
        batch = (marker.get("existingBatch") or marker.get("uploadRegistration")
                 or marker.get("uploadBatch") or marker.get("operationId"))
        if batch:
            keys.add((marker["owner"], batch))
    return keys


def receipt_files(http, lib, owner, batch):
    from app.repositories.material_registration import RegistrationCloud
    from app.services.existing_material_registrations import KIND, ExistingRegistration, file_registration_released
    from app.services.material_registrations import PER_FILE, RegistrationContext, UploadedFiles, upload_path_released
    from app.services.material_registration_status import approved_manifest_version, approved_row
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
            return replacement_files(http, lib, actor, batch)
    if record.get("kind") == KIND:
        ctx = ExistingRegistration(lib, actor, batch, cloud)
    else:
        ctx = RegistrationContext(lib, actor, batch, cloud)
        if ctx.mode != "add":
            return {}
        if record.get("kind") == PER_FILE:
            ctx = UploadedFiles(ctx)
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
            "reason_code": f.get("reasonCode"),
            "recovery_note": f.get("recoveryNote"),
            "approved_row": approved_row(ctx, record, key),
            "manifest_version": approved_manifest_version(ctx, record, key),
            "search_cursor": record["entries"][key].get("searchCursor"),
        }
    return files


def replacement_files(http, lib, actor, batch):
    """Bind a folder observation to the installed generation of a reviewed replacement."""
    from app.repositories.material_mutations import MutationCloud
    from app.services.material_mutations import MaterialMutations, REPAIR_STAGES, review_token

    cloud = MutationCloud(http, lib)
    service = MaterialMutations()
    record, _ = service.read(cloud, lib, actor, batch)
    if not record:
        return {}
    facts = {}
    if record["action"] == "delete":
        # A pre-upgrade worker may still own an exact path reservation but
        # have no folder locator. Its current receipt also blocks registration.
        for entry in record["files"]:
            old = entry["old"]
            view = deletion_view(cloud, lib, entry)
            if view["status"] in {"completed", "restored"}:
                continue
            fact = {"active": True, "deletion": deletion_status(old, view, True)}
            facts[(old["path"], old["generation"])] = facts[(old["path"], None)] = fact
        return facts
    for entry in record["files"]:
        frozen = entry.get("frozen")
        if not frozen or not frozen.get("metadataReview") or entry.get("approved") != review_token(record, entry):
            continue
        if entry["stage"] in REPAIR_STAGES:
            # Both paths stay attached to this request while recovery is running.
            # The old path can retain its original generation throughout a rename.
            progress = {"active": True, "restore_progress": entry}
            for path in {entry["old"]["path"], frozen["staged"]["targetPath"]}:
                facts[(path, None)] = progress
            continue
        restored = entry.get("restoredOld")
        if restored and entry["stage"] == "restored":
            facts[(restored["path"], restored["generation"])] = {
                "restoration": (frozen, restored), "restoration_stage": entry["stage"],
                "restoration_entry": entry,
                "preserved": bool(entry.get("keptCurrentOriginal")),
                "new_search_cursor": entry.get("newSearchCursor"), "old_search_cursor": entry.get("oldSearchCursor"),
                "active": entry["stage"] != "restored",
            }
            continue
        row = frozen["newRow"]
        gen = entry.get("installedGeneration")
        if not gen:
            # The object and its immutable installation receipt can predate the
            # worker's progress save, including on receipts from older releases.
            installation, _ = cloud.storage.receipt(frozen["archive"] + "/installed.json")
            if installation and installation.get("id") == row["id"]:
                gen = installation["generation"]
            elif entry["stage"] == "promoting" and not installation:
                # A restart can fall between installing the bytes and recording
                # their generation. Match the staging object's checksums too.
                gen = cloud._own_source(frozen)
            if not gen:
                continue
        error = entry.get("error")
        status = "failed" if error else ("verified" if entry["stage"] == "completed" else "verifying")
        facts[(frozen["staged"]["targetPath"], gen)] = {
            "active": status == "verifying", "status": status, "reason": error or "",
            "approved_row": row, "previous_id": frozen["old"]["docId"],
            "search_cursor": entry.get("newSearchCursor"),
            "replacement_entry": entry,
        }
        if entry["stage"] in {"submitting", "awaiting_import", "verifying_new", "awaiting_restore", "restoring_source"}:
            # A different generation at this path belongs to neither the approved
            # candidate nor this receipt. Keep it unselectable while the worker settles.
            facts[(frozen["staged"]["targetPath"], None)] = {"changed_during_import": entry["stage"], "active": True}
    return facts


def active_files(http, lib, owner, batch):
    return {key for key, value in receipt_files(http, lib, owner, batch).items() if value["active"]}
