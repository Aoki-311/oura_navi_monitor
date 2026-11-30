from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
from types import SimpleNamespace
from urllib.parse import unquote
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi.testclient import TestClient
import pytest

from app.domain.production_rag.registry import production_registry
from app.domain.rag_versions import LIBRARIES, VersionConflict, digest, single_document
from app.main import app
from app.repositories.rag_versions import VertexLibrary
from app.routers.rag_versions import service, upload_service
from app.security.auth import AdminIdentity, require_admin
from app.services.rag_uploads import MaterialUploads, validate_upload
from test_rag_versions import LIB, row


PDF = b"%PDF-1.4\nfixture\n%%EOF\n"


class Staging:
    def __init__(self):
        self.old = row("old")
        self.records = [self.old]
        self.objects = {}
        self.halt_at = None

    def list_documents(self, token):
        assert token == ""
        return self.records, "next"

    def document(self, document_id):
        if document_id == self.old["id"]:
            return self.old

    def put_immutable(self, uri, data, mime):
        if self.halt_at == len(self.objects) and uri not in self.objects:
            raise TimeoutError
        if self.objects.setdefault(uri, bytes(data)) != data:
            raise VersionConflict("同じ保存先に異なる内容があります")


def test_same_filename_retries_after_interrupted_manifest_write_without_overwriting():
    cloud = Staging()
    cloud.old["structData"].update(document_revision_label="2025", publish_date="2025-01-01",
                                   source_url_status="verified", document_mapping_sha256="outdated")
    old = deepcopy(cloud.old)
    uploads = MaterialUploads(lambda _: cloud)
    document = uploads.list(LIB)["items"][0]
    cloud.halt_at = 2
    with pytest.raises(TimeoutError):
        uploads.prepare(LIB, "old", document["version"], "old.pdf", PDF)
    assert len(cloud.objects) == 2
    cloud.halt_at = None
    prepared = uploads.prepare(LIB, "old", document["version"], "old.pdf", PDF)
    assert uploads.prepare(LIB, "old", document["version"], "old.pdf", PDF) == prepared
    assert len(cloud.objects) == 3
    req = prepared["request"]
    assert single_document(cloud.objects[req["old_manifest"]]) == old == cloud.old
    new = single_document(cloud.objects[req["new_manifest"]])
    assert LIB.validate_document(new, req["new_id"]) == new
    meta = new["structData"]
    assert cloud.objects[new["content"]["uri"]] == PDF
    assert new["id"] != old["id"]
    assert new["content"]["uri"] != old["content"]["uri"]
    assert meta["content_sha256"] == sha256(PDF).hexdigest()
    assert meta["source_ownership"]["provenance"]["uri"] == new["content"]["uri"]
    assert prepared["filename"] == meta["source_filename"] != "old.pdf"
    assert prepared["source_url"].endswith("/" + prepared["filename"])
    assert not {"publish_date", "document_revision_label", "document_mapping_sha256", "source_url_status"} & meta.keys()


def test_other_filename_encoded_link_and_current_registry_ownership():
    cloud = Staging()
    owner = production_registry().identities["MS-FR201B"].model_dump(mode="json", exclude_defaults=True)
    cloud.old["structData"]["source_ownership"].update(
        registry_ref=production_registry(historical=True).snapshot.model_dump(mode="json"),
        owner={"identity": owner, "role": "owner", "confidence": 1, "basis": "governed registry"},
        confidence=1, resolution_status="resolved",
    )
    upload = MaterialUploads(lambda _: cloud)
    result = upload.prepare(LIB, "old", digest(cloud.old), "説明 2026 #1.pdf", PDF)
    new = single_document(cloud.objects[result["request"]["new_manifest"]])
    assert result["filename"] == "説明 2026 #1.pdf"
    assert unquote(result["source_url"]).endswith("/product_base/説明 2026 #1.pdf")
    ownership = new["structData"]["source_ownership"]
    assert ownership["registry_ref"] == production_registry().snapshot.model_dump(mode="json")
    assert ownership["owner"]["identity"]["entity_id"] == owner["entity_id"]
    assert ownership["provenance"]["source_id"] == new["id"]


