from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json

from fastapi.testclient import TestClient
import pytest

from app.domain.rag_versions import LIBRARIES, Replacement, VersionConflict, single_document
from app.main import app
from app.routers.rag_versions import service
from app.security.auth import AdminIdentity, require_admin
from app.services.rag_commands import execute
from app.services.rag_versions import VersionService

LIB = LIBRARIES["misw-product-base_1795660923957"]
ROOT = "gs://misw_rag_source/"
LINK = "https://365terumo.sharepoint.com/sites/Teams-02164/Shared%20Documents/General/Oura%20navi作業用フォルダ/MISW_RAG_検証/"
REQ = Replacement(library=LIB.id, old_id="old", new_id="new",
                  old_manifest=ROOT + "manifests/old.jsonl", new_manifest=ROOT + "manifests/new.jsonl")


def row(doc_id):
    name = "01_Product_base/" + doc_id + ".pdf"
    return {"id": doc_id, "content": {"uri": ROOT + name, "mimeType": "application/pdf"},
            "structData": {"url": LINK + name, "title": doc_id}}


class Cloud:
    def __init__(self):
        self.docs = {"old": row("old")}
        self.generations = {}
        self.submitted = []
        self.deleted = []
        self.result = "done"
        self.search = True
        self.stale = set()

    def asset(self, uri):
        return {"generation": self.generations.get(uri, "1")}

    def keep_copy(self, source, version, target):
        assert self.asset(source) == version
        return self.asset(target)

    def manifest(self, uri, doc_id):
        data = LIB.validate_document(row(doc_id), doc_id)
        return {"row": data, "manifest": self.asset(uri), "original": self.asset(data["content"]["uri"])}

    def document(self, doc_id):
        return self.docs.get(doc_id)

    def delete(self, doc_id):
        self.deleted.append(doc_id)
        self.docs.pop(doc_id, None)

    def submit(self, data):
        self.submitted.append(data["id"])
        self.pending = deepcopy(data)
        return "projects/project/operations/one"

    def operation(self, name):
        if self.result == "done":
            self.docs[self.pending["id"]] = self.pending
        return self.result

    def imports_pending(self):
        return False

    def searchable(self, data):
        return self.search and (data["id"] in self.docs or data["id"] in self.stale)


class Journal:
    def __init__(self):
        self.job = None
        self.evidence = {}

    def approval(self, _):
        return self.evidence

    def create(self, job, _):
        self.job = job
        return job

    def advance(self, _, job_id, run_id, actor, step):
        assert run_id == self.job["runId"]
        assert self.job["id"] == job_id
        step(self.job)
        return self.job

    def current(self, _):
        return self.job


@pytest.fixture
def flow():
    cloud, journal = Cloud(), Journal()
    svc = VersionService(journal, lambda _: cloud)
    job = svc.preview(REQ)
    svc.register(REQ, job["id"], "operator")
    journal.evidence = {"service": "lcs-rag-app", "library": LIB.id, "planDigest": job["id"],
                        "revision": "prod-1", "readerCompatible": True,
                        "validUntil": datetime.now(timezone.utc) + timedelta(hours=1)}
    return svc, cloud, journal


def step(flow, action="next"):
    svc, _, journal = flow
    return svc.advance(LIB.id, journal.job["id"], journal.job["runId"], "admin", action, journal.job["stage"])["stage"]


def cite(journal, which):
    journal.evidence[which + "Citation"] = {
        "runId": journal.job["runId"], "documentId": which, "requestId": "prod-answer", "revision": "prod-1", "url": row(which)["structData"]["url"]}


def test_nine_fixed_libraries_and_single_row():
    assert [lib.bu for lib in LIBRARIES.values()].count("lcs") == 4
    assert [lib.bu for lib in LIBRARIES.values()].count("misw") == 5
    assert single_document(json.dumps(row("old")).encode()) == row("old")
    for raw in (b"{}\n{}", b"", b"invalid"):
        with pytest.raises(VersionConflict):
            single_document(raw)
    with pytest.raises(ValueError):
        Replacement(**{**REQ.model_dump(), "new_id": "old"})
    for uri in ("gs://lcs_rag_source/file.jsonl", ROOT + "../file.jsonl", ROOT + "*.jsonl"):
        with pytest.raises(ValueError):
            Replacement(**{**REQ.model_dump(), "new_manifest": uri})


def test_no_cross_store_documents_or_citations():
    for key in ("content", "structData"):
        data = row("old")
        field = "uri" if key == "content" else "url"
        data[key][field] = data[key][field].replace("01_Product_base", "02_Product_Knowledge")
        with pytest.raises(VersionConflict):
            LIB.validate_document(data, "old")


def test_source_change_and_conflicting_ids_stop_before_delete(flow):
    svc, cloud, journal = flow
    cloud.generations[row("old")["content"]["uri"]] = "2"
    with pytest.raises(VersionConflict):
        step(flow)
    cloud.generations.clear()
    cloud.docs["new"] = row("new")
    with pytest.raises(VersionConflict):
        svc.preview(REQ)
    assert cloud.deleted == []


