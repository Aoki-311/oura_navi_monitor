"""Serve the actual materials page and worker on loopback with an emulator and synthetic Google responses."""
import base64
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
from threading import RLock
from urllib.parse import quote, unquote, urlsplit

import google_crc32c
import requests
import uvicorn
from fastapi.responses import JSONResponse
from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore

from app.domain.production_rag.registry import production_registry
from app.domain.rag_versions import LIBRARIES
from app.main import app
from app.repositories.rag_reader import NAMESPACE, READER_IMAGE
from app.repositories.rag_worker import verify_worker
from app.repositories.rag_versions import VersionJournal, VertexLibrary
from app.routers.rag_versions import service as materials_service
from app.services.rag_commands import Commands
from app.services.rag_versions import VersionService
from app.routers.rag_versions import upload_service
from app.services.rag_uploads import MaterialUploads
from app.settings import Settings, get_settings
from e2e.local_iap import install_local_iap

LIB = LIBRARIES["lcs-common-knowledge_1779621304899"]
OLD, NEW = "local-annual-2025", "local-annual-2026"
OTHER_OLD, OTHER_NEW = "local-second-2025", "local-second-2026"
PREFIX = "gs://lcs_rag_source/"
LINK = "https://365terumo.sharepoint.com/sites/Teams-00482/Shared%20Documents/lcs-rag-data/"


def synthetic_document(doc_id, registry_ref):
    title = doc_id + ".pdf"
    path = LIB.folder + "/local/" + title
    uri = PREFIX + path
    details = {"title": title, "url": LINK + quote(path), "rag_alias": "rag3", "source_scope": LIB.folder,
               "product_scope_label": "共通知識", "document_linkage_scope": "theme_only"}
    if doc_id in {NEW, OTHER_NEW}:
        details["source_ownership"] = {
            "schema_version": "source_ownership_v1", "registry_ref": registry_ref,
            "provenance": {"source_id": doc_id, "doc_id": doc_id, "chunk_id": "", "title": title, "uri": uri,
                           "source_scope": LIB.folder, "product_scope_label": "共通知識",
                           "document_linkage_scope": "theme_only", "lineage": ["manifest_generator"]},
            "owner": None, "related_entities": [], "resolution_status": "unresolved",
            "resolution_reason": "non_entity_scope", "confidence": 0.0, "lineage": ["non_entity_scope"],
        }
    return {"id": doc_id, "structData": details, "content": {"mimeType": "application/pdf", "uri": uri}}


def response(status, body, url):
    result = requests.Response()
    result.status_code = status
    result.url = url
    result._content_consumed = True
    result._content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return result


