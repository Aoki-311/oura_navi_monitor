"""Read-only check of the actual Cloud Run revisions before a destructive change."""
import re

from app.domain.rag_versions import LIBRARIES, SEARCH_PROJECT_NUMBER, VersionConflict

SERVICE = "lcs-rag-app"
NAMESPACE = "643644246736"
BASE = f"https://us-central1-run.googleapis.com/apis/serving.knative.dev/v1/namespaces/{NAMESPACE}"
# Cloud Build 826d673c-6d99-4f21-8c12-56d5dc2b6ded (e4e74d4), revision 00280-tey.
READER_IMAGE = ("us-central1-docker.pkg.dev/lcs-developer-483404/lcs-rag/lcs-rag-app"
                "@sha256:fed4920f7c597eb523db21544610a4610a5a0a9270eb3c5a6182d86b380623f6")


def verify_serving_reader(library, *, http):
    def get(kind, name):
        response = http.get(f"{BASE}/{kind}/{name}", timeout=12)
        response.raise_for_status()
        data = response.json()
        if (data.get("metadata", {}).get("name") != name
                or data["metadata"].get("namespace") != NAMESPACE):
            raise VersionConflict("本番問答サービスの実体を確認できません")
        return data

    if LIBRARIES.get(library.id) != library:
        raise VersionConflict("本番問答の対象ライブラリではありません")
    service = get("services", SERVICE)
    status = service.get("status", {})
    allocation = status.get("traffic") or []
    ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in status.get("conditions", ()))
    generation = service["metadata"].get("generation")
    if not ready or not generation or status.get("observedGeneration") != generation:
        raise VersionConflict("本番問答サービスの切替中です")
    active = {}
    for target in allocation:
        percent = target.get("percent", 0)
        if type(percent) is not int or not 0 <= percent <= 100:
            raise VersionConflict("本番問答の配分を確認できません")
        if percent:
            name = target.get("revisionName", "")
            if not isinstance(name, str) or not re.fullmatch(r"lcs-rag-app-[a-z0-9-]+", name):
                raise VersionConflict("本番問答の稼働版を確認できません")
            active[name] = active.get(name, 0) + percent
    if sum(active.values()) != 100:
        raise VersionConflict("本番問答の配分が確定していません")
    expected = {"SEARCH_RESOURCE_PROJECT_ID": "lcs-general", "SEARCH_RESOURCE_PROJECT_NUMBER": SEARCH_PROJECT_NUMBER,
                "SEARCH_LOCATION": "global", "SEARCH_BRANCH": "default_branch"}
    for item in LIBRARIES.values():
        expected[item.alias.upper() + "_DATA_STORE_ID"] = item.id
        expected[item.alias.upper() + "_SERVING_CONFIG_ID"] = "default_config"
    for name in sorted(active):
        revision = get("revisions", name)
        containers = revision.get("spec", {}).get("containers") or []
        if revision.get("status", {}).get("imageDigest") != READER_IMAGE or len(containers) != 1:
            raise VersionConflict("本番問答の稼働イメージが確認済みの読取契約と異なります")
        container = containers[0]
        if any(container.get(key) for key in ("command", "args", "volumeMounts")):
            raise VersionConflict("本番問答の起動設定が確認済みの読取契約と異なります")
        entries = container.get("env", [])
        env = {v["name"]: v.get("value") for v in entries}
        if len(entries) != len(env) or any(env.get(k) != v for k, v in expected.items()):
            raise VersionConflict("本番問答が読むデータストアの設定が変更されています")
    return {"service": SERVICE, "image": READER_IMAGE, "revisions": sorted(active),
            "libraries": list(LIBRARIES)}
