"""Classify a bucket object against the selected datastore without guessing its version."""
from dataclasses import dataclass
from pathlib import PurePosixPath
from uuid import UUID
import re

from pydantic import ValidationError

from app.domain.material_paths import IndexedPaths, comparison_path
from app.domain.production_rag.wire import SourceOwnership
from app.domain.rag_versions import (
    LIBRARIES, MIME_TYPES, VersionConflict, canonical_lcs_document, digest, normalize_json_numbers,
)


GENERATION = re.compile(r"[1-9][0-9]{0,19}")
DOCUMENT_ID = re.compile(r"[a-zA-Z0-9]([a-zA-Z0-9-]{0,126}[a-zA-Z0-9])?")
VERSION_MISMATCH = "登録時の原本と現在のGCSバージョンが異なります。差し替えの対象を確認してください。"
MANIFEST_MISMATCH = "検索に登録された内容が、確認済みのメタデータと一致しません。原本と引用先を確認してください。"


def manifest_fingerprint(row):
    return digest(normalize_json_numbers(canonical_lcs_document({k: row.get(k) for k in ("id", "content", "structData")})))


class SourceObjects(dict):
    """Keep storage pointers private; never include operator identifiers in directory rows."""

    def __init__(self):
        super().__init__()
        self.tags = {}
        self.deletion_versions = {}


@dataclass(frozen=True)
class DocumentEvidence:
    uri: str
    generation: str | None
    checksum: str
    scope_matches: bool
    ownership_valid: bool
    citation_keys: frozenset
    metadata_issue: str
    parse_failure: str
    index_time: str
    title: str
    manifest_fingerprint: str

    def registration_state(self):
        if self.parse_failure:
            return {"registrationStatus": "failed", "reasonCode": "parse_failure", "reason": self.parse_failure}
        return {"registrationStatus": "registered", "reason": ""}


class OriginalIndex(IndexedPaths):
    def __init__(self):
        super().__init__()
        self.documents = {}
        self.conflicting_paths = set()
        self.unreadable_metadata = False
        self.unlinked_documents = False
        self.parents_with_children = set()

    def observe(self, lib, path, uri, document_id, metadata, citation_keys, *, valid_name, metadata_issue="",
                parse_failure="", index_time="", content=None):
        claimed = metadata.get("source_relative_path")
        if isinstance(claimed, str) and claimed.startswith(lib.folder + "/") and claimed != path:
            self.conflicting_paths.add(comparison_path(claimed))
        if uri.startswith("gs://") and path is None:
            # A document in this store points to the corresponding path in a
            # different bucket. Its apparent BU/library ownership is ambiguous.
            foreign_path = uri[5:].partition("/")[2]
            if foreign_path.startswith(lib.folder + "/"):
                self.conflicting_paths.add(comparison_path(foreign_path))
        if not document_id:
            return
        expected = {"space_id": lib.bu, "source_relative_path": path}
        if lib.bu == "lcs":
            expected.update(rag_alias=LIBRARIES[lib.id].alias, source_scope=LIBRARIES[lib.id].scope)
        else:
            expected["source_scope"] = "misw_" + lib.folder.lower()
        scope_matches = valid_name and all(key not in metadata or metadata[key] == value
                                           for key, value in expected.items())
        ownership_valid = True
        if "source_ownership" in metadata:
            envelope = metadata["source_ownership"]
            provenance = envelope.get("provenance") if isinstance(envelope, dict) else None
            identity = {"source_id": document_id, "doc_id": document_id,
                        "uri": uri, "source_scope": expected["source_scope"]}
            scope_matches = scope_matches and isinstance(provenance, dict) and all(
                provenance.get(key) == value for key, value in identity.items())
            if lib.bu == "lcs" and isinstance(envelope, dict):
                try:
                    SourceOwnership.model_validate(envelope)
                except ValidationError:
                    ownership_valid = False
        version = metadata.get("source_generation", "")
        checksum = metadata.get("content_sha256", "")
        evidence = DocumentEvidence(uri, version if isinstance(version, str) else None,
                                    checksum if isinstance(checksum, str) else "", scope_matches, ownership_valid,
                                    frozenset(citation_keys), metadata_issue, parse_failure, index_time,
                                    metadata.get("title") if isinstance(metadata.get("title"), str) else "",
                                    manifest_fingerprint({"id": document_id, "content": content, "structData": metadata}))
        # The same ID can appear twice during paged enumeration when a concurrent
        # update changes its source, version, or scope. Never choose either result.
        if self.documents.setdefault(document_id, evidence) != evidence:
            self.documents[document_id] = None


