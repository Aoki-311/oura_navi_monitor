"""Dispatch only explicitly accepted registration work to the matching Cloud Run Job."""
import os
import re

from fastapi import Request

from app.domain.rag_diagnostics import exception_diagnostic, rpc_diagnostic
from app.domain.rag_versions import VersionConflict
from app.material_registration_contract import (IMAGE_ENV, JOB_RESOURCE, MODULE, MUTATION_JOB_ENV,
                                                MUTATION_JOB_NAME, MUTATION_MODULE, PARENT, registration_job_name,
                                                validate_mutation_name, verified_mutation_job, verified_registration_job)
from app.repositories.material_catalog import CLOUD_ERRORS, authenticated_session
from app.repositories.rag_worker import LOCATION, PROJECT_NUMBER, RUN, SERVICE, JobAccessDenied, verified_job
from app.services.material_dispatch import READY_TOKEN, REASONS, dispatch_args
from app.services.material_release_window import FIRESTORE_ERRORS, release_marker, start_handoff
from app.services.material_upload_batches import paths
from app.settings import get_settings


ACTIVE = {"preparing", "importing", "verifying"}


class JobServiceUnavailable(VersionConflict):
    """The bound Job could not be checked because the control plane is unavailable."""


class RegistrationDriver:
    resource = JOB_RESOURCE
    module = MODULE
    active_states = ACTIVE

    def __init__(self, *, hosted, revision="", sessions=authenticated_session, release_lock=None):
        self.background = hosted
        self.revision = revision
        self.sessions = sessions
        self.release_lock = release_lock
        self.etag = None

    def ready(self):
        if not self.background:
            return
        if os.environ.get("K_SERVICE") != SERVICE or not re.fullmatch(SERVICE + r"-[a-z0-9-]+", self.revision):
            raise VersionConflict("この環境では RAG登録 Job を起動できません。")
        self.etag = None
        settings = get_settings()
        pin = os.getenv(IMAGE_ENV, "")
        if self.module == MUTATION_MODULE:
            name = os.getenv(MUTATION_JOB_ENV, "")
            if not settings.material_mutations_enabled:
                raise VersionConflict("この環境では資料の差し替え・削除を利用できません。")
            try:
                validate_mutation_name(pin, name)
            except ValueError as exc:
                raise VersionConflict("差し替え・削除用の Job が設定されていません。") from exc
            self.resource = f"{PARENT}/jobs/{name}"
        else:
            if not settings.material_registration_enabled:
                raise VersionConflict("この環境では RAG登録を利用できません。")
            try:
                name = registration_job_name(pin, upload_enabled=settings.material_storage_upload_enabled)
            except ValueError as exc:
                raise VersionConflict("RAG登録用の Job が設定されていません。") from exc
            self.resource = f"{PARENT}/jobs/{name}"
        try:
            with self.sessions() as http:
                job = verified_job(http, self.revision, resource=self.resource, module=self.module,
                                   permissions=["run.jobs.run", "run.jobs.runWithOverrides"])
        except CLOUD_ERRORS as exc:
            if exception_diagnostic(exc)["category"] == "permission":
                raise JobAccessDenied(REASONS["permission"]) from exc
            raise JobServiceUnavailable("処理サービスと通信できません。少し時間をおいて再試行してください。") from exc
        try:
            if self.module == MUTATION_MODULE:
                verified_mutation_job(job, pin, name)
            else:
                verified_registration_job(job, pin, upload_enabled=settings.material_storage_upload_enabled)
        except ValueError as exc:
            raise VersionConflict("資料管理 Job の設定が、この画面と一致していません。") from exc
        self.etag = job["etag"]

    def dispatch(self, service, lib, actor, batch_id, record, *, retry=False, confirmed=False, dispatch_token=READY_TOKEN):
        if record.get("observationOnly"):
            return record
        active = record["state"] in self.active_states
        requested_retry = retry and record["state"] == "failed" and record["retryable"]
        if not (active or requested_retry):
            return record
        if not self.background:
            return record if confirmed else service.advance(lib, actor, batch_id, retry=retry)
        if requested_retry:
            record, changed = service.retry_once(lib, actor, batch_id)
            if not changed:
                return record
        claimed, won = service.reserve_dispatch(lib, actor, batch_id, dispatch_token)
        if not won:
            if claimed["state"] in {"completed", "restored"}:
                return service.get(lib, actor, batch_id)
            return claimed
        token = claimed["dispatch"]["token"]

        def result(state, reason=""):
            return service.dispatch_result(lib, actor, batch_id, token, state, reason)

        if not self.etag:
            try:
                self.ready()
            except JobServiceUnavailable:
                return result("failed", "temporarily_unavailable")
            except JobAccessDenied:
                return result("failed", "permission")
            except VersionConflict:
                return result("failed", "configuration")
            except CLOUD_ERRORS as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                return result("failed", "permission" if status in {401, 403} else "temporarily_unavailable")
        owner = paths(lib, actor).rsplit("/", 1)[1]
        args = dispatch_args(self.module, lib.id, owner, batch_id, token)
        handoff = None
        if self.release_lock is not None:
            section = "mutations" if self.module == MUTATION_MODULE else "registrations"
            receipt_path = f"gs://{lib.bucket}/{paths(lib, actor)}/{section}/{batch_id}.json"
            try:
                handoff = start_handoff(self.release_lock, self.resource, self.revision, lib, batch_id, token, receipt_path)
            except FIRESTORE_ERRORS:
                return result("failed", "temporarily_unavailable")
            args.append("--release-handoff")
        try:
            with self.sessions() as http:
                response = http.post(RUN + self.resource + ":run",
                                     json={"etag": self.etag, "overrides": {"containerOverrides": [{"args": args}]}},
                                     timeout=(3, 15))
                state, reason = self.launch_reply(response)
        except (*CLOUD_ERRORS, ValueError):
            state, reason = "uncertain", "unknown_ack"
        if handoff and state == "failed":
            # The provider definitively rejected this launch. A timeout remains
            # fenced until a real worker checks in or an operator reconciles it.
            release_marker(*handoff)
        return result(state, reason)

    @staticmethod
    def launch_reply(response):
        status = response.status_code
        if status in {401, 403}:
            return "failed", "permission"
        if 400 <= status < 500 and status != 408:
            return "failed", "temporarily_unavailable" if status == 429 else "configuration"
        if not 200 <= status < 300:
            return "uncertain", "unknown_ack"
        operation = response.json()
        if not isinstance(operation, dict):
            return "uncertain", "unknown_ack"
        name = operation.get("name")
        location_by_number = LOCATION.replace(LOCATION.split("/")[1], PROJECT_NUMBER, 1)
        if not isinstance(name, str) or not any(re.fullmatch(re.escape(loc) + r"/operations/[a-zA-Z0-9_-]+", name)
                                                for loc in (LOCATION, location_by_number)):
            return "uncertain", "unknown_ack"
        if operation.get("done") and operation.get("error"):
            category = rpc_diagnostic([operation["error"]])["category"]
            return "failed", "permission" if category == "permission" else "temporarily_unavailable"
        return "accepted", ""


def registration_driver(request: Request = None):
    return RegistrationDriver(hosted=bool(os.getenv("K_SERVICE") or os.getenv("K_REVISION")),
                              revision=os.getenv("K_REVISION", ""),
                              release_lock=getattr(request.state, "material_release_lock", None) if request else None)


class MaterialMutationDriver(RegistrationDriver):
    job_name = MUTATION_JOB_NAME
    resource = f"{LOCATION}/jobs/{job_name}"
    module = MUTATION_MODULE
    active_states = {"running"}


def mutation_driver(request: Request = None):
    return MaterialMutationDriver(hosted=bool(os.getenv("K_SERVICE") or os.getenv("K_REVISION")),
                                  revision=os.getenv("K_REVISION", ""),
                              release_lock=getattr(request.state, "material_release_lock", None) if request else None)