def test_missing_old_ownership_does_not_invent_product_owner():
    cloud = Staging()
    del cloud.old["structData"]["source_ownership"]
    result = MaterialUploads(lambda _: cloud).prepare(LIB, "old", digest(cloud.old), "2026.pdf", PDF)
    envelope = single_document(cloud.objects[result["request"]["new_manifest"]])["structData"]["source_ownership"]
    assert envelope["resolution_status"] == "unresolved"
    assert envelope["owner"] is None


@pytest.mark.parametrize("field,value", [("aclInfo", {}), ("parentDocumentId", "parent"), ("schemaId", "custom")])
def test_unsupported_document_shown_unavailable_without_breaking_next_row(field, value):
    cloud = Staging()
    cloud.records.insert(0, {**row("protected"), field: value})
    result = MaterialUploads(lambda _: cloud).list(LIB)
    protected, valid = result["items"]
    assert not protected["version"] and protected["unavailable_reason"]
    assert valid["version"] == digest(cloud.old)
    assert result["next_page_token"] == "next"


def test_changed_document_or_wrong_file_rejected_without_staging():
    cloud = Staging()
    upload = MaterialUploads(lambda _: cloud)
    selected = digest(cloud.old)
    cloud.old["structData"]["unrelated"] = "changed"
    with pytest.raises(VersionConflict, match="選択後"):
        upload.prepare(LIB, "old", selected, "new.pdf", PDF)
    for file, data in (("bad.pdf", b"not PDF"), ("../other.pdf", PDF), ("data.xlsx", PDF),
                       ("file.docx", b""), ("run.exe", PDF), ("large.txt", b"a" * 2_500_001)):
        with pytest.raises(VersionConflict):
            upload.prepare(LIB, "old", selected, file, data)
    assert not cloud.objects


def test_vertex_catalog_scopes_resource_and_normalizes_json_metadata():
    gateway = VertexLibrary(LIB)
    doc = row("old")
    resource = gateway.docs + "/old"
    record = {"name": resource, "id": "old", "content": doc["content"],
              "jsonData": json.dumps(doc["structData"])}
    def list_api(method, path, params):
        assert method == "GET" and path == gateway.docs
        assert params == {"pageSize": 50, "pageToken": "token"}
        return {"documents": [deepcopy(record)], "nextPageToken": "more"}
    gateway._api = list_api
    records, token = gateway.list_documents("token")
    assert records[0]["structData"] == doc["structData"] and token == "more"
    record["name"] = resource.replace(LIB.id, "another-store")
    with pytest.raises(VersionConflict):
        gateway.list_documents("token")


@pytest.fixture
def browser_api():
    original = app.dependency_overrides.copy()
    cloud = Staging()
    flags = SimpleNamespace(ready=True, enabled=True)
    def ready():
        if not flags.ready:
            raise VersionConflict("資料管理 Job の準備を確認できません")
    def intake(library):
        assert library == LIB.id
        if not flags.enabled:
            raise VersionConflict("リリース中")
    app.dependency_overrides[service] = lambda: SimpleNamespace(
        require_ready=ready, journal=SimpleNamespace(require_upload_open=intake))
    app.dependency_overrides[upload_service] = lambda: MaterialUploads(lambda _: cloud)
    app.dependency_overrides[require_admin] = lambda: AdminIdentity("admin@example.test", "local", True)
    try:
        yield TestClient(app), cloud, flags
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(original)


def test_upload_route_gates_each_cloud_write_and_exposes_only_four_libraries(browser_api):
    api, cloud, flags = browser_api
    base = "/api/admin/rag-versions"
    assert {entry["id"] for entry in api.get(base).json()} == set(LIBRARIES)
    assert api.get(base + "/misw-product-base_1795660923957/documents").status_code == 404
    item = api.get(base + "/" + LIB.id + "/documents").json()["items"][0]
    url = base + "/" + LIB.id + "/documents/old/upload"
    def post(mime="application/octet-stream", **extra):
        return api.post(url, params={"version": item["version"], "filename": "新版.pdf"},
                        headers={"Content-Type": mime, **extra}, content=PDF)
    flags.ready = False
    assert post().status_code == 409
    flags.ready, flags.enabled = True, False
    assert post().status_code == 409
    flags.enabled = True
    assert post(mime="text/plain").status_code == 415
    assert post(**{"content-length": "50000000"}).status_code == 413
    assert len(cloud.objects) == 0
    assert post().json()["filename"] == "新版.pdf"
    assert len(cloud.objects) == 3


