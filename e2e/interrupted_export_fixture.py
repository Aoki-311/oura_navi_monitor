"""Serve an issued Monitor download over a deliberately slow loopback object store."""
import argparse
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re

import uvicorn
from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore

from app.dependencies import get_export_job_repository
from app.export_download import CSV_PRIVACY_VERSION, download_filename
from app.main import app
from app.repositories.export_jobs import ExportJobRepository
from app.settings import Settings, get_settings
from e2e.export_storage_fixture import local_export_files
from e2e.local_iap import install_local_iap


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary-file", type=Path, required=True)
    parser.add_argument("--job-info", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    if os.environ.get("K_SERVICE") or not re.fullmatch(r"127\.0\.0\.1:[1-9]\d*", os.environ.get("FIRESTORE_EMULATOR_HOST", "")):
        parser.error("loopback emulator required")
    raw = args.summary_file.read_bytes()
    rows = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    columns = next(rows)
    if len(raw) <= 1048576 or "期間内質問数" not in columns or {"roster_id", "社員名", "メール"}.intersection(columns):
        parser.error("use a real downloaded anonymized summary greater than 1 MiB")
    count = sum(1 for _ in rows)
    project = f"demo-interrupted-csv-{os.getpid()}"
    settings = Settings(_env_file=None, monitor_allow_unverified_local=True, monitor_admin_allowlist="admin@example.invalid")
    client = firestore.Client(project=project, credentials=AnonymousCredentials())
    repo = ExportJobRepository(settings, client=client, files=local_export_files(download_chunk_delay=0.12))
    now = datetime.now(timezone.utc)
    job = repo.put_idempotent({
        "job_id": "export_" + "c" * 40, "kind": "overview_users", "filename": "monitor_summary.csv",
        "status": "ready", "csv_privacy_version": CSV_PRIVACY_VERSION,
        "content": raw.decode("utf8"), "row_count": count, "created_by": "admin@example.invalid",
        "created_at": now, "expires_at": now + timedelta(hours=1),
    }, retry_id="export_" + "d" * 40)
    install_local_iap(app, settings)
    app.dependency_overrides[get_export_job_repository] = lambda: repo
    app.dependency_overrides[get_settings] = lambda: settings
    args.job_info.write_text(json.dumps({"jobId":job["job_id"], "bytes":len(raw), "sha256":hashlib.sha256(raw).hexdigest(),
                                        "filename":download_filename(job), "rows":count}) + "\n")
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main()
