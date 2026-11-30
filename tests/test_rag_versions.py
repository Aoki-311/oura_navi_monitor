from copy import deepcopy
import json

from fastapi.testclient import TestClient
import pytest

from app.domain.rag_versions import LIBRARIES, Replacement, VersionConflict, single_document
from app.main import app
from app.routers.rag_versions import service
from app.security.auth import AdminIdentity, require_admin
from app.services.rag_commands import execute
from app.services.rag_versions import VersionService

from app.domain.production_rag.registry import production_registry

LIB = LIBRARIES["lcs-product-base_1791122993584"]
ROOT = "gs://lcs_rag_source/"
LINK = "https://365terumo.sharepoint.com/sites/Teams-00482/Shared%20Documents/lcs-rag-data/"
REQ = Replacement(library=LIB.id, old_id="old", new_id="new",
                  old_manifest=ROOT + "manifests/old.jsonl", new_manifest=ROOT + "manifests/new.jsonl")


def row(doc_id):
    name = LIB.folder + "/" + doc_id + ".pdf"
    provenance = {"source_id": doc_id, "doc_id": doc_id, "uri": ROOT + name, "title": doc_id, "source_scope": LIB.scope}
    ownership = {"schema_version": "source_ownership_v1", "resolution_status": "unresolved",
                 "provenance": provenance, "registry_ref": production_registry().snapshot.model_dump(mode="json")}
    return {"id": doc_id, "content": {"uri": ROOT + name, "mimeType": "application/pdf"},
            "structData": {"url": LINK + name, "title": doc_id, "rag_alias": LIB.alias, "source_scope": LIB.scope,
                           "source_ownership": ownership}}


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

    def existing_asset(self, uri):
        return self.asset(uri)

    def keep_copy(self, source, version, target):
        assert self.asset(source) == version
        return self.asset(target)

    def verify_reader(self):
        return {"service": "lcs-rag-app", "revisions": ["production-test"]}

    def manifest(self, uri, doc_id, *, allow_legacy=False):
        data = LIB.validate_document(row(doc_id), doc_id, allow_legacy=allow_legacy)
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
        return self.result, {"category": "review"} if self.result in {"failed", "missing"} else None

    def imports_pending(self):
        return False

    def searchable(self, data):
        return self.search and (data["id"] in self.docs or data["id"] in self.stale)


class Journal:
    def __init__(self):
        self.job = None

    def create(self, job, _):
        self.job = job
        return job

    def advance(self, _, job_id, run_id, actor, step, origin_revision):
        assert run_id == self.job["runId"]
        assert self.job["id"] == job_id
        step(self.job, lambda: None)
        return self.job

    def current(self, _):
        return self.job


@pytest.fixture
def flow():
    cloud, journal = Cloud(), Journal()
    svc = VersionService(journal, lambda _: cloud)
    job = svc.preview(REQ)
    svc.register(REQ, job["id"], "operator")
    return svc, cloud, journal


def step(flow, action="next"):
    svc, _, journal = flow
    return svc.advance(LIB.id, journal.job["id"], journal.job["runId"], "admin", action, journal.job["stage"], journal.job.get("revision", 0))["stage"]


def test_four_production_libraries_and_single_row():
    assert [lib.bu for lib in LIBRARIES.values()].count("lcs") == 4
    assert [lib.bu for lib in LIBRARIES.values()].count("misw") == 0
    assert single_document(json.dumps(row("old")).encode()) == row("old")
    for raw in (b"{}\n{}", b"", b"invalid"):
        with pytest.raises(VersionConflict):
            single_document(raw)
    with pytest.raises(ValueError):
        Replacement(**{**REQ.model_dump(), "new_id": "old"})
    for uri in ("gs://misw_rag_source/file.jsonl", ROOT + "../file.jsonl", ROOT + "*.jsonl"):
        with pytest.raises(ValueError):
            Replacement(**{**REQ.model_dump(), "new_manifest": uri})


def test_no_cross_store_documents_or_citations():
    for key in ("content", "structData"):
        data = row("old")
        field = "uri" if key == "content" else "url"
        data[key][field] = data[key][field].replace("product_base", "product_knowledge")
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


@pytest.mark.parametrize("restriction", [{"aclInfo": {}}, {"parentDocumentId": "parent"}, {"schemaId": "custom"}])
def test_restrictions_added_after_selection_prevent_live_deletion(flow, restriction):
    _, cloud, journal = flow
    assert step(flow) == "deleting"
    cloud.docs["old"].update(restriction)
    with pytest.raises(VersionConflict):
        step(flow)
    assert not cloud.deleted and journal.job["stage"] == "deleting"
    assert journal.job["failureReason"]


