from types import SimpleNamespace

from google.api_core.exceptions import AlreadyExists
import pytest
from app.domain.rag_versions import VersionConflict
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

            def update(self, value):
                records[key].update(value)
        return Doc()


def test_ambiguous_job_dispatch_survives_reload_and_duplicate_submit():
    docs, hits = MemoryDocs(), []
    def wake():
        hits.append(True)
        raise ConnectionError("lost response")
    journal = SimpleNamespace(db=SimpleNamespace(collection=lambda _: docs),
                              enqueue_command=lambda ref, value: ref.create(value))
    commands = Commands(journal=journal, wake=wake, require_ready=lambda: None)
    key = "example-command-0001"
    first = commands.enqueue("preview", {"old":"a"}, "one", key)
    assert first["wakePending"]
    assert first["wakeDiagnostic"] == {"category": "temporary"}
    assert commands.status(first["commandId"], "one")["wakeDiagnostic"] == first["wakeDiagnostic"]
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