@dataclass(frozen=True)
class LegacyReceiptPointer:
    owner: str
    batch: str
    file: str

    @classmethod
    def from_tags(cls, lib, row, tags, checksum):
        # A GCS custom checksum may survive an overwrite. It locates a proof,
        # but cannot establish a registered generation by itself.
        if not isinstance(tags, dict) or not re.fullmatch(r"[a-f0-9]{64}", checksum):
            return None
        if tags.get("sha256") != checksum or row["documentId"] != "v-" + digest([lib.id, row["path"], checksum])[:40]:
            return None
        owner = tags.get("monitor-owner", "")
        if not isinstance(owner, str) or not re.fullmatch(r"[0-9a-f]{64}", owner):
            return None
        batch, file = tags.get("monitor-batch"), tags.get("monitor-file") or tags.get("monitor-source-file")
        try:
            if str(UUID(batch)) == batch and str(UUID(file)) == file:
                return cls(owner, batch, file)
        except (ValueError, TypeError, AttributeError):
            pass
        return None

    def verified_generation(self, record, source, checksum):
        if not isinstance(record, dict) or record.get("phase") != "completed":
            return None
        entries = record.get("entries")
        entry = entries.get(self.file) if isinstance(entries, dict) else None
        if not isinstance(entry, dict) or entry.get("status") != "verified":
            return None
        generation = entry.get("generation")
        row = entry.get("row")
        if (isinstance(generation, str) and GENERATION.fullmatch(generation)
                and isinstance(row, dict) and row.get("id") == source["documentId"]
                and isinstance(row.get("content"), dict) and row["content"].get("uri") == source["uri"]
                and isinstance(row.get("structData"), dict) and row["structData"].get("content_sha256") == checksum):
            return generation
        return None


