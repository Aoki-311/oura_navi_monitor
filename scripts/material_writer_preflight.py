"""Read the complete Monitor material writer inventory before a traffic promotion."""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.iap_job_contract import PROJECT, PROJECT_NUMBER, REGION, WEB_SERVICE
from app.material_registration_contract import (
    FEATURE_FLAGS, MODULE, MUTATION_JOB_ENV, MUTATION_MODULE, PRE_MATERIALS_IMAGE,
    registration_job_name, registration_peer_compatible, validate_image, validate_mutation_name,
    material_traffic_routes, material_web_container, material_web_revision,
    retiring_web_writers, verified_mutation_job, verified_registration_job,
)
from scripts.release_workloads import has_rag_command_fence
from scripts.verify_service_access_contract import traffic_planes

LEGACY_MODULE = "app.jobs.rag_versions"
MODULES = {MODULE, MUTATION_MODULE, LEGACY_MODULE}
JOB_PREFIX = WEB_SERVICE + "-rag-"


def _routes(service):
    planes = traffic_planes(service, label=WEB_SERVICE)
    routes = {
        plane: material_traffic_routes((row["revisionName"], row["tag"] or "", row["percent"]) for row in rows)
        for plane, rows in planes.items()
    }
    if routes["spec"] != routes["status"]:
        raise ValueError("Desired and actual material traffic or tagged entry points disagree")
    return routes["status"]


def _web_ingress(gcloud, revision, name, target, image, *, rollback_manifest):
    meta = revision.get("metadata") or {}
    spec = revision.get("spec") or {}
    if (meta.get("name") != name or meta.get("namespace") != PROJECT_NUMBER
            or meta.get("labels", {}).get("serving.knative.dev/service") != WEB_SERVICE
            or meta.get("labels", {}).get("cloud.googleapis.com/location") != REGION):
        raise ValueError(f"Unverified Monitor material entry point: {name}")
    if name != target and name.startswith(WEB_SERVICE + "-fb-") and rollback_manifest:
        from scripts.csv_rollback import verify_readonly_ingress
        material_web_container(spec)
        historical = verify_readonly_ingress(gcloud, rollback_manifest, revision)
        return {"revision": name, "image": historical["image"], "compatible": True, "flags": {},
                "registrationCompatible": False, "legacyApi": "absent", "requiredJobs": {}}
    container, actual, held_at_startup = material_web_revision(spec, revision.get("status") or {})
    if name == target and actual != image:
        raise ValueError("Candidate revision no longer resolves to its approved image")
    env = container.get("env") or []
    flags = {}
    for key in FEATURE_FLAGS:
        rows = [r for r in env if r.get("name", "").upper() == key]
        if rows and (len(rows) != 1 or rows[0].get("name") != key or rows[0].get("value") not in ("true", "false")
                     or set(rows[0]) != {"name", "value"}):
            raise ValueError(f"Ambiguous material feature flag in {name}: {key}")
        flags[key] = bool(rows and rows[0]["value"] == "true")
    storage = flags["MATERIAL_STORAGE_UPLOAD_ENABLED"]
    register = flags["MATERIAL_REGISTRATION_ENABLED"]
    mutate = storage and flags["MATERIAL_MUTATIONS_ENABLED"]
    compatible = registration_peer_compatible(image, actual, env)
    registration_compatible = compatible
    legacy = "unknown"
    jobs = {}
    if actual == PRE_MATERIALS_IMAGE:
        legacy = "absent"
    elif name != target and held_at_startup:
        compatible = registration_compatible = True
        legacy = "startup-disabled"
    elif actual == image:
        if (register or mutate) and compatible:
            legacy = "disabled"
            if register:
                jobs[registration_job_name(image, upload_enabled=storage)] = MODULE
            if mutate:
                candidates = [r for r in env if r.get("name", "").upper() == MUTATION_JOB_ENV]
                if len(candidates) != 1 or set(candidates[0]) != {"name", "value"}:
                    raise ValueError(f"Ambiguous mutation worker in {name}")
                worker = candidates[0]["value"]
                validate_mutation_name(image, worker)
                jobs[worker] = MUTATION_MODULE
        elif not any(flags.values()) and has_rag_command_fence(revision):
            # Exact candidate code, legacy-only mode. The release service lock
            # is held during this migration. Mixing it with a modern writer
            # would re-open both writers after releasing the lock.
            compatible = True
            legacy = "service-lock"
    return {"revision": name, "image": actual, "compatible": compatible, "flags": flags,
            "registrationCompatible": registration_compatible, "legacyApi": legacy, "requiredJobs": jobs}


