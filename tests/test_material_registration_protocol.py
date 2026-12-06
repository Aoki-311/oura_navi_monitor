from contextlib import nullcontext
from copy import deepcopy
from uuid import uuid4

import pytest

from app.domain.material_paths import path_reservation
from app.domain.rag_versions import VersionConflict
from app.material_registration_protocol import REGISTRATION_PROTOCOL_VERSION
from app.services.existing_material_registrations import released_existing_path
from app.services.material_admission import intent_path
from app.services.material_registrations import MaterialRegistrations, upload_path_released
from app.services.material_upload_batches import paths
from test_material_existing_registration_work import OriginalsCloud, run, terminal
from test_material_registrations import ACTOR, LIB, scenario


def new_registration(flow):
    if flow == "existing":
        cloud = OriginalsCloud(LIB)
        service = MaterialRegistrations(nullcontext, lambda *_: cloud)
        batch = str(uuid4())
        selected = [cloud.source("contract.pdf")]

        def confirm():
            return service.confirm_existing(LIB, ACTOR, batch, selected)

    else:
        names = ("contract.pdf", "peer.pdf") if flow == "multi" else ("contract.pdf",)
        service, cloud, batch, keys, _ = scenario(names)

        def confirm():
            return service.accept_once(LIB, ACTOR, batch, keys)

    assert confirm()[1]
    path = f"{paths(LIB, ACTOR)}/registrations/{batch}.json"
    return service, cloud, batch, path, confirm


@pytest.mark.parametrize("flow", ["upload", "existing", "multi"])
@pytest.mark.parametrize("legacy", [None, 1])
def test_explicit_protocol_on_new_consent_and_unmodified_v1_receipts_remain_resumable(flow, legacy):
    svc, cloud, batch, path, confirm = new_registration(flow)
    record, version = cloud.storage.receipt(path)
    intent, _ = cloud.storage.receipt(intent_path(LIB, ACTOR, batch))
    assert intent["initial"]["registrationProtocol"] == record["registrationProtocol"] == REGISTRATION_PROTOCOL_VERSION
    if legacy is None:
        del record["registrationProtocol"]
    else:
        record["registrationProtocol"] = legacy
    assert cloud.storage.save_receipt(path, record, version, {})
    if flow != "existing":
        cloud.op_state = "done"
    run(svc, LIB, ACTOR, batch,
        lambda view: (all(f.get("stage") == "verifying" for f in view["files"])
                      if flow in {"multi", "existing"} else view["state"] == "verifying"))
    if flow == "existing":
        cloud.search_hits.add("contract.pdf")
    else:
        cloud.docs.update(cloud.rows)
        cloud.search_hits.update(cloud.docs)
    assert run(svc, LIB, ACTOR, batch, terminal)["state"] == "completed"
    assert confirm() == (svc.get(LIB, ACTOR, batch), False)
    end, _ = cloud.storage.receipt(path)
    assert end.get("registrationProtocol") == legacy
    assert not cloud.storage.holds
    assert len(cloud.ops if flow == "existing" else cloud.imports) == len(record["entries"])


@pytest.mark.parametrize("flow", ["upload", "existing", "multi"])
@pytest.mark.parametrize("unknown", [None, True, "2", 0, REGISTRATION_PROTOCOL_VERSION + 1])
def test_unknown_receipt_cannot_be_confirmed_dispatched_advanced_or_released(flow, unknown):
    svc, cloud, batch, path, confirm = new_registration(flow)
    record, version = cloud.storage.receipt(path)
    record["registrationProtocol"] = unknown
    assert cloud.storage.save_receipt(path, record, version, {})
    before = deepcopy(cloud.storage.receipt(path))
    for action in (confirm, lambda: svc.get(LIB, ACTOR, batch),
                   lambda: svc.reserve_dispatch(LIB, ACTOR, batch, None),
                   lambda: svc.advance(LIB, ACTOR, batch),
                   lambda: svc.retry_once(LIB, ACTOR, batch)):
        with pytest.raises(VersionConflict, match="受付の形式"):
            action()
    key = next(iter(record["entries"]))
    with pytest.raises(VersionConflict, match="受付の形式"):
        if flow == "existing":
            owner = paths(LIB, ACTOR).rsplit("/", 1)[-1]
            marker = {"existingBatch": batch, "owner": owner, "fileId": key}
            released_existing_path(cloud.storage, LIB, path_reservation(LIB, record["entries"][key]["path"]), marker)
        else:
            upload_path_released(record, key)
    assert cloud.storage.receipt(path) == before
    assert not cloud.storage.holds
    assert not (cloud.ops if flow == "existing" else cloud.imports)

@pytest.mark.parametrize("flow", ["upload", "existing", "multi"])
def test_committed_unknown_consent_is_not_materialized_or_replaced_after_a_lost_save(flow):
    svc, cloud, batch, path, confirm = new_registration(flow)
    # The write of the consent decision succeeded and the process stopped
    # before saving its public receipt. An older reader must leave it alone.
    del cloud.storage.receipts[path]
    decision = intent_path(LIB, ACTOR, batch)
    intent, version = cloud.storage.receipt(decision)
    intent["initial"]["registrationProtocol"] = REGISTRATION_PROTOCOL_VERSION + 1
    assert cloud.storage.save_receipt(decision, intent, version, {})
    for action in (confirm, lambda: svc.get(LIB, ACTOR, batch), lambda: svc.advance(LIB, ACTOR, batch)):
        with pytest.raises(VersionConflict, match="受付の形式"):
            action()
        assert cloud.storage.receipt(path)[0] is None
    assert not cloud.storage.holds
    assert not (cloud.ops if flow == "existing" else cloud.imports)
