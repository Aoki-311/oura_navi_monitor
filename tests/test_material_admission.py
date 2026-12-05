from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Barrier
from uuid import uuid4

import pytest
from requests import ConnectionError

from app.services import material_admission
from app.services.existing_material_registrations import KIND
from app.services.material_registrations import MaterialRegistrations
from app.services.material_upload_batches import UploadIssue, paths
from test_material_existing_registration_work import OriginalsCloud
from test_material_existing_registration_work import run, terminal
from test_material_registrations import ACTOR, LIB, scenario


@pytest.mark.parametrize("two_originals", [False, True])
def test_simultaneous_different_requests_share_one_source_version(two_originals):
    service, cloud, batch, ids, _ = scenario(("sample.pdf",))
    original = {"path": LIB.folder + "/sample.pdf", "generation": "101", "size": 4}
    cloud.original_selection = lambda files, sessions: {original["path"]: original}
    start = Barrier(2)
    other_batch = str(uuid4())

    def submit(index):
        try:
            if not two_originals and index == 0:
                return service.accept_once(LIB, ACTOR, batch, ids, before_accept=start.wait)[1]
            return service.confirm_existing(LIB, f"user{index}@example.com",
                                            batch if index == 0 else other_batch,
                                            [original], before_accept=start.wait)[1]
        except UploadIssue as exc:
            return exc.status

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(submit, [0, 1]))
    assert sorted(outcomes) == [True, 409]
    assert len([k for k in cloud.storage.receipts if "/registrations/" in k]) == 1
    assert len([r for k, (r, _) in cloud.storage.receipts.items() if "/admissions/" in k
                and r["state"] == "committed"]) == 1


def test_multi_file_refusal_leaves_other_file_free():
    cloud = OriginalsCloud(LIB)
    service = MaterialRegistrations(nullcontext, lambda *args: cloud)
    a, z = (cloud.source(n) for n in ("a.pdf", "z.pdf"))
    service.confirm_existing(LIB, ACTOR, uuid4(), [z])
    with pytest.raises(UploadIssue) as issue:
        service.confirm_existing(LIB, "next@example.com", uuid4(), [a, z])
    assert issue.value.status == 409
    assert service.confirm_existing(LIB, ACTOR, uuid4(), [a])[1]


@pytest.mark.parametrize("success", [True, False])
def test_delayed_consent_cannot_take_version_when_first_receipt_has_finished(success):
    cloud = OriginalsCloud(LIB)
    service = MaterialRegistrations(nullcontext, lambda *args: cloud)
    source = cloud.source("late.pdf")
    first = str(uuid4())
    service.confirm_existing(LIB, ACTOR, first, [source])
    if success:
        cloud.search_hits.add("late.pdf")
    else:
        cloud.rejections.add("late.pdf")

    def finish_first():
        view = run(service, LIB, ACTOR, first, terminal)
        assert view["state"] == ("completed" if success else "failed")

    with pytest.raises(UploadIssue) as error:
        service.confirm_existing(LIB, "delayed@example.com", uuid4(), [source], before_accept=finish_first)
    assert error.value.status == 409 and len(cloud.ops) == 1
    assert len([k for k in cloud.storage.receipts if "/registrations/" in k]) == 1


@pytest.mark.parametrize("already_written", [True, False])
def test_repeat_post_recovers_commit_then_dispatches_exactly_once(monkeypatch, already_written):
    from app.routers.materials import dispatch_confirmed

    service, cloud, batch, ids, _ = scenario(("consent.pdf",))
    path = paths(LIB, ACTOR) + "/registrations/" + batch + ".json"
    save = cloud.storage.save_receipt
    interrupted = []

    def lose_ack(name, value, version, summary):
        if name == path and not interrupted:
            interrupted.append(name)
            if already_written:
                assert save(name, value, version, summary)
            raise ConnectionError("missing persistence acknowledgement")
        return save(name, value, version, summary)

    monkeypatch.setattr(cloud.storage, "save_receipt", lose_ack)
    with pytest.raises(ConnectionError):
        service.accept_once(LIB, ACTOR, batch, ids)

    class Driver:
        launches = 0
        def dispatch(self, service, lib, actor, batch, record, **kwargs):
            current, won = service.reserve_dispatch(lib, actor, batch, "received")
            if won:
                self.launches += 1
                return service.dispatch_result(lib, actor, batch, current["dispatch"]["token"], "accepted")
            return current

    driver = Driver()
    def confirm():
        record, created = service.accept_once(LIB, ACTOR, batch, ids)
        return dispatch_confirmed(service, driver, LIB, ACTOR, batch, record, created)

    with ThreadPoolExecutor(2) as pool:
        views = list(pool.map(lambda _: confirm(), range(2)))
    assert all(r["dispatch"]["state"] in {"starting", "accepted"} for r in views)
    assert confirm()["dispatch"]["state"] == "accepted" and driver.launches == 1
    assert len([k for k in cloud.storage.receipts if "/registrations/" in k]) == 1


