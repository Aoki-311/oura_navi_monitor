"""Operate on one pinned pair of Cloud Storage and Vertex identities at a time."""
from hashlib import sha256
from http.client import RemoteDisconnected
import json
from pathlib import PurePosixPath
import re
from urllib.parse import quote
from uuid import UUID, uuid4

from requests import ConnectionError, ConnectTimeout, HTTPError, ReadTimeout
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError, ProtocolError

from app.domain.material_deletion import (
    deletion_document_issue, deletion_evidence_issue, deletion_hierarchy_issue, deletion_selection, deletion_source_issue,
)
from app.domain.material_originals import manifest_fingerprint
from app.domain.material_paths import check_path_owners, citation_paths, comparison_path, destination
from app.domain.rag_diagnostics import document_parse_failure, import_guidance, parse_failure_guidance
from app.domain.rag_versions import (
    SearchObservationPending, VersionConflict, canonical_lcs_document, digest, normalize_json_numbers,
)
from app.repositories.material_catalog import CATALOG, CLOUD_ERRORS, InventoryUnavailable, business_file
from app.repositories.material_directory_requests import index_existing_consent
from app.repositories.material_parse_failures import record_parse_failure
from app.repositories.material_registration import DocumentParseFailure, ImportRejected, RegistrationCloud
from app.repositories.material_storage import IMPORT_HOLD_OWNER, upload_metadata
from app.services.existing_material_registrations import branch_confirmed_idle, previous_import
from app.repositories.material_lineage import index_output, retired_by
from app.services.material_document_proof import SourceVersionChanged, verified_now, verify_source_and_manifests
from app.services.material_import_holds import release_sources
from app.services.material_manifests import build_registration_row, encode_registration_manifest
from app.services.rag_versions import matches
from app.services.material_registration_status import observation_cursor, observe_approved
from app.services.material_replacement_metadata import replacement_metadata
from app.services.material_upload_batches import OldObject


class OriginalChanged(VersionConflict):
    """The live original differs from the version approved for this operation."""


class DeletionBlocked(VersionConflict):
    """This source or index cannot be removed under the selected approval."""


class SourceDeleteUnconfirmed(VersionConflict):
    """The request cannot prove whether it removed this exact source."""


class IndexDeleteRejected(VersionConflict):
    """An explicit response proves this call did not remove the index."""


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def checksum_fields(obj):
    """Composite objects can have only CRC32C; local GCS exports sometimes only MD5."""
    hashes = {key: obj[key] for key in ("crc32c", "md5Hash") if obj.get(key)}
    if not hashes or not str(obj.get("size", "")).isdecimal():
        raise InventoryUnavailable("復旧用の原本サイズとチェックサムを確認できません。")
    return {**hashes, "size": str(obj["size"])}


def search_title(saved, path):
    title = (saved.get("structData") or {}).get("title")
    return title if isinstance(title, str) and title.strip() else PurePosixPath(path).name


def document_fields(document):
    # Indexing timestamps and derived snippets change during indexing. Compare
    # persisted document fields, including access, schema and parent identity.
    return {key: document[key] for key in ("id", "schemaId", "structData", "content", "parentDocumentId", "aclInfo")
            if key in document}


def comparable_digest(document, lib):
    # Vertex may omit the root parent or echo the document's own ID. Keep a
    # real parent, ACL and every other stored field in the comparison.
    row = canonical_lcs_document(document) if lib.bu == "lcs" else document
    if row.get("id") and row.get("parentDocumentId") in (None, "", row["id"]):
        row = {key: value for key, value in row.items() if key != "parentDocumentId"}
    return digest(normalize_json_numbers(row))


def historical_document_digests(document, lib):
    # Restoration proofs bind raw GET representations for one GCS generation.
    forms = [document]
    if document.get("id") and document.get("parentDocumentId") in (None, "", document["id"]):
        bare = {key: value for key, value in document.items() if key != "parentDocumentId"}
        forms = [bare, *({**bare, "parentDocumentId": value} for value in (None, "", document["id"]))]
    for row in forms:
        yield digest(row)
        if lib.bu == "lcs":
            yield from legacy_restoration_digests(row)


def legacy_ownership_fields(row):
    # The immutable row itself records the writer's format. A historical
    # consent and its digest must be reproduced byte-for-byte.
    return isinstance(row, dict) and row != canonical_lcs_document(row)


def legacy_restoration_digests(document):
    # Old recovery receipts stored the raw GET digest, not the remote row.
    # Recover only representations that normalize to the exact same LCS row.
    canonical = canonical_lcs_document(document)
    if canonical is document:
        return
    meta = canonical["structData"]
    envelope = meta["source_ownership"]
    for defaults in ({}, {"owner": None}, {"related_entities": []}, {"owner": None, "related_entities": []}):
        variant = {**canonical, "structData": {**meta, "source_ownership": {**defaults, **envelope}}}
        if canonical_lcs_document(variant) == canonical:
            yield digest(variant)


