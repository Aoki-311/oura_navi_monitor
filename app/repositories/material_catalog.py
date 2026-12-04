"""Read-only, BU-scoped inventory of original objects and Vertex document references."""
from dataclasses import dataclass
import logging
from threading import Lock
from time import monotonic
from unicodedata import normalize

import google.auth
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from requests import RequestException

from app.domain.material_paths import IndexedPaths, citation_paths
from app.domain.rag_versions import LIBRARIES, SEARCH_PROJECT_NUMBER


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
        params = {"prefix": prefix, "fields": "items(name,size,generation),prefixes,nextPageToken",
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
        return {"prefix": folder, "folders": children,
                "files": [self._file(lib, item) for item in page.get("items", [])
                          if item["name"].startswith(prefix) and "/" not in item["name"][len(prefix):]
                          and business_file(lib, item["name"])],
                "nextPageToken": page.get("nextPageToken", "")}

    @staticmethod
    def _documents(http, lib, token):
        params = {"pageSize": 1000, "fields": "documents(name,id,content/uri,structData),nextPageToken"}
        if token:
            params["pageToken"] = token
        response = http.get(f"https://discoveryengine.googleapis.com/v1/{lib.resource}/branches/default_branch/documents",
                            params=params, timeout=(3, 8))
        response.raise_for_status()
        return response.json()

    def _scan(self, lib, *, index):
        values = IndexedPaths() if index else {}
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
                            uri = (doc.get("content") or {}).get("uri", "")
                            doc_id = doc.get("id") or doc.get("name", "").rsplit("/", 1)[-1]
                            source = uri[len(bucket_prefix):] if uri.startswith(bucket_prefix) else None
                            for key in citation_paths(lib, doc.get("structData") or {}):
                                values.citations.setdefault(key, set()).add((source, doc_id))
                            if not uri:
                                unlinked = True
                                continue
                            if not uri.startswith(bucket_prefix):
                                continue
                            path = uri[len(bucket_prefix):]
                            if not business_file(lib, path):
                                continue
                            parent, _, tail = doc.get("name", "").rpartition("/")
                            if parent + "/" not in expected_parents or not tail or doc.get("id", tail) != tail:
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
