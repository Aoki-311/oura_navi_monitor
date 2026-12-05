from collections import Counter
from contextlib import nullcontext
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from requests import Timeout

from app.domain.rag_versions import LIBRARIES
from app.repositories.material_catalog import CATALOG, MaterialCatalog
from app.routers.materials import material_catalog, router
from app.security.auth import require_admin
from app.settings import get_settings


LIB = CATALOG["misw-product-base_1795660923957"]
ROOT = LIB.folder


def item(name):
    return {"name": f"{ROOT}/{name}", "generation": "980123", "size": "2048"}


def doc(name, document_id):
    uri = f"gs://{LIB.bucket}/{ROOT}/{name}"
    return {"id": document_id, "name": f"{LIB.resource}/branches/0/documents/{document_id}",
            "content": {"uri": uri}}


class Pages(MaterialCatalog):
    def __init__(self, objects=None, documents=None):
        self.now = 0
        super().__init__(sessions=nullcontext, clock=lambda: self.now)
        self.objects = objects or {"": {}}
        self.documents = documents or {"": {}}
        self.reads = Counter()

    def _objects(self, http, library, prefix, token, *, directory=False):
        self.reads[("gcs", token)] += 1
        return self.objects[token]

    def _documents(self, http, library, token):
        self.reads[("index", token)] += 1
        value = self.documents[token]
        if isinstance(value, Exception):
            raise value
        return value

    def _receipt_rows(self, lib, rows, tags, *, targeted=False):
        return {r["path"]: [] for r in rows}

    def _searchable(self, lib, row, title):
        return True

    def _parse_failures(self, lib, rows):
        return {}


def test_root_registry_can_browse_nine_libraries_without_enlarging_write_registry():
    assert len(LIBRARIES) == 4 and {CATALOG[key].bu for key in LIBRARIES} == {"lcs"}
    assert [lib.folder[:2] for lib in CATALOG.values() if lib.bu == "misw"] == ["01", "02", "03", "04", "05"]


def test_folder_page_stays_one_level_in_its_own_business_prefix():
    service = Pages({"page2": {"prefixes": [ROOT+"/guide/", ROOT+"/guide/deep/", ROOT+"/.staging/",
                                           ROOT+"spoof/evil/", "other/"],
                               "items": [item("guide/deep.pdf"), item("report.pdf"), item("register.jsonl"),
                                         item("Thumbs.db"), item("._report.pdf")],
                               "nextPageToken": "more"}})
    page = service.folders(LIB, ROOT, "page2")
    assert page["folders"] == [{"name": "guide", "path": ROOT+"/guide"}]
    assert [r["name"] for r in page["files"]] == ["report.pdf"]
    assert page["files"][0]["size"] == 2048 and page["nextPageToken"] == "more"


@pytest.mark.parametrize("prefix", ["other", ROOT + "//", ROOT + "/../bad", ROOT + "/.oura-staging", ROOT + "/a\\b"])
def test_reject_invalid_prefix_before_io(prefix):
    svc = Pages()
    with pytest.raises(ValueError):
        svc.folders(LIB, prefix, "")
    assert not svc.reads


def test_join_by_exact_uri_across_pages_and_cache_without_merging_same_names():
    cloud = Pages({"": {"items": [item("a/sheet.pdf"), item("b/sheet.pdf")], "nextPageToken": "next"},
                   "next": {"items": [item("c/sheet.pdf")]}},
                  {"": {"documents": [doc("a/sheet.pdf", "one"),doc("c/sheet.pdf","two")], "nextPageToken": "two"},
                   "two": {"documents": [doc("c/sheet.pdf", "three"),doc("d/sheet.pdf","four")]}})
    reply = cloud.lookup(LIB, "SHEET")
    assert reply["complete"] and not reply["truncated"]
    assert [(r["sourceStatus"],r["indexStatus"],r["selectable"],r["docIds"]) for r in reply["matches"]] == [
        ("present","present",True,["one"]), ("present","absent",False,[]),
        ("present","present",False,["three","two"]), ("absent","present",False,["four"])]
    assert len(cloud.lookup(LIB, ROOT+"/a/sheet.pdf")["matches"]) == 1
    assert set(cloud.reads.values()) == {1}
    cloud.now = 31
    assert cloud.lookup(LIB, "nobody")["matches"] == []
    assert set(cloud.reads.values()) == {2}


@pytest.mark.parametrize("next_page", [Timeout(), {"nextPageToken": "repeat"}])
def test_partial_index_never_marks_unobserved_as_absent(next_page):
    cloud = Pages({"": {"items": [item("x.pdf")]}}, {"": {"nextPageToken": "repeat"}, "repeat": next_page})
    reply = cloud.lookup(LIB, "x.pdf")
    assert not reply["complete"] and not reply["matches"][0]["selectable"]
    assert reply["matches"][0]["indexStatus"] == "unknown"


def test_unlinked_or_untrusted_reference_does_not_poison_healthy_pairs():
    malformed = doc("bad.pdf", "wrong")
    malformed["name"] = malformed["name"].replace(LIB.id, "other-store")
    cloud = Pages({"": {"items": [item("bad.pdf"), item("ok.pdf"), item("unsure.pdf")]}},
                  {"": {"documents": [doc("ok.pdf","trusted"), malformed, {"id":"unlinked"}]}})
    assert cloud.lookup(LIB, "bad.pdf")["matches"][0]["indexStatus"] == "unknown"
    assert cloud.lookup(LIB, "unsure.pdf")["matches"][0]["indexStatus"] == "unknown"
    assert not cloud.lookup(LIB, "nothing.pdf")["complete"]
    assert cloud.lookup(LIB, "ok.pdf")["matches"][0]["selectable"]


