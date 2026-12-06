"""Folder discovery and proven successors for approved material versions."""
import re
from uuid import UUID

from app.domain.material_originals import DOCUMENT_ID, GENERATION
from app.domain.rag_versions import VersionConflict, digest
from app.repositories.material_directory_requests import deletion_folders


def _root(lib):
    return f"_monitor_uploads/v1/{lib.bu}/{lib.id}"


def _save(storage, path, value):
    if not storage.save_receipt(path, value, "0", value) and storage.receipt(path)[0] != value:
        raise VersionConflict("資料の版と受付記録が一致しません。")


def _prefix(lib, folder):
    return f"{_root(lib)}/approved-folders/{digest(folder)}/"


def _link(lib, folder, value):
    return _prefix(lib, folder) + digest(value["path"]) + "/" + digest([value["path"], value["generation"], value["owner"], value["operation"]]) + ".json"


def index_output(storage, lib, owner, operation, path, generation):
    value = {"owner": owner, "operation": str(UUID(str(operation))), "path": path, "generation": generation}
    for folder in deletion_folders(lib, path):
        _save(storage, _link(lib, folder, value), value)


def folder_outputs(storage, lib, folder, path=None):
    from app.repositories.material_catalog import business_file

    prefix = _prefix(lib, folder) + (digest(path) + "/" if path else "")
    params = {"prefix": prefix, "maxResults": 1000, "fields": "items(name,metadata),nextPageToken"}
    seen = set()
    while True:
        response = storage.http.get(storage.root, params=params, timeout=(3, 8))
        response.raise_for_status()
        page = response.json()
        for item in page.get("items", []):
            value = storage._unpack(item["metadata"]["monitor-summary"])
            if (not re.fullmatch("[0-9a-f]{64}", value["owner"])
                    or str(UUID(value["operation"])) != value["operation"]
                    or not GENERATION.fullmatch(value["generation"])
                    or (path and value["path"] != path) or not business_file(lib, value["path"]) or not value["path"].startswith(folder + "/")
                    or _link(lib, folder, value) != item["name"]):
                raise VersionConflict("資料の保存場所と受付記録を照合できません。")
            yield value
        token = page.get("nextPageToken")
        if not token:
            return
        if token in seen:
            raise VersionConflict("資料の受付記録を最後まで確認できません。")
        seen.add(token)
        params["pageToken"] = token


def consumed_versions(storage, entry):
    f = entry.get("frozen")
    if not f or entry.get("error"):
        return []
    if entry["stage"] == "completed":
        return [entry["old"]]
    if entry["stage"] != "restored" or not entry.get("uploaded"):
        return []
    old, retained = entry["old"], entry["restoredOld"]
    installed = entry.get("installedGeneration")
    if not installed and f.get("archive"):
        proof, _ = storage.receipt(f["archive"] + "/installed.json")
        if proof and proof.get("id") == f["newRow"]["id"]:
            installed = proof.get("generation")
    if not installed:
        return []
    target = f["staged"]["targetPath"]
    withdrawn = {"path": target, "generation": installed, "docId": f["newRow"]["id"]}
    versions = [withdrawn]
    if old["generation"] != retained["generation"] and not entry.get("keptCurrentOriginal"):
        if target == old["path"]:
            versions.append(old)  # The conditional, in-place installation replaced the approved generation.
        else:
            retirement, _ = storage.receipt(f["archive"] + "/retired-source.json")
            approved = {"old": old, "metageneration": f["oldMetageneration"], "successorId": withdrawn["docId"]}
            if retirement == {"source": approved, "outcome": "acknowledged"}:
                versions.append(old)
    return versions


def _retirement_path(lib, identity):
    return f"{_root(lib)}/retired-versions/{digest(identity)}.json"


def record_retirement(storage, lib, record, entry, owner):
    settlements = {}
    for identity in consumed_versions(storage, entry):
        marker = {"identity": identity, "owner": owner, "operation": record["operationId"], "fileId": entry["fileId"]}
        _save(storage, _retirement_path(lib, identity), marker)
        settlements[digest(identity)] = digest([record["binding"], marker])
    return settlements


