"""Scoped Storage and Discovery Engine operations for metadata-based registration."""
from contextlib import nullcontext
from hashlib import sha256
from pathlib import PurePosixPath
import logging
import re
from unicodedata import normalize
from uuid import UUID, uuid4

from requests import HTTPError

from app.domain.rag_diagnostics import document_parse_failure, exception_diagnostic, import_guidance
from app.domain.material_paths import check_path_owners, citation_paths, comparison_path, path_reservation
from app.domain.rag_versions import DocumentParseFailure, MIME_TYPES, VersionConflict, replacement_metadata_supported
from app.repositories.material_catalog import CLOUD_ERRORS, InventoryUnavailable, MaterialCatalog
from app.repositories.material_storage import MaterialStorage, upload_metadata
from app.repositories.rag_versions import VertexLibrary
from app.services.material_manifests import build_registration_row, matches_confirmed_row
from app.services.rag_versions import matches


class ImportRejected(Exception):
    """The service explicitly rejected the request without accepting an import."""


class ImportAlreadyClaimed(VersionConflict):
    """Another sender owns this attempt, or its unsent gate was cancelled."""


class RegistrationIndex(VertexLibrary):
    def valid_operation(self, name):
        tail = self._scoped_tail(name)
        return (len(tail) == 2 and tail[0] == "operations" and
                re.fullmatch(r"[a-zA-Z0-9_-]+", tail[1]) is not None)

    def _attempt_prefix(self, uri, attempt_token):
        token = str(UUID(attempt_token))
        root = f"gs://{self.library.bucket}/_monitor_uploads/v1/{self.library.bu}/{self.library.id}/"
        if not uri.startswith(root) or not uri.endswith("/manifest.jsonl") or token != attempt_token:
            raise VersionConflict("登録の受付と manifest の保存先を照合できません。")
        return uri.removesuffix("manifest.jsonl") + f"import-errors/{token}/"

    def _operation_receipt(self, prefix):
        # Keep the return receipt outside the empty directory reserved for Vertex.
        return prefix.removeprefix(f"gs://{self.library.bucket}/").rstrip("/") + ".json"

    def prepare_submission(self, uri, attempt_token):
        prefix = self._attempt_prefix(uri, attempt_token)
        storage = MaterialStorage(self.http, self.library)
        marker = prefix.removeprefix(f"gs://{self.library.bucket}/")
        # Vertex requires an existing empty error directory. Its sibling receipt is a
        # write-once dispatch gate. Neither object is visible in the business folders.
        response = storage._insert(marker, "application/x-directory", b"", {}, "0")
        response.raise_for_status()
        gate = {"manifest": uri, "attempt": attempt_token, "state": "ready"}
        if not storage.save_receipt(self._operation_receipt(prefix) + ".dispatch", gate, "0", {}):
            raise VersionConflict("インポートの受付番号がすでに使われています。")

    def _claim_dispatch(self, storage, prefix, uri, token, state):
        path = self._operation_receipt(prefix) + ".dispatch"
        # Private to this invocation, not to the attempt or the Job. Only this
        # stack frame can prove it has yet to issue the Vertex request.
        sender = str(uuid4()) if state == "sending" else None
        for retry in range(4):
            try:
                gate, generation = self._dispatch_gate(storage, path, uri, token)
                if gate is None:
                    return False
                if gate["state"] != "ready":
                    return gate["state"] == state and (sender is None or gate.get("sender") == sender)
                updated = {**gate, "state": state}
                if sender is not None:
                    updated["sender"] = sender
                if storage.save_receipt(path, updated, generation, {}):
                    return True
            except CLOUD_ERRORS:
                if retry == 3:
                    raise
        return False

    def submission_state(self, uri, attempt_token):
        return self.submission_result(uri, attempt_token)[0]

    @staticmethod
    def _dispatch_gate(storage, path, uri, token):
        gate, generation = storage.receipt(path)
        if gate is not None and (
            not isinstance(gate, dict) or gate.get("attempt") != token or gate.get("manifest") != uri
            or gate.get("state") not in {"ready", "sending", "cancelled"}
        ):
            raise VersionConflict("送信状況と確認済みの manifest が一致しません。")
        return gate, generation

    def dispatch_ready(self, uri, attempt_token):
        prefix = self._attempt_prefix(uri, attempt_token)
        storage = MaterialStorage(self.http, self.library)
        gate, _ = self._dispatch_gate(storage, self._operation_receipt(prefix) + ".dispatch", uri, attempt_token)
        return gate is not None and gate["state"] == "ready"

    def submission_result(self, uri, attempt_token, *, read_only=False):
        # ImportDocumentsMetadata contains counts and timestamps, but no input URI.
        # Only the terminal ImportDocumentsResponse echoes our unique error directory.
        if not attempt_token:
            return "unknown", None
        prefix = self._attempt_prefix(uri, attempt_token)
        storage = MaterialStorage(self.http, self.library)
        terminal_path = self._operation_receipt(prefix) + ".terminal"
        terminal, _ = storage.receipt(terminal_path)
        if terminal is not None:
            if (not isinstance(terminal, dict) or terminal.get("manifest") != uri
                    or terminal.get("attempt") != attempt_token or not self.valid_operation(terminal.get("operation"))
                    or terminal.get("outcome") not in {"failed", "succeeded"}
                    or not isinstance(terminal.get("diagnostic"), (dict, type(None)))):
                raise VersionConflict("インポートの完了記録と受付を照合できません。")
            return terminal["outcome"], terminal.get("diagnostic")

        def observed(operation, outcome, diagnostic):
            if not read_only and outcome in {"failed", "succeeded"}:
                # Keep confirmed terminal evidence even if the worker's next save
                # fails and Vertex subsequently expires the operation.
                proof = {"manifest": uri, "attempt": attempt_token, "operation": operation,
                         "outcome": outcome, "diagnostic": diagnostic}
                if not storage.save_receipt(terminal_path, proof, "0", {}):
                    prior, _ = storage.receipt(terminal_path)
                    if (not isinstance(prior, dict) or prior.get("manifest") != uri
                            or prior.get("attempt") != attempt_token or prior.get("outcome") != outcome
                            or not self.valid_operation(prior.get("operation"))
                            or self._scoped_tail(prior["operation"]) != self._scoped_tail(operation)
                            or not isinstance(prior.get("diagnostic"), (dict, type(None)))):
                        raise VersionConflict("インポートの完了記録と受付を照合できません。")
                    return outcome, prior.get("diagnostic")
            return outcome, diagnostic

        receipt, _ = storage.receipt(self._operation_receipt(prefix))
        if receipt is not None:
            if not isinstance(receipt, dict) or receipt.get("manifest") != uri or receipt.get("attempt") != attempt_token:
                raise VersionConflict("インポートの受付と処理番号を照合できません。")
            if receipt.get("outcome") == "rejected" and "operation" not in receipt:
                return "failed", None
            if not self.valid_operation(receipt.get("operation")):
                raise VersionConflict("インポートの受付と処理番号を照合できません。")
            state, diagnostic = self.operation(receipt["operation"])
            if state != "missing":
                return observed(receipt["operation"], {"waiting": "pending", "done": "succeeded", "failed": "failed"}[state], diagnostic)
        if not read_only and self._claim_dispatch(storage, prefix, uri, attempt_token, "cancelled"):
            # This CAS won against the only permitted POST. Even a delayed old worker
            # must now fail its own CAS, so a fresh attempt can safely retry.
            return "failed", None
        path = self.library.resource + "/branches/0/operations"
        cursor_path = self._operation_receipt(prefix) + ".scan"
        cursor, generation = storage.receipt(cursor_path)
        token = (cursor or {}).get("pageToken", "")
        seen = set()
        # Walk a large store over multiple worker steps so one missing acknowledgement
        # cannot monopolize the whole Job. New operations are seen on the next pass.
        for _ in range(3):
            try:
                page = self._api("GET", path, params={"pageToken": token, "pageSize": 100}) or {}
            except HTTPError as exc:
                if not token or exc.response is None or exc.response.status_code != 400:
                    raise
                token = ""
                break
            for op in page.get("operations", []):
                if not isinstance(op, dict):
                    continue
                reply = op.get("response") or {}
                if not isinstance(reply, dict) or not isinstance(reply.get("errorConfig"), dict):
                    continue
                if (op.get("done") is True and self.valid_operation(op.get("name"))
                        and reply.get("@type") == "type.googleapis.com/google.cloud.discoveryengine.v1.ImportDocumentsResponse"
                        and (reply.get("errorConfig") or {}).get("gcsPrefix") == prefix):
                    state, diagnostic = self.operation_result(op)
                    return observed(op["name"], "failed" if state == "failed" else "succeeded", diagnostic)
            token = page.get("nextPageToken")
            if not token or token in seen:
                token = ""
                break
            seen.add(token)
        if (token or cursor) and not read_only:
            storage.save_receipt(cursor_path, {"pageToken": token}, generation, {})
        return "unknown", None

    def _remember(self, storage, prefix, receipt):
        try:
            path = self._operation_receipt(prefix)
            if not storage.save_receipt(path, receipt, "0", {}) and storage.receipt(path)[0] != receipt:
                raise VersionConflict("同じ送信受付に異なるインポート結果があります。")
        except CLOUD_ERRORS as exc:
            # The main journal can still persist the result inside the worker.
            logging.getLogger(__name__).warning("Could not save import acknowledgement (%s)", type(exc).__name__)

    def submit_manifest(self, uri, *, attempt_token=None):
        request = {"gcsSource": {"inputUris": [uri], "dataSchema": "document"},
                   "reconciliationMode": "INCREMENTAL", "autoGenerateIds": False}
        if attempt_token is not None:
            prefix = self._attempt_prefix(uri, attempt_token)
            storage = MaterialStorage(self.http, self.library)
            if not self._claim_dispatch(storage, prefix, uri, attempt_token, "sending"):
                raise ImportAlreadyClaimed("この受付は送信済みの可能性があります。登録状況を確認します。")
            request["errorConfig"] = {"gcsPrefix": prefix}
        try:
            result = self._api("POST", self.docs + ":import", json=request)
        except HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else 0
            if 400 <= code < 500 and code != 408:
                if attempt_token is not None:
                    self._remember(storage, prefix, {"manifest": uri, "attempt": attempt_token, "outcome": "rejected"})
                raise ImportRejected("RAG検索に登録できませんでした。"
                                     + import_guidance(exception_diagnostic(exc)["category"])) from exc
            raise
        name = (result or {}).get("name")
        if not self.valid_operation(name):
            raise VersionConflict("登録の処理番号を確認できません。登録結果を確認してください。")
        if attempt_token is not None:
            self._remember(storage, prefix, {"manifest": uri, "attempt": attempt_token, "operation": name})
        return name


