"""Generation-conditional GCS operations for administrator upload batches."""
import base64
from hashlib import md5
import json
from urllib.parse import quote
from uuid import UUID, uuid4

from app.domain.rag_versions import SEARCH_PROJECT_NUMBER, VersionConflict
from app.repositories.material_catalog import InventoryUnavailable


IMPORT_HOLD_OWNER = "monitor-import-hold"


class ImportProtectionUnavailable(VersionConflict):
    """A storage setting, permission or prior hold needs attention before retry."""


def upload_metadata(info):
    tags = (info.get("metadata") or {}).copy()
    if info.get("temporaryHold") and IMPORT_HOLD_OWNER in tags:
        # A registration hold is operational metadata, independent of the upload receipt.
        tags.pop(IMPORT_HOLD_OWNER)
    return tags


class MaterialStorage:
    def __init__(self, http, library):
        self.http = http
        self.lib = library
        self.root = f"https://storage.googleapis.com/storage/v1/b/{library.bucket}/o"
        self.upload_url = f"https://storage.googleapis.com/upload/storage/v1/b/{library.bucket}/o"

    def object_url(self, path):
        return f"{self.root}/{quote(path, safe='')}"

    def registration_page(self, lib, cursor, page_size):
        prefix = f"_monitor_uploads/v1/{lib.bu}/{lib.id}/"
        params = {"prefix": prefix, "fields": "items(name),nextPageToken",
                  "maxResults": min(1000, page_size + int(bool(cursor)))}
        if cursor:
            params["startOffset"] = cursor
        response = self.http.get(self.root, params=params, timeout=(3, 15))
        response.raise_for_status()
        page = response.json()
        names = [item["name"] for item in page.get("items", []) if item["name"] > cursor]
        if page.get("nextPageToken") and not names:
            raise InventoryUnavailable("receipt listing made no progress")
        return names, names[-1] if page.get("nextPageToken") else ""

    def metadata(self, path, *, generation=None):
        options = {"params": {"generation": generation}} if generation is not None else {}
        response = self.http.get(self.object_url(path), timeout=(3, 10), **options)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        item = response.json()
        observed = str(item.get("generation", ""))
        if item.get("name") != path or not observed.isdecimal() or (generation is not None and observed != generation):
            raise InventoryUnavailable("invalid object identity")
        return item

    def set_import_hold(self, path, generation, token, *, enabled, expected_metageneration=None):
        """Protect the live URI Vertex will fetch, without releasing another owner's hold."""
        if str(UUID(token)) != token:
            raise ValueError("invalid import hold owner")
        for _ in range(4):
            info = self.metadata(path)
            if not info or str(info["generation"]) != generation:
                if enabled:
                    raise VersionConflict("原本または manifest が確認時の版から変わりました。資料を選び直してください。")
                return
            active = info.get("temporaryHold", False)
            owner = (info.get("metadata") or {}).get(IMPORT_HOLD_OWNER)
            meta = str(info.get("metageneration", ""))
            retiring = (not enabled and expected_metageneration is not None
                        and meta == expected_metageneration and not active and owner is None)
            if enabled:
                if active is True and owner == token:
                    return
                if active or owner is not None:
                    raise ImportProtectionUnavailable("別の処理で資料を保護しています。保護を解除できるか管理者に確認してください。")
            elif owner != token and not retiring:
                return
            if not meta.isdecimal():
                raise InventoryUnavailable("missing object metageneration")
            if enabled and expected_metageneration is not None and meta != expected_metageneration:
                raise VersionConflict("確認後に原本または manifest の保護設定が変わりました。")
            # Do not address a historical generation. Both preconditions must
            # hold on the live object named by the unchanged manifest URI.
            # Keep every upload/ownership tag from the same metageneration.
            # JSON PATCH removes only a custom metadata key whose value is null.
            # If the worker lost its lease before its first PATCH arrived,
            # consume its reserved metageneration. A delayed acquire can no
            # longer succeed after this cleanup releases the object.
            desired = enabled or retiring
            tags = {**(info.get("metadata") or {}), IMPORT_HOLD_OWNER: token if desired else None}
            response = self.http.patch(self.object_url(path), params={
                "ifGenerationMatch": generation, "ifMetagenerationMatch": meta,
            }, json={"temporaryHold": desired, "metadata": tags},
                timeout=(3, 15))
            if response.status_code in (404, 412):
                continue
            if response.status_code == 403:
                raise ImportProtectionUnavailable("原本の保護設定を更新する権限がありません。管理者に確認してください。")
            if response.status_code == 400:
                raise ImportProtectionUnavailable("原本の保護設定を更新できません。バケットの設定を管理者に確認してください。")
            response.raise_for_status()
            updated = response.json()
            expected_tags = {key: value for key, value in tags.items() if value is not None}
            if (updated.get("name") == path and str(updated.get("generation")) == generation
                    and updated.get("temporaryHold", False) is desired
                    and (updated.get("metadata") or {}) == expected_tags):
                if retiring:
                    continue
                return
            raise InventoryUnavailable("GCS did not confirm the expected import hold")
        raise InventoryUnavailable("object metadata changed while updating import protection")

    def receipt(self, path):
        # Pin the media read to the metadata generation. A concurrent update
        # can retire that generation between calls in a non-versioned bucket.
        for _ in range(5):
            item = self.metadata(path)
            if item is None:
                return None, "0"
            generation = str(item["generation"])
            response = self.http.get(self.object_url(path), params={"alt": "media", "generation": generation},
                                     timeout=(3, 10))
            if response.status_code != 404:
                response.raise_for_status()
                return response.json(), generation
        raise InventoryUnavailable("receipt changed during read")

    @staticmethod
    def _pack(value):
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode()

    @staticmethod
    def _unpack(value):
        return json.loads(base64.b64decode(value.encode("ascii"), altchars=b"-_", validate=True))

    def save_receipt(self, path, value, generation, summary):
        data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        tags = {"monitor-summary": self._pack(summary)}
        response = self._insert(path, "application/json", data, tags, generation)
        if response.status_code == 412:
            return False
        response.raise_for_status()
        return True

    def recent_receipts(self, prefix, limit, cursor, *, kind=None):
        # GCS lists in name order; only list metadata is needed to sort by
        # time. Never fetch every receipt body just to render its history row.
        before = None
        if cursor:
            try:
                stamp, name = self._unpack(cursor)
                if not isinstance(stamp, str) or not isinstance(name, str) or not name.startswith(prefix):
                    raise ValueError
                before = (stamp, name)
            except (ValueError, TypeError, UnicodeError) as exc:
                raise ValueError("保存履歴のページを選び直してください。") from exc
        page_token = ""
        seen = set()
        recent = []
        while True:
            params = {"prefix": prefix, "delimiter": "/", "maxResults": 1000,
                      "fields": "items(name,updated,metadata),nextPageToken"}
            if page_token:
                params["pageToken"] = page_token
            response = self.http.get(self.root, params=params, timeout=(3, 10))
            response.raise_for_status()
            page = response.json()
            for item in page.get("items", []):
                name = item["name"]
                order = (item["updated"], name)
                if (name.startswith(prefix) and "/" not in name[len(prefix):] and name.endswith(".json")
                        and (before is None or order < before)):
                    raw = item.get("metadata", {}).get("monitor-summary", "")
                    if kind is not None:
                        try:
                            if self._unpack(raw).get("kind") != kind:
                                continue
                        except (ValueError, TypeError, UnicodeError, AttributeError) as exc:
                            raise InventoryUnavailable("invalid registration summary") from exc
                    recent.append((order, raw))
            recent = sorted(recent, key=lambda r: r[0], reverse=True)[:limit + 1]
            page_token = page.get("nextPageToken")
            if not page_token:
                break
            if page_token in seen:
                raise InventoryUnavailable("repeated page token")
            seen.add(page_token)
        more = self._pack(recent[limit-1][0]) if len(recent) > limit else ""
        try:
            return [(key[1], self._unpack(raw)) for key, raw in recent[:limit]], more
        except (ValueError, TypeError, UnicodeError) as exc:
            raise InventoryUnavailable("invalid upload summary") from exc

    def check_old(self, old):
        info = self.metadata(old["path"])
        if not info or str(info["generation"]) != old["generation"]:
            return False
        doc_id = old["docId"]
        resource = f"{self.lib.resource}/branches/default_branch/documents/{quote(doc_id, safe='')}"
        response = self.http.get("https://discoveryengine.googleapis.com/v1/" + resource,
                                 params={"fields": "name,id,content/uri"}, timeout=(3, 10))
        if response.status_code == 404:
            return False
        response.raise_for_status()
        doc = response.json()
        valid_names = {
            f"{self.lib.resource.replace('projects/lcs-general/', 'projects/' + project + '/')}"
            f"/branches/{branch}/documents/{doc_id}"
            for project in ("lcs-general", SEARCH_PROJECT_NUMBER) for branch in ("default_branch", "0")
        }
        return (doc.get("name") in valid_names and doc.get("id") == doc_id
                and (doc.get("content") or {}).get("uri") == f"gs://{self.lib.bucket}/{old['path']}")

    def _insert(self, name, mime, data, tags, generation, *, metageneration=None):
        # Metadata and bytes must be committed in one GCS operation: both
        # identify our own write if the client loses its first acknowledgement.
        boundary = uuid4().hex
        metadata = {"name": name, "contentType": mime, "metadata": tags,
                    "md5Hash": base64.b64encode(md5(data, usedforsecurity=False).digest()).decode()}
        body = b"".join([f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode(),
                         json.dumps(metadata, ensure_ascii=False).encode(),
                         f"\r\n--{boundary}\r\nContent-Type: {mime}\r\n\r\n".encode(),
                         data, f"\r\n--{boundary}--\r\n".encode()])
        params = {"uploadType": "multipart", "ifGenerationMatch": generation}
        if metageneration is not None:
            params["ifMetagenerationMatch"] = metageneration
        return self.http.post(self.upload_url, params=params,
                              headers={"Content-Type": f"multipart/related; boundary={boundary}"},
                              data=body, timeout=(5, 90))

    def existing_upload(self, name, data, tags):
        current = self.metadata(name)
        if current is None:
            return None
        if upload_metadata(current) != tags:
            return False, str(current["generation"])
        expected_md5 = base64.b64encode(md5(data, usedforsecurity=False).digest()).decode()
        if str(current.get("size")) != str(len(data)) or current.get("md5Hash") != expected_md5:
            raise InventoryUnavailable("size or checksum of prior upload cannot be verified")
        return True, str(current["generation"])

    def insert_original(self, name, mime, data, tags):
        response = self._insert(name, mime, data, tags, "0")
        if response.status_code != 412:
            response.raise_for_status()
        found = self.existing_upload(name, data, tags)
        if found is None:
            raise InventoryUnavailable("missing object after insert")
        ours, generation = found
        if not ours:
            if response.status_code == 412:
                return None
            raise InventoryUnavailable("uploaded object changed before verification")
        return generation

    def delete_manifest(self, path, generation):
        """Delete a temporary registration manifest.jsonl after verified completion."""
        if not isinstance(path, str) or not path.endswith("/manifest.jsonl") or not str(generation).isdecimal():
            raise ValueError("invalid temporary manifest target")
        response = self.http.delete(
            self.object_url(path),
            params={"ifGenerationMatch": str(generation)},
            timeout=(3, 15),
        )
        if response.status_code in (404, 412):
            return False
        response.raise_for_status()
        return True