def test_immutable_upload_checks_received_content_and_keeps_conflicting_object():
    from requests import Response
    def reply(body, code=200):
        value = Response()
        value.status_code = code
        value._content = body
        value._content_consumed = True
        return value

    stored = {}
    operations = []
    class Storage:
        def post(self, url, params, headers, data, timeout):
            assert url.endswith("/upload/storage/v1/b/lcs_rag_source/o")
            assert params["ifGenerationMatch"] == "0" and params["uploadType"] == "media"
            assert headers["Content-MD5"]
            path = params["name"]
            operations.append("POST")
            exists = path in stored
            stored.setdefault(path, bytes(data))
            return reply(b"{}", 412 if exists else 200)

        def get(self, url, params, **kwargs):
            name = unquote(url.split("/o/")[1])
            operations.append("GET")
            if params.get("alt") == "media":
                assert params.get("generation") == "1"
                return reply(stored[name])
            return reply(json.dumps({"size": str(len(stored[name])), "crc32c": "crc", "generation": "1"}).encode())

    cloud = VertexLibrary(LIB)
    cloud.http = Storage()
    uri = "gs://lcs_rag_source/product_base/2026.pdf"
    cloud.put_immutable(uri, PDF, "application/pdf")
    cloud.put_immutable(uri, PDF, "application/pdf")
    with pytest.raises(VersionConflict):
        cloud.put_immutable(uri, bytes(len(PDF)), "application/pdf")
    assert list(stored.values()) == [PDF]
    assert operations == ["POST", "POST", "GET", "GET", "POST", "GET", "GET"]


def office_package(entries):
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for name, value in entries.items():
            archive.writestr(name, value)
    return output.getvalue()


@pytest.mark.parametrize("extension,part", [
    ("docx", "word/document.xml"), ("pptx", "ppt/presentation.xml"), ("xlsx", "xl/workbook.xml"),
])
def test_office_files_need_one_readable_nonempty_document_part_in_real_zip(extension, part):
    entries = {"[Content_Types].xml": b"<Types/>", part: b"<document/>"}
    file = "2026." + extension
    good = office_package(entries)
    validate_upload(file, good)
    malformed = (
        b"PK\x03\x04 [Content_Types].xml " + part.encode(),
        good[:-22],  # Truncated central directory.
        office_package({**entries, part: b""}),
        office_package({part: b"<document/>"}),
        office_package({"[Content_Types].xml": b"<Types/>", "info.txt": part.encode()}),
        good.replace(part.encode(), b"x" * len(part), 1),  # Local and central names differ.
    )
    for data in malformed:
        with pytest.raises(VersionConflict):
            validate_upload(file, data)


@pytest.mark.parametrize("encoding", [
    "utf-8", "utf-8-sig", "cp932", "euc_jp", "iso2022_jp", "utf-16", "utf-16-le", "utf-16-be",
])
def test_plain_japanese_text_with_supported_encodings(encoding):
    body = "製品情報 2026\r\n価格表\t参照\n"
    validate_upload("資料.txt", body.encode(encoding))


@pytest.mark.parametrize("data", [
    b"header" * 900 + b"\x00\x02", b"A" * 4500 + b"\x07B",
    b"\xff\xfe\x00", b"\xff\xfe\x01\x00",
    b"\xef\xbb\xbf\xff", b"\x81", PDF,
])
def test_disguised_binary_in_txt_is_rejected_before_staging(data):
    cloud = Staging()
    with pytest.raises(VersionConflict):
        MaterialUploads(lambda _: cloud).prepare(LIB, "old", digest(cloud.old), "文書.txt", data)
    assert not cloud.objects
