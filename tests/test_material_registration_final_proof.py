from contextlib import nullcontext
from copy import deepcopy
from uuid import uuid4

import pytest

from app.services.material_registrations import MaterialRegistrations
from app.services.material_upload_batches import paths
from app.repositories.material_catalog import MaterialCatalog
from app.repositories.material_directory_requests import receipt_files
from test_material_existing_registration_work import OriginalsCloud, run, terminal
from test_material_registrations import ACTOR, LIB, legacy_consent, scenario


def ready_registration(flow):
    names = ("proof.pdf", "sibling.pdf") if flow != "single" else ("proof.pdf",)
    if flow == "existing":
        cloud = OriginalsCloud(LIB)
        service = MaterialRegistrations(nullcontext, lambda *_: cloud)
        batch = str(uuid4())
        files = [cloud.source(name) for name in names]

        def confirm():
            return service.confirm_existing(LIB, ACTOR, batch, files)

        confirm()
        run(service, LIB, ACTOR, batch, lambda view: all(f["stage"] == "verifying" for f in view["files"]))
        cloud.search_hits.update(names)
    else:
        service, cloud, batch, keys, _ = scenario(names)

        def confirm():
            return service.accept_once(LIB, ACTOR, batch, keys)

        if flow == "legacy":
            legacy_consent(service, batch, keys)
        else:
            confirm()
        cloud.op_state = "done"
        run(service, LIB, ACTOR, batch,
            lambda view: (all(f.get("stage") == "verifying" for f in view["files"])
                          if flow == "multi" else view["state"] == "verifying"))
        cloud.docs.update(cloud.rows)
        cloud.search_hits.update(cloud.rows)
    return service, cloud, batch, confirm


@pytest.mark.parametrize("flow", ["existing", "single", "multi", "legacy"])
@pytest.mark.parametrize("change", ["missing_id", "wrong_metadata", "replaced_manifest", "replaced_source"])
def test_final_hit_must_be_followed_by_exact_reads_and_repeat_confirm_matches_get(flow, change):
    svc, cloud, batch, confirm = ready_registration(flow)
    queries, listing = cloud.searchable, cloud.final_inventory
    originals = deepcopy(cloud.docs)
    imports = cloud.ops if flow == "existing" else cloud.imports
    count = len(imports)
    affected = next(row for row in originals.values() if row["structData"]["title"] == "proof.pdf")
    armed, fired = [], []

    def inventory():
        observed = listing()
        armed.append(True)
        return observed

    def search(row, **kwargs):
        hit = queries(row, **kwargs)
        if armed and hit and not fired and row["id"] == affected["id"]:
            fired.append(True)
            if change == "missing_id":
                del cloud.docs[row["id"]]
            elif change == "wrong_metadata":
                altered = deepcopy(row)
                altered["structData"]["title"] = "unapproved title"
                cloud.docs[row["id"]] = altered
            elif change == "replaced_manifest":
                for path in list(cloud.storage.generations):
                    if path.endswith("/manifest.jsonl"):
                        cloud.storage.generations[path] = "404"
            else:
                path = LIB.folder + "/proof.pdf"
                cloud.storage.generations[path] = "404"
                if flow == "existing":
                    cloud.sources[path]["generation"] = "404"
        return hit

    cloud.final_inventory, cloud.searchable = inventory, search
    durable = run(svc, LIB, ACTOR, batch, lambda _: bool(fired))
    assert durable["state"] != "completed"
    again, created = confirm()
    assert not created and again == svc.get(LIB, ACTOR, batch)
    assert again["state"] != "completed" and len(imports) == count
    if change == "missing_id":
        cloud.docs.update(originals)
        assert run(svc, LIB, ACTOR, batch, terminal)["state"] == "completed"
        assert confirm() == (svc.get(LIB, ACTOR, batch), False)
        assert len(imports) == count


@pytest.mark.parametrize("flow", ["existing", "single", "multi", "legacy"])
def test_durable_completion_is_observed_again_on_repeat_confirmation(flow):
    svc, cloud, batch, confirm = ready_registration(flow)
    assert run(svc, LIB, ACTOR, batch, terminal)["state"] == "completed"
    imports = cloud.ops if flow == "existing" else cloud.imports
    count = len(imports)
    cloud.search_hits.clear()
    view, created = confirm()
    assert not created and view == svc.get(LIB, ACTOR, batch)
    assert view["state"] == "verifying" and view["observationOnly"] and len(imports) == count


