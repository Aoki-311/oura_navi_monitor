"""Dispatch only explicitly accepted registration work to the matching Cloud Run Job."""
import os
import re
from uuid import UUID

from app.domain.rag_versions import VersionConflict
from app.repositories.material_catalog import CLOUD_ERRORS, authenticated_session
from app.repositories.rag_worker import LOCATION, RUN, SERVICE, verified_job
from app.services.material_upload_batches import UploadIssue, paths


JOB_NAME = "oura-navi-monitor-rag-register"
JOB_RESOURCE = f"{LOCATION}/jobs/{JOB_NAME}"
MODULE = "app.jobs.material_registration"
ACTIVE = {"preparing", "importing", "verifying"}


class RegistrationDriver:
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
        with self.sessions() as http:
            job = verified_job(http, self.revision, resource=JOB_RESOURCE, module=MODULE,
                               permissions=["run.jobs.run", "run.jobs.runWithOverrides"])
        task = job["template"]["template"]
        flags = [e.get("value") for e in task["containers"][0].get("env", [])
                 if e.get("name") == "MATERIAL_REGISTRATION_ENABLED"]
        if (flags != ["true"] or not job.get("etag") or int(job["template"].get("taskCount", 1)) != 1
                or not re.fullmatch(r"[0-9]+s", task.get("timeout", "")) or int(task["timeout"][:-1]) < 3600):
            raise VersionConflict("RAG登録 Job の設定を確認してください。")
        self.etag = job["etag"]

    def dispatch(self, service, lib, actor, batch_id, record, *, retry=False, confirmed=False):
        active = record["state"] in ACTIVE
        requested_retry = retry and record["state"] == "failed" and record["retryable"]
        if not (active or requested_retry):
            return record
        if not self.background:
            return record if confirmed else service.advance(lib, actor, batch_id, retry=retry)
        if not self.etag:
            self.ready()
        owner = paths(lib, actor).rsplit("/", 1)[1]
        args = ["-m", MODULE, "--library", lib.id, "--owner", owner, "--batch", str(UUID(str(batch_id)))]
        if requested_retry:
            args.append("--retry")
        try:
            with self.sessions() as http:
                response = http.post(RUN + JOB_RESOURCE + ":run",
                                     json={"etag": self.etag, "overrides": {"containerOverrides": [{"args": args}]}},
                                     timeout=(3, 15))
                response.raise_for_status()
                if not response.json().get("name"):
                    raise ValueError("missing operation")
        except (*CLOUD_ERRORS, ValueError) as exc:
            raise UploadIssue(503, "登録の受付は保存されています。進み具合を確認し、必要に応じて再開してください。") from exc
        return record


def registration_driver():
    return RegistrationDriver(hosted=bool(os.getenv("K_SERVICE") or os.getenv("K_REVISION")),
                              revision=os.getenv("K_REVISION", ""))
