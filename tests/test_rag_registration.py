"""Run these same command/transaction scenarios against a local emulator with MONITOR_RAG_TEST_EMULATOR=1."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from google.api_core.exceptions import AlreadyExists
from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore

from app.repositories.rag_versions import VersionJournal
from app.services.rag_commands import Commands
from app.services.rag_versions import VersionService
from test_rag_versions import Cloud, LIB, REQ


@pytest.fixture
def journal(monkeypatch):
    if os.environ.get("MONITOR_RAG_TEST_EMULATOR") == "1":
        assert os.environ["FIRESTORE_EMULATOR_HOST"].split(":")[0] == "127.0.0.1"
        client = firestore.Client(project="demo-rag-reg-" + uuid4().hex[:12], credentials=AnonymousCredentials())
        return VersionJournal(db=client)

    store = {}
    def ref(path):
        def create(data):
            if path in store:
                raise AlreadyExists(path)
            store[path] = deepcopy(data)
        def update(data):
            for key, value in data.items():
                if value is firestore.DELETE_FIELD:
                    store[path].pop(key, None)
                else:
                    store[path][key] = deepcopy(value)
        child = lambda key: ref(path + "/" + key)
        return SimpleNamespace(id=path.split("/")[-1], document=child, collection=child,
                               get=lambda **_: SimpleNamespace(to_dict=lambda: deepcopy(store.get(path))),
                               create=create, set=lambda data: store.__setitem__(path, deepcopy(data)), update=update)
    tx = SimpleNamespace(**{name: (lambda doc, data, op=name: getattr(doc, op)(data)) for name in ("create", "set", "update")})
    monkeypatch.setattr(firestore, "transactional", lambda fn: fn)
    return VersionJournal(db=SimpleNamespace(collection=ref, transaction=lambda: tx))


def test_registration_redelivery_reads_its_archived_run_after_cancellation_and_new_registration(journal):
    svc = VersionService(journal, lambda _: Cloud())
    commands = Commands(journal=journal, wake=lambda: None)
    actor = "local-admin"
    plan = svc.preview(REQ)["id"]
    payload = {"request": REQ.model_dump(), "digest": plan}
    refs = []
    class LostAcknowledgement(BaseException):
        pass
    def crash_after_register(*args, **kwargs):
        svc.register(*args, **kwargs)
        raise LostAcknowledgement
    for key in ("first-register-key", "second-register-key"):
        command_id = commands.enqueue("register", payload, actor, key)["commandId"]
        ref = commands.docs.document(command_id)
        with pytest.raises(LostAcknowledgement):
            commands.run(ref, SimpleNamespace(register=crash_after_register))
        refs.append(ref)
    original = journal.current(LIB.id)
    assert all(ref.get().to_dict()["registrationRunId"] == original["runId"] for ref in refs)
    svc.advance(LIB.id, plan, original["runId"], actor, "cancel", "prepared", 0)
    fresh = commands.enqueue("register", payload, actor, "fresh-register-key")
    commands.run(commands.docs.document(fresh["commandId"]), svc)
    newer = journal.current(LIB.id)
    assert newer["runId"] != original["runId"]

    for ref in refs:
        ref.update({"leaseUntil": datetime.now(timezone.utc) - timedelta(minutes=1)})
        commands.run(ref, svc)
        result = commands.status(ref.id, actor)["result"]
        assert (result["runId"], result["stage"]) == (original["runId"], "cancelled")
    assert journal.current(LIB.id)["runId"] == newer["runId"]


def test_unbound_preupgrade_running_register_cannot_reopen_a_cancelled_run(journal):
    svc = VersionService(journal, lambda _: Cloud())
    commands = Commands(journal=journal, wake=lambda: None)
    actor = "local-admin"
    plan = svc.preview(REQ)["id"]
    original = svc.register(REQ, plan, actor)
    svc.advance(LIB.id, plan, original["runId"], actor, "cancel", "prepared", 0)
    ref = commands.docs.document("legacy-command")
    ref.create({"state": "running", "kind": "register", "actor": actor,
                "body": {"request": REQ.model_dump(), "digest": plan},
                "leaseUntil": datetime.now(timezone.utc) - timedelta(minutes=1)})
    commands.run(ref, svc)
    assert commands.status(ref.id, actor)["state"] == "error"
    latest = journal.current(LIB.id)
    assert (latest["runId"], latest["stage"]) == (original["runId"], "cancelled")


def test_delayed_first_execution_never_reopens_or_adopts_a_later_generation(journal):
    svc = VersionService(journal, lambda _: Cloud())
    commands = Commands(journal=journal, wake=lambda: None)
    actor = "local-admin"
    plan = svc.preview(REQ)["id"]
    payload = {"request": REQ.model_dump(), "digest": plan}

    def enqueue(key):
        return commands.docs.document(commands.enqueue("register", payload, actor, key)["commandId"])
    leader = enqueue("leader")
    before = enqueue("pending-without-run")
    superseded = enqueue("pending-through-two-runs")
    commands.run(leader, svc)
    original = journal.current(LIB.id)["runId"]
    during = enqueue("already-active")
    svc.advance(LIB.id, plan, original, actor, "cancel", "prepared", 0)

    commands.run(before, svc)
    assert commands.status(before.id, actor)["result"]["stage"] == "cancelled"
    assert commands.status(before.id, actor)["result"]["runId"] == original
    fresh = enqueue("explicit-after-cancel")
    commands.run(fresh, svc)
    newer = journal.current(LIB.id)["runId"]
    assert newer != original
    commands.run(during, svc)
    assert commands.status(during.id, actor)["result"]["runId"] == original
    commands.run(superseded, svc)
    assert commands.status(superseded.id, actor)["state"] == "error"
    assert journal.current(LIB.id)["runId"] == newer