def retired_by(storage, lib, identity):
    """A locator alone never proves that a later request actually committed."""
    from app.services.material_upload_batches import StoredOwner, paths

    marker, _ = storage.receipt(_retirement_path(lib, identity))
    if not marker:
        return None
    if (not isinstance(marker, dict) or marker.get("identity") != identity or not DOCUMENT_ID.fullmatch(identity["docId"])
            or not re.fullmatch("[0-9a-f]{64}", marker.get("owner", ""))):
        raise VersionConflict("後続の受付と対象の版を照合できません。")
    try:
        operation = str(UUID(marker["operation"]))
    except (AttributeError, ValueError, TypeError, KeyError) as exc:
        raise VersionConflict("後続の受付番号を照合できません。") from exc
    base = paths(lib, StoredOwner(marker["owner"]))
    record, _ = storage.receipt(f"{base}/mutations/{operation}.json")
    if not record:
        return None
    if (not isinstance(record, dict) or not isinstance(record.get("plan"), dict)
            or not isinstance(record.get("settledEditions", {}), dict) or record.get("library") != lib.id or record.get("bu") != lib.bu or record.get("operationId") != operation
            or record.get("binding") != digest([base, record.get("plan")])):
        raise VersionConflict("後続の受付の保存先または内容が一致しません。")
    # The worker publishes this binding atomically with the terminal row. It survives
    # a correction that starts a new attempt for the same row in the same request.
    plan = record.get("plan") or {}
    if (plan.get("operationId") != operation
            or not isinstance(plan.get("items"), list) or not marker.get("fileId")
            or not any(isinstance(item, dict) and item.get("fileId") == marker["fileId"] for item in plan["items"])):
        raise VersionConflict("後続の受付に対象の資料がありません。")
    settled = record.get("settledEditions", {}).get(digest(identity))
    return operation if settled == digest([record["binding"], marker]) else None


def fact_document_id(fact):
    row = fact.get("approved_row")
    if row:
        return row["id"]
    restored = fact.get("restoration")
    return restored[1]["docId"] if restored else None


def changed_output_state(generation, doc_id, *, present):
    return {"registrationStatus": "review", "reasonCode": "identity_conflict", "retryable": False,
            "reason": "登録対象の原本が変更されています。現在の資料を確認してください。",
            "sourceStatus": "present" if present else "missing", "documentId": None, "docIds": [],
            "approvedGeneration": generation, "approvedDocumentId": doc_id}


def output_reviews(catalog, lib, folder, rows, folders, *, missing=None, changed=(), inventory=None):
    """Keep a missing accepted output visible without listing an entire bucket or datastore."""
    from app.repositories.material_catalog import CLOUD_ERRORS
    from app.repositories.material_directory_requests import receipt_files
    from app.repositories.material_storage import MaterialStorage

    listed = {row["path"]: row for row in rows}
    children = {item["path"] for item in folders}
    reviewed = set()
    with catalog.sessions() as http:
        storage = MaterialStorage(http, lib)
        links = (folder_outputs(storage, lib, folder) if missing is None else
                 (link for path in (*missing, *changed) for link in folder_outputs(storage, lib, folder, path)))
        journals = {}
        current = {}
        for link in links:
            path, generation = link["path"], link["generation"]
            child, sep, _ = path[len(folder) + 1:].partition("/")
            subfolder = folder + "/" + child if sep else ""
            source = listed.get(path)
            if path in reviewed or subfolder in children or (source and source["generation"] == generation):
                continue
            if not source and missing is None:
                if inventory is not None and path in inventory.sources:
                    continue  # The generation is present on a different page of this listing.
                if path not in current:
                    current[path] = storage.metadata(path)
                if current[path] is not None:
                    continue  # A real object belongs on its own directory page.
            key = link["owner"], link["operation"]
            doc_id = None
            indeterminate = False
            try:
                if key not in journals:
                    journals[key] = receipt_files(http, lib, *key)
                fact = journals[key].get((path, generation))
                if not fact:
                    continue  # Abandoned preparation or restored edition.
                doc_id = fact_document_id(fact)
                if not doc_id or retired_by(storage, lib, {"path": path, "generation": generation, "docId": doc_id}):
                    continue
            except (ValueError, KeyError, TypeError, *CLOUD_ERRORS):
                indeterminate = True  # A broken receipt blocks its own row, not its neighbours.
            if subfolder:
                folders.append({"name": child, "path": subfolder})
                children.add(subfolder)
                continue
            if source is None:
                source = {"name": path.rsplit("/", 1)[-1], "path": path, "uri": f"gs://{lib.bucket}/{path}",
                          "size": None, "generation": generation}
                rows.append(source)
                if missing is not None and path in missing:
                    missing.remove(path)
            source.update(changed_output_state(generation, doc_id, present=path in listed))
            if indeterminate:
                source.update(reasonCode="receipt_unavailable", reason="この資料の受付記録を照合できません。元の受付をご確認ください。")
            reviewed.add(path)