class LocalServices:
    """Never forwards HTTP. Unexpected hosts, resources or mutations fail the acceptance run."""
    def __init__(self, registry_ref, ledger, *, restore_case=False, uninterrupted=False):
        self.ledger = ledger
        self.lock = RLock()
        self.uploaded_ids = set()
        self.restore_case = restore_case
        self.uninterrupted = uninterrupted
        self.objects = {}
        self.docs = {}
        self.ops = {}
        self.events = []
        ids = (OLD, NEW, OTHER_OLD, OTHER_NEW) if restore_case else (OLD, NEW)
        self.source = {i: synthetic_document(i, registry_ref) for i in ids}
        self.docs[OLD] = deepcopy(self.source[OLD])
        if restore_case:
            self.docs[OTHER_OLD] = deepcopy(self.source[OTHER_OLD])
        self.docs["keep-other-id"] = synthetic_document("keep-other-id", registry_ref)
        for doc_id, row in self.source.items():
            self.objects[row["content"]["uri"]] = ("Synthetic PDF for " + doc_id).encode()
            self.objects[PREFIX + "manifests/" + doc_id + ".jsonl"] = (json.dumps(row) + "\n").encode()
        invalid = deepcopy(self.source[NEW])
        invalid["structData"]["source_ownership"]["provenance"]["source_id"] = "another-id"
        self.objects[PREFIX + "manifests/wrong-owner.jsonl"] = json.dumps(invalid).encode()
        if restore_case:
            shared = deepcopy(self.source[NEW])
            shared["id"] = OTHER_NEW
            shared["structData"]["source_ownership"]["provenance"].update(source_id=OTHER_NEW, doc_id=OTHER_NEW)
            self.objects[PREFIX + "manifests/shared-original.jsonl"] = json.dumps(shared).encode()
        self.save()

    def save(self):
        result = {"events": self.events, "indexIds": sorted(self.docs),
                  "uploaded": {i: {"title": self.source[i]["structData"]["title"],
                                   "uri": self.source[i]["content"]["uri"],
                                   "url": self.source[i]["structData"]["url"],
                                   "matchesIndex": self.docs.get(i) == self.source[i],
                                   "sha256": hashlib.sha256(self.objects[self.source[i]["content"]["uri"]]).hexdigest()}
                               for i in self.uploaded_ids}, "operations": list(self.ops)}
        tmp = self.ledger.with_suffix(".tmp")
        tmp.write_text(json.dumps(result, indent=2))
        tmp.replace(self.ledger)

    def get(self, url, **options):
        return self.request("GET", url, **options)

    def post(self, url, **options):
        return self.request("POST", url, **options)

    def request(self, method, url, **options):
        with self.lock:
            return self._request(method, url, **options)

    def _request(self, method, url, params=None, json=None, **options):
        parts = urlsplit(url)
        if parts.hostname == "us-central1-run.googleapis.com":
            assert method == "GET"
            # A simulated reader upgrade immediately after DELETE cannot invalidate a saved run.
            image = READER_IMAGE if self.restore_case or OLD in self.docs else "unreviewed-next-image"
            self.events.append({"method": "reader", "beforeDelete": OLD in self.docs})
            self.save()
            name = parts.path.rsplit("/", 1)[-1]
            metadata = {"name": name, "namespace": NAMESPACE, "generation": 1}
            if name == "lcs-rag-app":
                return response(200, {"metadata": metadata, "status": {"observedGeneration": 1,
                    "conditions": [{"type": "Ready", "status": "True"}],
                    "traffic": [{"percent": 100, "revisionName": "lcs-rag-app-local"}]}}, url)
            env = {"SEARCH_RESOURCE_PROJECT_ID": "lcs-general", "SEARCH_RESOURCE_PROJECT_NUMBER": "944550244370",
                   "SEARCH_LOCATION": "global", "SEARCH_BRANCH": "default_branch"}
            for lib in LIBRARIES.values():
                env[lib.alias.upper() + "_DATA_STORE_ID"] = lib.id
                env[lib.alias.upper() + "_SERVING_CONFIG_ID"] = "default_config"
            return response(200, {"metadata": metadata, "status": {"imageDigest": image}, "spec": {
                "containers": [{"env": [{"name": k, "value": v} for k, v in env.items()]}]}}, url)
        if parts.hostname == "storage.googleapis.com":
            return self.storage(method, url, parts.path, params or {}, options.get("data"))
        assert parts.hostname == "discoveryengine.googleapis.com", (method, url)
        path = parts.path.split("/v1/", 1)[1].replace("/branches/0/", "/branches/default_branch/")
        branch = LIB.resource + "/branches/default_branch"
        base = branch + "/documents"
        for lib in LIBRARIES.values():
            list_path = lib.resource + "/branches/default_branch/documents"
            if method == "GET" and path == list_path:
                visible = list(self.docs.values()) if lib == LIB else []
                return response(200, {"documents": [deepcopy(row) for row in visible]}, url)
        if path.startswith(base + "/"):
            doc_id = path[len(base) + 1:]
            if method == "GET":
                return response(200 if doc_id in self.docs else 404, self.docs.get(doc_id, {}), url)
            assert method == "DELETE" and (doc_id == OLD or self.restore_case and (
                doc_id == OTHER_OLD or (doc_id == NEW or doc_id in self.uploaded_ids) and self.docs.get(OLD) == self.source[OLD])), (method, path)
            self.events.append({"method": "delete", "id": doc_id})
            self.docs.pop(doc_id, None)
            self.save()
            return response(200, {}, url)
        if path == base + ":import":
            assert method == "POST" and json["reconciliationMode"] == "INCREMENTAL"
            docs = json["inlineSource"]["documents"]
            doc_id = docs[0]["id"]
            assert docs == [self.source[doc_id]] and (doc_id == NEW or doc_id in self.uploaded_ids or self.restore_case and doc_id in {OLD, OTHER_NEW})
            name = branch + "/operations/local-" + str(len(self.ops) + 1)
            self.ops[name] = {"name": name, "done": False}
            self.events.append({"method": "import", "id": doc_id, "name": name})
            self.save()
            return response(200, self.ops[name], url)
        if path == branch + "/operations" and method == "GET":
            return response(200, {"operations": list(self.ops.values())}, url)
        if method == "GET" and path in self.ops:
            if path.endswith("local-1") and not self.uninterrupted:
                if not self.ledger.with_suffix(".release").exists():
                    return response(200, self.ops[path], url)
                if not self.ops[path].get("done"):
                    imported_id = next(e["id"] for e in self.events if e.get("name") == path)
                    self.events.append({"method": "failed-operation", "id": imported_id})
                    if self.restore_case:
                        self.docs[imported_id] = deepcopy(self.source[imported_id])
                # HTTP succeeded, but the single document failed in the background job.
                self.ops[path].update(done=True, metadata={"failureCount": "1"},
                                      response={"errorSamples": [{"code": 13, "message": "synthetic import failure"}]})
            else:
                doc_id = next(e["id"] for e in self.events if e.get("name") == path)
                if not (self.restore_case and path.endswith("local-2")):
                    self.docs[doc_id] = deepcopy(self.source[doc_id])
                self.ops[path].update(done=True, metadata={"successCount": "1"}, response={})
            self.save()
            return response(200, self.ops[path], url)
        if method == "POST" and path == LIB.resource + "/servingConfigs/default_config:search":
            wanted = next((i for i in self.source if self.source[i]["structData"]["title"] == json["query"]), None)
            assert wanted, json
            self.events.append({"method": "search", "id": wanted, "page": 2 if json.get("pageToken") else 1})
            self.save()
            if not json.get("pageToken"):
                return response(200, {"results": [], "nextPageToken": "more"}, url)
            rows = [{"chunk": {"name": f"{base}/{wanted}/chunks/c1"}}] if wanted in self.docs else []
            return response(200, {"results": rows}, url)
        raise AssertionError((method, path))

    def storage(self, method, url, path, params, data):
        if path == "/upload/storage/v1/b/lcs_rag_source/o":
            assert method == "POST" and params["uploadType"] == "media" and str(params["ifGenerationMatch"]) == "0"
            key = PREFIX + params["name"]
            if key in self.objects:
                return response(412, {}, url)
            body = data.read() if hasattr(data, "read") else bytes(data)
            self.objects[key] = body
            if key.endswith(".jsonl"):
                row = json.loads(body)
                if row["id"] not in self.source:
                    self.uploaded_ids.add(row["id"])
                    self.source[row["id"]] = row
                    if self.restore_case:
                        # A distinct ID that attempts to reuse the held original.
                        shared = deepcopy(row)
                        shared["id"] = OTHER_NEW
                        shared["structData"]["source_ownership"]["provenance"].update(source_id=OTHER_NEW, doc_id=OTHER_NEW)
                        self.objects[PREFIX + "manifests/shared-original.jsonl"] = json.dumps(shared).encode()
            self.save()
            return response(200, {"name": params["name"]}, url)
        base = "/storage/v1/b/lcs_rag_source/o/"
        assert path.startswith(base)
        encoded = path[len(base):]
        if method == "POST":
            source, dest = [PREFIX + unquote(s) for s in encoded.split("/rewriteTo/b/lcs_rag_source/o/")]
            assert params["ifGenerationMatch"] == "0" and dest not in self.objects
            self.objects[dest] = self.objects[source]
            return response(200, {"done": True}, url)
        assert method == "GET"
        key = PREFIX + unquote(encoded)
        if key not in self.objects:
            return response(404, {}, url)
        buf = self.objects[key]
        generation = str(int.from_bytes(hashlib.sha256(buf).digest()[:6], "big"))
        if params.get("alt") == "media":
            assert params["generation"] == generation
            return response(200, buf, url)
        crc = base64.b64encode(google_crc32c.value(buf).to_bytes(4,"big")).decode()
        return response(200, {"size": str(len(buf)), "generation": generation, "crc32c": crc}, url)


