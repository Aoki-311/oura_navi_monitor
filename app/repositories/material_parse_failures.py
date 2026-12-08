"""File-specific Vertex failures that may precede the document's appearance in the index."""
from datetime import datetime
from pathlib import PurePosixPath
import re

from app.domain.rag_diagnostics import parse_failure_guidance
from app.domain.rag_versions import MIME_TYPES, VersionConflict, digest


def _directory(lib, path):
    folder_key = digest(path.rsplit("/", 1)[0])
    return f"_monitor_uploads/v1/{lib.bu}/{lib.id}/parse-failures/{folder_key}/"


def _key(path, generation):
    return digest([path, generation]) + ".json"


def record_parse_failure(storage, lib, path, generation, row, *, failed_at=None):
    metadata = row["structData"]
    sha = metadata.get("content_sha256", "")
    doc_id = "v-" + digest([lib.id, path, sha])[:40]
    if (not path.startswith(lib.folder + "/") or not isinstance(generation, str)
            or not re.fullmatch(r"[1-9][0-9]{0,19}", generation)
            or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha) or row["id"] != doc_id
            or row["content"].get("uri") != f"gs://{lib.bucket}/{path}"
            or metadata.get("space_id", lib.bu) != lib.bu
            or metadata.get("source_generation", generation) != generation):
        raise VersionConflict("解析結果とGCSバージョンを照合できません。")
    key = _key(path, generation)
    identity = {"sourceKey": key, "documentId": doc_id, "sha256": sha}
    marker = {**identity, "failedAt": failed_at if _time(failed_at) else ""}
    name = _directory(lib, path) + key
    for _ in range(4):
        current, version = storage.receipt(name)
        if current is not None:
            if not isinstance(current, dict) or any(current.get(k) != v for k, v in identity.items()):
                raise VersionConflict("保存済みの解析結果とGCSバージョンが一致しません。")
            updated, previous = _time(marker["failedAt"]), _time(current.get("failedAt"))
            if not updated or (previous and previous >= updated):
                return
        if storage.save_receipt(name, marker, version, marker):
            return
    from app.repositories.material_catalog import InventoryUnavailable
    raise InventoryUnavailable("concurrent updates to a file's parse status")


def _time(value):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp if stamp.tzinfo else None
    except (AttributeError, ValueError):
        return None


def read_parse_failures(http, lib, rows):
    """One metadata-only listing per selected folder, including when it has no failures."""
    from app.repositories.material_storage import MaterialStorage

    url = f"https://storage.googleapis.com/storage/v1/b/{lib.bucket}/o"
    folders = {}
    for row in rows:
        keys = folders.setdefault(_directory(lib, row["path"]), {})
        keys[_key(row["path"], row["generation"])] = row
    failures = {}
    for prefix, wanted in folders.items():
        params = {"prefix": prefix, "fields": "items(name,metadata,timeCreated),nextPageToken", "maxResults": 1000}
        seen = set()
        while True:
            response = http.get(url, params=params, timeout=(3, 8))
            response.raise_for_status()
            page = response.json()
            for obj in page.get("items", []):
                name = obj["name"]
                key = name.removeprefix(prefix)
                if not name.startswith(prefix) or key not in wanted:
                    continue
                row = wanted[key]
                try:
                    marker = MaterialStorage._unpack(obj["metadata"]["monitor-summary"])
                    sha = marker["sha256"]
                except (ValueError, KeyError, TypeError):
                    failures[row["path"]] = None
                    continue
                doc_id = "v-" + digest([lib.id, row["path"], sha])[:40]
                if (not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha) or marker.get("sourceKey") != key
                        or marker.get("documentId") != doc_id):
                    failures[row["path"]] = None
                    continue
                failures[row["path"]] = (doc_id, sha, _time(marker.get("failedAt")) or _time(obj.get("timeCreated")))
            token = page.get("nextPageToken")
            if not token:
                break
            if token in seen:
                raise VersionConflict("原本の解析結果を最後まで確認できません。")
            seen.add(token)
            params["pageToken"] = token
    return failures


def apply_parse_failure(row, index, failure):
    if failure is None:
        row.update(registrationStatus="review", reason="保存済みの解析結果とGCSバージョンを照合できません。")
        return
    doc_id, sha, failed_at = failure
    if row["registrationStatus"] == "registered":
        if row["documentId"] != doc_id:
            return
        evidence = index.documents[doc_id]
        if evidence.checksum != sha:
            row.update(registrationStatus="review", reason="検索登録の内容と解析時の原本が一致しません。登録先を確認してください。")
            return
        indexed_at = _time(evidence.index_time)
        if failed_at and indexed_at and indexed_at > failed_at:
            return  # This exact document was successfully indexed after the stored failure.
    elif row["registrationStatus"] != "eligible":
        return
    row.update(registrationStatus="failed", reasonCode="parse_failure",
               reason=parse_failure_guidance(MIME_TYPES.get(PurePosixPath(row["path"]).suffix.lower())))
