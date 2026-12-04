"""Realistic paged bucket and datastore responses for pre-existing object selection."""
import json

import pytest
from requests import Timeout

from app.domain.material_paths import MISW_SHAREPOINT_PATH
from app.domain.rag_versions import VersionConflict, SHAREPOINT_HOST
from app.repositories.material_catalog import CATALOG, InventoryUnavailable
from test_material_catalog import LIB, ROOT, Pages, doc, item


def tagged(name, ident, **meta):
    return {**doc(name, ident), "structData": {"source_generation": "980123", **meta}}


def page(names, documents):
    return Pages({"": {"items": [item(n) for n in names]}}, {"": {"documents": documents}})


def rows(catalog):
    return {row["name"]: row for row in catalog.originals(LIB, ROOT, "")["files"]}


def select(catalog, name, version="980123"):
    return catalog.select_originals(LIB, [{"path": ROOT + "/" + name, "generation": version}])


@pytest.mark.parametrize("encoded", [False, True])
def test_directory_and_direct_get_agree_on_metadata_and_document_parent(encoded):
    from app.domain.rag_versions import replacement_metadata_supported
    from app.repositories.material_registration import RegistrationIndex
    from app.domain.material_paths import MaterialPathConflict, check_path_owners, comparison_path

    files = ["a.pdf", "b.pdf", "other.pdf", "restricted.pdf", "schema.pdf", "link.pdf"]
    docs = [tagged(name, "d-" + str(i)) for i, name in enumerate(files[:-1])]
    docs[0]["parentDocumentId"] = docs[0]["id"]
    docs[1]["structData"]["url"] = "https://" + SHAREPOINT_HOST + MISW_SHAREPOINT_PATH + ROOT + "/link.pdf"
    docs[2]["parentDocumentId"] = "different"
    docs[3]["aclInfo"] = {}
    docs[4]["schemaId"] = "custom"
    if encoded:
        for d in docs:
            d["jsonData"] = json.dumps(d.pop("structData"))
    catalog = page(files, docs)
    result = rows(catalog)
    # Both the owner of the mismatched URL and the object it claims require review.
    assert [result[n]["registrationStatus"] for n in files] == ["registered"] + ["review"] * 5
    index = RegistrationIndex(LIB)
    for i, d in enumerate(docs):
        record = index._document_record(dict(d), d["id"])
        assert replacement_metadata_supported(record, allowed_self_parent=d["id"]) == (i < 2)
    assert "SharePoint" in result["link.pdf"]["reason"]
    with pytest.raises(VersionConflict, match="SharePoint"):
        select(catalog, "link.pdf")
    refs, _, _ = catalog._scan(LIB, index=True)
    with pytest.raises(MaterialPathConflict, match="SharePoint"):
        check_path_owners({comparison_path(ROOT + "/link.pdf")}, {}, refs, set(), set())


@pytest.mark.parametrize("bad", [{"jsonData": "{"}, {"jsonData": "{}", "structData": {}}, {"structData": []}])
def test_unreadable_wire_metadata_does_not_silently_become_eligible(bad):
    from app.repositories.material_registration import RegistrationIndex

    record = {**doc("bad.pdf", "opaque"), **bad}
    catalog = page(["bad.pdf", "new.pdf"], [record])
    assert all(row["registrationStatus"] == "review" for row in rows(catalog).values())
    with pytest.raises(VersionConflict):
        select(catalog, "new.pdf")
    with pytest.raises(VersionConflict):
        RegistrationIndex(LIB)._document_record(record, "opaque")