@pytest.mark.parametrize("change", [{"service":"oura-navi-test"},{"readerCompatible": False},
    {"planDigest":"other"},{"validUntil":datetime(2020, 1, 1, tzinfo=timezone.utc)}])
def test_production_reader_must_recognize_this_exact_plan(flow, change):
    _, cloud, journal = flow
    journal.evidence.update(change)
    with pytest.raises(VersionConflict):
        step(flow)
    assert list(cloud.docs) == ["old"] and cloud.submitted == []


def test_normal_replacement_waits_for_index_and_real_citation(flow):
    _, cloud, journal = flow
    assert step(flow) == "deleting"
    assert step(flow) == "deleted"
    assert step(flow) == "importing"
    cloud.result = "waiting"
    assert step(flow) == "importing"
    cloud.result = "done"
    assert step(flow) == "verify_new"
    cloud.search = False
    assert step(flow) == "verify_new"
    cloud.search = True
    assert step(flow) == "await_citation"
    with pytest.raises(VersionConflict):
        step(flow)
    cite(journal, "new")
    cloud.stale.add("old")
    with pytest.raises(VersionConflict):
        step(flow)
    cloud.stale.clear()
    assert step(flow) == "completed"
    assert step(flow) == "completed"
    assert cloud.deleted == ["old"] and cloud.submitted == ["new"]


def test_failed_import_can_restore_without_deleting_other_materials(flow):
    _, cloud, journal = flow
    for _ in range(3):
        step(flow)
    cloud.result = "failed"
    assert step(flow) == "import_failed"
    assert step(flow, "restore") == "restore_start"
    assert step(flow) == "restoring"
    cloud.result = "done"
    assert step(flow) == "verify_old"
    assert step(flow) == "remove_new"
    cloud.docs["new"] = dict(row("new"), structData={})
    with pytest.raises(VersionConflict):
        step(flow)
    cloud.docs["new"] = row("new")
    assert step(flow) == "await_old_citation"
    cite(journal, "old")
    assert step(flow) == "restored"
    assert set(cloud.docs) == {"old"}


def test_admin_routes_use_reviewed_inputs_and_same_plan(flow):
    svc, cloud, _ = flow
    with TestClient(app) as client:
        assert client.get("/api/admin/rag-versions").status_code != 200
        app.dependency_overrides[require_admin] = lambda: AdminIdentity("qa", "mock", True)
        class LocalCommands:
            def enqueue(self, kind, body, actor, key):
                return execute(svc, kind, body, actor)
        app.dependency_overrides[service] = LocalCommands
        try:
            client.headers["X-Command-Key"] = "valid-qa-command-key"
            assert len(client.get("/api/admin/rag-versions").json()) == 9
            result = client.post("/api/admin/rag-versions/preview", json=REQ.model_dump()).json()
            assert result["stage"] == "prepared"
            res = client.post("/api/admin/rag-versions/register", json={"request":REQ.model_dump(), "digest":"a" * 64})
            assert res.status_code == 409
            assert client.get("/dashboard/materials").status_code == 200
            assert cloud.deleted == []
        finally:
            app.dependency_overrides.pop(require_admin)
            app.dependency_overrides.pop(service)

def test_redelivery_cannot_advance_two_steps(flow):
    svc, cloud, journal = flow
    assert step(flow) == "deleting"
    svc.advance(LIB.id, journal.job["id"], journal.job["runId"], "qa", "next", "prepared")
    assert cloud.deleted == []


def test_brackets_in_original_object_name_are_literal():
    data = row("old")
    data["content"]["uri"] = data["content"]["uri"].replace("old.pdf", "研修資料[2025].pdf")
    data["structData"]["url"] = data["structData"]["url"].replace("old.pdf", "研修資料%5B2025%5D.pdf")
    assert LIB.validate_document(data, "old") == data


def test_vertex_import_and_delete_are_scoped_to_one_store_and_document():
    from app.repositories.rag_versions import VertexLibrary
    gateway = VertexLibrary(LIB)
    calls = []

    def api(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {"name": "projects/p/operations/1"}

    gateway._api = api
    gateway.delete("old")
    gateway.submit(row("new"))
    branch = LIB.resource + "/branches/default_branch/documents"
    assert calls == [
        ("DELETE", branch + "/old", {}),
        ("POST", branch + ":import", {"json": {"inlineSource": {"documents": [row("new")]},
                                              "reconciliationMode": "INCREMENTAL"}}),
    ]


def test_recovery_copy_does_not_overwrite_an_unrelated_object():
    from app.repositories.rag_versions import VertexLibrary
    gateway = VertexLibrary(LIB)
    gateway.existing_asset = lambda _: {"generation": "3", "size": "2", "crc32c": "different"}
    with pytest.raises(VersionConflict):
        gateway.keep_copy(ROOT + "v25", {"generation": "1", "size": "2", "crc32c": "original"}, ROOT + "backup")
    assert "http" not in gateway.__dict__
