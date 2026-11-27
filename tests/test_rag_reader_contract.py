from copy import deepcopy
from hashlib import sha256
import json

import pytest

from app.domain.production_rag.registry import production_registry
from app.domain.rag_versions import LIBRARIES, Replacement, VersionConflict, ownership_status, single_document
from app.repositories.rag_reader import BASE, NAMESPACE, READER_IMAGE, SERVICE, verify_serving_reader
from app.repositories.rag_versions import VertexLibrary
from test_rag_versions import LIB, REQ, row


def test_only_production_targets_are_accepted():
    assert {lib.alias for lib in LIBRARIES.values()} == {"rag1", "rag2", "rag3", "rag4"}
    for target in ("misw-product-base_1795660923957", "lcs-product-base_1791123104751", "other"):
        with pytest.raises(ValueError):
            Replacement(**{**REQ.model_dump(), "library": target})


def test_valid_unresolved_and_resolved_ownership_are_distinct():
    doc = row("version-26")
    assert ownership_status(LIB.validate_document(doc, doc["id"])) == "unresolved"
    env = doc["structData"]["source_ownership"]
    identity = production_registry().identities["MS-FR201B"].model_dump(mode="json", exclude_defaults=True)
    env.update(owner={"identity": identity, "role": "owner", "confidence": 1, "basis": "governed registry"},
               resolution_status="resolved", confidence=1)
    assert ownership_status(LIB.validate_document(doc, doc["id"])) == "resolved"
    bad = deepcopy(doc)
    bad["structData"]["source_ownership"]["owner"]["identity"]["official_name"] = "another product"
    with pytest.raises(VersionConflict): LIB.validate_document(bad, doc["id"])
    doc["structData"]["applicable_product_codes"] = ["a different product code"]
    with pytest.raises(VersionConflict): LIB.validate_document(doc, doc["id"])


@pytest.mark.parametrize("field", ["source_id", "doc_id", "uri", "source_scope", "title", "document_linkage_scope"])
def test_manifest_and_provenance_must_describe_same_document(field):
    doc = row("version-26")
    doc["structData"]["source_ownership"]["provenance"][field] = "wrong"
    for old in (True, False):
        with pytest.raises(VersionConflict): LIB.validate_document(doc, doc["id"], allow_legacy=old)


def test_missing_and_reviewed_previous_registry_can_only_restore_old():
    doc = row("version-25")
    env = doc["structData"].pop("source_ownership")
    assert ownership_status(LIB.validate_document(doc, doc["id"], allow_legacy=True)) == "legacy_missing"
    with pytest.raises(VersionConflict): LIB.validate_document(doc, doc["id"])
    doc["structData"]["source_ownership"] = env
    env["registry_ref"] = production_registry(historical=True).snapshot.model_dump(mode="json")
    assert ownership_status(LIB.validate_document(doc, doc["id"], allow_legacy=True)) == "legacy_registry"
    with pytest.raises(VersionConflict): LIB.validate_document(doc, doc["id"])
    env["registry_ref"]["crosswalk_sha256"] = "b"*64
    with pytest.raises(VersionConflict): LIB.validate_document(doc, doc["id"], allow_legacy=True)


@pytest.mark.parametrize("corrupt", [None, [], "text", {"schema_version": "new_schema"}])
def test_corrupt_declared_ownership_is_not_legacy(corrupt):
    doc = row("version-25")
    doc["structData"]["source_ownership"] = corrupt
    with pytest.raises(VersionConflict): LIB.validate_document(doc, doc["id"], allow_legacy=True)


def test_manifest_cannot_mask_id_or_supply_unsupported_mime():
    for raw in (b'{"id":"a","id":"b"}', b'{"structData":{"x":1,"x":2}}', b'{"v":Infinity}', b'\xff'):
        with pytest.raises(VersionConflict): single_document(raw)
    doc = row("old")
    doc["content"]["mimeType"] = "text/plain"
    with pytest.raises(VersionConflict): LIB.validate_document(doc, "old", allow_legacy=True)


class Response:
    def __init__(self, value): self.value = value
    def json(self): return self.value
    def raise_for_status(self): pass


class ReaderAPI:
    def __init__(self):
        self.names = ["lcs-rag-app-001-a", "lcs-rag-app-002-b"]
        env = {"SEARCH_RESOURCE_PROJECT_ID": "lcs-general", "SEARCH_RESOURCE_PROJECT_NUMBER": "944550244370",
               "SEARCH_BRANCH": "default_branch", "SEARCH_LOCATION": "global"}
        for lib in LIBRARIES.values():
            env[lib.alias.upper()+"_DATA_STORE_ID"] = lib.id
            env[lib.alias.upper()+"_SERVING_CONFIG_ID"] = "default_config"
        self.traffic = [{"percent": 25, "revisionName": self.names[0]}, {"percent": 75, "revisionName": self.names[1]},
                        {"tag": "retired", "revisionName": "lcs-rag-app-offline"}]
        self.service = {"metadata": {"name": SERVICE, "namespace": NAMESPACE, "generation": 3},
                        "status": {"observedGeneration": 3, "conditions": [{"type": "Ready", "status": "True"}],
                                   "traffic": self.traffic}}
        self.revisions = {name: {"metadata": {"name": name, "namespace": NAMESPACE},
                                 "spec": {"containers": [{"env": [{"name": k, "value": v} for k, v in env.items()]}]},
                                 "status": {"imageDigest": READER_IMAGE}} for name in self.names}

    def get(self, url, timeout):
        if url == f"{BASE}/services/{SERVICE}": return Response(self.service)
        assert url.startswith(f"{BASE}/revisions/")
        return Response(self.revisions[url.rsplit("/", 1)[1]])


def test_predelete_checks_all_traffic_image_and_exact_store_bindings():
    http = ReaderAPI()
    assert verify_serving_reader(LIB, http=http)["revisions"] == http.names
    http.revisions[http.names[1]]["status"]["imageDigest"] += "different"
    with pytest.raises(VersionConflict): verify_serving_reader(LIB, http=http)
    http = ReaderAPI()
    http.revisions[http.names[0]]["spec"]["containers"][0]["env"][4]["value"] = "other"
    with pytest.raises(VersionConflict): verify_serving_reader(LIB, http=http)
    http = ReaderAPI()
    http.traffic[1]["percent"] = 10
    with pytest.raises(VersionConflict): verify_serving_reader(LIB, http=http)


def test_supplied_source_checksum_reads_the_pinned_generation_and_closes_stream():
    doc = row("new")
    source_bytes = b"part1part2"
    doc["structData"]["content_sha256"] = sha256(source_bytes).hexdigest()
    cloud = VertexLibrary(LIB)
    cloud.asset = lambda _: {"size": "12", "generation": "27", "crc32c": "xx"}

    class Body:
        closed = False
        def __enter__(self): return self
        def __exit__(self, *args): self.closed = True
        def iter_content(self, chunk_size): return iter([source_bytes[:5], source_bytes[5:]])
    body = Body()
    def blob(uri, **opts):
        if uri == doc['content']['uri']:
            assert opts == {"alt": "media", "generation": "27", "stream": True}
            return body
        assert opts == {"alt": "media", "generation": "27"}
        from types import SimpleNamespace
        return SimpleNamespace(content=json.dumps(doc).encode())
    cloud._blob = blob
    assert cloud.manifest(REQ.new_manifest, "new")["row"] == doc
    assert body.closed
    doc["structData"]["content_sha256"] = "0"*64
    with pytest.raises(VersionConflict): cloud.manifest(REQ.new_manifest, "new")