def _job_task(job):
    return (((job.get("spec") or {}).get("template") or {}).get("spec") or {}).get("template", {}).get("spec", {})


def _modules(containers):
    return {arg for container in containers for arg in (container.get("command") or []) + (container.get("args") or [])
            if arg in MODULES}


def _name(resource):
    name = (resource.get("metadata") or {}).get("name")
    if not isinstance(name, str) or not name:
        raise ValueError("Unidentified resource in regional material writer inventory")
    return name


def pending_run_operations(credentials):
    """Regional Run v2 LRO read. jobs.run returns an Execution as its metadata."""
    from google.auth.transport.requests import AuthorizedSession

    url = f"https://run.googleapis.com/v2/projects/{PROJECT}/locations/{REGION}/operations"
    params = {"filter": "done:false", "pageSize": 100}
    seen = set()
    rows = []
    with AuthorizedSession(credentials) as http:
        while True:
            response = http.get(url, params=params, timeout=30)
            response.raise_for_status()
            page = response.json()
            if not isinstance(page, dict) or not isinstance(page.get("operations", []), list):
                raise ValueError("Invalid Cloud Run operation list")
            if page.get("unreachable"):
                raise ValueError("Incomplete Cloud Run operation list: " + str(page["unreachable"]))
            rows.extend(page.get("operations", []))
            token = page.get("nextPageToken")
            if token in (None, ""):
                return rows
            if not isinstance(token, str) or token in seen:
                raise ValueError("Invalid or repeated Cloud Run operation page token")
            seen.add(token)
            params["pageToken"] = token


_RESOURCE = rf"projects/(?:{re.escape(PROJECT)}|{PROJECT_NUMBER})/locations/{REGION}"
_ID = r"[a-z][a-z0-9-]*"
_EXECUTION = re.compile(rf"{_RESOURCE}/jobs/({_ID})/executions/{_ID}")
_JOB = re.compile(rf"(?:{_RESOURCE}/jobs/)?({_ID})")


