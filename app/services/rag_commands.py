"""The web service queues replacement commands. Only the dedicated job changes the search index."""
from datetime import datetime, timedelta, timezone
import logging
import time
from uuid import uuid4

from google.api_core.exceptions import AlreadyExists
import google.auth
from google.auth.transport.requests import AuthorizedSession
from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from app.domain.rag_versions import LIBRARIES, Replacement, VersionConflict, VersionPending, digest
from app.domain.rag_diagnostics import exception_diagnostic
from app.repositories.rag_versions import COMPLETE, VersionJournal
from app.repositories.rag_worker import JOB, require_worker_ready
from app.services.rag_versions import VersionService, public


def wake_job():
    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    with AuthorizedSession(credentials) as session:
        response = session.post("https://run.googleapis.com/v2/" + JOB + ":run", json={}, timeout=12)
        response.raise_for_status()


class UnknownCommand(LookupError):
    pass


# Persist between every destructive step. Slow imports continue in fresh Job
# executions, with a bounded polling period per administrator action.
DRIVE_SECONDS = 120
POLL_SECONDS = 8
MAX_MONITORING = timedelta(hours=1)
FORWARD = {"deleted", "importing", "verify_new", "await_citation"}
ROLLBACK = {"restore_start", "restoring", "verify_old", "remove_new", "await_old_citation"}


def run_work(svc, item):
    kind, original, actor = item["kind"], item["body"], item["actor"]
    if kind in {"register", "replace"}:
        result = svc.register(Replacement.model_validate(original["request"]), original["digest"], actor,
                              command_id=item["commandId"], token=item["claimToken"],
                              allow_new=item.get("registrationProtocol") == 1)
        if kind == "register" or result["stage"] not in FORWARD | {"prepared", "deleting"}:
            return {"state": "done", "result": result}
        # Always bind to the original operator confirmation at revision zero.
        # A reclaimed worker may have committed a step before losing its lease.
        original = {"library": original["request"]["library"], "digest": result["id"], "runId": result["runId"],
                    "action": "next", "stage": "prepared", "revision": 0}
        cursor = {**original, "stage": result["stage"], "revision": result["revision"]}
    else:
        if kind != "advance" or original["action"] in {"cancel", "park", "recall"} or (
            original["action"] == "next" and original["stage"] == "prepared"
        ):
            return {"state": "done", "result": execute(svc, kind, original, actor)}
        if type(original.get("revision")) is not int or original["revision"] < 0:
            raise VersionConflict("以前の操作は段階番号を確認できません。登録済みの換版を再読込してください")
        if item.get("state") == "queued" and "cursor" not in item:
            current = svc.journal.current(original["library"])
            if current and (current["id"], current["runId"]) == (original["digest"], original["runId"]):
                stale_stage = original["stage"] != current["stage"]
                stale_revision = original["revision"] != current.get("revision", 0)
                if stale_stage or stale_revision:
                    return {"state": "done", "result": public(current)}
        cursor = item.get("cursor") or original

    restoring = original["action"] == "restore" or original["stage"] in ROLLBACK | {"restore_failed"}
    allowed = ROLLBACK if restoring else FORWARD
    if kind == "replace" or original["action"] == "continue":
        if original["stage"] not in FORWARD | {"prepared", "deleting", "import_failed"}:
            raise VersionConflict("この段階では新版の処理を再開できません")
        allowed = FORWARD | {"prepared", "deleting"}
        cursor = {**cursor, "action": "next"}
    deadline = time.monotonic() + DRIVE_SECONDS
    stop_at = item.get("monitorUntil") or (datetime.now(timezone.utc) + MAX_MONITORING)
    while True:
        try:
            result = execute(svc, "advance", cursor, actor, origin_revision=original["revision"])
        except VersionPending:
            # A pending backend operation can be observed without re-authorizing
            # deletion or retrying a previously failed import on its own.
            if cursor["stage"] not in allowed | {"import_failed", "restore_failed"}:
                raise
            job = public(svc.journal.current(cursor["library"]))
            if not job or (job["id"], job["runId"]) != (cursor["digest"], cursor["runId"]):
                raise VersionConflict("換版の実行番号を再確認してください")
            result = job
            pending = result["stage"] == cursor["stage"] and result["revision"] == cursor.get("revision")
        else:
            pending = False
        if not pending and result["stage"] not in allowed:
            return {"state": "done", "result": result}
        if datetime.now(timezone.utc) >= stop_at:
            # Keep the registered run at its last verified stage. The next
            # operator check starts another monitoring period without deleting again.
            return {"state": "done", "result": {**result, "monitoringPaused": True}}
        unchanged = (cursor["stage"], cursor.get("revision")) == (result["stage"], result["revision"])
        if not pending:
            cursor = {**original, "action": "next", "stage": result["stage"], "revision": result["revision"]}
        if time.monotonic() >= deadline:
            return {"state": "queued", "cursor": cursor, "monitorUntil": stop_at}
        if unchanged:
            time.sleep(POLL_SECONDS)


