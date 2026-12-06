"""Exercise the actual 88e image contract while the original dashboard still serves everyone."""
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from requests import HTTPError

from app import material_registration_contract as contract
from app.services import material_registration_ingress as ingress
from scripts import material_writer_preflight as audit, routine_release
from scripts.release_workloads import RAG_FENCE_ENV, RAG_FENCE_VERSION, RAG_JOB
from test_material_writer_preflight import Cloud, IMAGE, PREVIOUS, REGION, TARGET, WEB_SERVICE, revision, worker
from test_material_registration_ingress import NEW, OLD, routing, revision_options

FLAGS = {key: "false" for key in contract.FEATURE_FLAGS}
EARLIER = WEB_SERVICE + "-still-finishing"
PAUSE_IMAGE = contract.PAUSABLE_MATERIAL_IMAGE
RETIRED = {"type": "Active", "status": "False", "reason": "Retired"}


def paused_cloud():
    cloud = Cloud(upload=True, mutate=True)
    cloud.revisions[TARGET]["spec"]["containers"][0]["env"].append({"name": RAG_FENCE_ENV, "value": RAG_FENCE_VERSION})
    cloud.revisions[PREVIOUS] = revision(PREVIOUS, PAUSE_IMAGE, FLAGS)
    cloud.revisions[PREVIOUS]["spec"]["containers"][0].update(command=contract.PAUSED_LEGACY_COMMAND, args=contract.PAUSED_LEGACY_ARGS)
    return cloud


def add_legacy_job(cloud, image):
    job = worker(RAG_JOB, image, audit.LEGACY_MODULE)
    job["metadata"].update(generation=1)
    job["status"] = {"observedGeneration": 1, "conditions": [{"type": "Ready", "status": "True"}]}
    cloud.jobs.append(job)
    return job


@pytest.mark.parametrize("fixed_job", [None, PAUSE_IMAGE])
def test_proven_pause_and_drain_pass_while_old_dashboard_retains_100_percent(fixed_job):
    cloud = paused_cloud()
    if fixed_job:
        add_legacy_job(cloud, fixed_job)
    # This untagged revision accepted HTTP before the pause and has no request
    # marker. A "Retiring" controller condition is not proof that it stopped.
    prior = revision(EARLIER, PAUSE_IMAGE, contract.FEATURE_FLAGS)
    cloud.revisions[EARLIER] = prior
    prior["status"]["conditions"] = [{**RETIRED, "reason": "Retiring"}]
    cloud.revisions[WEB_SERVICE + "-history"] = revision(WEB_SERVICE + "-history", contract.PRE_MATERIALS_IMAGE, {})
    cloud.revisions[WEB_SERVICE + "-same"] = revision(WEB_SERVICE + "-same", IMAGE, contract.registration_environment(IMAGE, upload_enabled=True))
    live = cloud.inventory()
    assert live["retiringRevisions"] == [EARLIER]
    with pytest.raises(ValueError, match=EARLIER):
        audit.require_material_cutover(live)
    prior["status"]["conditions"] = [RETIRED]
    execution = {"metadata": {"name": "original-run", "labels": {"run.googleapis.com/job": contract.JOB_NAME}}, "status": {}}
    cloud.executions.append(execution)
    with pytest.raises(ValueError, match="original-run"):
        audit.require_material_cutover(cloud.inventory())
    execution["status"]["completionTime"] = "2026-12-06T00:00:00Z"
    result = cloud.inventory()
    assert (PREVIOUS, "", 100) in result["routes"] and (TARGET, "candidate", 0) in result["routes"]
    proof = next(row for row in result["ingress"] if row["revision"] == PREVIOUS)
    assert proof["compatible"] and proof["pauseHoldsTraffic"] and proof["retiringRevisions"] == []
    assert proof["legacyApi"] == "startup-disabled"
    audit.require_material_cutover(result)

    # The release's earlier freeze and final unlock checks must also classify
    # this real paused revision correctly, including a retained old URL.
    verified = object.__new__(routine_release.Cloud)
    verified.gcloud, verified.m = cloud.call, {"revision": TARGET, "image": IMAGE}
    pending = []
    assert verified.legacy_rag_revisions(cloud.service, cloud.revisions[TARGET], unfenced=pending) == []
    assert pending == []


