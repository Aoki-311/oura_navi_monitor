import csv
import io

import pytest
from fastapi import HTTPException

from app import export_download as download


JOB_ID = "export_" + "d"*40
FILE = {"name": f"exports/v1/{JOB_ID}/{'e'*32}.csv"}


class Files:
    def __init__(self, content):
        self.content = content
        self.closed = False

    def open(self, _):
        return self

    def iter_content(self, chunk_size):
        raw = self.content.encode()
        yield from (raw[i:i + chunk_size] for i in range(0, len(raw), chunk_size))

    def close(self):
        self.closed = True


def snapshot(headers, *rows):
    out = io.StringIO(newline="")
    out.write("\ufeff")
    w = csv.writer(out)
    w.writerow(headers)
    w.writerows(rows)
    return out.getvalue()


@pytest.mark.parametrize("extra", [(), download._V3_EXTRA, download._V3_EXTRA + ("公開名簿の隔離件数（適格者のみ集計）",)])
@pytest.mark.parametrize("inline", [True, False])
def test_legacy_overview_drops_identity_and_keeps_frozen_metrics(extra, inline):
    header = download._LEGACY_SUMMARY + extra
    row = dict.fromkeys(header, "")
    row.update(roster_id="old-hash", 社員名="試験甲", メール="test@example.invalid", 分析ラベル="試験甲", 期間内質問数="13", 勤務地="東,西\nセンター")
    raw = snapshot(header, [row[k] for k in header])
    files = Files(raw)
    job = {"job_id": JOB_ID, "kind": "overview_users", "filename": "試験甲.csv", "row_count": 1}
    job.update({"content": raw} if inline else {"file": FILE})
    repo = type("Repo", (), {"files": files})()
    assert download.download_filename(job) == "monitor_summary.csv"
    stream, count = download._legacy_file(job, repo)
    with stream:
        text = stream.read().decode("utf-8-sig")
    assert count == 1
    assert all(value not in text for value in ["old-hash", "試験甲", "test@example.invalid", "分析ラベル"])
    record = next(csv.DictReader(io.StringIO(text)))
    assert record["期間内質問数"] == "13"
    assert record["勤務地"] == "東,西\nセンター"
    assert files.closed == (not inline)


@pytest.mark.parametrize("problem", ["unknown-column", "short-row", "bad-csv", "bad-count", "unknown-profile", "unknown-section"])
def test_legacy_rejects_unrecognized_or_incomplete_files_before_first_downloaded_byte(problem):
    header = list(download._LEGACY_DETAIL)
    row = ["個人サマリー", "質問数", "18", *[""] * 7]
    if problem == "unknown-column":
        header[0] = "社員名"
    if problem == "short-row":
        row.pop()
    if problem == "unknown-profile":
        row[:2] = ["プロフィール", "未確認欄"]
    if problem == "unknown-section":
        row[0] = "管理者"
    raw = snapshot(header, row)
    if problem == "bad-csv":
        raw += '"'
    job = {"job_id": JOB_ID, "kind": "user_detail", "row_count": 2 if problem == "bad-count" else 1, "file": FILE}
    files = Files(raw)
    with pytest.raises(HTTPException) as exc:
        download.download_response(job, type("Repo", (), {"files": files})())
    assert exc.value.status_code == 409 and files.closed


@pytest.mark.parametrize("stored, expected", [
    ("monitor_user_roster_11111111111111111111_all_20261128T000000Z.csv", "monitor_user.csv"),
    ("employee@example.invalid.csv", "monitor_user.csv"),
    ("monitor_user_2026-11-21_2026-11-28_JST.csv", "monitor_user_2026-11-21_2026-11-28_JST.csv"),
])
def test_public_filename_only_accepts_the_nonidentifying_format(stored, expected):
    assert download.download_filename({"kind": "user_detail", "filename": stored,
                                       "csv_privacy_version": download.CSV_PRIVACY_VERSION}) == expected


def test_swapped_private_object_reference_cannot_serve_another_export():
    job = {"job_id": "export_" + "a" * 40, "file": FILE, "kind": "user_detail",
           "csv_privacy_version": download.CSV_PRIVACY_VERSION}
    with pytest.raises(HTTPException) as exc:
        download.download_response(job, None)
    assert exc.value.status_code == 409



@pytest.mark.parametrize("lookup, stored", [
    ("employee@example.invalid", "employee@example.invalid"), (JOB_ID, "roster_11111111111111111111"),
    (JOB_ID, "export_" + "b" * 40),
])
def test_job_metadata_refuses_invalid_or_swapped_document_key(lookup, stored):
    from app.routers.export import _job_response
    with pytest.raises(HTTPException) as exc:
        _job_response({"job_id": stored}, None, lookup)
    assert exc.value.status_code == 409 and stored not in str(exc.value.detail)
