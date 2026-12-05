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