class Commands:
    def __init__(self, journal=None, wake=wake_job, require_ready=require_worker_ready):
        self.journal = journal or VersionJournal()
        self.docs = self.journal.db.collection("monitor_rag_commands")
        self.wake = wake
        self.require_ready = require_ready

    def lookup(self, key, actor):
        command_id = digest([actor, key])[:32]
        status = self.status(command_id, actor)
        return {"commandId": command_id, "state": status["state"]}

    def activity(self, actor, readonly_reason=""):
        """Recover registered runs and this administrator's outstanding commands across browsers."""
        runs = []
        parked = []
        for library in LIBRARIES:
            parked.extend(self.journal.parked(library))
            job = self.journal.current(library)
            if job:
                stage = job.get("stage") if isinstance(job, dict) else None
                if not isinstance(stage, str):
                    stage = "unknown"
                if stage not in COMPLETE and stage != "parked":
                    runs.append({"library": library, "stage": stage})

        commands = []
        pending = self.docs.where(filter=FieldFilter("state", "in", ["queued", "running"]))
        for doc in pending.stream():
            item = doc.to_dict()
            if item.get("actor") != actor:
                continue
            kind, body = item.get("kind"), item.get("body")
            if kind not in {"preview", "register", "replace", "advance"} or not isinstance(body, dict):
                continue
            request = body.get("request") if kind in {"register", "replace"} else body
            if not isinstance(request, dict):
                continue
            library = request.get("library")
            if isinstance(library, str) and library in LIBRARIES:
                commands.append({"library": library, "commandId": doc.id, "kind": kind})
        if readonly_reason:
            return {"runs": runs, "commands": commands, "parked": parked, "openLibraries": [],
                    "workerReady": False, "workerMessage": readonly_reason}
        result = {"runs": runs, "commands": commands, "parked": parked,
                  "openLibraries": self.journal.open_libraries(), "workerReady": True}
        try:
            self.require_ready()
        except VersionConflict as exc:
            result.update(workerReady=False, workerMessage=str(exc))
        return result

    def enqueue(self, kind, body, actor, key):
        ref = self.docs.document(digest([actor, key])[:32])
        record = {"kind": kind, "body": body, "actor": actor, "state": "queued",
                  "createdAt": firestore.SERVER_TIMESTAMP}
        # An accepted key remains readable across a worker outage or a release freeze.
        previous = ref.get().to_dict()
        if previous is None:
            self.require_ready()
            try:
                self.journal.enqueue_command(ref, record)
            except AlreadyExists:
                previous = ref.get().to_dict() or {}
        if previous is not None:
            if (previous.get("kind"), previous.get("body"), previous.get("actor")) != (kind, body, actor):
                raise VersionConflict("同じ操作番号が異なる入力に使用されています")
            return {"commandId": ref.id, "state": previous["state"]}
        # The command survives a failed/ambiguous Jobs.run response.
        result = {"commandId": ref.id, "state": "queued"}
        diagnostic = self._wake(ref)
        if diagnostic:
            result.update(wakePending=True, wakeDiagnostic=diagnostic)
        return result

    def _wake(self, ref):
        try:
            self.wake()
        except Exception as exc:
            diagnostic = exception_diagnostic(exc)
            # A run may already be processing despite a lost dispatch response.
            # Keep this separate from the worker's result and terminal status.
            ref.update({"wakeDiagnostic": diagnostic})
            return diagnostic

    def status(self, command_id, actor):
        item = self.docs.document(command_id).get().to_dict() or {}
        if not item or item.get("actor") != actor:
            raise UnknownCommand("この操作は見つかりません")
        state = item.get("state")
        result = {k: item[k] for k in ("state", "result", "detail", "diagnostic") if k in item}
        if state in {"queued", "running"}:
            lease = item.get("leaseUntil")
            result["canResume"] = state == "queued" or (
                isinstance(lease, datetime) and lease.tzinfo is not None and lease <= datetime.now(timezone.utc)
            )
            if result["canResume"] and item.get("wakeDiagnostic"):
                result["wakeDiagnostic"] = item["wakeDiagnostic"]
        return result

    def wake_again(self, command_id, actor):
        status = self.status(command_id, actor)
        if status.get("canResume"):
            self.require_ready()
            self._wake(self.docs.document(command_id))
            return self.status(command_id, actor)
        return status

    def run(self, ref, svc):
        token = uuid4().hex
        now = datetime.now(timezone.utc)

        @firestore.transactional
        def claim(tx):
            item = ref.get(transaction=tx).to_dict() or {}
            if item.get("state") != "queued" and not (
                item.get("state") == "running" and item.get("leaseUntil") and item["leaseUntil"] <= now
            ):
                return None
            item.setdefault("monitorUntil", now + MAX_MONITORING)
            update = {"state": "running", "token": token, "leaseUntil": now + timedelta(minutes=12),
                      "monitorUntil": item["monitorUntil"], "wakeDiagnostic": firestore.DELETE_FIELD}
            if item["kind"] in {"register", "replace"}:
                if item["state"] == "queued":
                    update["registrationProtocol"] = item["registrationProtocol"] = 1
                item["commandId"] = ref.id
                item["claimToken"] = token
            tx.update(ref, update)
            return item

        item = claim(self.journal.db.transaction())
        if item is None:
            return
        try:
            record = run_work(svc, item)
        except VersionConflict as exc:
            record = {"state": "error", "detail": str(exc), "diagnostic": exception_diagnostic(exc)}
        except Exception as exc:
            diagnostic = exception_diagnostic(exc)
            logging.getLogger(__name__).error("RAG command %s failed: %s", ref.id, diagnostic)
            record = {"state": "error", "detail": "現在の段階を再読込してください。", "diagnostic": diagnostic}

        @firestore.transactional
        def finish(tx):
            if (ref.get(transaction=tx).to_dict() or {}).get("token") != token:
                return False
            update = {**record, "token": firestore.DELETE_FIELD, "leaseUntil": firestore.DELETE_FIELD}
            if record["state"] != "queued":
                update["finishedAt"] = firestore.SERVER_TIMESTAMP
            tx.update(ref, update)
            return True
        if finish(self.journal.db.transaction()) and record["state"] == "queued":
            self._wake(ref)

    def drain(self, svc=None):
        if svc is None:
            svc = VersionService(self.journal)
        # A repeated job execution can also take over after a terminated worker.
        stale = self.docs.where(filter=FieldFilter("state", "==", "running"))
        for doc in stale.stream():
            self.run(doc.reference, svc)
        waiting = self.docs.where(filter=FieldFilter("state", "==", "queued"))
        for doc in waiting.stream():
            self.run(doc.reference, svc)


def execute(svc, kind, body, actor, *, origin_revision=None):
    if kind == "preview":
        return public(svc.preview(Replacement.model_validate(body)))
    if kind == "register":
        return svc.register(Replacement.model_validate(body["request"]), body["digest"], actor)
    if kind == "advance":
        return svc.advance(body["library"], body["digest"], body["runId"], actor, body["action"], body["stage"],
                           body.get("revision"), origin_revision=origin_revision)
    raise VersionConflict("未対応の操作です")
