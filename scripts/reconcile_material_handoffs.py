"""Verify one expired material handoff against the original receipt and Cloud Run executions.

Run as python -m scripts.reconcile_material_handoffs. Without --apply all operations are reads.
"""
import argparse
from copy import deepcopy
from functools import partial
import json
import re
from uuid import UUID

from google.api_core.exceptions import FailedPrecondition, GoogleAPICallError, NotFound
from google.auth.transport.requests import AuthorizedSession
from google.cloud import firestore
from google.oauth2 import service_account

from app.iap_job_contract import JOB_ACCOUNT, WEB_SERVICE
from app.material_registration_contract import MODULE, MUTATION_MODULE, PARENT, same_resource
from app.release_scope import MONITOR_RELEASE_OWNER
from app.repositories.material_catalog import CATALOG, CLOUD_ERRORS
from app.repositories.material_storage import MaterialStorage
from app.services.material_dispatch import dispatch_args, terminal_binding, validate_dispatch
from app.services.material_mutations import MaterialMutations
from app.services.material_registrations import MaterialRegistrations
from app.services.material_release_window import handoff_document, lock_document
from app.services.material_upload_batches import StoredOwner, UploadIssue, paths
from app.domain.rag_versions import VersionConflict
from scripts.credential_preflight import approved_credential_path
from scripts.material_writer_preflight import pending_run_operations, _pending_material_operations


class CannotClear(ValueError):
    pass


def canonical_uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise CannotClear("Invalid receipt or dispatch ID")
    return value


class Intake:
    def __init__(self, uri):
        match = re.fullmatch(r"gs://([^/]+)/_monitor_uploads/v1/([^/]+)/([^/]+)/([0-9a-f]{64})/"
                             r"(registrations|mutations)/([^/]+)\.json", uri)
        if not match:
            raise CannotClear("Expected the original scoped material receipt URI")
        bucket, bu, library, owner, section, batch = match.groups()
        self.lib = CATALOG.get(library)
        self.actor = StoredOwner(owner)
        self.batch = canonical_uuid(batch)
        if not self.lib or (self.lib.bucket, self.lib.bu) != (bucket, bu):
            raise CannotClear("Receipt is outside the selected library")
        self.uri = f"gs://{bucket}/{paths(self.lib, self.actor)}/{section}/{self.batch}.json"
        self.mutation = section == "mutations"
        if self.uri != uri:
            raise CannotClear("Noncanonical receipt URI")

    def job_name(self, value):
        name = value.rsplit("/", 1)[-1] if isinstance(value, str) else ""
        pattern = r"-rag-mutate(?:-[0-9a-f]{16})?" if self.mutation else r"-rag-(?:register|(?:add|reg)-[0-9a-f]{16})"
        if not re.fullmatch(re.escape(WEB_SERVICE) + pattern, name) or not same_resource(value, f"{PARENT}/jobs/{name}"):
            raise CannotClear("Wrong worker for this receipt")
        return name

    def args(self, token):
        module = MUTATION_MODULE if self.mutation else MODULE
        return dispatch_args(module, self.lib.id, self.actor.digest, self.batch, token)


def verified_execution(row, intake, job, token, *, retry=False):
    prefix = f"{PARENT}/jobs/{job}/executions/"
    name = row.get("name") or ""
    short = name.rsplit("/", 1)[-1]
    template = row.get("template") or {}
    containers = template.get("containers") or []
    args = intake.args(token)
    patterns = [args + ["--release-handoff"]]
    if retry:
        patterns.append(args)  # The retry may have come from the previous web revision.
    completed = [c for c in row.get("conditions", []) if c.get("type") == "Completed"]
    terminal = {"CONDITION_SUCCEEDED"} if retry else {"CONDITION_SUCCEEDED", "CONDITION_FAILED"}
    if (not re.fullmatch(re.escape(job) + "-[a-z0-9-]+", short) or not same_resource(name, prefix + short)
            or not row.get("uid") or row.get("reconciling") or row.get("runningCount", 0) != 0
            or (row.get("job") not in (None, job) and not same_resource(row["job"], f"{PARENT}/jobs/{job}"))
            or not row.get("completionTime") or len(completed) != 1 or completed[0].get("state") not in terminal
            or template.get("serviceAccount") != JOB_ACCOUNT or len(containers) != 1
            or containers[0].get("args") not in patterns or containers[0].get("command") != ["python"]):
        raise CannotClear("Execution scope, invocation, worker identity or terminal outcome could not be verified")
    return short


