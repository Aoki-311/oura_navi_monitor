from hashlib import sha256
import json
from urllib.parse import unquote, urlsplit

import pytest

from app.domain.rag_versions import LIBRARIES, VersionConflict
from app.repositories.material_catalog import CATALOG
from app.services.material_manifests import build_registration_row, encode_registration_manifest


def upload(lib, filename="資料（26年）.pdf", content=b"new"):
    return {"targetPath": f"{lib.folder}/研修/資料 1/{filename}", "status": "uploaded",
            "sha256": sha256(content).hexdigest()}


@pytest.mark.parametrize("lib", CATALOG.values(), ids=lambda lib: lib.folder)
def test_library_url_identity_ontology_and_metadata_import(lib):
    # NFD as used by some Mac folders; # and % are literal GCS object-name characters.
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
        assert meta["source_ownership"]["owner"] is None and meta["source_ownership"]["resolution_status"] == "unresolved"
        assert meta["source_ownership"]["provenance"]["uri"] == row["content"]["uri"]
        assert LIBRARIES[lib.id].validate_document(row, row["id"]) == row
    assert meta["space_id"] == lib.bu
    assert row == build_registration_row(lib, item, path)
    assert build_registration_row(lib, upload(lib, "カ\u3099イド #1%+.pdf", b"other"), path)["id"] != row["id"]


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