def test_changed_live_reader_blocks_delete_but_not_recovery_after_delete(flow, monkeypatch):
    _, cloud, journal = flow
    verify = cloud.verify_reader
    assert step(flow) == "deleting"
    def unavailable():
        raise VersionConflict("reader changed")
    monkeypatch.setattr(cloud, "verify_reader", unavailable)
    with pytest.raises(VersionConflict, match="reader changed"):
        step(flow)
    assert list(cloud.docs) == ["old"] and cloud.deleted == []
    assert journal.job["newArchiveGeneration"]
    monkeypatch.setattr(cloud, "verify_reader", verify)
    assert step(flow) == "deleted"
    monkeypatch.setattr(cloud, "verify_reader", unavailable)
    # The staged manifests survive even when their GCS objects move.
    monkeypatch.setattr(cloud, "manifest", lambda *a, **kw: pytest.fail("reread manifest after delete"))
    assert step(flow) == "importing"
    cloud.result = "failed"
    assert step(flow) == "import_failed"
    cloud.result = "done"
    assert step(flow) == "importing"
    assert step(flow) == "verify_new"
    assert step(flow) == "completed"
    assert cloud.deleted == ["old"] and cloud.submitted == ["new", "new"]


def test_normal_replacement_waits_for_index_and_checks_stale_old_hits(flow):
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
    cloud.stale.add("old")
    assert step(flow) == "verify_new"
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
    assert step(flow) == "restored"
    assert set(cloud.docs) == {"old"}


def test_manifest_change_after_confirm_blocks_both_irreversible_steps(flow):
    _, cloud, journal = flow
    cloud.generations[REQ.new_manifest] = "2"
    with pytest.raises(VersionConflict):
        step(flow)
    cloud.generations.clear()
    assert step(flow) == "deleting"
    cloud.generations[REQ.old_manifest] = "2"
    with pytest.raises(VersionConflict):
        step(flow)
    assert journal.job["stage"] == "deleting" and not cloud.deleted


def test_ack_lost_after_delete_and_import_recovers_without_duplicate_operations(flow, monkeypatch):
    svc, cloud, journal = flow
    assert step(flow) == "deleting"
    real_delete = cloud.delete
    def delete_then_timeout(doc):
        real_delete(doc)
        raise TimeoutError("delete acknowledgement lost")
    monkeypatch.setattr(cloud, "delete", delete_then_timeout)
    with pytest.raises(TimeoutError):
        step(flow)
    monkeypatch.setattr(cloud, "verify_reader", lambda: pytest.fail("renewed side-effect approval"))
    assert step(flow) == "deleted"
    def import_then_timeout(data):
        cloud.docs[data["id"]] = deepcopy(data)
        cloud.submitted.append(data["id"])
        raise TimeoutError("import acknowledgement lost")
    monkeypatch.setattr(cloud, "submit", import_then_timeout)
    with pytest.raises(TimeoutError):
        step(flow)
    monkeypatch.setattr(cloud, "imports_pending", lambda: True)
    with pytest.raises(VersionConflict):
        step(flow)
    monkeypatch.setattr(cloud, "imports_pending", lambda: False)
    assert svc.register(REQ, journal.job["id"], "admin")["runId"] == journal.job["runId"]
    assert step(flow) == "verify_new"
    assert step(flow) == "completed"
    assert cloud.deleted == ["old"] and cloud.submitted == ["new"]


def test_failed_restore_or_index_retry_uses_only_the_exact_staged_ids(flow):
    svc, cloud, journal = flow
    for _ in range(3):
        step(flow)
    cloud.result = "failed"
    assert step(flow) == "import_failed"
    stale = journal.job["revision"]
    assert step(flow) == "importing"
    assert step(flow) == "import_failed"
    svc.advance(LIB.id, journal.job["id"], journal.job["runId"], "admin", "restore", "import_failed", stale)
    assert journal.job["stage"] == "import_failed"
    cloud.docs["new"] = dict(row("new"), structData={"title": "another document"})
    with pytest.raises(VersionConflict):
        step(flow)
    assert cloud.submitted == ["new", "new"] and cloud.deleted == ["old"]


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
            assert len(client.get("/api/admin/rag-versions").json()) == 4
            result = client.post("/api/admin/rag-versions/preview", json=REQ.model_dump()).json()
            assert result["stage"] == "prepared"
            res = client.post("/api/admin/rag-versions/register", json={"request":REQ.model_dump(), "digest":"a" * 64})
            assert res.status_code == 409
            stale_page = client.post(f"/api/admin/rag-versions/{LIB.id}", json={
                "runId": "b" * 32, "digest": "a" * 64, "action": "next", "stage": "deleting",
            })
            assert stale_page.status_code == 409 and "再読込" in stale_page.json()["detail"]
            assert client.get("/dashboard/materials").status_code == 200
            assert cloud.deleted == []
        finally:
            app.dependency_overrides.pop(require_admin)
            app.dependency_overrides.pop(service)

