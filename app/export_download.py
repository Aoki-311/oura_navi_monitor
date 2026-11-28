"""Stream an authorized export from either production storage format."""
from urllib.parse import quote

import requests
from fastapi import HTTPException, Response
from google.auth.exceptions import GoogleAuthError
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse

from app.repositories.export_files import ExportStorageUnavailable
from app.repositories.export_jobs import ExportJobRepository


def download_response(job: dict, repository: ExportJobRepository) -> Response:
    headers = {
        "Content-Disposition": (
            "attachment; filename=monitor_export.csv; "
            f"filename*=UTF-8''{quote(str(job['filename']))}"
        ),
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if "content" in job:  # Files created by the preceding release remain downloadable until expiry.
        return Response(content=job["content"], media_type="text/csv; charset=utf-8", headers=headers)
    try:
        source = repository.files.open(job["file"])
    except (requests.RequestException, GoogleAuthError, ExportStorageUnavailable) as exc:
        raise HTTPException(503, "保存済みCSVを取得できません。時間をおいて再実行してください。") from exc
    def chunks():
        try:
            yield from source.iter_content(chunk_size=128 * 1024)
        finally:
            source.close()
    return StreamingResponse(chunks(), media_type="text/csv; charset=utf-8", headers=headers,
                             background=BackgroundTask(source.close))
