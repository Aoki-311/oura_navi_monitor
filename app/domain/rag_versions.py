"""Production libraries and the immutable input contract for one document change."""
from dataclasses import dataclass
from hashlib import sha256
import json
import unicodedata
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator


class VersionConflict(ValueError):
    """The operation cannot safely advance with the current evidence."""


@dataclass(frozen=True)
class Library:
    id: str
    folder: str

    @property
    def bu(self):
        return self.id.split("-", 1)[0]

    @property
    def bucket(self):
        return f"{self.bu}_rag_source"

    @property
    def resource(self):
        return f"projects/lcs-general/locations/global/collections/default_collection/dataStores/{self.id}"

    def object_name(self, uri):
        prefix = f"gs://{self.bucket}/"
        if not isinstance(uri, str) or not uri.startswith(prefix):
            raise VersionConflict("対象ライブラリの原文バケットを指定してください")
        name = uri[len(prefix):]
        if not name or any(part in ("", ".", "..") for part in name.split("/")) or any(c in name for c in "\r\n"):
            raise VersionConflict("単一のオブジェクトを指定してください")
        return name

    def validate_document(self, row, expected_id):
        if not isinstance(row, dict) or row.get("id") != expected_id:
            raise VersionConflict("manifest の文書 ID が一致しません")
        content, meta = row.get("content"), row.get("structData")
        if not isinstance(content, dict) or not isinstance(meta, dict):
            raise VersionConflict("manifest の content / structData が不足しています")
        name = self.object_name(content.get("uri"))
        if not name.startswith(self.folder + "/") or not content.get("mimeType"):
            raise VersionConflict("原文のフォルダまたは形式が一致しません")
        url = urlsplit(str(meta.get("url") or ""))
        if url.scheme != "https" or url.netloc.lower() != "365terumo.sharepoint.com" or not meta.get("title"):
            raise VersionConflict("引用用の SharePoint URL とタイトルが必要です")
        path = unicodedata.normalize("NFC", unquote(url.path))
        expected = ("/sites/Teams-02164/Shared Documents/General/Oura navi作業用フォルダ/MISW_RAG_検証/"
                    if self.bu == "misw" else "/sites/Teams-00482/Shared Documents/lcs-rag-data/")
        if path != expected + unicodedata.normalize("NFC", name):
            raise VersionConflict("引用先と対象原文が一致しません")
        return {"id": expected_id, "structData": meta, "content": content}


LIBRARIES = {entry.id: entry for entry in (
    Library("lcs-product-base_1791122993584", "product_base"),
    Library("lcs-product-knowledge_1779621185614", "product_knowledge"),
    Library("lcs-common-knowledge_1779621304899", "lcs_common_knowledge"),
    Library("lcs-competitor_1779621411205", "lcs_competitor"),
    Library("misw-product-base_1795660923957", "01_Product_base"),
    Library("misw-product-knowledge_1795661003488", "02_Product_Knowledge"),
    Library("misw-training-package_1795661058404", "03_Training_Package"),
    Library("misw-product-competitor_1795661103371", "04_Product_competitor"),
    Library("misw-internal-operation_1795661149850", "05_Internal_Operation"),
)}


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


def digest(obj):
    return sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def single_document(raw):
    lines = [line for line in raw.decode("utf-8-sig").splitlines() if line.strip()]
    if len(lines) != 1:
        raise VersionConflict("manifest は 1 資料 1 行のみ指定できます")
    try:
        return json.loads(lines[0])
    except ValueError as exc:
        raise VersionConflict("manifest の JSON が不正です") from exc