def test_redelivery_cannot_advance_two_steps(flow):
    svc, cloud, journal = flow
    assert step(flow) == "deleting"
    svc.advance(LIB.id, journal.job["id"], journal.job["runId"], "qa", "next", "prepared", 0)
    assert cloud.deleted == []


def test_brackets_in_original_object_name_are_literal():
    data = row("old")
    data["content"]["uri"] = data["content"]["uri"].replace("old.pdf", "研修資料[2025].pdf")
    data["structData"]["url"] = data["structData"]["url"].replace("old.pdf", "研修資料%5B2025%5D.pdf")
    data["structData"]["source_ownership"]["provenance"]["uri"] = data["content"]["uri"]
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


def test_retry_old_restore_after_failed_operation(flow):
    _, cloud, journal = flow
    assert step(flow) == "deleting"
    assert step(flow) == "deleted"
    assert step(flow, "restore") == "restore_start"
    assert step(flow) == "restoring"
    cloud.result = "failed"
    assert step(flow) == "restore_failed"
    assert step(flow) == "restoring"
    cloud.result = "done"
    assert step(flow) == "verify_old"
    assert step(flow) == "remove_new"
    assert step(flow) == "restored"
    assert cloud.submitted == ["old", "old"] and cloud.deleted == ["old"]


@pytest.mark.parametrize("missing_document", [True, False])
def test_restore_observation_survives_worker_restart_and_retry(flow, missing_document):
    from datetime import timedelta
    svc, cloud, journal = flow
    assert step(flow) == "deleting"
    assert step(flow) == "deleted"
    cloud.docs["new"] = row("new")
    assert step(flow, "restore") == "restore_start"
    assert step(flow) == "restoring"
    assert step(flow) == "verify_old"
    if missing_document:
        cloud.docs.pop("old")
    cloud.search = False
    assert step(flow) == "verify_old"
    assert journal.job["diagnostic"]["category"] == "waiting"
    journal.job["restoreObservation"]["startedAt"] -= timedelta(minutes=16)
    restarted = (VersionService(journal, svc.gateway), cloud, journal)
    assert step(restarted) == "restore_failed"
    assert journal.job["restoreObservation"]["checks"] == 2
    assert journal.job["diagnostic"]["category"] == "index_timeout"
    assert cloud.docs["new"] == row("new") and cloud.deleted == ["old"]
    assert step(restarted) == "restoring"
    cloud.search = True
    assert step(restarted) == "verify_old"
    assert step(restarted) == "remove_new"
    assert step(restarted) == "restored"
    assert cloud.submitted == ["old", "old"] and cloud.deleted == ["old", "new"]


def test_recover_missing_original_independently_of_visibility_window(flow, monkeypatch):
    _, cloud, journal = flow
    assert step(flow) == "deleting"
    assert step(flow) == "deleted"
    cloud.docs["new"] = row("new")
    assert step(flow, "restore") == "restore_start"
    assert step(flow) == "restoring"
    assert step(flow) == "verify_old"
    monkeypatch.setattr(cloud, "existing_asset", lambda uri: None)
    assert step(flow) == "restore_failed"
    assert cloud.deleted == ["old"] and journal.job["diagnostic"]["category"] == "source_missing"


@pytest.mark.parametrize(("status", "category"), [(400, "material"), (403, "permission"),
                                                   (429, "temporary"), (503, "temporary")])
def test_redacted_cloud_diagnostic_is_persisted(flow, status, category, monkeypatch):
    import requests
    from app.services.rag_versions import public
    _, cloud, journal = flow
    def cloud_error(_):
        response = requests.Response()
        response.status_code = status
        response.url = "https://example.invalid/private-material-name"
        response.raise_for_status()
    monkeypatch.setattr(cloud, "document", cloud_error)
    with pytest.raises(requests.HTTPError):
        step(flow)
    assert public(journal.job)["diagnostic"] == {"category": category, "httpStatus": status}