def test_committed_decision_recovers_missing_journal_without_readmission(monkeypatch):
    cloud = OriginalsCloud(LIB)
    service = MaterialRegistrations(nullcontext, lambda *args: cloud)
    source = cloud.source("a.pdf")
    batch = str(uuid4())
    journal = paths(LIB, ACTOR) + f"/registrations/{batch}.json"
    save = cloud.storage.save_receipt
    interrupted = []

    def interrupt(name, value, version, summary):
        if name == journal and not interrupted:
            interrupted.append(name)
            raise ConnectionError("stopped after committing, before publishing the receipt")
        return save(name, value, version, summary)

    monkeypatch.setattr(cloud.storage, "save_receipt", interrupt)
    with pytest.raises(ConnectionError):
        service.confirm_existing(LIB, ACTOR, batch, [source])
    assert cloud.storage.receipt(journal)[0] is None
    assert service.get(LIB, ACTOR, batch)["kind"] == KIND
    with pytest.raises(UploadIssue):
        service.confirm_existing(LIB, "other@example.com", uuid4(), [source])
    assert not service.confirm_existing(LIB, ACTOR, batch, [source])[1]
    assert not cloud.ops


def test_stale_preparer_is_fenced_before_replacement_can_use_a_version(monkeypatch):
    cloud = OriginalsCloud(LIB)
    service = MaterialRegistrations(nullcontext, lambda *args: cloud)
    a = cloud.source("a.pdf")
    batch = str(uuid4())
    intent_name = material_admission.intent_path(LIB, ACTOR, batch)
    save = cloud.storage.save_receipt
    stamp = [1000.]
    monkeypatch.setattr(material_admission, "time", lambda: stamp[0])
    stole = []

    def pause(name, value, version, summary):
        if name == intent_name and value["state"] == "committed" and not stole:
            stole.append(True)
            stamp[0] += material_admission.PREPARATION_SECONDS + 1
            assert service.confirm_existing(LIB, "other@example.com", uuid4(), [a])[1]
        return save(name, value, version, summary)

    monkeypatch.setattr(cloud.storage, "save_receipt", pause)
    with pytest.raises(UploadIssue):
        service.confirm_existing(LIB, ACTOR, batch, [a])
    assert cloud.storage.receipt(intent_name)[0]["state"] == "cancelled"
    assert len([k for k in cloud.storage.receipts if "/registrations/" in k]) == 1


def test_legacy_one_bad_locator_cannot_block_healthy_file_work(monkeypatch):
    from app.services import existing_material_registrations as existing
    cloud = OriginalsCloud(LIB)
    stamp = [1000.]
    service = MaterialRegistrations(nullcontext, lambda *args: cloud, lambda: stamp[0])
    bad, good = (cloud.source(n) for n in ("a.pdf", "b.pdf"))
    batch = str(uuid4())
    service.confirm_existing(LIB, ACTOR, batch, [bad, good])
    path = f"{paths(LIB, ACTOR)}/registrations/{batch}.json"
    record, version = cloud.storage.receipt(path)
    record.pop("admissionVersion")
    record.pop("directoryIndexVersion")
    assert cloud.storage.save_receipt(path, record, version, {})
    called = []
    original = existing.index_existing_consent

    def locator(storage, lib, owner, identifier, source):
        called.append(source["path"])
        if source["path"] == bad["path"] and stamp[0] < 1030:
            raise ConnectionError("one locator unavailable")
        return original(storage, lib, owner, identifier, source)

    monkeypatch.setattr(existing, "index_existing_consent", locator)
    for _ in range(4):
        service.advance(LIB, ACTOR, batch)
    record, _ = cloud.storage.receipt(path)
    assert all(e["status"] != "queued" for e in record["entries"].values())
    assert called.count(good["path"]) == called.count(bad["path"]) == 1
    stamp[0] += 31
    service.get(LIB, ACTOR, batch)
    assert cloud.storage.receipt(path)[0]["directoryIndexVersion"] == 1
    assert called.count(good["path"]) == 1 and called.count(bad["path"]) == 2
