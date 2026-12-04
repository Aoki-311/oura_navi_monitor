"""Dispatch only explicitly accepted registration work to the matching Cloud Run Job."""
import os
import re
from uuid import UUID

from app.domain.rag_diagnostics import exception_diagnostic, rpc_diagnostic
from app.domain.rag_versions import VersionConflict
from app.material_registration_contract import IMAGE_ENV, JOB_RESOURCE, MODULE, PARENT, upload_job_name, verified_registration_job
from app.repositories.material_catalog import CLOUD_ERRORS, authenticated_session
from app.repositories.rag_worker import LOCATION, PROJECT_NUMBER, RUN, SERVICE, JobAccessDenied, verified_job
from app.services.material_dispatch import READY_TOKEN, REASONS
from app.services.material_upload_batches import paths
from app.settings import get_settings


ACTIVE = {"preparing", "importing", "verifying"}


class JobServiceUnavailable(VersionConflict):
    """The bound Job could not be checked because the control plane is unavailable."""


class RegistrationDriver:
    resource = JOB_RESOURCE
    module = MODULE
    flag = "MATERIAL_REGISTRATION_ENABLED"
    active_states = ACTIVE

    def __init__(self, *, hosted, revision="", sessions=authenticated_session):
        self.background = hosted
        self.revision = revision
        self.sessions = sessions
        self.etag = None

    def ready(self):
        if not self.background:
            return
        if os.environ.get("K_SERVICE") != SERVICE or not re.fullmatch(SERVICE + r"-[a-z0-9-]+", self.revision):
            raise VersionConflict("この環境では RAG登録 Job を起動できません。")
        self.etag = None
        if self.module == MODULE:
            settings = get_settings()
            if not settings.material_registration_enabled:
                raise VersionConflict("この環境では RAG登録を利用できません。")
            pin = os.getenv(IMAGE_ENV, "")
            if settings.material_storage_upload_enabled:
                try:
                    self.resource = f"{PARENT}/jobs/{upload_job_name(pin)}"
                except ValueError as exc:
                    raise VersionConflict("RAG登録用の Job が設定されていません。") from exc
        try:
            with self.sessions() as http:
                job = verified_job(http, self.revision, resource=self.resource, module=self.module,
                                   permissions=["run.jobs.run", "run.jobs.runWithOverrides"])
        except CLOUD_ERRORS as exc:
            if exception_diagnostic(exc)["category"] == "permission":
                raise JobAccessDenied(REASONS["permission"]) from exc
            raise JobServiceUnavailable("処理サービスと通信できません。少し時間をおいて再試行してください。") from exc
        task = job["template"]["template"]
        if self.module == MODULE:
            try:
                image = pin if settings.material_storage_upload_enabled else task["containers"][0]["image"]
                verified_registration_job(job, image,
                                          upload_enabled=settings.material_storage_upload_enabled)
            except ValueError as exc:
                raise VersionConflict("RAG登録用の Job の設定が、この画面と一致していません。") from exc
            self.etag = job["etag"]
            return
        flags = [e.get("value") for e in task["containers"][0].get("env", [])
                 if e.get("name") == self.flag]
        if (flags != ["true"] or not job.get("etag") or int(job["template"].get("taskCount", 1)) != 1
                or not re.fullmatch(r"[0-9]+s", task.get("timeout", "")) or int(task["timeout"][:-1]) < 3600):
            raise VersionConflict("RAG登録 Job の設定を確認してください。")
        self.etag = job["etag"]

    def dispatch(self, service, lib, actor, batch_id, record, *, retry=False, confirmed=False, dispatch_token=READY_TOKEN):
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
        args = ["-m", self.module, "--library", lib.id, "--owner", owner, "--batch", str(UUID(str(batch_id))),
                "--dispatch-token", token]
        try:
            with self.sessions() as http:
                response = http.post(RUN + self.resource + ":run",
                                     json={"etag": self.etag, "overrides": {"containerOverrides": [{"args": args}]}},
                                     timeout=(3, 15))
                state, reason = self.launch_reply(response)
        except (*CLOUD_ERRORS, ValueError):
            state, reason = "uncertain", "unknown_ack"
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


def registration_driver():
    return RegistrationDriver(hosted=bool(os.getenv("K_SERVICE") or os.getenv("K_REVISION")),
                              revision=os.getenv("K_REVISION", ""))


class MaterialMutationDriver(RegistrationDriver):
    job_name = "oura-navi-monitor-rag-mutate"
    resource = f"{LOCATION}/jobs/{job_name}"
    module = "app.jobs.material_mutations"
    flag = "MATERIAL_MUTATIONS_ENABLED"
    active_states = {"running"}


def mutation_driver():
    return MaterialMutationDriver(hosted=bool(os.getenv("K_SERVICE") or os.getenv("K_REVISION")),
                                  revision=os.getenv("K_REVISION", ""))