def test_confirmed_index_error_allows_same_frozen_manifest_retry(flow):
    _, cloud, journal = flow
    for _ in range(4):
        step(flow)
    assert journal.job["stage"] == "verify_new"
    cloud.docs["new"]["indexStatus"] = {"errorSamples": [{"message": "bad index"}]}
    assert step(flow) == "import_failed"
    # A stale Search hit does not make an explicit index error successful.
    assert cloud.search
    assert step(flow) == "importing"
    assert cloud.submitted == ["new", "new"] and cloud.deleted == ["old"]


def test_acknowledged_import_absent_operation_and_index_lag_avoid_duplicate_submit(flow):
    _, cloud, journal = flow
    for _ in range(3):
        step(flow)
    cloud.result = "missing"
    cloud.docs["new"] = row("new")
    cloud.search = False
    assert step(flow) == "import_failed"
    assert step(flow) == "verify_new"
    assert step(flow) == "verify_new"
    cloud.search = True
    assert step(flow) == "completed"
    assert cloud.submitted == ["new"]


def test_vertex_operation_scope_and_one_row_error_samples():
    from app.repositories.rag_versions import VertexLibrary
    gateway = VertexLibrary(LIB)
    base = LIB.resource + "/branches/0/operations/"
    calls = []
    def finished(method, path):
        calls.append(path)
        return {"done": True, "response": {"errorSamples": [{"code": 7}]}}
    gateway._api = finished
    for foreign in [base.replace("lcs-general", "another-project"), base.replace(LIB.id, "another-store"),
                    base.replace("lcs-general", "123456789"), base.replace("/0/", "/3/")]:
        with pytest.raises(VersionConflict):
            gateway.operation(foreign + "import-documents-123")
    assert not calls
    assert gateway.operation(base.replace("lcs-general", "944550244370") + "import-documents-123") == (
        "failed", {"category": "permission", "codes": [7], "sampleCount": 1})
    assert calls == [base + "import-documents-123"]
    gateway._api = lambda *_: {"done": True, "metadata": {"failureCount": "1"}, "response": {}}
    assert gateway.operation(base + "import-documents-123") == (
        "failed", {"category": "review", "codes": [], "failureCount": 1, "sampleCount": 0})


def test_chunk_search_matches_actual_document_and_checks_remaining_pages():
    from app.repositories.rag_versions import VertexLibrary
    gateway = VertexLibrary(LIB)
    owner = LIB.resource.replace("lcs-general", "944550244370") + "/branches/0/documents/"
    foreign = owner.replace("944550244370", "123456789") + "new/chunks/1"
    calls = []
    def search(method, path, *, json):
        calls.append((method, path, json.copy()))
        if "pageToken" not in json:
            return {"results": [{"chunk": {"name": foreign}}, {"chunk": {"name": owner + "unrelated/chunks/2"}}],
                    "nextPageToken": "more"}
        return {"results": [{"chunk": {"name": owner + "new/chunks/55", "documentMetadata": {"document": owner + "new"}}}]}
    gateway._api = search
    assert gateway.searchable(row("new"))
    assert not gateway.searchable(row("old"))
    assert len(calls) == 4
    assert all(method == "POST" and path == LIB.resource + "/servingConfigs/default_config:search"
               and body["contentSearchSpec"]["searchResultMode"] == "CHUNKS" for method, path, body in calls)


def test_repeated_search_token_is_not_treated_as_a_negative_result():
    from app.repositories.rag_versions import VertexLibrary
    gateway = VertexLibrary(LIB)
    gateway._api = lambda *args, **kwargs: {"results": [], "nextPageToken": "same"}
    with pytest.raises(VersionConflict):
        gateway.searchable(row("old"))


def test_index_get_reads_stored_data_representations_with_exact_document_identity():
    from app.repositories.rag_versions import VertexLibrary
    from app.services.rag_versions import matches
    gateway = VertexLibrary(LIB)
    manifest = row("new")
    record = {"name": LIB.resource + "/branches/0/documents/new", "content": manifest["content"],
              "schemaId": "default_schema", "derivedStructData": {"title": "derived"}, "indexStatus": {},
              "jsonData": json.dumps(manifest["structData"])}
    gateway._api = lambda *_: deepcopy(record)
    assert matches(gateway.document("new"), manifest)
    record["name"] = record["name"].replace(LIB.id, "another-store")
    with pytest.raises(VersionConflict):
        gateway.document("new")
    record["name"] = LIB.resource + "/branches/0/documents/new"
    record.pop("jsonData")
    assert not matches(gateway.document("new"), manifest)