class RunHistory:
    def __init__(self, http, credentials):
        self.http = http
        self.credentials = credentials

    def read(self, path, params=None):
        reply = self.http.get("https://run.googleapis.com/v2/" + path, params=params, timeout=30)
        reply.raise_for_status()
        return reply.json()

    def prove(self, intake, job, old_token, dispatch):
        new_token = canonical_uuid(dispatch.get("token"))
        execution = dispatch.get("execution") or ""
        if (dispatch.get("state") != "running" or new_token == old_token or not isinstance(execution, str)
                or not re.fullmatch(r"[a-z][a-z0-9-]+-[a-z0-9]+", execution)):
            raise CannotClear("Original receipt does not identify a different checked-in retry")
        new_job = intake.job_name(f"{PARENT}/jobs/{execution.rsplit('-', 1)[0]}")
        jobs = {job, new_job}
        pending = _pending_material_operations(pending_run_operations(self.credentials), jobs)
        if any(op["job"] in jobs or op["job"] is None for op in pending):
            raise CannotClear("A matching or unidentified Cloud Run launch is still pending")
        path = f"{PARENT}/jobs/{job}/executions"
        params, seen, matches = {"pageSize": 100}, set(), []
        while True:
            page = self.read(path, params)
            rows = page.get("executions", [])
            if not isinstance(rows, list):
                raise CannotClear("Incomplete execution list")
            for row in rows:
                containers = (row.get("template") or {}).get("containers") or []
                if any(old_token in (c.get("args") or []) for c in containers):
                    matches.append((verified_execution(row, intake, job, old_token), row["uid"]))
            token = page.get("nextPageToken")
            if token in (None, ""):
                break
            if not isinstance(token, str) or token in seen:
                raise CannotClear("Incomplete execution pagination")
            seen.add(token)
            params["pageToken"] = token
        if len(matches) != 1:
            raise CannotClear("No unique completed execution for the old token (a lost launch acknowledgement cannot be assumed idle)")
        listed_name, listed_uid = matches[0]
        detail = self.read(f"{path}/{listed_name}")
        old = verified_execution(detail, intake, job, old_token)
        new = verified_execution(self.read(f"{PARENT}/jobs/{new_job}/executions/{execution}"),
                                 intake, new_job, new_token, retry=True)
        if new != execution or old != listed_name or detail["uid"] != listed_uid or old == new:
            raise CannotClear("Cloud Run execution identity changed")
        return old, new


def receipt_dispatch(storage, path, row, generation):
    winner = row.get("completedDispatch")
    if isinstance(winner, dict) and winner.get("receiptDigest") == terminal_binding(row):
        proof = winner
    else:
        # Old writers removed the winning token in the terminal CAS. A retained
        # immediately preceding generation can still identify the checked-in worker.
        meta = storage.metadata(path, generation=str(generation))
        finalized = (meta or {}).get("timeFinalized") or (meta or {}).get("timeCreated")
        if not finalized:
            raise CannotClear("Legacy receipt has no terminal dispatch or object finalization timestamp")
        params = {"prefix": path, "versions": "true", "fields": "items(name,generation,timeDeleted),nextPageToken"}
        candidates, seen = [], set()
        while True:
            response = storage.http.get(storage.root, params=params, timeout=30)
            response.raise_for_status()
            page = response.json()
            for item in page.get("items", []):
                if item.get("name") == path and item.get("timeDeleted") == finalized:
                    candidates.append(str(item["generation"]))
            token = page.get("nextPageToken")
            if token in (None, ""):
                break
            if not isinstance(token, str) or token in seen:
                raise CannotClear("Incomplete receipt version history")
            seen.add(token)
            params["pageToken"] = token
        if len(candidates) != 1 or not 0 < int(candidates[0]) < int(generation):
            raise CannotClear("Legacy receipt has no winning token or uniquely adjacent retained GCS generation")
        response = storage.http.get(storage.object_url(path), params={"alt": "media", "generation": candidates[0]}, timeout=30)
        response.raise_for_status()
        previous = response.json()
        if not row.get("binding") or previous.get("binding") != row["binding"]:
            raise CannotClear("Previous receipt version has a different intake binding")
        proof = previous.get("dispatch")
    if not isinstance(proof, dict) or proof.get("state") != "running":
        raise CannotClear("Missing checked-in worker token in terminal receipt evidence")
    validate_dispatch({"dispatch": proof})
    return dict(proof)


