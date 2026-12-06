from contextlib import nullcontext
from copy import deepcopy
from uuid import uuid4

import pytest
from requests import Timeout

from app.repositories.material_catalog import MaterialCatalog
from app.repositories.material_storage import MaterialStorage
from app.services.material_manifests import build_registration_row
from app.services.material_registrations import MaterialRegistrations
from test_material_catalog import LIB, ROOT, doc
from test_material_existing_registration_work import OriginalsCloud, run, terminal
from test_material_original_inventory import page, rows


def test_same_name_replacement_accepts_only_reviewed_ids_during_the_transition(monkeypatch):
    from app.services.material_mutations import MaterialMutations

    catalog = MaterialCatalog(nullcontext)
    entry = {"stage": "verifying_new"}
    fact = {"active": True, "status": "verifying", "approved_row": {"id": "new"},
            "previous_id": "old", "replacement_entry": entry}
    row = {"path": ROOT + "/proof.pdf", "generation": "2", "docIds": ["old", "new"]}
    monkeypatch.setattr(MaterialMutations, "project_parse_failure", staticmethod(lambda cloud, entry: "PDF の暗号化をご確認ください。"))
    pending = catalog._receipt_state(LIB, row, [fact])
    assert pending["registrationStatus"] == "failed" and pending["reasonCode"] == "parse_failure"
    assert pending["documentId"] == "new"
    restoring = {**fact, "replacement_entry": {"stage": "awaiting_restore"}}
    result = catalog._receipt_state(LIB, row, [restoring])
    assert (result["registrationStatus"], result["reasonCode"]) == ("waiting", "awaiting_restore")
    indexed_failure = {**row, "registrationStatus": "failed", "reasonCode": "parse_failure"}
    owned = {row["path"]: {"monitor-owner": "owner"}}
    catalog._apply_search_state(LIB, None, [indexed_failure], owned, facts={row["path"]: [fact]})
    assert indexed_failure["reasonCode"] == "parse_failure"
    catalog._apply_search_state(LIB, None, [indexed_failure], owned, facts={row["path"]: [restoring]})
    assert indexed_failure["reasonCode"] == "awaiting_restore"
    assert catalog._receipt_state(LIB, {**row, "docIds": ["old", "unrelated"]}, [fact])["reasonCode"] == "identity_conflict"
    # A completed replacement must never explain away a surviving or reintroduced old ID.
    assert catalog._receipt_state(LIB, row, [{**fact, "status": "verified", "active": False}])["reasonCode"] == "identity_conflict"


def test_directory_can_verify_restored_original_alongside_its_registration(monkeypatch):
    from app.repositories.material_mutations import MutationCloud

    catalog = MaterialCatalog(nullcontext)
    old = {"docId": "old", "path": ROOT + "/original.pdf", "generation": "4"}
    restored = {"restoration": ({"newRow": {"id": "earlier-candidate"}}, old), "restoration_entry": {"stage": "restored"}}
    registered = {"status": "verified", "approved_row": {"id": "old"}}
    row = {"path": ROOT + "/original.pdf", "generation": "4", "docIds": ["old"]}
    monkeypatch.setattr(MutationCloud, "restoration_observation", lambda *_: "verified")
    assert catalog._receipt_state(LIB, row, [registered, restored])["registrationStatus"] == "registered"
    foreign = {**registered, "approved_row": {"id": "foreign"}}
    assert catalog._receipt_state(LIB, row, [foreign, restored])["reasonCode"] == "identity_conflict"
    removing = {"restoration": ({"newRow": {"id": "new"}}, old), "restoration_stage": "removing_candidate", "active": True}
    transitional = {**row, "docIds": ["old", "new"]}
    assert catalog._receipt_state(LIB, transitional, [registered, removing])["reasonCode"] == "removing_candidate"
    assert catalog._receipt_state(LIB, transitional, [registered, restored])["reasonCode"] == "identity_conflict"
    monkeypatch.setattr(MutationCloud, "restoration_observation", lambda *_: "awaiting_restore")
    result = catalog._receipt_state(LIB, row, [registered, restored])
    assert (result["registrationStatus"], result["reasonCode"]) == ("waiting", "awaiting_restore")
    monkeypatch.setattr(MutationCloud, "restoration_observation", lambda *_: "review")
    uncertain = catalog._receipt_state(LIB, row, [registered, restored])
    assert (uncertain["registrationStatus"], uncertain["docIds"]) == ("review", [])