def test_search_without_document_id_cannot_certify_old_absence():
    from app.repositories.rag_versions import VertexLibrary
    gateway = VertexLibrary(LIB)
    gateway._api = lambda *args, **kwargs: {"results": [{"chunk": {"content": "unidentified"}}]}
    with pytest.raises(VersionConflict):
        gateway.searchable(row("old"))

def test_revisionless_historical_command_cannot_restore_a_later_attempt(flow):
    svc, cloud, journal = flow
    journal.job.update(stage="import_failed", revision=6)
    body = {"action": "restore", "digest": journal.job["id"], "runId": journal.job["runId"],
            "library": LIB.id, "stage": "import_failed"}
    with pytest.raises(VersionConflict):
        execute(svc, "advance", body, "admin")
    assert journal.job["stage"] == "import_failed" and cloud.submitted == []


def reach_rollback_cleanup(flow):
    _, cloud, _ = flow
    assert step(flow) == "deleting"
    assert step(flow) == "deleted"
    cloud.docs["new"] = row("new")
    assert step(flow, "restore") == "restore_start"
    assert step(flow) == "restoring"
    assert step(flow) == "verify_old"
    assert step(flow) == "remove_new"


@pytest.mark.parametrize("change", ["source_generation", "index_error", "pending", "record_gone", "old_title_stale"])
def test_rollback_retains_new_if_confirmed_old_changes_before_cleanup(flow, change):
    _, cloud, journal = flow
    reach_rollback_cleanup(flow)
    if change == "source_generation":
        cloud.generations[row("old")["content"]["uri"]] = "replaced"
        assert step(flow) == "restore_failed"
    else:
        if change == "index_error":
            cloud.docs["old"]["indexStatus"] = {"errorSamples": [{"code": 7}]}
        elif change == "pending":
            cloud.docs["old"]["indexStatus"] = {"pendingMessage": "reindexing"}
        elif change == "record_gone":
            del cloud.docs["old"]
        else:
            cloud.search = False
        assert step(flow) in {"restore_failed", "remove_new"}
    assert journal.job["stage"] != "restored" and cloud.docs["new"] == row("new")
    assert cloud.deleted == ["old"]


def test_final_rollback_check_observes_old_index_failure_after_new_delete(flow, monkeypatch):
    _, cloud, journal = flow
    reach_rollback_cleanup(flow)
    delete = cloud.delete
    def delete_and_change(doc_id):
        delete(doc_id)
        cloud.docs["old"]["indexStatus"] = {"errorSamples": [{"code": 7}]}
    monkeypatch.setattr(cloud, "delete", delete_and_change)
    assert step(flow) == "restore_failed"
    assert cloud.deleted == ["old", "new"]
    assert journal.job["failedImport"] == "old"


@pytest.mark.parametrize("case", ["malformed_name", "contradictory_doc", "contradictory_chunk",
                                  "foreign_and_local", "wrong_kind", "non_string", "missing"])
def test_uncertain_search_identity_cannot_certify_old_absence(case):
    from app.repositories.rag_versions import VertexLibrary
    gateway = VertexLibrary(LIB)
    prefix = LIB.resource + "/branches/0/documents/"
    local = prefix + "old"
    foreign = local.replace(LIB.id, "other-store")
    items = {
        "malformed_name": {"document": {"id": "old", "name": "malformed"}},
        "contradictory_doc": {"document": {"id": "old", "name": prefix + "other"}},
        "contradictory_chunk": {"chunk": {"name": local + "/chunks/15", "documentMetadata": {"document": prefix + "other"}}},
        "foreign_and_local": {"chunk": {"name": foreign + "/chunks/15", "documentMetadata": {"document": local}}},
        "wrong_kind": {"chunk": {"name": local}},
        "non_string": {"chunk": {"name": 123}},
        "missing": None,
    }
    gateway._api = lambda *args, **kwargs: {"results": [items[case]]}
    with pytest.raises(VersionConflict):
        gateway.searchable(row("old"))
    assert gateway._hit({"document": {"id": "old", "name": foreign}}, "old") is False
    assert gateway._hit({"document": {"id": "old", "name": local}}, "old") is True
