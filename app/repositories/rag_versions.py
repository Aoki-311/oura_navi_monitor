"""Narrow Google adapters for single-document replacement in production stores."""
from base64 import b64encode
from datetime import datetime, timedelta, timezone
from functools import cached_property
from hashlib import md5, sha256
import json
import re
from time import monotonic
from urllib.parse import quote
from uuid import uuid4

import requests
import google.auth
from google.auth.transport.requests import AuthorizedSession
from google.api_core.exceptions import AlreadyExists
from google.cloud import firestore

from app.domain.rag_versions import (
    LIBRARIES, SEARCH_PROJECT_NUMBER, SearchObservationPending, VersionConflict, VersionPending, digest, single_document, stored_document_metadata,
)
from app.domain.rag_diagnostics import import_parse_failure, rpc_diagnostic
from app.release_scope import MONITOR_RELEASE_OWNER, service_lock_document_id, validated_tombstone_disposition


class VertexLibrary:
    def __init__(self, library):
        self.library = library
        self.base = "https://discoveryengine.googleapis.com/v1/"
        self.docs = library.resource + "/branches/default_branch/documents"

    @cached_property
    def http(self):
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        return AuthorizedSession(credentials)

    def _blob(self, uri, *, stream=False, **params):
        name = quote(self.library.object_name(uri), safe="")
        url = f"https://storage.googleapis.com/storage/v1/b/{self.library.bucket}/o/{name}"
        response = self.http.get(url, params=params, timeout=12, **({"stream": True} if stream else {}))
        try:
            response.raise_for_status()
        except requests.HTTPError:
            response.close()
            raise
        return response

    def asset(self, uri):
        meta = self._blob(uri, fields="generation,size,crc32c").json()
        if not meta.get("crc32c") or int(meta["size"]) == 0:
            raise VersionConflict("原文または manifest が空です")
        return meta

    def existing_asset(self, uri):
        try:
            return self.asset(uri)
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                return None
            raise

    def keep_copy(self, source, version, target):
        # GCS copies within the bucket; no download is needed for the archive.
        existing = self.existing_asset(target)
        if existing is None:
            prefix = f"https://storage.googleapis.com/storage/v1/b/{self.library.bucket}/o/"
            src = quote(self.library.object_name(source), safe="")
            dest = quote(self.library.object_name(target), safe="")
            url = prefix + src + f"/rewriteTo/b/{self.library.bucket}/o/" + dest
            params = {"sourceGeneration": version["generation"], "ifGenerationMatch": "0"}
            while True:
                response = self.http.post(url, params=params, timeout=30)
                if response.status_code == 412:
                    break
                response.raise_for_status()
                result = response.json()
                if result.get("done"):
                    break
                params["rewriteToken"] = result["rewriteToken"]
            existing = self.asset(target)
        if any(existing[k] != version[k] for k in ("size", "crc32c")):
            raise VersionConflict("保存済み原文と復旧用原文の内容が一致しません")
        return existing

    def verify_reader(self):
        from app.repositories.rag_reader import verify_serving_reader
        return verify_serving_reader(self.library, http=self.http)

    def manifest(self, uri, document_id, *, allow_legacy=False):
        meta = self.asset(uri)
        if int(meta["size"]) > 120_000:
            raise VersionConflict("単一文書の manifest が大きすぎます")
        raw = self._blob(uri, alt="media", generation=meta["generation"]).content
        row = self.library.validate_document(single_document(raw), document_id, allow_legacy=allow_legacy)
        source = row["content"]["uri"]
        original = self.asset(source)
        if "content_sha256" in row["structData"]:
            checksum = sha256()
            with self._blob(source, alt="media", generation=original["generation"], stream=True) as response:
                for part in response.iter_content(chunk_size=1024 * 1024):
                    checksum.update(part)
            if checksum.hexdigest() != row["structData"]["content_sha256"]:
                raise VersionConflict("manifest の content_sha256 と原文の内容が一致しません")
        return {"row": row, "manifest": meta, "original": original}

    def _api(self, method, path, **kwargs):
        response = self.http.request(method, self.base + path, timeout=15, **kwargs)
        if response.status_code == 404 and method in ("GET", "DELETE"):
            return None
        response.raise_for_status()
        return response.json() if response.content else {}

    def document(self, doc_id):
        record = self._api("GET", self.docs + "/" + doc_id)
        return self._document_record(record, doc_id) if record is not None else None

    def list_documents(self, token):
        params = {"pageSize": 50}
        if token:
            params["pageToken"] = token
        result = self._api("GET", self.docs, params=params)
        if result is None:
            raise VersionConflict("対象ライブラリの資料一覧を取得できません")
        records = []
        for item in result.get("documents", []):
            tail = self._scoped_tail(item.get("name")) if item.get("name") else []
            doc_id = item.get("id") or (tail[1] if len(tail) == 2 and tail[0] == "documents" else "")
            if not doc_id:
                raise VersionConflict("資料一覧の文書 ID を確認できません")
            records.append(self._document_record(item, doc_id, for_listing=True))
        return records, result.get("nextPageToken", "")

    def put_immutable(self, uri, data, mime):
        name = self.library.object_name(uri)
        url = f"https://storage.googleapis.com/upload/storage/v1/b/{self.library.bucket}/o"
        with self.http.post(url, params={"name": name, "uploadType": "media", "ifGenerationMatch": "0"},
                            data=data, headers={"Content-Type": mime,
                                                "Content-MD5": b64encode(md5(data, usedforsecurity=False).digest()).decode()},
                            timeout=(8, 90)) as response:
            if response.status_code != 412:
                response.raise_for_status()
                return
        # No unconditional overwrite: an interrupted attempt may reuse exactly
        # the bytes it previously staged, pinned to the observed GCS generation.
        existing = self.asset(uri)
        if int(existing["size"]) == len(data):
            checksum = sha256()
            with self._blob(uri, alt="media", generation=existing["generation"], stream=True) as source:
                for chunk in source.iter_content(chunk_size=1024 * 1024):
                    checksum.update(chunk)
            if checksum.digest() == sha256(data).digest():
                return
        raise VersionConflict("同じ保存先に異なる内容があります。新しい版名のファイルを選んでください")

    def _document_record(self, record, doc_id, *, for_listing=False):
        if record.get("name"):
            if self._scoped_tail(record["name"]) != ["documents", doc_id]:
                raise VersionConflict("索引が別の資料を返しました")
            record.setdefault("id", doc_id)
        if record.get("id") != doc_id:
            raise VersionConflict("索引の文書 ID が一致しません")
        try:
            metadata = stored_document_metadata(record)
        except VersionConflict:
            if for_listing:
                return {"id": doc_id}
            raise
        if "jsonData" in record:
            record = dict(record)
            del record["jsonData"]
            record["structData"] = metadata
        return record

    def delete(self, doc_id):
        self._api("DELETE", self.docs + "/" + doc_id)

    def submit(self, row):
        # Inline import uses the exact validated manifest bytes represented by this
        # object. Replaying an ambiguous response upserts only the same document.
        result = self._api("POST", self.docs + ":import", json={
            "inlineSource": {"documents": [row]}, "reconciliationMode": "INCREMENTAL",
        })
        return result["name"]

    def _scoped_tail(self, name):
        # Discovery Engine returns the numeric project and branch 0 as aliases for
        # the configured project ID and default_branch in its own resource names.
        parts = str(name or "").split("/")
        store = self.library.resource.split("/")
        if (len(parts) < 12 or parts[0] != "projects" or parts[1] not in {store[1], SEARCH_PROJECT_NUMBER}
                or parts[2:8] != store[2:8] or parts[8] != "branches" or parts[9] not in {"0", "default_branch"}):
            return []
        return parts[10:]

    def operation(self, name):
        tail = self._scoped_tail(name)
        if len(tail) != 2 or tail[0] != "operations" or not re.fullmatch(r"[A-Za-z0-9_-]+", tail[1]):
            raise VersionConflict("対象ライブラリの処理番号を確認できません")
        # Resolve even a numeric alias through our configured project and branch.
        path = self.library.resource + "/branches/0/operations/" + tail[1]
        return self.operation_result(self._api("GET", path))

    @staticmethod
    def operation_result(op):
        if op is None:
            return "missing", {"category": "review"}
        if not op.get("done"):
            return "waiting", None
        samples = (op.get("response") or {}).get("errorSamples") or []
        reported = (op.get("metadata") or {}).get("failureCount")
        failed = int(reported) if reported is not None else None
        if op.get("error") or samples or failed:
            errors = [op["error"], *samples] if op.get("error") else samples
            diagnostic = rpc_diagnostic(errors, failed)
            diagnostic["sampleCount"] = len(samples)
            parse_errors = [error for error in errors if import_parse_failure([error], "")]
            if parse_errors:
                diagnostic["parseFailure"] = True
                event_time = (op.get("metadata") or {}).get("updateTime")
                if isinstance(event_time, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z", event_time):
                    diagnostic["parseFailureTime"] = event_time
                # Older requests imported several rows together. Keep only a hashed
                # manifest URI and its line number, never Google's raw error string.
                lines = []
                for error in parse_errors:
                    details = error.get("details")
                    if not isinstance(details, list):
                        continue
                    for detail in details:
                        if not isinstance(detail, dict) or detail.get("@type") != "type.googleapis.com/google.rpc.ResourceInfo":
                            continue
                        uri, _, line = str(detail.get("resourceName", "")).rpartition(":")
                        if uri.startswith("gs://") and uri.endswith("/manifest.jsonl") and re.fullmatch(r"[1-9][0-9]{0,2}", line):
                            lines.append([sha256(uri.encode()).hexdigest(), int(line)])
                if lines:
                    diagnostic["parseFailureLines"] = lines
            return "failed", diagnostic
        return "done", None

    def imports_pending(self):
        seen = set()
        page = ""
        while True:
            path = self.library.resource + "/branches/0/operations"
            result = self._api("GET", path, params={"pageToken": page, "pageSize": 100})
            if (not isinstance(result, dict) or not isinstance(result.get("operations", []), list)
                    or not isinstance(result.get("nextPageToken", ""), str)):
                raise VersionConflict("対象ライブラリの実行中操作を確認できません")
            if any(not isinstance(op, dict) or op.get("done") is not True for op in result.get("operations", [])):
                return True
            page = result.get("nextPageToken", "")
            if not page:
                return False
            if page in seen:
                raise VersionConflict("処理一覧を最後まで確認できません")
            seen.add(page)

    def _hit(self, item, doc_id):
        # True/False require one consistent identity. None means this result
        # cannot prove absence, even if another field appears to name a hit.
        if not isinstance(item, dict):
            return None
        document, chunk = item.get("document", {}), item.get("chunk", {})
        if not isinstance(document, dict) or not isinstance(chunk, dict):
            return None
        metadata = chunk.get("documentMetadata", {})
        if not isinstance(metadata, dict):
            return None
        identities = set()
        for record, key, chunk_name in ((document, "name", False), (chunk, "name", True),
                                        (metadata, "document", False)):
            if key not in record:
                continue
            value = record[key]
            if not isinstance(value, str):
                return None
            token = r"([^/\s?#]+)"
            pattern = (f"projects/{token}/locations/{token}/collections/{token}/dataStores/{token}"
                       f"/branches/{token}/documents/{token}")
            match = re.fullmatch(pattern + (r"/chunks/[^/\s?#]+" if chunk_name else ""), value)
            if not match or any(part in {".", ".."} for part in value.split("/")):
                return None
            project, location, collection, store, branch, identified = match.groups()
            project = "lcs-general" if project == SEARCH_PROJECT_NUMBER else project
            branch = "default_branch" if branch == "0" else branch
            identities.add((project, location, collection, store, branch, identified))
        explicit = document.get("id")
        if "id" in document and (not isinstance(explicit, str) or not re.fullmatch(r"[^/\s?#]+", explicit)):
            return None
        if not identities:
            return explicit == doc_id if explicit else None
        if len(identities) != 1:
            return None
        identity = identities.pop()
        if explicit and explicit != identity[-1]:
            return None
        return identity == ("lcs-general", "global", "default_collection", self.library.id, "default_branch", doc_id)

    def searchable(self, row, *, deadline=None, cursor=None):
        return self._search(row, deadline=deadline, cursor=cursor, mode="CHUNKS", page_size=100, max_pages=3)

    def searchable_worker(self, row, *, deadline=None, cursor=None):
        """Background worker full-chunk verification without 3-page artificial pauses."""
        worker_deadline = monotonic() + 30 if deadline is None else deadline
        return self._search(row, deadline=worker_deadline, cursor=cursor, mode="CHUNKS", page_size=100, max_pages=None)

    def searchable_documents(self, row, *, deadline=None, cursor=None):
        """Fast document-level readback check for already-settled deletions."""
        return self._search(row, deadline=deadline, cursor=cursor, mode="DOCUMENTS", page_size=100, max_pages=10)

    def _search(self, row, *, deadline=None, cursor=None, mode="CHUNKS", page_size=100, max_pages=3):
        body = {"query": row["structData"]["title"], "pageSize": page_size,
                "contentSearchSpec": {"searchResultMode": mode}}
        if deadline is None:
            deadline = monotonic() + 15
        progress = cursor if cursor is not None else {}
        hint = progress.get("hitPage", "")
        token = hint or progress.get("nextPage", "")
        seen = {token} if token else set()
        missing_identity = bool(progress.get("incomplete"))
        pages = 0
        while True:
            pages += 1
            request = {**body, "pageToken": token} if token else body
            try:
                result = self._api("POST", self.library.resource + "/servingConfigs/default_config:search", json=request)
            except requests.HTTPError as exc:
                if not token or exc.response is None or exc.response.status_code != 400:
                    raise
                progress.clear()
                raise SearchObservationPending(SearchObservationPending.INCOMPLETE) from exc
            if not isinstance(result, dict) or not isinstance(result.get("results", []), list):
                raise SearchObservationPending(SearchObservationPending.BAD_FORMAT)
            for item in result.get("results", []):
                match = self._hit(item, row["id"])
                if match:
                    progress.clear()
                    if token:
                        progress["hitPage"] = token
                    return True
                if match is None:
                    missing_identity = True
            if hint:
                # The hit moved. Recheck from the beginning and save any new
                # continuation; a previous hit page is never proof of absence.
                hint = token = ""
                seen.clear()
                progress.clear()
                missing_identity = False
                if monotonic() >= deadline:
                    raise SearchObservationPending(SearchObservationPending.TIME_LIMIT)
                continue
            page = result.get("nextPageToken")
            if page is None or page == "":
                progress.clear()
                if missing_identity:
                    raise SearchObservationPending(SearchObservationPending.NO_ID)
                return False
            if not isinstance(page, str):
                raise SearchObservationPending(SearchObservationPending.BAD_FORMAT)
            if page in seen:
                progress.clear()
                raise SearchObservationPending(SearchObservationPending.INCOMPLETE)
            seen.add(page)
            token = page
            progress.update(nextPage=token, incomplete=missing_identity)
            if monotonic() >= deadline or (cursor is not None and max_pages is not None and pages >= max_pages):
                raise SearchObservationPending(SearchObservationPending.TIME_LIMIT)


COMPLETE = {"completed", "restored", "cancelled"}
FREE_SLOT = COMPLETE | {"parked"}
PARKABLE = {"restore_failed", "verify_old", "remove_new", "await_old_citation", "restore_start"}


def reservation_keys(job):
    """The document IDs and literal GCS object paths that a frozen plan can touch."""
    try:
        req = job["request"]
        resources = {("id", req["old_id"]), ("id", req["new_id"]),
                     ("object", req["old_manifest"]), ("object", req["new_manifest"])}
        for version in ("old", "new"):
            row = job[version]["row"]
            if row["id"] != req[version + "_id"]:
                raise ValueError
            resources.add(("object", row["content"]["uri"]))
        for key in ("recoveryUri", "newRecoveryUri"):
            if job.get(key):
                resources.add(("object", job[key]))
        if not all(isinstance(value, str) and value for _, value in resources):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise VersionConflict("旧記録の文書 ID または原文が特定できません。換版の保留には資料の照合が必要です") from exc
    return sorted(digest([kind, value]) for kind, value in resources)


class VersionJournal:
    def __init__(self, db=None):
        self.db = db if db is not None else firestore.Client(project="lcs-developer-483404", database="lcs-user-data")
        self.libraries = self.db.collection("monitor_rag_replacements")

    def current(self, library):
        doc = self.libraries.document(library).get().to_dict() or {}
        return doc.get("job")

    def intake(self, library):
        return self.db.collection("monitor_rag_intake").document(library)

    def require_upload_open(self, library):
        owner = MONITOR_RELEASE_OWNER
        lock = self.db.collection(owner["releaseLockCollection"]).document(service_lock_document_id(owner)).get().to_dict()
        if lock is not None and validated_tombstone_disposition(lock, expected_owner=owner) != "aborted_pre":
            raise VersionConflict("Monitor のリリース中です。完了後に再試行してください")
        if (self.intake(library).get().to_dict() or {}).get("enabled") is not True:
            raise VersionConflict("このライブラリは新しい資料操作の受付を停止しています。")

    def open_libraries(self):
        return [row.id for row in self.db.collection("monitor_rag_intake").stream()
                if row.id in LIBRARIES and (row.to_dict() or {}).get("enabled") is True]

    def parked(self, library):
        return [doc.to_dict() for doc in self.libraries.document(library).collection("paused").stream()]

    @staticmethod
    def _reservations(tx, root, job):
        refs = [root.collection("reserved_resources").document(key) for key in reservation_keys(job)]
        return [(ref, (ref.get(transaction=tx).to_dict() or {}).get("runId")) for ref in refs]

    def move_recovery(self, library, job_id, run_id, actor, action, stage, revision):
        """Move a verified run between the active slot and its durable document reservations."""
        root = self.libraries.document(library)
        entry = root.collection("jobs").document(run_id)
        paused = root.collection("paused").document(run_id)

        @firestore.transactional
        def move(tx):
            state = root.get(transaction=tx).to_dict() or {}
            current = state.get("job") or {}
            archived = entry.get(transaction=tx).to_dict() or {}
            job = archived.get("job") or (current if current.get("runId") == run_id else {})
            if job.get("runId") != run_id or job.get("id") != job_id or job["request"]["library"] != library:
                raise VersionConflict("元の換版記録を確認してください")
            if job.get("stage") != stage or job.get("revision", 0) != revision:
                return job
            if digest({key: job[key] for key in ("request", "old", "new")}) != job_id:
                raise VersionConflict("登録済みの換版内容と一致しません")
            if state.get("leaseUntil") and state["leaseUntil"] > datetime.now(timezone.utc):
                raise VersionPending("実行中の処理が終わってから再試行してください")
            locks = self._reservations(tx, root, job)
            if action == "park":
                if stage not in PARKABLE or current.get("runId") != run_id:
                    raise VersionConflict("現在の旧版復旧を確認してから保留してください")
                if any(owner and owner != run_id for _, owner in locks):
                    raise VersionConflict("文書 ID または原文が別の保留中の換版と重なっています")
                job.update(stage="parked", resumeStage=stage, revision=revision + 1)
                for ref, _ in locks:
                    tx.set(ref, {"runId": run_id})
                req = job["request"]
                tx.set(paused, {"id": job_id, "runId": run_id, "revision": job["revision"], "library": library,
                                "oldId": req["old_id"], "newId": req["new_id"], "resumeStage": stage,
                                "oldFilename": job["old"]["row"]["content"]["uri"].rsplit("/", 1)[-1],
                                "newFilename": job["new"]["row"]["content"]["uri"].rsplit("/", 1)[-1],
                                "diagnostic": job.get("diagnostic"), "operation": job.get("operation")})
            else:
                if stage != "parked" or job.get("resumeStage") not in PARKABLE:
                    raise VersionConflict("保留した旧版復旧を選択してください")
                if current and current.get("stage") not in FREE_SLOT:
                    raise VersionConflict("このライブラリの別の換版が進行中です。完了または保留してから再開してください")
                if any(owner != run_id for _, owner in locks):
                    raise VersionConflict("保留資料の予約と実行番号が一致しません。状態を確認してください")
                job.update(stage=job.pop("resumeStage"), revision=revision + 1)
                for ref, _ in locks:
                    tx.delete(ref)
                tx.delete(paused)
            # A queued cursor and a worker reclaiming an expired command keep the
            # revision of the original operator action. Never let them adopt a
            # new revision across a suspension, even when the stage name repeats.
            job["recoveryFenceRevision"] = job["revision"]
            # Replacing the root also fences any worker whose lease expired.
            tx.set(root, {"job": job})
            if archived:
                tx.update(entry, {"job": job})
            else:
                tx.create(entry, {"job": job})
            tx.set(entry.collection("events").document(uuid4().hex), {
                "actor": actor, "at": firestore.SERVER_TIMESTAMP, "from": stage, "to": job["stage"],
                "action": action, "operation": job.get("operation"),
            })
            return job
        return move(self.db.transaction())

    def create(self, job, actor):
        return self.registration(job["request"], job["id"], actor, candidate=job)

    def enqueue_command(self, ref, record):
        owner = MONITOR_RELEASE_OWNER
        lock_ref = self.db.collection(owner["releaseLockCollection"]).document(service_lock_document_id(owner))

        @firestore.transactional
        def enqueue(tx):
            if ref.get(transaction=tx).to_dict() is not None:
                raise AlreadyExists("Command receipt exists")
            # Commit the command against the same serializable read that saw the
            # writer unfrozen. A release that wins the race blocks every new kind.
            lock = lock_ref.get(transaction=tx).to_dict()
            if lock is not None and validated_tombstone_disposition(lock, expected_owner=owner) != "aborted_pre":
                raise VersionConflict("Monitor のリリース中は新しい資料操作を登録できません。完了後に再試行してください")
            body = record["body"]
            library = body["request"]["library"] if record["kind"] in {"register", "replace"} else body["library"]
            if library not in LIBRARIES:
                raise VersionConflict("対象外のライブラリです")
            root = self.libraries.document(library)
            if (self.intake(library).get(transaction=tx).to_dict() or {}).get("enabled") is not True:
                # Closing new intake preserves a verified, previously registered
                # replacement, including a parked one that must first be recalled.
                if record["kind"] != "advance":
                    raise VersionConflict("このライブラリは新しい資料操作の受付を停止しています。")
                if body["action"] == "recall":
                    prior = root.collection("paused").document(body["runId"]).get(transaction=tx).to_dict() or {}
                else:
                    prior = (root.get(transaction=tx).to_dict() or {}).get("job") or {}
                if (prior.get("id"), prior.get("runId")) != (body["digest"], body["runId"]):
                    raise VersionConflict("このライブラリは登録済みの換版のみ再開できます。")
            fields = dict(record)
            if record["kind"] in {"register", "replace"}:
                current = (root.get(transaction=tx).to_dict() or {}).get("job")
                fields["registrationBaseline"] = current["runId"] if current else ""
                if current and current["stage"] not in FREE_SLOT:
                    if (current["id"], current["request"]) != (body["digest"], body["request"]):
                        raise VersionConflict("このライブラリには処理中の換版があります")
                    fields["registrationRunId"] = current["runId"]
            tx.create(ref, fields)
        enqueue(self.db.transaction())

    def registration(self, request, expected, actor, *, command_id=None, token=None, allow_new=True, candidate=None):
        """Bind registration to an archived run in the same transaction that chooses or creates it."""
        root = self.libraries.document(request["library"])
        jobs = root.collection("jobs")
        command = self.db.collection("monitor_rag_commands").document(command_id) if command_id else None

        @firestore.transactional
        def bind(tx):
            receipt = {}
            if command is not None:
                receipt = command.get(transaction=tx).to_dict() or {}
                if receipt.get("kind") not in {"register", "replace"} or (receipt.get("actor"), receipt.get("body")) != (
                    actor, {"request": request, "digest": expected}
                ):
                    raise VersionConflict("登録コマンドと換版内容が一致しません")
                bound = receipt.get("registrationRunId")
                if bound:
                    previous = (jobs.document(bound).get(transaction=tx).to_dict() or {}).get("job")
                    if not previous or (previous.get("id"), previous.get("request"), previous.get("runId")) != (expected, request, bound):
                        raise VersionConflict("登録コマンドの元の換版記録を確認できません")
                    return previous
                if not allow_new:
                    raise VersionConflict("旧バージョンの登録結果を特定できません。現在の処理を再読込してください")
                if not token or receipt.get("state") != "running" or receipt.get("token") != token:
                    raise VersionConflict("登録処理の実行権を再確認してください")

            current = (root.get(transaction=tx).to_dict() or {}).get("job")
            # A distinct command queued against the same empty/terminal slot
            # may first run AFTER its equivalent job was created and cancelled.
            superseded = ("registrationBaseline" in receipt and
                          (current["runId"] if current else "") != receipt["registrationBaseline"])
            if superseded and (not current or current.get("registrationPredecessor") != receipt["registrationBaseline"]):
                raise VersionConflict("登録後に別の換版が行われました。現在の処理を再読込してください")
            if superseded or (current and current["stage"] not in FREE_SLOT):
                if (current["id"], current["request"]) != (expected, request):
                    raise VersionConflict("このライブラリには処理中の換版があります")
                selected = current
            elif candidate is None:
                return None
            else:
                if any(owner for _, owner in self._reservations(tx, root, candidate)):
                    raise VersionConflict("この文書 ID または原文は保留中の換版が使用しています")
                selected = {**candidate, "registrationPredecessor": current["runId"] if current else ""}
                tx.set(root, {"job": selected})
                tx.create(jobs.document(selected["runId"]), {"job": selected, "createdBy": actor})
            if command is not None:
                tx.update(command, {"registrationRunId": selected["runId"]})
            return selected
        return bind(self.db.transaction())

    def advance(self, library, job_id, run_id, actor, step, origin_revision):
        root = self.libraries.document(library)
        token = uuid4().hex
        now = datetime.now(timezone.utc)

        @firestore.transactional
        def claim(tx):
            state = root.get(transaction=tx).to_dict() or {}
            job = state.get("job") or {}
            if (job.get("id"), job.get("runId")) != (job_id, run_id):
                raise VersionConflict("換版が見つかりません。画面を更新してください")
            if not job.get("recoveryFenceRevision", 0) <= origin_revision <= job.get("revision", 0):
                raise VersionConflict("保留・再開前の操作は終了しました。現在の換版を再読込してください")
            if state.get("leaseUntil") and state["leaseUntil"] > now:
                raise VersionPending("別の操作を実行中です")
            tx.update(root, {"token": token, "leaseUntil": now + timedelta(minutes=10)})
            return job

        @firestore.transactional
        def renew_lease(tx):
            state = root.get(transaction=tx).to_dict() or {}
            if state.get("token") != token:
                raise VersionConflict("実行権が別の処理に移りました。状態を再読込してください")
            tx.update(root, {"leaseUntil": datetime.now(timezone.utc) + timedelta(minutes=10)})

        job = claim(self.db.transaction())
        before = job["stage"]
        error = None
        try:
            step(job, lambda: renew_lease(self.db.transaction()))
        except Exception as exc:
            error = exc

        @firestore.transactional
        def finish(tx):
            state = root.get(transaction=tx).to_dict() or {}
            if state.get("token") != token:
                raise VersionConflict("処理状態を再確認してください")
            entry = root.collection("jobs").document(run_id)
            tx.set(root, {"job": job})
            tx.update(entry, {"job": job})
            tx.set(entry.collection("events").document(token), {
                "actor": actor, "at": firestore.SERVER_TIMESTAMP, "from": before,
                "to": job["stage"], "operation": job.get("operation"),
                "diagnostic": job.get("diagnostic"),
                "error": type(error).__name__ if error else None,
            })
        finish(self.db.transaction())
        if error:
            raise error
        return job
