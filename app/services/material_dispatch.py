"""Fence Cloud Run launch attempts in the same generation-conditional business receipt."""
from math import isfinite
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from app.domain.rag_versions import digest
from app.services.material_upload_batches import UploadIssue


READY_TOKEN = "received"
# A run request has a 15s HTTP timeout. A successfully queued container has a
# longer startup allowance. Worker recovery also waits out the 600s data lease.
RESUME_AFTER = {"starting": 60, "uncertain": 60, "accepted": 300, "running": 660, "failed": 0}
HEARTBEAT_SECONDS = 30
REASONS = {
    "permission": "処理を開始する権限がありません。管理者が権限を確認した後、この受付から再開してください。",
    "configuration": "処理サービスの設定を確認できません。管理者が設定を確認した後、この受付から再開してください。",
    "temporarily_unavailable": "処理サービスを利用できません。少し時間をおいて、この受付から再開してください。",
    "unknown_ack": "開始依頼の応答を確認できません。処理の状況が届くまでお待ちください。",
    "worker_stopped": "保存した進捗から再開できます。",
}


class DispatchSuperseded(Exception):
    """A late execution has no authority to advance this receipt."""


def dispatch_args(module, library_id, owner, batch_id, token):
    """The accepted Cloud Run override and its release-time proof use the same argument contract."""
    return ["-m", module, "--library", library_id, "--owner", owner, "--batch", str(UUID(str(batch_id))),
            "--dispatch-token", str(UUID(str(token)))]


def validate_dispatch(record):
    launch = record.get("dispatch")
    if launch is None:
        return
    if (not isinstance(launch, dict) or launch.get("state") not in RESUME_AFTER
            or str(UUID(launch["token"])) != launch["token"] or not isfinite(launch["updated"])
            or launch.get("reason", "") not in {"", *REASONS}
            or (launch["state"] == "running" and not launch.get("execution"))):
        raise ValueError("invalid dispatch receipt")


def terminal_binding(record):
    # Old releases preserve unknown fields on later writes, including restoration.
    # Bind the winner to the actual business result, ignoring only dispatch metadata and the save timestamp.
    return digest({key: value for key, value in record.items() if key not in {"completedDispatch", "dispatch", "updatedAt"}})


def retain_terminal_dispatch(record, state):
    """Retain the winning execution in the same conditional write as business completion."""
    if state not in {"completed", "restored"}:
        record.pop("completedDispatch", None)
    if state in {"completed", "restored", "failed", "reviewing_metadata"}:
        launch = record.pop("dispatch", None)
        if launch and state in {"completed", "restored"}:
            if launch.get("state") == "running" and launch.get("execution"):
                record["completedDispatch"] = {**launch, "receiptDigest": terminal_binding(record)}
            else:
                record.pop("completedDispatch", None)


def dispatch_view(record, now):
    launch = record.get("dispatch")
    if not launch:
        return {"state": "received", "reason": "", "reasonCode": "", "canResume": True, "token": READY_TOKEN}
    state = launch["state"]
    expired = now - launch["updated"] >= RESUME_AFTER[state]
    reason = REASONS.get(launch.get("reason"), "")
    if expired and state != "failed":
        reason = ("処理の進捗がしばらく届いていません。この受付から再開できます。" if state == "running"
                  else "処理の開始を確認できません。この受付から再開できます。")
    return {"state": state, "reason": reason, "reasonCode": launch.get("reason", ""), "canResume": expired, "token": launch["token"]}


def require_dispatch_worker(record, worker):
    launch = record.get("dispatch")
    if worker is None:
        if launch:
            raise DispatchSuperseded
    elif (not launch or launch["token"] != worker[0] or launch["state"] != "running"
          or launch.get("execution") != worker[1]):
        raise DispatchSuperseded


class DispatchReceipts:
    """Services supply their existing scoped read/write/public receipt operations."""

    def _change_dispatch(self, lib, actor, key, change):
        with self.dispatch_context(lib, actor, key) as (read, write, present):
            for _ in range(8):
                record, version = read()
                if record is None:
                    raise UploadIssue(404, "保存済みの受付が見つかりません。")
                before = present(record)
                if "dispatch" not in before:
                    return before, False
                if not change(record, before["dispatch"]):
                    return before, False
                if write(record, version):
                    return present(record), True
        raise UploadIssue(503, "受付の更新が重なっています。状況を再確認してください。")

    def reserve_dispatch(self, lib, actor, key, expected):
        def reserve(record, visible):
            if visible["token"] != expected or not visible["canResume"]:
                return False
            record["dispatch"] = {"state": "starting", "token": str(uuid4()), "updated": self.clock()}
            return True
        return self._change_dispatch(lib, actor, key, reserve)

    def dispatch_result(self, lib, actor, key, token, state, reason=""):
        def finish(record, visible):
            if visible["token"] != token or visible["state"] != "starting":
                return False  # The worker can check in before the web caller receives :run.
            record["dispatch"].update(state=state, reason=reason, updated=self.clock())
            return True
        return self._change_dispatch(lib, actor, key, finish)[0]

    def adopt_legacy_worker(self, lib, actor, key, execution):
        # Old overrides lack a launch token. A real Cloud Run execution may
        # claim an unclaimed legacy receipt, never an existing launch attempt.
        token = str(uuid5(NAMESPACE_URL, f"monitor/{lib.id}/{actor.digest}/{key}/{execution}"))

        def adopt(record, visible):
            if visible["token"] == token:
                return False
            if visible["state"] != "received":
                raise DispatchSuperseded
            record["dispatch"] = {"state": "running", "token": token, "execution": execution,
                                  "updated": self.clock()}
            return True
        self._change_dispatch(lib, actor, key, adopt)
        return token

    def worker_dispatch(self, lib, actor, key, token, execution):
        def check_in(record, visible):
            if visible["token"] != token or visible["state"] == "failed":
                raise DispatchSuperseded
            launch = record["dispatch"]
            if launch.get("execution") and launch["execution"] != execution:
                raise DispatchSuperseded
            if launch["state"] == "running" and self.clock() - launch["updated"] < HEARTBEAT_SECONDS:
                return False
            launch.update(state="running", reason="", execution=execution, updated=self.clock())
            return True
        return self._change_dispatch(lib, actor, key, check_in)[0]

    def worker_interrupted(self, lib, actor, key, token, execution):
        def interrupted(record, visible):
            if (visible["token"] != token or visible["state"] != "running"
                    or record["dispatch"]["execution"] != execution):
                return False
            record["dispatch"].update(state="failed", reason="worker_stopped", updated=self.clock())
            return True
        return self._change_dispatch(lib, actor, key, interrupted)[0]
