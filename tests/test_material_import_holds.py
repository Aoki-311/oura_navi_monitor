from collections import Counter
from contextlib import nullcontext
from copy import deepcopy
from hashlib import sha256
from urllib.parse import unquote
from uuid import uuid4

import pytest
from requests import ConnectionError

from app.domain.rag_versions import VersionConflict
from app.repositories.material_registration import ImportRejected
from app.repositories.material_storage import IMPORT_HOLD_OWNER, MaterialStorage
from app.services.material_import_holds import release_sources
from app.services.material_registrations import LEASE_SECONDS, MaterialRegistrations
from test_material_existing_registration_work import OriginalsCloud
from test_material_registrations import ACTOR, LIB, scenario


class Reply:
    def __init__(self, code, value=None):
        self.status_code, self.value = code, value

    def raise_for_status(self):
        assert self.status_code == 200

    def json(self):
        return deepcopy(self.value)


class ObjectAPI:
    """The relevant GCS JSON API contract, including live generation and metadata CAS."""

    def __init__(self, generations):
        self.generations = generations
        self.objects = {}
        self.before_patch = lambda _path: None
        self.patch_count = Counter()

    def info(self, path):
        obj = self.objects.setdefault(path, {"name": path, "metageneration": "1", "metadata": {"other": "kept"}})
        obj["generation"] = self.generations[path]
        return obj

    def get(self, url, *, timeout):
        path = unquote(url.rsplit("/", 1)[1])
        return Reply(200, self.info(path)) if path in self.generations else Reply(404)

    def patch(self, url, *, params, json, timeout):
        path = unquote(url.rsplit("/", 1)[1])
        self.before_patch(path)
        obj = self.info(path)
        assert set(params) == {"ifGenerationMatch", "ifMetagenerationMatch"}
        if (params["ifGenerationMatch"], params["ifMetagenerationMatch"]) != (
                obj["generation"], obj["metageneration"]):
            return Reply(412)
        assert set(json) == {"temporaryHold", "metadata"}
        old_tags = {key: value for key, value in obj["metadata"].items() if key != IMPORT_HOLD_OWNER}
        assert json["metadata"] == {**old_tags, IMPORT_HOLD_OWNER: json["metadata"][IMPORT_HOLD_OWNER]}
        obj["temporaryHold"] = json["temporaryHold"]
        key = json["metadata"][IMPORT_HOLD_OWNER]
        if key is None:
            obj["metadata"].pop(IMPORT_HOLD_OWNER, None)
        else:
            obj["metadata"][IMPORT_HOLD_OWNER] = key
        self.patch_count[path] += 1
        obj["metageneration"] = str(int(obj["metageneration"]) + 1)
        return Reply(200, obj)

    def overwrite(self, path):
        if self.info(path).get("temporaryHold"):
            return False
        self.generations[path] = str(int(self.generations[path]) + 1)
        return True


