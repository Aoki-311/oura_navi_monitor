from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from hashlib import sha256
import json
from uuid import uuid4

import pytest
from requests import ConnectionError

from app.domain.rag_versions import VersionConflict
from app.repositories.material_catalog import CATALOG
from app.services.material_registrations import INDEX_WAIT, MaterialRegistrations
from app.services.material_upload_batches import UploadIssue
from test_material_registrations import Store, directory_inventory


class OriginalsCloud:
    def __init__(self, lib):
        self.lib = lib
        self.storage = Store()
        self.storage.http = None
        self.index = self
        self.sources, self.manifests, self.ops = {}, {}, {}
        self.docs, self.rejections, self.search_hits = {}, set(), set()
        self.ambiguous = False
        self.waiting = False
        self.pending_checks = 0

    def source(self, name):
        path = self.lib.folder + "/" + name
        row = {"path":path, "generation":"12", "size":12}
        self.sources[path] = row
        self.storage.generations.setdefault(path, row["generation"])
        return {"path":path, "generation":"12"}

    def final_inventory(self):
        generations = {path: source["generation"] for path, source in self.sources.items()}
        return directory_inventory(self.lib, generations, self.docs.values())

    def original_selection(self, files, *, sessions):
        selected = {}
        for f in files:
            src = self.sources[f["path"]]
            if src["generation"] != f["generation"]:
                raise VersionConflict("stale original")
            selected[f["path"]] = deepcopy(src)
        return selected

    def hash_original(self, src):
        self.check_generation({"targetPath":src["path"]}, src["generation"])
        return sha256(src["path"].encode()).hexdigest()

    def check_generation(self, item, generation):
        if self.sources[item["targetPath"]]["generation"] != generation:
            raise VersionConflict("原本が変更されました。")

    def check_original_registration(self, src, row):
        self.check_generation({"targetPath":src["path"]}, src["generation"])
        self.current_document(row, allow_self_parent=True)

    def current_document(self, row, *, allow_self_parent=False):
        if row["id"] not in self.docs:
            return False
        if self.docs[row["id"]] != row:
            raise VersionConflict("異なる登録内容があります。")
        return True

    def write_manifest(self, path, body, batch):
        row, = [json.loads(line) for line in body.splitlines()]
        self.manifests[path] = row
        self.storage.generations[path] = "99"
        return "99"

    def prepare_submission(self, uri, attempt_token):
        pass

    def submit_manifest(self, uri, *, attempt_token):
        op = "op-" + str(len(self.ops))
        self.ops[op] = self.manifests[uri.split("/",3)[-1]]
        if self.ambiguous:
            self.ambiguous = False
            raise ConnectionError("accepted but response lost")
        return op

    def submission_result(self, uri, attempt_token, *, read_only=False):
        return self.submission_state(uri, attempt_token), None

    def imports_pending(self):
        return self.waiting

    def submission_state(self, uri, attempt_token):
        assert uri.startswith(f"gs://{self.lib.bucket}/") and attempt_token
        self.pending_checks += 1
        return "pending" if self.waiting else "succeeded"

    def valid_operation(self, op):
        return op in self.ops

    def operation(self, op):
        row = self.ops[op]
        if row["structData"]["title"] in self.rejections:
            return "failed", {"category":"format"}
        self.docs[row["id"]] = row
        return "done", {}

    def searchable(self, row, *, cursor=None):
        return row["structData"]["title"] in self.search_hits