def test_one_restored_candidate_cannot_attest_to_another_late_import(monkeypatch):
    from app.repositories.material_mutations import MutationCloud

    catalog = MaterialCatalog(nullcontext)
    row = {"path": ROOT + "/original.pdf", "generation": "4", "docIds": ["old", "late"]}
    def receipt(doc_id):
        return {"restoration": ({"newRow": {"id": doc_id}}, {"docId": "old", "path": row["path"], "generation": row["generation"]}),
                "restoration_entry": {"stage": "restored"}}
    safe, late = receipt("removed"), receipt("late")
    monkeypatch.setattr(MutationCloud, "restoration_observation", lambda self, f, *_:
                        "verified" if f["newRow"]["id"] == "removed" else "verifying_restoration")
    for history in ([safe, late], [late, safe]):
        result = catalog._receipt_state(LIB, row, history)
        assert (result["registrationStatus"], result["reasonCode"]) == ("waiting", "verifying_restoration")


def test_lost_ack_directory_distinguishes_manual_review_from_provider_still_running():
    catalog = MaterialCatalog(nullcontext)
    fact = {"active": True, "status": "failed", "approved_row": {"id": "expected"},
            "reason": "管理者による確認が必要です。", "recovery_note": "この受付で状況を確認してください。"}
    row = {"path": ROOT + "/manual.pdf", "generation": "41", "docIds": ["expected"]}
    manual = {**fact, "reason_code": "manual_confirmation_required"}
    result = catalog._receipt_state(LIB, row, [manual])
    assert (result["registrationStatus"], result["reasonCode"], result["documentId"]) == (
        "review", "manual_confirmation_required", "expected")
    assert catalog._receipt_state(LIB, row, [fact])["registrationStatus"] == "waiting"
    assert catalog._receipt_state(LIB, {**row, "docIds": ["unrelated"]}, [manual])["reasonCode"] == "identity_conflict"


def test_externally_changed_original_is_never_certified_as_the_approved_new_document(monkeypatch):
    from app.repositories.material_mutations import MutationCloud

    catalog = MaterialCatalog(nullcontext)
    row = {"path": ROOT + "/changed.pdf", "generation": "99", "docIds": ["old", "new"]}
    pending = {"active": True, "changed_during_import": "awaiting_restore"}
    assert catalog._receipt_state(LIB, row, [pending]) == {
        "registrationStatus": "waiting", "reasonCode": "awaiting_restore", "retryable": True,
        "documentId": None, "docIds": [],
        "reason": "申請後に原本が更新されています。現在のファイルを保持したまま、元の受付で処理を確認しています。"}
    old = {"docId": "old", "path": ROOT + "/original.pdf", "generation": "4"}
    restored = {"restoration": ({"newRow": {"id": "new"}}, old), "restoration_entry": {"stage": "restored"},
                "preserved": True, "active": False}
    monkeypatch.setattr(MutationCloud, "restoration_observation", lambda self, f, old, kept, *args: "verified" if kept else "superseded")
    foreign = {**row, "docIds": ["old", "unrelated"]}
    assert catalog._receipt_state(LIB, foreign, [restored])["reasonCode"] == "identity_conflict"
    final = catalog._receipt_state(LIB, {**row, "docIds": ["old"]}, [restored])
    assert (final["registrationStatus"], final["reasonCode"], final["docIds"]) == ("review", "preserved_external_version", ["old"])


@pytest.mark.parametrize("field", ["url", "content_sha256"])
def test_folder_checks_confirmed_manifest_beyond_the_document_id(field):
    src = {"targetPath": ROOT + "/proof.pdf", "status": "uploaded", "sha256": "b" * 64}
    approved = build_registration_row(LIB, src, src["targetPath"], source_generation="980123")
    indexed = {**doc("proof.pdf", approved["id"]), **deepcopy(approved)}
    catalog = page(["proof.pdf"], [indexed])
    assert rows(catalog)["proof.pdf"]["registrationStatus"] == "registered"
    indexed["structData"][field] = "c" * 64 if field == "content_sha256" else "https://example.invalid/other"
    assert rows(catalog)["proof.pdf"]["reasonCode"] == "identity_conflict"


