"""Read-only, BU-scoped inventory of original objects and Vertex document references."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import logging
from threading import Lock
from time import monotonic
from unicodedata import normalize

import google.auth
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from requests import RequestException

from app.domain.material_originals import GENERATION, VERSION_MISMATCH, LegacyReceiptPointer, OriginalIndex, OriginalInventory
from app.domain.material_paths import citation_paths, comparison_path
from app.domain.rag_diagnostics import document_parse_failure
from app.domain.rag_versions import (
    LIBRARIES, SEARCH_PROJECT_NUMBER, VersionConflict, replacement_metadata_supported, stored_document_metadata,
)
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

    @staticmethod
    def _objects(http, lib, prefix, token, *, directory=False):
        fields = "name,size,generation,metadata" if directory else "name,size,generation"
        params = {"prefix": prefix, "fields": f"items({fields}),prefixes,nextPageToken",
                  "maxResults": 200 if directory else 1000}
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
        values = OriginalIndex() if index else {}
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
                                           index_time=index_time)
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
            inventory = OriginalInventory(self._snapshot(lib, fresh=True))
            page["files"] = [inventory.classify(source) for source in page["files"]]
            self._match_legacy_receipts(lib, inventory, page["files"], tags)
            self._apply_parse_failures(lib, inventory, page["files"])
        return page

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
        # receipts referenced by this directory page. Bound optional cloud reads
        # to one parallel wave so an old catalogue cannot hold up folder browsing.
        groups = {}
        for row in rows:
            if row.get("reasonCode") != "unknown_generation" or row["path"] not in tags:
                continue
            checksum = inventory.index.documents[row["documentId"]].checksum
            ptr = LegacyReceiptPointer.from_tags(lib, row, tags[row["path"]], checksum)
            if ptr:
                key = (ptr.owner, ptr.batch)
                if key in groups or len(groups) < 8:
                    groups.setdefault(key, []).append((ptr, row, checksum))
        if not groups:
            return
        with ThreadPoolExecutor(max_workers=len(groups)) as workers:
            for key, record in zip(groups, workers.map(lambda key: self._legacy_receipt(lib, key), groups)):
                for ptr, row, checksum in groups[key]:
                    version = ptr.verified_generation(record, row, checksum)
                    if version is None:
                        continue
                    row.pop("reasonCode", None)
                    if version == row["generation"]:
                        row.update(inventory.index.documents[row["documentId"]].registration_state())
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
        for path, state in selected.items():
            if state["registrationStatus"] != "eligible":
                reason = state["reason"] or "この版は登録済みです。"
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
