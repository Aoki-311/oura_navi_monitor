"""Prepare a single replacement from its live index row and new source bytes."""
from codecs import BOM_UTF8, BOM_UTF16_BE, BOM_UTF16_LE
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
from pathlib import PurePosixPath
import re
import unicodedata
from urllib.parse import quote
from zipfile import BadZipFile, ZipFile

from pydantic import ValidationError

from app.domain.production_rag.registry import production_registry
from app.domain.production_rag.wire import SourceOwnership, SourceProvenance
from app.domain.rag_versions import (
    MIME_TYPES, SHAREPOINT_HOST, SHAREPOINT_PATH, Replacement, VersionConflict, digest,
    replacement_metadata_supported,
)
from app.repositories.rag_versions import VertexLibrary


MAX_UPLOAD_BYTES = 30 * 1024 * 1024
MAX_MANIFEST_BYTES = 120_000
DOCUMENT_ID = r"^[a-zA-Z0-9]([a-zA-Z0-9-]{0,126}[a-zA-Z0-9])?$"


def uploaded_filename(name):
    name = unicodedata.normalize("NFC", name)
    if (not name or name != name.strip() or name.startswith(".")
            or any(c in '/\\:*?"<>|' or ord(c) < 32 or ord(c) == 127 for c in name)
            or len(name.encode()) > 255 or PurePosixPath(name).suffix.lower() not in MIME_TYPES):
        raise VersionConflict("ファイル名または形式を確認してください。PDF・TXT・DOCX・PPTX・XLSX を選択できます")
    return name


OFFICE_PARTS = {".xlsx": "xl/workbook.xml", ".docx": "word/document.xml", ".pptx": "ppt/presentation.xml"}
TEXT_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f-\x9f]")


def valid_text(data):
    if data.startswith((BOM_UTF16_LE, BOM_UTF16_BE)):
        encodings = ["utf-16"]
    elif data.startswith(BOM_UTF8):
        encodings = ["utf-8-sig"]
    elif b"\x00" in data:
        # A BOM-less UTF-16 source should have recognizable ASCII characters
        # alternating with zero bytes (including line endings).
        zeros_even = data[:4096:2].count(0)
        zeros_odd = data[1:4096:2].count(0)
        if zeros_odd >= 2 and zeros_odd > 2 * zeros_even:
            encodings = ["utf-16-le"]
        elif zeros_even >= 2 and zeros_even > 2 * zeros_odd:
            encodings = ["utf-16-be"]
        else:
            return False
    else:
        encodings = ["utf-8", "cp932", "euc_jp", "iso2022_jp"]
    for encoding in encodings:
        try:
            value = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if (value and not TEXT_CONTROLS.search(value)
                and any(c.isprintable() or c.isspace() for c in value)
                and not value.lstrip().startswith("%PDF-")):
            return True
    return False


def valid_office(data, extension):
    if not data.startswith(b"PK\x03\x04"):
        return False
    try:
        with ZipFile(BytesIO(data)) as archive:
            names = archive.namelist()
            for name in ("[Content_Types].xml", OFFICE_PARTS[extension]):
                if names.count(name) != 1:
                    return False
                info = archive.getinfo(name)
                if info.file_size == 0 or info.compress_size == 0 or info.flag_bits & 1:
                    return False
                # Opening also validates the local file header against the central
                # directory. The uploader never unpacks a workbook or slide deck.
                with archive.open(info):
                    pass
        return True
    except (BadZipFile, KeyError, UnicodeError, OSError, ValueError, NotImplementedError):
        return False


def validate_upload(filename, data):
    if not data or len(data) > MAX_UPLOAD_BYTES:
        raise VersionConflict("1 バイト以上、30 MiB 以下のファイルを選択してください")
    ext = PurePosixPath(filename).suffix.lower()
    if ext == ".txt":
        if len(data) > 2_500_000:
            raise VersionConflict("TXT は 2.5 MB 以下のファイルを選択してください")
        if valid_text(data):
            return
    elif ext == ".pdf":
        if b"%PDF-" in data[:1024] and b"%%EOF" in data[-1024:]:
            return
    elif valid_office(data, ext):
        return
    raise VersionConflict("ファイルの中身が拡張子の形式と一致しません。元ファイルを確認してください")


def original_row(library, document):
    if not document or not re.fullmatch(DOCUMENT_ID, str(document.get("id") or "")):
        raise VersionConflict("選択した旧資料が見つかりません。一覧を更新してください")
    if not replacement_metadata_supported(document):
        raise VersionConflict("個別の閲覧制限・親文書または専用スキーマがある資料は自動換版できません")
    row = {k: document.get(k) for k in ("id", "content", "structData")}
    return library.validate_document(row, row["id"], allow_legacy=True)


