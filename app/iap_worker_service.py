"""Private Cloud Tasks target for committed Monitor roster operations."""
from contextlib import asynccontextmanager, contextmanager
import logging
import os
import re
from time import monotonic

from fastapi import FastAPI, HTTPException, Request, Response
from google.api_core.exceptions import GoogleAPICallError, RetryError
from google.auth.compute_engine import Credentials
from google.auth.transport.requests import AuthorizedSession
from google.cloud import firestore
from starlette.concurrency import run_in_threadpool

from app.iap_job_contract import JOB_ACCOUNT, PROJECT, PROJECT_NUMBER, REGION
from app.iap_warm_contract import QUEUE_NAME, WORKER_NAME
from app.jobs.iap_access import _metadata_value, require_roster_source
from app.repositories.iap_policy import LcsIapPolicy
from app.repositories.iap_queue import IapQueue, OUTBOX_BUDGET_SECONDS
from app.settings import get_settings


logger = logging.getLogger(__name__)
OUTBOX_JOB = "oura-navi-monitor-iap-outbox"


@contextmanager
def production_processor():
    settings = get_settings()
    require_roster_source(settings)
    if (os.environ.get("K_SERVICE") != WORKER_NAME or os.environ.get("FIRESTORE_EMULATOR_HOST")
            or settings.monitor_allow_unverified_local
            or _metadata_value("project/project-id") != PROJECT
            or _metadata_value("instance/region") != f"projects/{PROJECT_NUMBER}/regions/{REGION}"
            or _metadata_value("instance/service-accounts/default/email") != JOB_ACCOUNT):
        raise RuntimeError("IAP worker runtime identity or roster configuration is incorrect")
    credentials = Credentials(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    db = firestore.Client(project=PROJECT, database=settings.monitor_firestore_database, credentials=credentials)
    queue = IapQueue(db)

    def process(operation_id):
        with AuthorizedSession(credentials, refresh_timeout=3) as http:
            return queue.process_operation(operation_id, LcsIapPolicy(http))

    def recover():
        deadline = monotonic() + OUTBOX_BUDGET_SECONDS
        with AuthorizedSession(credentials, refresh_timeout=3) as http:
            return queue.recover_stale(LcsIapPolicy(http, deadline=deadline), deadline=deadline)

    try:
        yield process, recover
    finally:
        db.close()


@asynccontextmanager
async def lifespan(app):
    with production_processor() as (process, recover):
        app.state.process_operation = process
        app.state.recover_stale = recover
        yield


app = FastAPI(lifespan=lifespan, openapi_url=None, docs_url=None, redoc_url=None)


@app.get("/healthz")
def health():
    # Lifespan verifies the runtime identity before accepting any HTTP requests.
    return {"ready": True}


async def require_empty(request):
    if request.query_params:
        raise HTTPException(status_code=400, detail="Request accepts no query or body")
    async for chunk in request.stream():
        if chunk:
            raise HTTPException(status_code=400, detail="Request accepts no query or body")


@app.post("/maintenance/iap-outbox")
async def maintain_outbox(request: Request):
    # Cloud Run authenticates the dedicated invoker. Scheduler headers identify
    # the expected route and are not a substitute for that IAM check.
    names = {OUTBOX_JOB, *(f"projects/{project}/locations/{REGION}/jobs/{OUTBOX_JOB}"
                           for project in (PROJECT, PROJECT_NUMBER))}
    if (request.headers.get("X-CloudScheduler") != "true"
            or request.headers.get("X-CloudScheduler-JobName") not in names):
        raise HTTPException(status_code=403, detail="Unexpected scheduler")
    await require_empty(request)
    try:
        result = await run_in_threadpool(request.app.state.recover_stale)
    except (GoogleAPICallError, RetryError):
        raise HTTPException(status_code=503, detail="Recovery queue temporarily unavailable") from None
    if result["errors"]:
        logger.warning("IAP receipt recovery needs attention: %s", result)
    return result


@app.post("/tasks/iap/{operation_id}", status_code=204)
async def deliver(operation_id: str, request: Request):
    # Cloud Run verifies the Google OIDC token and service audience and enforces
    # the private invoker binding. The reserved delivery headers additionally
    # tie the callback to this queue, operation, and dispatch attempt.
    if request.headers.get("X-CloudTasks-QueueName") != QUEUE_NAME:
        raise HTTPException(status_code=403, detail="Unexpected delivery queue")
    if (not re.fullmatch(r"[0-9a-f]{32}", operation_id)
            or not re.fullmatch(rf"iap-{operation_id}-[1-9][0-9]*", request.headers.get("X-CloudTasks-TaskName", ""))):
        raise HTTPException(status_code=400, detail="Invalid operation or delivery name")
    await require_empty(request)
    try:
        finished = await run_in_threadpool(request.app.state.process_operation, operation_id)
    except (GoogleAPICallError, RetryError):
        logger.warning("IAP delivery could not establish the durable receipt state")
        finished = False
    if not finished:
        raise HTTPException(status_code=503, detail="Operation requires redelivery")
    return Response(status_code=204)