class MutationCloud(RegistrationCloud):
    def _require_uniform_access(self):
        # The recovery object has a different name. Copying a fine-grained
        # original with the bucket default ACL could widen its readership.
        reply = self.storage.http.get(f"https://storage.googleapis.com/storage/v1/b/{self.lib.bucket}",
                                      params={"fields": "name,iamConfiguration/uniformBucketLevelAccess/enabled"},
                                      timeout=(3, 10))
        if reply.status_code in (403, 404):
            raise VersionConflict("原本バケットのアクセス設定を確認できません。管理者に設定の読み取り権限をご確認ください。")
        reply.raise_for_status()
        bucket = reply.json()
        access = (bucket.get("iamConfiguration") or {}).get("uniformBucketLevelAccess") or {}
        if bucket.get("name") != self.lib.bucket or access.get("enabled") is not True:
            raise VersionConflict("このバケットではファイルごとに閲覧権限を設定できます。旧版の閲覧範囲を保つため、ここでの差し替え・削除は利用できません。")

    def _scope(self, old, uploaded, base, batch_id, file_id):
        OldObject.model_validate(old)
        if (CATALOG.get(self.lib.id) != self.lib or not business_file(self.lib, old["path"])
                or not re.fullmatch(rf"_monitor_uploads/v1/{re.escape(self.lib.bu)}/{re.escape(self.lib.id)}/[0-9a-f]{{64}}", base)):
            raise VersionConflict("選択された資料庫と保存場所が一致しません。")
        archive = f"{base}/mutations/{UUID(str(batch_id))}/{UUID(str(file_id))}"
        staged = None
        if uploaded is not None:
            upload_id = str(UUID(str(uploaded.get("uploadBatchId", batch_id))))
            file_key = str(UUID(str(uploaded["fileId"])))
            name = uploaded["relativePath"]
            target = old["path"].rsplit("/", 1)[0] + "/" + name
            source = f"gs://{self.lib.bucket}/{base}/staged/{upload_id}/{file_key}/{name}"
            if (uploaded["old"] != old or "/" in name or not business_file(self.lib, target)
                    or uploaded["targetPath"] not in (target, destination(target, old)) or uploaded.get("uri") != source
                    or uploaded.get("status") != "uploaded"):
                raise VersionConflict("アップロードした新版と差し替え先が一致しません。")
            # Keep the original GCS spelling for case/NFC variants of the same name.
            # SharePoint treats these as the same logical file.
            target = destination(target, old)
            staged = {key: uploaded[key] for key in ("fileId", "relativePath", "size", "sha256", "generation", "uri", "status", "old")}
            staged.update(uploadBatchId=upload_id, targetPath=target)
        return archive, staged

    def _old_document(self, old):
        doc = self.index.document(old["docId"])
        if doc is not None and (not doc.get("name") or doc.get("id") != old["docId"]
                                or (doc.get("content") or {}).get("uri") != f"gs://{self.lib.bucket}/{old['path']}"):
            raise VersionConflict("旧版の文書IDと原本の場所が一致しません。")
        return doc

    def deletion_inventory(self):
        self._require_uniform_access()
        return self.source_paths(), self.references()

    def _delete_references(self, old, doc, inventory, *, require_id, successor=None):
        sources, refs = inventory
        path, doc_id = old["path"], old["docId"]
        identities = {comparison_path(path)} | citation_paths(self.lib, (doc or {}).get("structData") or {})
        allowed_docs = {(path, doc_id)}
        if successor is not None:
            prefix = f"gs://{self.lib.bucket}/"
            uri = successor["content"]["uri"]
            new_path = uri.removeprefix(prefix)
            if not uri.startswith(prefix) or not business_file(self.lib, new_path) or successor["id"] == doc_id:
                raise DeletionBlocked("旧版と新版の保存先・文書IDを区別できません。")
            allowed_docs.add((new_path, successor["id"]))
            identities.add(comparison_path(new_path))
            identities.update(citation_paths(self.lib, successor["structData"]))
        ids = refs.get(path, set())
        issue = deletion_hierarchy_issue(refs, doc_id)
        if issue:
            raise DeletionBlocked(issue)
        if ids is None or ids - {i for p, i in allowed_docs if p == path} or (require_id and doc_id not in ids):
            raise DeletionBlocked("原本に対応する文書IDを一つに特定できません。削除対象を確認してください。")
        if doc_id in ids and hasattr(refs, "documents"):
            listed = refs.documents.get(doc_id)
            issue = deletion_evidence_issue(listed, f"gs://{self.lib.bucket}/{path}", doc_id, old["generation"])
            if issue or (doc is not None and listed.manifest_fingerprint != manifest_fingerprint(doc)):
                raise DeletionBlocked(issue or "検索登録の一覧と文書の内容が一致しません。資料を選び直してください。")
        check_path_owners(identities, sources, refs, {p for p, _ in allowed_docs}, allowed_docs)

    def _delete_source_identity(self, old, src):
        issue = deletion_source_issue(src)
        if issue:
            raise DeletionBlocked(issue)
        if src["name"] != old["path"] or str(src["generation"]) != old["generation"]:
            raise OriginalChanged("削除対象の原本が選択後に変わりました。現在の原本は保持されています。")

    def _delete_document_identity(self, old, doc):
        issue = deletion_document_issue(doc, self.lib, old["path"], old["docId"], generation=old["generation"])
        if issue:
            raise DeletionBlocked(issue)

    def deletion_approval(self, old, inventory):
        src = self.storage.metadata(old["path"])
        doc = self._old_document(old)
        self._delete_source_identity(old, src)
        self._delete_document_identity(old, doc)
        self._delete_references(old, doc, inventory, require_id=True)
        return deletion_selection(src, doc, self.lib)

    def _references(self, old, staged, row, *, starting=False):
        refs = self.references()
        expected = {old["docId"]}
        if row and staged["targetPath"] == old["path"]:
            expected.add(row["id"])
        found = refs.get(old["path"], set())
        if found is None or found - expected or (starting and old["docId"] not in found):
            raise VersionConflict("旧版の原本を参照する文書IDが変わりました。資料を選び直してください。")
        if row and staged["targetPath"] != old["path"]:
            found = refs.get(staged["targetPath"], set())
            if found is None or found - {row["id"]}:
                raise VersionConflict("新版の保存先は別の文書IDで使用されています。")
        return refs

    def _archive_original(self, old, src, dest):
        signature = checksum_fields(src)
        tags = {"monitor-original-generation": old["generation"], "monitor-old-id": old["docId"]}
        existing = self.storage.metadata(dest)
        if not existing:
            url = (self.storage.object_url(old["path"]) + f"/rewriteTo/b/{self.lib.bucket}/o/" + quote(dest, safe=""))
            params = {"sourceGeneration": old["generation"], "ifGenerationMatch": "0"}
            if src.get("metageneration"):
                params["ifSourceMetagenerationMatch"] = str(src["metageneration"])
            props = {"contentType": src.get("contentType") or "application/octet-stream", "metadata": tags}
            tokens = set()
            while True:
                reply = self.storage.http.post(url, params=params, json=props, timeout=(5, 90))
                if reply.status_code == 412:
                    break
                reply.raise_for_status()
                partial = reply.json()
                if partial.get("done") is True:
                    break
                token = partial.get("rewriteToken")
                if not isinstance(token, str) or not token or token in tokens:
                    raise InventoryUnavailable("復旧用の原本コピーの進捗を確認できません。")
                tokens.add(token)
                params["rewriteToken"] = token
            existing = self.storage.metadata(dest)
        if (not existing or existing.get("metadata") != tags
                or any(str(existing.get(key, "")) != value for key, value in signature.items())):
            raise VersionConflict("旧版の復旧用コピーを検証できません。")
        return str(existing["generation"])

    def _immutable(self, path, value, mime):
        saved = self.storage.insert_original(path, mime, value, {"sha256": sha256(value).hexdigest()})
        if not saved:
            raise VersionConflict("保存先の復旧情報が今回の内容と一致しません。")
        return str(saved)

    def freeze(self, old, uploaded, base, batch_id, file_id):
        archive, staged = self._scope(old, uploaded, base, batch_id, file_id)
        owner = base.rsplit("/", 1)[1]
        self._require_uniform_access()
        old_doc = self._old_document(old)
        src = self.storage.metadata(old["path"])
        if not old_doc or not src or str(src["generation"]) != old["generation"]:
            raise OriginalChanged("旧版が確認時から変わっています。現在の原本を確認し直してください。")
        saved = document_fields(old_doc)
        self._delete_source_identity(old, src)
        self._delete_document_identity(old, old_doc)
        previous_manifest = None
        # A worker can stop after writing the archive and manifest but before
        # saving the frozen plan. Preserve the original bytes on resumption.
        bundle, _ = self.storage.receipt(archive + "/original.json")
        if bundle is not None:
            archived = bundle.get("document") if isinstance(bundle, dict) else None
            if (not isinstance(archived, dict) or bundle.get("originalObject") != src
                    or comparable_digest(archived, self.lib) != comparable_digest(saved, self.lib)):
                raise OriginalChanged("旧版の登録内容が確認時から変更されています。")
            saved = archived
            if staged and self.lib.bu == "lcs":
                previous_manifest, _ = self.storage.receipt(archive + "/manifest.jsonl")
        row = review = None
        if staged:
            self.check_file(staged, staged["uploadBatchId"], owner)
            row, review = replacement_metadata(self.lib, staged, saved,
                                               legacy_ownership_fields=legacy_ownership_fields(previous_manifest))
            if self.candidate_present(row):
                raise VersionConflict("同じ文書IDの新版が既に登録されています。新たな差し替えは開始できません。")
        self._delete_references(old, old_doc, (self.source_paths(), self.references()), require_id=True, successor=row)
        title = search_title(saved, old["path"])
        f = dict(old=old, staged=staged, owner=owner, archive=archive, oldDigest=digest(saved),
                 oldTitle=title, newRow=row, oldMetageneration=src.get("metageneration"))
        if staged is None:
            f["deleteApproval"] = deletion_selection(src, old_doc, self.lib)
        if staged:
            f["metadataReview"] = review
            f["metadataBinding"] = digest([archive, f["oldDigest"], staged, row, review])
            # Never adopt a different uploader’s object at the destination.
            if staged["targetPath"] != old["path"] and self.storage.metadata(staged["targetPath"]):
                self._own_source(f, required=True)
        f["backupGeneration"] = self._archive_original(old, src, archive + "/original")
        backup = json_bytes({"document": saved, "originalObject": src})
        f["metadataGeneration"] = self._immutable(archive + "/original.json", backup, "application/json")
        if not staged or staged["targetPath"] != old["path"]:
            # Bind the send gate before a worker can begin retiring this path.
            f["sourceDeleteVersion"] = 1
            self._immutable(archive + "/retiring-source.json",
                            json_bytes({"source": self._retired_source_proof(f), "state": "not_sent"}), "application/json")
        if row:
            f["manifestGeneration"] = self._immutable(archive + "/manifest.jsonl",
                                                      encode_registration_manifest([row]), "application/x-ndjson")
            f["approvalFormat"] = 2
        return f

    def assert_bound(self, f, old, uploaded, base, batch_id, file_id):
        archive, staged = self._scope(old, uploaded, base, batch_id, file_id)
        if (f["archive"] != archive or f["old"] != old or f["staged"] != staged
                or f["owner"] != base.rsplit("/", 1)[1] or not re.fullmatch(r"[0-9a-f]{64}", f["oldDigest"])
                or not isinstance(f["oldTitle"], str) or not f["oldTitle"].strip()):
            raise VersionConflict("資料操作の記録と確認内容が一致しません。")
        expected = None
        if staged:
            if "metadataBinding" in f:
                # Polls validate the receipt locally. Actual writes verify the archived inputs.
                expected = f["newRow"]
                if (not isinstance(expected, dict) or not f.get("metadataReview") or
                        f["metadataBinding"] != digest([archive, f["oldDigest"], staged, expected, f["metadataReview"]])):
                    raise VersionConflict("保存したメタデータの比較内容が変わっています。")
            elif "metadataReview" in f:
                bundle, gen = self.storage.receipt(archive + "/original.json")
                saved = (bundle or {}).get("document")
                if gen != f.get("metadataGeneration") or not saved or digest(saved) != f["oldDigest"]:
                    raise VersionConflict("旧版のメタデータと復旧情報が一致しません。")
                expected, review = replacement_metadata(self.lib, staged, saved,
                                                        legacy_ownership_fields=legacy_ownership_fields(f["newRow"]))
                if review != f["metadataReview"]:
                    raise VersionConflict("保存したメタデータの比較内容が変わっています。")
            else:
                # Legacy manifests can be read for recovery, not used for a new cutover.
                ref = {"id": old["docId"], "content": {"uri": f"gs://{self.lib.bucket}/{old['path']}"}}
                expected = build_registration_row(self.lib, staged, staged["targetPath"], ref,
                                                  replacing_original=True, legacy_ownership_fields=True)
        if f["newRow"] != expected:
            raise VersionConflict("資料操作の記録と確認内容が一致しません。")
        gens = ["backupGeneration", "metadataGeneration"] + (["manifestGeneration"] if staged else [])
        if any(not re.fullmatch(r"[1-9][0-9]{0,19}", str(f.get(key, ""))) for key in gens):
            raise VersionConflict("資料操作の保存履歴を確認できません。")

    def _backups(self, f):
        original = self.storage.metadata(f["archive"] + "/original")
        bundle, version = self.storage.receipt(f["archive"] + "/original.json")
        old = f["old"]
        if not (original and str(original["generation"]) == f["backupGeneration"]
                and isinstance(bundle, dict) and version == f["metadataGeneration"]):
            raise VersionConflict("旧版の復旧情報が失われました。操作を中断しました。")
        saved = bundle.get("document") or {}
        source = bundle.get("originalObject") or {}
        if (source.get("name") != old["path"] or str(source.get("generation")) != old["generation"]
                or source.get("metageneration") != f["oldMetageneration"]
                or saved.get("id") != old["docId"] or (saved.get("content") or {}).get("uri") != f"gs://{self.lib.bucket}/{old['path']}"
                or digest(saved) != f["oldDigest"] or search_title(saved, old["path"]) != f["oldTitle"]
                or any(str(original.get(key, "")) != value for key, value in checksum_fields(source).items())):
            raise VersionConflict("旧版の文書と復旧情報が一致しません。")
        if f.get("metadataReview"):
            row, review = replacement_metadata(self.lib, f["staged"], saved,
                                               legacy_ownership_fields=legacy_ownership_fields(f["newRow"]))
            if row != f["newRow"] or review != f["metadataReview"]:
                raise VersionConflict("新版のメタデータが旧版の復旧情報と一致しません。")
        return source

    def _observed_digest(self, f, doc):
        current = document_fields(doc)
        observed = digest(current)
        if observed == f["oldDigest"]:
            return observed
        bundle, version = self.storage.receipt(f["archive"] + "/original.json")
        archived = bundle.get("document") if isinstance(bundle, dict) else None
        if (version != f["metadataGeneration"] or not isinstance(archived, dict)
                or digest(archived) != f["oldDigest"]):
            raise VersionConflict("旧版のメタデータと復旧情報が一致しません。")
        if comparable_digest(archived, self.lib) == comparable_digest(current, self.lib):
            return f["oldDigest"]
        return observed

    def _checked_old(self, f):
        doc = self._old_document(f["old"])
        if doc is not None and self._observed_digest(f, doc) != f["oldDigest"]:
            raise OriginalChanged("旧版の登録内容が確認時から変更されています。")
        return doc

    @staticmethod
    def _tags(f):
        item = f["staged"]
        return {"monitor-source-file": item["fileId"], "monitor-batch": item["uploadBatchId"],
                "monitor-owner": f["owner"], "sha256": item["sha256"]}

    def _own_source(self, f, *, required=False):
        item = f["staged"]
        current = self.storage.metadata(item["targetPath"])
        if (current and upload_metadata(current) == self._tags(f) and str(current.get("size")) == str(item["size"])):
            staged = self.storage.metadata(item["uri"][len(f"gs://{self.lib.bucket}/"):])
            if (staged and str(staged["generation"]) == item["generation"]
                    and all(str(current.get(k, "")) == v for k, v in checksum_fields(staged).items())):
                return str(current["generation"])
        if required:
            raise VersionConflict("新版の原本が今回アップロードした内容と一致しません。")
        return None

    def _installed_generation(self, f):
        observed = self._own_source(f)
        current = self.storage.metadata(f["staged"]["targetPath"])
        if observed and current and str(current["generation"]) == observed:
            if str(current.get("metageneration")) == "1":
                return observed
            # Our GCS hold legitimately bumps the metageneration. Only accept
            # the exact installed object, including all non-operational metadata.
            proof, _ = self.storage.receipt(f["archive"] + "/installed-metadata.json")
            if proof == self._installed_metadata(current):
                return observed
        raise OriginalChanged("新版の原本が書き込み後に更新されています。現在の原本は保持されています。")

    @staticmethod
    def _installed_metadata(current):
        fields = {k: v for k, v in current.items()
                  if k not in {"etag", "updated", "metageneration", "temporaryHold", "metadata"}}
        return {"generation": str(current["generation"]), "metadataDigest": digest({**fields, "metadata": upload_metadata(current)})}

    def _installed(self, f):
        observed = self._installed_generation(f)
        proof, _ = self.storage.receipt(f["archive"] + "/installed.json")
        in_place_original = f["staged"]["targetPath"] == f["old"]["path"] and observed == f["old"]["generation"]
        if in_place_original or proof != {"generation": observed, "id": f["newRow"]["id"]}:
            raise VersionConflict("新版の原本が登録時の版と一致しません。")
        return observed

    def _index_version(self, f, path, generation):
        operation = f["archive"].rsplit("/", 2)[-2]
        index_output(self.storage, self.lib, f["owner"], operation, path, generation)
        index_existing_consent(self.storage, self.lib, f["owner"], operation,
                               {"path": path, "generation": generation})

    def promote(self, f):
        self._require_uniform_access()
        self._backups(f)
        self._approved_manifest(f)
        old, item = f["old"], f["staged"]
        document = self._checked_old(f)
        if document is None:
            raise VersionConflict("新版の登録前に旧文書IDが見つからなくなりました。")
        self._delete_document_identity(old, document)
        self._delete_references(old, document, (self.source_paths(), self.references()), require_id=True, successor=f["newRow"])
        generation = self._own_source(f)
        if not generation or item["targetPath"] != old["path"]:
            original = self.storage.metadata(old["path"])
            self._approved_original(f, original)
        if not generation:
            data = self.check_file(item, item["uploadBatchId"], f["owner"], read_bytes=True)
            guard = old["generation"] if item["targetPath"] == old["path"] else "0"
            meta_guard = f["oldMetageneration"] if guard != "0" else None
            result = self.storage._insert(item["targetPath"], f["newRow"]["content"]["mimeType"], data,
                                          self._tags(f), guard, metageneration=meta_guard)
            if result.status_code in {400, 403, 409}:
                raise DeletionBlocked("原本を更新できません。Cloud Storage の保護設定・保持期間・権限をご確認ください。")
            if result.status_code != 412:
                result.raise_for_status()
        generation = self._installed_generation(f)
        self._immutable(f["archive"] + "/installed.json",
                        json_bytes({"generation": generation, "id": f["newRow"]["id"]}), "application/json")
        self._index_version(f, item["targetPath"], generation)
        return generation

    def manifest_uri(self, f):
        return f"gs://{self.lib.bucket}/{f['archive']}/manifest.jsonl"

    def prepare_submission(self, f, token):
        self.index.prepare_submission(self.manifest_uri(f), token)

    def protection_targets(self, f):
        installed, _ = self.storage.receipt(f["archive"] + "/installed.json")
        if not installed or installed.get("id") != f["newRow"]["id"] or not str(installed.get("generation", "")).isdecimal():
            raise VersionConflict("新版の原本と受付の版を照合できません。")
        return [(f["staged"]["targetPath"], installed["generation"]), (f["archive"] + "/manifest.jsonl", f["manifestGeneration"])]

    def _guard_path(self, f, token):
        return f["archive"] + "/hold-" + str(UUID(token)) + ".json"

    def _approved_manifest(self, f):
        manifest_path = f["archive"] + "/manifest.jsonl"
        try:
            manifest, version = self.storage.receipt(manifest_path)
        except ValueError as exc:
            raise OriginalChanged("承認した manifest を読み取れません。内容を確認し直してください。") from exc
        if version != f.get("manifestGeneration") or manifest != f["newRow"]:
            raise OriginalChanged("承認した manifest と現在の版または内容が一致しません。")

    def prepare_inputs(self, f, token):
        targets = self.protection_targets(f)
        self._installed(f)
        self._approved_manifest(f)
        guard_path = self._guard_path(f, token)
        guard, _ = self.storage.receipt(guard_path)
        if guard is None:
            versions = []
            for path, generation in targets:
                obj = self.storage.metadata(path)
                if not obj or str(obj["generation"]) != generation:
                    raise OriginalChanged("原本または manifest が承認時の版から変わりました。")
                versions.append(str(obj.get("metageneration", "")))
                if not versions[-1].isdecimal():
                    raise InventoryUnavailable("保護対象のメタデータの版を確認できません。")
                if path == f["staged"]["targetPath"] and versions[-1] == "1":
                    self._immutable(f["archive"] + "/installed-metadata.json", json_bytes(self._installed_metadata(obj)), "application/json")
            guard = {"targets": [list(t) for t in targets], "metagenerations": versions}
            if not self.storage.save_receipt(guard_path, guard, "0", {}):
                guard, _ = self.storage.receipt(guard_path)
        self._checked_guard(targets, guard)

    @staticmethod
    def _checked_guard(targets, guard):
        if (not isinstance(guard, dict) or guard.get("targets") != [list(t) for t in targets]
                or len(guard.get("metagenerations", [])) != len(targets)
                or not all(isinstance(m, str) and m.isdecimal() for m in guard["metagenerations"])):
            raise VersionConflict("この送信受付の保護対象を照合できません。")
        return dict(zip((p for p, _ in targets), guard["metagenerations"], strict=True))

    def protect_inputs(self, f, token):
        targets = self.protection_targets(f)
        guard, _ = self.storage.receipt(self._guard_path(f, token))
        versions = self._checked_guard(targets, guard)
        for path, generation in targets:
            self.storage.set_import_hold(path, generation, token, enabled=True, expected_metageneration=versions[path])

    def release_inputs(self, f, token):
        targets = self.protection_targets(f)
        guard, _ = self.storage.receipt(self._guard_path(f, token))
        release_sources(self.storage, targets, {"holdingSources": True, "attemptToken": token},
                        metagenerations=self._checked_guard(targets, guard))

    def dispatch_ready(self, f, token):
        return self.index.dispatch_ready(self.manifest_uri(f), token)

    def previous_submission(self, f, entry, *, read_only=False):
        return previous_import(self.index, self.manifest_uri(f), entry, read_only=read_only)

    def candidate_present(self, row):
        # A parser rejection does not invalidate the document's identity for
        # recovery. current_document verifies the entire row before raising it.
        try:
            return self.current_document(row, allow_self_parent=True)
        except DocumentParseFailure:
            return True

    def parsed_failure(self, f, diagnostic=None, *, read_only=False):
        self._approved_manifest(f)
        row = f["newRow"]
        generation = self._installed(f)
        try:
            self.current_document(row, allow_self_parent=True)
        except DocumentParseFailure as exc:
            reason = str(exc)
        else:
            if not (diagnostic or {}).get("parseFailure"):
                return ""
            reason = parse_failure_guidance(row["content"]["mimeType"])
        if not read_only:
            record_parse_failure(self.storage, self.lib, f["staged"]["targetPath"], generation, row,
                                 failed_at=(diagnostic or {}).get("parseFailureTime"))
        return reason

    def submit(self, f, token):
        self._installed(f)
        self._backups(f)
        old = f["old"]
        doc = self._checked_old(f)
        self._delete_document_identity(old, doc)
        self._delete_references(old, doc, self.deletion_inventory(), require_id=True, successor=f["newRow"])
        if f["staged"]["targetPath"] != old["path"]:
            self._approved_original(f, self.storage.metadata(old["path"]))
        self.current_document(f["newRow"], allow_self_parent=True)
        for path, generation in self.protection_targets(f):
            obj = self.storage.metadata(path)
            if (not obj or str(obj["generation"]) != generation or obj.get("temporaryHold") is not True
                    or (obj.get("metadata") or {}).get(IMPORT_HOLD_OWNER) != token):
                raise OriginalChanged("原本または manifest の承認済みの版を保護できません。")
        return self.index.submit_manifest(self.manifest_uri(f), attempt_token=token)

    def import_quiescent(self):
        return branch_confirmed_idle(self.index)

    def operation(self, name):
        state, detail = self.index.operation(name)
        if state == "failed":
            advise = import_guidance((detail or {}).get("category"))
            raise ImportRejected("新版をRAG検索に登録できませんでした。" + advise)
        return "pending" if state == "waiting" else state

    def _successor_hit(self, f, cursor):
        path = f["staged"]["targetPath"]
        generation = self._installed(f)
        self._approved_manifest(f)
        return verified_now(self, path, generation, f["newRow"], search_cursor=cursor,
                            manifest_versions=[(f["archive"] + "/manifest.jsonl", f["manifestGeneration"])])

    def _current_successor(self, f):
        # Bind the hit to the approved manifest, the installed bytes and the
        # current scoped document. Search can still return a removed edition.
        self._approved_manifest(f)
        self._installed(f)
        return self.current_document(f["newRow"], allow_self_parent=True)

    def new_visible(self, f, cursor=None):
        return self._successor_hit(f, cursor) and self._current_successor(f)

    def completed_observation(self, entry, snapshot):
        f = entry["frozen"]
        old = f["old"]
        path = f["staged"]["targetPath"]
        doc_id = f["newRow"]["id"]
        generation = entry.get("installedGeneration")
        if not generation:
            proof, _ = self.storage.receipt(f["archive"] + "/installed.json")
            generation = proof.get("generation") if proof and proof.get("id") == doc_id else None
        pins = [(f["archive"] + "/manifest.jsonl", f.get("manifestGeneration"))]
        try:
            verify_source_and_manifests(self, path, generation, pins)
        except SourceVersionChanged as exc:
            try:
                later = retired_by(self.storage, self.lib, {"path": path, "generation": generation, "docId": doc_id}) if generation else None
            except VersionConflict as conflict:
                return {"registrationStatus": "review", "reasonCode": "identity_conflict", "reason": str(conflict)}
            if later:
                return {"registrationStatus": "superseded", "supersededBy": later}
            return {"registrationStatus": "review", "reasonCode": "identity_conflict", "reason": str(exc)}
        except VersionConflict as exc:
            return {"registrationStatus": "review", "reasonCode": "identity_conflict", "reason": str(exc)}
        scope = (self.lib.id, "retired", old["path"], old["generation"], old["docId"], f["newRow"]["id"])
        pending = {"registrationStatus": "waiting", "reasonCode": "checking_retired_document",
                   "retryable": True, "reason": "旧版が検索結果から消えたことを確認しています。"}
        try:
            with observation_cursor(scope, entry.get("oldSearchCursor")) as cursor:
                if self.old_index_visibility(f, cursor):
                    return {"registrationStatus": "review", "reasonCode": "retired_document_visible",
                            "retryable": True, "previousDocumentId": old["docId"],
                            "reason": "旧版の文書IDが再び見つかりました。検索結果を再確認してください。"}
        except (SearchObservationPending, *CLOUD_ERRORS):
            return pending
        except VersionConflict as exc:
            return {"registrationStatus": "review", "reasonCode": "retired_document_unconfirmed",
                    "previousDocumentId": old["docId"], "reason": str(exc)}
        inventory = snapshot()
        if inventory is not None and old["docId"] in (inventory.index.get(old["path"]) or ()):
            return pending  # A stale list is not proof that the old document has gone.
        return observe_approved(self, self.lib, path, generation, f["newRow"], entry.get("newSearchCursor"),
                                inventory=inventory,
                                manifest_versions=pins)

    def old_index_visibility(self, frozen, cursor):
        old_id = frozen["old"]["docId"]
        if self.index.document(old_id) is not None:
            return "document"
        query = {"id": old_id, "structData": {"title": frozen["oldTitle"]}}
        return "search" if self._searchable(query, cursor) else None

    def _searchable(self, row, cursor, *, worker=False, documents_only=False):
        if documents_only and hasattr(self.index, "searchable_documents"):
            return self.index.searchable_documents(row, cursor=cursor)
        if worker and hasattr(self.index, "searchable_worker"):
            return self.index.searchable_worker(row, cursor=cursor)
        return self.index.searchable(row, cursor=cursor) if cursor is not None else self.index.searchable(row)

    def _old_source(self, f, *, can_be_missing):
        old, item = f["old"], f["staged"]
        if item and item["targetPath"] == old["path"]:
            self._installed(f)
            return None
        info = self.storage.metadata(old["path"])
        if (info and str(info["generation"]) == old["generation"]
                and info.get("metageneration") == f["oldMetageneration"]):
            return info
        if info or not can_be_missing:
            raise OriginalChanged("旧版の原本が確認時から変更されています。")
        return None

    def _approved_original(self, f, source):
        old = f["old"]
        if not source or str(source.get("generation")) != old["generation"]:
            raise OriginalChanged("旧版の原本が確認時から変更されています。現在の原本は保持されています。")
        self._delete_source_identity(old, source)
        if str(source["metageneration"]) != f["oldMetageneration"]:
            raise OriginalChanged("原本の設定が承認後に変更されています。原本は保持されています。")

    def _require_successor_hit(self, f, cursor):
        if f["staged"] and not self._successor_hit(f, cursor):
            raise SearchObservationPending("新版の文書IDが検索で確認できるまで、旧版を保持します。")

    def _require_current_successor(self, f):
        if f["staged"] and not self._current_successor(f):
            raise SearchObservationPending("新版の文書IDを登録先で確認できるまで、旧版を保持します。")

    def _verify_retired_generation(self, f):
        old = f["old"]
        # A versioned bucket can retain the generation after overwrite or
        # deletion. It may have acquired a hold since approval.
        historical = self.storage.metadata(old["path"], generation=old["generation"])
        if historical is not None:
            self._delete_source_identity(old, historical)

    @staticmethod
    def _retired_source_proof(f):
        identity = {"old": f["old"], "metageneration": f["oldMetageneration"]}
        if f["staged"]:
            return {**identity, "successorId": f["newRow"]["id"]}
        return {**identity, "deleteApproval": f["deleteApproval"]}

    def delete_approved_source(self, f, *, legacy_index_first=False, require_index_absent=False, successor_cursor=None):
        """Retire the exact old generation or prove its in-place successor is already installed."""
        old = f["old"]
        if not f["staged"] and f.get("sourceDeleteVersion") != 1:
            if self.storage.metadata(old["path"]) is None and self._old_document(old) is None:
                return
            raise SourceDeleteUnconfirmed("以前の受付には原本の削除を送信した記録がありません。再送せず、原本と文書IDを保持します。管理者にご確認ください。")
        if not f["staged"] or f["staged"]["targetPath"] != old["path"]:
            intent, _ = self.storage.receipt(f["archive"] + "/retiring-source.json")
            if (isinstance(intent, dict) and intent.get("source") == self._retired_source_proof(f)
                    and intent.get("state") in {"sending", "reply_unknown", "acknowledged"}):
                current = self.storage.metadata(old["path"])
                if current and str(current["generation"]) == old["generation"]:
                    return False  # Keep the reservation while the conditional DELETE may still apply.
        approved_source = self._backups(f)
        self._approved_original(f, approved_source)
        self._require_successor_hit(f, successor_cursor)
        inventory = self.deletion_inventory()
        doc = self._checked_old(f)
        has_index = doc is not None
        if require_index_absent and has_index:
            return False  # An old index-first worker may already have sent its DELETE.
        if not has_index:
            if not legacy_index_first and self.storage.metadata(old["path"]) is not None:
                raise DeletionBlocked("承認した文書IDが見つからないため、原本は削除していません。元の受付を確認してください。")
            # An older worker could already have removed the index. Its saved
            # document still has to pass today's identity and structural checks.
            bundle, version = self.storage.receipt(f["archive"] + "/original.json")
            if not bundle or version != f["metadataGeneration"] or digest(bundle.get("document")) != f["oldDigest"]:
                raise DeletionBlocked("旧受付で削除された文書IDの登録内容を照合できません。")
            doc = {**bundle["document"], "name": f"{self.lib.resource}/branches/0/documents/{old['docId']}"}
        self._delete_document_identity(old, doc)
        self._delete_references(old, doc, inventory, require_id=has_index, successor=f["newRow"])
        self._require_current_successor(f)
        if f["staged"] and f["staged"]["targetPath"] == old["path"]:
            self._verify_retired_generation(f)
            return
        current = self.storage.metadata(old["path"])
        if current is None and legacy_index_first and not has_index:
            # An index-first release may have already removed both targets.
            return
        if current is not None:
            self._approved_original(f, current)
            if f.get("deleteApproval") and deletion_selection(current, doc, self.lib) != f["deleteApproval"]:
                raise DeletionBlocked("削除を承認した原本と文書IDの組み合わせが変わっています。")

        def guard():
            self._require_successor_hit(f, successor_cursor)
            inventory = self.deletion_inventory()
            live = self._checked_old(f)
            if (live is not None) != has_index:
                raise DeletionBlocked("削除要求の記録中に旧版の文書IDが変わりました。")
            self._delete_references(old, live or doc, inventory, require_id=has_index, successor=f["newRow"])
            self._approved_original(f, self.storage.metadata(old["path"]))
            self._require_current_successor(f)

        return self._retire_source(old, current, self._retired_source_proof(f),
                                   f["archive"] + "/retiring-source.json", f["archive"] + "/retired-source.json", guard)

    @staticmethod
    def _valid_source_retirement(proof, target):
        return isinstance(proof, dict) and proof.get("source") == target and proof.get("outcome") in {
            "acknowledged", "absent_after_dispatch"}

    def _close_source_intent(self, path, sending, state):
        observed, generation = self.storage.receipt(path)
        result = {**sending, "state": state}
        if observed == result:
            return
        if observed != sending or not self.storage.save_receipt(path, result, generation, {}):
            raise SourceDeleteUnconfirmed("原本の削除要求が更新されています。元の受付から再確認してください。")

    def _retire_source(self, target, current, approval, intent_path, proof_path, guard):
        """One conditional DELETE per approved attempt; settle it from durable evidence."""
        proof, _ = self.storage.receipt(proof_path)
        if proof is not None:
            if current is None and self._valid_source_retirement(proof, approval):
                return True
            raise SourceDeleteUnconfirmed("原本の削除記録が現在の版と一致しません。管理者にご確認ください。")
        intent, generation = self.storage.receipt(intent_path)
        states = {"not_sent", "rejected", "sending", "reply_unknown", "acknowledged"}
        if not isinstance(intent, dict) or intent.get("source") != approval or intent.get("state") not in states:
            raise SourceDeleteUnconfirmed("原本の削除記録と承認内容を照合できません。再送せず、管理者による確認を待っています。")
        state = intent["state"]
        if current is None:
            if state not in {"reply_unknown", "acknowledged"}:
                raise SourceDeleteUnconfirmed("原本が見つからず、この受付からの削除要求も確認できません。対象の文書IDは保持されています。")
            outcome = "acknowledged" if state == "acknowledged" else "absent_after_dispatch"
        else:
            if state in {"sending", "reply_unknown", "acknowledged"}:
                return False
            sending = {"source": approval, "state": "sending", "attempt": str(uuid4())}
            if not self.storage.save_receipt(intent_path, sending, generation, {}):
                return False
            self._send_source_delete(target, approval["metageneration"], intent_path, sending, guard)
            outcome = "acknowledged"
        self._immutable(proof_path, json_bytes({"source": approval, "outcome": outcome}), "application/json")
        return True

    def _send_source_delete(self, target, metageneration, intent_path, sending, guard):
        try:
            guard()
        except Exception:
            self._close_source_intent(intent_path, sending, "not_sent")
            raise
        try:
            reply = self.storage.http.delete(self.storage.object_url(target["path"]), params={
                "ifGenerationMatch": target["generation"], "ifMetagenerationMatch": metageneration}, timeout=(5, 30))
        except (ReadTimeout, ConnectionError) as exc:
            # A read timeout or a remote close while reading the HTTP response
            # follows dispatch. DNS failures and connect timeouts do not.
            transport = exc.args[0] if exc.args else None
            lost_response = isinstance(exc, ReadTimeout) or (isinstance(transport, ProtocolError)
                and any(isinstance(cause, RemoteDisconnected) for cause in transport.args))
            if lost_response:
                self._close_source_intent(intent_path, sending, "reply_unknown")
            elif isinstance(exc, ConnectTimeout) or (isinstance(transport, MaxRetryError)
                                                     and isinstance(transport.reason, ConnectTimeoutError)):
                self._close_source_intent(intent_path, sending, "not_sent")
            raise
        if reply.status_code in {400, 401, 403, 404, 409, 412, 429}:
            self._close_source_intent(intent_path, sending, "rejected")
            if reply.status_code == 404:
                raise DeletionBlocked("送信直前まで確認できた原本が見つからず、この受付による削除を確認できません。対象の文書IDは保持されています。")
        if reply.status_code == 412:
            raise OriginalChanged("削除の直前にGCSバージョンまたは保護設定が変わりました。原本は保持されています。")
        if reply.status_code in {400, 403, 409}:
            raise DeletionBlocked("Cloud Storage で原本を削除できません。保護設定・保持期間・権限をご確認ください。")
        reply.raise_for_status()
        if not 200 <= reply.status_code < 300:
            raise InventoryUnavailable("原本の削除に対する Cloud Storage の応答を確認できません。")
        self._close_source_intent(intent_path, sending, "acknowledged")

    def delete_document_after_source(self, f, *, before_delete=None, on_unsent=None, successor_cursor=None):
        old = f["old"]
        self._approved_original(f, self._backups(f))
        if not f["staged"] and f.get("sourceDeleteVersion") != 1:
            if self.storage.metadata(old["path"]) is None and self._old_document(old) is None:
                return
            raise SourceDeleteUnconfirmed("以前の受付で原本の削除結果を確認できないため、文書IDは保持しています。管理者にご確認ください。")
        if not f["staged"] or f["staged"]["targetPath"] != old["path"]:
            retirement, _ = self.storage.receipt(f["archive"] + "/retired-source.json")
            if not self._valid_source_retirement(retirement, self._retired_source_proof(f)):
                raise SourceDeleteUnconfirmed("この受付で旧原本の削除を確認できないため、旧版の文書IDは保持されています。管理者にご確認ください。")

        def target():
            self._require_successor_hit(f, successor_cursor)
            inventory = self.deletion_inventory()
            try:
                doc = self._checked_old(f)
            except VersionConflict as exc:
                raise DeletionBlocked("文書IDの登録内容が承認後に変わりました。現在の検索登録は保持されています。") from exc
            self._delete_references(old, doc, inventory, require_id=doc is not None, successor=f["newRow"])
            if doc is not None:
                self._delete_document_identity(old, doc)
            in_place = f["staged"] and f["staged"]["targetPath"] == old["path"]
            if not in_place and self.storage.metadata(old["path"]) is not None:
                raise OriginalChanged("同じ保存先に原本があります。文書IDの削除を停止しました。")
            self._verify_retired_generation(f)
            self._require_current_successor(f)
            return doc

        self._guarded_index_delete(old["docId"], target, before_delete, on_unsent)

    def _guarded_index_delete(self, doc_id, target, before_delete, on_unsent, *, require_intent=False):
        """Return true only when the target ID has already disappeared."""
        if target() is None:
            return True
        if require_intent and before_delete is None:
            raise DeletionBlocked("新版の文書IDを削除する前に、元の受付へ送信記録を保存できることをご確認ください。")
        if before_delete is None or before_delete():
            # Saving the send intent is an external round trip; recheck both
            # generations, ownership, hierarchy and successor before the RPC.
            try:
                current = target()
            except Exception:
                # No index DELETE has been sent. The worker may clear this
                # intent only while it still owns the same receipt lease.
                if on_unsent is not None:
                    on_unsent()
                raise
            if current is None:
                if on_unsent is not None:
                    on_unsent()
                return True
            try:
                self.index.delete(doc_id)
            except HTTPError as exc:
                if exc.response is not None and exc.response.status_code in {400, 401, 403, 412, 429}:
                    raise IndexDeleteRejected("検索サービスが削除を受け付けませんでした。権限・設定を確認し、元の受付から再試行してください。") from exc
                raise
        return False

    def delete_observation(self, entry, cursor=None):
        """Recheck a completed request without granting permission to delete again."""
        if entry["stage"] != "completed" or not entry.get("frozen"):
            return None
        f, old = entry["frozen"], entry["old"]
        current = self.storage.metadata(old["path"])
        try:
            original_present = current and str(current["generation"]) == old["generation"]
            if original_present and entry.get("keptConcurrentSource"):
                original_present = str(current.get("metageneration")) == str(f["oldMetageneration"])
            if original_present:
                raise VersionConflict("削除済みの原本が現在も存在します。管理者にご確認ください。")
            if current and not entry.get("keptConcurrentSource") and hasattr(self, "index"):
                # A newer GCS generation already occupies this path. Verify in O(1)
                # that the retired document ID is gone so historical deletions never
                # stall on full-text pagination or shadow the newer file's RAG status.
                if self.index.document(old["docId"]) is not None:
                    raise VersionConflict("削除済みの原本または文書IDが現在も存在します。管理者にご確認ください。")
                return {"archivedOriginal": True}
            if ("old_index_visibility" not in vars(self)
                    and type(self).old_index_visibility is MutationCloud.old_index_visibility
                    and hasattr(self, "index") and hasattr(self.index, "searchable_documents")):
                if self.index.document(old["docId"]) is not None:
                    visible = "document"
                else:
                    query = {"id": old["docId"], "structData": {"title": f["oldTitle"]}}
                    visible = "search" if self._searchable(query, cursor, documents_only=True) else None
            else:
                visible = self.old_index_visibility(f, cursor)
            if visible == "document":
                raise VersionConflict("削除済みの原本または文書IDが現在も存在します。管理者にご確認ください。")
        except SearchObservationPending:
            raise
        except VersionConflict as exc:
            return {"stage": "verifying_absence", "status": "failed", "error": str(exc),
                    "errorKind": "delete_conflict", "observationOnly": True}
        if visible == "search":
            return {"stage": "verifying_absence", "status": "running", "error": "", "observationOnly": True}
        if current and not entry.get("keptConcurrentSource"):
            return {"archivedOriginal": True}
        return None

    def retained_after_delete(self, f, new_cursor=None, old_cursor=None):
        self._backups(f)
        old, item = f["old"], f["staged"]
        if item and item["targetPath"] == old["path"]:
            raise VersionConflict("同じパスの新版を確認できません。現在の原本は保持されています。")
        if self._old_document(old) is not None:
            raise VersionConflict("旧版の文書IDが存在しています。原本は保持されています。")
        meta = self.storage.metadata(old["path"])
        if meta and (str(meta["generation"]), meta.get("metageneration")) == (old["generation"], f["oldMetageneration"]):
            raise VersionConflict("外部で更新された原本を確認できません。")
        if not meta:
            raise VersionConflict("保持する原本が見つかりません。資料の現在の状態をご確認ください。")
        if item:
            self._references(old, item, f["newRow"])
            if not self.new_visible(f, new_cursor):
                return False
        if self._searchable({"id": old["docId"], "structData": {"title": f["oldTitle"]}}, old_cursor):
            return False
        # An independently registered successor owns its own document ID. Settling
        # the old deletion observes that ID's absence and never touches the successor.
        current = self.storage.metadata(old["path"])
        return (current is not None and current.get("generation") == meta["generation"]
                and current.get("metageneration") == meta.get("metageneration")
                and self._old_document(old) is None and (not item or self._current_successor(f)))

    def old_absent(self, f, cursor=None):
        self._backups(f)
        def absent():
            try:
                doc = self._checked_old(f)
            except VersionConflict as exc:
                if f["staged"]:
                    raise
                raise DeletionBlocked("文書IDの登録内容が変更されています。現在の索引を確認してください。") from exc
            return doc is None and self._old_source(f, can_be_missing=True) is None

        query = {"id": f["old"]["docId"], "structData": {"title": f["oldTitle"]}}
        if not absent() or self._searchable(query, cursor, worker=True):
            return False
        return absent() and (not f["staged"] or self._current_successor(f))

    def reselect(self, old, frozen=None):
        self._require_uniform_access()
        if frozen:
            if self.storage.receipt(frozen["archive"] + "/installed.json")[0] is not None:
                raise VersionConflict("新版の書き込みが始まっています。先に旧版を復元してください。")
            if frozen["staged"] and self._own_source(frozen):
                raise VersionConflict("新版が書き込まれています。先に旧版を復元してください。")
        if self._old_document(old) is None:
            raise VersionConflict("同じ文書IDの旧資料を確認できません。")
        meta = self.storage.metadata(old["path"])
        if not meta:
            raise VersionConflict("選択された旧資料の原本が見つかりません。")
        self._references(old, None, None, starting=True)
        return {**old, "generation": str(meta["generation"])}

    def check_before_promotion(self, f):
        self._backups(f)
        self._approved_manifest(f)
        self.check_file(f["staged"], f["staged"]["uploadBatchId"], f["owner"])
        old = f["old"]
        doc = self._checked_old(f)
        if doc is None:
            raise OriginalChanged("旧版の文書IDが見つかりません。資料を確認し直してください。")
        self._delete_document_identity(old, doc)
        self._delete_references(old, doc, self.deletion_inventory(), require_id=True, successor=f["newRow"])
        self._approved_original(f, self.storage.metadata(old["path"]))

    def retained_visible(self, old, cursor=None):
        if self.reselect(old) != old:
            raise VersionConflict("確認中にGCSバージョンが変わりました。最新の原本をご確認ください。")
        document = self._old_document(old)
        if document is None:
            return False
        query = {"id": old["docId"], "structData": {"title": search_title(document, old["path"])}}
        if not self._searchable(query, cursor) or self.reselect(old) != old:
            return False
        latest = self._old_document(old)
        return bool(latest and not document_parse_failure(latest) and
                    comparable_digest(document_fields(latest), self.lib) == comparable_digest(document_fields(document), self.lib))

    def _restore_check(self, f, *, require_candidate_absent=False):
        self._require_uniform_access()
        source = self._backups(f)
        if self._old_document(f["old"]) is None:
            raise VersionConflict("旧版の文書IDを確認できません。原本は変更していません。")
        refs = self._references(f["old"], f["staged"], f["newRow"], starting=True)
        if require_candidate_absent:
            candidate_id = f["newRow"]["id"]
            issue = deletion_hierarchy_issue(refs, candidate_id)
            if issue:
                raise DeletionBlocked(issue)
            if candidate_id in (refs.get(f["staged"]["targetPath"]) or ()):
                raise SearchObservationPending("新版の文書IDが登録一覧から消えるのを確認しています。")
        return source

    _RESTORE_PROPERTIES = ("contentType", "contentEncoding", "contentDisposition", "contentLanguage", "cacheControl",
                           "customTime", "storageClass", "metadata")

    def _original_matches(self, current, source):
        return bool(current and all(str(current.get(k, "")) == v for k, v in checksum_fields(source).items())
                    and all((current.get(k) or None) == (source.get(k) or None) for k in self._RESTORE_PROPERTIES))

    def _rollback_pair(self, f, old_cursor):
        """Prove the retained ID and the exact candidate before changing either storage service."""
        self._approved_manifest(f)
        old, row = f["old"], f["newRow"]
        retained = self._old_document(old)
        if not retained:
            raise DeletionBlocked("復元する旧版の文書IDを確認できません。")
        self._delete_document_identity(old, retained)
        query = {"id": old["docId"], "structData": {"title": search_title(retained, old["path"])}}
        if not self._searchable(query, old_cursor):
            raise SearchObservationPending("旧版の文書IDが検索に反映されるまで、新版は保持します。")
        inventory = self.deletion_inventory()
        doc = self.index.document(row["id"])
        installed, _ = self.storage.receipt(f["archive"] + "/installed.json")
        if installed is None and doc is None:
            if row["id"] in (inventory[1].get(f["staged"]["targetPath"]) or ()):
                raise DeletionBlocked("新版の文書IDの登録状態が一致しません。")
            return None, None
        if (not isinstance(installed, dict) or installed.get("id") != row["id"]
                or not re.fullmatch(r"[1-9][0-9]{0,19}", str(installed.get("generation", "")))):
            raise DeletionBlocked("この受付で保存した新版の原本と文書IDを照合できません。")
        target = {"path": f["staged"]["targetPath"], "docId": row["id"], "generation": installed["generation"]}
        if doc is not None:
            if not matches(doc, row, allowed_self_parent=row["id"]):
                raise DeletionBlocked("新版の文書IDの登録内容が、この受付の manifest と一致しません。")
            self._delete_document_identity(target, doc)
        elif row["id"] in (inventory[1].get(target["path"]) or ()):
            raise SearchObservationPending("新版の文書IDの一覧が更新されるまでお待ちください。")
        self._delete_references(target, doc or row, inventory, require_id=doc is not None,
                                successor={**retained, "structData": retained.get("structData") or {}})
        pinned = self.storage.metadata(target["path"], generation=target["generation"])
        if pinned is not None:
            self._delete_source_identity(target, pinned)
        return target, doc

    def _rollback_source_approval(self, f, target, current, *, record=False):
        self._delete_source_identity(target, current)
        self._installed(f)
        proof = {"source": target, "metageneration": str(current["metageneration"]), "retainedId": f["old"]["docId"]}
        path = f["archive"] + "/rollback-source.json"
        approved, _ = self.storage.receipt(path)
        if approved is None and record:
            if target["path"] != f["old"]["path"]:
                self._immutable(f["archive"] + "/withdrawing-source.json",
                                json_bytes({"source": proof, "state": "not_sent"}), "application/json")
            self._immutable(path, json_bytes(proof), "application/json")
        elif approved != proof:
            raise DeletionBlocked("取り消す新版の原本または保護設定が確認時から変わりました。")
        return proof

    def _fence_old_source_retirement(self, f, current):
        """A resumed cutover must not remove the retained original after a rollback."""
        path = f["archive"] + "/retiring-source.json"
        approval = self._retired_source_proof(f)
        intent, generation = self.storage.receipt(path)
        if intent is None and generation == "0" and f.get("sourceDeleteVersion") != 1:
            # A legacy renamed cutover created its dispatch marker lazily. Claim
            # that same empty slot first to exclude a concurrent legacy sender.
            intent = {"source": approval, "state": "not_sent"}
        if not isinstance(intent, dict) or intent.get("source") != approval:
            raise SourceDeleteUnconfirmed("旧原本の削除記録と照合できません。管理者にご確認ください。")
        state = intent.get("state")
        if state == "cancelled":
            return
        if state in {"not_sent", "rejected"}:
            if not self.storage.save_receipt(path, {**intent, "state": "cancelled"}, generation, {}):
                raise SearchObservationPending("旧原本の削除状況を再確認しています。")
            return
        if state in {"sending", "reply_unknown", "acknowledged"}:
            if current and str(current["generation"]) == f["old"]["generation"]:
                raise SearchObservationPending("旧原本の削除結果が確定するまで、新版を保持します。")
            if state == "acknowledged" and current is None:
                proof = {"source": approval, "outcome": "acknowledged"}
                self._immutable(f["archive"] + "/retired-source.json", json_bytes(proof), "application/json")
            return  # restore_source requires positive retirement proof before writing into an empty path.
        raise SourceDeleteUnconfirmed("旧原本の削除結果を照合できません。管理者にご確認ください。")

    def restore_source(self, f, *, old_cursor=None):
        old, item = f["old"], f["staged"]
        source = self._restore_check(f)
        current = self.storage.metadata(old["path"])
        renamed = item["targetPath"] != old["path"]
        if renamed:
            self._fence_old_source_retirement(f, current)
            # Another writer may have changed the original after promotion.
            # Roll back only this receipt's candidate and retain that new generation.
            candidate_source = self.storage.metadata(item["targetPath"])
        elif not current:
            raise VersionConflict("旧版の原本が見つかりません。復元先をご確認ください。")
        in_place = not renamed and not self._original_matches(current, source) and self._own_source(f)
        if in_place or (renamed and candidate_source):
            # Either promotion may have stored its tagged, checksummed bytes
            # before its installation receipt. Recover that exact generation.
            issue = deletion_source_issue(candidate_source if renamed else current)
            if issue:
                raise DeletionBlocked(issue)
            generation = self._installed_generation(f)
            self._immutable(f["archive"] + "/installed.json",
                            json_bytes({"generation": generation, "id": f["newRow"]["id"]}), "application/json")
            self._installed(f)
        target, _ = self._rollback_pair(f, old_cursor)
        if (renamed and candidate_source) or in_place:
            self._rollback_source_approval(f, target, candidate_source if renamed else current, record=True)
        if (renamed and not current) or in_place:
            # A renamed release can stop between source and index retirement.
            # Recreate an absent old path only for the approved, live old ID.
            if renamed:
                retirement, _ = self.storage.receipt(f["archive"] + "/retired-source.json")
                expected = {"source": self._retired_source_proof(f), "outcome": "acknowledged"}
                if retirement != expected or self._checked_old(f) is None:
                    raise VersionConflict("この受付で旧原本を削除した記録と旧版の文書IDを確認できません。原本は復元していません。")
            saved = self.storage.metadata(f["archive"] + "/original")
            url = self.storage.object_url(f["archive"] + "/original") + "/rewriteTo/b/" + self.lib.bucket + "/o/" + quote(old["path"], safe="")
            params = {"sourceGeneration": f["backupGeneration"], "ifGenerationMatch": "0"}
            if current:
                params.update(ifGenerationMatch=str(current["generation"]), ifMetagenerationMatch=str(current["metageneration"]))
            if saved.get("metageneration"):
                params["ifSourceMetagenerationMatch"] = str(saved["metageneration"])
            if source.get("kmsKeyName"):
                params["destinationKmsKeyName"] = source["kmsKeyName"]
            props = {k: source[k] for k in self._RESTORE_PROPERTIES if source.get(k) is not None}
            props.setdefault("metadata", {})
            seen = set()
            while True:
                self._rollback_pair(f, old_cursor)
                if in_place:
                    self._rollback_source_approval(f, target, self.storage.metadata(old["path"]))
                self._approved_manifest(f)
                retained_doc = self._checked_old(f)
                if retained_doc is None or document_parse_failure(retained_doc):
                    raise DeletionBlocked("復元する原本と、利用できる旧版の文書IDを照合できません。")
                resp = self.storage.http.post(url, params=params, json=props, timeout=(5, 90))
                if resp.status_code == 412:
                    raise VersionConflict("復元中に原本が更新されました。現在の原本は保持されています。")
                resp.raise_for_status()
                result = resp.json()
                if result.get("done") is True:
                    break
                token = result.get("rewriteToken")
                if not isinstance(token, str) or not token or token in seen:
                    raise InventoryUnavailable("原本の復元処理を確認できません。")
                seen.add(token)
                params["rewriteToken"] = token
            current = self.storage.metadata(old["path"])
            if not self._original_matches(current, source):
                raise VersionConflict("復元した原本の内容が旧版と一致しません。")
        elif not renamed and not self._original_matches(current, source):
            installed, _ = self.storage.receipt(f["archive"] + "/installed.json")
            if ((installed or {}).get("generation") == str(current["generation"])
                    or (current.get("metadata") or {}) == self._tags(f)):
                raise VersionConflict("この受付が保存した新版の状態を確認できません。原本は保持されています。")
        doc = self._old_document(old)
        if doc is None:
            raise VersionConflict("旧版の文書IDを確認できません。")
        restored = {**old, "generation": str(current["generation"])}
        proof = {"source": restored, "metageneration": current.get("metageneration"),
                 "checksum": checksum_fields(current), "documentDigest": self._observed_digest(f, doc)}
        self._immutable(f["archive"] + "/restored-" + digest(proof) + ".json", json_bytes(proof), "application/json")
        retained = not self._original_matches(current, source) or proof["documentDigest"] != f["oldDigest"]
        self._index_version(f, restored["path"], restored["generation"])
        return restored, retained

    def _restored_source(self, f, restored, preserved, *, require_candidate_absent=False):
        source = self._restore_check(f, require_candidate_absent=require_candidate_absent)
        self._approved_manifest(f)
        current = self.storage.metadata(f["old"]["path"])
        doc = self._old_document(f["old"])
        if doc and document_parse_failure(doc):
            raise DeletionBlocked("旧版の文書を解析できなかったため、新版を保持します。")
        if current and doc and restored == {**f["old"], "generation": str(current["generation"])}:
            fields = {"source": restored, "metageneration": current.get("metageneration"),
                      "checksum": checksum_fields(current)}
            source_changed = not self._original_matches(current, source)
            def verified(document_digest):
                if preserved != (source_changed or document_digest != f["oldDigest"]):
                    return False
                observed = {**fields, "documentDigest": document_digest}
                proof, _ = self.storage.receipt(f["archive"] + "/restored-" + digest(observed) + ".json")
                return proof == observed

            latest = self._observed_digest(f, doc)
            if verified(latest) or any(verified(historical) for historical in
                                       set(historical_document_digests(document_fields(doc), self.lib)) - {latest}):
                # The archive receipt can verify an earlier edition. Re-read
                # the live source and scoped ID after matching that receipt.
                live = self.storage.metadata(restored["path"])
                live_doc = self._old_document(f["old"])
                if (live and live.get("generation") == current["generation"]
                        and live.get("metageneration") == current.get("metageneration")
                        and live_doc and not document_parse_failure(live_doc)
                        and comparable_digest(document_fields(live_doc), self.lib)
                        == comparable_digest(document_fields(doc), self.lib)):
                    return
        raise OriginalChanged("復元後に原本が変更されています。現在の資料を保持して確認し直してください。")

    def remove_candidate(self, f, restored, preserved, *, before_delete=None, on_unsent=None,
                         observe_only=False, legacy_index_first=False, old_cursor=None, new_cursor=None):
        target, doc = self._rollback_pair(f, old_cursor)
        self._restored_source(f, restored, preserved)
        renamed = f["staged"]["targetPath"] != restored["path"]
        if target is None:
            if renamed and self.storage.metadata(f["staged"]["targetPath"]) is not None:
                raise DeletionBlocked("新版の保存先に、この受付で登録したことを確認できない原本があります。")
            return True
        if (observe_only or legacy_index_first) and doc is not None:
            return False
        if doc is not None and before_delete is None:
            raise DeletionBlocked("新版の文書IDを削除する前に、元の受付へ送信記録を保存できることをご確認ください。")
        if renamed:
            current = self.storage.metadata(target["path"])
            if observe_only and not legacy_index_first:
                if current is not None:
                    raise DeletionBlocked("新版の保存先に原本が見つかりました。削除要求は再送しません。")
                return True
            retired = self._withdraw_candidate_source(f, restored, preserved, target, doc, current, old_cursor,
                                                     legacy_index_first=legacy_index_first, new_cursor=new_cursor)
            if not retired:
                return False
        if observe_only or legacy_index_first:
            return doc is None

        def index_target():
            identity, live = self._rollback_pair(f, old_cursor)
            if identity != target:
                raise DeletionBlocked("新版の原本または文書IDが確認時から変わりました。")
            current = self.storage.metadata(target["path"])
            if ((renamed and current is not None)
                    or (current and str(current["generation"]) == target["generation"])):
                raise DeletionBlocked("新版の保存先に原本があるため、文書IDは保持されています。")
            if live is not None:
                approval, _ = self.storage.receipt(f["archive"] + "/rollback-source.json")
                if not isinstance(approval, dict) or approval.get("source") != target:
                    raise DeletionBlocked("この受付で取り消す新版の原本を特定できず、文書IDは保持されています。")
                if renamed:
                    proof, _ = self.storage.receipt(f["archive"] + "/withdrawn-source.json")
                    if not self._valid_source_retirement(proof, approval):
                        raise DeletionBlocked("新版の原本の削除を確認できず、文書IDは保持されています。")
            self._restored_source(f, restored, preserved)
            return live

        return self._guarded_index_delete(target["docId"], index_target, before_delete, on_unsent, require_intent=True)

    def _withdraw_candidate_source(self, f, restored, preserved, target, doc, current, old_cursor, *,
                                   legacy_index_first, new_cursor):
        if current is None and doc is None:
            return True
        if current is None:
            approval, _ = self.storage.receipt(f["archive"] + "/rollback-source.json")
            if not isinstance(approval, dict) or approval.get("source") != target:
                raise SourceDeleteUnconfirmed("新版の原本が見つからず、この受付での削除を確認できません。")
        else:
            approval = self._rollback_source_approval(f, target, current)

        def guard():
            identity, live = self._rollback_pair(f, old_cursor)
            if identity != target or (live is None) != (doc is None):
                raise DeletionBlocked("新版の削除要求の記録中に文書IDが変わりました。")
            if legacy_index_first and self._searchable(f["newRow"], new_cursor):
                raise SearchObservationPending("旧受付の新版が検索結果から消えるまで、原本を保持します。")
            self._rollback_source_approval(f, target, self.storage.metadata(target["path"]))
            self._restored_source(f, restored, preserved)

        return self._retire_source(target, current, approval, f["archive"] + "/withdrawing-source.json",
                                   f["archive"] + "/withdrawn-source.json", guard)

    def restoration_visible(self, f, restored, preserved, new_cursor=None, old_cursor=None):
        row = f["newRow"]
        target = f["staged"]["targetPath"]
        renamed = target != restored["path"]
        verify_source_and_manifests(self, restored["path"], restored["generation"],
                                    [(f["archive"] + "/manifest.jsonl", f.get("manifestGeneration"))])
        if renamed and self.storage.metadata(target):
            return False
        old = self._old_document(restored)
        if not old or self.candidate_present(row):
            return False
        old_query = {"id": restored["docId"], "structData": {"title": search_title(old, restored["path"])}}
        if self._searchable(row, new_cursor) or not self._searchable(old_query, old_cursor):
            return False
        # Search can span several pages. Recheck the pinned source, document
        # ownership and both live IDs before accepting those search results.
        self._restored_source(f, restored, preserved, require_candidate_absent=True)
        return not self.candidate_present(row) and not (renamed and self.storage.metadata(target))

    def untracked_restore_safe(self, frozen):
        # Pre-token workers could clear the operation when starting recovery.
        # A promoted source alone cannot tell us whether they sent an import.
        installed, _ = self.storage.receipt(frozen["archive"] + "/installed.json")
        if installed is None:
            return True
        if not isinstance(installed, dict) or installed.get("id") != frozen["newRow"]["id"]:
            raise VersionConflict("旧受付の原本とインポートの記録を照合できません。")
        return self.import_quiescent()

    def restoration_observation(self, frozen, restored, preserved, receipt, new_cursor=None, old_cursor=None):
        self._approved_manifest(frozen)
        current = self.storage.metadata(restored["path"])
        superseded = not current or str(current["generation"]) != restored["generation"]
        pending = False
        if not receipt.get("importTerminal") and any(receipt.get(k) for k in ("operation", "attemptToken", "uncertain")):
            state, _ = self.previous_submission(frozen, receipt, read_only=True)
            pending = state == "pending" or (state == "unknown" and not (
                self.candidate_present(frozen["newRow"]) and self.import_quiescent()))
        elif not receipt.get("importTerminal") and frozen.get("approvalFormat") != 2:
            pending = not self.untracked_restore_safe(frozen)
        if pending:
            return "review" if superseded else "awaiting_restore"
        if superseded:
            # A later original makes this a historical receipt. A still-visible
            # candidate must be reconciled before that receipt can be reused.
            candidate = frozen["newRow"]
            if self.candidate_present(candidate) or self._searchable(candidate, new_cursor):
                return "review"
            return "superseded" if retired_by(self.storage, self.lib, restored) else "review"
        return ("verified" if self.restoration_visible(frozen, restored, preserved, new_cursor, old_cursor)
                else "verifying_restoration")
