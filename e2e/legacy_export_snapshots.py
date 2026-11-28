"""Seed two pre-privacy CSV jobs and their original private bytes in a disposable emulator."""
import csv
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import StringIO

# Published v2 column order captured from 6aa7864. Keep the fixture independent
# of the reader under test: changing the reader must not silently update the file.
_LEGACY_SUMMARY = (
    "roster_id", "社員名", "メール", "役割", "部門", "エリア", "勤務地", "分析ラベル",
    "最終利用", "期間内利用日数", "期間内質問数", "回答成功率", "measurement_state",
    "計測状態", "measurement_reason", "計測理由", "計測済み件数", "対象件数",
    "活性度", "データ反映時点", "公開Run", "対象ポリシー", "分析開始時刻", "分析終了時刻",
    "分析タイムゾーン", "対象MR",
)
_LEGACY_DETAIL = (
    "セクション", "項目", "値", "measurement_state", "計測状態",
    "measurement_reason", "計測理由", "計測済み件数", "対象件数", "補足",
)


def seed_legacy_exports(client, collection, files):
    if not client.project.startswith("demo-monitor-fixture-"):
        raise ValueError("local rehearsal project required")
    identity = "roster_ffffffffffffffffaaaa"
    name = "旧版テスト社員"
    email = "legacy-employee@example.invalid"
    now = datetime.now(timezone.utc)
    detail = [
        ["プロフィール", "社員名", name, *[""] * 7], ["プロフィール", "メール", email, *[""] * 7],
        ["プロフィール", "分析ラベル", name, *[""] * 7],
        ["個人サマリー", "質問数", "37", *[""] * 7],
    ]
    summary = dict(zip(_LEGACY_SUMMARY, [""] * len(_LEGACY_SUMMARY)))
    summary.update(roster_id=identity, 社員名=name, メール=email, 分析ラベル=name, 期間内質問数="37")
    fixtures = (
        ("legacy-inline", "user_detail", _LEGACY_DETAIL, detail),
        ("legacy-object", "overview_users", _LEGACY_SUMMARY, [[summary[k] for k in _LEGACY_SUMMARY]]),
    )
    manifest = []
    for i, (label, kind, header, rows) in enumerate(fixtures):
        stream = StringIO(newline="")
        stream.write("\ufeff")
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(rows)
        content = stream.getvalue()
        data = content.encode("utf-8")
        job_id = "export_" + str(8 + i) * 40
        job = {
            "job_id": job_id, "kind": kind, "status": "ready",
            "snapshot_metadata": {
                "published_run_id": "archived-run", "scope_policy_version": "summary_department_v2",
                "window_start": "2026-07-31T15:00:00Z", "window_end": "2026-08-01T15:00:00Z",
                "window_timezone": "Asia/Tokyo", "cohort": "all",
            },
            "filename": f"monitor_user_{identity}_all_20260801T000000Z.csv" if i == 0 else "monitor_summary_all_all_20260801T000000Z.csv",
            "row_count": len(rows), "created_by": "admin@example.invalid",
            "created_at": now, "expires_at": now + timedelta(hours=1),
        }
        if i == 0:
            job["content"] = content
        else:
            job["file"] = files.write(job_id, data)
        client.collection(collection).document(job_id).set(job)
        manifest.append({"label": label, "jobId": job_id, "rows": 1, "sourceSha256": sha256(data).hexdigest()})
    return manifest
