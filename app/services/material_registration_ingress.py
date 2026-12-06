"""Check the actual Cloud Run entry points before allowing shared receipt changes."""
import os
import re
from functools import lru_cache

from app.material_registration_contract import (
    IMAGE_ENV, PROTOCOL_ENV, registration_peer_compatible, retiring_web_writers, validate_image,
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
        result = []
        tags = set()
        for route in routes:
            percent, tag = route.get("percent", 0), route.get("tag")
            if type(percent) is not int or not 0 <= percent <= 100:
                raise ValueError("Invalid traffic allocation")
            if tag is not None and (not isinstance(tag, str) or not tag or tag in tags):
                raise ValueError("Invalid traffic tag")
            if tag:
                tags.add(tag)
            if tag or percent:
                name = route.get("revision")
                if not name and route.get("type") == "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST":
                    name = service.get("latestReadyRevision")
                result.append((_revision_id(name), tag or "", percent))
        if sum(percent for _, _, percent in result) != 100:
            raise ValueError("Incomplete traffic allocation")
        return sorted(result)

    effective = allocations(service.get("trafficStatuses"))
    desired = service.get("traffic") or [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST", "percent": 100}]
    if effective != allocations(desired):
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
            reply = http.get(RUN + SERVICE_PATH, timeout=5, params={
                "fields": "name,generation,observedGeneration,reconciling,terminalCondition(state),latestReadyRevision,traffic(revision,type,percent,tag),trafficStatuses(revision,type,percent,tag)"
            })
            reply.raise_for_status()
            routing = reply.json()
            peers = _targets(routing)
        if current not in peers:
            return UNVERIFIED
        self_image, env, _ = _revision_binding(current, routing["generation"])
        if self_image != image or not registration_peer_compatible(image, self_image, env):
            return UNVERIFIED
        paused = []
        for name in peers.keys() - {current}:
            actual, env, held_at_startup = _revision_binding(name, routing["generation"])
            if not registration_peer_compatible(image, actual, env):
                if not held_at_startup or peers[name]:
                    # While the paused old dashboard serves formal traffic,
                    # accepted Jobs and web calls are drained by promotion.
                    return MIXED
                paused.append(name)
        if paused:
            with authenticated_session() as http:
                if _retiring_revisions(http, peers, image):
                    return MIXED
        return ""
    except (*CLOUD_ERRORS, ValueError, TypeError, KeyError, AttributeError):
        return UNVERIFIED
