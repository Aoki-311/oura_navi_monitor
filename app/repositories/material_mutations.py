"""Operate on one pinned pair of Cloud Storage and Vertex identities at a time."""
from hashlib import sha256
import json
from pathlib import PurePosixPath
import re
from urllib.parse import quote
from uuid import UUID

from app.domain.material_paths import check_path_owners, citation_paths, comparison_path, destination
from app.domain.rag_diagnostics import import_guidance
from app.domain.rag_versions import VersionConflict, canonical_lcs_document, digest
from app.repositories.material_catalog import CATALOG, InventoryUnavailable, business_file
from app.repositories.material_registration import ImportRejected, RegistrationCloud
from app.services.material_manifests import build_registration_row, encode_registration_manifest
from app.services.material_replacement_metadata import replacement_metadata
from app.services.material_upload_batches import OldObject


class OriginalChanged(VersionConflict):
    """The live original differs from the version approved for this operation."""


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

    def _references(self, old, staged, row, *, starting=False, verify_paths=False):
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

        if row and verify_paths:
            allowed = {(old["path"], old["docId"]), (staged["targetPath"], row["id"])}
            identities = {comparison_path(old["path"]), comparison_path(staged["targetPath"])}
            identities.update(citation_paths(self.lib, row["structData"]))
            check_path_owners(identities, self.source_paths(), refs, {old["path"], staged["targetPath"]}, allowed)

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
        previous_manifest = None
        if self.lib.bu == "lcs":
            # A worker can stop after writing the archive and manifest but before
            # saving the frozen plan. Preserve the original bytes on resumption.
            bundle, _ = self.storage.receipt(archive + "/original.json")
            if bundle is not None:
                archived = bundle.get("document") if isinstance(bundle, dict) else None
                if (not isinstance(archived, dict) or bundle.get("originalObject") != src
                        or digest(canonical_lcs_document(archived)) != digest(canonical_lcs_document(saved))):
                    raise OriginalChanged("旧版の登録内容が確認時から変更されています。")
                saved = archived
                if staged:
                    previous_manifest, _ = self.storage.receipt(archive + "/manifest.jsonl")
        row = review = None
        if staged:
            self.check_file(staged, staged["uploadBatchId"], owner)
            row, review = replacement_metadata(self.lib, staged, saved,
                                               legacy_ownership_fields=legacy_ownership_fields(previous_manifest))
            if self.current_document(row):
                raise VersionConflict("同じ文書IDの新版が既に登録されています。新たな差し替えは開始できません。")
        self._references(old, staged, row, starting=True, verify_paths=True)
        title = search_title(saved, old["path"])
        f = dict(old=old, staged=staged, owner=owner, archive=archive, oldDigest=digest(saved),
                 oldTitle=title, newRow=row, oldMetageneration=src.get("metageneration"))
        if staged:
            f["metadataReview"] = review
            f["metadataBinding"] = digest([archive, f["oldDigest"], staged, row, review])
            # Never adopt a different uploader’s object at the destination.
            if staged["targetPath"] != old["path"] and self.storage.metadata(staged["targetPath"]):
                self._own_source(f, required=True)
        f["backupGeneration"] = self._archive_original(old, src, archive + "/original")
        backup = json_bytes({"document": saved, "originalObject": src})
        f["metadataGeneration"] = self._immutable(archive + "/original.json", backup, "application/json")
        if row:
            f["manifestGeneration"] = self._immutable(archive + "/manifest.jsonl",
                                                      encode_registration_manifest([row]), "application/x-ndjson")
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
        if observed == f["oldDigest"] or self.lib.bu != "lcs":
            return observed
        bundle, version = self.storage.receipt(f["archive"] + "/original.json")
        archived = bundle.get("document") if isinstance(bundle, dict) else None
        if (version != f["metadataGeneration"] or not isinstance(archived, dict)
                or digest(archived) != f["oldDigest"]):
            raise VersionConflict("旧版のメタデータと復旧情報が一致しません。")
        if digest(canonical_lcs_document(archived)) == digest(canonical_lcs_document(current)):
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
        if (current and current.get("metadata") == self._tags(f) and str(current.get("size")) == str(item["size"])):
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
        if (not observed or not current or str(current["generation"]) != observed
                or str(current.get("metageneration")) != "1"):
            raise OriginalChanged("新版の原本が書き込み後に更新されています。現在の原本は保持されています。")
        return observed

    def _installed(self, f):
        observed = self._installed_generation(f)
        proof, _ = self.storage.receipt(f["archive"] + "/installed.json")
        if proof != {"generation": observed, "id": f["newRow"]["id"]}:
            raise VersionConflict("新版の原本が登録時の版と一致しません。")

    def promote(self, f):
        self._require_uniform_access()
        self._backups(f)
        old, item = f["old"], f["staged"]
        if self._checked_old(f) is None:
            raise VersionConflict("新版の登録前に旧文書IDが見つからなくなりました。")
        self._references(old, item, f["newRow"], starting=True, verify_paths=True)
        generation = self._own_source(f)
        if not generation:
            original = self.storage.metadata(old["path"])
            if (not original or str(original["generation"]) != old["generation"]
                    or original.get("metageneration") != f["oldMetageneration"]):
                raise OriginalChanged("旧版の原本が変更されています。")
            data = self.check_file(item, item["uploadBatchId"], f["owner"], read_bytes=True)
            guard = old["generation"] if item["targetPath"] == old["path"] else "0"
            meta_guard = f["oldMetageneration"] if guard != "0" else None
            result = self.storage._insert(item["targetPath"], f["newRow"]["content"]["mimeType"], data,
                                          self._tags(f), guard, metageneration=meta_guard)
            if result.status_code != 412:
                result.raise_for_status()
        generation = self._installed_generation(f)
        self._immutable(f["archive"] + "/installed.json",
                        json_bytes({"generation": generation, "id": f["newRow"]["id"]}), "application/json")
        return generation

    def submit(self, f):
        self._require_uniform_access()
        self._installed(f)
        self._backups(f)
        self._references(f["old"], f["staged"], f["newRow"], verify_paths=True)
        self.current_document(f["newRow"])
        name = f["archive"] + "/manifest.jsonl"
        obj = self.storage.metadata(name)
        if not obj or str(obj["generation"]) != f["manifestGeneration"]:
            raise VersionConflict("新版のメタデータが変更されています。")
        return self.index.submit_manifest(f"gs://{self.lib.bucket}/{name}")

    def operation(self, name):
        state, detail = self.index.operation(name)
        if state == "failed":
            advise = import_guidance((detail or {}).get("category"))
            raise ImportRejected("新版をRAG検索に登録できませんでした。" + advise)
        return "pending" if state == "waiting" else state

    def new_visible(self, f):
        self._installed(f)
        row = f["newRow"]
        return self.current_document(row) and self.index.searchable(row)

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

    def remove_old_doc(self, f):
        self._require_uniform_access()
        self._backups(f)
        old = f["old"]
        self._old_source(f, can_be_missing=False)
        self._references(old, f["staged"], f["newRow"], verify_paths=True)
        if self._checked_old(f) is not None:
            self.index.delete(old["docId"])

    def remove_old_source(self, f):
        self._require_uniform_access()
        self._backups(f)
        old = f["old"]
        if self._checked_old(f) is not None:
            return False  # Vertex GET may briefly lag the accepted DELETE.
        self._references(old, f["staged"], f["newRow"])
        if self._old_source(f, can_be_missing=True):
            guard = {"ifGenerationMatch": old["generation"]}
            if f["oldMetageneration"]:
                guard["ifMetagenerationMatch"] = f["oldMetageneration"]
            reply = self.storage.http.delete(self.storage.object_url(old["path"]), params=guard, timeout=(5, 30))
            if reply.status_code == 412:
                raise OriginalChanged("原本が別の版に変わったため削除を停止しました。")
            if reply.status_code != 404:
                reply.raise_for_status()

    def retained_after_delete(self, f):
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
        self._references(old, item, f["newRow"])
        if item and not self.new_visible(f):
            return False
        return not self.index.searchable({"id": old["docId"], "structData": {"title": f["oldTitle"]}})

    def old_absent(self, f):
        self._backups(f)
        if self._checked_old(f) is not None or self._old_source(f, can_be_missing=True):
            return False
        query = {"id": f["old"]["docId"], "structData": {"title": f["oldTitle"]}}
        return not self.index.searchable(query)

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
        if self._checked_old(f) is None:
            raise OriginalChanged("旧版の文書IDが見つかりません。資料を確認し直してください。")
        current = self.storage.metadata(f["old"]["path"])
        if (not current or str(current["generation"]) != f["old"]["generation"]
                or current.get("metageneration") != f["oldMetageneration"]):
            raise OriginalChanged("確認中に旧版の原本が変更されました。現在の原本を確認し直してください。")

    def retained_visible(self, old):
        if self.reselect(old) != old:
            raise VersionConflict("確認中に原本の版が変わりました。最新の原本をご確認ください。")
        document = self._old_document(old)
        if document is None:
            return False
        return self.index.searchable({"id": old["docId"], "structData": {"title": search_title(document, old["path"])}})

    def _restore_check(self, f):
        self._require_uniform_access()
        source = self._backups(f)
        if self._old_document(f["old"]) is None:
            raise VersionConflict("旧版の文書IDを確認できません。原本は変更していません。")
        self._references(f["old"], f["staged"], f["newRow"], starting=True)
        return source

    _RESTORE_PROPERTIES = ("contentType", "contentEncoding", "contentDisposition", "contentLanguage", "cacheControl",
                           "customTime", "storageClass", "metadata")

    def _original_matches(self, current, source):
        return bool(current and all(str(current.get(k, "")) == v for k, v in checksum_fields(source).items())
                    and all((current.get(k) or None) == (source.get(k) or None) for k in self._RESTORE_PROPERTIES))

    def restore_source(self, f):
        old, item = f["old"], f["staged"]
        source = self._restore_check(f)
        current = self.storage.metadata(old["path"])
        if not current:
            raise VersionConflict("旧版の原本が見つかりません。復元先をご確認ください。")
        if item["targetPath"] != old["path"]:
            # Another writer may have changed the original after promotion.
            # Roll back only this receipt's candidate and retain that new generation.
            if self.storage.metadata(item["targetPath"]):
                self._installed(f)
        elif not self._original_matches(current, source) and self._own_source(f):
            # An interrupted promote can have stored the bytes before the receipt.
            generation = self._installed_generation(f)
            self._immutable(f["archive"] + "/installed.json",
                            json_bytes({"generation": generation, "id": f["newRow"]["id"]}), "application/json")
            # Copy the pinned backup, restoring headers and custom metadata from
            # the original JSON, rather than copying internal backup labels.
            saved = self.storage.metadata(f["archive"] + "/original")
            url = self.storage.object_url(f["archive"] + "/original") + "/rewriteTo/b/" + self.lib.bucket + "/o/" + quote(old["path"], safe="")
            params = {"sourceGeneration": f["backupGeneration"], "ifGenerationMatch": str(current["generation"]),
                      "ifMetagenerationMatch": str(current["metageneration"])}
            if saved.get("metageneration"):
                params["ifSourceMetagenerationMatch"] = str(saved["metageneration"])
            if source.get("kmsKeyName"):
                params["destinationKmsKeyName"] = source["kmsKeyName"]
            props = {k: source[k] for k in self._RESTORE_PROPERTIES if source.get(k) is not None}
            props.setdefault("metadata", {})
            seen = set()
            while True:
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
        elif not self._original_matches(current, source):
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
        return restored, retained

    def _restored_source(self, f, restored, preserved):
        source = self._restore_check(f)
        current = self.storage.metadata(f["old"]["path"])
        doc = self._old_document(f["old"])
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
            if verified(latest):
                return
            if self.lib.bu == "lcs":
                for historical in set(legacy_restoration_digests(document_fields(doc))) - {latest}:
                    if verified(historical):
                        return
        raise OriginalChanged("復元後に原本が変更されています。現在の資料を保持して確認し直してください。")

    def remove_candidate(self, f, restored, preserved):
        self._restored_source(f, restored, preserved)
        row, item = f["newRow"], f["staged"]
        if self.current_document(row):
            installed, _ = self.storage.receipt(f["archive"] + "/installed.json")
            if not installed or installed.get("id") != row["id"]:
                raise VersionConflict("この受付で登録した新版であることを確認できません。")
            self.index.delete(row["id"])
            return False
        if item["targetPath"] != restored["path"]:
            obj = self.storage.metadata(item["targetPath"])
            if obj:
                self._installed(f)
                reply = self.storage.http.delete(self.storage.object_url(item["targetPath"]), params={
                    "ifGenerationMatch": str(obj["generation"]), "ifMetagenerationMatch": str(obj["metageneration"])},
                    timeout=(5, 30))
                if reply.status_code == 412:
                    raise VersionConflict("新版の原本が更新されたため削除を中止しました。")
                if reply.status_code != 404:
                    reply.raise_for_status()
        return True

    def restoration_visible(self, f, restored, preserved):
        self._restored_source(f, restored, preserved)
        if f["staged"]["targetPath"] != restored["path"] and self.storage.metadata(f["staged"]["targetPath"]):
            return False
        doc = self._old_document(restored)
        if not doc:
            return False
        old_query = {"id": restored["docId"], "structData": {"title": search_title(doc, restored["path"])}}
        return (not self.current_document(f["newRow"]) and not self.index.searchable(f["newRow"])
                and self.index.searchable(old_query))
