from copy import deepcopy
from hashlib import sha256
import json
from urllib.parse import unquote, urlsplit

import pytest

from app.domain.rag_versions import LIBRARIES, VersionConflict
from app.repositories.material_catalog import CATALOG
from app.services.material_manifests import build_registration_row, encode_registration_manifest
from app.services.rag_versions import matches


def upload(lib, filename="資料（26年）.pdf", content=b"new"):
    return {"targetPath": f"{lib.folder}/研修/資料 1/{filename}", "status": "uploaded",
            "sha256": sha256(content).hexdigest()}


@pytest.mark.parametrize("lib", CATALOG.values(), ids=lambda lib: lib.folder)
def test_library_url_identity_ontology_and_metadata_import(lib):
    # NFD-decomposed Unicode filenames; # and % are literal GCS object-name characters.
    item = upload(lib, "カ\u3099イド #1%+.pdf")
    path = item["targetPath"]
    row = build_registration_row(lib, item, path)
    meta = row["structData"]
    assert set(row) == {"id", "structData", "content"}
    assert row["content"] == {"mimeType": "application/pdf", "uri": f"gs://{lib.bucket}/{path}"}
    assert meta["source_url"] == meta["url"]
    url = urlsplit(meta["url"])
    assert (url.scheme, url.netloc, url.query, url.fragment) == ("https", "365terumo.sharepoint.com", "", "")
    if lib.bu == "misw":
        assert unquote(url.path) == "/sites/Teams-02164/Shared Documents/General/Oura navi作業用フォルダ/MISW_RAG_検証/" + path
        assert meta["source_scope"] == "misw_" + lib.folder.lower()
        assert {"source_ownership", "rag_alias", "product_codes"}.isdisjoint(meta)
    else:
        assert unquote(url.path) == "/sites/Teams-00482/Shared Documents/lcs-rag-data/" + path
        assert {"owner", "related_entities"}.isdisjoint(meta["source_ownership"])
        assert meta["source_ownership"]["resolution_status"] == "unresolved"
        assert meta["source_ownership"]["provenance"]["uri"] == row["content"]["uri"]
        assert LIBRARIES[lib.id].validate_document(row, row["id"]) == row
    assert meta["space_id"] == lib.bu
    assert row == build_registration_row(lib, item, path)
    assert build_registration_row(lib, upload(lib, "カ\u3099イド #1%+.pdf", b"other"), path)["id"] != row["id"]


def test_readback_only_allows_empty_optional_ownership_slots_for_lcs():
    lib = next(iter(LIBRARIES.values()))
    dataset = CATALOG[lib.id]
    item = upload(dataset)
    row = build_registration_row(dataset, item, item["targetPath"], source_generation="765")
    legacy = deepcopy(row)
    legacy["structData"]["source_ownership"].update(owner=None, related_entities=[])
    assert matches(row, legacy) and matches(legacy, row)
    assert matches({**row, "name": "server-provided"}, legacy)
    for key, value in (("registry_ref", {}), ("provenance", {}), ("owner", {}),
                       ("related_entities", None), ("related_entities", [{"role":"component"}]),
                       ("resolution_status", "resolved"), ("lineage", ["unknown"])):
        changed = deepcopy(legacy)
        changed["structData"]["source_ownership"][key] = value
        assert not matches(changed, row), key
    for key in ("content_sha256", "source_generation", "space_id", "source_scope", "rag_alias", "url", "source_ownership"):
        changed = deepcopy(legacy)
        changed["structData"].pop(key)
        assert not matches(changed, row), key
    for key, value in (("id", "other"), ("content", {}), ("aclInfo", {}), ("schemaId", "custom"),
                       ("parentDocumentId", "parent")):
        assert not matches({**legacy, key:value}, row), key
    changed = deepcopy(legacy)
    changed["structData"]["source_ownership"].pop("lineage")
    assert not matches(changed, row)
    for invalid in ({"space_id":"misw"}, {"rag_alias":"rag3"}, {"source_scope":"misw_product_base"}):
        a, b = deepcopy(row), deepcopy(legacy)
        a["structData"].update(invalid)
        b["structData"].update(invalid)
        assert not matches(a, b)
    a, b = deepcopy(row), deepcopy(legacy)
    for r in (a, b):
        r["content"]["uri"] = "gs://other/" + item["targetPath"]
    assert not matches(a, b)
    assert legacy["structData"]["source_ownership"]["related_entities"] == []
    assert "owner" not in row["structData"]["source_ownership"]