def test_completed_request_checks_current_search_without_ever_reopening_import():
    cloud = OriginalsCloud(LIB)
    service = MaterialRegistrations(nullcontext, lambda *_: cloud)
    actor, batch = "test@example.invalid", str(uuid4())
    service.confirm_existing(LIB, actor, batch, [cloud.source("proof.pdf")])
    cloud.search_hits.add("proof.pdf")
    assert run(service, LIB, actor, batch, terminal)["state"] == "completed"
    cloud.search_hits.clear()
    held = service.get(LIB, actor, batch)
    assert held["state"] == "verifying" and held["observationOnly"]
    cloud.search_hits.add("proof.pdf")
    assert service.get(LIB, actor, batch)["state"] == "completed"
    document, = cloud.docs.values()
    document["structData"]["url"] = "https://example.invalid/other"
    bad = service.get(LIB, actor, batch)
    assert bad["files"][0]["reasonCode"] == "identity_conflict" and not bad["retryable"]
    assert len(cloud.ops) == 1


def test_targeted_directory_refresh_isolates_bad_objects_and_skips_whole_library(monkeypatch):
    catalog = MaterialCatalog(nullcontext)
    monkeypatch.setattr("app.repositories.material_lineage.folder_outputs", lambda *_: ())
    monkeypatch.setattr("app.repositories.material_catalog.deletion_locators", lambda *_: {})
    wanted = [{"path": ROOT + "/" + n + ".pdf", "generation": "1"} for n in ("pending", "removed", "error")]
    def metadata(self, path):
        if path == wanted[1]["path"]:
            return None
        if path == wanted[2]["path"]:
            raise Timeout()
        return {"generation": "2", "name": path, "size": "10"}
    monkeypatch.setattr(MaterialStorage, "metadata", metadata)
    catalog._receipt_rows = lambda lib, files, tags, **kwargs: {
        f["path"]: [{"active": True, "status": "queued", "approved_row": None}] for f in files}
    catalog._snapshot = lambda *a, **kw: pytest.fail("pending owned file re-scanned the library")
    result = catalog.original_statuses(LIB, ROOT, wanted)
    assert result["files"][0]["generation"] == "2" and result["files"][0]["registrationStatus"] == "waiting"
    assert result["missingPaths"] == [wanted[1]["path"]]
    assert result["unavailablePaths"] == [wanted[2]["path"]]


def test_completed_request_resumes_live_pagination_after_previous_hit_page_expires(monkeypatch):
    from app.domain.rag_versions import SearchObservationPending
    from app.services.material_registration_status import observe_approved

    item = {"targetPath": ROOT + "/relocated-result.pdf", "sha256": "d" * 64, "status":"uploaded"}
    row = build_registration_row(LIB, item, item["targetPath"], source_generation="887")
    cloud = OriginalsCloud(LIB)
    monkeypatch.setattr(cloud, "check_generation", lambda *_: None)
    monkeypatch.setattr(cloud, "current_document", lambda *_, **kw: True)
    visited = []
    def search(_row, *, cursor):
        visited.append(dict(cursor))
        if cursor.get("hitPage") == "expired":
            cursor.clear()
            raise SearchObservationPending(SearchObservationPending.INCOMPLETE)
        if not cursor:
            cursor["nextPage"] = "4"
            raise SearchObservationPending(SearchObservationPending.TIME_LIMIT)
        return cursor["nextPage"] == "4"
    monkeypatch.setattr(cloud.index, "searchable", search)
    results = [observe_approved(cloud, LIB, item["targetPath"], "887", row, {"hitPage":"expired"})
               for _ in range(3)]
    assert [r["registrationStatus"] for r in results] == ["waiting", "waiting", "registered"]
    assert visited == [{"hitPage":"expired"}, {}, {"nextPage":"4"}]