@pytest.mark.parametrize("mode", ["add", "existing"])
def test_delayed_reader_cannot_index_replaced_bytes_or_a_replaced_manifest(mode):
    name = "published.txt"
    path = LIB.folder + "/" + name
    if mode == "add":
        service, cloud, batch, ids, _ = scenario((name,))
        service.confirm(LIB, ACTOR, batch, ids)
    else:
        cloud = OriginalsCloud(LIB)
        batch = str(uuid4())
        service = MaterialRegistrations(nullcontext, lambda *_: cloud)
        service.confirm_existing(LIB, ACTOR, batch, [cloud.source(name)])
        cloud.hash_original = lambda source: sha256(name.encode()).hexdigest()
    api = ObjectAPI(cloud.storage.generations)
    cloud.storage.set_import_hold = MaterialStorage(api, LIB).set_import_hold
    service.advance(LIB, ACTOR, batch)
    assert service.advance(LIB, ACTOR, batch)["state"] == "importing"
    manifest, = [p for p in api.objects if p.endswith("manifest.jsonl")]
    approved_generation = api.info(path)["generation"]
    token = api.info(path)["metadata"][IMPORT_HOLD_OWNER]
    assert api.info(manifest)["metadata"][IMPORT_HOLD_OWNER] == token
    for protected in (path, manifest):
        assert not api.overwrite(protected)

    # Simulate the remote reader opening the URI later, after the overwrite attempt.
    row = next(iter(cloud.rows.values())) if mode == "add" else cloud.manifests[manifest]
    latest_bytes = name.encode() if api.info(path)["generation"] == approved_generation else b"unapproved"
    assert row["structData"]["content_sha256"] == sha256(latest_bytes).hexdigest()
    assert row["content"]["uri"] == f"gs://{LIB.bucket}/{path}"
    if mode == "add":
        cloud.op_state = "done"
        cloud.docs.update(cloud.rows)
        cloud.search_hits.add(row["id"])
    else:
        cloud.search_hits.add(name)
    service.advance(LIB, ACTOR, batch)
    assert all(not api.info(p).get("temporaryHold") for p in (path, manifest))
    assert all(api.info(p)["metadata"] == {"other": "kept"} for p in (path, manifest))
    assert service.advance(LIB, ACTOR, batch)["state"] == "completed"
    assert api.overwrite(path)
    assert api.info(path)["metadata"] == {"other": "kept"}
    assert manifest not in cloud.storage.generations


def test_pin_racing_generation_or_external_hold_is_not_transferred_or_removed():
    path = LIB.folder + "/test.pdf"
    api = ObjectAPI({path: "11"})
    storage = MaterialStorage(api, LIB)
    token = str(uuid4())
    api.before_patch = lambda p: api.overwrite(p)
    with pytest.raises(VersionConflict):
        storage.set_import_hold(path, "11", token, enabled=True)
    assert not api.patch_count
    api.before_patch = lambda _: None
    current = api.info(path)
    current.update(temporaryHold=True, eventBasedHold=True)
    with pytest.raises(VersionConflict):
        storage.set_import_hold(path, current["generation"], token, enabled=True)
    storage.set_import_hold(path, current["generation"], token, enabled=False)
    assert current["temporaryHold"] and current["eventBasedHold"]
    external = str(uuid4())
    current["metadata"][IMPORT_HOLD_OWNER] = external
    storage.set_import_hold(path, current["generation"], token, enabled=False)
    assert current["metadata"][IMPORT_HOLD_OWNER] == external and not api.patch_count


def test_crash_after_first_hold_restarts_from_same_receipt_and_cleans_all_holds():
    service, cloud, batch, ids, clock = scenario(("a.pdf",))
    api = ObjectAPI(cloud.storage.generations)
    protect = MaterialStorage(api, LIB).set_import_hold
    service.confirm(LIB, ACTOR, batch, ids)
    service.advance(LIB, ACTOR, batch)

    def crash(path, generation, token, *, enabled):
        protect(path, generation, token, enabled=enabled)
        if enabled:
            raise SystemExit

    cloud.storage.set_import_hold = crash
    with pytest.raises(SystemExit):
        service.advance(LIB, ACTOR, batch)
    assert not cloud.imports and any(o.get("temporaryHold") for o in api.objects.values())
    cloud.storage.set_import_hold = protect
    clock[0] += LEASE_SECONDS + 1
    service.advance(LIB, ACTOR, batch)
    assert len(cloud.imports) == 1 and len(api.objects) == 2
    cloud.op_state = "done"
    service.advance(LIB, ACTOR, batch)
    assert all(not obj.get("temporaryHold") for obj in api.objects.values())