@pytest.mark.parametrize("lost_reply", [False, True], ids=["expired-operation", "lost-reply"])
def test_unrecoverable_receipt_checks_result_and_branch_before_unlocking(lost_reply):
    lib = CATALOG["misw-product-base_1795660923957"]
    cloud, now = OriginalsCloud(lib), [1000.0]
    svc = MaterialRegistrations(nullcontext, lambda *_: cloud, lambda: now[0])
    actor, batch = "admin@example.org", str(uuid4())
    cloud.ambiguous = lost_reply
    cloud.operation = lambda *_: ("missing", None)
    cloud.submission_result = lambda *_: ("unknown", None)
    svc.confirm_existing(lib, actor, batch, [cloud.source("proof.pdf")])
    run(svc, lib, actor, batch, lambda r: r["state"] == "verifying")
    row, = cloud.ops.values()
    now[0] += INDEX_WAIT + 1
    check = run(svc, lib, actor, batch, terminal)
    assert check["reasonCode"] == check["files"][0]["reasonCode"] == "manual_confirmation_required"
    assert check["recoveryAction"] == "verify" and len(cloud.storage.holds) == 2
    assert svc.retry_once(lib, actor, batch)[1]
    cloud.docs[row["id"]] = row
    cloud.search_hits.add("proof.pdf")
    cloud.waiting = True
    assert svc.advance(lib, actor, batch)["state"] == "verifying"
    assert len(cloud.storage.holds) == 2
    cloud.waiting = False
    assert run(svc, lib, actor, batch, terminal)["state"] == "completed"
    assert not cloud.storage.holds and len(cloud.ops) == 1
    assert svc.get(lib, actor, batch)["state"] == "completed"


def test_incomplete_listing_and_interrupted_unlock_resume_on_original_receipt(monkeypatch):
    lib = CATALOG["misw-product-base_1795660923957"]
    cloud, now = OriginalsCloud(lib), [1000.0]
    svc = MaterialRegistrations(nullcontext, lambda *_: cloud, lambda: now[0])
    actor, batch = "admin@example.org", str(uuid4())
    cloud.ambiguous = True
    cloud.submission_result = lambda *_: ("unknown", None)
    svc.confirm_existing(lib, actor, batch, [cloud.source("recovery.pdf")])
    run(svc, lib, actor, batch, lambda view: view["state"] == "verifying")
    row, = cloud.ops.values()
    cloud.docs[row["id"]] = row
    cloud.search_hits.add("recovery.pdf")

    def incomplete():
        raise VersionConflict("処理一覧を最後まで確認できません")

    monkeypatch.setattr(cloud, "imports_pending", incomplete)
    now[0] += INDEX_WAIT + 1
    view = run(svc, lib, actor, batch, terminal)
    assert view["reasonCode"] == "manual_confirmation_required" and len(cloud.storage.holds) == 2
    assert svc.retry_once(lib, actor, batch)[1]

    monkeypatch.setattr(cloud, "imports_pending", lambda: False)
    release = cloud.storage.set_import_hold

    def interrupted(path, generation, token, *, enabled):
        if not enabled and path.endswith("/manifest.jsonl"):
            raise ConnectionError("interrupted during cleanup")
        return release(path, generation, token, enabled=enabled)

    monkeypatch.setattr(cloud.storage, "set_import_hold", interrupted)
    assert run(svc, lib, actor, batch, terminal)["state"] == "failed"
    assert len(cloud.storage.holds) == 1
    monkeypatch.setattr(cloud.storage, "set_import_hold", release)
    # Even an unrelated new import cannot invalidate a terminal result already
    # committed under the original worker's lease before releasing the first hold.
    monkeypatch.setattr(cloud, "imports_pending", lambda: True)
    assert svc.retry_once(lib, actor, batch)[1]
    assert run(svc, lib, actor, batch, terminal)["state"] == "completed"
    assert len(cloud.ops) == 1 and not cloud.storage.holds


def run(svc, lib, actor, batch, done, limit=50):
    for _ in range(limit):
        receipt = svc.advance(lib, actor, batch)
        if done(receipt):
            return receipt
    raise AssertionError(receipt)


def terminal(receipt):
    return receipt["state"] in ("completed", "failed")