def test_resolved_owner_must_survive_the_index_roundtrip():
    from app.domain.production_rag.registry import production_registry

    lib = CATALOG[next(iter(LIBRARIES))]
    item = upload(lib)
    row = build_registration_row(lib, item, item["targetPath"], source_generation="765")
    envelope = row["structData"]["source_ownership"]
    identity = production_registry().identities["MS-FR201B"].model_dump(mode="json")
    envelope.update(owner={"identity":identity,"role":"owner","confidence":1,"basis":"governed registry"},
                    resolution_status="resolved", resolution_reason="exact_product_scope", confidence=1)
    indexed = deepcopy(row)
    indexed_envelope = indexed["structData"]["source_ownership"]
    indexed_envelope["related_entities"] = []
    assert matches(indexed, row)
    indexed_envelope["owner"]["identity"]["product_code"] += "x"
    assert not matches(indexed, row)
    del indexed_envelope["owner"]
    assert not matches(indexed, row)


def test_lcs_vertex_struct_integer_readback_matches_float_manifest():
    lib = CATALOG[next(iter(LIBRARIES))]
    item = upload(lib)
    row = build_registration_row(lib, item, item["targetPath"], source_generation="765")
    assert row["structData"]["source_ownership"]["confidence"] == 0.0
    assert isinstance(row["structData"]["source_ownership"]["confidence"], float)
    vertex_readback = deepcopy(row)
    vertex_readback["structData"]["source_ownership"]["confidence"] = 0
    assert isinstance(vertex_readback["structData"]["source_ownership"]["confidence"], int)
    assert matches(vertex_readback, row)
    assert matches(row, vertex_readback)
    different = deepcopy(row)
    different["structData"]["source_ownership"]["confidence"] = 0.5
    assert not matches(different, row)
    bool_mismatch = deepcopy(row)
    bool_mismatch["structData"]["source_ownership"]["confidence"] = False
    assert not matches(bool_mismatch, row)


def test_jsonl_has_one_utf8_document_per_line_and_rejects_empty_or_duplicate_records():
    lib = next(iter(CATALOG.values()))
    rows = [build_registration_row(lib, i, i["targetPath"]) for i in (upload(lib, "資料1.pdf"), upload(lib, "資料2.pdf"))]
    payload = encode_registration_manifest(rows)
    assert payload.endswith(b"\n")
    assert [json.loads(line) for line in payload.decode().splitlines()] == rows
    assert "資料1".encode() in payload
    for bad in ([], [rows[0], rows[0]], [rows[0], {**rows[1], "content": rows[0]["content"]}]):
        with pytest.raises(VersionConflict):
            encode_registration_manifest(bad)


def test_one_import_file_only_contains_documents_for_one_datastore():
    libs = list(CATALOG.values())
    def row(lib):
        item = upload(lib)
        return build_registration_row(lib, item, item["targetPath"])
    for other_lib in (libs[1], libs[-1]):
        with pytest.raises(VersionConflict, match="資料庫"):
            encode_registration_manifest([row(libs[0]), row(other_lib)])


def test_only_selected_verified_source_and_business_destination_are_eligible():
    lib, other = tuple(CATALOG.values())[:2]
    item = upload(lib)
    for bad, path in (({**item, "status": "excluded"}, item["targetPath"]),
                      (item, f"{other.folder}/wrong.pdf"), (item, "_monitor_uploads/staged/one.pdf"),
                      ({**item, "sha256": "x"}, item["targetPath"])):
        with pytest.raises(VersionConflict):
            build_registration_row(lib, bad, path)


def test_replacement_keeps_old_restrictions_and_original_link_out_of_new_row():
    lib = next(lib for lib in CATALOG.values() if lib.bu == "misw")
    old_path = f"{lib.folder}/研修/資料 1/旧版.pdf"
    item = {**upload(lib, "新版.pdf"), "old": {"path": old_path, "docId": "old", "generation": "8"}}
    old = {"id": "old", "content": {"uri": "gs://" + lib.bucket + "/" + old_path},
           "structData": {"source_note": "旧版のみ", "url": "https://unrelated.invalid/", "product_codes": ["old"]}}
    row = build_registration_row(lib, item, item["targetPath"], old)
    assert row["id"] != old["id"] and row["content"]["uri"] != old["content"]["uri"]
    assert {"product_codes", "source_note"}.isdisjoint(row["structData"])
    assert unquote(row["structData"]["url"]).endswith("/新版.pdf")
    for bad in (None, {**old, "id": "someone-else"}, {**old, "content": {"uri": "gs://other/root/old.pdf"}},
                {**old, "aclInfo": {}}, {**old, "schemaId": "custom"}, {**old, "parentDocumentId": "parent"}):
        with pytest.raises(VersionConflict):
            build_registration_row(lib, item, item["targetPath"], bad)
    with pytest.raises(VersionConflict, match="別名"):
        build_registration_row(lib, {**item, "targetPath": old_path}, old_path, old)
