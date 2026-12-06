"""Old traffic, including a zero-percent tag, must not silently share writable receipts."""
from contextlib import nullcontext
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from requests import Timeout

from app.iap_job_contract import IMAGE_REPOSITORY, PROJECT_NUMBER, REGION, WEB_ACCOUNT
from app.material_registration_contract import PRE_MATERIALS_IMAGE
from app.repositories.rag_worker import REVISIONS
from app.routers import materials
from app.security.auth import AdminIdentity, require_admin
from app.services import material_registration_ingress as ingress
from app.settings import Settings, get_settings


NEW = ingress.SERVICE + "-new"
OLD = ingress.SERVICE + "-old"
IMAGE = IMAGE_REPOSITORY + "@sha256:" + "a" * 64
# Archived 88e2447 candidate readback (efe61560).
OLD_IMAGE = IMAGE_REPOSITORY + "@sha256:c36613af15a07627467e6cec62ddbda17e695505fec03f065aeb1a109e16d6bd"


@pytest.fixture
def revision_options():
    return {}


@pytest.fixture
def routing(monkeypatch, revision_options):
    service = {"name": ingress.SERVICE_PATH, "generation": "12", "observedGeneration": "12",
               "terminalCondition": {"state": "CONDITION_SUCCEEDED"}, "trafficStatuses": []}
    markers = {NEW: "2", OLD: None}
    calls = []
    extra = {}

    def get(url, **kwargs):
        calls.append(url)
        if url == ingress.RUN + ingress.SERVICE_PATH:
            data = {"traffic": service["trafficStatuses"], **service}
        elif url == REVISIONS:
            # The revision inventory is independent of the tagged endpoints.
            data = {"kind": "RevisionList", "items": [
                {"metadata": {"name": name, "namespace": PROJECT_NUMBER, "labels": {
                    "cloud.googleapis.com/location": REGION, "serving.knative.dev/service": ingress.SERVICE}},
                 "status": {"conditions": [{"type": "Active", "status": "False", "reason": "Retired"}]}}
                for name in markers]}
        else:
            rev = url.rsplit("/", 1)[-1]
            marker = markers[rev]
            options = revision_options.get(rev, {})
            actual = options.get("actual", IMAGE)
            env = [{"name": ingress.IMAGE_ENV, "value": options.get("pin", actual)}]
            if marker is not None:
                env.append({"name": ingress.PROTOCOL_ENV, "value": marker})
            flags = extra.get(rev, [{"name": "MATERIAL_REGISTRATION_ENABLED", "value": "true"}])
            assert url == f"{REVISIONS}/{rev}"
            data = {"metadata": {"name": rev, "namespace": PROJECT_NUMBER,
                                 "labels": {"cloud.googleapis.com/location": REGION, "serving.knative.dev/service": ingress.SERVICE}},
                    "spec": {"serviceAccountName": WEB_ACCOUNT, "containers": [{
                        "env": env + flags, "image": options.get("declared", actual), **options.get("container", {})}],
                             **options.get("spec", {})}, "status": {"imageDigest": actual}}

        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: data)

    monkeypatch.setenv("K_SERVICE", ingress.SERVICE)
    monkeypatch.setenv("K_REVISION", NEW)
    monkeypatch.setenv(ingress.PROTOCOL_ENV, "2")
    monkeypatch.setenv(ingress.IMAGE_ENV, IMAGE)
    monkeypatch.setattr(ingress, "authenticated_session", lambda: nullcontext(SimpleNamespace(get=get)))
    ingress._revision_binding.cache_clear()
    ingress._verify_retired_generation.cache_clear()
    yield service, markers, calls, extra
    ingress._revision_binding.cache_clear()
    ingress._verify_retired_generation.cache_clear()


@pytest.mark.parametrize("old_percent", [0, 50, 100])
def test_mixed_routes_keep_candidate_read_only_until_every_entry_is_compatible(routing, old_percent):
    service, markers, calls, _ = routing
    service["trafficStatuses"] = [{"tag": "candidate", "revision": NEW, "percent": 100 - old_percent},
                                  {"tag": "previous", "revision": OLD, "percent": old_percent}]
    assert ingress.registration_access_reason() == ingress.MIXED
    markers[OLD] = "2"
    service.update(generation="13", observedGeneration="13")
    assert ingress.registration_access_reason() == ""
    calls.clear()
    assert ingress.registration_access_reason() == ""
    assert calls == [ingress.RUN + ingress.SERVICE_PATH]