def read_closed(intake, sessions):
    if intake.mutation:
        service = MaterialMutations(sessions=sessions)
        with service.connection(intake.lib) as cloud:
            row, generation = service.required(cloud, intake.lib, intake.actor, intake.batch)
            view = service.observed(cloud, intake.lib, deepcopy(row))
    else:
        service = MaterialRegistrations(sessions=sessions)
        with service.receipt_context(intake.lib, intake.actor, intake.batch, publish=False) as (ctx, _):
            row, generation = ctx.read()
            if not row:
                raise CannotClear("Original registration receipt is missing")
            view = service.observed_receipt(ctx, deepcopy(row))
    if view.get("state") not in {"completed", "restored"} or not re.fullmatch("[1-9][0-9]*", str(generation)):
        raise CannotClear("Original receipt has no verified successful terminal state")
    with sessions() as session:
        path = intake.uri.split("/", 3)[3]
        return str(generation), receipt_dispatch(MaterialStorage(session, intake.lib), path, row, generation)


def reconcile(marker, intake, old_token, read_receipt, history, *, apply=False):
    snapshot = marker.get(timeout=10)
    if not snapshot.exists:
        return {"state": "absent"}
    record = snapshot.to_dict()
    if (not snapshot.update_time or marker.id != "dispatch-" + canonical_uuid(old_token)
            or record.get("kind") != "job_handoff" or record.get("dispatchToken") != old_token
            or record.get("receiptPath") != intake.uri or record.get("library") != intake.lib.id
            or record.get("batchId") != intake.batch or not record.get("startedAt")
            or not re.fullmatch(re.escape(WEB_SERVICE) + "-[a-z0-9-]+", record.get("revision") or "")):
        raise CannotClear("Marker does not belong to this exact receipt and token")
    job = intake.job_name(record.get("job"))
    generation, dispatch = read_receipt(intake)
    old, new = history.prove(intake, job, old_token, dispatch)
    if read_receipt(intake) != (generation, dispatch):
        raise CannotClear("Receipt changed during verification")
    if apply:
        try:
            marker.delete(option=firestore.LastUpdateOption(snapshot.update_time), timeout=10)
        except (FailedPrecondition, NotFound):
            if not marker.get(timeout=10).exists:
                return {"state": "absent"}
            raise
    return {"state": "cleared" if apply else "verified", "receiptGeneration": generation,
            "oldExecution": old, "retryExecution": new}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credential-file", required=True)
    parser.add_argument("--receipt", required=True, help="Exact gs:// receiptPath from writer preflight")
    parser.add_argument("--dispatch-token", required=True, help="Exact stale dispatchToken from writer preflight")
    parser.add_argument("--apply", action="store_true", help="Conditionally remove just this verified Firestore marker")
    args = parser.parse_args(argv)
    try:
        intake = Intake(args.receipt)
        token = canonical_uuid(args.dispatch_token)
        credentials = service_account.Credentials.from_service_account_file(
            str(approved_credential_path(args.credential_file)), scopes=["https://www.googleapis.com/auth/cloud-platform"])
        db = firestore.Client(project=MONITOR_RELEASE_OWNER["project"], database=MONITOR_RELEASE_OWNER["firestoreDatabase"],
                              credentials=credentials)
        sessions = partial(AuthorizedSession, credentials)
        with sessions() as http:
            marker = handoff_document(lock_document(db), token)
            result = reconcile(marker, intake, token, lambda scope: read_closed(scope, sessions),
                               RunHistory(http, credentials), apply=args.apply)
    except (ValueError, KeyError, TypeError, AttributeError, UploadIssue, VersionConflict, GoogleAPICallError, *CLOUD_ERRORS) as error:
        print(json.dumps({"state": "blocked", "reason": str(error)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