@pytest.mark.parametrize("lib", [CATALOG["lcs-product-base_1791122993584"], CATALOG["misw-product-base_1795660923957"]], ids=["lcs","misw"])
def test_real_selection_survives_restart_and_retry_preserves_verified_rows(lib):
    clock = [2_000_000_000.]
    cloud = OriginalsCloud(lib)
    def new_service():
        return MaterialRegistrations(nullcontext, lambda *args:cloud, lambda:clock[0], originals_only=True)
    svc = new_service()
    batch, actor = str(uuid4()), "admin@example.com"
    files = [cloud.source(n) for n in ("ok.pdf", "retry.pdf", "stale.pdf")]
    receipt, won = svc.confirm_existing(lib, actor, batch, files)
    assert won and all(f["status"] == "queued" for f in receipt["files"])
    assert not svc.confirm_existing(lib, actor, batch, list(reversed(files)))[1]
    assert svc.get(lib, actor, batch) == receipt
    with pytest.raises(UploadIssue) as wrong_flow:
        svc.accept_once(lib, actor, batch, [f["fileId"] for f in receipt["files"]])
    assert wrong_flow.value.status == 409
    cloud.sources[files[2]["path"]]["generation"] = "13"
    cloud.rejections.add("retry.pdf")
    cloud.search_hits.add("ok.pdf")
    done = run(svc,lib,actor,batch,terminal)
    assert [f["status"] for f in done["files"]] == ["verified","failed","failed"]
    assert [f["retryable"] for f in done["files"]] == [False,True,False]
    assert svc.get(lib, actor, batch) == done
    svc = new_service()
    assert svc.retry_once(lib,actor,batch)[1]
    cloud.rejections.clear()
    still_waiting = run(svc, lib, actor, batch, lambda r:r["state"] == "verifying")
    assert still_waiting["files"][1]["status"] == "verifying"
    cloud.search_hits.add("retry.pdf")
    final = run(svc, lib, actor, batch, terminal)
    assert final["state"] == "failed" and not final["retryable"]
    assert [f["status"] for f in final["files"]] == ["verified","verified","failed"]
    assert Counter(row["structData"]["title"] for row in cloud.ops.values()) == {"ok.pdf":1,"retry.pdf":2}
    assert set(cloud.docs) == {f["documentId"] for f in final["files"][:2]}
    for doc in cloud.docs.values():
        assert doc["structData"]["source_generation"] == "12" and doc["structData"]["space_id"] == lib.bu
        assert doc["content"]["uri"].startswith(f"gs://{lib.bucket}/{lib.folder}/")
    with pytest.raises(UploadIssue) as stale:
        svc.confirm_existing(lib, actor, str(uuid4()), [files[2]])
    assert stale.value.status == 409


def test_separate_admins_share_path_guard_and_do_not_import_twice():
    from app.services.existing_material_registrations import ExistingRegistration
    lib = CATALOG["misw-product-base_1795660923957"]
    cloud = OriginalsCloud(lib)
    svc = MaterialRegistrations(nullcontext, lambda *args:cloud)
    src = cloud.source("same.pdf")
    cloud.search_hits.add("same.pdf")
    owners = [(u+"@example.org",str(uuid4())) for u in ("a","b")]
    # These two approved journals predate exclusive admission. They must still
    # recover through the worker-side path guard when the new code starts.
    for actor, batch in owners:
        ctx = ExistingRegistration(lib, actor, batch, cloud)
        assert ctx.write(ctx.new([cloud.sources[src["path"]]]), "0")
    with ThreadPoolExecutor(2) as pool:
        first = list(pool.map(lambda who: svc.advance(lib,*who), owners))
    states = [s["state"] for s in first]
    assert sorted(states) == ["failed","importing"]
    winning = states.index("importing")
    assert run(svc,lib,*owners[winning],terminal)["state"] == "completed"
    assert svc.retry_once(lib,*owners[1-winning])[1]
    assert run(svc,lib,*owners[1-winning],terminal)["state"] == "completed"
    assert len(cloud.ops) == 1


