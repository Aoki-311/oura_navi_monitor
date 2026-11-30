from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from app.repositories.export_jobs import ExportJobRepository
from app.settings import Settings


class _Snapshot:
    def __init__(self, reference: "_DocumentReference") -> None:
        self.reference = reference
        self.update_time = None

    @property
    def exists(self) -> bool:
        return self.reference.document_id in self.reference.store

    def to_dict(self) -> dict[str, Any] | None:
        value = self.reference.store.get(self.reference.document_id)
        return dict(value) if value is not None else None


class _DocumentReference:
    def __init__(self, store: dict[str, dict[str, Any]], document_id: str) -> None:
        self.store = store
        self.document_id = document_id

    def get(self, *, transaction: Any | None = None) -> _Snapshot:
        del transaction
        return _Snapshot(self)

    def set(self, payload: dict[str, Any]) -> None:
        self.store[self.document_id] = dict(payload)

    def delete(self, *, option=None) -> None:
        self.store.pop(self.document_id, None)


class _Collection:
    def __init__(self, store: dict[str, dict[str, Any]]) -> None:
        self.store = store

    def document(self, document_id: str) -> _DocumentReference:
        return _DocumentReference(self.store, document_id)


class _Transaction:
    @staticmethod
    def create(reference, payload):
        assert not reference.get().exists
        reference.set(payload)

    @staticmethod
    def set(reference: _DocumentReference, payload: dict[str, Any]) -> None:
        reference.set(payload)


class _Client:
    def __init__(self) -> None:
        self.store: dict[str, dict[str, Any]] = {}

    def collection(self, _name: str) -> _Collection:
        return _Collection(self.store)

    @staticmethod
    def write_option(**kwargs):
        return kwargs

    @staticmethod
    def transaction() -> _Transaction:
        return _Transaction()


@pytest.fixture(autouse=True)
def _execute_transaction_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.repositories.export_jobs.firestore.transactional",
        lambda function: function,
    )


def test_idempotent_export_keeps_live_job_and_issues_a_new_receipt_after_expiry() -> None:
    client = _Client()
    repository = ExportJobRepository(
        Settings(monitor_project_id="test-project"),
        client=client,
    )
    now = datetime.now(timezone.utc)
    first = {
        "job_id": "export_same",
        "filename": "first.csv",
        "expires_at": now + timedelta(hours=1),
    }
    competing = {
        "job_id": "export_other",
        "filename": "competing.csv",
        "expires_at": now + timedelta(hours=1),
    }

    assert repository.put_idempotent(first, retry_id="shared_key")["filename"] == "first.csv"
    assert repository.put_idempotent(competing, retry_id="shared_key")["filename"] == "first.csv"
    assert repository.get("export_same")["filename"] == "first.csv"

    client.store["export_same"]["expires_at"] = now - timedelta(seconds=1)
    assert repository.put_idempotent(competing, retry_id="shared_key")["filename"] == "competing.csv"
    assert repository.get("export_same")["filename"] == "first.csv"
    assert repository.get("export_other")["filename"] == "competing.csv"

    repository.delete("export_same")
    assert repository.get("export_same") is None



def test_expiration_scan_cannot_delete_a_job_recreated_during_cleanup():
    from google.api_core.exceptions import FailedPrecondition
    from types import SimpleNamespace

    generations = {"expired": 1, "replaced": 1}

    class Reference:
        def __init__(self, key):
            self.key = key

        def delete(self, *, option):
            if generations.get(self.key) != option:
                raise FailedPrecondition("changed since query")
            del generations[self.key]

    class Query:
        def where(self, *, filter):
            return self

        def limit(self, limit):
            return self

        def stream(self):
            expired_snapshots = [
                SimpleNamespace(reference=Reference(key), update_time=generation, to_dict=lambda: {})
                for key, generation in generations.items()
            ]
            generations["replaced"] = 2
            return iter(expired_snapshots)

    client = SimpleNamespace(collection=lambda _: Query(), write_option=lambda last_update_time: last_update_time)
    assert ExportJobRepository(Settings(), client=client).cleanup_expired() == 1
    assert generations == {"replaced": 2}


def test_content_is_separate_and_a_competing_upload_cannot_overwrite_the_winner():
    class Files:
        def __init__(self):
            self.objects = {}
            self.sequence = 0

        def write(self, job_id, data):
            self.sequence += 1
            name = f"{job_id}/{self.sequence}"
            self.objects[name] = data
            return {"name": name, "generation": str(self.sequence), "size": len(data)}

        def delete(self, file):
            self.objects.pop(file["name"])

    files = Files()
    client = _Client()
    repo = ExportJobRepository(Settings(), client=client, files=files)
    initial = {"job_id": "export_test", "content": "初", "expires_at": datetime.now(timezone.utc) + timedelta(hours=1)}
    saved = repo.put_idempotent(initial, retry_id="shared_key")
    assert "content" not in repo.get("export_test")
    assert saved["file"]["size"] == len("初".encode())
    assert repo.put_idempotent({**initial, "job_id": "export_other", "content": "競合"}, retry_id="shared_key") == saved
    assert list(files.objects.values()) == ["初".encode()]
    repo.delete("export_test")
    assert files.objects == {}
    assert repo.get("export_test") is None


def test_storage_misconfiguration_is_local_to_file_operations():
    from app.repositories.export_files import ExportFiles, ExportStorageUnavailable

    with pytest.raises(ValueError):
        Settings(monitor_export_bucket="misw_rag_source")
    with pytest.raises(ExportStorageUnavailable):
        ExportFiles("").write("export_test", b"test")

def test_one_retry_key_keeps_live_receipt_and_never_reuses_a_download_after_expiration():
    client = _Client()
    repo = ExportJobRepository(Settings(monitor_project_id="test-project"), client=client)
    now = repo.now()
    retry_id = "export_" + "0" * 40
    legacy = {"job_id": retry_id, "expires_at": now + timedelta(hours=1), "kind": "overview_users"}
    client.store[retry_id] = legacy.copy()
    first = {**legacy, "job_id": "export_" + "1" * 40}
    second = {**legacy, "job_id": "export_" + "2" * 40}
    assert repo.get_for_retry(retry_id) == legacy
    assert repo.put_idempotent(first, retry_id=retry_id) == legacy
    client.store[retry_id]["expires_at"] = now - timedelta(seconds=1)
    assert repo.put_idempotent(first, retry_id=retry_id) == first
    assert "job_id" not in repo.get(retry_id)
    assert repo.put_idempotent(second, retry_id=retry_id) == first
    assert repo.get(second["job_id"]) is None
    client.store[first["job_id"]]["expires_at"] = now - timedelta(seconds=1)
    assert repo.put_idempotent(second, retry_id=retry_id) == second
    assert repo.get_for_retry(retry_id) == second
    assert repo.is_expired(repo.get(first["job_id"]))
    repo.delete(first["job_id"])
    assert repo.get_for_retry(retry_id) == second
