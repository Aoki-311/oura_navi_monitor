"""Serve owner-checked CSV snapshots, including files issued before the privacy change."""
import csv
import io
import re
from contextlib import ExitStack
from datetime import datetime, timedelta
from tempfile import SpooledTemporaryFile
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests
from fastapi import HTTPException, Response
from google.auth.exceptions import GoogleAuthError
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse

from app.repositories.export_files import ExportStorageUnavailable
from app.repositories.export_jobs import ExportJobRepository

CSV_PRIVACY_VERSION = "employee-fields-excluded-v1"
_CHUNK = 128 * 1024
_LEGACY_SUMMARY = (
    "roster_id", "社員名", "メール", "役割", "部門", "エリア", "勤務地", "分析ラベル",
    "最終利用", "期間内利用日数", "期間内質問数", "回答成功率", "measurement_state",
    "計測状態", "measurement_reason", "計測理由", "計測済み件数", "対象件数",
    "活性度", "データ反映時点", "公開Run", "対象ポリシー", "分析開始時刻", "分析終了時刻",
    "分析タイムゾーン", "対象MR",
)
_V3_EXTRA = (
    "雇用区分", "入社年度", "回答試行数", "質問との対応未確認", "P95応答時間（ミリ秒）", "応答時間の計測件数",
    *(f"{section}・{label}" for section in ("初回質問", "回答試行")
      for label in ("社内モード", "社外モード", "旧・標準", "モード判定不可")),
    "更新状態", "途中集計日",
)
_LEGACY_DETAIL = (
    "セクション", "項目", "値", "measurement_state", "計測状態",
    "measurement_reason", "計測理由", "計測済み件数", "対象件数", "補足",
)
_PRIVATE_COLUMNS = {"roster_id", "社員名", "メール", "利用者番号", "分析ラベル"}
_PROFILE_ATTRIBUTES = {"役割", "部門", "エリア", "勤務地", "MR経験", "雇用区分", "入社年度"}
_DETAIL_SECTIONS = {
    "プロフィール", "集計情報", "個人サマリー", "比較", "利用推移", "製品ニーズ", "質問種類",
    "質問テーマ", "利用モード", "回答試行モード", "デバイス", "除外事項",
}


def download_filename(job: dict) -> str:
    kind = job.get("kind")
    prefixes = {"overview_users": "monitor_summary", "user_detail": "monitor_user", "user_logs": "monitor_user_logs"}
    if kind not in prefixes:
        raise HTTPException(409, "このCSVの形式を確認できません。画面から再作成してください。")
    prefix = prefixes[kind]
    if job.get("csv_privacy_version") == CSV_PRIVACY_VERSION:
        # A stored filename is not a public field by default. Only expose the new date format.
        cohort = r"_(?:all|hcs|dm|block)" if kind == "overview_users" else ""
        dates = r"_[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{4}-[0-9]{2}-[0-9]{2}"
        if re.fullmatch(prefix + cohort + dates + r"(?:_0rows_asof-(?:unknown|[0-9]{8}T[0-9]{6}))?_JST\.csv", str(job.get("filename") or "")):
            return job["filename"]
    if kind == "user_logs":
        raise HTTPException(409, "保存済みログCSVを確認できません。画面から再作成してください。")
    # Old personal filenames contain the employee number. Rebuild their reporting
    # dates from the frozen window, even if the original analytics data has moved.
    meta = job.get("snapshot_metadata")
    if isinstance(meta, dict):
        try:
            def local(key):
                value = datetime.fromisoformat(str(meta[key]).replace("Z", "+00:00"))
                if value.tzinfo is None:
                    raise ValueError("timezone missing")
                return value.astimezone(ZoneInfo("Asia/Tokyo"))
            start, end = local("window_start"), local("window_end")
            if end <= start:
                raise ValueError("invalid window")
            if kind == "overview_users" and meta.get("cohort") in {"all", "hcs", "dm", "block"}:
                prefix += "_" + meta["cohort"]
            last = (end - timedelta(microseconds=1)).date()
            suffix = ""
            if job.get("row_count") == 0:
                cutoff = local("data_through").strftime("%Y%m%dT%H%M%S") if meta.get("data_through") else "unknown"
                suffix = "_0rows_asof-" + cutoff
            return f"{prefix}_{start.date()}_{last}{suffix}_JST.csv"
        except (KeyError, ValueError, TypeError, OverflowError):
            pass
    return prefix + ".csv"


