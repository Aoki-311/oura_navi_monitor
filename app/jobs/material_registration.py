"""Continue one confirmed receipt independently of the administrator's browser."""
import argparse
import os
from time import monotonic, sleep
from uuid import UUID

from app.repositories.material_catalog import CATALOG, CLOUD_ERRORS
from app.services.material_dispatch import DispatchSuperseded, HEARTBEAT_SECONDS
from app.material_registration_contract import IMAGE_ENV, JOB_NAME, upload_job_name
from app.services.material_registration_driver import ACTIVE
from app.services.material_registrations import MaterialRegistrations
from app.services.material_upload_batches import StoredOwner, UploadIssue
from app.settings import get_settings


def run_registration(service, library, owner, batch_id, *, retry=False, sleeper=sleep,
                     clock=monotonic, budget=3000, poll_interval=5, active_states=ACTIVE,
                     dispatch_token=None, execution=None):
    deadline = clock() + budget
    last_progress = None
    worker = None
    actor = StoredOwner(owner)
    if dispatch_token is not None:
        if not execution:
            raise ValueError("Cloud Run execution identity missing")
        worker = (str(UUID(str(dispatch_token))), execution)
    next_heartbeat = 0
    while clock() < deadline:
        try:
            if worker is None and execution:
                token = service.adopt_legacy_worker(library, actor, batch_id, execution)
                worker = (token, execution)
            arguments = {}
            if worker:
                if clock() >= next_heartbeat:
                    receipt = service.worker_dispatch(library, actor, batch_id, *worker)
                    if receipt["state"] not in active_states:
                        return receipt
                    next_heartbeat = clock() + HEARTBEAT_SECONDS
                arguments["worker"] = worker
            record = service.advance_owner(library, owner, batch_id, retry=retry, **arguments)
        except DispatchSuperseded:
            return {"state": "superseded"}
        except UploadIssue as exc:
            if exc.status not in (429, 503):
                raise
        except CLOUD_ERRORS:
            pass  # A new attempt reads the durable stage before advancing.
        except Exception:
            if worker:
                try:
                    service.worker_interrupted(library, actor, batch_id, *worker)
                except (*CLOUD_ERRORS, UploadIssue):
                    # If the receipt is temporarily unreachable, its bounded
                    # heartbeat still lets the operator recover the same work.
                    pass
            raise
        else:
            retry = False
            if record["state"] not in active_states:
                return record
            progress = (record["state"], tuple((row["fileId"], row["status"], row.get("stage")) for row in record.get("files", [])))
            if progress != last_progress:
                last_progress = progress
                continue
        sleeper(poll_interval)
    if worker:
        service.worker_interrupted(library, actor, batch_id, *worker)
    raise TimeoutError("RAG登録の進捗は保存されています。元の受付から再開できます。")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--library", required=True, choices=tuple(CATALOG))
    parser.add_argument("--owner", required=True, type=StoredOwner)
    parser.add_argument("--batch", required=True, type=UUID)
    parser.add_argument("--retry", action="store_true")
    parser.add_argument("--dispatch-token", type=UUID)
    args = parser.parse_args()
    settings = get_settings()
    try:
        expected_job = upload_job_name(os.getenv(IMAGE_ENV, "")) if settings.material_storage_upload_enabled else JOB_NAME
    except ValueError:
        parser.error("RAG登録用の Job が設定されていません。")
    if (os.environ.get("CLOUD_RUN_JOB") != expected_job or not settings.material_registration_enabled
            or settings.material_mutations_enabled):
        parser.error("このジョブでは RAG検索への登録を実行できません。")
    execution = os.environ.get("CLOUD_RUN_EXECUTION")
    launch = {"dispatch_token": args.dispatch_token, "execution": execution} if args.dispatch_token or execution else {}
    service = MaterialRegistrations(for_job=True, originals_only=not settings.material_storage_upload_enabled,
                                    allow_replacement_uploads=False)
    record = run_registration(service, CATALOG[args.library], args.owner.digest,
                              args.batch, retry=args.retry, **launch)
    if record["state"] not in {"completed", "superseded"}:
        raise SystemExit("登録が停止しました。資料管理の受付で理由を確認してください。")


if __name__ == "__main__":
    main()
