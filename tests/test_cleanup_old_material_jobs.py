"""Tests for safely cleaning up orphaned historical Monitor material Cloud Run Jobs."""
from __future__ import annotations

from datetime import datetime, timezone

from app.iap_job_contract import IMAGE_REPOSITORY, WEB_SERVICE
from app.material_registration_contract import (
    IMAGE_ENV,
    MUTATION_JOB_ENV,
    PARENT,
    registration_job_name,
    versioned_mutation_name,
)
from scripts.cleanup_old_material_jobs import (
    execute_cleanup,
    is_versioned_material_job,
    plan_cleanup,
)


def _img(hex_char: str) -> str:
    return f"{IMAGE_REPOSITORY}@sha256:{hex_char * 64}"


def test_is_versioned_material_job_matches_only_versioned_rag_jobs():
    assert is_versioned_material_job(f"{PARENT}/jobs/{WEB_SERVICE}-rag-add-0123456789abcdef")
    assert is_versioned_material_job(f"{PARENT}/jobs/{WEB_SERVICE}-rag-reg-0123456789abcdef")
    assert is_versioned_material_job(f"{PARENT}/jobs/{WEB_SERVICE}-rag-mutate-0123456789abcdef")
    assert not is_versioned_material_job(f"{PARENT}/jobs/{WEB_SERVICE}-refresh")
    assert not is_versioned_material_job(f"{PARENT}/jobs/{WEB_SERVICE}-iap")
    assert not is_versioned_material_job(f"{PARENT}/jobs/{WEB_SERVICE}-rag-register")
    assert not is_versioned_material_job(f"{PARENT}/jobs/{WEB_SERVICE}-rag-mutate")


def test_plan_and_execute_cleanup_protects_active_running_recent_and_non_material_jobs():
    live_img = _img("a")
    cand_img = _img("b")
    old_idle_img = _img("c")
    old_running_img = _img("d")
    old_recent_img = _img("e")

    live_add = registration_job_name(live_img, upload_enabled=True)
    cand_add = registration_job_name(cand_img, upload_enabled=True)
    cand_mut = versioned_mutation_name(cand_img)
    old_idle_add = registration_job_name(old_idle_img, upload_enabled=True)
    old_idle_mut = versioned_mutation_name(old_idle_img)
    old_running_add = registration_job_name(old_running_img, upload_enabled=True)
    old_recent_add = registration_job_name(old_recent_img, upload_enabled=True)

    now = datetime(2026, 12, 10, 6, 0, 0, tzinfo=timezone.utc)
    deleted_paths = []

    service_obj = {
        "latestReadyRevision": f"{PARENT}/services/{WEB_SERVICE}/revisions/{WEB_SERVICE}-cand",
        "trafficStatuses": [
            {"revision": f"{WEB_SERVICE}-live", "percent": 100},
            {"revision": f"{WEB_SERVICE}-cand", "percent": 0, "tag": "candidate"},
        ],
    }
    revisions = {
        f"{WEB_SERVICE}-live": {
            "containers": [{
                "image": live_img,
                "env": [{"name": IMAGE_ENV, "value": live_img}],
            }]
        },
        f"{WEB_SERVICE}-cand": {
            "containers": [{
                "image": cand_img,
                "env": [
                    {"name": IMAGE_ENV, "value": cand_img},
                    {"name": MUTATION_JOB_ENV, "value": cand_mut},
                ],
            }]
        },
    }
    jobs = [
        {"name": f"{PARENT}/jobs/{WEB_SERVICE}-refresh", "createTime": "2026-10-01T00:00:00Z"},
        {"name": f"{PARENT}/jobs/{WEB_SERVICE}-iap", "createTime": "2026-10-01T00:00:00Z"},
        {"name": f"{PARENT}/jobs/{WEB_SERVICE}-rag-register", "createTime": "2026-10-01T00:00:00Z"},
        {"name": f"{PARENT}/jobs/{WEB_SERVICE}-rag-mutate", "createTime": "2026-10-01T00:00:00Z"},
        {"name": f"{PARENT}/jobs/{live_add}", "createTime": "2026-12-01T00:00:00Z"},
        {"name": f"{PARENT}/jobs/{cand_add}", "createTime": "2026-12-10T05:00:00Z"},
        {"name": f"{PARENT}/jobs/{cand_mut}", "createTime": "2026-12-10T05:00:00Z"},
        {"name": f"{PARENT}/jobs/{old_idle_add}", "createTime": "2026-11-20T00:00:00Z"},
        {"name": f"{PARENT}/jobs/{old_idle_mut}", "createTime": "2026-11-20T00:00:00Z"},
        {"name": f"{PARENT}/jobs/{old_running_add}", "createTime": "2026-11-20T00:00:00Z"},
        {"name": f"{PARENT}/jobs/{old_recent_add}", "createTime": "2026-12-10T05:55:00Z"},
    ]
    executions = {
        old_idle_add: [{"completionTime": "2026-11-21T00:00:00Z", "succeededCount": 1}],
        old_idle_mut: [],
        old_running_add: [{"runningCount": 1}],
    }

    def fake_request(method, path, payload=None):
        if method == "GET" and path == f"{PARENT}/services/{WEB_SERVICE}":
            return service_obj
        if method == "GET" and path.startswith(f"{PARENT}/services/{WEB_SERVICE}/revisions/"):
            rev = path.rsplit("/", 1)[-1]
            return revisions[rev]
        if method == "GET" and path == f"{PARENT}/jobs":
            return {"jobs": jobs}
        if method == "GET" and path.endswith("/executions"):
            jname = path.split("/jobs/")[1].split("/executions")[0]
            return {"executions": executions.get(jname, [])}
        if method == "DELETE":
            deleted_paths.append(path)
            return {"done": True}
        raise AssertionError(f"Unexpected call: {method} {path}")

    plan = plan_cleanup(fake_request, min_age_minutes=15, now=now)
    delete_names = [row["job"] for row in plan["delete"]]
    assert delete_names == sorted([old_idle_add, old_idle_mut])

    kept_by_name = {row["job"]: row["reason"] for row in plan["kept"]}
    assert kept_by_name[live_add] == "referenced_by_active_or_tagged_revision"
    assert kept_by_name[cand_add] == "referenced_by_active_or_tagged_revision"
    assert kept_by_name[cand_mut] == "referenced_by_active_or_tagged_revision"
    assert kept_by_name[old_running_add] == "active_execution_running"
    assert kept_by_name[old_recent_add] == "within_min_age_window"

    applied = execute_cleanup(fake_request, plan)
    assert applied["deleted"] == sorted([old_idle_add, old_idle_mut])
    assert applied["failed"] == []
    assert len(deleted_paths) == 2
