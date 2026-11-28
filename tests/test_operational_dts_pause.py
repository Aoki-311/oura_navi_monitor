from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from scripts import monitor_legacy_dts as api
from scripts import operational_dts_pause as pause


BASE = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
PAIR = {
    "published": {
        "id": "chat-old",
        "watermark": BASE.isoformat(),
        "execution": "e",
        "startedAt": BASE.isoformat(),
    },
    "news_usage": {
        "id": "news-old",
        "watermark": BASE.isoformat(),
        "rosterSnapshot": "chat-old",
        "startedAt": BASE.isoformat(),
    },
}


class Cloud:
    def __init__(self):
        self.metadata = {"disabled": False, "contract": "c", "updatedAt": BASE.isoformat()}
        self.facts = {"one": {"etag": "v1"}}
        self.pair = deepcopy(PAIR)
        self.calls = 0
        self.uncertain = False
        self.live_proof = {"natural": True}

    def transfer(self):
        return dict(self.metadata)

    def publications(self):
        return deepcopy(self.pair)

    def workloads(self):
        return {"image": "repo@sha256:abcd", "generation": 8}

    def natural_evidence(self, image):
        return self.live_proof

    def tables(self):
        return deepcopy(self.facts)

    def no_release_in_progress(self):
        pass

    def check_runs(self, since=None):
        pass

    def disable(self, expected_before):
        assert expected_before == self.metadata
        self.calls += 1
        self.metadata.update(disabled=True, updatedAt=pause.now().isoformat())
        if self.uncertain:
            raise TimeoutError("response lost after commit")


@pytest.fixture
def setup(monkeypatch, tmp_path):
    cloud = Cloud()
    clock = [BASE + timedelta(minutes=5)]
    monkeypatch.setattr(pause, "now", lambda: clock[0])
    monkeypatch.setattr(pause, "check_evidence", lambda p, w, pair: deepcopy(p))
    return cloud, clock, tmp_path / "checkpoint.json"


def test_preflight_and_conflicting_proof_never_mutate(setup):
    cloud, clock, path = setup
    proof = cloud.live_proof
    assert pause.pause(cloud, proof, path, False)["status"] == "intent"
    assert cloud.calls == 0 and not path.exists()
    with pytest.raises(ValueError, match="real production executions"):
        pause.pause(cloud, {"natural": False}, path, True)
    assert cloud.calls == 0 and not path.exists()
    cloud.metadata["disabled"] = True
    with pytest.raises(ValueError, match="without this local intent"):
        pause.pause(cloud, proof, path, True)


def test_ambiguous_patch_can_resume_without_second_patch_or_resetting_clock(setup):
    cloud, clock, path = setup
    cloud.uncertain = True
    with pytest.raises(TimeoutError):
        pause.pause(cloud, cloud.live_proof, path, True)
    assert cloud.calls == 1 and pause.state_read(path)["status"] == "intent"
    when = clock[0]
    clock[0] += timedelta(minutes=11)
    state = pause.pause(cloud, cloud.live_proof, path, True)
    assert state["pausedAt"] == when.isoformat()
    saved_proof = cloud.live_proof
    clock[0] += timedelta(days=1)
    cloud.live_proof = {"fresh": True}
    assert pause.pause(cloud, saved_proof, path, True) == state
    assert cloud.calls == 1 and pause.state_read(path) == state


def test_observation_needs_elapsed_time_both_advances_and_unchanged_tables(setup):
    cloud, clock, path = setup
    state = pause.pause(cloud, cloud.live_proof, path, True)
    clock[0] += timedelta(minutes=44)
    with pytest.raises(ValueError, match="pending"):
        pause.observe(cloud, state)
    clock[0] += timedelta(minutes=1)
    with pytest.raises(ValueError, match="published publication"):
        pause.observe(cloud, state)
    cloud.pair["published"].update(
        id="chat-next", watermark=clock[0].isoformat(), startedAt=clock[0].isoformat()
    )
    with pytest.raises(ValueError, match="news_usage publication"):
        pause.observe(cloud, state)
    cloud.pair["news_usage"].update(
        id="news-next",
        rosterSnapshot="chat-next",
        watermark=clock[0].isoformat(),
        startedAt=clock[0].isoformat(),
    )
    cloud.live_proof = {"runs": [{"created_at": BASE.isoformat(), "execution_id": "prepause"}]}
    with pytest.raises(ValueError, match="created before pause"):
        pause.observe(cloud, state)
    cloud.live_proof = {"runs": [{"created_at": clock[0].isoformat(), "execution_id": "postpause"}]}
    receipt = pause.observe(cloud, state)
    assert receipt["latestNaturalExecution"]["execution_id"] == "postpause"
    assert receipt["naturalEvidence"] == cloud.live_proof
    assert receipt["naturalEvidenceSha256"] == api.digest(receipt["naturalEvidence"])
    cloud.facts["one"]["etag"] = "v2"
    with pytest.raises(ValueError, match="legacy tables changed"):
        pause.observe(cloud, state)
    assert cloud.calls == 1


@pytest.fixture
def reviewed_transfer(monkeypatch):
    sql = "SELECT 1"
    monkeypatch.setattr(api, "LEGACY_QUERY_SHA256", api.hashlib.sha256(sql.encode()).hexdigest())
    return {
        "name": pause.TRANSFER,
        "displayName": "oura_navi_monitor_aggregate_refresh",
        "dataSourceId": "scheduled_query",
        "schedule": "every 15 minutes",
        "params": {"query": sql},
        "ownerInfo": {"email": pause.WRITER},
        "updateTime": BASE.isoformat(),
    }


def test_default_false_not_empty_or_nonboolean(reviewed_transfer):
    transfer = reviewed_transfer
    omitted = pause.transfer_state(transfer)
    assert omitted == pause.transfer_state(transfer | {"disabled": False})
    assert pause.transfer_state(transfer | {"disabled": True})["contract"] == omitted["contract"]
    for value in ("false", None, 0, 1):
        with pytest.raises(ValueError, match="flag"):
            pause.transfer_state(transfer | {"disabled": value})
    with pytest.raises(ValueError, match="SQL differs"):
        pause.transfer_state(transfer | {"params": {"query": "unreviewed"}})


def test_single_field_writer_rejects_another_resource_without_touching_cloud():
    with pytest.raises(ValueError, match="unreviewed DTS resource"):
        api.disable(None, api.TRANSFER + "-another", {})


@pytest.mark.parametrize(
    "changed",
    [
        {"displayName": "another-query"},
        {"ownerInfo": {"email": "other-owner"}},
        {"params": {"query": "SELECT 2"}},
        {"disabled": True},
        {"updateTime": (BASE + timedelta(seconds=1)).isoformat()},
    ],
)
def test_single_field_writer_checks_live_contract_before_patch(reviewed_transfer, changed):
    session = Mock()
    before = api.transfer_state(reviewed_transfer)
    session.get.return_value.json.return_value = reviewed_transfer | changed
    with pytest.raises(ValueError):
        api.disable(session, api.TRANSFER, before)
    session.get.assert_called_once_with(api.DTS, timeout=45)
    session.patch.assert_not_called()