def test_lost_import_receipt_waits_for_index_and_only_its_own_file():
    lib = CATALOG["misw-product-base_1795660923957"]
    cloud = OriginalsCloud(lib)
    now = [2_000_000_000.]
    svc = MaterialRegistrations(nullcontext, lambda *args:cloud, lambda:now[0])
    unknown = ("admin@example.org",str(uuid4()))
    other = ("admin@example.org",str(uuid4()))
    svc.confirm_existing(lib,*unknown,[cloud.source("first.pdf")])
    cloud.ambiguous = True
    run(svc,lib,*unknown,lambda r:r["state"] == "verifying")
    cloud.waiting = True
    now[0] += INDEX_WAIT + 1
    assert run(svc,lib,*unknown,terminal)["retryable"]
    svc.retry_once(lib,*unknown)
    assert run(svc,lib,*unknown,lambda r:r["state"] == "verifying")
    assert len(cloud.ops) == 1 and cloud.pending_checks >= 1
    svc.confirm_existing(lib,*other,[cloud.source("other.pdf")])
    cloud.search_hits.add("other.pdf")
    assert run(svc,lib,*other,terminal)["state"] == "completed"
    cloud.waiting = False
    op = cloud.ops["op-0"]
    cloud.docs[op["id"]] = op
    cloud.search_hits.add("first.pdf")
    assert run(svc,lib,*unknown,terminal)["state"] == "completed"
    assert cloud.pending_checks >= 1 and len(cloud.ops) == 2


def test_accepted_legacy_upload_is_detected_before_any_backfill_import(monkeypatch):
    from app.repositories.material_registration import RegistrationCloud
    from app.services.material_upload_batches import paths
    from test_material_registrations import ACTOR, LIB, scenario

    svc, fake, batch, ids, _ = scenario(("pre-upgrade.pdf",))
    accepted = svc.confirm(LIB, ACTOR, batch, ids)
    source = {"path": accepted["files"][0]["path"], "generation":"101"}
    receipts = paths(LIB, ACTOR)
    upload_record = fake.storage.receipt(f"{receipts}/batches/{batch}.json")[0]
    entry = upload_record["files"][0]
    row = fake.row(entry)  # the previously confirmed row predates source_generation
    assert "source_generation" not in row["structData"]
    cloud = RegistrationCloud(None, LIB)
    cloud.storage, cloud.index = fake.storage, fake.index
    metadata = fake.storage.metadata
    tags = {"monitor-owner":receipts.rsplit("/",1)[-1], "monitor-batch":batch, "monitor-file":ids[0]}
    monkeypatch.setattr(cloud.storage, "metadata", lambda path:{"generation":"101","metadata":tags}
                        if path == source["path"] else metadata(path))
    for _ in range(3):
        with pytest.raises(UploadIssue, match="進行中") as active:
            cloud.check_source_upload_receipt(source, row)
        assert active.value.status == 409
        svc.advance(LIB, ACTOR, batch)
    fake.op_state = "done"
    fake.docs.update(fake.rows)
    fake.search_hits.update(fake.rows)
    assert run(svc, LIB, ACTOR, batch, terminal)["state"] == "completed"
    cloud.check_source_upload_receipt(source, row)
    assert len(fake.imports) == 1


def test_upload_and_existing_flow_agree_on_new_metadata_but_accept_preupgrade_rows():
    from app.repositories.material_registration import RegistrationCloud
    from app.services.material_manifests import build_registration_row, encode_registration_manifest, matches_confirmed_row
    from app.services.existing_material_registrations import row_for
    lib = CATALOG["lcs-product-base_1791122993584"]
    entry = {"path":lib.folder + "/文書.pdf", "sha256":sha256(b"PDF").hexdigest(), "generation":"456"}
    upload = {"targetPath":entry["path"],"status":"uploaded","generation":"456","sha256":entry["sha256"]}
    current = RegistrationCloud(None, lib).row(upload)
    assert current == row_for(lib, {**entry, "manifestFormat":2})
    frozen = row_for(lib, entry)
    # Exact manifest from 7aa7a1b. Existing-original receipts use this SHA as their GCS path.
    assert sha256(encode_registration_manifest([frozen])).hexdigest() == "c4be883ca3353fb70aa1fb02cb5cefb6af7db679bc975d1f621649edf1e6cd80"
    assert matches_confirmed_row(current, frozen)
    previous = build_registration_row(lib, upload, entry["path"], legacy_ownership_fields=True)
    assert matches_confirmed_row(current, previous)
    wrong = deepcopy(previous)
    wrong["structData"]["title"] = "other"
    assert not matches_confirmed_row(current, wrong)
    stale = deepcopy(current)
    stale["structData"]["source_generation"] = "455"
    assert not matches_confirmed_row(current, stale)