@pytest.mark.parametrize("flow", ["existing", "single", "multi", "legacy"])
def test_completed_registration_deletes_temporary_manifest_and_stays_registered(flow, monkeypatch):
    svc, cloud, batch, confirm = ready_registration(flow)
    manifests_before = [p for p in cloud.storage.generations if p.endswith("/manifest.jsonl")]
    assert manifests_before
    assert run(svc, LIB, ACTOR, batch, terminal)["state"] == "completed"
    manifests_after = [p for p in cloud.storage.generations if p.endswith("/manifest.jsonl")]
    assert manifests_after == []
    monkeypatch.setattr("app.repositories.material_registration.RegistrationCloud", lambda *_: cloud)
    owner = paths(LIB, ACTOR).rsplit("/", 1)[-1]
    facts = receipt_files(None, LIB, owner, batch)
    path = LIB.folder + "/proof.pdf"
    (name, generation), fact = next(item for item in facts.items() if item[0][0] == path)
    assert fact["manifest_version"] is None
    row = {"path": name, "generation": generation, "docIds": [fact["approved_row"]["id"]]}
    catalog = MaterialCatalog(nullcontext)
    assert catalog._receipt_state(LIB, row, [fact], inventory=cloud.final_inventory())["registrationStatus"] == "registered"
    reopened = svc.get(LIB, ACTOR, batch)
    assert reopened["state"] == "completed"
    assert confirm() == (reopened, False)


@pytest.mark.parametrize("flow", ["existing", "single", "multi", "legacy"])
@pytest.mark.parametrize("hit", [True, False])
def test_folder_reopen_and_repeat_confirmation_reject_the_same_changed_manifest_for_historical_receipt(flow, hit, monkeypatch):
    svc, cloud, batch, confirm = ready_registration(flow)
    manifests_before = {p: g for p, g in cloud.storage.generations.items() if p.endswith("/manifest.jsonl")}
    assert run(svc, LIB, ACTOR, batch, terminal)["state"] == "completed"
    # Simulate a historical receipt created before automatic manifest cleanup.
    cloud.storage.generations.update(manifests_before)
    with svc.context(LIB, ACTOR, batch) as ctx:
        record, version = ctx.read()
        record.pop("manifestCleaned", None)
        for entry in record["entries"].values():
            entry.pop("manifestCleaned", None)
        assert ctx.write(record, version)
    monkeypatch.setattr("app.repositories.material_registration.RegistrationCloud", lambda *_: cloud)
    owner = paths(LIB, ACTOR).rsplit("/", 1)[-1]
    facts = receipt_files(None, LIB, owner, batch)
    path = LIB.folder + "/proof.pdf"
    (name, generation), fact = next(item for item in facts.items() if item[0][0] == path)
    row = {"path": name, "generation": generation, "docIds": [fact["approved_row"]["id"]]}
    catalog = MaterialCatalog(nullcontext)

    def listing():
        return catalog._receipt_state(LIB, row, [fact], inventory=cloud.final_inventory())

    assert listing()["registrationStatus"] == "registered"
    manifest_path, _ = fact["manifest_version"]
    cloud.storage.generations[manifest_path] = "789"
    if not hit:
        cloud.search_hits.clear()
    folder = listing()
    reopened = svc.get(LIB, ACTOR, batch)
    duplicate, created = confirm()
    assert not created and duplicate == reopened
    failed = next(f for f in reopened["files"] if f["path"] == path)
    assert failed["status"] == "failed" and failed["reasonCode"] == folder["reasonCode"] == "identity_conflict"
    assert folder["registrationStatus"] == "review" and folder["reason"] == failed["error"]


