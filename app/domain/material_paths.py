"""Material object spelling and the library-scoped identity of a SharePoint link."""
from unicodedata import normalize
from urllib.parse import unquote, urlsplit

from app.domain.rag_versions import SHAREPOINT_HOST, SHAREPOINT_PATH, VersionConflict, digest

MISW_SHAREPOINT_PATH = "/sites/Teams-02164/Shared Documents/General/Oura navi作業用フォルダ/MISW_RAG_検証/"


def comparison_path(path):
    return normalize("NFC", path).casefold()


def destination(path, old=None):
    if old and comparison_path(path) == comparison_path(old["path"]):
        return old["path"]
    return path


def citation_paths(lib, metadata):
    """Decode an actual stored link once; query parameters do not identify another file."""
    base = comparison_path(SHAREPOINT_PATH if lib.bu == "lcs" else MISW_SHAREPOINT_PATH)
    result = set()
    for field in ("url", "source_url"):
        url = metadata.get(field)
        if not isinstance(url, str):
            continue
        try:
            parts = urlsplit(url)
            path = comparison_path(unquote(parts.path, errors="strict"))
        except (UnicodeError, ValueError):
            continue
        if parts.scheme == "https" and parts.netloc.lower() == SHAREPOINT_HOST and path.startswith(base + comparison_path(lib.folder) + "/"):
            result.add(path[len(base):])
    return result


def path_reservation(lib, identity):
    return f"_monitor_uploads/v1/{lib.bu}/{lib.id}/mutation-reservations/{digest(['path', comparison_path(identity)])}.json"


class IndexedPaths(dict):
    """Exact GCS path -> IDs, plus the actual citations read in the same listing."""
    def __init__(self):
        super().__init__()
        self.citations = {}


class MaterialPathConflict(VersionConflict):
    """Another exact GCS object or Vertex document occupies this logical path."""


def check_new_source_reference(refs, path):
    if getattr(refs, "unlinked_documents", False) and not refs.get(path):
        raise MaterialPathConflict("原本の保存先が記録されていない検索資料があり、登録の有無を確認できません。")


def check_path_owners(identities, sources, refs, allowed_sources, allowed_docs):
    """Exact owners alone may occupy an equivalent object or citation path."""
    if getattr(refs, "unreadable_metadata", False):
        raise MaterialPathConflict("読み取れない検索登録があり、引用先の重複を照合できません。")
    if identities & getattr(refs, "conflicting_paths", set()):
        raise MaterialPathConflict("登録済み資料の原本のパスまたはバケットが一致しません。")
    for path in sources:
        if comparison_path(path) in identities and path not in allowed_sources:
            raise MaterialPathConflict("同じ保存先または引用リンクを使用する原本があります：" + path)
    for path, ids in refs.items():
        if comparison_path(path) in identities and (ids is None or any((path, doc) not in allowed_docs for doc in ids)):
            raise MaterialPathConflict("同じ保存先の検索登録があります：" + path)
    for key in identities:
        for path, doc in getattr(refs, "citations", {}).get(key, ()):
            if (path, doc) not in allowed_docs:
                raise MaterialPathConflict("同じ SharePoint リンクを使用する別の登録資料があります。資料の保存先を確認してください。")
