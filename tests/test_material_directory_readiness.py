"""A scoped Vertex document record alone cannot prove search readiness."""
from contextlib import nullcontext
from time import monotonic
from types import SimpleNamespace
from urllib.parse import unquote
from uuid import uuid4

import pytest
from requests import Timeout

from app.domain.rag_versions import VersionConflict
from app.repositories.material_catalog import MaterialCatalog
from app.repositories.material_directory_requests import active_files, receipt_pointers, version_prefix
from app.repositories.rag_versions import VertexLibrary
from app.services.material_registrations import MaterialRegistrations
from app.services.material_upload_batches import paths
from test_material_catalog import LIB, ROOT
from test_material_existing_registration_work import OriginalsCloud
from test_material_original_inventory import page, rows, tagged


def test_actual_chunk_search_controls_only_proven_rows_and_checks_every_result_page():
    names = ["good.pdf", "pending.pdf", "ambiguous.pdf", "new.pdf", "broken.pdf"]
    docs = [tagged(name, name.removesuffix(".pdf"), title="record " + name) for name in names if name != "new.pdf"]
    docs[-1]["content"]["mimeType"] = "application/pdf"
    docs[-1]["indexStatus"] = {"errorSamples": [{"code": 3, "message":"Document parsing stage failure: Failed to parse the PDF file: FILE_READ_ERROR."}]}
    catalog = page(names, docs)
    queries = []

    def request(method, url, json, timeout):
        assert method == "POST" and url.endswith(LIB.resource + "/servingConfigs/default_config:search")
        title, token = json["query"], json.get("pageToken")
        queries.append((title, token))
        name = title.removeprefix("record ").removesuffix(".pdf")
        if name == "ambiguous":
            raise Timeout()
        target = f"{LIB.resource}/branches/0/documents/{name}/chunks/1"
        if not token:
            body = {"results": [{"chunk": {"name": target.replace(LIB.id,"wrong-store")}}], "nextPageToken": "later"}
        else:
            body = {"results": [{"chunk": {"name": target}}] if name == "good" else []}
        return SimpleNamespace(content=b"json", status_code=200, raise_for_status=lambda:None, json=lambda:body)

    catalog.sessions = lambda: nullcontext(SimpleNamespace(request=request))
    catalog._searchable = MaterialCatalog._searchable.__get__(catalog)
    result = rows(catalog)
    assert [result[n]["registrationStatus"] for n in names] == ["registered", "waiting", "review", "eligible", "failed"]
    assert sorted(queries, key=str) == sorted([("record good.pdf", None), ("record good.pdf", "later"),
                 ("record pending.pdf", None), ("record pending.pdf", "later"), ("record ambiguous.pdf", None)],key=str)
    assert "暗号化" in result["broken.pdf"]["reason"]
    with pytest.raises(VersionConflict, match="反映待ち"):
        catalog.select_originals(LIB, [{"path":ROOT + "/pending.pdf", "generation":"980123"}])


def test_search_timeout_does_not_turn_an_unexamined_page_into_a_miss():
    index = VertexLibrary(LIB)
    index._api = lambda *args, **kwargs: {"nextPageToken": "pending"}
    with pytest.raises(VersionConflict, match="全ページ"):
        index.searchable({"id":"d", "structData":{"title":"a.pdf"}}, deadline=monotonic()-1)


class ReceiptReads:
    def __init__(self, cloud):
        self.store = cloud.storage
        self.error_prefix = None

    def get(self, url, *, timeout, params=None):
        if (params or {}).get("prefix"):
            prefix = params["prefix"]
            if prefix == self.error_prefix:
                raise Timeout()
            from app.repositories.material_storage import MaterialStorage
            reply = {"items":[{"name": n, "metadata": {"monitor-summary": MaterialStorage._pack(self.store.summaries[n])}}
                              for n in self.store.receipts if n.startswith(prefix)]}
            return SimpleNamespace(json=lambda:reply, raise_for_status=lambda:None)
        name = unquote(url.rsplit("/", 1)[-1])
        record, version = self.store.receipt(name)
        reply = record if (params or {}).get("alt") == "media" else {"name":name, "generation":version}
        return SimpleNamespace(json=lambda:reply, status_code=404 if record is None else 200, raise_for_status=lambda:None)


