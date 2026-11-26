from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

from google.api_core.exceptions import AlreadyExists
import pytest
from app.domain.rag_versions import VersionConflict
from app.jobs.rag_reader_receipt import validate
from app.services.rag_commands import Commands, UnknownCommand


class MemoryDocs:
    def __init__(self):
        self.records = {}

    def document(self, key):
        records = self.records

        class Doc:
            id = key

            def create(self, value):
                if key in records:
                    raise AlreadyExists("conflict")
                records[key] = value

            def get(self):
                return SimpleNamespace(to_dict=lambda: records.get(key))
        return Doc()


def test_ambiguous_job_dispatch_survives_reload_and_duplicate_submit():
    docs, hits = MemoryDocs(), []
    def wake():
        hits.append(True)
        raise ConnectionError("lost response")
    journal = SimpleNamespace(db=SimpleNamespace(collection=lambda _: docs))
    commands = Commands(journal=journal, wake=wake)
    key = "example-command-0001"
    first = commands.enqueue("preview", {"old":"a"}, "one", key)
    assert first["wakePending"]
    retry = commands.enqueue("preview", {"old":"a"}, "one", key)
    assert first["commandId"] == retry["commandId"]
    assert len(hits) == len(docs.records) == 1
    with pytest.raises(VersionConflict):
        commands.enqueue("preview", {"old":"b"}, "one", key)
    with pytest.raises(UnknownCommand):
        commands.status(first["commandId"], "two")
    with pytest.raises(UnknownCommand):
        commands.lookup(key, "two")
    assert commands.lookup(key, "one") == retry


def test_reader_receipt_requires_released_catalog_and_run_specific_quote():
    def row(doc):
        return {"id": doc, "content": {"uri": "gs://misw_rag_source/01_Product_base/" + doc, "mimeType": "application/pdf"},
                "structData": {"title": doc, "url": "https://365terumo.sharepoint.com/sites/Teams-02164/Shared Documents/General/Oura navi作業用フォルダ/MISW_RAG_検証/01_Product_base/" + doc}}
    old, new = row("v1"), row("v2")
    proof = {"library":"misw-product-base_1795660923957", "revision":"lcs-rag-app-010-testable",
             "service":"lcs-rag-app", "planDigest":"a"*64,
             "validUntil":(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat(),
             "old":old, "new":new}
    catalog = "\n".join(json.dumps(r) for r in (old, new))
    assert validate(proof, catalog)["readerCompatible"]
    with pytest.raises(VersionConflict):
        validate(proof, json.dumps(old))
    with pytest.raises(VersionConflict):
        validate({**proof,"service":"oura-navi-test"}, catalog)
    with pytest.raises(VersionConflict):
        validate({**proof,"newCitation":{"requestId":"e"}}, catalog)
