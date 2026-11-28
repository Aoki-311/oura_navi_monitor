"""Apply the first-upgrade download backport to an exact 6aa7864 image filesystem."""
import argparse
import hashlib
from pathlib import Path


LEGACY_ROUTER = "8786b600f57146c6025f1ca3eba58e09a169cfd514d7b68f7395e9f57cfc060b"


def adapt(root: Path) -> None:
    route = root / "app" / "routers" / "export.py"
    raw = route.read_bytes()
    if hashlib.sha256(raw).hexdigest() != LEGACY_ROUTER:
        raise ValueError("expected the unmodified 6aa7864 CSV router")
    source = raw.decode("utf-8")
    start = source.index("    return Response(", source.index("def download_export_job("))
    end = source.index("\n\n@router.delete", start)
    # Keep the original route's IAP dependency, owner and expiry checks.
    source = source[:start] + "    return download_response(job, repository)\n" + source[end:]
    # Retain the v2 queries/snapshot checks. Remove identity fields before any new
    # snapshot is persisted, including when a rolled back admin creates an export.
    replacements = {
        "from app.csv_safety import": (
            "from app.export_download import CSV_PRIVACY_VERSION, download_filename, download_response, download_row_count\n"
            "from app.csv_safety import"
        ),
        '    job_id = str(job["job_id"])':
            '    if job.get("job_id") != job_id or not re.fullmatch(r"export_[0-9a-f]{40}", job_id):\n'
            '        raise HTTPException(409, "保存済みCSVの参照を確認できません。画面から再作成してください。")',
        '    job = repository.get(job_id)\n    owner = admin.email':
            '    if not re.fullmatch(r"export_[0-9a-f]{40}", job_id):\n'
            '        raise HTTPException(404, "export job not found")\n    job = repository.get(job_id)\n    owner = admin.email',
        'if job is None or str(job.get("created_by") or "").strip().lower() != owner:':
            'if job is None or job.get("job_id") != job_id or str(job.get("created_by") or "").strip().lower() != owner:',
        "item.rosterId, item.name, item.email, item.role, item.department,": "item.role, item.department,",
        'item.area, item.workplace, "; ".join(label.name for label in item.labels),': "item.area, item.workplace,",
        '"roster_id", "社員名", "メール", "役割", "部門", "エリア", "勤務地", "分析ラベル",':
            '"役割", "部門", "エリア", "勤務地",',
        '("社員名", profile.name), ("メール", profile.email), ("役割", profile.role),': '("役割", profile.role),',
        '("MR経験", profile.mrExperience), ("分析ラベル", "; ".join(label.name for label in profile.labels)),':
            '("MR経験", profile.mrExperience),',
        'f"monitor_user_{request.rosterId}_{request.preset': 'f"monitor_user_{request.preset',
        "def _job_response(job: dict[str, object])": "def _job_response(job: dict[str, object], repository, job_id)",
        '"rowCount": int(job["row_count"]),': '"rowCount": download_row_count(job, repository),',
        "return _job_response(existing)": "return _job_response(existing, repository, job_id)",
        '"filename": str(job["filename"]),': '"filename": download_filename(job),',
        '"kind": request.kind,': '"kind": request.kind,\n            "csv_privacy_version": CSV_PRIVACY_VERSION,',
        '    _owned_job(job_id, admin=admin, repository=repository)\n    repository.delete(job_id)':
            '    job = _owned_job(job_id, admin=admin, repository=repository)\n    repository.delete(job_id, expected=job)',
    }
    for old, new in replacements.items():
        if source.count(old) != 1:
            raise ValueError("CSV privacy backport no longer matches the pinned v2 router")
        source = source.replace(old, new)
    if source.count("return _job_response(job)") != 2:
        raise ValueError("expected both v2 metadata routes")
    source = source.replace("return _job_response(job)", "return _job_response(job, repository, job_id)")
    route.write_text(source, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    adapt(parser.parse_args().root)
