"""Check the actual Cloud Run entry points before allowing shared receipt changes."""
import os
import re
from functools import lru_cache

from app.material_registration_contract import (
    IMAGE_ENV, PROTOCOL_ENV, material_traffic_routes, registration_peer_compatible, retiring_web_writers, validate_image,
)
from app.material_registration_protocol import REGISTRATION_PROTOCOL_VERSION
from app.repositories.material_catalog import CLOUD_ERRORS, authenticated_session
from app.repositories.rag_worker import LOCATION, REVISIONS, RUN, SERVICE, same_resource, web_revision_contract


SERVICE_PATH = f"{LOCATION}/services/{SERVICE}"
MIXED = "現在、資料管理画面を切り替えています。この画面ではフォルダを閲覧できます。切り替えが終わってから、もう一度お試しください。"
UNVERIFIED = "資料管理画面の稼働状況を確認できません。しばらくしてから画面を開き直してください。"


def _revision_id(value):
    if isinstance(value, str) and "/" in value:
        name = value.rsplit("/", 1)[-1]
        if same_resource(value, f"{SERVICE_PATH}/revisions/{name}"):
            value = name
    if not isinstance(value, str) or not re.fullmatch(re.escape(SERVICE) + r"-[a-z0-9-]+", value):
        raise ValueError("Invalid Monitor revision")
    return value


def _targets(service):
    if (not same_resource(service.get("name"), SERVICE_PATH) or service.get("reconciling")
            or not service.get("generation") or service.get("generation") != service.get("observedGeneration")
            or (service.get("terminalCondition") or {}).get("state") != "CONDITION_SUCCEEDED"):
        raise ValueError("Service routing is not settled")

    def allocations(routes):
        if not isinstance(routes, list):
            raise ValueError("Missing service traffic")
        for route in routes:
            percent, tag = route.get("percent", 0), route.get("tag")
            if tag is not None and (not isinstance(tag, str) or not tag):
                raise ValueError("Invalid traffic tag")
            if tag is None and type(percent) is int and percent == 0:
                continue
            name = route.get("revision")
            if not name and route.get("type") == "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST":
                name = service.get("latestReadyRevision")
            yield _revision_id(name), tag, percent

    effective = material_traffic_routes(allocations(service.get("trafficStatuses")))
    desired = service.get("traffic")
    if desired is None or desired == []:
        desired = [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST", "percent": 100}]
    if effective != material_traffic_routes(allocations(desired)):
        raise ValueError("Requested and active routes differ")
    result = {}
    for name, _, percent in effective:
        result[name] = result.get(name, 0) + percent
    return result


@lru_cache(maxsize=64)
def _revision_binding(name, routing_generation):
    # A settled revision is immutable. Recheck live routing for each admission.
    with authenticated_session() as http:
        return web_revision_contract(http, name)


def _live_targets(http):
    reply = http.get(RUN + SERVICE_PATH, timeout=5, params={
        "fields": "name,generation,observedGeneration,reconciling,terminalCondition(state),latestReadyRevision,traffic(revision,type,percent,tag),trafficStatuses(revision,type,percent,tag)"
    })
    reply.raise_for_status()
    resource = reply.json()
    return resource["generation"], _targets(resource)


def _retiring_revisions(http, peers, image):
    # The old binary has no per-HTTP journal. Active=False/Retired is a
    # controller observation that the old infrastructure has been retired.
    params = {"labelSelector": "serving.knative.dev/service=" + SERVICE, "limit": 100,
              "fields": "kind,metadata(continue),unreachable,items(metadata(name,namespace,labels),spec(serviceAccountName,volumes,containers(image,command,args,workingDir,volumeMounts,env)),status(imageDigest,conditions(type,status,reason)))"}
    rows, seen = [], set()
    while True:
        reply = http.get(REVISIONS, params=params.copy(), timeout=5)
        reply.raise_for_status()
        page = reply.json()
        if page.get("kind") != "RevisionList" or page.get("unreachable") or not isinstance(page.get("items"), list):
            raise ValueError("Incomplete Monitor revision inventory")
        rows.extend(page["items"])
        token = (page.get("metadata") or {}).get("continue")
        if token in (None, ""):
            return retiring_web_writers(rows, peers, image)
        if not isinstance(token, str) or token in seen:
            raise ValueError("Repeated or invalid Monitor revision page")
        seen.add(token)
        params["continue"] = token


class _WritersStillRetiring(Exception):
    pass


def _require_retirement(generation, allocations, image):
    peers = dict(allocations)
    with authenticated_session() as http:
        if _retiring_revisions(http, peers, image):
            raise _WritersStillRetiring
        if _live_targets(http) != (generation, peers):
            raise ValueError("Service routing changed during retirement check")


# Only cache a completed check for stable routes. Pending or unreadable
# checks retry, and an incompatible revision needs a routing change to return.
_verify_retired_generation = lru_cache(maxsize=16)(_require_retirement)


def registration_access_reason():
    service, revision = os.getenv("K_SERVICE"), os.getenv("K_REVISION")
    if not service and not revision:
        return ""  # Local Monitor has no hosted traffic or tagged URLs.
    if service != SERVICE or os.getenv(PROTOCOL_ENV) != str(REGISTRATION_PROTOCOL_VERSION):
        return UNVERIFIED
    try:
        current = _revision_id(revision)
        image = os.getenv(IMAGE_ENV)
        validate_image(image)
        with authenticated_session() as http:
            generation, peers = _live_targets(http)
        if current not in peers:
            return UNVERIFIED
        self_image, env, _ = _revision_binding(current, generation)
        if self_image != image or not registration_peer_compatible(image, self_image, env):
            return UNVERIFIED
        has_paused_tag = False
        for name in peers.keys() - {current}:
            actual, env, held_at_startup = _revision_binding(name, generation)
            if not registration_peer_compatible(image, actual, env):
                if not held_at_startup or peers[name]:
                    # While the paused old dashboard serves formal traffic,
                    # accepted Jobs and web calls are drained by promotion.
                    return MIXED
                has_paused_tag = True
        verify = _require_retirement if has_paused_tag else _verify_retired_generation
        verify(generation, tuple(sorted(peers.items())), image)
        return ""
    except _WritersStillRetiring:
        return MIXED
    except (*CLOUD_ERRORS, ValueError, TypeError, KeyError, AttributeError):
        return UNVERIFIED