def test_unlinked_document_requires_the_same_review_during_upload_and_folder_selection():
    from app.domain.material_paths import MaterialPathConflict, check_new_source_reference
    from app.services.material_registrations import check_references

    svc = page(["new.pdf", "known.pdf"], [{"id": "orphan"}, tagged("known.pdf", "known")])
    refs, _, _ = svc._scan(LIB, index=True)
    target = ROOT + "/new.pdf"
    assert rows(svc)["new.pdf"]["registrationStatus"] == "review"
    assert rows(svc)["known.pdf"]["registrationStatus"] == "registered"
    with pytest.raises(MaterialPathConflict, match="保存先"):
        check_new_source_reference(refs, target)
    with pytest.raises(MaterialPathConflict, match="保存先"):
        check_references(LIB, {}, refs, {"targetPath": target}, {"id": "new", "structData": {}})
    check_new_source_reference(refs, ROOT + "/known.pdf")


def test_folder_rows_and_confirmation_use_immutable_source_generation_not_a_filename():
    catalog = page(["古い.pdf", "更新.pdf", "登録.pdf", "新規.pdf", "過去.pdf", "対象外.gif"], [
        doc("古い.pdf", "legacy"), tagged("更新.pdf", "previous", source_generation="980100"),
        tagged("登録.pdf", "current"), {**doc("過去.pdf", "old-sha"), "structData": {"content_sha256": "a"*64}},
    ])
    state = rows(catalog)
    assert {k: v["registrationStatus"] for k,v in state.items()} == {
        "古い.pdf":"review", "更新.pdf":"review", "登録.pdf":"registered", "新規.pdf":"eligible",
        "過去.pdf":"review", "対象外.gif":"review"}
    assert state["登録.pdf"]["documentId"] == "current"
    assert {name for name, row in state.items() if row.get("reasonCode") == "unknown_generation"} == {"古い.pdf", "過去.pdf"}
    with pytest.raises(VersionConflict, match="登録時の原本の版を確認できません"):
        select(catalog, "古い.pdf")
    assert all(row["reason"] for row in state.values() if row["registrationStatus"] == "review")
    assert tuple(select(catalog,"新規.pdf")) == (ROOT+"/新規.pdf",)
    with pytest.raises(VersionConflict, match="登録済み"):
        select(catalog,"登録.pdf")
    catalog.objects[""]["items"][3]["generation"] = "980124"
    with pytest.raises(VersionConflict, match="変更"):
        select(catalog,"新規.pdf")


def test_generation_same_but_wrong_scope_or_ambiguous_document_id_is_not_registered():
    names = ["scope.pdf", "scope2.pdf", "identity.pdf", "first.pdf", "second.pdf", "many.pdf"]
    catalog = page(names, [
        tagged(names[0], "foreign", space_id="lcs"), tagged(names[1], "other-store", source_scope="oops"),
        tagged(names[2], "conflict", source_ownership={"provenance":{"uri":"gs://foreign"}}),
        tagged(names[3], "twice"), tagged(names[4], "twice"),
        tagged(names[5], "multi1"), tagged(names[5], "multi2"),
    ])
    state = rows(catalog)
    assert all(row["registrationStatus"] == "review" for row in state.values())
    assert all("reasonCode" not in row for row in state.values())
    assert state["many.pdf"]["documentId"] is None and state["many.pdf"]["docIds"] == ["multi1","multi2"]


@pytest.mark.parametrize("version", [980123, "corrupt"])
def test_unreadable_version_field_requires_review(version):
    svc = page(["broken.pdf"], [tagged("broken.pdf", "known-id", source_generation=version)])
    row = rows(svc)["broken.pdf"]
    assert row["registrationStatus"] == "review" and "reasonCode" not in row
    assert "読み取れません" in row["reason"]


def test_a_repeated_id_with_a_different_store_reference_cannot_be_used():
    foreign = {**tagged("other.pdf","same"), "content":{"uri":"gs://elsewhere/other.pdf"}}
    state = rows(page(["our.pdf"], [tagged("our.pdf","same"), foreign]))
    assert state["our.pdf"]["registrationStatus"] == "review"


