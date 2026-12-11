"""BU-scoped catalog of original GCS objects, Vertex document references, and admin material operations."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import json
import logging
import re
from threading import Lock
from time import monotonic
from unicodedata import normalize
from urllib.parse import quote
from uuid import uuid4

import google.auth
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from requests import RequestException

from app.domain.material_deletion import deletion_binding, deletion_evidence_issue, deletion_hierarchy_issue, deletion_source_issue
from app.domain.material_originals import (
    GENERATION, MANIFEST_MISMATCH, VERSION_MISMATCH, LegacyReceiptPointer, OriginalIndex, OriginalInventory,
    SourceObjects, manifest_fingerprint,
)
from app.domain.material_paths import check_path_owners, citation_paths, comparison_path
from app.domain.rag_diagnostics import document_parse_failure
from app.domain.rag_versions import (
    LIBRARIES, SEARCH_PROJECT_NUMBER, SearchObservationPending, VersionConflict, replacement_metadata_supported, stored_document_metadata,
)
from app.repositories.material_directory_requests import (
    delete_facts, deletion_locators, deletion_status, deletion_view, receipt_files, receipt_pointers,
)
from app.repositories.material_lineage import output_reviews
from app.repositories.material_parse_failures import apply_parse_failure, read_parse_failures


@dataclass(frozen=True)
class MaterialLibrary:
    id: str
    bu: str
    bucket: str
    folder: str

    @property
    def resource(self):
        return f"projects/lcs-general/locations/global/collections/default_collection/dataStores/{self.id}"


# Browsing MisW must not add its stores to the existing LCS mutation allowlist.
_MISW = (
    ("misw-product-base_1795660923957", "01_Product_base"),
    ("misw-product-knowledge_1795661003488", "02_Product_Knowledge"),
    ("misw-training-package_1795661058404", "03_Training_Package"),
    ("misw-product-competitor_1795661103371", "04_Product_competitor"),
    ("misw-internal-operation_1795661149850", "05_Internal_Operation"),
)
CATALOG = {
    lib.id: lib for lib in (
        *(MaterialLibrary(l.id, l.bu, l.bucket, l.folder) for l in LIBRARIES.values()),
        *(MaterialLibrary(i, "misw", "misw_rag_source", f) for i, f in _MISW),
    )
}


log = logging.getLogger(__name__)


class InventoryUnavailable(Exception):
    """The cloud result cannot establish the requested state."""


def safe_path(lib, path):
    parts = path.split("/")
    return (parts[0] == lib.folder and all(part and not part.startswith(".") for part in parts)
            and "\\" not in path and all(ord(c) >= 32 and c != "\x7f" for c in path))


def business_file(lib, path):
    return (safe_path(lib, path) and "/" in path and not path.lower().endswith(".jsonl")
            and path.rsplit("/", 1)[-1].casefold() not in {"thumbs.db", "desktop.ini"})


def authenticated_session():
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    return AuthorizedSession(creds)


CLOUD_ERRORS = (RequestException, GoogleAuthError, InventoryUnavailable)
_PAGE_LIMIT = 25
_SCAN_SECONDS = 10
_RESULT_LIMIT = 100


class MaterialCatalog:
    def __init__(self, sessions=authenticated_session, clock=monotonic):
        self.sessions = sessions
        self.clock = clock
        self._locks = {lib: Lock() for lib in CATALOG}
        self._cache = {}
        self._observations = {}

    @staticmethod
    def _objects(http, lib, prefix, token, *, directory=False):
        fields = "name,size,generation,metadata"
        if not directory:
            fields += ",metageneration,temporaryHold,eventBasedHold,retentionExpirationTime,retention"
        params = {"prefix": prefix, "fields": f"items({fields}),prefixes,nextPageToken",
                  "maxResults": 100 if directory else 1000}
        if directory:
            params["delimiter"] = "/"
        if token:
            params["pageToken"] = token
        response = http.get(f"https://storage.googleapis.com/storage/v1/b/{lib.bucket}/o",
                            params=params, timeout=(3, 8))
        response.raise_for_status()
        return response.json()

    @staticmethod
    def _file(lib, item):
        path = item["name"]
        return {"name": path.rsplit("/", 1)[-1], "path": path,
                "uri": f"gs://{lib.bucket}/{path}", "generation": item["generation"], "size": int(item["size"])}

    def folders(self, lib, folder, token):
        return self._folder_listing(lib, folder, token)[0]

    def _folder_listing(self, lib, folder, token):
        if not safe_path(lib, folder):
            raise ValueError("対象ライブラリのフォルダを指定してください。")
        prefix = folder + "/"
        with self.sessions() as http:
            page = self._objects(http, lib, prefix, token, directory=True)
        children = []
        for sub in page.get("prefixes", []):
            path = sub.removesuffix("/")
            if sub.startswith(prefix) and safe_path(lib, path) and "/" not in path[len(prefix):]:
                children.append({"name": path.rsplit("/", 1)[-1], "path": path})
        items = [item for item in page.get("items", []) if item["name"].startswith(prefix)
                 and "/" not in item["name"][len(prefix):] and business_file(lib, item["name"])]
        listing = {"prefix": folder, "folders": children, "files": [self._file(lib, item) for item in items],
                   "nextPageToken": page.get("nextPageToken", "")}
        return listing, {item["name"]: item["metadata"] for item in items if item.get("metadata")}

    @staticmethod
    def _documents(http, lib, token):
        params = {"pageSize": 1000,
                  "fields": "documents(name,id,content(uri,mimeType),structData,jsonData,parentDocumentId,"
                            "aclInfo,schemaId,indexStatus(errorSamples,indexTime,pendingMessage)),nextPageToken"}
        if token:
            params["pageToken"] = token
        response = http.get(f"https://discoveryengine.googleapis.com/v1/{lib.resource}/branches/default_branch/documents",
                            params=params, timeout=(3, 8))
        response.raise_for_status()
        return response.json()

    def _scan(self, lib, *, index):
        values = OriginalIndex() if index else SourceObjects()
        deadline = self.clock() + _SCAN_SECONDS
        token = ""
        unlinked = False
        document_paths = {}
        seen_tokens = set()
        bucket_prefix = f"gs://{lib.bucket}/"
        expected_parents = {
            lib.resource.replace("projects/lcs-general/", f"projects/{project}/") + f"/branches/{branch}/documents/"
            for project in ("lcs-general", SEARCH_PROJECT_NUMBER) for branch in ("0", "default_branch")
        }
        try:
            with self.sessions() as http:
                for page_number in range(_PAGE_LIMIT):
                    if page_number and self.clock() >= deadline:
                        break
                    if index:
                        page = self._documents(http, lib, token)
                        for doc in page.get("documents", []):
                            if not isinstance(doc, dict):
                                unlinked = True
                                values.unlinked_documents = True
                                continue
                            content = doc.get("content")
                            uri = content.get("uri") if isinstance(content, dict) else None
                            uri = uri if isinstance(uri, str) else ""
                            name = doc.get("name") if isinstance(doc.get("name"), str) else ""
                            parent, _, tail = name.rpartition("/")
                            doc_id = doc.get("id") if isinstance(doc.get("id"), str) else tail
                            parent_id = doc.get("parentDocumentId")
                            if isinstance(parent_id, str) and parent_id and parent_id != doc_id:
                                values.parents_with_children.add(parent_id)
                            source = uri[len(bucket_prefix):] if uri.startswith(bucket_prefix) else None
                            issue = ""
                            try:
                                metadata = stored_document_metadata(doc)
                            except VersionConflict:
                                metadata = {}
                                issue = "検索登録のメタデータを読み取れません。引用先と文書IDを確認してください。"
                                values.unreadable_metadata = True
                            if not issue and not replacement_metadata_supported({**doc, "id": doc_id}, allowed_self_parent=doc_id):
                                issue = "親文書、アクセス制限、または検索スキーマが通常の登録と異なります。登録先を確認してください。"
                            citations = citation_paths(lib, metadata)
                            valid_name = bool(tail and parent + "/" in expected_parents and tail == doc.get("id", tail))
                            status = doc.get("indexStatus")
                            index_time = (status.get("indexTime", "") if isinstance(status, dict)
                                          and not status.get("pendingMessage") and not status.get("errorSamples") else "")
                            values.observe(lib, source, uri, doc_id, metadata, citations,
                                           valid_name=valid_name, metadata_issue=issue, parse_failure=document_parse_failure(doc),
                                           index_time=index_time, content=content)
                            for key in citations:
                                values.citations.setdefault(key, set()).add((source, doc_id))
                            if not uri:
                                unlinked = True
                                values.unlinked_documents = True
                                continue
                            if not uri.startswith(bucket_prefix):
                                continue
                            path = uri[len(bucket_prefix):]
                            if not business_file(lib, path):
                                continue
                            if not valid_name:
                                values[path] = None
                            elif (previous := document_paths.setdefault(tail, path)) != path:
                                # A concurrent rewrite may surface the same ID on two pages.
                                values[previous] = values[path] = None
                            elif values.setdefault(path, set()) is not None:
                                values[path].add(tail)
                    else:
                        page = self._objects(http, lib, lib.folder + "/", token)
                        for item in page.get("items", []):
                            if business_file(lib, item["name"]):
                                path = item["name"]
                                record = self._file(lib, item)
                                protection = (str(item.get("metageneration", "")), deletion_source_issue(item))
                                if values.deletion_versions.setdefault(path, protection) != protection:
                                    values.deletion_versions[path] = ("", "一覧の取得中に原本が更新されました。もう一度検索してください。")
                                if item.get("metadata"):
                                    values.tags[path] = item["metadata"]
                                if values.setdefault(path, record) != record:
                                    values[path] = None
                    token = page.get("nextPageToken", "")
                    if not token:
                        return values, True, unlinked
                    if token in seen_tokens:
                        break
                    seen_tokens.add(token)
        except CLOUD_ERRORS as exc:
            log.warning("Incomplete %s inventory for %s (%s)", "Vertex" if index else "GCS", lib.id, type(exc).__name__)
        return values, False, unlinked

    def _snapshot(self, lib, *, fresh=False):
        with self._locks[lib.id]:
            cached = self._cache.get(lib.id)
            if not fresh and cached and self.clock() < cached[0]:
                return cached[1]
            sources, source_complete, _ = self._scan(lib, index=False)
            indexed, index_complete, unlinked = self._scan(lib, index=True)
            result = sources, source_complete, indexed, index_complete, unlinked
            ttl = 30 if source_complete and index_complete else 3
            self._cache[lib.id] = (self.clock() + ttl, result)
            return result

    _output_reviews = output_reviews

    def originals(self, lib, folder, token):
        page, tags = self._folder_listing(lib, folder, token)
        inventory = None
        if page["files"]:
            inventory = OriginalInventory(self._snapshot(lib, fresh=not token))
            page["files"] = [inventory.classify(source) for source in page["files"]]
            self._match_legacy_receipts(lib, inventory, page["files"], tags)
            self._apply_parse_failures(lib, inventory, page["files"])
            self._apply_search_state(lib, inventory, page["files"], tags)
        if not token:
            self._output_reviews(lib, folder, page["files"], page["folders"], inventory=inventory)
        self._apply_deletions(lib, folder, page["files"], selected=[r["path"] for r in page["files"]] if token else None,
                              include_missing=not token, folders=page["folders"])
        return page

    def _apply_deletions(self, lib, folder, rows, *, selected=None, include_missing=False,
                         missing=None, unavailable=None, folders=None):
        """Join exact source versions to accepted deletes, even after the original has gone."""
        from app.repositories.material_mutations import MutationCloud
        from app.repositories.material_storage import MaterialStorage
        from app.services.material_upload_batches import UploadIssue

        listed = {r["path"]: r for r in rows}
        with self.sessions() as http:
            locators = deletion_locators(http, lib, folder, selected)
        folder_paths = {item["path"] for item in folders or ()}
        def child_for(path):
            child = path[len(folder) + 1:].partition("/")
            return folder + "/" + child[0] if child[1] else None
        locators = {p: refs for p, refs in locators.items() if child_for(p) not in folder_paths}
        if not locators:
            return
        # Read each immutable request's current progress once per page. Never
        # infer an operation or its progress from the existence of a locator.
        keys = {(p["owner"], p["operation"]) for refs in locators.values() for p in refs}
        def journal(key):
            try:
                with self.sessions() as http:
                    return delete_facts(http, lib, *key)
            except (ValueError, TypeError, KeyError, UploadIssue, VersionConflict, *CLOUD_ERRORS):
                return None
        with ThreadPoolExecutor(max_workers=min(6, len(keys))) as workers:
            records = dict(zip(keys, workers.map(journal, keys)))

        def observe(path):
            source = listed.get(path)
            if not source and not include_missing:
                return None
            with self.sessions() as http:
                if not source and selected is None:
                    # On a paged listing an existing object may simply be on a
                    # later page. Only missing objects need a progress-only row.
                    if MaterialStorage(http, lib).metadata(path) is not None:
                        return None
                if unavailable is not None and path in unavailable:
                    return None
                cloud = MutationCloud(http, lib)
                states = []
                rejected = []
                removed_ids = set()
                removed_generations = set()
                for locator in locators[path]:
                    journal_rows = records[(locator["owner"], locator["operation"])]
                    if journal_rows is None or locator.get("settled") and path not in journal_rows:
                        states.append((locator, {"stage": "verifying_absence", "status": "failed",
                                                 "errorKind": "delete_receipt_unavailable",
                                                 "error": "削除受付を照合できません。元の受付を確認してください。"}))
                        continue
                    entry = journal_rows.get(path)
                    if entry is None:  # consent never committed
                        continue
                    old = entry["old"]
                    if any(old[k] != locator[k] for k in ("path", "docId", "generation")):
                        states.append((locator, {"stage": "verifying_absence", "status": "failed",
                                                 "errorKind": "delete_conflict", "error": "削除受付とGCSバージョンが一致しません。"}))
                        continue
                    view = deletion_view(cloud, lib, entry)
                    if view["status"] == "completed":
                        removed_ids.add(old["docId"])
                        if entry.get("frozen"):
                            removed_generations.add(old["generation"])
                    elif entry.get("errorKind") == "delete_blocked" and not entry.get("frozen"):
                        # This rejected selection never took possession. Keep
                        # its warning on its own generation, not on a successor.
                        if not source or source["generation"] == old["generation"]:
                            rejected.append((old, view))
                    elif view["status"] != "restored":
                        states.append((old, view))
                states.extend((old, view) for old, view in rejected if old["docId"] not in removed_ids)
                if not states:
                    if source and source["generation"] in removed_generations:
                        # The folder listing can precede the very last worker
                        # save. Do not expose its already-deleted generation
                        # as a file that can be selected for registration.
                        current = cloud.storage.metadata(path)
                        if current is None:
                            return {"path": path, "deletedSinceListing": True}
                        if str(current["generation"]) != source["generation"]:
                            return {**self._file(lib, current), "registrationStatus": "review", "retryable": True,
                                    "reason": "表示中にGCSバージョンが変わりました。現在の版を確認しています。",
                                    "documentId": None, "docIds": []}
                    return None
                # A rejected rival request cannot hide another operation that
                # still owns this path. Use a stable order for simultaneous failures.
                states.sort(key=lambda pair: (pair[1]["status"] == "failed",
                                              bool(source and pair[0]["generation"] != source["generation"]),
                                              pair[0]["docId"], pair[0]["generation"], pair[1]["stage"], pair[1]["error"]))
                old, view = states[0]
                base = source or {"name": path.rsplit("/", 1)[-1], "path": path, "uri": f"gs://{lib.bucket}/{path}",
                                  "size": None, "generation": old["generation"]}
                return {**base, **deletion_status(old, view, bool(source))}
        with ThreadPoolExecutor(max_workers=min(6, len(locators))) as workers:
            for result in workers.map(observe, locators):
                if result is None:
                    continue
                path = result["path"]
                if result.get("deletedSinceListing"):
                    previous = listed[path]
                    previous.update(registrationStatus="review", reason="選択した原本は既に削除されています。")
                    rows.remove(previous)
                    if missing is not None and path not in missing:
                        missing.append(path)
                    continue
                child = child_for(path)
                if child:
                    if folders is not None and child not in folder_paths:
                        folders.append({"path": child, "name": child.rpartition("/")[2]})
                        folder_paths.add(child)
                    continue
                if path in listed:
                    listed[path].update(result)
                else:
                    rows.append(result)
                    if missing is not None and path in missing:
                        missing.remove(path)

    def observation_inventory(self, lib):
        snapshot = self._snapshot(lib)
        previous = self._observations.get(lib.id)
        if previous is None or previous[0] is not snapshot:
            previous = (snapshot, OriginalInventory(snapshot))
            self._observations[lib.id] = previous
        return previous[1]

    def original_statuses(self, lib, folder, selections):
        """Refresh the requested rows without traversing the visible directory pages."""
        from app.repositories.material_storage import MaterialStorage

        wanted = [s["path"] for s in selections]
        if (not safe_path(lib, folder) or not wanted or len(wanted) > 100 or len(set(wanted)) != len(wanted)
                or any(not business_file(lib, p) or p.rpartition("/")[0] != folder for p in wanted)):
            raise ValueError("invalid directory selection")

        def current(path):
            try:
                with self.sessions() as http:
                    return MaterialStorage(http, lib).metadata(path), True
            except (ValueError, KeyError, *CLOUD_ERRORS):
                return None, False

        files, tags, missing, unavailable = [], {}, [], []
        with ThreadPoolExecutor(max_workers=min(6, len(wanted))) as workers:
            for path, (obj, known) in zip(wanted, workers.map(current, wanted)):
                if not known:
                    unavailable.append(path)
                elif obj is None:
                    missing.append(path)
                else:
                    try:
                        files.append(self._file(lib, obj))
                    except (ValueError, KeyError, TypeError):
                        unavailable.append(path)
                    tags[path] = obj.get("metadata") or {}

        facts = self._receipt_rows(lib, files, tags, targeted=True) if files else {}
        external = []
        def observe(row):
            result = self._receipt_state(lib, row, facts.get(row["path"]))
            if result is not None:
                row.update(documentId=None, docIds=[])
                row.update(result)
            return result is not None

        if files:
            with ThreadPoolExecutor(max_workers=min(6, len(files))) as workers:
                external = [row for row, known in zip(files, workers.map(observe, files)) if not known]
        if external:
            # Arbitrary pre-Monitor IDs can be discovered only from the inventory.
            # All untracked rows share this snapshot; only requested rows are probed.
            inventory = OriginalInventory(self._snapshot(lib))
            for row in external:
                row.update(inventory.classify(row))
            self._match_legacy_receipts(lib, inventory, external, tags)
            self._apply_parse_failures(lib, inventory, external)
            self._apply_search_state(lib, inventory, external, tags, facts=facts)
        versions = {item["path"]: item.get("generation") for item in selections}
        changed = [row["path"] for row in files if versions[row["path"]] and versions[row["path"]] != row["generation"]]
        if missing or changed:
            self._output_reviews(lib, folder, files, [], missing=missing, changed=changed)
        self._apply_deletions(lib, folder, files, selected=wanted, include_missing=True, missing=missing, unavailable=unavailable)
        if missing or changed:
            self._check_unlinked_outputs(lib, selections, files, missing, unavailable, changed)
        return {"files": files, "missingPaths": missing, "unavailablePaths": unavailable}

    def _check_unlinked_outputs(self, lib, selections, files, missing, unavailable, changed):
        """Look up a selected old generation even when its receipt predates folder output links."""
        from app.repositories.material_lineage import changed_output_state, fact_document_id, retired_by
        from app.repositories.material_storage import MaterialStorage

        listed = {row["path"]: row for row in files}
        requested = set(missing) | {path for path in changed if not listed.get(path, {}).get("approvedGeneration")
                                    and not listed.get(path, {}).get("mutationAction")}
        selected = [item for item in selections if item["path"] in requested]
        if not selected:
            return
        facts = self._receipt_rows(lib, selected, {}, targeted=True)
        for item in selected:
            path = item["path"]
            entries = facts.get(path)
            if entries is not None:
                ids = sorted({doc_id for entry in entries if (doc_id := fact_document_id(entry))})
                try:
                    with self.sessions() as http:
                        storage = MaterialStorage(http, lib)
                        unresolved = next((doc_id for doc_id in ids if not retired_by(storage, lib, {**item, "docId": doc_id})), None)
                    if unresolved:
                        row = listed.get(path)
                        if row is None:
                            row = {**item, "name": path.rpartition("/")[2], "uri": f"gs://{lib.bucket}/{path}", "size": None}
                            files.append(row)
                            missing.remove(path)
                        row.update(changed_output_state(item["generation"], unresolved, present=path in listed))
                    continue
                except (KeyError, ValueError, *CLOUD_ERRORS):
                    pass
            # A failed lookup cannot establish that the selected item disappeared.
            if path in missing:
                missing.remove(path)
                unavailable.append(path)
            elif path in listed:
                listed[path].update(registrationStatus="review", retryable=True, reason="申請したGCSバージョンを照合しています。")

    def _receipt_rows(self, lib, rows, tags, *, targeted=False):
        from app.repositories.material_storage import MaterialStorage
        from app.services.material_admission import read_admission_claims, unconfirmed_claim
        from app.services.material_admission_migration import migrated_versions, migration_ready
        from app.services.material_upload_batches import UploadIssue

        try:
            with self.sessions() as http:
                claims = read_admission_claims(http, lib, rows, targeted=targeted)
                storage = MaterialStorage(http, lib)
                ready = migration_ready(storage, lib)
                migrated, uncertain_paths = migrated_versions(storage, lib, rows)
        except (VersionConflict, *CLOUD_ERRORS):
            return {row["path"]: None for row in rows}

        @lru_cache(maxsize=256)
        def journal(key):
            with self.sessions() as http:
                return receipt_files(http, lib, *key)

        def read(row):
            deadline = monotonic() + _SCAN_SECONDS
            try:
                if row["path"] in uncertain_paths:
                    return [{"unknown_legacy_version": True}]
                identity = (row["path"], row["generation"])
                if row["path"] in claims and claims[row["path"]] is None:
                    return None
                with self.sessions() as http:
                    keys = receipt_pointers(http, lib, row, tags.get(row["path"], {}), deadline)
                keys.update(migrated.get(row["path"], ()))
                if row["path"] in claims:
                    keys.add(claims[row["path"]])
                records = []
                for key in keys:
                    if monotonic() >= deadline:
                        raise InventoryUnavailable("registration history timed out")
                    receipt = journal(key)
                    fact = receipt.get(identity) or receipt.get((row["path"], None))
                    if fact:
                        records.append(fact)
                    elif key in migrated.get(row["path"], ()):
                        return None
                    elif key == claims.get(row["path"]):
                        with self.sessions() as http:
                            state = unconfirmed_claim(MaterialStorage(http, lib), lib, key)
                        if state != "available":
                            return [{"unconfirmed_claim": state}]
                return records if records or ready else [{"intake_paused": True}]
            except (ValueError, KeyError, TypeError, AttributeError, UploadIssue, *CLOUD_ERRORS):
                return None

        with ThreadPoolExecutor(max_workers=min(6, len(rows))) as workers:
            return dict(zip((r["path"] for r in rows), workers.map(read, rows)))

    def _restoration_progress(self, lib, path, entries):
        """Show the same live IDs on a full folder read and a one-row refresh."""
        from app.repositories.material_mutations import MutationCloud

        view = {"registrationStatus": "review", "reasonCode": "restoration_needs_review",
                "retryable": True, "docIds": [], "documentId": None}
        if len(entries) != 1:
            return {**view, "reason": "同じ資料に複数の復元受付があります。元の受付をご確認ください。"}
        entry = entries[0]
        old, frozen = entry["old"], entry["frozen"]
        candidate = frozen["newRow"]["id"]
        view.update(restoreOldDocumentId=old["docId"], restoreNewDocumentId=candidate)
        targets = [(old["path"], old["docId"]), (frozen["staged"]["targetPath"], candidate)]
        try:
            with self.sessions() as http:
                index = MutationCloud(http, lib).index
                for target_path, doc_id in targets:
                    if path != target_path:
                        continue
                    doc = index.document(doc_id)
                    if doc is None:
                        continue
                    if doc.get("id") != doc_id or (doc.get("content") or {}).get("uri") != f"gs://{lib.bucket}/{path}":
                        raise VersionConflict("復元対象の文書IDと原本の保存先が一致しません。")
                    view["docIds"].append(doc_id)
        except (VersionConflict, *CLOUD_ERRORS):
            return {**view, "docIds": [], "reason": entry.get("error") or "現在の文書IDを照合できません。元の受付をご確認ください。"}
        if len(view["docIds"]) == 1:
            view["documentId"] = view["docIds"][0]
        if entry.get("error"):
            return {**view, "reason": entry["error"]}
        return {**view, "registrationStatus": "waiting", "reasonCode": entry["stage"], "reason": ""}

    def _restored_state(self, lib, row, facts, restorations):
        from app.repositories.material_mutations import MutationCloud
        from app.services.material_registration_status import observe_restoration

        old = restorations[0]["restoration"][1]
        # The old registration and this request's late-arriving candidate may
        # coexist. Only the live check can establish whether restoration finished.
        expected_ids = {old["docId"]}
        for fact in restorations:
            frozen, target = fact["restoration"]
            if target != old:
                return {"registrationStatus": "review", "reasonCode": "identity_conflict", "reason": MANIFEST_MISMATCH}
            if frozen.get("newRow"):
                expected_ids.add(frozen["newRow"]["id"])
        competing_registration = any(
            f.get("status") != "verified" or (f.get("approved_row") or {}).get("id") != old["docId"]
            for f in facts if "restoration" not in f)
        if competing_registration or set(row.get("docIds", ())) - expected_ids:
            return {"registrationStatus": "review", "reasonCode": "identity_conflict", "reason": MANIFEST_MISMATCH}

        identity = {"documentId": old["docId"], "docIds": [old["docId"]]}
        pending = next((f for f in restorations if f.get("active")), None)
        if pending:
            return {**identity, "registrationStatus": "waiting", "reasonCode": pending["restoration_stage"],
                    "retryable": True, "reason": ""}
        # Several renamed candidates can have shared the same unchanged old
        # generation. One settled candidate cannot attest to another's absence.
        with self.sessions() as http:
            cloud = MutationCloud(http, lib)
            for fact in restorations:
                frozen, _ = fact["restoration"]
                observation = observe_restoration(cloud, lib, frozen, old, bool(fact.get("preserved")), fact["restoration_entry"])
                if observation == "superseded":
                    return {"registrationStatus": "review", "reasonCode": "original_changed",
                            "reason": "復元の確認後に原本が更新されています。現在の版をご確認ください。",
                            "documentId": None, "docIds": []}
                if observation == "review":
                    return {"registrationStatus": "review", "reasonCode": "identity_conflict",
                            "reason": "現在の資料と復元記録を照合できません。管理者にご確認ください。",
                            "documentId": None, "docIds": []}
                if observation != "verified":
                    return {**identity, "registrationStatus": "waiting", "reasonCode": observation,
                            "reason": "", "retryable": True}
        if any(f.get("preserved") for f in restorations):
            return {**identity, "registrationStatus": "review", "reasonCode": "preserved_external_version",
                    "reason": "更新後の原本を保持しました。旧版の文書IDは検索できます。現在の原本の内容は再登録されていません。"}
        return {**identity, "registrationStatus": "registered", "reasonCode": "restoration_verified", "reason": "", "retryable": False}

    def _receipt_state(self, lib, row, facts, *, inventory=None):
        from app.repositories.material_mutations import MutationCloud
        from app.repositories.material_registration import RegistrationCloud
        from app.services.material_registration_status import observe_approved

        if facts is None:
            return {"registrationStatus": "review", "retryable": True, "reason": "受付状況をもう一度確認しています。"}
        if not facts:
            return None
        deleting = next((fact["deletion"] for fact in facts if "deletion" in fact), None)
        if deleting:
            return deleting
        restoring = [f["restore_progress"] for f in facts if "restore_progress" in f]
        if restoring:
            return self._restoration_progress(lib, row["path"], restoring)
        claim = next((f["unconfirmed_claim"] for f in facts if "unconfirmed_claim" in f), None)
        if claim:
            preparing = claim == "preparing"
            return {"registrationStatus": "waiting" if preparing else "review", "retryable": True,
                    "reason": "登録申請を受け付けています。" if preparing else
                              "この版の受付記録を照合できません。元の申請を確認してください。"}
        if any(f.get("intake_paused") for f in facts):
            return {"registrationStatus": "review", "reasonCode": "legacy_intake_pending", "retryable": True,
                    "reason": "この資料庫の過去の登録申請を確認しています。確認が終わると登録できます。"}
        if any(f.get("unknown_legacy_version") for f in facts):
            return {"registrationStatus": "review", "reasonCode": "unknown_generation",
                    "reason": "以前の登録申請でGCSバージョンを特定できません。申請内容を確認してください。"}
        changed = next((f["changed_during_import"] for f in facts if "changed_during_import" in f), None)
        if changed:
            if changed in {"awaiting_restore", "restoring_source"}:
                return {"registrationStatus": "waiting", "reasonCode": changed, "retryable": True,
                        "documentId": None, "docIds": [],
                        "reason": "申請後に原本が更新されています。現在のファイルを保持したまま、元の受付で処理を確認しています。"}
            return {"registrationStatus": "review", "reasonCode": "original_changed",
                    "documentId": None, "docIds": [],
                    "reason": "申請後に原本が更新されています。元の受付で処理の状況を確認してください。"}
        restorations = [f for f in facts if "restoration" in f]
        if restorations:
            return self._restored_state(lib, row, facts, restorations)
        approvals = [f["approved_row"] for f in facts if f["approved_row"]]
        if len({manifest_fingerprint(r) for r in approvals}) > 1:
            return {"registrationStatus": "review", "reasonCode": "identity_conflict", "reason": MANIFEST_MISMATCH}
        completed_replacements = [f["replacement_entry"] for f in facts if f.get("status") == "verified"
                                  and f.get("replacement_entry", {}).get("stage") == "completed"]
        identity = {}
        if approvals:
            doc_id = approvals[0]["id"]
            allowed = {doc_id}
            # During a same-name replacement the old ID legitimately refers to
            # these bytes until the approved new ID is searchable.
            allowed.update(f["previous_id"] for f in facts if "previous_id" in f and f["status"] != "verified")
            # The receipt observer below also checks the live old ID and search,
            # including when the list still contains both versions.
            allowed.update(entry["old"]["docId"] for entry in completed_replacements)
            listed = set(row.get("docIds", ()))
            if row.get("documentId"):
                listed.add(row["documentId"])
            if listed - allowed:
                return {"registrationStatus": "review", "reasonCode": "identity_conflict", "reason": MANIFEST_MISMATCH}
            identity = {"documentId": doc_id, "docIds": [doc_id]}
        conflict = next((f for f in facts if f.get("reason_code") == "identity_conflict"), None)
        if conflict:
            return {**identity, "registrationStatus": "review", "reasonCode": "identity_conflict", "reason": conflict["reason"]}
        def current_failure(fact):
            if fact.get("replacement_entry") or not fact.get("manifest_version") or not fact.get("approved_row"):
                return None
            with self.sessions() as http:
                observation = observe_approved(RegistrationCloud(http, lib), lib, row["path"], row["generation"],
                                               fact["approved_row"], in_flight=True, manifest_versions=(fact["manifest_version"],))
            return {**identity, **observation} if observation["registrationStatus"] in {"review", "failed"} else None

        unresolved = next((f for f in facts if f.get("reason_code") == "manual_confirmation_required"), None)
        if unresolved:
            current = current_failure(unresolved)
            if current:
                return current
            return {**identity, "registrationStatus": "review", "reasonCode": "manual_confirmation_required",
                    "reason": unresolved.get("reason") or unresolved.get("recovery_note")}
        active = [f for f in facts if f["active"] and f["status"] != "failed"]
        for fact in active:
            if "replacement_entry" in fact:
                from app.services.material_mutations import MaterialMutations, REPAIR_STAGES
                stage = fact["replacement_entry"]["stage"]
                if stage in REPAIR_STAGES:
                    return {**identity, "registrationStatus": "waiting", "reasonCode": stage, "retryable": True, "reason": ""}
                try:
                    with self.sessions() as http:
                        reason = MaterialMutations.project_parse_failure(
                            MutationCloud(http, lib), fact["replacement_entry"])
                except (SearchObservationPending, *CLOUD_ERRORS):
                    return {**identity, "registrationStatus": "waiting", "retryable": True, "reason": ""}
                except VersionConflict as exc:
                    return {**identity, "registrationStatus": "review", "reason": str(exc)}
                if reason:
                    return {**identity, "registrationStatus": "failed", "reasonCode": "parse_failure", "reason": reason}
        verified = any(f["status"] == "verified" for f in facts)
        if active and not (approvals and any(f.get("manifest_version") or f["status"] in {"importing", "verifying"} for f in active)):
            return {**identity, "registrationStatus": "waiting", "retryable": True, "reason": ""}
        if completed_replacements:
            with self.sessions() as http:
                cloud = MutationCloud(http, lib)
                for entry in completed_replacements:
                    try:
                        result = cloud.completed_observation(entry, lambda: inventory or self.observation_inventory(lib))
                    except CLOUD_ERRORS:
                        result = {"registrationStatus": "waiting", "retryable": True,
                                  "reason": "現在の検索結果を確認しています。"}
                    if result is None or result["registrationStatus"] == "superseded":
                        return {"registrationStatus": "review", "retryable": True, "docIds": [], "documentId": None,
                                "reason": "表示中に原本が更新されました。現在の版を確認しています。"}
                    if result["registrationStatus"] != "registered":
                        return {**identity, **result}
            if not active:
                return {**identity, "registrationStatus": "registered", "reason": ""}
        if (active or verified) and approvals:
            approved = approvals[0]
            with self.sessions() as http:
                cursor = next((f["search_cursor"] for f in facts if f.get("search_cursor") and f["status"] == "verified"), None)
                pins = tuple(dict.fromkeys(f["manifest_version"] for f in facts
                                           if f.get("manifest_version") and (f["status"] == "verified" or f["active"])))
                result = observe_approved(RegistrationCloud(http, lib), lib, row["path"], row["generation"], approved,
                                          cursor, in_flight=bool(active),
                                          manifest_versions=pins,
                                          inventory=inventory,
                                          read_inventory=None if active else lambda: self.observation_inventory(lib))
            return {**result, "documentId": approved["id"], "docIds": [approved["id"]]}
        failures = [f for f in facts if f["status"] == "failed"]
        if failures:
            failure = failures[0]
            # A confirmed parser error remains visible unless the approved
            # source or manifest has changed since the error was recorded.
            current = current_failure(failure)
            if current:
                return current
            if failure.get("reason_code") == "parse_failure":
                return {**identity, "registrationStatus": "failed", "reasonCode": "parse_failure", "reason": failure["reason"]}
            if failure.get("recovery_note"):
                return {**identity, "registrationStatus": "waiting", "retryable": True, "reason": failure["recovery_note"]}
            verdict = {**identity, "registrationStatus": "failed",
                       "reason": failure["reason"] or "元の受付で登録結果を確認してください。"}
            if "replacement_entry" in failure:
                kind = failure["replacement_entry"].get("errorKind")
                if kind == "parse_failure":
                    verdict["reasonCode"] = kind
                elif kind != "import_rejected":
                    verdict["registrationStatus"] = "review"
            return verdict
        return {"registrationStatus": "waiting", "retryable": True, "reason": ""}

    def _searchable(self, lib, row, title):
        from app.repositories.rag_versions import VertexLibrary
        from app.services.material_registration_status import observation_cursor
        key = (lib.id, row["path"], row["generation"], row["documentId"], title)
        with self.sessions() as http, observation_cursor(key) as cursor:
            index = VertexLibrary(lib)
            index.http = http
            return index.searchable({"id": row["documentId"], "structData": {"title": title}},
                                    deadline=monotonic() + _SCAN_SECONDS, cursor=cursor)

    def _apply_search_state(self, lib, inventory, rows, tags, *, facts=None):
        from app.services.material_mutations import REPAIR_STAGES

        candidates = [r for r in rows if r["registrationStatus"] in {"eligible", "registered"}
                      or r.get("reasonCode") == "unknown_generation"
                      or r.get("reason") == VERSION_MISMATCH
                      or (r["registrationStatus"] == "review" and len(r.get("docIds", ())) > 1)
                      or (r["registrationStatus"] == "failed" and tags.get(r["path"], {}).get("monitor-owner"))]
        if not candidates:
            return
        if facts is None:
            facts = self._receipt_rows(lib, candidates, tags)
        def check(row):
            evidence = facts.get(row["path"])
            if ((row.get("reason") == VERSION_MISMATCH or
                 row["registrationStatus"] == "review" and len(row.get("docIds", ())) > 1)
                    and not any("replacement_entry" in f or "restoration" in f or "changed_during_import" in f or "restore_progress" in f or "deletion" in f
                                for f in evidence or ())):
                return
            # An indexed parse failure remains valid until this generation's
            # replacement receipt records an explicit decision to restore.
            if row["registrationStatus"] == "failed" and not any(
                "deletion" in fact or "restoration" in fact or "restore_progress" in fact
                or (fact.get("manifest_version") and not fact.get("replacement_entry"))
                or fact.get("replacement_entry", {}).get("stage") in REPAIR_STAGES
                for fact in evidence or ()
            ):
                return
            result = self._receipt_state(lib, row, evidence, inventory=inventory)
            if result:
                row.pop("reasonCode", None)
                row.update(result)
                return
            if row["registrationStatus"] != "registered":
                return
            evidence = inventory.index.documents[row["documentId"]]
            title = evidence.title or row["name"]
            try:
                if not self._matches_monitor_manifest(lib, row, evidence):
                    row.update(registrationStatus="review", reasonCode="identity_conflict", reason=MANIFEST_MISMATCH)
                    return
                if not self._searchable(lib, row, title):
                    row.update(registrationStatus="waiting", retryable=True, reason="")
            except SearchObservationPending:
                row.update(registrationStatus="waiting", retryable=True, reason="検索結果を確認しています。")
            except (VersionConflict, *CLOUD_ERRORS):
                row.update(registrationStatus="review", retryable=True, reason="検索結果の文書IDをもう一度確認しています。")
        with ThreadPoolExecutor(max_workers=min(6, len(candidates))) as workers:
            list(workers.map(check, candidates))

    @staticmethod
    def _matches_monitor_manifest(lib, row, evidence):
        from app.services.material_manifests import build_registration_row

        # Monitor's content-derived IDs distinguish its own unlinked registrations
        # from documents imported externally, which may use a different schema.
        if not evidence.generation or not re.fullmatch(r"v-[0-9a-f]{40}", row["documentId"]):
            return True
        item = {"targetPath": row["path"], "sha256": evidence.checksum, "status": "uploaded"}
        try:
            expected = build_registration_row(lib, item, row["path"], source_generation=evidence.generation)
        except VersionConflict:
            return False
        return manifest_fingerprint(expected) == evidence.manifest_fingerprint

    def _parse_failures(self, lib, rows):
        with self.sessions() as http:
            return read_parse_failures(http, lib, rows)

    def _apply_parse_failures(self, lib, inventory, rows):
        candidates = [r for r in rows if r["registrationStatus"] in ("registered", "eligible")]
        if candidates:
            failures = self._parse_failures(lib, candidates)
            for row in candidates:
                if row["path"] in failures:
                    apply_parse_failure(row, inventory.index, failures[row["path"]])

    def _legacy_receipt(self, lib, key):
        from app.repositories.material_storage import MaterialStorage
        owner, batch = key
        path = f"_monitor_uploads/v1/{lib.bu}/{lib.id}/{owner}/registrations/{batch}.json"
        try:
            with self.sessions() as http:
                storage = MaterialStorage(http, lib)
                # One atomic read. Only a completed receipt can attest a version.
                response = http.get(storage.object_url(path), params={"alt": "media"}, timeout=(2, 3))
                if response.status_code == 404:
                    return None
                response.raise_for_status()
                return response.json()
        except (ValueError,) + CLOUD_ERRORS:
            return None

    def _match_legacy_receipts(self, lib, inventory, rows, tags):
        # On directory listings, only read the exact legacy receipts referenced
        # by this page to keep latency bounded (cross-admin history lives in recent-updates).
        groups = {}
        for row in rows:
            if row.get("reasonCode") != "unknown_generation" or row["path"] not in tags:
                continue
            checksum = inventory.index.documents[row["documentId"]].checksum
            ptr = LegacyReceiptPointer.from_tags(lib, row, tags[row["path"]], checksum)
            if ptr:
                key = (ptr.owner, ptr.batch)
                groups.setdefault(key, []).append((ptr, row, checksum))
        if not groups:
            return
        with ThreadPoolExecutor(max_workers=min(6, len(groups))) as workers:
            for key, record in zip(groups, workers.map(lambda key: self._legacy_receipt(lib, key), groups)):
                for ptr, row, checksum in groups[key]:
                    version = ptr.verified_generation(record, row, checksum)
                    if version is None:
                        continue
                    row.pop("reasonCode", None)
                    if version == row["generation"]:
                        evidence = inventory.index.documents[row["documentId"]]
                        approved = record["entries"][ptr.file]["row"]
                        if evidence.manifest_fingerprint == manifest_fingerprint(approved):
                            row.update(evidence.registration_state())
                        else:
                            row.update(registrationStatus="review", reason=MANIFEST_MISMATCH)
                    else:
                        row["reason"] = VERSION_MISMATCH

    def select_originals(self, lib, selections, *, fresh=True):
        # Trust only paths and immutable generations. Derive URI, size and
        # datastore ownership from our catalogue, never from browser fields.
        requested = {}
        spellings = set()
        for selection in selections:
            path, generation = selection["path"], selection["generation"]
            if not business_file(lib, path) or not isinstance(generation, str) or not GENERATION.fullmatch(generation):
                raise VersionConflict("対象ライブラリの原本と版を選び直してください。")
            key = comparison_path(path)
            if key in spellings:
                raise VersionConflict("同じ原本が複数回選択されています。")
            spellings.add(key)
            requested[path] = generation
        if not requested:
            raise VersionConflict("登録する原本を選択してください。")
        inventory = OriginalInventory(self._snapshot(lib, fresh=fresh))
        if not inventory.complete:
            raise InventoryUnavailable("原本と検索登録の一覧を照合できません。再読み込みしてください。")
        selected = {}
        for path, generation in requested.items():
            source = inventory.sources.get(path)
            if not source or str(source["generation"]) != generation:
                raise VersionConflict(f"{path}：選択後に原本が変更されました。再読み込みして選び直してください。")
            selected[path] = inventory.classify(source)
        self._apply_parse_failures(lib, inventory, selected.values())
        self._apply_search_state(lib, inventory, selected.values(), getattr(inventory.sources, "tags", {}))
        for folder in {p.rpartition("/")[0] for p in selected}:
            members = [r for r in selected.values() if r["path"].rpartition("/")[0] == folder]
            self._apply_deletions(lib, folder, members, selected=[r["path"] for r in members])
        for path, state in selected.items():
            if state["registrationStatus"] != "eligible":
                reason = state["reason"] or ("この原本は検索への反映待ちです。" if state["registrationStatus"] == "waiting" else "この版は登録済みです。")
                raise VersionConflict(f"{path}：{reason}")
        return selected

    def lookup(self, lib, query, *, fresh=False, for_delete=False):
        query = normalize("NFC", query.strip()).casefold()
        if not query:
            raise ValueError("旧ファイル名を入力してください。")
        sources, source_complete, indexed, index_complete, unlinked = self._snapshot(lib, fresh=fresh)
        if not (source_complete or index_complete or sources or indexed):
            raise InventoryUnavailable("原本と検索登録の照合に失敗しました。再試行してください。")
        matches = []
        for path in sorted(sources.keys() | indexed.keys()):
            name = path.rsplit("/", 1)[-1]
            uri = f"gs://{lib.bucket}/{path}"
            if (query not in normalize("NFC", name).casefold()
                    and query not in (normalize("NFC", path).casefold(), normalize("NFC", uri).casefold())):
                continue
            source = sources.get(path) or {}
            source_state = "present" if source else (
                "absent" if path not in sources and source_complete else "unknown")
            doc_ids = indexed.get(path, set())
            ids = sorted(doc_ids or ())
            index_state = "present" if ids else (
                "absent" if doc_ids is not None and index_complete and not unlinked else "unknown")
            match = {"name": name, "path": path, "uri": uri, "size": source.get("size"),
                     "generation": source.get("generation"), "docIds": ids, "sourceStatus": source_state,
                     "indexStatus": index_state,
                     "selectable": bool(source and source_complete and index_complete and len(ids) == 1)}
            if for_delete:
                issue = "GCSバージョンと対象の文書IDを一つに特定できません。"
                if match["selectable"]:
                    doc_id = ids[0]
                    evidence = indexed.documents.get(doc_id)
                    metageneration, issue = sources.deletion_versions[path]
                    issue = (issue or deletion_hierarchy_issue(indexed, doc_id)
                             or deletion_evidence_issue(evidence, uri, doc_id, source["generation"]))
                    if not issue:
                        try:
                            check_path_owners({comparison_path(path), *evidence.citation_keys}, sources, indexed,
                                              {path}, {(path, doc_id)})
                        except VersionConflict as exc:
                            issue = str(exc)
                    if not issue:
                        match["deleteSelection"] = deletion_binding(lib, path, source["generation"],
                                                                   metageneration, evidence.manifest_fingerprint)
                match.update(selectable=not issue, deleteReason=issue)
            matches.append(match)
            if len(matches) > _RESULT_LIMIT:
                break
        # A row's identity is checked separately from whether both enumerations finished.
        # An unlinked document still prevents a definitive "no matches" response.
        complete = source_complete and index_complete and (bool(matches) or not unlinked)
        return {"matches": matches[:_RESULT_LIMIT], "complete": complete,
                "truncated": len(matches) > _RESULT_LIMIT}

    def _active_inflight_reasons(self, lib, rows, tags):
        """Return {path: reason} for files currently in-flight for registration, deletion or restoration."""
        if not rows:
            return {}
        facts_map = self._receipt_rows(lib, rows, tags, targeted=True)
        blocked = {}
        for row in rows:
            path = row["path"]
            facts = facts_map.get(path)
            if facts is None:
                blocked[path] = "受付状況を確認できないため削除できません。少し待ってから再試行してください。"
                continue
            if not facts:
                continue
            if any("deletion" in f for f in facts):
                blocked[path] = "削除処理が進行中のため選択できません。"
            elif any("restore_progress" in f for f in facts):
                blocked[path] = "復元処理が進行中のため削除できません。"
            elif any(f.get("active") or f.get("unconfirmed_claim") == "preparing" for f in facts):
                blocked[path] = "RAG反映中のため削除できません。完了後に再試行してください。"
        return blocked

    def _delete_folder_placeholders(self, http, lib, folders):
        """Delete 0-byte GCS folder placeholder objects once no business files remain underneath."""
        removed = []
        for raw in folders:
            folder = raw.rstrip("/")
            if not safe_path(lib, folder) or folder == lib.folder:
                continue
            prefix = folder + "/"
            try:
                page = self._objects(http, lib, prefix, "")
            except CLOUD_ERRORS:
                continue
            items = page.get("items", [])
            if page.get("nextPageToken") or any(business_file(lib, item["name"]) for item in items):
                continue
            placeholders = [
                item for item in items
                if item["name"].endswith("/") and int(item.get("size") or 0) == 0
                and GENERATION.fullmatch(str(item.get("generation", "")))
            ]
            # Delete deeper child placeholders before the parent folder placeholder.
            placeholders.sort(key=lambda it: it["name"].count("/"), reverse=True)
            folder_removed = False
            for item in placeholders:
                url = f"https://storage.googleapis.com/storage/v1/b/{lib.bucket}/o/{quote(item['name'], safe='')}"
                resp = http.delete(url, params={"ifGenerationMatch": str(item["generation"])}, timeout=(5, 15))
                if resp.status_code in (200, 204, 404):
                    folder_removed = True
            if folder_removed:
                removed.append(folder)
        return removed

    def delete_preview(self, lib, paths, folders):
        """Expand selected file paths and recursive folders into deletable targets."""
        clean_paths = set()
        for raw in paths:
            if not business_file(lib, raw):
                raise ValueError("選択したライブラリ内のファイルを指定してください。")
            clean_paths.add(raw)
        clean_folders = []
        for raw in folders:
            folder = raw.rstrip("/")
            if not safe_path(lib, folder) or folder == lib.folder:
                raise ValueError("選択したライブラリ内のフォルダを指定してください。")
            clean_folders.append(folder)
        sources, source_complete, indexed, index_complete, unlinked = self._snapshot(lib, fresh=True)
        if not (source_complete and index_complete):
            raise InventoryUnavailable("原本と検索登録の照合が完了していません。少し待ってから再試行してください。")
        matched = set()
        empty_folders = []
        for path in clean_paths:
            if path in sources and sources[path]:
                matched.add(path)
        for folder in clean_folders:
            prefix = folder + "/"
            found = [p for p, src in sources.items() if src and p.startswith(prefix)]
            if found:
                matched.update(found)
            else:
                empty_folders.append(folder)
        matched_rows = [sources[p] for p in sorted(matched)]
        tags = getattr(sources, "tags", {})
        inflight = self._active_inflight_reasons(lib, matched_rows, tags)
        items = []
        for path in sorted(matched):
            source = sources[path]
            name = path.rsplit("/", 1)[-1]
            uri = f"gs://{lib.bucket}/{path}"
            if path in inflight:
                items.append({"path": path, "name": name, "size": source["size"], "generation": source["generation"],
                              "kind": "blocked", "deletable": False, "reason": inflight[path]})
                continue
            doc_ids = indexed.get(path, set())
            ids = sorted(doc_ids or ())
            metageneration, source_issue = sources.deletion_versions[path]
            if not ids and doc_ids is not None and not unlinked:
                if source_issue:
                    items.append({"path": path, "name": name, "size": source["size"], "generation": source["generation"],
                                  "kind": "blocked", "deletable": False, "reason": source_issue})
                else:
                    items.append({"path": path, "name": name, "size": source["size"], "generation": source["generation"],
                                  "kind": "gcs_only", "deletable": True, "reason": ""})
            elif len(ids) == 1:
                doc_id = ids[0]
                evidence = indexed.documents.get(doc_id)
                issue = (source_issue or deletion_hierarchy_issue(indexed, doc_id)
                         or deletion_evidence_issue(evidence, uri, doc_id, source["generation"]))
                if not issue:
                    try:
                        check_path_owners({comparison_path(path), *evidence.citation_keys}, sources, indexed,
                                          {path}, {(path, doc_id)})
                    except VersionConflict as exc:
                        issue = str(exc)
                if issue:
                    items.append({"path": path, "name": name, "size": source["size"], "generation": source["generation"],
                                  "docId": doc_id, "kind": "blocked", "deletable": False, "reason": issue})
                else:
                    selection = deletion_binding(lib, path, source["generation"], metageneration, evidence.manifest_fingerprint)
                    items.append({"path": path, "name": name, "size": source["size"], "generation": source["generation"],
                                  "docId": doc_id, "deleteSelection": selection,
                                  "kind": "registered", "deletable": True, "reason": ""})
            else:
                reason = ("検索登録が複数存在するため自動削除できません。詳細を確認してください。" if len(ids) > 1
                          else "検索登録との対応を確認できません。少し待ってから再試行してください。")
                items.append({"path": path, "name": name, "size": source["size"], "generation": source["generation"],
                              "kind": "blocked", "deletable": False, "reason": reason})
        return {"files": items, "emptyFolders": empty_folders, "selectedFolders": clean_folders}

    def delete_unregistered(self, lib, actor, files, empty_folders=None):
        """Safely delete GCS-only unregistered files (concurrently) and clean up empty folder placeholders."""
        clean_folders = [f.rstrip("/") for f in (empty_folders or [])]
        if not files and not clean_folders:
            raise ValueError("削除するファイルまたはフォルダを選択してください。")
        for entry in files:
            if not business_file(lib, entry["path"]) or not GENERATION.fullmatch(str(entry["generation"])):
                raise ValueError("削除対象のファイルとGCSバージョンを確認してください。")
        for folder in clean_folders:
            if not safe_path(lib, folder) or folder == lib.folder:
                raise ValueError("選択したライブラリ内のフォルダを指定してください。")
        sources, source_complete, indexed, index_complete, unlinked = self._snapshot(lib, fresh=True)
        if not (source_complete and index_complete) or unlinked:
            raise InventoryUnavailable("原本と検索登録の照合が完了していません。少し待ってから再試行してください。")
        candidates = [sources[e["path"]] for e in files if e["path"] in sources and sources[e["path"]]]
        inflight = self._active_inflight_reasons(lib, candidates, getattr(sources, "tags", {})) if candidates else {}
        deleted = []
        failed = []
        ready_to_delete = []
        for entry in files:
            path = entry["path"]
            gen = str(entry["generation"])
            source = sources.get(path)
            if not source or source.get("generation") != gen:
                failed.append({"path": path, "error": "GCSバージョンが変更されたか、既に削除されています。"})
                continue
            if path in inflight:
                failed.append({"path": path, "error": inflight[path]})
                continue
            if indexed.get(path):
                failed.append({"path": path, "error": "このファイルは既にRAG検索に登録されています。画面を更新してから削除してください。"})
                continue
            _, source_issue = sources.deletion_versions.get(path, ("", "原本の保護状態を確認できません。"))
            if source_issue:
                failed.append({"path": path, "error": source_issue})
                continue
            ready_to_delete.append((path, gen))

        def remove_one(item):
            path, gen = item
            url = f"https://storage.googleapis.com/storage/v1/b/{lib.bucket}/o/{quote(path, safe='')}"
            with self.sessions() as http:
                resp = http.delete(url, params={"ifGenerationMatch": gen}, timeout=(5, 20))
            if resp.status_code in (200, 204, 404):
                return ("ok", {"path": path, "name": path.rsplit("/", 1)[-1], "generation": gen, "status": "deleted"})
            if resp.status_code == 412:
                return ("err", {"path": path, "error": "削除直前にGCSバージョンが変更されました。"})
            return ("err", {"path": path, "error": f"削除に失敗しました（HTTP {resp.status_code}）。"})

        if ready_to_delete:
            if len(ready_to_delete) == 1:
                kind, payload = remove_one(ready_to_delete[0])
                (deleted if kind == "ok" else failed).append(payload)
            else:
                with ThreadPoolExecutor(max_workers=min(6, len(ready_to_delete))) as pool:
                    for kind, payload in pool.map(remove_one, ready_to_delete):
                        (deleted if kind == "ok" else failed).append(payload)

        deleted_folders = []
        with self.sessions() as http:
            if clean_folders:
                deleted_folders = self._delete_folder_placeholders(http, lib, clean_folders)
            if deleted:
                now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                receipt = {
                    "id": str(uuid4()),
                    "bu": lib.bu,
                    "libraryId": lib.id,
                    "libraryFolder": lib.folder,
                    "action": "delete",
                    "state": "completed" if not failed else "failed",
                    "updatedAt": now_iso,
                    "actor": actor,
                    "fileCount": len(deleted) + len(failed),
                    "files": [
                        {"path": d["path"], "name": d["name"], "status": "deleted", "error": ""}
                        for d in deleted
                    ] + [
                        {"path": f["path"], "name": f["path"].rsplit("/", 1)[-1], "status": "failed", "error": f["error"]}
                        for f in failed
                    ],
                }
                obj_name = f"_monitor_uploads/v1/{lib.bu}/{lib.id}/gcs-deletes/{now_iso.replace(':', '-')}_{receipt['id']}.json"
                try:
                    http.post(
                        f"https://storage.googleapis.com/upload/storage/v1/b/{lib.bucket}/o",
                        params={"uploadType": "media", "name": obj_name},
                        data=json.dumps(receipt, ensure_ascii=False).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        timeout=(5, 15),
                    )
                except CLOUD_ERRORS as exc:
                    log.warning("Could not write GCS-only delete audit log for %s (%s)", lib.id, type(exc).__name__)
        with self._locks[lib.id]:
            self._cache.pop(lib.id, None)
        return {"deleted": deleted, "failed": failed, "deletedFolders": deleted_folders}

    def create_folder(self, lib, parent, name):
        """Create an empty folder placeholder object under parent inside the selected library."""
        parent_clean = str(parent or "").rstrip("/")
        if not safe_path(lib, parent_clean):
            raise ValueError("選択したライブラリ内のフォルダを指定してください。")
        folder_name = str(name or "").strip()
        if (not folder_name or folder_name != name or folder_name.startswith(".") or folder_name in {".", ".."}
                or "/" in folder_name or "\\" in folder_name
                or any(c in ':*?"<>|' or ord(c) < 32 or ord(c) == 127 for c in folder_name)
                or len(folder_name.encode("utf-8")) > 255):
            raise ValueError("フォルダ名に使用できない文字が含まれているか、長すぎます。")
        target = f"{parent_clean}/{folder_name}"
        if not safe_path(lib, target) or len(target.encode("utf-8")) > 900:
            raise ValueError("フォルダのパスが長すぎます。短い名前を指定してください。")
        placeholder = target + "/"
        with self.sessions() as http:
            existing = self._objects(http, lib, placeholder, "", directory=True)
            if existing.get("items") or existing.get("prefixes"):
                raise ValueError("同名のフォルダが既に存在します。")
            file_check = http.get(
                f"https://storage.googleapis.com/storage/v1/b/{lib.bucket}/o/{quote(target, safe='')}",
                timeout=(3, 8),
            )
            if file_check.status_code == 200:
                raise ValueError("同名のファイルが既に存在します。")
            resp = http.post(
                f"https://storage.googleapis.com/upload/storage/v1/b/{lib.bucket}/o",
                params={"uploadType": "media", "name": placeholder, "ifGenerationMatch": "0"},
                data=b"",
                headers={"Content-Type": "application/x-directory"},
                timeout=(5, 15),
            )
            if resp.status_code == 412:
                raise ValueError("同名のフォルダが既に存在します。")
            resp.raise_for_status()
        with self._locks[lib.id]:
            self._cache.pop(lib.id, None)
        return {"path": target, "name": folder_name}

    def search_files(self, lib, query, *, limit=50):
        """Search files across all folders of the selected library without per-row live Vertex search probes."""
        term = normalize("NFC", str(query or "").strip()).casefold()
        if not term:
            return {"query": "", "files": [], "total": 0, "truncated": False, "complete": True}
        snapshot = self._snapshot(lib)
        inventory = OriginalInventory(snapshot)
        sources = inventory.sources
        matched = []
        lib_prefix = lib.folder + "/"
        for path in sorted(sources):
            src = sources[path]
            if not src:
                continue
            rel = path[len(lib_prefix):] if path.startswith(lib_prefix) else path
            name = src["name"]
            if term in normalize("NFC", name).casefold() or term in normalize("NFC", rel).casefold():
                matched.append(src)
        total = len(matched)
        rows = []
        if matched:
            tags = getattr(sources, "tags", {})
            for src in matched[:limit]:
                # Pass the unmodified source dict into inventory.classify() so its
                # exact equality guard against self.sources[path] succeeds, then attach folder.
                row = inventory.classify(src)
                row["folder"] = src["path"].rpartition("/")[0]
                rows.append(row)
            self._match_legacy_receipts(lib, inventory, rows, tags)
            self._apply_parse_failures(lib, inventory, rows)
            inflight = self._active_inflight_reasons(lib, rows, tags)
            for row in rows:
                if row["path"] in inflight and row.get("registrationStatus") not in {"registered"}:
                    row.update(registrationStatus="waiting", retryable=True, reason="")
            by_folder = {}
            for row in rows:
                by_folder.setdefault(row["folder"], []).append(row)
            if len(by_folder) == 1:
                folder, members = next(iter(by_folder.items()))
                self._apply_deletions(lib, folder, members, selected=[r["path"] for r in members])
            else:
                with ThreadPoolExecutor(max_workers=min(6, len(by_folder))) as pool:
                    list(pool.map(
                        lambda pair: self._apply_deletions(lib, pair[0], pair[1], selected=[r["path"] for r in pair[1]]),
                        by_folder.items(),
                    ))
        return {"query": str(query).strip(), "files": rows, "total": total, "truncated": total > limit, "complete": inventory.complete}

    def read_content(self, lib, path):
        """Open a streaming read of a business file in GCS for authenticated admin preview/download."""
        if not business_file(lib, path):
            raise ValueError("選択したライブラリ内のファイルを指定してください。")
        ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
        mime_map = {
            "pdf": "application/pdf",
            "txt": "text/plain; charset=utf-8",
            "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "xls": "application/vnd.ms-excel",
            "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "ppt": "application/vnd.ms-powerpoint",
            "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "doc": "application/msword",
        }
        content_type = mime_map.get(ext, "application/octet-stream")
        http = self.sessions()
        url = f"https://storage.googleapis.com/storage/v1/b/{lib.bucket}/o/{quote(path, safe='')}"
        try:
            resp = http.get(url, params={"alt": "media"}, stream=True, timeout=(5, 60))
            if resp.status_code == 404:
                resp.close()
                http.close()
                raise FileNotFoundError("指定したファイルが見つかりません。")
            resp.raise_for_status()
        except Exception:
            http.close()
            raise
        content_length = resp.headers.get("Content-Length")

        def chunks():
            try:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        yield chunk
            finally:
                resp.close()
                http.close()

        return content_type, content_length, chunks()

    def list_owners(self, lib):
        """List all 64-hex admin owner digests with receipts in this library."""
        prefix = f"_monitor_uploads/v1/{lib.bu}/{lib.id}/"
        owners = []
        try:
            with self.sessions() as http:
                page = self._objects(http, lib, prefix, "", directory=True)
                for sub in page.get("prefixes", []):
                    seg = sub[len(prefix):].rstrip("/") if sub.startswith(prefix) else ""
                    if re.fullmatch(r"[0-9a-f]{64}", seg):
                        owners.append(seg)
        except CLOUD_ERRORS as exc:
            log.warning("Could not list material owners for %s (%s)", lib.id, type(exc).__name__)
        return owners

    def list_gcs_deletes(self, lib, *, limit=15, start_dt=None, end_dt=None):
        """Read recent GCS-only unregistered deletion receipts for the update history popup."""
        prefix = f"_monitor_uploads/v1/{lib.bu}/{lib.id}/gcs-deletes/"
        results = []

        def name_in_bounds(obj_name: str) -> bool:
            if start_dt is None and end_dt is None:
                return True
            tail = obj_name.rsplit("/", 1)[-1]
            stamp_part = tail.split("_", 1)[0]
            match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})T(\d{2})-(\d{2})-(\d{2})(?:\.(\d+))?Z", stamp_part)
            if not match:
                return True
            iso = f"{match.group(1)}T{match.group(2)}:{match.group(3)}:{match.group(4)}"
            if match.group(5):
                iso += f".{match.group(5)}"
            try:
                dt = datetime.fromisoformat(iso).replace(tzinfo=timezone.utc)
            except ValueError:
                return True
            if start_dt is not None and dt < start_dt:
                return False
            if end_dt is not None and dt >= end_dt:
                return False
            return True

        try:
            with self.sessions() as http:
                names = []
                page_token = ""
                seen_tokens = set()
                start_offset = f"{prefix}{start_dt.strftime('%Y-%m-%dT%H-%M-%S')}" if start_dt is not None else ""
                while True:
                    params = {"prefix": prefix, "fields": "items(name),nextPageToken", "maxResults": 1000}
                    if page_token:
                        params["pageToken"] = page_token
                    elif start_offset:
                        params["startOffset"] = start_offset
                    list_resp = http.get(
                        f"https://storage.googleapis.com/storage/v1/b/{lib.bucket}/o",
                        params=params,
                        timeout=(3, 8),
                    )
                    list_resp.raise_for_status()
                    page = list_resp.json()
                    for item in page.get("items", []):
                        name = item.get("name", "")
                        if name.endswith(".json") and name_in_bounds(name):
                            names.append(name)
                    page_token = page.get("nextPageToken") or ""
                    if not page_token or page_token in seen_tokens:
                        break
                    seen_tokens.add(page_token)
                names.sort(reverse=True)
                for name in names[:limit]:
                    resp = http.get(
                        f"https://storage.googleapis.com/storage/v1/b/{lib.bucket}/o/{quote(name, safe='')}",
                        params={"alt": "media"},
                        timeout=(3, 8),
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        if isinstance(data, dict) and data.get("libraryId") == lib.id:
                            results.append(data)
        except (CLOUD_ERRORS, ValueError) as exc:
            log.warning("Could not read GCS-only delete history for %s (%s)", lib.id, type(exc).__name__)
        return results