def test_ordinary_upload_submits_the_exact_row_frozen_before_ownership_format_change(monkeypatch):
    import test_material_registrations as fixture
    from app.services.material_registrations import RegistrationContext
    from app.services.material_manifests import encode_registration_manifest

    lib = CATALOG["lcs-product-base_1791122993584"]
    monkeypatch.setattr(fixture, "LIB", lib)
    service, cloud, batch, ids, _ = fixture.scenario(("former.pdf",))
    service.confirm(lib, fixture.ACTOR, batch, ids)
    context = RegistrationContext(lib, fixture.ACTOR, batch, cloud)
    record, generation = context.read()
    old_row = record["entries"][ids[0]]["row"]
    old_row["structData"]["source_ownership"].update(owner=None, related_entities=[])
    frozen = encode_registration_manifest([old_row])
    assert cloud.storage.save_receipt(context.path, record, generation, {})

    service.advance(lib, fixture.ACTOR, batch)
    service.advance(lib, fixture.ACTOR, batch)
    assert cloud.manifest == frozen
    assert cloud.imports[0].endswith("/" + sha256(frozen).hexdigest() + "/manifest.jsonl")


def test_changed_source_during_unknown_import_is_observed_without_resubmission_then_unlocks():
    lib = CATALOG["misw-product-base_1795660923957"]
    cloud = OriginalsCloud(lib)
    now = [2_000_000_000.]
    svc = MaterialRegistrations(nullcontext, lambda *args:cloud, lambda:now[0])
    old = ("owner@example.org",str(uuid4()))
    claimant = ("new@example.org",str(uuid4()))
    src = cloud.source("edition.pdf")
    svc.confirm_existing(lib,*old,[src])
    cloud.ambiguous = cloud.waiting = True
    run(svc,lib,*old,lambda r:r["state"] == "verifying")
    new_generation = {**src, "generation":"13"}
    cloud.sources[src["path"]]["generation"] = "13"
    observed = svc.advance(lib,*old)
    assert observed["state"] == "verifying" and len(cloud.ops) == 1
    svc.confirm_existing(lib,*claimant,[new_generation])
    assert run(svc,lib,*claimant,terminal)["retryable"]
    now[0] += INDEX_WAIT+1
    blocked = run(svc,lib,*old,terminal)
    assert blocked["retryable"] and len(cloud.ops) == 1
    cloud.waiting = False
    svc.retry_once(lib,*old)
    retired = run(svc,lib,*old,terminal)
    assert not retired["retryable"] and "変更" in retired["files"][0]["error"]
    assert len(cloud.ops) == 1
    svc.retry_once(lib,*claimant)
    assert svc.advance(lib,*claimant)["state"] == "importing"