def manifest_bytes(row):
    data = (json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()
    if len(data) > MAX_MANIFEST_BYTES:
        raise VersionConflict("資料のメタデータが単一文書の上限を超えています")
    return data


def rebind_lcs_ownership(meta, library, new_id, filename, uri, *, inherited=None):
    # A replacement inherits the selected document's product scope and receives
    # the identity of the newly reviewed document.
    envelope = meta.get("source_ownership", {"resolution_reason": "transport_untrusted",
                                             "lineage": ["legacy_document_without_ownership"]})
    # A reviewed edition-only registry includes entities outside the reader registry.
    # Keep its exact ownership semantics and do not promote them to currently trusted bindings.
    registry_ref = inherited.registry_ref if inherited is not None else production_registry().snapshot
    lineage = inherited.provenance.lineage if inherited is not None else ()
    if "monitor_document_replacement" not in lineage:
        lineage = (*lineage, "monitor_document_replacement")
    envelope.update(registry_ref=registry_ref.model_dump(mode="json"),
                    provenance=SourceProvenance(
                        source_id=new_id, doc_id=new_id, source_scope=library.scope,
                        product_scope_label=meta.get("product_scope_label", ""),
                        document_linkage_scope=meta.get("document_linkage_scope", ""),
                        title=filename, uri=uri, lineage=lineage,
                    ).model_dump(mode="json"))
    validated = SourceOwnership.model_validate(envelope)
    meta["source_ownership"] = envelope if inherited is not None else validated.to_transport_dict()


def replacement_row(library, old, filename, checksum):
    old_name = library.object_name(old["content"]["uri"])
    name = str(PurePosixPath(old_name).with_name(filename))
    if unicodedata.normalize("NFC", old_name).casefold() == unicodedata.normalize("NFC", name).casefold():
        path = PurePosixPath(filename)
        stem = path.stem
        suffix = "-" + checksum[:12] + path.suffix
        while len((stem + suffix).encode()) > 255:
            stem = stem[:-1]
        filename = stem + suffix
        name = str(PurePosixPath(old_name).with_name(filename))
    if len(name.encode()) > 1024:
        raise VersionConflict("原文のファイルパスが長すぎます")

    # Two independent selections pointing at the same new edition must not
    # create two searchable documents for one source file.
    new_id = "v-" + digest([library.id, name, checksum])[:40]
    uri = f"gs://{library.bucket}/{name}"
    url = f"https://{SHAREPOINT_HOST}{quote(SHAREPOINT_PATH + name, safe='/')}"
    meta = deepcopy(old["structData"])
    # These claims apply to the old bytes or their reviewed mapping only.
    for key in ("publish_date", "document_revision_date", "document_revision_label",
                "document_mapping_schema", "document_mapping_sha256", "source_url_status"):
        meta.pop(key, None)
    meta.update(title=filename, url=url, source_url=url, source_filename=filename,
                source_relative_path=name, content_sha256=checksum)

    rebind_lcs_ownership(meta, library, new_id, filename, uri)
    content = {"mimeType": MIME_TYPES[PurePosixPath(filename).suffix.lower()], "uri": uri}
    return library.validate_document({"id": new_id, "content": content, "structData": meta}, new_id)


class MaterialUploads:
    def __init__(self, gateway=VertexLibrary):
        self.gateway = gateway

    def list(self, library, token=""):
        cloud = self.gateway(library)
        records, next_token = cloud.list_documents(token)
        items = []
        for document in records:
            doc_id = document.get("id", "")
            metadata = document.get("structData")
            title = metadata.get("title") if isinstance(metadata, dict) else ""
            try:
                row = original_row(library, document)
            except VersionConflict as exc:
                items.append({"id": doc_id, "title": title or doc_id, "filename": "",
                              "version": "", "unavailable_reason": str(exc)})
                continue
            name = PurePosixPath(row["content"]["uri"]).name
            items.append({"id": doc_id, "title": title, "filename": name, "version": digest(row)})
        return {"items": items, "next_page_token": next_token}

    def prepare(self, library, old_id, version, filename, data):
        filename = uploaded_filename(filename)
        validate_upload(filename, data)
        if not re.fullmatch(DOCUMENT_ID, old_id):
            raise VersionConflict("旧資料の選択を確認してください")
        cloud = self.gateway(library)
        old = original_row(library, cloud.document(old_id))
        if digest(old) != version:
            raise VersionConflict("選択後に旧資料が更新されました。一覧を更新して選び直してください")
        try:
            new = replacement_row(library, old, filename, sha256(data).hexdigest())
        except ValidationError as exc:
            raise VersionConflict("旧資料の帰属情報を新版に引き継げません。メタデータを確認してください") from exc
        if cloud.document(new["id"]) is not None:
            raise VersionConflict("新版は既に索引にあります。換版の進捗を確認してください")

        folder = f"gs://{library.bucket}/monitor_manifests/{library.folder}/{new['id']}/{version}"
        req = Replacement(library=library.id, old_id=old_id, new_id=new["id"],
                          old_manifest=f"{folder}/old.jsonl", new_manifest=f"{folder}/new.jsonl")
        old_manifest, new_manifest = manifest_bytes(old), manifest_bytes(new)
        cloud.put_immutable(new["content"]["uri"], data, new["content"]["mimeType"])
        cloud.put_immutable(req.old_manifest, old_manifest, "application/x-ndjson")
        cloud.put_immutable(req.new_manifest, new_manifest, "application/x-ndjson")
        return {"request": req.model_dump(), "filename": new["structData"]["source_filename"],
                "source_url": new["structData"]["url"]}
