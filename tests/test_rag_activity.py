from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.domain.rag_versions import LIBRARIES
from app.services.rag_commands import Commands


def test_recovery_lists_active_production_runs_and_only_own_pending_receipts():
    libraries = list(LIBRARIES)
    owner, other = "owner@example.invalid", "other@example.invalid"
    def command(key, actor, state, kind, body):
        return SimpleNamespace(id=key, to_dict=lambda: {
            "actor": actor, "state": state, "kind": kind, "body": body,
        })
    items = [
        command("advance", owner, "running", "advance", {"library": libraries[1]}),
        command("register", owner, "queued", "register", {"request": {"library": libraries[0]}}),
        command("replace", owner, "running", "replace", {"request": {"library": libraries[2]}}),
        command("closed", owner, "done", "advance", {"library": libraries[0]}),
        command("someone-else", other, "queued", "advance", {"library": libraries[0]}),
        command("retired", owner, "queued", "advance", {"library": "retired-library"}),
        command("incomplete", owner, "queued", "register", {}),
    ]

    def where(*, filter):
        assert filter.field_path == "state" and filter.op_string == "in"
        return SimpleNamespace(stream=lambda: (item for item in items if item.to_dict()["state"] in filter.value))

    stages = {libraries[0]: {"stage": "completed"}, libraries[1]: {"stage": "import_failed"}}
    docs = SimpleNamespace(where=where)
    journal = SimpleNamespace(db=SimpleNamespace(collection=lambda _: docs), current=stages.get, parked=lambda _: [], open_libraries=lambda: libraries[:1])
    svc = Commands(journal=journal, require_ready=lambda: None)
    assert svc.activity(owner) == {
        "workerReady": True, "runs": [{"library": libraries[1], "stage": "import_failed"}],
        "openLibraries": libraries[:1], "parked": [], "commands": [
            {"library": libraries[1], "commandId": "advance", "kind": "advance"},
            {"library": libraries[0], "commandId": "register", "kind": "register"},
            {"library": libraries[2], "commandId": "replace", "kind": "replace"},
        ],
    }
    from app.domain.rag_versions import VersionConflict
    def missing():
        raise VersionConflict("資料管理 Job の準備中です")
    svc.require_ready = missing
    unavailable = svc.activity(owner)
    assert not unavailable["workerReady"] and unavailable["workerMessage"] == "資料管理 Job の準備中です"
    assert unavailable["runs"]  # Existing work stays visible while the worker is down.
    readonly = svc.activity(owner, "履歴のみ表示します。")
    assert readonly["commands"] == unavailable["commands"] and readonly["runs"] == unavailable["runs"]
    assert not readonly["workerReady"] and not readonly["openLibraries"]
    assert readonly["workerMessage"] == "履歴のみ表示します。"


def test_status_is_read_only_and_resuming_never_wakes_an_active_worker():
    item = {"actor": "owner", "state": "running"}
    snapshot = SimpleNamespace(to_dict=lambda: item)
    docs = SimpleNamespace(document=lambda _: SimpleNamespace(get=lambda: snapshot))
    wake = []
    svc = Commands(journal=SimpleNamespace(db=SimpleNamespace(collection=lambda _: docs)), wake=lambda: wake.append(True), require_ready=lambda: None)
    item["leaseUntil"] = datetime.now(timezone.utc) + timedelta(minutes=5)
    assert not svc.wake_again("current", "owner")["canResume"] and not wake
    item["leaseUntil"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert svc.status("current", "owner")["canResume"] and not wake
    assert svc.wake_again("current", "owner")["canResume"] and len(wake) == 1
