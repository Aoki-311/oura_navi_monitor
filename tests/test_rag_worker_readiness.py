import pytest

from app.domain.rag_versions import VersionConflict, digest
from app.repositories.rag_worker import verify_worker
from app.services.rag_commands import Commands
from e2e.materials_worker_fixture import LocalWorkerControl
from test_rag_registration import journal
from test_rag_versions import LIB, REQ


def test_new_commands_require_a_ready_worker_and_an_open_library(journal, tmp_path):
    control = LocalWorkerControl(tmp_path / "cloud-run.json")
    wakes = []
    commands = Commands(journal, wake=lambda: wakes.append(True),
                        require_ready=lambda: verify_worker(control, control.revision))
    payload = REQ.model_dump()
    ref = commands.docs.document(digest(["operator", "one-key"])[:32])
    for state in ("missing", "reconciling", "stale", "failed", "other-image", "other-account", "other-entry", "cannot-run"):
        control.state_file.write_text(state)
        with pytest.raises(VersionConflict):
            commands.enqueue("preview", payload, "operator", "one-key")
        assert ref.get().to_dict() is None and not wakes

    control.state_file.write_text("ready")
    journal.intake(LIB.id).delete()
    with pytest.raises(VersionConflict, match="受付を停止"):
        commands.enqueue("preview", payload, "operator", "one-key")
    assert ref.get().to_dict() is None and not wakes
    journal.intake(LIB.id).set({"enabled": True})
    accepted = commands.enqueue("preview", payload, "operator", "one-key")
    assert accepted["state"] == "queued" and wakes == [True]
    control.state_file.write_text("missing")
    journal.intake(LIB.id).set({"enabled": False})
    assert commands.enqueue("preview", payload, "operator", "one-key") == accepted
    assert commands.status(accepted["commandId"], "operator")["canResume"]
    with pytest.raises(VersionConflict):
        commands.wake_again(accepted["commandId"], "operator")
    control.state_file.write_text("ready")
    assert commands.wake_again(accepted["commandId"], "operator")["state"] == "queued"
    assert len(wakes) == 2


def test_closed_intake_only_allows_advancing_the_exact_registered_replacement(journal):
    journal.intake(LIB.id).set({"enabled": False})
    job = {"id": "1" * 64, "runId": "2" * 32, "stage": "prepared"}
    body = {"library": LIB.id, "digest": job["id"], "runId": job["runId"],
            "stage": "prepared", "action": "cancel", "revision": 0}
    commands = Commands(journal, wake=lambda: None, require_ready=lambda: None)
    with pytest.raises(VersionConflict):
        commands.enqueue("advance", body, "operator", "unknown-run")
    journal.libraries.document(LIB.id).set({"job": job})
    assert commands.enqueue("advance", body, "operator", "existing-run")["state"] == "queued"
    with pytest.raises(VersionConflict):
        commands.enqueue("advance", {**body, "digest": "3"*64}, "operator", "another-digest")


def test_open_intake_preflights_before_enabling_one_library(journal, monkeypatch):
    from types import SimpleNamespace
    from app.jobs import rag_versions
    from app.repositories import rag_versions as repositories
    from app.repositories.rag_worker import JOB, WORKER_ACCOUNT

    monkeypatch.setenv("CLOUD_RUN_JOB", JOB.split("/")[-1])
    monkeypatch.setenv("CLOUD_RUN_EXECUTION", "local-acceptance")
    monkeypatch.setattr(rag_versions.requests, "get", lambda *_, **__: SimpleNamespace(
        raise_for_status=lambda: None, text=WORKER_ACCOUNT))
    monkeypatch.setattr(repositories, "VersionJournal", lambda: journal)
    def unavailable(library):
        assert library == LIB.id
        raise RuntimeError("source unavailable")
    monkeypatch.setattr(rag_versions, "read_only_preflight", unavailable)
    rag_versions.main(["--close-intake", LIB.id])
    with pytest.raises(RuntimeError, match="source unavailable"):
        rag_versions.main(["--open-intake", LIB.id])
    assert journal.intake(LIB.id).get().to_dict()["enabled"] is False
    monkeypatch.setattr(rag_versions, "read_only_preflight", lambda library_id=None: {"readOnly": True})
    rag_versions.main(["--preflight"])
    assert journal.intake(LIB.id).get().to_dict()["enabled"] is False
    rag_versions.main(["--open-intake", LIB.id])
    row = journal.intake(LIB.id).get().to_dict()
    assert row["enabled"] is True and row["execution"] == "local-acceptance"