def test_definitive_rejection_with_lost_hold_cleanup_reply_is_safe_to_retry():
    service, cloud, batch, ids, _ = scenario(("a.pdf",))
    api = ObjectAPI(cloud.storage.generations)
    protect = MaterialStorage(api, LIB).set_import_hold
    first_release = [True]
    def unreliable(path, generation, token, *, enabled):
        protect(path, generation, token, enabled=enabled)
        if not enabled and first_release:
            first_release.pop()
            raise ConnectionError("release acknowledgement lost")
    cloud.storage.set_import_hold = unreliable
    service.confirm(LIB, ACTOR, batch, ids)
    service.advance(LIB, ACTOR, batch)
    original = cloud.submit_manifest
    rejected_tokens = []
    def rejected(uri, *, attempt_token):
        rejected_tokens.append(attempt_token)
        raise ImportRejected("形式を確認してください。")
    cloud.submit_manifest = rejected
    result = service.advance(LIB, ACTOR, batch)
    assert result["state"] == "failed" and result["retryable"] and not cloud.imports
    cloud.submit_manifest = original
    service.advance(LIB, ACTOR, batch, retry=True)
    assert len(cloud.imports) == 1
    assert all(o["metadata"][IMPORT_HOLD_OWNER] != rejected_tokens[0] for o in api.objects.values())
    cloud.op_state = "done"
    service.advance(LIB, ACTOR, batch)
    assert all(not obj["temporaryHold"] for obj in api.objects.values())


def test_external_hold_on_manifest_preserves_it_and_rolls_back_the_source_hold():
    service, cloud, batch, ids, _ = scenario(("a.pdf",))
    api = ObjectAPI(cloud.storage.generations)
    own = LIB.folder + "/a.pdf"
    cloud.storage.set_import_hold = MaterialStorage(api, LIB).set_import_hold
    service.confirm(LIB, ACTOR, batch, ids)
    service.advance(LIB, ACTOR, batch)
    manifest, = [p for p in cloud.storage.generations if p.endswith("manifest.jsonl")]
    api.info(manifest)["temporaryHold"] = True
    report = service.advance(LIB, ACTOR, batch)
    assert report["state"] == "failed" and report["retryable"]
    assert "保護" in report["error"] and not cloud.imports
    assert not api.info(own)["temporaryHold"] and api.info(manifest)["temporaryHold"]
    api.info(manifest)["temporaryHold"] = False
    assert service.advance(LIB, ACTOR, batch, retry=True)["state"] == "importing"
    assert len(cloud.imports) == 1


def test_competing_metadata_patch_retries_without_losing_external_metadata():
    path = LIB.folder + "/test.pdf"
    token = str(uuid4())
    api = ObjectAPI({path: "11"})
    store = MaterialStorage(api, LIB)
    def change(p):
        obj = api.info(p)
        obj["metadata"]["external"] = "new"
        obj["metageneration"] = str(int(obj["metageneration"]) + 1)
        api.before_patch = lambda _: None
    api.before_patch = change
    store.set_import_hold(path, "11", token, enabled=True)
    store.set_import_hold(path, "11", token, enabled=True)
    store.set_import_hold(path, "11", token, enabled=False)
    assert api.patch_count[path] == 2
    assert api.info(path)["metadata"] == {"other": "kept", "external": "new"}


def test_partial_unlock_leaves_only_the_unreachable_object_held():
    paths = [LIB.folder + "/" + name for name in ("a.txt", "b.txt", "c.txt")]
    api = ObjectAPI(dict.fromkeys(paths, "11"))
    storage = MaterialStorage(api, LIB)
    targets = list(api.generations.items())
    receipt = {"attemptToken": str(uuid4()), "holdingSources": True}
    for path, generation in targets:
        storage.set_import_hold(path, generation, receipt["attemptToken"], enabled=True)
    def unavailable(path):
        if path == paths[0]:
            raise ConnectionError("could not reach this original")
    api.before_patch = unavailable
    with pytest.raises(ConnectionError):
        release_sources(storage, targets, receipt)
    assert receipt["holdingSources"] and [api.info(p)["temporaryHold"] for p in paths] == [True, False, False]
    api.before_patch = lambda _: None
    release_sources(storage, targets, receipt)
    assert "holdingSources" not in receipt
    assert all(api.patch_count[p] == 2 and not api.info(p)["temporaryHold"] for p in paths)
