from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from google.api_core.exceptions import AlreadyExists

from app.repositories.user_directory import UserDirectoryRepository
from app.security.management_refs import ManagementRefs, management_key
from app.settings import Settings


class Configuration:
    def __init__(self):
        self.value = None
        self.lock = Lock()
        self.readers = Barrier(2)
        self.created = 0

    def collection(self, name):
        assert name == "monitor_web_configuration"
        return self

    def document(self, name):
        assert name == "management_refs_v1"
        return self

    def get(self):
        value = self.value
        if value is None:
            self.readers.wait(timeout=5)
        return SimpleNamespace(exists=value is not None, to_dict=lambda: value)

    def create(self, data):
        with self.lock:
            if self.value is not None:
                raise AlreadyExists("configuration already exists")
            self.created += 1
            self.value = data


def test_first_access_converges_across_workers_and_restart():
    storage = Configuration()
    def worker():
        directory = UserDirectoryRepository(Settings(_env_file=None), client=storage)
        # Separate Cloud Run processes do not share Python 3.11's process-wide
        # cached_property lock. Exercise the underlying initializer concurrently.
        initialize = UserDirectoryRepository.management_reference_key.func
        return ManagementRefs(initialize(directory), "admin@example.com")
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(worker)
        second = pool.submit(worker)
        first_ref = first.result().encode("immutable-row")
        assert second.result().resolve(first_ref) == "immutable-row"
    assert storage.created == 1
    assert worker().encode("immutable-row") == first_ref
    assert b"immutable-row" not in repr(storage.value).encode()


def test_corrupt_key_fails_closed_without_overwriting_configuration():
    storage = Configuration()
    storage.value = {"key": "not-a-key"}
    directory = UserDirectoryRepository(Settings(_env_file=None), client=storage)
    with pytest.raises(HTTPException) as exc:
        management_key(directory)
    assert exc.value.status_code == 503 and storage.created == 0
