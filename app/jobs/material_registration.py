"""Continue one confirmed receipt independently of the administrator's browser."""
import argparse
import os
from time import monotonic, sleep
from uuid import UUID

from app.repositories.material_catalog import CATALOG, CLOUD_ERRORS
from app.services.material_registration_driver import ACTIVE, JOB_NAME
from app.services.material_registrations import MaterialRegistrations
from app.services.material_upload_batches import StoredOwner, UploadIssue
from app.settings import get_settings


def run_registration(service, library, owner, batch_id, *, retry=False, sleeper=sleep,
                     clock=monotonic, budget=3000, poll_interval=5, active_states=ACTIVE):
    deadline = clock() + budget
    last_progress = None
    while clock() < deadline:
        try:
            record = service.advance_owner(library, owner, batch_id, retry=retry)
        except UploadIssue as exc:
            if exc.status not in (429, 503):
                raise
        except CLOUD_ERRORS:
            pass  # A new attempt reads the durable stage before advancing.
        else:
            retry = False
            if record["state"] not in active_states:
                return record
            progress = (record["state"], tuple((row["fileId"], row["status"], row.get("stage")) for row in record.get("files", [])))
            if progress != last_progress:
                last_progress = progress
                continue
        sleeper(poll_interval)
    raise TimeoutError("RAG登録の進捗は保存されています。元の受付から再開できます。")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--library", required=True, choices=tuple(CATALOG))
    parser.add_argument("--owner", required=True, type=StoredOwner)
    parser.add_argument("--batch", required=True, type=UUID)
    parser.add_argument("--retry", action="store_true")
    args = parser.parse_args()
    if os.environ.get("CLOUD_RUN_JOB") != JOB_NAME or not get_settings().material_registration_enabled:
        parser.error("このジョブでは RAG検索への登録を実行できません。")
    record = run_registration(MaterialRegistrations(), CATALOG[args.library], args.owner.digest,
                              args.batch, retry=args.retry)
    if record["state"] != "completed":
        raise SystemExit("登録が停止しました。資料管理の受付で理由を確認してください。")


if __name__ == "__main__":
    main()
