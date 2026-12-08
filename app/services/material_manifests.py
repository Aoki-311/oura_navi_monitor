"""Build the documents consumed by Vertex AI Search metadata imports."""
from pathlib import PurePosixPath
import re
from unicodedata import normalize
from urllib.parse import quote

from app.domain.material_paths import MISW_SHAREPOINT_PATH
from app.domain.production_rag.registry import production_registry
from app.domain.production_rag.wire import SourceOwnership, SourceProvenance
from app.domain.rag_versions import (
    LIBRARIES, MIME_TYPES, SHAREPOINT_HOST, SHAREPOINT_PATH, VersionConflict,
    canonical_lcs_document, compact_lcs_ownership, digest, replacement_metadata_supported,
)
from app.repositories.material_catalog import CATALOG, MaterialLibrary, business_file
from app.services.rag_uploads import manifest_bytes

def build_registration_row(lib: MaterialLibrary, item: dict, path: str, old_document: dict | None = None,
                           *, replacing_original=False, source_generation=None, legacy_ownership_fields=False) -> dict:
    """Use the verified upload's logical destination, never its private staging URI."""
    if CATALOG.get(lib.id) != lib or lib.bu not in {"lcs", "misw"}:
        raise VersionConflict("対象の資料庫を確認してください。")
    if (not isinstance(path, str) or path != item.get("targetPath") or not business_file(lib, path)
            or item.get("status") != "uploaded"):
        raise VersionConflict("アップロード済みの原本と登録先を確認してください。")
    filename = PurePosixPath(path).name
    mime = MIME_TYPES.get(PurePosixPath(filename).suffix.lower())
    checksum = item.get("sha256")
    if not mime or not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum):
        raise VersionConflict("原本の形式とチェックサムを確認してください。")

    old = item.get("old")
    if old is not None:
        if (not isinstance(old_document, dict) or not isinstance(old, dict)
                or not replacement_metadata_supported(old_document, allowed_self_parent=old.get("docId"))
                or old_document.get("id") != old.get("docId")
                or not business_file(lib, old["path"])
                or (old_document.get("content") or {}).get("uri") != f"gs://{lib.bucket}/{old['path']}"):
            raise VersionConflict("旧資料の文書ID・保存先・閲覧設定を確認してください。")
        # SharePoint paths are case-insensitive and the old URI still serves readers.
        if not replacing_original and normalize("NFC", old["path"]).casefold() == normalize("NFC", path).casefold():
            raise VersionConflict("旧版と同じファイル名です。旧版を残して登録するには、新版を別名で用意してください。")
    elif old_document is not None:
        raise VersionConflict("新規追加の資料に旧版は指定できません。")

    uri = f"gs://{lib.bucket}/{path}"
    doc_id = "v-" + digest([lib.id, path, checksum])[:40]
    if old is not None and doc_id == old["docId"]:
        raise VersionConflict("旧版と新版の文書IDが同じです。原本を確認してください。")
    prefix = SHAREPOINT_PATH if lib.bu == "lcs" else MISW_SHAREPOINT_PATH
    url = "https://" + SHAREPOINT_HOST + quote(prefix + path, safe="/")
    metadata = {
        "title": filename, "source_filename": filename, "url": url, "source_url": url,
        "content_sha256": checksum, "space_id": lib.bu,
    }
    if source_generation is not None:
        if not re.fullmatch(r"[1-9][0-9]{0,19}", str(source_generation)):
            raise VersionConflict("GCSバージョンを確認してください。")
        metadata["source_generation"] = str(source_generation)
    row = {"id": doc_id, "content": {"uri": uri, "mimeType": mime}, "structData": metadata}
    if lib.bu == "misw":
        # This scope and exact (not NFC-rewritten) GCS/SharePoint path are
        # checked by the MisW reader's governed manifest loader.
        metadata.update(source_scope="misw_" + lib.folder.lower(), business_domain_label="MisW")
        return row

    reader = LIBRARIES[lib.id]
    provenance = SourceProvenance(source_id=doc_id, doc_id=doc_id, source_scope=reader.scope,
                                  title=filename, uri=uri, lineage=("monitor_material_registration",))
    ownership = SourceOwnership(provenance=provenance, registry_ref=production_registry().snapshot,
                                resolution_reason="blank_product_scope")
    envelope = ownership.to_transport_dict()
    metadata.update(rag_alias=reader.alias, source_scope=reader.scope, source_relative_path=path,
                    source_ownership=envelope if legacy_ownership_fields else compact_lcs_ownership(envelope))
    # Neither an upload nor selection of a previous edition certifies a
    # product, indication, classification, publication date or edition label.
    return reader.validate_document(row, doc_id)


def encode_registration_manifest(rows: list[dict]) -> bytes:
    if not rows:
        raise VersionConflict("RAG検索に登録する資料がありません。")
    if len({(row["structData"]["space_id"], row["structData"]["source_scope"]) for row in rows}) != 1:
        raise VersionConflict("資料庫ごとに登録するファイルを分けてください。")
    if len({row["id"] for row in rows}) != len(rows) or len({row["content"]["uri"] for row in rows}) != len(rows):
        raise VersionConflict("同じ文書IDまたは原本が複数回指定されています。")
    return b"".join(manifest_bytes(row) for row in rows)


def matches_confirmed_row(current, frozen):
    """Check older upload receipts without regenerating their frozen manifest bytes."""
    current = canonical_lcs_document(current)
    frozen = canonical_lcs_document(frozen)
    if current == frozen:
        return True
    metadata = current["structData"]
    return ("source_generation" in metadata and "source_generation" not in frozen["structData"]
            and {**current, "structData": {k:v for k,v in metadata.items() if k != "source_generation"}} == frozen)