@pytest.mark.parametrize("changes", ["default-command", "different-command", "different-args", "other-image", "one-flag-on", "volumes", "account"])
def test_old_pause_does_not_trust_drift_or_missing_proof(changes):
    cloud = paused_cloud()
    old = cloud.revisions[PREVIOUS]
    container = old["spec"]["containers"][0]
    if changes == "default-command":
        container.pop("command")
        container.pop("args")
    elif changes == "different-command":
        container["command"] = ["python3"]
    elif changes == "different-args":
        container["args"] = ["-c", "pass"]
    elif changes == "other-image":
        old["status"]["imageDigest"] = IMAGE
    elif changes == "one-flag-on":
        container["env"][0]["value"] = "true"
    elif changes == "account":
        old["spec"]["serviceAccountName"] = "another"
    else:
        old["spec"]["volumes"] = [{"name": "override"}]
    with pytest.raises(ValueError):
        audit.require_material_cutover(cloud.inventory())


def test_unroute_alone_does_not_prove_a_legacy_process_finished():
    cloud = Cloud()
    row = revision(EARLIER, PAUSE_IMAGE, contract.FEATURE_FLAGS)
    cloud.revisions[EARLIER] = row
    with pytest.raises(ValueError, match=EARLIER):
        audit.require_material_cutover(cloud.inventory())
    row["status"]["conditions"] = [RETIRED]
    audit.require_material_cutover(cloud.inventory())


@pytest.mark.parametrize("bad_row", [None, {"metadata": "unknown"}])
def test_malformed_revision_inventory_is_unverified(bad_row):
    with pytest.raises(ValueError, match="revision inventory"):
        contract.retiring_web_writers([bad_row], [NEW], IMAGE)


def test_same_revision_alias_waits_for_old_writer_to_finish(routing, monkeypatch):
    service, _, _, _ = routing
    service.update(traffic=[{"tag": "candidate", "revision": NEW}, {"percent": 100, "revision": NEW}],
                   trafficStatuses=[{"tag": "candidate", "percent": 100, "revision": NEW}])
    running = revision(EARLIER, PAUSE_IMAGE, contract.FEATURE_FLAGS)
    running["status"]["conditions"] = [{"type": "Active", "status": "True"}]
    listed = []
    with ingress.authenticated_session() as original:
        def get(url, **kwargs):
            if url != ingress.REVISIONS:
                return original.get(url, **kwargs)
            listed.append(url)
            data = {"kind": "RevisionList", "items": [revision(NEW, IMAGE, {}), running]}
            return SimpleNamespace(json=lambda: data, raise_for_status=lambda: None)
        monkeypatch.setattr(ingress, "authenticated_session", lambda: nullcontext(SimpleNamespace(get=get)))
        assert ingress.registration_access_reason() == ingress.MIXED
        running["status"]["conditions"] = [RETIRED]
        assert ingress.registration_access_reason() == ""
        assert ingress.registration_access_reason() == ""
        assert len(listed) == 2
        service.update(generation="13", observedGeneration="13")
        assert ingress.registration_access_reason() == ""
        assert len(listed) == 3


def test_candidate_preview_stays_readonly_then_retained_paused_tag_is_rechecked(routing, revision_options, monkeypatch):
    service, _, _, extra = routing
    revision_options[OLD] = {"actual": PAUSE_IMAGE, "container": {"command": contract.PAUSED_LEGACY_COMMAND,
                                                                "args": contract.PAUSED_LEGACY_ARGS}}
    extra[OLD] = [{"name": key, "value": value} for key, value in FLAGS.items()]
    service["trafficStatuses"] = [{"revision": OLD, "percent": 100}, {"revision": NEW, "tag": "candidate", "percent": 0}]
    assert ingress.registration_access_reason() == ingress.MIXED

    # An old paused tag can coexist after promotion only when its
    # earlier processes have really retired, including later listing pages.
    service.update(generation="13", observedGeneration="13",
                   trafficStatuses=[{"revision": NEW, "percent": 100}, {"revision": OLD, "tag": "paused"}])
    session = ingress.authenticated_session()
    default = session.__enter__().get
    prior = revision(EARLIER, PAUSE_IMAGE, contract.FEATURE_FLAGS)
    rows = [revision(NEW, IMAGE, {}), revision(OLD, PAUSE_IMAGE, FLAGS), prior]
    denied = False
    def get(url, **kw):
        if url != ingress.REVISIONS:
            return default(url, **kw)
        second = kw["params"].get("continue") == "rest"
        data = {"kind": "RevisionList", "items": rows[2:] if second else rows[:2],
                "metadata": {} if second else {"continue": "rest"}}
        def check():
            if denied:
                raise HTTPError("403")
        return SimpleNamespace(json=lambda: data, raise_for_status=check)

    monkeypatch.setattr(ingress, "authenticated_session", lambda: nullcontext(SimpleNamespace(get=get)))
    assert ingress.registration_access_reason() == ingress.MIXED
    prior["status"]["conditions"] = [RETIRED]
    assert ingress.registration_access_reason() == ""
    denied = True
    assert ingress.registration_access_reason() == ingress.UNVERIFIED