@pytest.mark.parametrize("repair", ["normal", "open", "repeat", "worker"])
def test_directory_tracks_durable_consent_before_vertex_with_version_and_operator_isolation(repair):
    cloud = OriginalsCloud(LIB)
    api = MaterialRegistrations(nullcontext, lambda *args:cloud)
    actor, batch = "original@example.com", str(uuid4())
    source = cloud.source("original.pdf")
    q, accepted = api.confirm_existing(LIB, actor, batch, [source])
    assert accepted and q["state"] == "preparing"
    store = cloud.storage
    prefix = version_prefix(LIB, source["path"], source["generation"])
    receipt_name = paths(LIB, actor) + "/registrations/" + batch + ".json"
    marker_name, = [name for name in store.receipts if name.startswith(prefix)]
    if repair != "normal":
        # A genuine pre-index receipt has a binding but no path locator yet.
        store.receipts.pop(marker_name)
        store.receipts[receipt_name][0].pop("directoryIndexVersion")
        if repair == "open":
            api.get(LIB, actor, batch)
        elif repair == "repeat":
            assert not api.confirm_existing(LIB, actor, batch, [source])[1]
        else:
            api.advance(LIB, actor, batch)
        assert marker_name in store.receipts and store.receipts[receipt_name][0]["directoryIndexVersion"] == 1
    http = ReceiptReads(cloud)
    assert receipt_pointers(http, LIB, source, {}, monotonic()+10) == {(paths(LIB,actor).split("/")[-1],batch)}
    owner = paths(LIB, actor).split("/")[-1]
    assert active_files(http, LIB, owner, batch) == {(source["path"], source["generation"])}
    assert active_files(http, LIB, "f"*64, batch) == set()
    other_version = {**source, "generation": "18"}
    catalog = MaterialCatalog(sessions=lambda: nullcontext(http))
    assert catalog._receipt_rows(LIB, [other_version], {}) == {other_version["path"]: []}

    catalog = page(["original.pdf","other.pdf","broken.pdf"], [])
    catalog.objects[""]["items"][0]["generation"] = source["generation"]
    catalog.sessions = lambda: nullcontext(http)
    catalog._receipt_rows = MaterialCatalog._receipt_rows.__get__(catalog)
    http.error_prefix = version_prefix(LIB, ROOT + "/broken.pdf", "980123")
    result = rows(catalog)
    assert [result[n]["registrationStatus"] for n in ("original.pdf","other.pdf","broken.pdf")] == ["waiting","eligible","review"]
    with pytest.raises(VersionConflict, match="反映待ち"):
        catalog.select_originals(LIB, [source])
    if repair == "normal":
        # A committed admission can reconstruct a lost receipt. A bare pointer cannot.
        from app.services.material_admission import claim_path, intent_path
        record, generation = store.receipts.pop(receipt_name)
        assert rows(catalog)["original.pdf"]["registrationStatus"] == "waiting"
        intent_key = intent_path(LIB, actor, batch)
        committed = store.receipts.pop(intent_key)
        assert rows(catalog)["original.pdf"]["registrationStatus"] == "review"
        from time import time
        store.receipts[intent_key] = ({"state": "preparing", "until": time() + 90}, "3")
        assert rows(catalog)["original.pdf"]["registrationStatus"] == "waiting"
        store.receipts[intent_key] = ({"state": "cancelled"}, "4")
        assert rows(catalog)["original.pdf"]["registrationStatus"] == "eligible"
        store.receipts.pop(intent_key)
        claim_key = claim_path(LIB, source["path"], source["generation"])
        held = store.receipts.pop(claim_key)
        assert rows(catalog)["original.pdf"]["registrationStatus"] == "eligible"
        store.receipts[claim_key] = held
        store.receipts[intent_key] = committed
        store.receipts[receipt_name] = (record, generation)
    # Even a direct hit cannot promote a row during verification of this pending request.
    file_view, = api.get(LIB, actor, batch)["files"]
    expected_id = file_view.get("documentId") or "correct"
    catalog.documents[""] = {"documents":[tagged("original.pdf",expected_id,source_generation=source["generation"])]}
    catalog._searchable = lambda *args: pytest.fail("premature search acceptance")
    assert rows(catalog)["original.pdf"]["registrationStatus"] == "waiting"
    if file_view.get("documentId"):
        catalog.documents[""] = {"documents":[tagged("original.pdf","other-document",source_generation=source["generation"])]}
        assert rows(catalog)["original.pdf"]["reasonCode"] == "identity_conflict"


def test_uncertain_failed_import_keeps_its_own_row_waiting_while_a_settled_sibling_is_free():
    cloud = OriginalsCloud(LIB)
    api = MaterialRegistrations(nullcontext, lambda *args:cloud)
    actor, batch = "original@example.com", str(uuid4())
    a, b = (cloud.source(n) for n in ("waiting.pdf","failed.pdf"))
    api.confirm_existing(LIB, actor, batch, [a, b])
    owner = paths(LIB, actor).split("/")[-1]
    journal = paths(LIB, actor) + "/registrations/" + batch + ".json"
    record, version = cloud.storage.receipt(journal)
    for entry in record["entries"].values():
        entry.update(status="failed", retryable=True, error="確認中", resume="verifying",
                     since=1, sha256="a"*64, manifestGeneration="888", uncertain=entry["path"]==a["path"])
    assert cloud.storage.save_receipt(journal, record, version, {})
    assert active_files(ReceiptReads(cloud), LIB, owner, batch) == {(a["path"],a["generation"])}
    # A remaining object hold also keeps a failed row unavailable after the receipt is found.
    record, version = cloud.storage.receipt(journal)
    for entry in record["entries"].values():
        if entry["path"] == a["path"]:
            entry.update(uncertain=False, holdingSources=True, attemptToken=str(uuid4()))
    assert cloud.storage.save_receipt(journal, record, version, {})
    assert active_files(ReceiptReads(cloud), LIB, owner, batch) == {(a["path"],a["generation"])}