def test_folder_pages_ignore_other_folders_but_compare_the_entire_citation_inventory():
    refs = tagged("elsewhere/reference.pdf", "has-custom-url", url="https://"+SHAREPOINT_HOST+
                  MISW_SHAREPOINT_PATH+ROOT+"/ガイド.pdf")
    src = Pages({"": {"items": [item("another/guide.pdf")], "nextPageToken":"second"},
                 "second": {"items": [item("カ\u3099イド.PDF"), item("safe.pdf")]}},
                {"": {"documents": [refs]}})
    page2 = src.originals(LIB,ROOT,"second")
    assert [(r["name"],r["registrationStatus"]) for r in page2["files"]] == [
        ("カ\u3099イド.PDF","review"),("safe.pdf","eligible")]
    assert "SharePoint" in page2["files"][0]["reason"]
    with pytest.raises(VersionConflict,match="SharePoint"):
        select(src,"カ\u3099イド.PDF")


def test_second_confirmation_sees_newly_registered_path_and_missing_page_never_looks_eligible():
    catalog = page(["one.pdf"], [])
    assert select(catalog,"one.pdf")
    catalog.documents[""] = {"documents":[tagged("one.pdf","new-id")]}
    with pytest.raises(VersionConflict,match="登録済み"):
        select(catalog,"one.pdf")
    catalog.documents = {"":{"nextPageToken":"bad"},"bad":Timeout()}
    assert rows(catalog)["one.pdf"]["registrationStatus"] == "review"
    with pytest.raises(InventoryUnavailable):
        select(catalog,"one.pdf")


def test_conflicting_spellings_and_unattributable_documents_require_review():
    prior = {**doc("alias.pdf","unlinked"), "content":{}}
    catalog = page(["A.pdf","a.PDF","else.pdf","present.pdf"], [prior,tagged("present.pdf","proven")])
    s = rows(catalog)
    assert "表記" in s["A.pdf"]["reason"] and "表記" in s["a.PDF"]["reason"]
    assert "保存先が記録" in s["else.pdf"]["reason"]
    assert s["present.pdf"]["registrationStatus"] == "registered"


@pytest.mark.parametrize("selections", [
    [{"path":"product_knowledge/wrong.pdf","generation":"1"}],
    [{"path":ROOT+"/.hidden/x.pdf","generation":"1"}],
    [{"path":ROOT+"/manifest.jsonl","generation":"1"}],
    [{"path":ROOT+"/ok.pdf","generation":"0"}],
    [{"path":ROOT+"/same.pdf","generation":"1"},{"path":ROOT+"/SAME.pdf","generation":"1"}],
    [],
])
def test_invalid_selection_rejected_before_cloud_calls(selections):
    svc = page([],[])
    with pytest.raises(VersionConflict):
        svc.select_originals(LIB,selections)
    assert not svc.reads


def test_lcs_source_ownership_checked_against_selected_id_uri_and_scope():
    lib = next(v for v in CATALOG.values() if v.bu=="lcs")
    path = lib.folder+"/current.pdf"
    uri = f"gs://{lib.bucket}/{path}"
    from app.domain.rag_versions import LIBRARIES
    provenance = dict(doc_id="id-1",source_id="id-1",uri=uri,source_scope=LIBRARIES[lib.id].scope)
    d = {"id":"id-1","name":lib.resource+"/branches/default_branch/documents/id-1","content":{"uri":uri},
         "structData":{"source_generation":"17","source_ownership":{"provenance":provenance}}}
    svc = Pages({"":{"items":[{"name":path,"generation":"17","size":"43"}]}},{"":{"documents":[d]}})
    assert svc.originals(lib,lib.folder,"")["files"][0]["registrationStatus"]=="registered"
    ownership = d["structData"]["source_ownership"]
    ownership["resolution_status"] = "resolved"
    conflict = svc.originals(lib,lib.folder,"")["files"][0]
    assert conflict["registrationStatus"] == "review" and "製品の帰属情報" in conflict["reason"]
    del ownership["resolution_status"]
    provenance["doc_id"]="other"
    assert svc.originals(lib,lib.folder,"")["files"][0]["registrationStatus"]=="review"

