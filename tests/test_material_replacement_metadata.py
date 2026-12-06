from copy import deepcopy
from hashlib import sha256
from pathlib import PurePosixPath
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.domain.production_rag.registry import edition_registry, production_registry
from app.domain.rag_versions import LIBRARIES, VersionConflict, checked_citation_link
from app.main import app
from app.repositories.material_catalog import CATALOG
from app.routers.materials import material_mutations, mutation_driver, mutations_enabled, selected_library
from app.security.auth import require_admin
from app.services.material_manifests import build_registration_row
from app.services.material_replacement_metadata import replacement_metadata


LCS = next(lib for lib in CATALOG.values() if lib.bu == "lcs")
MISW = next(lib for lib in CATALOG.values() if lib.bu == "misw")


def versions(lib=LCS, filename="Guide.pdf"):
    path = lib.folder + "/gcs/Guide.pdf"
    source = {"targetPath": path, "status": "uploaded", "sha256": sha256(b"original").hexdigest()}
    old = build_registration_row(lib, source, path)
    old["structData"].update(category="院内手技", document_class="training", document_class_label="社内研修",
                             document_revision_label="2025年版")
    staged = {**source, "targetPath": str(PurePosixPath(path).with_name(filename)),
              "sha256": sha256(b"replacement").hexdigest(),
              "old": {"path": path, "docId": old["id"], "generation": "7"}}
    return old, staged


def fields(review, group):
    return {item["key"]: item for entry in review["groups"] if entry["key"] == group for item in entry["fields"]}


@pytest.mark.parametrize("historical", [False, True])
def test_review_keeps_a_verified_owner_classification_and_the_real_citation(historical):
    old, staged = versions()
    root = old["structData"]
    actual_link = root["url"].replace("/gcs/", "/authoritative-folder/")
    root.update(url=actual_link, source_url=actual_link, product_scope_label="scope", product_codes=["MS-FR201B"])
    ownership = root["source_ownership"]
    identity = production_registry().identities["MS-FR201B"].model_dump(mode="json")
    ownership.update(owner={"identity": identity, "role":"owner", "confidence":1, "basis":"governed registry"},
                     resolution_status="resolved", confidence=1, resolution_reason="exact_product_scope",
                     registry_ref=production_registry(historical=historical).snapshot.model_dump(mode="json"))
    ownership["provenance"]["product_scope_label"] = "scope"
    backup = deepcopy(old)
    row, review = replacement_metadata(LCS, staged, old)
    assert old == backup
    assert row["id"] != old["id"]
    meta = row["structData"]
    assert meta["url"] == meta["source_url"] == actual_link
    assert meta["document_class_label"] == root["document_class_label"]
    assert meta["product_codes"] == ["MS-FR201B"]
    envelope = meta["source_ownership"]
    assert envelope["owner"]["identity"] == identity
    assert envelope["registry_ref"] == production_registry().snapshot.model_dump(mode="json")
    assert envelope["provenance"]["doc_id"] == row["id"]
    assert envelope["provenance"]["uri"] == row["content"]["uri"]
    assert meta["content_sha256"] == staged["sha256"]
    changed = fields(review, "classification")["document_revision_label"]
    assert (changed["before"], changed["after"], changed["changed"]) == ("2025年版", None, True)
    assert not fields(review, "classification")["category"]["changed"]
    assert not fields(review, "products")["owner"]["changed"]
    assert "MS-FR201B" in fields(review, "products")["owner"]["after"]
    assert not fields(review, "links")["url"]["changed"]
    with pytest.raises(VersionConflict):  # ordinary imports retain the strict source-to-URL mapping
        LIBRARIES[LCS.id].validate_document(row, row["id"])


@pytest.mark.parametrize("lib", list(CATALOG.values()), ids=lambda lib: lib.folder)
def test_renamed_edition_keeps_verified_folder_and_shows_updated_link(lib):
    old, staged = versions(lib, "Manual #2.pdf")
    source = old["structData"]
    original_link = source["url"].replace("/gcs/", "/back%20issues/")
    source["url"] = original_link
    source.pop("source_url")
    row, review = replacement_metadata(lib, staged, old)
    after = original_link.removesuffix("Guide.pdf") + "Manual%20%232.pdf"
    assert row["structData"]["url"] == row["structData"]["source_url"] == after
    assert row["structData"]["category"] == "院内手技"
    delta = fields(review, "links")["url"]
    assert (delta["before"], delta["after"], delta["changed"]) == (original_link, after, True)
    assert "リンク先は未確認" in fields(review, "links")["link_basis"]["after"]
    assert ("source_ownership" in row["structData"]) == (lib.bu == "lcs")


@pytest.mark.parametrize("lib", [LCS, MISW], ids=lambda lib: lib.bu)
def test_self_parent_is_an_index_identity_only(lib):
    old, staged = versions(lib)
    row, _ = replacement_metadata(lib, staged, {**old, "parentDocumentId": old["id"]})
    assert row["id"] != old["id"] and "parentDocumentId" not in row
    for changed in ({"parentDocumentId": "another-document"}, {"parentDocumentId": []},
                    {"aclInfo": {}}, {"schemaId": "another-schema"}):
        with pytest.raises(VersionConflict):
            replacement_metadata(lib, staged, {**old, "parentDocumentId": old["id"], **changed})