@pytest.mark.parametrize("old_receipt", [False, True])
def test_partial_legacy_manifest_never_certifies_a_file_outside_its_row_set(old_receipt):
    svc, cloud, batch, keys, _ = scenario(("earlier.pdf", "latest.pdf"))
    legacy_consent(svc, batch, keys)
    for _ in keys:
        svc.advance(LIB, ACTOR, batch)
    prior_path, = [path for path in cloud.storage.generations if path.endswith("manifest.jsonl")]
    first, second = cloud.rows.values()
    cloud.docs[first["id"]] = first
    cloud.search_hits.add(first["id"])
    assert svc.advance(LIB, ACTOR, batch)["state"] == "importing"
    cloud.op_state = "done"
    cloud.docs[second["id"]] = second
    cloud.search_hits.add(second["id"])
    manifests_before = {p: g for p, g in cloud.storage.generations.items() if p.endswith("manifest.jsonl")}
    assert run(svc, LIB, ACTOR, batch, terminal)["state"] == "completed"
    # Simulate a historical receipt created before automatic manifest cleanup.
    cloud.storage.generations.update(manifests_before)
    with svc.context(LIB, ACTOR, batch) as ctx:
        record, generation = ctx.read()
        record.pop("manifestCleaned", None)
        if old_receipt:
            # A previously released worker did not pin the earlier subset.
            del record["entries"][keys[0]]["priorManifest"]
        assert ctx.write(record, generation)
    if not old_receipt:
        cloud.storage.generations[prior_path] = "998"
    view = svc.get(LIB, ACTOR, batch)
    assert [f["status"] for f in view["files"]] == ["failed", "verified"]
    assert view["files"][0]["reasonCode"] == "identity_conflict"
    assert len(cloud.imports) == 1


def test_legacy_preparing_receipt_cannot_show_a_verified_file_without_its_manifest_generation(monkeypatch):
    svc, cloud, batch, confirm = ready_registration("legacy")
    assert run(svc, LIB, ACTOR, batch, terminal)["state"] == "completed"
    with svc.context(LIB, ACTOR, batch) as ctx:
        record, generation = ctx.read()
        record["phase"] = "preparing"
        record.pop("manifestCleaned", None)
        del record["manifestGeneration"]
        key, sibling = record["entries"]
        record["entries"][sibling]["status"] = "pending"
        ctx.validate(record)
        assert ctx.write(record, generation)
        path = ctx.items[key]["targetPath"]
    view = svc.get(LIB, ACTOR, batch)
    proof = next(f for f in view["files"] if f["path"] == path)
    assert proof["status"] == "failed" and proof["reasonCode"] == "identity_conflict"
    assert confirm() == (view, False)
    monkeypatch.setattr("app.repositories.material_registration.RegistrationCloud", lambda *_: cloud)
    facts = receipt_files(None, LIB, paths(LIB, ACTOR).rsplit("/", 1)[-1], batch)
    fact = facts[(path, "101")]
    row = {"path": path, "generation": "101", "docIds": [fact["approved_row"]["id"]]}
    folder = MaterialCatalog(nullcontext)._receipt_state(LIB, row, [fact], inventory=cloud.final_inventory())
    assert (folder["registrationStatus"], folder["reason"]) == ("review", proof["error"])

@pytest.mark.parametrize("flow", ["single", "multi", "existing", "legacy"])
def test_manifest_change_before_worker_finishes_matches_folder_immediately_and_after_settlement(flow, monkeypatch):
    svc, cloud, batch, confirm = ready_registration(flow)
    monkeypatch.setattr("app.repositories.material_registration.RegistrationCloud", lambda *_: cloud)
    path = LIB.folder + "/proof.pdf"
    owner = paths(LIB, ACTOR).rsplit("/", 1)[-1]
    imports = cloud.ops if flow == "existing" else cloud.imports
    submitted = len(imports)
    def current_folder():
        facts = receipt_files(None, LIB, owner, batch)
        identity, fact = next(item for item in facts.items() if item[0][0] == path)
        row = {"path": path, "generation": identity[1], "docIds": [fact["approved_row"]["id"]]}
        result = MaterialCatalog(nullcontext)._receipt_state(LIB, row, [fact], inventory=cloud.final_inventory())
        return result, fact["manifest_version"][0]

    _, manifest_path = current_folder()
    cloud.storage.generations[manifest_path] = "987"
    # A missing search hit used to hide the already conclusive version mismatch.
    cloud.search_hits.clear()

    def check():
        folder, _ = current_folder()
        view, created = confirm()
        assert not created and view == svc.get(LIB, ACTOR, batch)
        file = next(f for f in view["files"] if f["path"] == path)
        assert folder["registrationStatus"] == "review"
        assert file["status"] == "failed"
        assert file["reasonCode"] == folder["reasonCode"] == "identity_conflict"
        assert file["error"] == folder["reason"]
        assert len(imports) == submitted

    check()
    cloud.search_hits.update(cloud.rows if flow != "existing" else ("sibling.pdf",))
    run(svc, LIB, ACTOR, batch, terminal)
    check()