def test_completed_request_and_directory_reject_another_document_claiming_the_same_original():
    from types import SimpleNamespace
    from test_material_registrations import directory_inventory

    cloud = OriginalsCloud(LIB)
    def inventory(lib):
        return directory_inventory(lib, {p:s["generation"] for p,s in cloud.sources.items()}, cloud.docs.values())
    service = MaterialRegistrations(nullcontext, lambda *_: cloud, catalog=SimpleNamespace(observation_inventory=inventory))
    actor, batch = "test@example.invalid", str(uuid4())
    source = cloud.source("duplicate-original.pdf")
    service.confirm_existing(LIB, actor, batch, [source])
    cloud.search_hits.add("duplicate-original.pdf")
    assert run(service, LIB, actor, batch, terminal)["state"] == "completed"
    document, = cloud.docs.values()
    conflicting = deepcopy(document)
    conflicting["id"] = "another-document"
    conflicting["name"] = f"{LIB.resource}/branches/0/documents/another-document"
    cloud.docs["another-document"] = conflicting
    view = service.get(LIB, actor, batch)
    assert view["observationOnly"] and view["files"][0]["reasonCode"] == "identity_conflict"
    assert "複数" in view["files"][0]["error"]
    assert inventory(LIB).classify(inventory(LIB).sources[source["path"]])["registrationStatus"] == "review"
    assert len(cloud.ops) == 1


@pytest.mark.parametrize("new_name", [None, "次の資料.pdf"], ids=["same-name", "renamed"])
def test_retired_id_reappearance_and_search_uncertainty_project_into_the_folder(monkeypatch, new_name):
    from types import SimpleNamespace

    from app.domain.rag_versions import SearchObservationPending
    from app.repositories.material_mutations import MutationCloud
    from test_material_mutation_cloud import LIB as library, make

    cloud, old, upload, base, batch, file_id = make(new_name=new_name)
    frozen = cloud.freeze(old, upload, base, batch, file_id)
    cloud.promote(frozen)
    manifest = frozen["newRow"]
    old_document = cloud.index.docs.pop(old["docId"])
    cloud.index.hits.remove(old["docId"])
    if new_name:
        del cloud.storage.blobs[old["path"]]
    path = frozen["staged"]["targetPath"]
    generation = cloud.storage.metadata(path)["generation"]
    new_id = manifest["id"]
    cloud.index.docs[new_id] = {**manifest, "name": library.resource + "/branches/0/documents/" + new_id}
    cloud.index.hits.add(new_id)
    entry = {"stage": "completed", "old": old, "frozen": frozen, "installedGeneration": generation}
    facts = [{"status": "verified", "active": False, "replacement_entry": entry,
              "approved_row": manifest, "previous_id": old["docId"]}]
    row = {"path": path, "generation": generation, "docIds": [new_id]}
    inventory = SimpleNamespace(index={}, complete=True, sources={})
    catalog = MaterialCatalog(nullcontext)
    monkeypatch.setattr("app.repositories.material_mutations.MutationCloud", lambda *_: cloud)

    def check(status, reason=None):
        direct = MutationCloud.completed_observation(cloud, entry, lambda: inventory)
        folder = catalog._receipt_state(library, row, facts, inventory=inventory)
        for view in (direct, folder):
            assert (view["registrationStatus"], view.get("reasonCode")) == (status, reason)
            if reason == "retired_document_visible":
                assert view["previousDocumentId"] == old["docId"]

    check("registered")
    cloud.index.hits.add(old["docId"])
    check("review", "retired_document_visible")
    cloud.index.hits.remove(old["docId"])
    cloud.index.docs[old["docId"]] = old_document
    if not new_name:
        row["docIds"].append(old["docId"])
    check("review", "retired_document_visible")
    del cloud.index.docs[old["docId"]]
    row["docIds"] = [new_id]
    inventory.index[old["path"]] = {old["docId"]}
    check("waiting", "checking_retired_document")
    inventory.index.clear()
    real_search = cloud.index.searchable

    def incomplete(query, *, cursor):
        if query["id"] == old["docId"]:
            raise SearchObservationPending("次の検索ページを確認しています。")
        return real_search(query, cursor=cursor)

    with monkeypatch.context() as mp:
        mp.setattr(cloud.index, "searchable", incomplete)
        check("waiting", "checking_retired_document")
    check("registered")
    cloud.index.hits.remove(new_id)
    check("waiting")