def test_formal_and_candidate_alias_after_cutover(routing, monkeypatch):
    # Cloud Run v2 readback, Monitor service generation 113 on 2026-12-06.
    revision = ingress.SERVICE + "-c86bd92-c764fcaf"
    service, markers, calls, _ = routing
    markers[revision] = "2"
    monkeypatch.setenv("K_REVISION", revision)
    route = {"revision": revision, "type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION"}
    service.update(
        generation="113", observedGeneration="113",
        traffic=[{**route, "tag": "candidate"}, {**route, "percent": 100}],
        trafficStatuses=[{**route, "tag": "candidate", "percent": 100}],
    )
    assert ingress._targets(service) == {revision: 100}
    assert ingress.registration_access_reason() == ""
    assert calls.count(f"{REVISIONS}/{revision}") == 1


@pytest.mark.parametrize("observed", [
    # Correct percentages, but the tagged URL moved to the other revision.
    [{"revision": OLD, "tag": "candidate", "percent": 30}, {"revision": NEW, "percent": 70}],
    # Correct tag, different traffic percentages.
    [{"revision": NEW, "tag": "candidate", "percent": 30}, {"revision": OLD, "percent": 70}],
    # An ambiguous tag, even if both entries claim the same revision.
    [{"revision": NEW, "tag": "candidate", "percent": 70}, {"revision": OLD, "percent": 30},
     {"revision": NEW, "tag": "candidate"}],
])
def test_same_total_cannot_hide_a_route_conflict(routing, observed):
    service, _, _, _ = routing
    service.update(
        traffic=[{"revision": NEW, "tag": "candidate"}, {"revision": NEW, "percent": 70},
                 {"revision": OLD, "percent": 30}],
        trafficStatuses=observed,
    )
    assert ingress.registration_access_reason() == ingress.UNVERIFIED


def test_cutover_during_revision_inventory_is_rechecked(routing, monkeypatch):
    service, _, _, _ = routing
    service["trafficStatuses"] = [{"revision": NEW, "percent": 100, "tag": "candidate"}]
    with ingress.authenticated_session() as original:
        def get(url, **kwargs):
            if url == REVISIONS:
                service.update(generation="13", observedGeneration="13", trafficStatuses=[
                    {"revision": OLD, "percent": 100}, {"revision": NEW, "tag": "candidate"}])
            return original.get(url, **kwargs)
        monkeypatch.setattr(ingress, "authenticated_session", lambda: nullcontext(SimpleNamespace(get=get)))
        assert ingress.registration_access_reason() == ingress.UNVERIFIED
        assert ingress.registration_access_reason() == ingress.MIXED


@pytest.mark.parametrize("changes", [
    {"trafficStatuses": [{"percent": 99, "revision": NEW}]},
    {"trafficStatuses": [{"percent": 100, "revision": OLD}]},
    {"reconciling": True},
    {"observedGeneration": "11"},
    {"terminalCondition": {"state": "CONDITION_PENDING"}},
    {"trafficStatuses": [{"percent": 100, "revision": "other-app-rev"}]},
    {"trafficStatuses": [{"percent": 120, "revision": NEW}, {"percent": -20, "revision": OLD}]},
    {"traffic": [{"percent": 100, "revision": NEW}, {"tag": "retained", "revision": OLD}]},
])
def test_unconfirmed_routing_cannot_admit(routing, changes):
    service, _, _, _ = routing
    service["trafficStatuses"] = [{"percent": 100, "revision": NEW}]
    service.update(changes)
    assert ingress.registration_access_reason() == ingress.UNVERIFIED


def test_hosted_permission_error_and_missing_self_marker_fail_closed(routing, monkeypatch):
    def denied():
        raise Timeout()
    monkeypatch.setattr(ingress, "authenticated_session", denied)
    assert ingress.registration_access_reason() == ingress.UNVERIFIED
    monkeypatch.delenv(ingress.PROTOCOL_ENV)
    assert ingress.registration_access_reason() == ingress.UNVERIFIED


