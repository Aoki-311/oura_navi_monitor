from datetime import datetime, timedelta, timezone

from app.domain.rag_versions import VersionPending
from app.services import rag_commands as commands
from app.services.rag_versions import public


class ScriptedService:
    def __init__(self, stage, transitions):
        self.journal = self
        self.job = {"id": "plan", "runId": "run", "revision": 1, "stage": stage, "request": {"library": "library"},
                    "old": {"row": {"structData": {}}}, "new": {"row": {"structData": {}}}}
        self.transitions = iter(transitions)

    def current(self, library):
        assert library == "library"
        return self.job

    def advance(self, library, digest, run, actor, action, stage, revision, *, origin_revision=None):
        assert (library, digest, run, actor) == ("library", "plan", "run", "admin")
        assert (stage, revision) == (self.job["stage"], self.job["revision"])
        expected, outcome = next(self.transitions)
        assert expected == action
        if isinstance(outcome, Exception):
            raise outcome
        if stage != outcome:
            self.job.update(stage=outcome, revision=revision + 1)
        return public(self.job)


def item(stage, action="next"):
    return {"kind": "advance", "state": "queued", "actor": "admin",
            "body": {"library": "library", "digest": "plan", "runId": "run", "revision": 1,
                     "stage": stage, "action": action}}


def test_confirmation_boundary_and_new_job_execution_resume_without_delete(monkeypatch):
    saved = item("prepared")
    svc = ScriptedService("prepared", [("next", "deleting"), ("next", "deleted"), ("next", "importing"),
                                      ("next", "import_failed")])
    assert commands.run_work(svc, saved)["result"]["stage"] == "deleting"
    confirm = item("deleting")
    confirm["body"]["revision"] = 2
    monkeypatch.setattr(commands, "DRIVE_SECONDS", 0)
    continuation = commands.run_work(svc, confirm)
    assert continuation["state"] == "queued" and continuation["cursor"]["stage"] == "deleted"
    monkeypatch.setattr(commands, "DRIVE_SECONDS", 120)
    end = commands.run_work(svc, {**confirm, **continuation})
    assert (end["state"], end["result"]["stage"]) == ("done", "import_failed")


def test_pending_restore_never_becomes_a_retry_of_the_new_version(monkeypatch):
    monkeypatch.setattr(commands, "POLL_SECONDS", 0)
    svc = ScriptedService("import_failed", [("restore", VersionPending("busy")), ("restore", "restore_start"),
                                            ("next", "restoring"), ("next", "restore_failed")])
    assert commands.run_work(svc, item("import_failed", "restore"))["result"]["stage"] == "restore_failed"
    retry = item("restore_failed")
    retry["body"]["revision"] = svc.job["revision"]
    svc.transitions = iter([("next","restoring"), ("next","verify_old"), ("next","remove_new"), ("next","restored")])
    assert commands.run_work(svc, retry)["result"]["stage"] == "restored"


def test_redelivery_of_an_obsolete_revision_does_not_start_a_new_cycle():
    stale = item("import_failed")
    svc = ScriptedService("import_failed", [])
    svc.job["revision"] = 7
    assert commands.run_work(svc, stale)["result"]["revision"] == 7


def test_long_index_wait_preserves_the_stage_for_another_check():
    command = item("verify_new")
    command["monitorUntil"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    svc = ScriptedService("verify_new", [("next", "verify_new")])
    result = commands.run_work(svc, command)["result"]
    assert result["monitoringPaused"] and result["stage"] == "verify_new"
