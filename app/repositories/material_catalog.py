"""Read-only, BU-scoped inventory of original objects and Vertex document references."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
import logging
import re
from threading import Lock
from time import monotonic
from unicodedata import normalize

import google.auth
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from requests import RequestException

from app.domain.material_originals import (
    GENERATION, MANIFEST_MISMATCH, VERSION_MISMATCH, LegacyReceiptPointer, OriginalIndex, OriginalInventory,
    SourceObjects, manifest_fingerprint,
)
from app.domain.material_paths import citation_paths, comparison_path
from app.domain.rag_diagnostics import document_parse_failure
from app.domain.rag_versions import (
    LIBRARIES, SEARCH_PROJECT_NUMBER, SearchObservationPending, VersionConflict, replacement_metadata_supported, stored_document_metadata,
)
from app.repositories.material_directory_requests import receipt_files, receipt_pointers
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
        params = {"prefix": prefix, "fields": f"items({fields}),prefixes,nextPageToken",
                  "maxResults": 24 if directory else 1000}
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

    def originals(self, lib, folder, token):
        page, tags = self._folder_listing(lib, folder, token)
        if page["files"]:
            inventory = OriginalInventory(self._snapshot(lib, fresh=not token))
            page["files"] = [inventory.classify(source) for source in page["files"]]
            self._match_legacy_receipts(lib, inventory, page["files"], tags)
            self._apply_parse_failures(lib, inventory, page["files"])
            self._apply_search_state(lib, inventory, page["files"], tags)
        return page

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
        return {"files": files, "missingPaths": missing, "unavailablePaths": unavailable}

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
                if row["path"] in claims:
                    locator = claims[row["path"]]
                    if locator is None:
                        return None
                    approved = journal(locator).get(identity)
                    if approved and not (migrated.get(row["path"], set()) - {locator}):
                        return [approved]
                with self.sessions() as http:
                    keys = receipt_pointers(http, lib, row, tags.get(row["path"], {}), deadline)
                keys.update(migrated.get(row["path"], ()))
                if row["path"] in claims:
                    keys.add(claims[row["path"]])
                records = []
                for key in keys:
                    if monotonic() >= deadline:
                        raise InventoryUnavailable("registration history timed out")
                    fact = journal(key).get(identity)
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

    def _receipt_state(self, lib, row, facts, *, inventory=None):
        from app.repositories.material_registration import RegistrationCloud
        from app.services.material_registration_status import observe_approved

        if facts is None:
            return {"registrationStatus": "review", "retryable": True, "reason": "受付状況をもう一度確認しています。"}
        if not facts:
            return None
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
                    "reason": "以前の登録申請で原本の版を特定できません。申請内容を確認してください。"}
        approvals = [f["approved_row"] for f in facts if f["approved_row"]]
        if len({manifest_fingerprint(r) for r in approvals}) > 1:
            return {"registrationStatus": "review", "reasonCode": "identity_conflict", "reason": MANIFEST_MISMATCH}
        identity = {}
        if approvals:
            doc_id = approvals[0]["id"]
            if row.get("documentId") and row["documentId"] != doc_id:
                return {"registrationStatus": "review", "reasonCode": "identity_conflict", "reason": MANIFEST_MISMATCH}
            identity = {"documentId": doc_id, "docIds": [doc_id]}
        active = [f for f in facts if f["active"] and f["status"] != "failed"]
        verified = any(f["status"] == "verified" for f in facts)
        if active and not (approvals and any(f["status"] in {"importing", "verifying"} for f in active)):
            return {**identity, "registrationStatus": "waiting", "retryable": True, "reason": ""}
        if (active or verified) and approvals:
            approved = approvals[0]
            with self.sessions() as http:
                cursor = next((f["search_cursor"] for f in facts if f.get("search_cursor") and f["status"] == "verified"), None)
                result = observe_approved(RegistrationCloud(http, lib), lib, row["path"], row["generation"], approved,
                                          cursor, in_flight=bool(active),
                                          inventory=None if active else inventory or self.observation_inventory(lib))
            return {**result, "documentId": approved["id"], "docIds": [approved["id"]]}
        failures = [f for f in facts if f["status"] == "failed"]
        if failures:
            return {**identity, "registrationStatus": "failed", "reason": failures[0]["reason"] or "元の受付で登録結果を確認してください。"}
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
        candidates = [r for r in rows if r["registrationStatus"] in {"eligible", "registered"}
                      or r.get("reasonCode") == "unknown_generation"]
        if not candidates:
            return
        if facts is None:
            facts = self._receipt_rows(lib, candidates, tags)
        def check(row):
            result = self._receipt_state(lib, row, facts.get(row["path"]), inventory=inventory)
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
        # Never enumerate another administrator's history. Only check the exact
        # receipts referenced by this directory page, with bounded concurrency.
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
        for path, state in selected.items():
            if state["registrationStatus"] != "eligible":
                reason = state["reason"] or ("この原本は検索への反映待ちです。" if state["registrationStatus"] == "waiting" else "この版は登録済みです。")
                raise VersionConflict(f"{path}：{reason}")
        return selected

    def lookup(self, lib, query, *, fresh=False):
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
            matches.append({"name": name, "path": path, "uri": uri, "size": source.get("size"),
                            "generation": source.get("generation"), "docIds": ids,
                            "sourceStatus": source_state,
                            "indexStatus": index_state,
                            "selectable": bool(source and source_complete and index_complete and len(ids) == 1)})
            if len(matches) > _RESULT_LIMIT:
                break
        # A row's identity is checked separately from whether both enumerations finished.
        # An unlinked document still prevents a definitive "no matches" response.
        complete = source_complete and index_complete and (bool(matches) or not unlinked)
        return {"matches": matches[:_RESULT_LIMIT], "complete": complete,
                "truncated": len(matches) > _RESULT_LIMIT}