def test_ordinary_upload_confirmation_and_other_admin_backfill_share_one_import(monkeypatch):
    from app.repositories.material_registration import RegistrationCloud
    from test_material_registrations import ACTOR, LIB, legacy_consent, scenario

    normal, upload_cloud, upload_batch, ids, clock = scenario(("mixed.pdf",))
    original_cloud = OriginalsCloud(LIB)
    original_cloud.storage = upload_cloud.storage
    original_cloud.storage.http = None
    original_cloud.docs = upload_cloud.docs
    original = MaterialRegistrations(nullcontext, lambda *_:original_cloud, lambda:clock[0])
    person, batch = "another-admin@example.org", str(uuid4())
    selected = original_cloud.source("mixed.pdf")
    selected["generation"] = "101"
    original_cloud.sources[selected["path"]]["generation"] = "101"
    original_cloud.storage.generations[selected["path"]] = "101"
    monkeypatch.setattr(original_cloud,"hash_original",lambda src:sha256(b"mixed.pdf").hexdigest())
    monkeypatch.setattr(upload_cloud,"row",RegistrationCloud(None, LIB).row)
    assert original.confirm_existing(LIB,person,batch,[selected])[1]
    assert original.advance(LIB,person,batch)["state"] == "importing"
    with pytest.raises(UploadIssue) as conflict:
        normal.confirm(LIB,ACTOR,upload_batch,ids)
    assert conflict.value.status == 409
    # Previously admitted ordinary registrations remain safe across an upgrade.
    legacy_consent(normal, upload_batch, ids)
    assert run(normal,LIB,ACTOR,upload_batch,terminal)["retryable"]
    original_cloud.search_hits.add("mixed.pdf")
    completed = run(original,LIB,person,batch,terminal)
    assert completed["state"] == "completed"
    upload_cloud.search_hits.add(completed["files"][0]["documentId"])
    assert normal.retry_once(LIB,ACTOR,upload_batch)[1]
    assert run(normal,LIB,ACTOR,upload_batch,terminal)["state"] == "completed"
    assert len(original_cloud.ops) == 1 and not upload_cloud.imports


@pytest.fixture(params=["upload", "existing_original"])
def registration_at_index_readback(request, monkeypatch):
    from app.repositories.material_registration import RegistrationCloud
    from test_material_registrations import ACTOR, LIB, scenario

    reader = RegistrationCloud(None, LIB)
    filename = "registration-check.txt"
    if request.param == "upload":
        service, cloud, batch, ids, _ = scenario((filename,))
        monkeypatch.setattr(cloud, "row", reader.row)
        service.confirm(LIB, ACTOR, batch, ids)
        cloud.op_state = "done"
    else:
        cloud = OriginalsCloud(LIB)
        service = MaterialRegistrations(nullcontext, lambda *_: cloud)
        batch = str(uuid4())
        service.confirm_existing(LIB, ACTOR, batch, [cloud.source(filename)])

    run(service, LIB, ACTOR, batch, lambda receipt: receipt["state"] == "verifying")
    if request.param == "upload":
        manifest = json.loads(cloud.manifest)
    else:
        manifest, = cloud.manifests.values()

    # Match the Vertex document shape that produced the MisW false failure.
    # Search is a separate endpoint and may lag behind document GET.
    resource = f"{LIB.resource}/branches/0/documents/{manifest['id']}"
    document = {**deepcopy(manifest), "name": resource, "schemaId": "default_schema",
                "parentDocumentId": manifest["id"]}
    search_results = []

    def vertex_response(method, path, **kwargs):
        if method == "GET":
            assert path == f"{reader.index.docs}/{manifest['id']}"
            return deepcopy(document)
        assert method == "POST" and path == LIB.resource + "/servingConfigs/default_config:search"
        assert kwargs["json"]["query"] == filename
        return {"results": search_results}

    monkeypatch.setattr(reader.index, "_api", vertex_response)
    monkeypatch.setattr(cloud, "final_inventory", lambda: directory_inventory(
        LIB, {document["content"]["uri"].removeprefix(f"gs://{LIB.bucket}/"): manifest["structData"]["source_generation"]},
        [document]))
    monkeypatch.setattr(cloud, "current_document", reader.current_document)
    monkeypatch.setattr(cloud.index, "searchable", reader.index.searchable)
    return lambda: service.advance(LIB, ACTOR, batch), document, search_results


def test_self_parent_registration_waits_for_exact_search_hit(registration_at_index_readback):
    advance, document, results = registration_at_index_readback
    assert advance()["state"] == "verifying"
    other = document["name"].rsplit("/", 1)[0] + "/unrelated"
    results.append({"chunk": {"name": other + "/chunks/1"}})
    waiting = advance()
    assert waiting["state"] == "verifying"
    assert waiting["files"][0]["status"] != "verified"

    results.append({"chunk": {"name": document["name"] + "/chunks/1"}})
    completed = advance()
    assert completed["state"] == "completed" and completed["files"][0]["status"] == "verified"
    assert advance()["state"] == "completed"