@pytest.mark.parametrize("new_name", [None, "次の版.pdf"], ids=["same-name", "renamed"])
def test_rollback_directory_and_receipt_require_both_current_search_results(monkeypatch, new_name):
    from app.services.material_mutations import MaterialMutations
    from test_material_mutation_cloud import LIB as library, make

    cloud, old, upload, base, batch, file_id = make(new_name=new_name)
    frozen = cloud.freeze(old, upload, base, batch, file_id)
    cloud.promote(frozen)
    manifest = frozen["newRow"]
    candidate = {**manifest, "name": library.resource + "/branches/0/documents/" + manifest["id"]}
    cloud.index.docs[manifest["id"]] = candidate
    cloud.index.hits.add(manifest["id"])
    restored, preserved = cloud.restore_source(frozen)
    assert not preserved
    if new_name:
        del cloud.storage.blobs[upload["targetPath"]]
    del cloud.index.docs[manifest["id"]]
    entry = {"fileId": file_id, "stage": "restored", "uploaded": upload, "frozen": frozen,
             "restoredOld": restored, "importTerminal": True, "keptCurrentOriginal": False}
    row = {"path": old["path"], "generation": restored["generation"], "docIds": [old["docId"]]}
    fact = {"restoration": (frozen, restored), "restoration_entry": entry}
    monkeypatch.setattr("app.repositories.material_mutations.MutationCloud", lambda *_: cloud)
    catalog = MaterialCatalog(nullcontext)

    def check(receipt_status, folder_status):
        assert MaterialMutations.restored_status(cloud, library, entry) == receipt_status
        result = catalog._receipt_state(library, row, [fact])
        assert result["registrationStatus"] == folder_status
        assert (result.get("reasonCode") == "restoration_verified") == (receipt_status == "verified")

    check("verifying_restoration", "waiting")  # Candidate GET disappeared before its search hit.
    cloud.index.hits.remove(manifest["id"])
    cloud.index.hits.remove(old["docId"])
    check("verifying_restoration", "waiting")  # Absence of both is not a completed restoration.
    cloud.index.hits.add(old["docId"])
    check("verified", "registered")
    search = cloud.index.searchable

    def reappear_during_search(query, *, cursor):
        if query["id"] == old["docId"]:
            cloud.index.docs[manifest["id"]] = candidate
        return search(query, cursor=cursor)

    with monkeypatch.context() as patch:
        patch.setattr(cloud.index, "searchable", reappear_during_search)
        check("verifying_restoration", "waiting")
    assert cloud.index.docs.pop(manifest["id"]) == candidate

    class References(dict):
        parents_with_children = {manifest["id"]}

    with monkeypatch.context() as patch:
        refs = References(cloud.references())
        patch.setattr(cloud, "references", lambda: refs)
        check("review", "review")
    check("verified", "registered")

    cloud.storage.seed(restored["path"], b"later independent original")
    cloud.index.hits.add(manifest["id"])
    check("review", "review")
    cloud.index.hits.remove(manifest["id"])
    check("review", "review")  # An external write has no committed successor receipt.


@pytest.mark.parametrize("renamed", [False, True], ids=["same-path", "separate-paths"])
def test_restoration_progress_refresh_reports_live_ids_for_each_path(monkeypatch, renamed):
    from test_material_mutation_cloud import LIB as library, make

    cloud, old, upload, base, batch, file_id = make(new_name="新版.pdf" if renamed else None)
    frozen = cloud.freeze(old, upload, base, batch, file_id)
    new = frozen["newRow"]
    cloud.index.docs[new["id"]] = {**new, "name": library.resource + "/branches/0/documents/" + new["id"]}
    entry = {"old": old, "stage": "removing_candidate", "frozen": frozen}
    facts = [{"restore_progress": entry, "active": True}]
    monkeypatch.setattr("app.repositories.material_mutations.MutationCloud", lambda *_: cloud)
    catalog = MaterialCatalog(nullcontext)

    def verify(path, ids, expected):
        row = {"path": path, "generation": "5"}
        refresh = catalog._receipt_state(library, row, facts)
        listing = catalog._receipt_state(library, {**row, "docIds": ["stale-id"]}, facts)
        assert listing == refresh
        assert (refresh["docIds"], refresh["registrationStatus"]) == (ids, expected)
        assert (refresh["restoreOldDocumentId"], refresh["restoreNewDocumentId"]) == (old["docId"], new["id"])
        assert refresh["reason"] == entry.get("error", "")

    if renamed:
        verify(old["path"], [old["docId"]], "waiting")
        verify(upload["targetPath"], [new["id"]], "waiting")
    else:
        verify(old["path"], [old["docId"], new["id"]], "waiting")
    del cloud.index.docs[new["id"]]
    entry["error"] = "新版を参照している資料があります。"
    verify(upload["targetPath"], [] if renamed else [old["docId"]], "review")