def test_conflicting_bucket_and_conflicting_metadata_path_require_review_for_named_targets_only():
    foreign = {**tagged("other.pdf","other"), "content":{"uri":"gs://another-bucket/"+ROOT+"/same.pdf"}}
    wrong_path = tagged("owner.pdf","mixed",source_relative_path=ROOT+"/unregistered.pdf")
    catalog = page(["same.pdf","owner.pdf","unregistered.pdf","ok.pdf"], [foreign,wrong_path])
    state = rows(catalog)
    assert {k:v["registrationStatus"] for k,v in state.items()} == {
        "same.pdf":"review","owner.pdf":"review","unregistered.pdf":"review","ok.pdf":"eligible"}


def test_scoped_old_receipt_proves_generation_without_exposing_the_original_operator():
    from uuid import uuid4
    from app.domain.rag_versions import digest
    from collections import Counter
    receipt_id = str(uuid4())
    owner, sha = "b" * 64, "f" * 64
    items, docs, entries = [], [], {}
    for name in ("early.pdf","copied.pdf","other.pdf","invalid.pdf"):
        file_id = str(uuid4())
        path = ROOT + "/" + name
        ident = "v-" + digest([LIB.id, path, sha])[:40]
        current = item(name)
        current["metadata"] = {"monitor-owner":owner, "monitor-batch":receipt_id,
                               "monitor-file":file_id, "sha256":sha}
        if name == "invalid.pdf":
            current["metadata"]["monitor-batch"] = "../outside"
        metadata = {"content_sha256":sha}
        document = {**doc(name,ident), "structData":metadata}
        docs.append(document)
        entries[file_id] = {"status":"verified","generation":"980122" if name=="copied.pdf" else "980123",
                            "row":document if name!="other.pdf" else {**document,"id":"another"}}
        items.append(current)
    svc = Pages({"":{"items":items}},{"":{"documents":docs}})
    reads = Counter()
    def read(lib,key):
        reads[key] += 1
        return {"phase":"completed","entries":entries}
    svc._legacy_receipt = read
    found = rows(svc)
    assert [(r["name"],r["registrationStatus"]) for r in found.values()] == [
        ("early.pdf","registered"),("copied.pdf","review"),("other.pdf","review"),("invalid.pdf","review")]
    assert "reasonCode" not in found["copied.pdf"] and "版が異なります" in found["copied.pdf"]["reason"]
    assert found["other.pdf"]["reasonCode"] == "unknown_generation"
    assert reads == {(owner,receipt_id):1}
    assert owner not in str(found) and receipt_id not in str(found) and "monitor-owner" not in str(found)
    svc._legacy_receipt = lambda *_: None
    assert rows(svc)["early.pdf"]["registrationStatus"] == "review"


def test_legacy_evidence_lookup_has_a_per_page_bound_and_incomplete_receipts_never_mark_registered():
    from app.domain.rag_versions import digest
    from uuid import uuid4
    sha = "f" * 64
    items, docs, reads = [], [], []
    for i in range(14):
        name = str(i) + ".pdf"
        path = ROOT + "/" + name
        items.append({**item(name), "metadata":{"monitor-owner":"a"*64,"monitor-batch":str(uuid4()),
                                               "monitor-file":str(uuid4()),"sha256":sha}})
        docs.append({**doc(name,"v-"+digest([LIB.id,path,sha])[:40]), "structData":{"content_sha256":sha}})
    svc = Pages({"":{"items":items}},{"":{"documents":docs}})
    def read(_, key):
        reads.append(key)
        return {"phase":"importing"}
    svc._legacy_receipt = read
    assert all(row["registrationStatus"]=="review" for row in rows(svc).values())
    assert len(reads)==8