def test_same_filename_with_one_unverified_identity_keeps_the_other_selectable():
    paths = ["good/shared.pdf", "uncertain/shared.pdf"]
    untrusted = doc(paths[1], "old")
    untrusted["name"] = untrusted["name"].replace(LIB.id, "foreign-store")
    catalog = Pages({"": {"items": [item(name) for name in paths]}},
                    {"": {"documents": [doc(paths[0], "verified"), untrusted]}})

    reply = catalog.lookup(LIB, "shared.pdf")
    assert reply["complete"] and not reply["truncated"]
    good, uncertain = reply["matches"]
    assert good["path"] == ROOT + "/" + paths[0]
    assert good["selectable"] and good["docIds"] == ["verified"]
    assert uncertain["path"] == ROOT + "/" + paths[1]
    assert not uncertain["selectable"] and uncertain["indexStatus"] == "unknown"


def test_truncated_results_are_reported():
    service = Pages({"": {"items": [item(f"{i}.pdf") for i in range(111)]}})
    reply = service.lookup(LIB, ".pdf")
    assert reply["complete"] and reply["truncated"] and len(reply["matches"]) == 100


def test_routes_require_admin_deny_cross_bu_and_are_read_only():
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[material_catalog] = Pages
    client = TestClient(app)
    url = f"/api/admin/materials/{LIB.id}/lookup"
    assert client.get(url, params={"bu":"misw","q":"x"}).status_code != 200
    app.dependency_overrides[require_admin] = lambda: "admin"
    app.dependency_overrides[material_catalog] = lambda: Pages()
    assert client.get(url, params={"bu":"lcs","q":"x"}).status_code == 404
    assert client.get(url, params={"q":"x"}).status_code == 422
    assert client.get(url, params={"bu":"misw","q":"x"}).json() == {"complete":True,"matches":[],"truncated":False}
    assert client.post(url, params={"bu":"misw","q":"x"}).status_code == 405



def test_modified_between_pages_only_disables_conflicting_candidates():
    changed = item("changed.pdf")
    cloud = Pages({"": {"items": [changed, item("a.pdf"), item("b.pdf")], "nextPageToken":"more"},
                   "more": {"items":[dict(changed, generation="new")]}},
                  {"": {"documents":[doc("a.pdf","one"),doc("b.pdf","one"),doc("changed.pdf","stable")]}})
    rows = {r["name"]:r for r in cloud.lookup(LIB, ".pdf")["matches"]}
    assert rows["changed.pdf"]["sourceStatus"] == "unknown"
    assert rows["a.pdf"]["indexStatus"] == rows["b.pdf"]["indexStatus"] == "unknown"
    assert not any(r["selectable"] for r in rows.values())


def test_long_paging_stops_without_treating_the_missing_tail_as_absent():
    class SlowPages(Pages):
        def _documents(self, *args):
            self.now += 11
            return super()._documents(*args)
    svc = SlowPages({"": {"items":[item("unread.pdf")]}}, {"": {"nextPageToken":"later"}})
    reply = svc.lookup(LIB, "unread")
    assert not reply["complete"] and reply["matches"][0]["indexStatus"] == "unknown"
    assert not svc.reads["index","later"]

def test_mutation_lookup_returns_new_identity_or_absence_immediately_after_completion():
    source = item("same.pdf")
    catalog = Pages({"": {"items": [source]}}, {"": {"documents": [doc("same.pdf", "old-id")]}})
    assert catalog.lookup(LIB, "same.pdf")["matches"][0]["docIds"] == ["old-id"]
    source["generation"] = "980124"
    catalog.documents[""]["documents"] = [doc("same.pdf", "new-id")]
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[material_catalog] = lambda: catalog
    app.dependency_overrides[require_admin] = lambda: "admin"
    app.dependency_overrides[get_settings] = lambda: SimpleNamespace(material_mutations_enabled=True)
    client = TestClient(app)
    url = f"/api/admin/materials/{LIB.id}/lookup"
    result = client.get(url, params={"bu": "misw", "q": "same.pdf"}).json()["matches"]
    assert result[0]["docIds"] == ["new-id"] and result[0]["generation"] == "980124"
    catalog.objects[""]["items"] = []
    catalog.documents[""]["documents"] = []
    assert client.get(url, params={"bu": "misw", "q": "same.pdf"}).json()["matches"] == []
    assert catalog.reads["index", ""] == 3


def test_lists_both_actual_sharepoint_links_while_preserving_exact_content_uri():
    from app.domain.material_paths import MISW_SHAREPOINT_PATH, comparison_path
    from urllib.parse import quote
    d = doc("原本/カ\u3099イト.txt", "archived")
    key = ROOT+"/引用/ガイト.TXT"
    sp = "https://365terumo.sharepoint.com"+quote(MISW_SHAREPOINT_PATH+key)
    d["structData"] = {"url":sp+"?web=1","source_url":sp}
    refs, complete, _ = Pages(documents={"":{"documents":[d]}})._scan(LIB,index=True)
    assert complete and refs == {ROOT+"/原本/カ\u3099イト.txt":{"archived"}}
    assert refs.citations == {comparison_path(key):{(ROOT+"/原本/カ\u3099イト.txt","archived")}}