class RegistrationCloud:
    def __init__(self, http, lib):
        self.lib = lib
        self.storage = MaterialStorage(http, lib)
        self.index = RegistrationIndex(lib)
        self.index.http = http

    def original_selection(self, selections, *, sessions):
        catalog = MaterialCatalog(sessions=sessions)
        return catalog.select_originals(self.lib, selections)

    def hash_original(self, source):
        # Pin the read itself to the confirmed generation. Do not buffer or
        # annotate pre-existing objects; their metadata may belong to other tools.
        checksum = sha256()
        size = 0
        with self.storage.http.get(self.storage.object_url(source["path"]),
                                   params={"alt": "media", "generation": source["generation"]},
                                   timeout=(5, 40), stream=True) as response:
            if response.status_code in (404, 412):
                raise VersionConflict("原本が変更されました。フォルダで現在の版を選び直してください。")
            response.raise_for_status()
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                size += len(chunk)
                if size > source["size"]:
                    raise VersionConflict("原本のサイズが確認時と異なります。現在の版を選び直してください。")
                checksum.update(chunk)
        if size != source["size"]:
            raise InventoryUnavailable("the pinned original could not be read completely")
        return checksum.hexdigest()

    def check_source_upload_receipt(self, source, row):
        """A pre-upgrade ordinary Job may be importing without the new path marker."""
        from uuid import UUID
        from app.services.material_registrations import RegistrationContext, upload_path_released
        from app.services.material_upload_batches import StoredOwner, UploadIssue, paths

        info = self.storage.metadata(source["path"])
        if not info or str(info["generation"]) != source["generation"]:
            raise VersionConflict("原本が変更されました。現在の版を選び直してください。")
        tags = info.get("metadata") or {}
        if not all(key in tags for key in ("monitor-owner", "monitor-batch", "monitor-file")):
            return
        try:
            owner = StoredOwner(tags["monitor-owner"])
            batch = UUID(tags["monitor-batch"])
            key = str(UUID(tags["monitor-file"]))
            base = paths(self.lib, owner)
            stored, _ = self.storage.receipt(f"{base}/registrations/{batch}.json")
            if stored is None:
                return
            ctx = RegistrationContext(self.lib, owner, batch, self)
            ctx.validate(stored)
            item = ctx.items[key]
            if (item["targetPath"] != source["path"] or item["generation"] != source["generation"]
                    or item["sha256"] != row["structData"]["content_sha256"]):
                raise ValueError("upload identity mismatch")
        except (ValueError, TypeError, KeyError, UploadIssue) as exc:
            raise VersionConflict("保管時の受付と現在の原本を照合できません。資料を確認してください。") from exc
        if not upload_path_released(stored, key):
            raise UploadIssue(409, "同じ原本のアップロード受付で検索登録が進行中です。その受付の完了後に再確認してください。")

    def final_inventory(self):
        from app.domain.material_originals import OriginalInventory
        catalog = MaterialCatalog(sessions=lambda: nullcontext(self.storage.http))
        return OriginalInventory(catalog._snapshot(self.lib, fresh=True))

    def check_original_registration(self, source, row):
        self.check_source_upload_receipt(source, row)
        inventory = self.final_inventory()
        if not inventory.complete:
            raise InventoryUnavailable("incomplete original registration inventory")
        current = inventory.sources.get(source["path"])
        if (not current or current["generation"] != source["generation"] or current["size"] != source["size"]):
            raise VersionConflict("原本が確認時の版から変わりました。フォルダで現在の版を選び直してください。")
        verdict = inventory.classify(current)
        if verdict["registrationStatus"] == "eligible":
            # Even if its URL or URI has changed, another document could have our ID.
            self.current_document(row, allow_self_parent=True)
            return
        if (verdict["registrationStatus"] == "registered" and verdict["documentId"] == row["id"]
                and self.current_document(row, allow_self_parent=True)):
            return
        raise VersionConflict(verdict["reason"] or "別の登録資料があります。文書IDと保存先を確認してください。")

    def references(self):
        catalog = MaterialCatalog(sessions=lambda: nullcontext(self.storage.http))
        refs, complete, _ = catalog._scan(self.lib, index=True)
        if not complete:
            raise InventoryUnavailable("incomplete source-to-document inventory")
        return refs

    def source_paths(self):
        catalog = MaterialCatalog(sessions=lambda: nullcontext(self.storage.http))
        sources, complete, _ = catalog._scan(self.lib, index=False)
        if not complete:
            raise InventoryUnavailable("incomplete original path inventory")
        return sources

    def check_file(self, item, batch_id, owner, *, read_bytes=False):
        prefix = "gs://" + self.lib.bucket + "/"
        name = item["uri"].removeprefix(prefix)
        info = self.storage.metadata(name)
        tags = {"monitor-batch": batch_id, "monitor-file": item["fileId"], "monitor-owner": owner,
                "sha256": item["sha256"]}
        if (not info or str(info["generation"]) != item["generation"] or upload_metadata(info) != tags
                or str(info.get("size")) != str(item["size"])):
            raise VersionConflict("アップロード後に原本が変更されています。対象のファイルを確認してください。")
        if not read_bytes:
            return None
        with self.storage.http.get(self.storage.object_url(name), params={
            "alt": "media", "generation": item["generation"]
        }, timeout=(5, 40), stream=True) as response:
            response.raise_for_status()
            payload = bytearray()
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if len(payload) + len(chunk) > item["size"]:
                    raise VersionConflict("原本のサイズがアップロード時と異なります。")
                payload.extend(chunk)
        if len(payload) != item["size"] or sha256(payload).hexdigest() != item["sha256"]:
            raise VersionConflict("原本の内容がアップロード時と異なります。")
        return bytes(payload)

    def row(self, item):
        old = item.get("old")
        document = None
        if old:
            path = item["targetPath"]
            if normalize("NFC", old["path"]).casefold() == normalize("NFC", path).casefold():
                raise VersionConflict("旧版と同じ名前です。旧版を残すため、別の名前で新版を用意してください。")
            info = self.storage.metadata(old["path"])
            document = self.index.document(old["docId"])
            if (not info or str(info["generation"]) != old["generation"] or not document
                    or not document.get("name") or (document.get("content") or {}).get("uri")
                    != f"gs://{self.lib.bucket}/{old['path']}"):
                raise VersionConflict("旧資料の内容または検索登録が変わりました。旧資料を選び直してください。")
            if not replacement_metadata_supported(document):
                raise VersionConflict("旧資料の閲覧制限または個別の登録設定を引き継げません。管理者に確認してください。")
        row = build_registration_row(self.lib, item, item["targetPath"], document,
                                     source_generation=item["generation"] if not old else None)
        if old and row["id"] == old["docId"]:
            raise VersionConflict("新版と旧版の文書IDが重なっています。")
        return row

    def prepare(self, item, batch_id, owner, expected):
        data = self.check_file(item, batch_id, owner, read_bytes=True)
        if not matches_confirmed_row(self.row(item), expected):
            raise VersionConflict("確認時のメタデータと一致しません。")
        generation = item["generation"]
        if item.get("old"):
            suffix = PurePosixPath(item["targetPath"]).suffix.lower()
            tags = {"monitor-source-file": item["fileId"], "monitor-batch": batch_id,
                    "monitor-owner": owner, "sha256": item["sha256"]}
            # Older accepted registrations can still promote a renamed original.
            # They share the same destination gate as a new upload or cutover.
            from app.services.material_upload_batches import MaterialUploadBatches
            target = item["targetPath"]
            key = path_reservation(self.lib, target)
            claim = {"owner": owner, "registrationBatch": batch_id, "fileId": item["fileId"]}
            MaterialUploadBatches.reserve_add(self.storage, self.storage.http, self.lib, key, claim)
            wrote = False
            known = False
            try:
                claimed = {comparison_path(target), *citation_paths(self.lib, expected["structData"])}
                allowed = {(target, expected["id"]), (item["old"]["path"], item["old"]["docId"])}
                check_path_owners(claimed, self.source_paths(), self.references(), {target, item["old"]["path"]}, allowed)
                wrote = True
                generation = self.storage.insert_original(target, MIME_TYPES[suffix], data, tags)
                known = True
                if generation is None:
                    raise VersionConflict("新版の保存先に別の資料があります。既存のファイルは保管されています。")
            finally:
                if not wrote or known:
                    current, version = self.storage.receipt(key)
                    if current == claim:
                        self.storage.save_receipt(key, {"available": True}, version, {})
        return generation

    def reserve_uploaded_registration(self, item, batch_id, owner):
        # An uploaded object may also appear in the "existing originals" folder.
        # Both entry points must fence the same source until the import is settled.
        from app.services.material_upload_batches import MaterialUploadBatches
        key = path_reservation(self.lib, item["targetPath"])
        marker = {"owner":owner, "uploadRegistration":batch_id, "fileId":item["fileId"]}
        MaterialUploadBatches.reserve_add(self.storage, self.storage.http, self.lib, key, marker)

    def current_document(self, row, *, allow_self_parent=False):
        doc = self.index.document(row["id"])
        if doc is None:
            return False
        if not doc.get("name") or not matches(doc, row, allowed_self_parent=row["id"] if allow_self_parent else None):
            raise VersionConflict("同じ文書IDに異なる登録内容があります。資料の登録を停止しました。")
        if allow_self_parent:
            failure = document_parse_failure(doc)
            if failure:
                raise DocumentParseFailure(failure)
        return True

    def check_generation(self, item, generation):
        info = self.storage.metadata(item["targetPath"])
        if not info or str(info["generation"]) != generation:
            raise VersionConflict("登録対象の原本が変更されています。現在の資料を確認してください。")

    def write_manifest(self, path, data, batch_id):
        generation = self.storage.insert_original(path, "application/x-ndjson", data, {
            "monitor-batch": batch_id, "sha256": sha256(data).hexdigest()})
        if not generation:
            raise VersionConflict("登録用メタデータの保存先に別の内容があります。")
        return generation