@pytest.mark.parametrize("field,value", [
    ("parentDocumentId", "another-parent"),
    ("aclInfo", {}),
    ("schemaId", "custom-schema"),
    ("content_sha256", "0" * 64),
])
def test_registration_rejects_conflicting_searchable_document(registration_at_index_readback, field, value):
    advance, document, results = registration_at_index_readback
    target = document["structData"] if field == "content_sha256" else document
    target[field] = value
    results.append({"chunk": {"name": document["name"] + "/chunks/1"}})
    rejected = advance()
    assert rejected["state"] == "failed" and not rejected["retryable"]
    assert rejected["files"][0]["status"] != "verified"


@pytest.mark.parametrize("change", ["generation", "ownership", "document", "search"])
def test_batch_completion_rechecks_earlier_existing_original(change):
    lib = CATALOG["misw-product-base_1795660923957"]
    cloud = OriginalsCloud(lib)
    svc = MaterialRegistrations(nullcontext, lambda *_: cloud)
    who = ("admin@example.org", str(uuid4()))
    files = [cloud.source(name) for name in ("first.pdf", "last.pdf")]
    svc.confirm_existing(lib, *who, files)
    cloud.search_hits.add("first.pdf")
    first = run(svc, lib, *who, lambda r: r["files"][0]["status"] == "verified")
    document_id = first["files"][0]["documentId"]
    if change == "generation":
        cloud.sources[files[0]["path"]]["generation"] = "13"
    elif change == "ownership":
        cloud.docs[document_id] = {**cloud.docs[document_id], "parentDocumentId": "another-doc"}
    elif change == "document":
        del cloud.docs[document_id]
    else:
        cloud.search_hits.remove("first.pdf")
    cloud.search_hits.add("last.pdf")
    snapshot = run(svc, lib, *who, lambda r: r["files"][1]["status"] == "verified")
    if change in {"generation", "ownership"}:
        assert snapshot["state"] == "failed" and not snapshot["retryable"]
    else:
        assert snapshot["state"] == "verifying"
    assert snapshot["files"][0]["status"] != "verified" and svc.get(lib, *who) == snapshot
    assert len(cloud.ops) == 2


def test_failed_existing_preparation_keeps_path_until_its_protection_is_released():
    from app.domain.material_paths import path_reservation
    from app.services.existing_material_registrations import ExistingRegistration, released_existing_path

    lib = CATALOG["misw-product-base_1795660923957"]
    cloud = OriginalsCloud(lib)
    owner, batch = "admin@example.org", str(uuid4())
    ctx = ExistingRegistration(lib, owner, batch, cloud)
    src = cloud.source("protected.pdf")
    record = ctx.new([cloud.sources[src["path"]]])
    key, entry = next(iter(record["entries"].items()))
    entry.update(status="failed", resume="prepared", retryable=True, error="cleanup pending",
                 holdingSources=True, attemptToken=str(uuid4()))
    assert cloud.storage.save_receipt(ctx.path, record, "0", {})
    marker = {"existingBatch":batch, "owner":ctx.owner, "fileId":key}
    path = path_reservation(lib, src["path"])
    assert not released_existing_path(cloud.storage, lib, path, marker)
    entry.pop("holdingSources")
    assert cloud.storage.save_receipt(ctx.path, record, "1", {})
    assert released_existing_path(cloud.storage, lib, path, marker)