@pytest.mark.parametrize("flow", ["existing", "single", "multi", "legacy"])
def test_only_a_committed_successor_explains_the_absent_approved_source(flow, monkeypatch):
    from app.domain.rag_versions import digest
    from app.repositories.material_lineage import record_retirement
    from app.repositories.material_registration import RegistrationCloud

    service, cloud, batch, confirm = ready_registration(flow)
    assert run(service, LIB, ACTOR, batch, terminal)["state"] == "completed"
    path = LIB.folder + "/proof.pdf"
    with service.context(LIB, ACTOR, batch) as ctx:
        record, _ = ctx.read()
        key = next(f["fileId"] for f in ctx.public(record)["files"] if f["path"] == path)
        entry = record["entries"][key]
        doc_id = ctx.row(entry)["id"] if flow == "existing" else entry["row"]["id"]
        old = {"path": path, "generation": entry["generation"], "docId": doc_id}

    # Preserve the cloud fixture's HTTP-free storage and use the real GCS
    # missing-generation rule, including for older upload receipts.
    monkeypatch.setattr(cloud, "check_generation", RegistrationCloud.check_generation.__get__(cloud))
    del cloud.storage.generations[path]
    cloud.docs.pop(doc_id)
    base = paths(LIB, ACTOR)
    owner = base.rsplit("/", 1)[-1]
    later = str(uuid4())
    file = {"fileId": str(uuid4()), "old": old, "stage": "completed", "frozen": {"old": old}}
    plan = {"operationId": later, "items": [{"fileId": file["fileId"]}]}
    successor = {"library": LIB.id, "bu": LIB.bu, "operationId": later, "plan": plan,
                 "binding": digest([base, plan]), "files": [file]}
    successor["settledEditions"] = record_retirement(cloud.storage, LIB, successor, file, owner)
    # A prepared marker without the durable committing receipt proves nothing.
    unaccounted, created = confirm()
    assert not created and unaccounted == service.get(LIB, ACTOR, batch)
    affected = next(f for f in unaccounted["files"] if f["path"] == path)
    assert affected["reasonCode"] == "identity_conflict" and not affected.get("supersededBy")
    assert cloud.storage.save_receipt(f"{base}/mutations/{later}.json", successor, "0", {})
    archived, created = confirm()
    assert not created and archived == service.get(LIB, ACTOR, batch)
    affected = next(f for f in archived["files"] if f["path"] == path)
    assert affected["status"] == "verified" and affected["supersededBy"] == later
    assert archived["state"] == "completed"