class OriginalInventory:
    def __init__(self, snapshot):
        self.sources, sources_complete, self.index, index_complete, self.unlinked = snapshot
        self.complete = sources_complete and index_complete
        self.spellings = {}
        for path in self.sources.keys() | self.index.keys():
            self.spellings.setdefault(comparison_path(path), set()).add(path)

    def confirms_registration(self, path, generation, row, *, parse_failed=False):
        """Match the live directory verdict to the exact approved manifest row."""
        if not self.complete or path not in self.sources:
            return False
        source = self.sources[path]
        if not source or source["generation"] != generation or source["uri"] != row["content"]["uri"]:
            raise VersionConflict("GCSバージョンまたは保存先が確認時と異なります。登録内容を確認してください。")
        verdict = self.classify(source)
        if verdict["registrationStatus"] == "eligible":
            return False  # A document GET may precede its appearance in the paged list.
        if verdict["documentId"] == row["id"]:
            if (verdict["registrationStatus"] == "registered" and not parse_failed
                    or verdict.get("reasonCode") == "parse_failure" and parse_failed):
                if self.index.documents[row["id"]].manifest_fingerprint != manifest_fingerprint(row):
                    raise VersionConflict(MANIFEST_MISMATCH)
                return True
            if verdict.get("reasonCode") == "unknown_generation" and "source_generation" not in row["structData"]:
                # Before source_generation was emitted, the confirmed upload receipt
                # bound the source generation to its SHA and deterministic document ID.
                evidence = self.index.documents[row["id"]]
                if evidence.checksum == row["structData"]["content_sha256"]:
                    if evidence.parse_failure and not parse_failed:
                        raise VersionConflict(evidence.parse_failure)
                    if parse_failed and not evidence.parse_failure:
                        return False
                    if evidence.manifest_fingerprint == manifest_fingerprint(row):
                        return True
                    raise VersionConflict(MANIFEST_MISMATCH)
        raise VersionConflict(verdict["reason"] or "確認した文書IDと一覧の登録先が一致しません。")

    def classify(self, source):
        path, uri = source["path"], source["uri"]
        ids = sorted(self.index.get(path) or ())
        result = {**source, "registrationStatus": "review", "reason": "", "docIds": ids,
                  "documentId": ids[0] if len(ids) == 1 else None}

        def review(reason):
            return {**result, "reason": reason}

        if not self.complete:
            return {**review("原本と検索登録の一覧をもう一度照合しています。"), "retryable": True}
        if not GENERATION.fullmatch(str(source.get("generation", ""))) or self.sources.get(path) != source:
            return {**review("一覧の表示中に原本が変更されたか、版を確認できません。再読み込みしてください。"), "retryable": True}
        if path in self.index and self.index[path] is None:
            return review("文書IDと登録先の対応を確認できません。管理者に確認してください。")
        if len(ids) > 1:
            return review("この原本に複数の文書IDが登録されています。登録先を確認してください。")
        if ids and not DOCUMENT_ID.fullmatch(ids[0]):
            return review("登録済みの文書IDを確認できません。管理者に確認してください。")
        evidence = self.index.documents.get(ids[0]) if ids else None
        if evidence and evidence.metadata_issue:
            return review(evidence.metadata_issue)
        if ids and (evidence is None or not evidence.scope_matches or evidence.uri != uri):
            return review("文書IDの登録先、BU、または原本のパスが一致しません。登録先を確認してください。")
        if evidence and not evidence.ownership_valid:
            return review("製品の帰属情報に矛盾があります。検索登録の内容を確認してください。")
        if self.index.unreadable_metadata:
            return review("読み取れない検索登録があり、引用先の重複を照合できません。登録内容を確認してください。")
        keys = {comparison_path(path)}
        if evidence:
            keys.update(evidence.citation_keys)
        for key in keys:
            if key in self.index.conflicting_paths:
                return review("同じ保存先を示す検索資料のバケットまたは原本のパスが一致しません。登録先を確認してください。")
            if self.spellings.get(key, set()) - {path}:
                return review("大文字・小文字や文字の表記だけが異なる原本または検索登録があります。保存先を確認してください。")
            if self.index.citations.get(key, set()) - {(path, i) for i in ids}:
                return review("同じ SharePoint リンクを使う別の検索登録があります。引用先を確認してください。")
        if evidence:
            if evidence.generation == "":
                return {**review("文書IDは見つかりましたが、登録時のGCSバージョンを確認できません。"),
                        "reasonCode": "unknown_generation"}
            if evidence.generation is None or not GENERATION.fullmatch(evidence.generation):
                return review("検索登録に記録されたGCSバージョンを読み取れません。登録内容を確認してください。")
            if evidence.generation != str(source["generation"]):
                return review(VERSION_MISMATCH)
            return {**result, **evidence.registration_state()}
        if self.unlinked:
            return review("原本の保存先が記録されていない検索資料があり、この原本の登録有無を確認できません。")
        if PurePosixPath(path).suffix.lower() not in MIME_TYPES:
            return review("この形式は RAG検索に登録できません。PDF・TXT・DOCX・PPTX・XLSX が対象です。")
        if source["size"] < 1:
            return review("原本が空のため登録できません。ファイルの内容を確認してください。")
        return {**result, "registrationStatus": "eligible"}
