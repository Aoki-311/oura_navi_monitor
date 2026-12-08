"""Production libraries and the immutable input contract for one document change."""
from dataclasses import dataclass
from hashlib import sha256
import json
import math
from pathlib import PurePosixPath
import re
import unicodedata
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .production_rag.registry import edition_registry, production_registry
from .production_rag.wire import EntityRegistrySnapshot, SourceOwnershipError, validate_source_ownership_preflight

SEARCH_PROJECT_NUMBER = "944550244370"
SHAREPOINT_PATH = "/sites/Teams-00482/Shared Documents/lcs-rag-data/"
SHAREPOINT_HOST = "365terumo.sharepoint.com"
# backend/metadata/manifest_generator.py at the reviewed reader release.
MIME_TYPES = {
    ".pdf": "application/pdf", ".txt": "text/plain",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


class VersionConflict(ValueError):
    """The operation cannot safely advance with the current evidence."""


class DocumentParseFailure(VersionConflict):
    """Vertex could not parse the exact approved document."""


class VersionPending(VersionConflict):
    """A transient operation or lease is still in progress."""


class SearchObservationPending(VersionPending):
    """The current search response cannot establish whether the exact ID is visible."""

    # Older receipts persisted these search observations as permanent document conflicts.
    INCOMPLETE = "検索結果の全ページを確認できません"
    TIME_LIMIT = "検索結果の全ページを時間内に確認できませんでした。"
    NO_ID = "検索結果の文書 ID が不明または矛盾しています"
    BAD_FORMAT = "検索結果の形式を照合できません"
    OLD_REASONS = frozenset((INCOMPLETE, TIME_LIMIT, NO_ID, BAD_FORMAT))


def stored_document_metadata(document):
    """Decode the importer's metadata, without substituting search-derived fields."""
    data = document.get("structData", {})
    if "jsonData" in document:
        try:
            if "structData" in document:
                raise ValueError("multiple metadata representations")
            data = json.loads(document["jsonData"])
        except (ValueError, TypeError) as exc:
            raise VersionConflict("索引の jsonData を照合できません") from exc
    if not isinstance(data, dict):
        raise VersionConflict("索引のメタデータを照合できません")
    return data


def replacement_metadata_supported(document, *, allowed_self_parent=None):
    # The three-field replacement manifest cannot carry document ACLs,
    # hierarchical parents, or a non-default indexing schema.
    parent = document.get("parentDocumentId")
    return ("aclInfo" not in document and (parent in (None, "") or parent == allowed_self_parent == document.get("id"))
            and document.get("schemaId") in (None, "", "default_schema"))


def checked_citation_link(url, folder_prefix, filename):
    """Require a direct document link within the same BU and library."""
    if not isinstance(url, str) or not url or url.strip() != url:
        raise VersionConflict("旧版の SharePoint リンクを確認してください。")
    try:
        link = urlsplit(url)
        path = unquote(link.path, errors="strict")
    except (TypeError, ValueError) as exc:
        raise VersionConflict("旧版の SharePoint リンクを確認してください。") from exc
    # A second layer of escapes makes the browser and destination disagree on the file path.
    if (link.scheme != "https" or link.netloc.lower() != SHAREPOINT_HOST or link.fragment
            or link.query not in ("", "web=1") or not path.startswith(folder_prefix)
            or re.search(r"%[0-9a-fA-F]{2}", path)
            or any(part in ("", ".", "..") for part in path[1:].split("/"))
            or "\\" in path or any(ord(ch) < 32 or ord(ch) == 127 for ch in url + path)
            or unicodedata.normalize("NFC", path.rsplit("/", 1)[-1]).casefold()
                != unicodedata.normalize("NFC", filename).casefold()):
        raise VersionConflict("旧版の SharePoint リンクが対象のライブラリまたはファイル名と一致しません。")
    return link


def ownership_status(row):
    """Public status of a validated manifest row; historic bindings are not current."""
    envelope = row["structData"].get("source_ownership")
    if envelope is None:
        return "legacy_missing"
    if not isinstance(envelope, dict):
        raise VersionConflict("source_ownership の形式が不正です")
    try:
        ref = EntityRegistrySnapshot.model_validate(envelope.get("registry_ref"))
    except ValidationError as exc:
        raise VersionConflict("source_ownership の登録版が不正です") from exc
    if ref == production_registry(historical=True).snapshot:
        return "legacy_registry"
    return envelope.get("resolution_status", "unresolved")


@dataclass(frozen=True)
class Library:
    id: str
    folder: str
    alias: str
    scope: str

    @property
    def bu(self):
        return "lcs"

    @property
    def bucket(self):
        return "lcs_rag_source"

    @property
    def resource(self):
        return f"projects/lcs-general/locations/global/collections/default_collection/dataStores/{self.id}"

    def object_name(self, uri):
        prefix = f"gs://{self.bucket}/"
        if not isinstance(uri, str) or not uri.startswith(prefix):
            raise VersionConflict("対象ライブラリの原文バケットを指定してください")
        name = uri[len(prefix):]
        if not name or any(part in ("", ".", "..") for part in name.split("/")) or any(ord(c) < 32 for c in name):
            raise VersionConflict("単一のオブジェクトを指定してください")
        return name

    def validate_document(self, row, expected_id, *, allow_legacy=False, replacement_citation=None,
                          inherited_ownership=None):
        if not isinstance(row, dict) or row.get("id") != expected_id:
            raise VersionConflict("manifest の文書 ID が一致しません")
        if set(row) != {"id", "content", "structData"}:
            raise VersionConflict("manifest の行は id / content / structData で指定してください")
        content, meta = row["content"], row["structData"]
        if not isinstance(content, dict) or not isinstance(meta, dict) or set(content) != {"uri", "mimeType"}:
            raise VersionConflict("manifest の content / structData を確認してください")
        name = self.object_name(content.get("uri"))
        if not name.startswith(self.folder + "/") or MIME_TYPES.get(PurePosixPath(name).suffix.lower(), "") != content["mimeType"] or not content["mimeType"]:
            raise VersionConflict("原文のフォルダまたは形式が一致しません")
        if meta.get("rag_alias") != self.alias or meta.get("source_scope") != self.scope:
            raise VersionConflict("manifest の rag_alias / source_scope が対象ライブラリと一致しません")
        if "content_sha256" in meta and not re.fullmatch(r"[0-9a-f]{64}", str(meta["content_sha256"])):
            raise VersionConflict("content_sha256 は SHA-256 の16進表記で指定してください")
        url, title = meta.get("url"), meta.get("title")
        if not isinstance(title, str) or not title.strip() or not isinstance(url, str):
            raise VersionConflict("引用用の SharePoint URL とタイトルが必要です")
        try:
            link = urlsplit(url)
        except ValueError as exc:
            raise VersionConflict("SharePoint URL が不正です") from exc
        if link.scheme != "https" or link.netloc.lower() != SHAREPOINT_HOST:
            raise VersionConflict("引用用の SharePoint URL とタイトルが必要です")
        def nfc(text):
            return unicodedata.normalize("NFC", text)

        if replacement_citation is not None:
            # Only the reviewed edition workflow may supply the exact URL it
            # derived from the indexed predecessor in this library.
            if url != replacement_citation:
                raise VersionConflict("承認対象の引用先と一致しません")
            checked_citation_link(url, SHAREPOINT_PATH + self.folder + "/", PurePosixPath(name).name)
        elif nfc(unquote(link.path)) != SHAREPOINT_PATH + nfc(name):
            raise VersionConflict("引用先と対象原文が一致しません")
        for key, expected in (("source_relative_path", name), ("source_filename", PurePosixPath(name).name), ("source_url", url)):
            if key in meta and (not isinstance(meta[key], str) or nfc(meta[key]) != nfc(expected)):
                raise VersionConflict(f"{key} が対象原文と一致しません")

        if allow_legacy and "source_ownership" not in meta:
            return row
        registry = production_registry(historical=allow_legacy and ownership_status(row) == "legacy_registry")
        if inherited_ownership is not None:
            if replacement_citation is None or inherited_ownership.registry_ref != edition_registry().snapshot:
                raise VersionConflict("選択した旧版の製品帰属を確認してください")
            registry = edition_registry()
        try:
            envelope = validate_source_ownership_preflight(row, registry=registry)
        except SourceOwnershipError as exc:
            raise VersionConflict("source_ownership の形式・登録版・製品の帰属を確認してください") from exc
        provenance = envelope.provenance
        if inherited_ownership is not None and inherited_ownership.model_copy(update={"provenance": provenance}) != envelope:
            raise VersionConflict("新版が承認済みの旧版の製品帰属と一致しません")
        if (provenance.source_id != expected_id or provenance.doc_id != expected_id
                or provenance.uri != content["uri"] or provenance.source_scope != self.scope
                or provenance.title != title or provenance.product_scope_label != meta.get("product_scope_label", "")
                or provenance.document_linkage_scope != meta.get("document_linkage_scope", "")):
            raise VersionConflict("source_ownership の文書 ID・原文・範囲・タイトルが manifest と一致しません")
        if envelope.owner and envelope.owner.identity.product_code:
            for key in ("product_codes", "applicable_product_codes"):
                declared = meta.get(key)
                if declared and (not isinstance(declared, list) or envelope.owner.identity.product_code not in declared):
                    raise VersionConflict(f"source_ownership の製品と {key} が一致しません")
        return row


# The production reader selects these four dataStores. No search-engine IDs.
LIBRARIES = {entry.id: entry for entry in (
    Library("lcs-product-base_1791122993584", "product_base", "rag1", "lcs_product_base"),
    Library("lcs-product-knowledge_1779621185614", "product_knowledge", "rag2", "lcs_product_knowledge"),
    Library("lcs-common-knowledge_1779621304899", "lcs_common_knowledge", "rag3", "lcs_common_knowledge"),
    Library("lcs-competitor_1779621411205", "lcs_competitor", "rag4", "lcs_competitor"),
)}


def compact_lcs_ownership(envelope):
    """Object-only owner fields and empty relations may be omitted by the LCS index."""
    if envelope.get("schema_version") != "source_ownership_v1":
        return envelope
    status = envelope.get("resolution_status")
    owner = envelope.get("owner")
    if not (status == "resolved" and isinstance(owner, dict)
            or status in ("unresolved", "ambiguous") and owner is None):
        return envelope
    compact = dict(envelope)
    if owner is None:
        compact.pop("owner", None)
    if compact.get("related_entities") == []:
        del compact["related_entities"]
    return compact


def canonical_lcs_document(row):
    """Normalize those two optional slots only on a row bound to a known LCS source."""
    metadata = row.get("structData")
    content = row.get("content")
    if not isinstance(metadata, dict) or not isinstance(content, dict):
        return row
    envelope = metadata.get("source_ownership")
    uri = content.get("uri")
    if (not isinstance(envelope, dict) or not isinstance(uri, str)
            or "space_id" in metadata and metadata["space_id"] != "lcs"
            or not any(metadata.get("source_scope") == lib.scope and metadata.get("rag_alias") == lib.alias
                       and uri.startswith(f"gs://{lib.bucket}/{lib.folder}/") for lib in LIBRARIES.values())):
        return row
    return {**row, "structData": {**metadata, "source_ownership": compact_lcs_ownership(envelope)}}


class Replacement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    library: str
    old_id: str = Field(pattern=r"^[a-zA-Z0-9]([a-zA-Z0-9-]{0,126}[a-zA-Z0-9])?$")
    new_id: str = Field(pattern=r"^[a-zA-Z0-9]([a-zA-Z0-9-]{0,126}[a-zA-Z0-9])?$")
    old_manifest: str = Field(max_length=1024)
    new_manifest: str = Field(max_length=1024)

    @model_validator(mode="after")
    def check_inputs(self):
        library = LIBRARIES.get(self.library)
        if not library or self.old_id == self.new_id or self.old_manifest == self.new_manifest:
            raise ValueError("対象ライブラリと異なる旧・新 ID / manifest が必要です")
        for uri in (self.old_manifest, self.new_manifest):
            name = library.object_name(uri)
            if not name.endswith(".jsonl") or "*" in name:
                raise ValueError("単一文書の .jsonl を指定してください")
        return self


def normalize_json_numbers(value):
    """Canonicalize integer-valued JSON floats (e.g. 0.0 -> 0) to match Protobuf Struct readbacks."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {key: normalize_json_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [normalize_json_numbers(item) for item in value]
    return value


def digest(obj):
    return sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate manifest field")
        result[key] = value
    return result


def single_document(raw):
    try:
        lines = [line for line in raw.decode("utf-8-sig").split("\n") if line.strip()]
        if len(lines) != 1:
            raise VersionConflict("manifest は 1 資料 1 行のみ指定できます")
        doc = json.loads(lines[0], object_pairs_hook=_unique_object)
        json.dumps(doc, allow_nan=False)
        return doc
    except VersionConflict:
        raise
    except (ValueError, RecursionError) as exc:
        raise VersionConflict("manifest の JSON または UTF-8 が不正です") from exc