@pytest.mark.parametrize("flow", ["existing", "single", "multi", "legacy"])
def test_changed_manifest_is_reported_even_if_vertex_cannot_be_read(flow, monkeypatch):
    service, cloud, batch, confirm = ready_registration(flow)
    manifests_before = {p: g for p, g in cloud.storage.generations.items() if p.endswith("/manifest.jsonl")}
    assert run(service, LIB, ACTOR, batch, terminal)["state"] == "completed"
    # Simulate a historical receipt created before automatic manifest cleanup.
    cloud.storage.generations.update(manifests_before)
    with service.context(LIB, ACTOR, batch) as ctx:
        record, version = ctx.read()
        record.pop("manifestCleaned", None)
        for entry in record["entries"].values():
            entry.pop("manifestCleaned", None)
        assert ctx.write(record, version)
    monkeypatch.setattr("app.repositories.material_registration.RegistrationCloud", lambda *_: cloud)
    path = LIB.folder + "/proof.pdf"
    owner = paths(LIB, ACTOR).rsplit("/", 1)[-1]
    identity, fact = next(item for item in receipt_files(None, LIB, owner, batch).items() if item[0][0] == path)
    manifest_path, _ = fact["manifest_version"]
    cloud.storage.generations[manifest_path] = "555"
    original = cloud.current_document
    def read_document(row, **kwargs):
        assert row["id"] != fact["approved_row"]["id"], "a known manifest mismatch must precede the Vertex read"
        return original(row, **kwargs)
    monkeypatch.setattr(cloud, "current_document", read_document)
    from types import SimpleNamespace
    from app.repositories.material_catalog import InventoryUnavailable
    def unavailable(_lib):
        raise InventoryUnavailable("Vertex document listing unavailable")
    service.catalog = SimpleNamespace(observation_inventory=unavailable)
    folder = MaterialCatalog(nullcontext)._receipt_state(LIB, {"path": path, "generation": identity[1]}, [fact],
                                                         inventory=cloud.final_inventory())
    reopened, created = confirm()
    affected = next(f for f in reopened["files"] if f["path"] == path)
    assert not created and (folder["registrationStatus"], affected["status"]) == ("review", "failed")
    assert folder["reasonCode"] == affected["reasonCode"] == "identity_conflict"

@pytest.mark.parametrize("kind", ["registration", "replacement", "restoration"])
@pytest.mark.parametrize("present", [False, True])
def test_old_directory_selection_uses_exact_confirmed_generation_without_a_folder_locator(kind, present, monkeypatch):
    from test_material_registrations import Store

    catalog = MaterialCatalog(nullcontext)
    source = {"path": LIB.folder + "/proof.pdf", "generation": "21"}
    if kind == "restoration":
        fact = {"restoration": ({}, {"docId": "old-doc", **source}), "restoration_stage": "restored"}
    else:
        fact = {"approved_row": {"id": "old-doc"}, "status": "verified"}
        if kind == "replacement":
            fact["replacement_entry"] = {"stage": "completed"}
    storage = Store()
    monkeypatch.setattr("app.repositories.material_storage.MaterialStorage", lambda *_: storage)
    catalog._receipt_rows = lambda lib, selected, tags, *, targeted: {source["path"]: [fact]}
    missing = [] if present else [source["path"]]
    changed = [source["path"]] if present else []
    files = [{**source, "name": "proof.pdf", "generation": "37"}] if present else []
    unavailable = []
    catalog._check_unlinked_outputs(LIB, [source], files, missing, unavailable, changed)
    assert not missing and not unavailable
    row, = files
    assert row["registrationStatus"] == "review" and row["reasonCode"] == "identity_conflict"
    assert row["approvedDocumentId"] == "old-doc" and row["approvedGeneration"] == "21"
    assert row["sourceStatus"] == ("present" if present else "missing")
    assert row["generation"] == ("37" if present else "21") and not row["documentId"]


def test_storage_delete_manifest_uses_generation_precondition_and_rejects_non_manifests():
    from types import SimpleNamespace
    from app.repositories.material_storage import MaterialStorage

    calls = []

    class FakeHttp:
        def __init__(self, status_code):
            self.status_code = status_code

        def delete(self, url, *, params, timeout):
            calls.append((url, params))
            return SimpleNamespace(status_code=self.status_code, raise_for_status=lambda: None)

    manifest = f"_monitor_uploads/v1/{LIB.bu}/{LIB.id}/owner/registrations/b/h/manifest.jsonl"
    assert MaterialStorage(FakeHttp(204), LIB).delete_manifest(manifest, "99") is True
    assert calls[-1][1] == {"ifGenerationMatch": "99"}
    assert MaterialStorage(FakeHttp(404), LIB).delete_manifest(manifest, "99") is False
    assert MaterialStorage(FakeHttp(412), LIB).delete_manifest(manifest, "99") is False
    with pytest.raises(ValueError):
        MaterialStorage(FakeHttp(204), LIB).delete_manifest(LIB.folder + "/real.pdf", "99")
    with pytest.raises(ValueError):
        MaterialStorage(FakeHttp(204), LIB).delete_manifest(manifest, "not-a-gen")