def _request_arguments(containers):
    """Identify the application from the worker invocation, without exposing its owner."""
    candidates = [c.get("args") or [] for c in containers if _modules([c]) & {MODULE, MUTATION_MODULE}]
    if len(candidates) != 1:
        return {"requestAssociation": "unavailable"}
    args = candidates[0]
    fields = {}
    for flag, key in (("--library", "library"), ("--batch", "batchId"), ("--dispatch-token", "dispatchToken")):
        if flag not in args:
            continue
        pos = args.index(flag) + 1
        if (args.count(flag) != 1 or pos == len(args) or not isinstance(args[pos], str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,255}", args[pos])):
            return {"requestAssociation": "ambiguous"}
        fields[key] = args[pos]
    return {**fields, "requestAssociation": "identified" if {"library", "batchId"} <= fields.keys() else "unavailable"}


def _pending_material_operations(rows, jobs):
    if not isinstance(rows, list):
        raise ValueError("Incomplete regional operation inventory")
    pending = []
    for row in rows:
        if row.get("done") is True:
            continue
        op = row.get("name")
        if not isinstance(op, str) or not re.fullmatch(rf"{_RESOURCE}/operations/[^/]+", op):
            raise ValueError("Regional Cloud Run operation has no verifiable identity")
        meta = row.get("metadata") or {}
        kind = meta.get("@type")
        # Deploying a service, worker pool or Job definition does not run its worker.
        if kind in {"type.googleapis.com/google.cloud.run.v2." + t
                    for t in ("Service", "WorkerPool", "Job", "Revision", "Instance")}:
            continue
        if kind != "type.googleapis.com/google.cloud.run.v2.Execution":
            pending.append({"operation": op, "job": None, "reason": "unverified operation type",
                            "requestAssociation": "unavailable"})
            continue
        owners = set()
        for key, pattern in (("name", _EXECUTION), ("job", _JOB)):
            if meta.get(key):
                match = pattern.fullmatch(meta[key]) if isinstance(meta[key], str) else None
                if not match:
                    owners.add(None)
                else:
                    owners.add(match[1])
        if len(owners) != 1 or None in owners:
            pending.append({"operation": op, "job": None, "reason": "unverified execution owner",
                            "requestAssociation": "unavailable"})
            continue
        owner = owners.pop()
        containers = (meta.get("template") or {}).get("containers") or []
        if owner.startswith(JOB_PREFIX) or owner in jobs or _modules(containers):
            pending.append({"operation": op, "job": owner, "reason": "unfinished execution operation",
                            **_request_arguments(containers)})
    return _unique_cloud_rows(pending, "operation")


def _unique_cloud_rows(rows, key):
    unique = {}
    for row in rows:
        name = row[key]
        if name in unique and unique[name] != row:
            raise ValueError(f"Conflicting regional {key} records: {name}")
        unique[name] = row
    return [unique[name] for name in sorted(unique)]


def _job_inventory(gcloud, list_operations):
    # List executions independently: a removed Job may still have a retained
    # execution. No numeric limit can hide an older unresolved invocation.
    jobs = {}
    inventory = gcloud("run", "jobs", "list", f"--region={REGION}")
    if not isinstance(inventory, list):
        raise ValueError("Incomplete regional material Job inventory")
    for job in inventory:
        name = _name(job)
        task = _job_task(job)
        workers = task.get("containers") or []
        if not (name.startswith(JOB_PREFIX) or _modules(workers)):
            continue
        if name in jobs:
            raise ValueError("Duplicate material Job in regional inventory")
        jobs[name] = {"account": task.get("serviceAccountName"), "containers": [
            {k: w.get(k) for k in ("image", "command", "args", "workingDir", "volumeMounts")} for w in workers
        ], "volumes": bool(task.get("volumes"))}
    # A run may be accepted before the Execution listing exposes it. Read
    # pending operations first, then the executions they hand off to.
    operations = _pending_material_operations(list_operations(), jobs)
    active = []
    executions = gcloud("run", "jobs", "executions", "list", f"--region={REGION}")
    if not isinstance(executions, list):
        raise ValueError("Incomplete regional execution inventory")
    for work in executions:
        if work.get("status", {}).get("completionTime"):
            continue
        meta = work.get("metadata") or {}
        owner = meta.get("labels", {}).get("run.googleapis.com/job")
        owners = [r.get("name") for r in meta.get("ownerReferences", []) if r.get("kind") == "Job"]
        if not owner and len(owners) == 1:
            owner = owners[0]
        if not owner or (owners and owners != [owner]):
            active.append({"job": None, "execution": _name(work), "reason": "unverified execution owner",
                           "requestAssociation": "unavailable"})
            continue
        containers = ((work.get("spec") or {}).get("template") or {}).get("spec", {}).get("containers") or []
        if owner in jobs or owner.startswith(JOB_PREFIX) or _modules(containers):
            active.append({"job": owner, "execution": _name(work), **_request_arguments(containers)})
    return jobs, operations, _unique_cloud_rows(active, "execution")


_INVENTORY_PAGE_SIZE = 200


def _document_inventory(db, query, fields):
    """Read all pages at one Firestore snapshot, including the last short page."""
    from google.cloud import firestore

    base = query.select(fields).order_by("__name__").limit(_INVENTORY_PAGE_SIZE)

    @firestore.transactional
    def read(tx):
        page_query = base
        result = []
        previous = None
        while True:
            page = list(page_query.stream(transaction=tx))
            for doc in page:
                if previous is not None and doc.id <= previous:
                    raise ValueError("Firestore inventory cursor did not advance: " + doc.id)
                previous = doc.id
                result.append((doc.id, doc.to_dict() or {}))
            if len(page) < _INVENTORY_PAGE_SIZE:
                return result
            page_query = base.start_after(page[-1])

    return read(db.transaction(read_only=True))


def list_material_requests(firestore):
    from app.release_scope import MATERIAL_INGRESS_COLLECTION, MONITOR_RELEASE_OWNER, service_lock_document_id

    owner = MONITOR_RELEASE_OWNER
    lock = firestore.collection(owner["releaseLockCollection"]).document(service_lock_document_id(owner))
    fields = ["kind", "revision", "method", "route", "path", "startedAt", "job", "library", "batchId",
              "receiptPath", "dispatchToken"]
    rows = []
    for request_id, row in _document_inventory(firestore, lock.collection(MATERIAL_INGRESS_COLLECTION), fields):
        item = {key: row.get(key) for key in fields}
        if isinstance(item["startedAt"], datetime):
            item["startedAt"] = item["startedAt"].isoformat()
        rows.append({"requestId": request_id, **item})
    return rows


def legacy_work(firestore, *, rollback=False):
    from google.cloud.firestore_v1.base_query import FieldFilter
    from app.domain.rag_versions import LIBRARIES
    from app.repositories.rag_versions import COMPLETE

    queued = firestore.collection("monitor_rag_commands").where(filter=FieldFilter("state", "in", ["queued", "running"]))
    roots = firestore.collection("monitor_rag_replacements")
    rows = []
    fields = ["state", "kind", "body.library", "body.request.library", "body.runId"]
    for command_id, record in _document_inventory(firestore, queued, fields):
        body = record.get("body") if isinstance(record.get("body"), dict) else {}
        target = body["request"] if isinstance(body.get("request"), dict) else body
        rows.append({"commandId": command_id, "kind": record.get("kind"), "state": record.get("state"),
                     "library": target.get("library"), "runId": body.get("runId")})
    work = {"pendingCommands": bool(rows), "pendingCommandRows": rows, "leasedLibraries": [], "leaseRows": []}
    if rollback:
        work.update(openReplacements=[], pausedRuns=[], reservedResources=[])
    for key in LIBRARIES:
        root = roots.document(key)
        row = root.get(field_paths=["leaseUntil", "token", "job.stage", "job.runId"]).to_dict() or {}
        expiry = row.get("leaseUntil")
        if (expiry and expiry > datetime.now(timezone.utc)) or (row.get("token") and not expiry):
            work["leasedLibraries"].append(key)
            job = row.get("job") or {}
            work["leaseRows"].append({"library": key, "runId": job.get("runId"), "stage": job.get("stage"),
                                      "leaseUntil": expiry.isoformat() if expiry else None})
        if rollback:
            if row.get("job") is not None and row["job"].get("stage") not in COMPLETE:
                work["openReplacements"].append(key)
            for child, field in (("paused", "pausedRuns"), ("reserved_resources", "reservedResources")):
                if list(root.collection(child).select([]).limit(1).stream()):
                    work[field].append(key)
    return work


def collect_material_ingress(gcloud, *, candidate_revision, candidate_image, rollback_manifest=None,
                             tolerate_unverified_peers=False):
    validate_image(candidate_image)
    service = gcloud("run", "services", "describe", WEB_SERVICE, f"--region={REGION}")
    routes = _routes(service)
    names = sorted({name for name, _, _ in routes})
    if candidate_revision not in names:
        raise ValueError("Candidate revision has no verified service or tagged entry point")
    ingress = []
    for name in names:
        revision = gcloud("run", "revisions", "describe", name, f"--region={REGION}")
        try:
            peer = _web_ingress(gcloud, revision, name, candidate_revision, candidate_image,
                                rollback_manifest=rollback_manifest)
        except (ValueError, subprocess.SubprocessError) as exc:
            if not tolerate_unverified_peers or name == candidate_revision:
                raise
            # The older revision was read successfully. Failure to establish its
            # write contract leaves a 0% candidate browse-only.
            peer = {"revision": name, "image": (revision.get("status") or {}).get("imageDigest"),
                    "compatible": False, "registrationCompatible": False, "flags": {}, "legacyApi": "unknown",
                    "requiredJobs": {}, "reason": str(exc)}
        ingress.append(peer)
    paused = [peer for peer in ingress if peer["legacyApi"] == "startup-disabled"]
    for peer in paused:
        peer["pauseHoldsTraffic"] = any(name == peer["revision"] and percent for name, _, percent in routes)
    blocked_at_entry = any(not peer["registrationCompatible"] or peer.get("pauseHoldsTraffic") for peer in ingress)
    pending, reason = None, ""
    if not tolerate_unverified_peers or not blocked_at_entry:
        try:
            revisions = gcloud("run", "revisions", "list", f"--service={WEB_SERVICE}", f"--region={REGION}")
            pending = retiring_web_writers(revisions, names, candidate_image)
            reason = "Waiting for previous web processes to retire: " + ", ".join(pending) if pending else ""
        except (ValueError, subprocess.SubprocessError) as exc:
            if not tolerate_unverified_peers:
                raise
            pending, reason = None, "Cannot verify prior web infrastructure retirement: " + str(exc)
        for peer in paused:
            peer["retiringRevisions"] = pending
            if reason:
                peer["compatible"] = peer["registrationCompatible"] = False
                peer["reason"] = reason
    return {"serviceGeneration": service["metadata"]["generation"], "routes": routes,
            "ingress": ingress, "retiringRevisions": pending, "retirementCheckReason": reason}


def governed_job_read(credentials, name):
    from google.auth.transport.requests import AuthorizedSession

    with AuthorizedSession(credentials) as http:
        result = http.get(f"https://run.googleapis.com/v2/projects/{PROJECT}/locations/{REGION}/jobs/{name}", timeout=30)
        result.raise_for_status()
        return result.json()


def _selected_jobs(web, jobs, image, read_job):
    receipts = {}
    required = {name: module for peer in web["ingress"] for name, module in peer["requiredJobs"].items()}
    for name, module in required.items():
        if name not in jobs:
            receipts[name] = {"ready": False, "reason": "absent from regional Job inventory"}
            continue
        job = read_job(name)
        try:
            if module == MUTATION_MODULE:
                receipts[name] = verified_mutation_job(job, image, name)
            else:
                upload = name == registration_job_name(image, upload_enabled=True)
                receipts[name] = verified_registration_job(job, image, upload_enabled=upload)
        except ValueError as exc:
            receipts[name] = {"ready": False, "reason": str(exc)}
    return receipts


def verify_material_routes_unchanged(gcloud, web):
    after = gcloud("run", "services", "describe", WEB_SERVICE, f"--region={REGION}")
    if after["metadata"]["generation"] != web["serviceGeneration"] or _routes(after) != web["routes"]:
        raise ValueError("Service routing changed while reading material writers; repeat the check")


def collect_material_writers(gcloud, firestore, *, candidate_revision, candidate_image,
                             list_operations, read_job, rollback_manifest=None):
    web = collect_material_ingress(gcloud, candidate_revision=candidate_revision, candidate_image=candidate_image,
                                   rollback_manifest=rollback_manifest)
    active_requests = list_material_requests(firestore)
    legacy = legacy_work(firestore)
    jobs, operations, active = _job_inventory(gcloud, list_operations)
    selected = _selected_jobs(web, jobs, candidate_image, read_job)
    verify_material_routes_unchanged(gcloud, web)
    return {"candidateRevision": candidate_revision, "candidateImage": candidate_image,
            "capturedAt": datetime.now(timezone.utc).isoformat(), **web, "jobs": jobs, "activeExecutions": active,
            "selectedJobs": selected, "activeWebRequests": active_requests, "pendingOperations": operations, "legacyWork": legacy,
            "activityCounts": {"requestMarkers": len(active_requests), "legacyCommands": len(legacy["pendingCommandRows"]),
                               "leasedLibraries": len(legacy["leasedLibraries"]), "pendingOperations": len(operations),
                               "activeExecutions": len(active)}}


def require_material_cutover(report):
    required = {}
    blockers = []
    if report.get("unfencedRagRevisions"):
        blockers.append("Retire old writable document ingress: " + ", ".join(report["unfencedRagRevisions"]))
    if report.get("retiringRevisions") is None:
        blockers.append(report.get("retirementCheckReason") or "Prior web infrastructure retirement was not verified")
    retiring = set(report.get("retiringRevisions") or [])
    for web in report["ingress"]:
        retiring.update(web.get("retiringRevisions") or [])
        if not web["compatible"]:
            detail = (": " + web["reason"]) if web.get("reason") else ""
            blockers.append(f"Unverified material writer on a reachable revision: {web['revision']}{detail}")
        required.update(web["requiredJobs"])
    if retiring:
        blockers.append(f"Retiring material web revisions ({len(retiring)}): " + ", ".join(sorted(retiring)))
    if required and not all(peer["registrationCompatible"] for peer in report["ingress"]):
        blockers.append("Reachable web revision prevents the candidate material API from accepting requests")
    for name in required:
        verification = report["selectedJobs"][name]
        if not verification["ready"]:
            blockers.append(f"Web-selected material worker {name}: {verification['reason']}")
    legacy = report["legacyWork"]
    groups = [
        ("Material requests still in flight", report["activeWebRequests"],
         ("requestId", "kind", "revision", "method", "path", "startedAt", "job", "library", "batchId",
          "receiptPath", "dispatchToken")),
        ("Cloud Run operations still unresolved", report["pendingOperations"],
         ("operation", "job", "reason", "requestAssociation", "library", "batchId", "dispatchToken")),
        ("Material executions still in flight", report["activeExecutions"],
         ("execution", "job", "reason", "requestAssociation", "library", "batchId", "dispatchToken")),
        ("Legacy material commands still active", legacy.get("pendingCommandRows", []),
         ("commandId", "state", "kind", "library", "runId")),
        ("Legacy writer leases", legacy.get("leaseRows", []), ("library", "runId", "stage", "leaseUntil")),
    ]
    for title, rows, fields in groups:
        if rows:
            blockers.append(f"{title} ({len(rows)}):")
            blockers.extend("  " + " ".join(f"{key}={row[key]}" for key in fields if row.get(key)) for row in rows)
    if legacy["pendingCommands"] and not legacy.get("pendingCommandRows"):
        blockers.append("Legacy material commands still active")
    if legacy["leasedLibraries"] and not legacy.get("leaseRows"):
        blockers.append(f"Legacy writer leases ({len(legacy['leasedLibraries'])}): " + ", ".join(legacy["leasedLibraries"]))
    if blockers:
        raise ValueError("\n".join(blockers))


def main():
    from google.cloud import firestore
    from google.oauth2 import service_account
    from scripts.credential_preflight import approved_credential_path
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-revision", required=True)
    parser.add_argument("--candidate-image", required=True)
    parser.add_argument("--credential-file", required=True)
    parser.add_argument("--evidence-file", type=Path, required=True)
    args = parser.parse_args()
    key = str(approved_credential_path(args.credential_file))
    credentials = service_account.Credentials.from_service_account_file(key, scopes=["https://www.googleapis.com/auth/cloud-platform"])
    db = firestore.Client(project=PROJECT, database="lcs-user-data", credentials=credentials)
    env = {**os.environ, "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE": key}
    def gcloud(*parts):
        exe = shutil.which("gcloud") or "gcloud" if os.name == "nt" else "gcloud"
        data = subprocess.run([exe, f"--project={PROJECT}", *parts, "--format=json", "--quiet"],
                              env=env, capture_output=True, text=True, check=True, timeout=90)
        return json.loads(data.stdout)
    report = collect_material_writers(gcloud, db, candidate_revision=args.candidate_revision, candidate_image=args.candidate_image,
                                      list_operations=lambda: pending_run_operations(credentials),
                                      read_job=lambda name: governed_job_read(credentials, name))
    # Each check records a new snapshot even when a writer prevents promotion.
    with args.evidence_file.open("x", encoding="utf-8") as fp:
        json.dump(report, fp, ensure_ascii=False, indent=2)
    require_material_cutover(report)


if __name__ == "__main__":
    main()
