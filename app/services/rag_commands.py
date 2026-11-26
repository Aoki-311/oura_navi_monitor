"""Only the dedicated job talks to Search. The web service queues admin actions."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from google.api_core.exceptions import AlreadyExists
import google.auth
from google.auth.transport.requests import AuthorizedSession
from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from app.domain.rag_versions import Replacement, VersionConflict, digest
from app.repositories.rag_versions import VersionJournal
from app.services.rag_versions import VersionService, public

JOB = "projects/lcs-developer-483404/locations/us-central1/jobs/oura-navi-monitor-rag-versions"


def wake_job():
    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    with AuthorizedSession(credentials) as session:
        response = session.post("https://run.googleapis.com/v2/" + JOB + ":run", json={}, timeout=12)
        response.raise_for_status()


class UnknownCommand(LookupError):
    pass


class Commands:
    def __init__(self, journal=None, wake=wake_job):
        self.journal = journal or VersionJournal()
        self.docs = self.journal.db.collection("monitor_rag_commands")
        self.wake = wake

    def lookup(self, key, actor):
        command_id = digest([actor, key])[:32]
        status = self.status(command_id, actor)
        return {"commandId": command_id, "state": status["state"]}

    def enqueue(self, kind, body, actor, key):
        ref = self.docs.document(digest([actor, key])[:32])
        try:
            ref.create({"kind": kind, "body": body, "actor": actor, "state": "queued",
                        "createdAt": firestore.SERVER_TIMESTAMP})
        except AlreadyExists:
            previous = ref.get().to_dict() or {}
            if (previous.get("kind"), previous.get("body"), previous.get("actor")) != (kind, body, actor):
                raise VersionConflict("同じ操作番号が異なる入力に使用されています")
            return {"commandId": ref.id, "state": previous["state"]}
        # The command survives a failed/ambiguous Jobs.run response.
        result = {"commandId": ref.id, "state": "queued"}
        try:
            self.wake()
        except Exception:
            result["wakePending"] = True
        return result

    def status(self, command_id, actor):
        item = self.docs.document(command_id).get().to_dict() or {}
        if not item or item.get("actor") != actor:
            raise UnknownCommand("この操作は見つかりません")
        return {k: item[k] for k in ("state", "result", "detail") if k in item}

    def wake_again(self, command_id, actor):
        status = self.status(command_id, actor)
        if status["state"] in {"queued", "running"}:
            self.wake()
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
            tx.update(ref, {"state": "running", "token": token, "leaseUntil": now + timedelta(minutes=12)})
            return item

        item = claim(self.journal.db.transaction())
        if item is None:
            return
        try:
            result = execute(svc, item["kind"], item["body"], item["actor"])
            record = {"state": "done", "result": result}
        except VersionConflict as exc:
            record = {"state": "error", "detail": str(exc)}
        except Exception:
            import logging
            logging.getLogger(__name__).exception("RAG command %s failed", ref.id)
            record = {"state": "error", "detail": "クラウドの応答を確認できません。現在の段階を再読込してください"}

        @firestore.transactional
        def finish(tx):
            if (ref.get(transaction=tx).to_dict() or {}).get("token") == token:
                tx.update(ref, {**record, "finishedAt": firestore.SERVER_TIMESTAMP})
        finish(self.journal.db.transaction())

    def drain(self):
        svc = VersionService(self.journal)
        # A repeated job execution can also take over after a terminated worker.
        stale = self.docs.where(filter=FieldFilter("state", "==", "running"))
        for doc in stale.stream():
            self.run(doc.reference, svc)
        waiting = self.docs.where(filter=FieldFilter("state", "==", "queued"))
        for doc in waiting.stream():
            self.run(doc.reference, svc)


def execute(svc, kind, body, actor):
    if kind == "preview":
        return public(svc.preview(Replacement.model_validate(body)))
    if kind == "register":
        return svc.register(Replacement.model_validate(body["request"]), body["digest"], actor)
    if kind == "advance":
        return svc.advance(body["library"], body["digest"], body["runId"], actor, body["action"], body["stage"])
    raise VersionConflict("未対応の操作です")