def test_approved_edition_preserves_even_an_owner_outside_the_current_registry():
    old, staged = versions()
    env = old["structData"]["source_ownership"]
    registry = edition_registry()
    assert "MS-FKP03" not in production_registry().identities
    identity = registry.identities["MS-FKP03"].model_dump(mode="json")
    old["structData"]["product_codes"] = [identity["product_code"]]
    env.update(owner={"identity": identity, "role":"owner", "confidence":1, "basis":"verified predecessor"},
               resolution_status="resolved", confidence=1, resolution_reason="exact_product_scope",
               registry_ref=registry.snapshot.model_dump(mode="json"))
    untouched = deepcopy(old)
    row, review = replacement_metadata(LCS, staged, old)
    assert old == untouched
    new = row["structData"]["source_ownership"]
    for key in ("owner", "registry_ref", "resolution_status", "resolution_reason", "confidence", "lineage"):
        assert new[key] == env[key]
    assert new["provenance"]["doc_id"] == row["id"]
    assert fields(review, "products")["owner"]["changed"] is False
    with pytest.raises(VersionConflict):
        LIBRARIES[LCS.id].validate_document(row, row["id"])
    env["owner"]["identity"]["official_name"] = "different product"
    with pytest.raises(VersionConflict):
        replacement_metadata(LCS, staged, old)


def test_old_record_without_ownership_keeps_declared_products_without_certifying_an_owner():
    old, staged = versions()
    del old["structData"]["source_ownership"]
    old["structData"]["product_codes"] = ["MS-FR201B"]
    row, review = replacement_metadata(LCS, staged, old)
    assert row["structData"]["product_codes"] == ["MS-FR201B"]
    assert "owner" not in row["structData"]["source_ownership"]
    assert fields(review, "products")["resolution"]["after"] == "未確定"


def test_rejects_unknown_registry_mismatched_document_and_foreign_citations():
    old, staged = versions()
    for field, bad in [("registry", "0" * 64), ("provenance", "different-identity"),
                       ("url", "https://example.invalid/Guide.pdf"),
                       ("url", old["structData"]["url"].replace(LCS.folder, "another-library")),
                       ("source_scope", "other-library")]:
        copy = deepcopy(old)
        meta = copy["structData"]
        if field == "registry":
            meta["source_ownership"]["registry_ref"]["crosswalk_sha256"] = bad
        elif field == "provenance":
            meta["source_ownership"]["provenance"]["doc_id"] = bad
        else:
            meta[field] = bad
        with pytest.raises(VersionConflict):
            replacement_metadata(LCS, staged, copy)
    copy = deepcopy(old)
    copy["structData"]["source_url"] = copy["structData"]["url"].replace("/gcs/", "/other/")
    with pytest.raises(VersionConflict):
        replacement_metadata(LCS, staged, copy)


def test_digest_changes_when_staged_content_or_reviewed_old_fields_change():
    old, staged = versions()
    row, review = replacement_metadata(LCS, staged, old)
    assert (row, review) == replacement_metadata(LCS, staged, old)
    modified = deepcopy(old)
    modified["structData"]["category"] = "新分類"
    assert replacement_metadata(LCS, staged, modified)[1]["digest"] != review["digest"]
    assert replacement_metadata(LCS, {**staged, "sha256": "a" * 64}, old)[1]["digest"] != review["digest"]


@pytest.mark.parametrize("url", [
    None, {}, 87,
    "https://365terumo.sharepoint.com/sites/product/%2e%2e/Guide.pdf",
    "https://365terumo.sharepoint.com/sites/product/%252e%252e/Guide.pdf",
    "https://365terumo.sharepoint.com/sites/product/section%25252fother/Guide.pdf",
])
def test_invalid_archived_citation_stops_the_edition(url):
    with pytest.raises(VersionConflict):
        checked_citation_link(url, "/sites/product/", "Guide.pdf")


@pytest.mark.parametrize("library", [LCS, MISW], ids=lambda lib: lib.bu)
def test_no_registered_link_shows_destination_generated_from_path_as_unverified(library):
    old, staged = versions(library)
    target = old["structData"].pop("url")
    old["structData"].pop("source_url")
    row, review = replacement_metadata(library, staged, old)
    comparison = fields(review, "links")
    assert comparison["url"]["before"] is None
    assert comparison["url"]["after"] == row["structData"]["url"] == target
    assert comparison["url"]["changed"]
    assert comparison["link_basis"]["after"] == "保存先から生成（リンク先は未確認）"
    assert "link_basis" not in row["structData"]


def test_confirmation_requires_explicit_current_digest_and_uses_the_original_receipt(monkeypatch):
    client = TestClient(app)
    operation_id, file_id = uuid4(), uuid4()
    url = f"/api/admin/materials/{LCS.id}/mutations/{operation_id}/files/{file_id}/confirm-metadata?bu=lcs"
    token = "a" * 64
    calls = []

    def confirm(lib, email, batch, row, received_digest, *, before_accept):
        first_confirmation = not calls
        if first_confirmation:
            before_accept()
        calls.append(("confirm", lib.id, email, batch, row, received_digest))
        return {"operationId": str(batch)}, first_confirmation

    def dispatch(*args):
        calls.append(("dispatch",))
        return args[-1]

    driver = SimpleNamespace(ready=lambda: None, dispatch=dispatch)
    for dep, override in [
        (require_admin, lambda: SimpleNamespace(email="admin@example.invalid")),
        (selected_library, lambda: LCS),
        (mutations_enabled, lambda: None),
        (material_mutations, lambda: SimpleNamespace(confirm_metadata=confirm)),
        (mutation_driver, lambda: driver),
    ]:
        monkeypatch.setitem(app.dependency_overrides, dep, override)
    assert client.post(url, json={"confirmed": False, "digest": token}).status_code == 400
    assert client.post(url, json={"confirmed": True, "digest": "?"}).status_code == 422
    for _ in range(2):
        response = client.post(url, json={"confirmed": True, "digest": token})
        assert response.json() == {"operationId": str(operation_id)}
    expected_call = ("confirm", LCS.id, "admin@example.invalid", operation_id, file_id, token)
    assert calls == [expected_call, ("dispatch",), expected_call]