def test_mixed_html_configuration_and_direct_requests_allow_folder_browsing_only(routing, revision_options):
    service, markers, _, _ = routing
    revision_options[OLD] = {"actual": OLD_IMAGE}
    markers[OLD] = "2"
    service["trafficStatuses"] = [{"tag": "candidate", "revision": NEW}, {"percent": 100, "revision": OLD}]
    app = FastAPI()
    app.include_router(materials.router)
    settings = Settings(_env_file=None, material_storage_upload_enabled=True, material_registration_enabled=True,
                        material_mutations_enabled=True)
    lib = next(lib for lib in materials.CATALOG.values() if lib.bu == "misw")
    catalog = SimpleNamespace(folders=lambda lib, prefix, token: {"prefix": prefix, "files": []})
    app.dependency_overrides.update({get_settings: lambda: settings, require_admin: lambda: AdminIdentity("admin@example.invalid", "iap", True),
                                     materials.registration_driver: lambda: SimpleNamespace(background=True),
                                     materials.material_release_reason: lambda: "", materials.material_write_window: lambda: None,
                                     materials.material_catalog: lambda: catalog})
    with TestClient(app) as client:
        base = "/api/admin/materials"
        conf = client.get(base + "/libraries", params={"bu": lib.bu}).json()
        assert conf["registrationReadOnlyReason"] == ingress.MIXED and conf["directoryStatusEnabled"]
        assert not any(conf[key] for key in ("uploadEnabled", "registrationEnabled", "existingRegistrationEnabled", "mutationEnabled"))
        library_base = base + "/" + lib.id
        assert client.get(library_base + "/folders", params={"bu": lib.bu}).json()["prefix"] == lib.folder
        batch, file_id = uuid4(), uuid4()
        for method, suffix in [("GET", "/uploads"), ("POST", "/uploads"),
                               ("PUT", f"/uploads/{batch}/files/{file_id}"),
                               ("GET", "/original-registrations"), ("POST", "/original-registrations"),
                               ("POST", "/mutations"), ("GET", f"/mutations/{batch}")]:
            response = client.request(method, library_base + suffix, params={"bu": lib.bu})
            assert (response.status_code, response.json()) == (503, {"detail": ingress.MIXED})


@pytest.mark.parametrize(("image", "flags", "permitted"), [
    (PRE_MATERIALS_IMAGE, [], True),
    (OLD_IMAGE, [], False),
    (OLD_IMAGE, [{"name": "MATERIAL_REGISTRATION_ENABLED", "value": "true"}], False),
    (IMAGE, [], False),
    (IMAGE, [{"name": "MATERIAL_REGISTRATION_ENABLED", "value": "false"}], False),
    (IMAGE, [{"name": "material_storage_upload_enabled", "value": "true"}], False),
    (IMAGE, [{"name": "MATERIAL_REGISTRATION_ENABLED", "valueFrom": {}}], False),
    (IMAGE, [{"name": "MATERIAL_REGISTRATION_ENABLED", "value": "true"}] * 2, False),
])
def test_peer_proof_uses_actual_image_including_for_browse_only_tags(routing, revision_options, image, flags, permitted):
    service, markers, _, extra = routing
    markers[OLD] = "2"
    revision_options[OLD] = {"actual": image, "declared": IMAGE_REPOSITORY + ":previous"}
    extra[OLD] = flags
    service["trafficStatuses"] = [{"percent": 100, "revision": NEW}, {"tag": "archive", "revision": OLD}]
    assert ingress.registration_access_reason() == ("" if permitted else ingress.MIXED)


@pytest.mark.parametrize("options", [
    {"pin": OLD_IMAGE}, {"declared": OLD_IMAGE},
    {"actual": OLD_IMAGE}, {"actual": ""}, {"actual": IMAGE.replace("oura-navi-monitor@", "another-image@")},
    {"spec": {"serviceAccountName": "another-account"}}, {"spec": {"volumes": [{"name": "override"}]}},
    {"container": {"command": ["python"]}}, {"container": {"workingDir": "/elsewhere"}},
])
def test_current_revision_must_really_run_the_pinned_standard_monitor(routing, revision_options, options):
    service, _, _, _ = routing
    service["trafficStatuses"] = [{"percent": 100, "revision": NEW}]
    revision_options[NEW] = options
    assert ingress.registration_access_reason() == ingress.UNVERIFIED


def test_peer_cannot_claim_the_candidate_digest_in_environment(routing, revision_options):
    service, markers, _, _ = routing
    service["trafficStatuses"] = [{"percent": 100, "revision": OLD}, {"tag": "candidate", "revision": NEW}]
    markers[OLD] = "2"
    revision_options[OLD] = {"actual": OLD_IMAGE, "pin": IMAGE, "declared": IMAGE_REPOSITORY + ":stable"}
    assert ingress.registration_access_reason() == ingress.MIXED


@pytest.mark.parametrize("latest", [NEW, ingress.SERVICE_PATH + "/revisions/" + NEW])
def test_first_release_with_default_latest_target(routing, revision_options, latest):
    service, _, _, _ = routing
    service.update(traffic=[], latestReadyRevision=latest, trafficStatuses=[{"percent": 100, "revision": NEW}])
    revision_options[NEW] = {"actual": IMAGE.rsplit("@", 1)[1], "pin": IMAGE, "declared": IMAGE_REPOSITORY + ":candidate"}
    assert ingress.registration_access_reason() == ""