def main():
    host = os.environ["FIRESTORE_EMULATOR_HOST"]
    if host.split(":")[0] != "127.0.0.1":
        raise ValueError("This fixture requires a loopback emulator")
    settings = Settings(_env_file=None, monitor_admin_allowlist="admin@example.invalid", monitor_allow_unverified_local=True)
    install_local_iap(app, settings)

    @app.middleware("http")
    async def fixture_api_scope(request, call_next):
        path = request.url.path
        if path.startswith("/api/") and not path.startswith("/api/admin/rag-versions"):
            return JSONResponse(status_code=503, content={"detail": "Outside the local materials fixture"})
        return await call_next(request)
    client = firestore.Client(project=f"demo-monitor-materials-{os.getpid()}", credentials=AnonymousCredentials())
    journal = VersionJournal(db=client)
    registry_ref = production_registry().snapshot.model_dump(mode="json")
    restore_case = os.environ.get("MONITOR_FIXTURE_RESTORE") == "1"
    fake = LocalServices(registry_ref, Path(os.environ["MONITOR_FIXTURE_LEDGER"]), restore_case=restore_case,
                         uninterrupted=os.environ.get("MONITOR_FIXTURE_SUCCESS") == "1")

    class FixtureLibrary(VertexLibrary):
        http = fake

    window = timedelta(milliseconds=300) if restore_case else timedelta(minutes=15)
    worker = VersionService(journal, FixtureLibrary, restore_visibility_window=window)
    executor = ThreadPoolExecutor(max_workers=2)
    # Google control-plane and approvals are isolated to this fixture.
    control_file = os.environ.get("MONITOR_FIXTURE_JOB_STATE")
    if control_file:
        from e2e.materials_worker_fixture import LocalWorkerControl
        control = LocalWorkerControl(Path(control_file))
        require_ready = lambda: verify_worker(control, control.revision)
    else:
        require_ready = lambda: None
    for library in LIBRARIES:
        journal.intake(library).set({"enabled": True})
    commands = Commands(journal=journal, wake=lambda: executor.submit(commands.drain, svc=worker),
                        require_ready=require_ready)
    app.dependency_overrides.update({get_settings: lambda: settings, materials_service: lambda: commands,
                                     upload_service: lambda: MaterialUploads(gateway=FixtureLibrary)})
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("MONITOR_LOCAL_PORT", "18739")))


if __name__ == "__main__":
    main()