def _project_legacy(source, output, job):
    """Recognize the two shipped schemas and project stored values without re-running SQL."""
    reader = csv.reader(source, strict=True)
    headers = tuple(next(reader, ()))
    writer = csv.writer(output)
    summary = job["kind"] == "overview_users"
    if summary:
        allowed = (_LEGACY_SUMMARY, _LEGACY_SUMMARY + _V3_EXTRA,
                   _LEGACY_SUMMARY + _V3_EXTRA + ("公開名簿の隔離件数（適格者のみ集計）",))
        if headers not in allowed:
            raise ValueError("unrecognized overview snapshot")
        columns = [i for i, key in enumerate(headers) if key not in _PRIVATE_COLUMNS]
    elif headers == _LEGACY_DETAIL:
        columns = list(range(len(headers)))
    else:
        raise ValueError("unrecognized personal snapshot")
    writer.writerow([headers[i] for i in columns])
    count = 0
    exported = 0
    for row in reader:
        if len(row) != len(headers):
            raise ValueError("incomplete CSV record")
        count += 1
        if not summary:
            section, field = row[:2]
            if section not in _DETAIL_SECTIONS:
                raise ValueError("unrecognized detail section")
            if section == "プロフィール":
                if field in _PRIVATE_COLUMNS:
                    continue
                if field not in _PROFILE_ATTRIBUTES:
                    raise ValueError("unrecognized profile field")
        writer.writerow([row[i] for i in columns])
        exported += 1
    if job.get("row_count") != count:
        raise ValueError("snapshot record count mismatch")
    return exported


def _open_file(job, repository):
    reference = job.get("file")
    job_id = str(job.get("job_id") or "")
    if (not isinstance(reference, dict) or not re.fullmatch(r"export_[0-9a-f]{40}", job_id)
            or not str(reference.get("name", "")).startswith(f"exports/v1/{job_id}/")):
        raise HTTPException(409, "保存済みCSVの参照を確認できません。画面から再作成してください。")
    try:
        return repository.files.open(reference)
    except (KeyError, requests.RequestException, GoogleAuthError, ExportStorageUnavailable) as exc:
        raise HTTPException(503, "保存済みCSVを取得できません。時間をおいて再実行してください。") from exc


def _legacy_file(job, repository):
    # Finish validating the entire snapshot before sending a successful HTTP response.
    result = SpooledTemporaryFile(max_size=1024 * 1024, mode="w+b")
    try:
        with ExitStack() as stack:
            if "content" in job:
                source = io.StringIO(job["content"].removeprefix("\ufeff"), newline="")
            else:
                response = _open_file(job, repository)
                stack.callback(response.close)
                raw = stack.enter_context(SpooledTemporaryFile(max_size=1024 * 1024, mode="w+b"))
                for chunk in response.iter_content(chunk_size=_CHUNK):
                    raw.write(chunk)
                raw.seek(0)
                source = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
            stack.callback(source.close)
            text = io.TextIOWrapper(result, encoding="utf-8-sig", newline="")
            try:
                count = _project_legacy(source, text, job)
            finally:
                text.detach()
            result.seek(0)
        return result, count
    except (ValueError, AttributeError, TypeError, csv.Error) as exc:
        result.close()
        raise HTTPException(409, "保存済みCSVの形式を確認できません。画面から再作成してください。") from exc
    except requests.RequestException as exc:
        result.close()
        raise HTTPException(503, "保存済みCSVを取得できません。時間をおいて再実行してください。") from exc
    except BaseException:
        result.close()
        raise


def download_row_count(job, repository):
    if job.get("csv_privacy_version") == CSV_PRIVACY_VERSION or job.get("kind") != "user_detail":
        return int(job["row_count"])
    output, count = _legacy_file(job, repository)
    output.close()
    return count


def download_response(job: dict, repository: ExportJobRepository) -> Response:
    filename = download_filename(job)
    headers = {
        "Content-Disposition": f"attachment; filename={filename}; filename*=UTF-8''{quote(filename)}",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if job.get("csv_privacy_version") != CSV_PRIVACY_VERSION:
        source, _ = _legacy_file(job, repository)
        chunks = iter(lambda: source.read(_CHUNK), b"")
    elif "content" in job:
        return Response(content=job["content"], media_type="text/csv; charset=utf-8", headers=headers)
    else:
        source = _open_file(job, repository)
        chunks = source.iter_content(chunk_size=_CHUNK)

    def body():
        try:
            yield from chunks
        finally:
            source.close()

    return StreamingResponse(body(), media_type="text/csv; charset=utf-8", headers=headers,
                             background=BackgroundTask(source.close))
