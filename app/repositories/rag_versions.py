"""Narrow Google adapters for single-document replacement in production stores."""
from datetime import datetime, timedelta, timezone
from functools import cached_property
from urllib.parse import quote
from uuid import uuid4

import requests
import google.auth
from google.auth.transport.requests import AuthorizedSession
from google.cloud import firestore

from app.domain.rag_versions import VersionConflict, single_document

APP_RESOURCE = "projects/lcs-developer-483404/locations/us-central1/services/lcs-rag-app"


class VertexLibrary:
    def __init__(self, library):
        self.library = library
        self.base = "https://discoveryengine.googleapis.com/v1/"
        self.docs = library.resource + "/branches/default_branch/documents"

    @cached_property
    def http(self):
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        return AuthorizedSession(credentials)

    def _blob(self, uri, **params):
        name = quote(self.library.object_name(uri), safe="")
        url = f"https://storage.googleapis.com/storage/v1/b/{self.library.bucket}/o/{name}"
        response = self.http.get(url, params=params, timeout=12)
        response.raise_for_status()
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
        # GCS copies within the bucket; the worker never streams original files.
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

    def manifest(self, uri, document_id):
        meta = self.asset(uri)
        if int(meta["size"]) > 120_000:
            raise VersionConflict("単一文書の manifest が大きすぎます")
        raw = self._blob(uri, alt="media", generation=meta["generation"]).content
        row = self.library.validate_document(single_document(raw), document_id)
        return {"row": row, "manifest": meta, "original": self.asset(row["content"]["uri"])}

    def _api(self, method, path, **kwargs):
        response = self.http.request(method, self.base + path, timeout=15, **kwargs)
        if response.status_code == 404 and method in ("GET", "DELETE"):
            return None
        response.raise_for_status()
        return response.json() if response.content else {}

    def document(self, doc_id):
        return self._api("GET", self.docs + "/" + doc_id)

    def delete(self, doc_id):
        self._api("DELETE", self.docs + "/" + doc_id)

    def submit(self, row):
        # Inline import uses the exact validated manifest bytes represented by this
        # object. Replaying an ambiguous response upserts only the same document.
        result = self._api("POST", self.docs + ":import", json={
            "inlineSource": {"documents": [row]}, "reconciliationMode": "INCREMENTAL",
        })
        return result["name"]

    def operation(self, name):
        if not isinstance(name, str) or "/operations/" not in name or not name.startswith("projects/") or ".." in name:
            raise VersionConflict("処理番号が不正です")
        op = self._api("GET", name)
        if op is None:
            raise VersionConflict("インポート処理を確認できません")
        if not op.get("done"):
            return "waiting"
        if op.get("error") or (op.get("response") or {}).get("errorSamples") or int((op.get("metadata") or {}).get("failureCount", 0)):
            return "failed"
        return "done"

    def imports_pending(self):
        # Includes earlier submissions whose HTTP response was lost. Never
        # restore or discard a version while an import can still write it.
        page = ""
        while True:
            path = self.library.resource + "/branches/default_branch/operations"
            result = self._api("GET", path, params={"pageToken": page, "pageSize": 100})
            if result is None:
                raise VersionConflict("対象ライブラリの実行中操作を確認できません")
            if any(not op.get("done") for op in result.get("operations", [])):
                return True
            page = result.get("nextPageToken", "")
            if not page:
                return False

    def searchable(self, row):
        result = self._api("POST", self.library.resource + "/servingConfigs/default_config:search",
                           json={"query": row["structData"]["title"], "pageSize": 50})
        return any(item.get("document", {}).get("id") == row["id"] or
                   item.get("chunk", {}).get("documentMetadata", {}).get("document", "").rsplit("/", 1)[-1] == row["id"]
                   for item in result.get("results", []))


COMPLETE = {"completed", "restored", "cancelled"}


class VersionJournal:
    def __init__(self):
        self.db = firestore.Client(project="lcs-developer-483404", database="lcs-user-data")
        self.libraries = self.db.collection("monitor_rag_replacements")

    def approval(self, plan_id):
        # Published separately by the production reader release / acceptance process.
        proof = self.db.collection("rag_reader_releases").document(plan_id).get().to_dict() or {}
        if not proof:
            return {}
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        with AuthorizedSession(credentials) as session:
            response = session.get("https://run.googleapis.com/v2/" + APP_RESOURCE, timeout=12)
            response.raise_for_status()
            live = response.json()
        revisions = {t.get("revision") for t in live.get("trafficStatuses", []) if t.get("percent", 0) > 0}
        revisions = {str(r).rsplit("/", 1)[-1] for r in revisions}
        return proof if revisions == {proof.get("revision")} else {}

    def current(self, library):
        doc = self.libraries.document(library).get().to_dict() or {}
        return doc.get("job")

    def create(self, job, actor):
        root = self.libraries.document(job["request"]["library"])
        entry = root.collection("jobs").document(job["runId"])

        @firestore.transactional
        def create(tx):
            current = root.get(transaction=tx).to_dict() or {}
            if current.get("job") and current["job"]["stage"] not in COMPLETE:
                if current["job"]["id"] == job["id"]:
                    return current["job"]
                raise VersionConflict("このライブラリには処理中の換版があります")
            tx.set(root, {"job": job})
            tx.set(entry, {"job": job, "createdBy": actor})
            return job
        return create(self.db.transaction())

    def advance(self, library, job_id, run_id, actor, step):
        root = self.libraries.document(library)
        token = uuid4().hex
        now = datetime.now(timezone.utc)

        @firestore.transactional
        def claim(tx):
            state = root.get(transaction=tx).to_dict() or {}
            job = state.get("job") or {}
            if (job.get("id"), job.get("runId")) != (job_id, run_id):
                raise VersionConflict("換版が見つかりません。画面を更新してください")
            if state.get("leaseUntil") and state["leaseUntil"] > now:
                raise VersionConflict("別の操作を実行中です")
            tx.update(root, {"token": token, "leaseUntil": now + timedelta(minutes=10)})
            return job

        job = claim(self.db.transaction())
        before = job["stage"]
        error = None
        try:
            step(job)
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
                "error": type(error).__name__ if error else None,
            })
        finish(self.db.transaction())
        if error:
            raise error
        return job