def test_failed_operation_with_conflicting_document_releases_its_path():
    from app.domain.material_paths import path_reservation
    from app.services.existing_material_registrations import ExistingRegistration, released_existing_path

    lib = CATALOG["misw-product-base_1795660923957"]
    cloud = OriginalsCloud(lib)
    who = ("admin@example.org", str(uuid4()))
    svc = MaterialRegistrations(nullcontext, lambda *_: cloud)
    src = cloud.source("conflict.pdf")
    svc.confirm_existing(lib, *who, [src])
    run(svc, lib, *who, lambda r: r["files"][0]["stage"] == "importing")
    row, = cloud.ops.values()
    cloud.docs[row["id"]] = {**row, "parentDocumentId": "some-other-parent"}
    cloud.rejections.add("conflict.pdf")
    terminal_view = run(svc, lib, *who, terminal)
    assert not terminal_view["retryable"] and not cloud.storage.holds
    ctx = ExistingRegistration(lib, *who, cloud)
    key = terminal_view["files"][0]["fileId"]
    assert released_existing_path(cloud.storage, lib, path_reservation(lib, src["path"]),
                                  {"existingBatch":who[1], "owner":ctx.owner, "fileId":key})


@pytest.mark.parametrize("workflow", ["existing", "uploaded", "old_upload"])
@pytest.mark.parametrize("directory_case", ["duplicate_id", "duplicate_citation", "incomplete", "not_listed"])
def test_first_batch_completion_uses_one_live_directory_for_every_file(workflow, directory_case, monkeypatch):
    import test_material_registrations as ordinary
    lib, actor = ordinary.LIB, ordinary.ACTOR
    names = ("first.pdf", "last.pdf")
    if workflow == "existing":
        batch = str(uuid4())
        cloud = OriginalsCloud(lib)
        svc = MaterialRegistrations(nullcontext, lambda *_: cloud)
        svc.confirm_existing(lib, actor, batch, [cloud.source(name) for name in names])
        run(svc, lib, actor, batch, lambda r: all(f["stage"] == "verifying" for f in r["files"]))
        first, last = cloud.docs.values()
        first_hit, last_hit = names
        generations = {path: src["generation"] for path, src in cloud.sources.items()}
    else:
        svc, cloud, batch, ids, _ = ordinary.scenario(names)
        if workflow == "old_upload":
            ordinary.legacy_consent(svc, batch, ids)
        else:
            svc.confirm(lib, actor, batch, ids)
        cloud.op_state = "done"
        run(svc, lib, actor, batch, lambda r: r["state"] == "verifying" and
            (workflow == "old_upload" or all(f["stage"] == "verifying" for f in r["files"])))
        cloud.docs.update(cloud.rows)
        first, last = cloud.rows.values()
        first_hit, last_hit = first["id"], last["id"]
        generations = cloud.storage.generations
    cloud.search_hits.add(first_hit)
    run(svc, lib, actor, batch, lambda r: r["files"][0]["status"] == "verified")
    cloud.search_hits.add(last_hit)
    documents = list(cloud.docs.values())
    if directory_case.startswith("duplicate"):
        other = {**deepcopy(first), "id": "external-extra-doc"}
        if directory_case == "duplicate_citation":
            other["content"]["uri"] = f"gs://{lib.bucket}/{lib.folder}/another.pdf"
        documents.append(other)
    elif directory_case == "not_listed":
        documents.remove(first)
    calls = []
    def final_inventory():
        calls.append(1)
        return directory_inventory(lib, generations, documents, complete=directory_case != "incomplete")
    monkeypatch.setattr(cloud, "final_inventory", final_inventory)
    view = run(svc, lib, actor, batch, lambda _: bool(calls))
    assert len(calls) == 1 and view["state"] != "completed" and svc.get(lib, actor, batch) == view
    if directory_case.startswith("duplicate"):
        assert view["state"] == "failed" and view["files"][0]["status"] == "failed"
        expected = "複数の文書ID" if directory_case == "duplicate_id" else "SharePoint"
        assert expected in view["files"][0]["error"]
        assert view["files"][1]["status"] == "verified"
    else:
        assert view["state"] == "verifying"
        old_count = len(cloud.ops if workflow == "existing" else cloud.imports)
        monkeypatch.setattr(cloud, "final_inventory", lambda: directory_inventory(lib, generations, cloud.docs.values()))
        recovered = run(svc, lib, actor, batch, terminal)
        assert recovered["state"] == "completed"
        assert len(cloud.ops if workflow == "existing" else cloud.imports) == old_count
