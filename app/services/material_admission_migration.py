"""Build a resumable source-version index of the journals accepted by older web revisions."""
from collections import defaultdict
import re
from uuid import UUID

from app.domain.rag_versions import VersionConflict, digest
from app.repositories.material_catalog import business_file
from app.services.material_upload_batches import UploadIssue


def migration_root(lib):
    return f"_monitor_uploads/v1/{lib.bu}/{lib.id}/admission-migration/v1"


def _shard(lib, path):
    # A folder page (including all its older generations) needs one indexed read.
    return f"{migration_root(lib)}/versions/{digest(path.rsplit('/', 1)[0])}.json"


def _checkpoint(lib):
    return f"{migration_root(lib)}/checkpoint.json"


def migration_ready(storage, lib):
    progress, _ = storage.receipt(_checkpoint(lib))
    return isinstance(progress, dict) and progress.get("state") == "completed"


def _valid_owner(pair):
    if not isinstance(pair, list) or len(pair) != 2:
        return False
    owner, batch = pair
    if not isinstance(owner, str) or not re.fullmatch(r"[a-f0-9]{64}", owner) or not isinstance(batch, str):
        return False
    try:
        return str(UUID(batch)) == batch
    except ValueError:
        return False


def migrated_versions(storage, lib, sources, *, require_complete=False):
    if require_complete and not migration_ready(storage, lib):
        raise UploadIssue(503, "旧受付を照合しています。この資料庫の確認が終わってから登録してください。")
    requested = defaultdict(dict)
    for source in sources:
        for generation in (source["generation"], "*"):
            key = digest([source["path"], generation])
            requested[_shard(lib, source["path"])][key] = (source["path"], generation == "*")
    found, uncertain_paths = defaultdict(set), set()
    for shard, keys in requested.items():
        stored, _ = storage.receipt(shard)
        if stored is not None and not isinstance(stored, dict):
            uncertain_paths.update(path for path, _ in keys.values())
            continue
        for key, (path, uncertain) in keys.items():
            if stored and key in stored:
                owners = stored[key]
                if not isinstance(owners, list) or not owners or not all(map(_valid_owner, owners)):
                    uncertain_paths.add(path)
                    continue
                found[path].update(tuple(pair) for pair in owners)
                if uncertain:
                    uncertain_paths.add(path)
    return dict(found), uncertain_paths


def migrated_owners(storage, lib, sources, *, require_complete=False):
    return migrated_versions(storage, lib, sources, require_complete=require_complete)[0]


def _references(storage, lib, name, record):
    """Old workers can act only on these scoped paths. Retain a path-only blocker
    when a journal identifies a source but cannot prove which version it uses."""
    entries = record.get("entries")
    if not isinstance(entries, dict):
        return [], True
    bucket = f"gs://{lib.bucket}/"
    found, invalid = [], False
    uploads = {}
    if record.get("kind") != "existing_originals":
        try:
            batch, _ = storage.receipt(name.replace("/registrations/", "/batches/"))
        except ValueError:
            batch, invalid = None, True
        if isinstance(batch, dict) and batch.get("mode") == "replace":
            return [], False  # Replacement has its own plan and path locks.
        items = batch.get("files") if isinstance(batch, dict) else None
        uploads = {i["fileId"]: i for i in (items if isinstance(items, list) else [])
                   if isinstance(i, dict) and isinstance(i.get("fileId"), str)}
    for key, f in entries.items():
        if not isinstance(f, dict):
            invalid = True
            continue
        if f.get("status") == "blocked":
            continue
        path, generation = f.get("path"), f.get("generation")
        if not path:
            item = uploads.get(key, {})
            path, generation = item.get("targetPath"), item.get("generation") or generation
            row = f.get("row")
            if not path and isinstance(row, dict) and isinstance(row.get("content"), dict):
                uri = row["content"].get("uri")
                if isinstance(uri, str) and uri.startswith(bucket):
                    path = uri[len(bucket):]
                    metadata = row.get("structData")
                    if not generation and isinstance(metadata, dict):
                        generation = metadata.get("source_generation")
        if not isinstance(path, str) or not business_file(lib, path):
            invalid = True
            continue
        if not isinstance(generation, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", generation):
            generation, invalid = "*", True
        found.append((path, generation))
    return found, invalid


def _merge(storage, lib, groups):
    for shard, additions in groups.items():
        for _ in range(8):
            prior, version = storage.receipt(shard)
            merged = dict(prior or {})
            for key, owners in additions.items():
                merged[key] = sorted(set(tuple(p) for p in merged.get(key, [])) | owners)
                merged[key] = [list(p) for p in merged[key]]
            if merged == prior or storage.save_receipt(shard, merged, version, {}):
                break
        else:
            raise UploadIssue(503, "旧受付の索引を更新中です。同じ手順で再開してください。")


def migrate(storage, lib, *, max_pages=20, page_size=250):
    if max_pages < 1 or not 1 <= page_size <= 1000:
        raise ValueError("invalid migration page limits")
    root = f"_monitor_uploads/v1/{lib.bu}/{lib.id}/"
    journal = re.compile(re.escape(root) + r"([0-9a-f]{64})/registrations/([0-9a-f-]{36})\.json")
    for _ in range(max_pages):
        progress, version = storage.receipt(_checkpoint(lib))
        if progress and progress["state"] == "completed":
            return progress
        state = progress or {"state":"scanning", "cursor":"", "pages":0, "journals":0, "invalid":0}
        names, token = storage.registration_page(lib, state["cursor"], page_size)
        if token and token == state["cursor"]:
            raise VersionConflict("旧受付一覧の続きのページを確認できません。")
        groups, journals, invalid = defaultdict(lambda: defaultdict(set)), 0, 0
        for name in names:
            match = journal.fullmatch(name)
            if not match:
                continue
            owner, batch = match.groups()
            try:
                if str(UUID(batch)) != batch:
                    continue
                record, _ = storage.receipt(name)
            except ValueError:
                record = None  # Invalid JSON cannot be executed as a registration journal.
            if isinstance(record, dict) and record.get("admissionVersion") == 1:
                continue
            journals += 1
            keys, bad = _references(storage, lib, name, record) if isinstance(record, dict) else ([], True)
            for path, generation in keys:
                groups[_shard(lib, path)][digest([path, generation])].add((owner, batch))
            if bad:
                invalid += 1
                note = {"receipt": name, "knownVersions": len(keys)}
                storage.save_receipt(f"{migration_root(lib)}/review/{owner}-{batch}.json", note, "0", {})
        _merge(storage, lib, groups)
        updated = {"state": "scanning" if token else "completed", "cursor": token,
                   "pages": state["pages"]+1, "journals":state["journals"]+journals, "invalid": state["invalid"]+invalid}
        if storage.save_receipt(_checkpoint(lib), updated, version, {}) and not token:
            return updated
    return storage.receipt(_checkpoint(lib))[0]
