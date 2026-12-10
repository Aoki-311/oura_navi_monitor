"""Bulk Excel/CSV user import: template generation, dry-run validation preview, and confirmed apply."""
from __future__ import annotations

import csv
from io import BytesIO, StringIO
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from pydantic import ValidationError

from app.contracts.admin import ManagementRole, UserCreate, UserPatch, normalize_email
from app.domain.analysis_scopes import Department, SCOPE_POLICY_VERSION, field_department
from app.domain.management_errors import ManagementError, revision_text
from app.domain.roster_values import (
    BRANCH_AREAS,
    HEADQUARTERS_AREAS,
    HEADQUARTERS_WORKPLACE,
    UNASSIGNED_LOCATION,
    branch_key,
    display_workplace,
)
from app.services.user_management import (
    RETIRED_DEPARTMENTS,
    UserManagementService,
    area_key_for,
    canonical_area,
    department_for_assignment,
    normalize_roster_text,
)

MAX_IMPORT_BYTES = 5 * 1024 * 1024
MAX_IMPORT_ROWS = 1000

TEMPLATE_HEADERS = (
    "エリア",
    "勤務地",
    "社員名",
    "社員メールアドレス",
    "役割",
    "テルモMR経歴",
    "備考",
    "チーム名",
    "入社年度",
)

HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "area": ("エリア",),
    "workplace": ("勤務地",),
    "name": ("社員名", "氏名"),
    "email": ("社員メールアドレス", "メールアドレス"),
    "role": ("役割",),
    "mr_experience": ("テルモMR経歴", "MR経歴"),
    "department": ("備考", "部門", "部門（備考）"),
    "team": ("チーム名", "HCSチーム", "チーム"),
    "hire_year": ("入社年度",),
}

REMARK_TO_DEPARTMENT: dict[str, Department] = {
    "MR": Department.DM_FIELD,
    "MR(DM)": Department.DM_FIELD,
    "MR(HCS)": Department.HCS_FIELD,
    "MR(ブロック)": Department.BLOCK_FIELD,
    "本社(HCS)": Department.HCS_HQ,
    "本社(DM)": Department.DM_HQ,
    "本社(ヘルスケア)": Department.HEALTHCARE_HQ,
    "本社(MisW)": Department.MISW_HQ,
    "本社(セールスマーケ)": Department.SALES_MARKETING_HQ,
    "システム管理者": Department.ADMIN,
    "管理者": Department.ADMIN,
}

FIELD_LABELS: dict[str, str] = {
    "name": "社員名",
    "area": "エリア",
    "workplace": "勤務地",
    "role": "役割",
    "department": "部門",
    "mr_experience": "MR経歴",
    "team": "チーム名",
    "hire_year": "入社年度",
}

TEMPLATE_SAMPLE_IDENTITIES: frozenset[tuple[str, str]] = frozenset({
    ("yamada.taro@tc.terumo.co.jp", "山田太郎"),
    ("suzuki.hanako@tc.terumo.co.jp", "鈴木花子"),
})


def _is_template_sample_row(email: str, name: str) -> bool:
    compact_name = "".join(normalize_roster_text(str(name or "")).split())
    return (email, compact_name) in TEMPLATE_SAMPLE_IDENTITIES


def _canonical_remark(value: Any) -> str:
    return normalize_roster_text(str(value or "")).replace("（", "(").replace("）", ")")


def _parse_department(raw: Any, current: dict[str, Any] | None = None) -> Department:
    text = normalize_roster_text(str(raw or ""))
    if not text:
        raise ValueError("備考（部門）を入力してください。")
    remark = _canonical_remark(text)
    dept = REMARK_TO_DEPARTMENT.get(remark)
    if dept is None:
        try:
            dept = Department(text)
        except ValueError as exc:
            raise ValueError(f"部門「{text}」は指定できません。テンプレートの入力ガイドを確認してください。") from exc
    return department_for_assignment(dept, current)


def _parse_hire_year(raw: Any) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError("入社年度は4桁の西暦（例：2021）で入力してください。")
    if isinstance(raw, int):
        year = raw
    elif isinstance(raw, float) and raw.is_integer():
        year = int(raw)
    else:
        text = normalize_roster_text(str(raw))
        if not text or text in {"-", "ー"}:
            return None
        if not text.isdecimal():
            raise ValueError("入社年度は4桁の西暦（例：2021）で入力してください。")
        year = int(text)
    if year < 1000 or year > 9999:
        raise ValueError("入社年度は4桁の西暦（例：2021）で入力してください。")
    return year


def build_import_template_xlsx() -> bytes:
    """Generate a formatted Excel (.xlsx) template compatible with Terumo HR rosters."""
    wb = Workbook()
    ws = wb.active
    ws.title = "ユーザー一括登録"
    ws.freeze_panes = "A2"

    header_fill = PatternFill(start_color="162A45", end_color="162A45", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True, size=11)
    sample_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")

    ws.append(list(TEMPLATE_HEADERS))
    for col_idx in range(1, len(TEMPLATE_HEADERS) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(vertical="center")

    samples = [
        ["関東", "東京支店", "山田 太郎", "yamada.taro@tc.terumo.co.jp", "社員MR", "5年", "MR(DM)", "DM1チーム", 2021],
        ["本社", "虎ノ門", "鈴木 花子", "suzuki.hanako@tc.terumo.co.jp", "本部メンバー", "-", "本社(HCS)", "", 2019],
    ]
    for row_idx, sample in enumerate(samples, start=2):
        ws.append(sample)
        for col_idx in range(1, len(TEMPLATE_HEADERS) + 1):
            ws.cell(row=row_idx, column=col_idx).fill = sample_fill

    widths = [12, 16, 18, 32, 16, 16, 18, 16, 12]
    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[ws.cell(row=1, column=idx).column_letter].width = width

    guide = wb.create_sheet(title="入力ガイド")
    guide.append(["項目", "必須", "入力ルール・指定できる値"])
    for col_idx in range(1, 4):
        cell = guide.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font

    active_depts = [d.value for d in Department if d not in RETIRED_DEPARTMENTS]
    guide_rows = [
        ["社員名", "必須", "社員の氏名を入力してください。"],
        ["社員メールアドレス", "必須", "Terumoメールアドレス（例：1234567@tc.terumo.co.jp）。既存メールは標準でスキップされます。"],
        ["役割", "必須", "／".join(role.value for role in ManagementRole)],
        ["備考（部門）", "必須", "／".join(active_depts) + "（半角カッコ表記 MR(DM) 等も自動認識）"],
        ["エリア・勤務地", "必須", "現場MRは下記の対象支店名を入力（エリアは支店に合わせて自動補完）。本部メンバーは「エリア：本社」「勤務地：虎ノ門」。未定の場合は両方空欄または「未設定」。"],
        ["テルモMR経歴", "任意", "現場MRのみ入力（例：5年）。本部メンバーは自動で「-」になります。"],
        ["チーム名", "任意", "現場MRのみ入力（任意）。本部メンバーは空欄になります。"],
        ["入社年度", "任意", "4桁の西暦（例：2021）。空欄可。"],
        ["サンプル行について", "注意", "「ユーザー一括登録」シートの2〜3行目は記入例です。そのまま残してアップロードした場合でも自動でスキップされます。"],
    ]
    for row in guide_rows:
        guide.append(row)

    guide.append([])
    guide.append(["勤務地（支店名）", "対象エリア", "備考"])
    for col_idx in range(1, 4):
        cell = guide.cell(row=guide.max_row, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
    for branch, area in sorted(BRANCH_AREAS.items(), key=lambda pair: (pair[1], pair[0])):
        guide.append([branch, area, "現場MR対象支店"])
    guide.append([HEADQUARTERS_WORKPLACE, "本社", "本部メンバー向け"])
    guide.append([UNASSIGNED_LOCATION, UNASSIGNED_LOCATION, "未設定（エリア・勤務地ともに未設定）"])

    guide.column_dimensions["A"].width = 22
    guide.column_dimensions["B"].width = 14
    guide.column_dimensions["C"].width = 78

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _map_header_indexes(headers: list[str]) -> dict[str, int]:
    cleaned = [normalize_roster_text(h).strip() for h in headers]
    mapping: dict[str, int] = {}
    for canonical, aliases in HEADER_ALIASES.items():
        for idx, text in enumerate(cleaned):
            if text in aliases:
                mapping[canonical] = idx
                break
    return mapping


def _has_required_columns(mapping: dict[str, int]) -> bool:
    return all(key in mapping for key in ("name", "email", "role", "department"))


def parse_import_rows(filename: str, data: bytes) -> list[tuple[int, dict[str, Any]]]:
    """Parse an uploaded .xlsx or .csv file into (row_number, raw_field_dict) tuples."""
    if not data:
        raise ValueError("ファイルが空です。")
    if len(data) > MAX_IMPORT_BYTES:
        raise ValueError("ファイルサイズは 5 MB 以下にしてください。")
    lower = str(filename or "").strip().lower()
    if lower.endswith(".xlsx"):
        try:
            wb = load_workbook(BytesIO(data), read_only=True, data_only=True)
        except Exception as exc:
            raise ValueError("Excel（.xlsx）ファイルを読み込めませんでした。ファイル形式を確認してください。") from exc
        try:
            selected_sheet = None
            selected_map: dict[str, int] = {}
            for sheet in wb:
                first_row = next(sheet.iter_rows(max_row=1, values_only=True), ())
                header_texts = [str(v or "").strip() for v in first_row]
                col_map = _map_header_indexes(header_texts)
                if _has_required_columns(col_map):
                    selected_sheet = sheet
                    selected_map = col_map
                    break
            if selected_sheet is None:
                raise ValueError("必須列（社員名・社員メールアドレス・役割・備考）を含むシートが見つかりませんでした。テンプレートを使用してください。")
            rows: list[tuple[int, dict[str, Any]]] = []
            for row_num, values in enumerate(selected_sheet.iter_rows(min_row=2, values_only=True), start=2):
                if not any(v not in (None, "") for v in values):
                    continue
                if len(rows) >= MAX_IMPORT_ROWS:
                    raise ValueError(f"一度にインポートできるのは最大 {MAX_IMPORT_ROWS} 件までです。ファイルを分割してください。")
                item = {
                    field: (values[idx] if idx < len(values) else None)
                    for field, idx in selected_map.items()
                }
                rows.append((row_num, item))
        finally:
            wb.close()
    elif lower.endswith(".csv"):
        decoded = None
        for encoding in ("utf-8-sig", "cp932", "utf-8"):
            try:
                decoded = data.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        if decoded is None:
            raise ValueError("CSV の文字コードを判定できませんでした。UTF-8 または Shift-JIS（Excel CSV）で保存してください。")
        reader = csv.reader(StringIO(decoded))
        header = next(reader, None)
        if not header:
            raise ValueError("CSV ファイルにヘッダー行がありません。")
        col_map = _map_header_indexes(header)
        if not _has_required_columns(col_map):
            raise ValueError("必須列（社員名・社員メールアドレス・役割・備考）が見つかりませんでした。テンプレートを使用してください。")
        rows = []
        for row_num, values in enumerate(reader, start=2):
            if not any(str(v or "").strip() for v in values):
                continue
            if len(rows) >= MAX_IMPORT_ROWS:
                raise ValueError(f"一度にインポートできるのは最大 {MAX_IMPORT_ROWS} 件までです。ファイルを分割してください。")
            item = {
                field: (values[idx] if idx < len(values) else "")
                for field, idx in col_map.items()
            }
            rows.append((row_num, item))
    else:
        raise ValueError("Excel（.xlsx）または CSV（.csv）ファイルを選択してください。")

    if not rows:
        raise ValueError("登録対象のデータ行が見つかりませんでした。")
    return rows


def _normalize_row(raw: dict[str, Any], current: dict[str, Any] | None = None) -> dict[str, Any]:
    name = normalize_roster_text(str(raw.get("name") or ""))
    if not name:
        raise ValueError("社員名を入力してください。")
    raw_email = str(raw.get("email") or "").strip()
    if not raw_email:
        raise ValueError("社員メールアドレスを入力してください。")
    try:
        email = normalize_email(raw_email)
    except ValueError as exc:
        raise ValueError(f"メールアドレスの形式が正しくありません：{raw_email}") from exc

    role_text = normalize_roster_text(str(raw.get("role") or ""))
    try:
        role = ManagementRole(role_text)
    except ValueError as exc:
        allowed = "／".join(r.value for r in ManagementRole)
        raise ValueError(f"役割「{role_text or '未入力'}」は指定できません（{allowed} から選択）。") from exc

    department = _parse_department(raw.get("department"), current=current)
    raw_area = normalize_roster_text(str(raw.get("area") or ""))
    raw_workplace = normalize_roster_text(str(raw.get("workplace") or ""))
    key = branch_key(raw_workplace)

    if not raw_area and not raw_workplace:
        area = workplace = UNASSIGNED_LOCATION
    elif key == HEADQUARTERS_WORKPLACE and (not raw_area or raw_area in HEADQUARTERS_AREAS):
        area = "本社"
        workplace = HEADQUARTERS_WORKPLACE
    elif key in BRANCH_AREAS:
        area = BRANCH_AREAS[key]
        workplace = key
    else:
        area = raw_area
        workplace = display_workplace(raw_workplace) if raw_workplace else ""

    area = canonical_area(area) if area else UNASSIGNED_LOCATION
    area_key_for(area=area, workplace=workplace, department=department)

    hire_year = _parse_hire_year(raw.get("hire_year"))
    mr_exp = normalize_roster_text(str(raw.get("mr_experience") or "")) if field_department(department) else "-"
    if not mr_exp:
        mr_exp = "-"
    team = normalize_roster_text(str(raw.get("team") or "")) if field_department(department) else ""
    if team in {"-", "ー"}:
        team = ""

    # Final schema validation via UserCreate so apply is guaranteed to match contract.
    validated = UserCreate(
        name=name,
        email=email,
        area=area,
        workplace=workplace,
        role=role,
        department=department,
        mr_experience=mr_exp,
        hire_year=hire_year,
        team=team,
        expected_scope_policy_version=SCOPE_POLICY_VERSION,
    )
    return {
        "name": validated.name,
        "email": validated.email,
        "area": validated.area,
        "workplace": validated.workplace,
        "role": validated.role.value,
        "department": validated.department.value,
        "mr_experience": validated.mr_experience or "-",
        "team": validated.team,
        "hire_year": validated.hire_year,
    }


def _existing_by_email(service: UserManagementService) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    for row in service.list_users(include_inactive=True, include_deleted=True):
        if row.get("merged_into"):
            continue
        try:
            email = normalize_email(str(row.get("email") or ""))
        except ValueError:
            continue
        # Prefer active/non-deleted record if historical duplicates exist.
        prev = index.get(email)
        if prev is None or (prev.get("is_deleted") and not row.get("is_deleted")):
            index[email] = row
    return index


def _diff_fields(existing: dict[str, Any], incoming: dict[str, Any]) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    comparisons = (
        ("name", normalize_roster_text(str(existing.get("name") or "")), incoming["name"]),
        ("area", normalize_roster_text(str(existing.get("area") or "")), incoming["area"]),
        ("workplace", display_workplace(existing.get("workplace")), incoming["workplace"]),
        ("role", normalize_roster_text(str(existing.get("role") or "")), incoming["role"]),
        ("department", normalize_roster_text(str(existing.get("department") or "")), incoming["department"]),
        ("mr_experience", normalize_roster_text(str(existing.get("mr_experience") or "-")) or "-", incoming["mr_experience"]),
        ("team", normalize_roster_text(str(existing.get("team") or "")), incoming["team"]),
        ("hire_year", existing.get("hire_year"), incoming["hire_year"]),
    )
    for field, before, after in comparisons:
        if before != after:
            changes.append({
                "field": field,
                "label": FIELD_LABELS[field],
                "before": "" if before is None else str(before),
                "after": "" if after is None else str(after),
            })
    return changes


def preview_bulk_import(
    service: UserManagementService,
    *,
    filename: str,
    data: bytes,
    update_existing: bool = False,
) -> dict[str, Any]:
    """Dry-run parse and validate an uploaded Excel/CSV file without writing to Firestore."""
    parsed = parse_import_rows(filename, data)
    existing_map = _existing_by_email(service)
    seen_emails: dict[str, int] = {}
    rows_out: list[dict[str, Any]] = []
    counts = {"total": len(parsed), "create": 0, "update": 0, "skip": 0, "error": 0}

    for row_number, raw in parsed:
        raw_email_text = str(raw.get("email") or "").strip()
        existing = None
        try:
            if raw_email_text:
                existing = existing_map.get(normalize_email(raw_email_text))
        except ValueError:
            existing = None

        try:
            clean = _normalize_row(raw, current=existing)
        except (ValueError, ManagementError, ValidationError) as exc:
            msg = str(exc)
            if isinstance(exc, ValidationError):
                first = exc.errors()[0] if exc.errors() else {}
                msg = str(first.get("msg") or "入力内容を確認してください。")
            counts["error"] += 1
            rows_out.append({
                "rowNumber": row_number,
                "action": "error",
                "name": normalize_roster_text(str(raw.get("name") or "")),
                "email": raw_email_text,
                "area": normalize_roster_text(str(raw.get("area") or "")),
                "workplace": normalize_roster_text(str(raw.get("workplace") or "")),
                "role": normalize_roster_text(str(raw.get("role") or "")),
                "department": normalize_roster_text(str(raw.get("department") or "")),
                "mrExperience": normalize_roster_text(str(raw.get("mr_experience") or "-")),
                "team": normalize_roster_text(str(raw.get("team") or "")),
                "hireYear": None,
                "changes": [],
                "reason": "",
                "error": msg,
                "expectedUpdatedAt": "",
            })
            continue

        email = clean["email"]
        base_entry = {
            "rowNumber": row_number,
            "name": clean["name"],
            "email": email,
            "area": clean["area"],
            "workplace": clean["workplace"],
            "role": clean["role"],
            "department": clean["department"],
            "mrExperience": clean["mr_experience"],
            "team": clean["team"],
            "hireYear": clean["hire_year"],
            "changes": [],
            "reason": "",
            "error": "",
            "expectedUpdatedAt": "",
        }

        if _is_template_sample_row(email, clean["name"]):
            counts["skip"] += 1
            rows_out.append({
                **base_entry,
                "action": "skip",
                "reason": "テンプレート記入例のため自動スキップ",
            })
            continue

        if email in seen_emails:
            counts["error"] += 1
            rows_out.append({
                **base_entry,
                "action": "error",
                "error": f"ファイル内でメールアドレスが重複しています（{seen_emails[email]}行目と重複）。",
            })
            continue
        seen_emails[email] = row_number

        if existing is not None:
            if existing.get("is_deleted") is True:
                counts["error"] += 1
                rows_out.append({
                    **base_entry,
                    "action": "error",
                    "error": "削除済みのメールアドレスです。個別画面から状態を確認してください。",
                })
                continue
            if not update_existing:
                counts["skip"] += 1
                status_note = "有効" if existing.get("is_active") else "停用中"
                rows_out.append({
                    **base_entry,
                    "action": "skip",
                    "reason": f"登録済みのためスキップ（現在：{status_note}）",
                })
                continue
            changes = _diff_fields(existing, clean)
            if not changes:
                counts["skip"] += 1
                rows_out.append({
                    **base_entry,
                    "action": "skip",
                    "reason": "変更点がないためスキップ",
                })
                continue
            counts["update"] += 1
            rows_out.append({
                **base_entry,
                "action": "update",
                "changes": changes,
                "reason": "・".join(c["label"] for c in changes) + " を更新",
                "expectedUpdatedAt": revision_text(existing.get("updated_at")),
            })
            continue

        counts["create"] += 1
        rows_out.append({**base_entry, "action": "create", "reason": "新規追加＋IAP権限付与"})

    return {
        "filename": str(filename or ""),
        "scopePolicyVersion": SCOPE_POLICY_VERSION,
        "updateExisting": bool(update_existing),
        "counts": counts,
        "rows": rows_out,
    }


def apply_bulk_import(
    service: UserManagementService,
    *,
    actor: str,
    rows: list[dict[str, Any]],
    update_existing: bool,
    expected_scope_policy_version: str,
) -> dict[str, Any]:
    """Commit validated bulk import rows via UserManagementService (with automatic IAP sync)."""
    if str(expected_scope_policy_version or "").strip() != SCOPE_POLICY_VERSION:
        raise ManagementError(
            "scope_policy_conflict",
            "集計対象ポリシーが更新されました。ファイルを再プレビューしてから実行してください。",
        )
    existing_map = _existing_by_email(service)
    created = 0
    updated = 0
    skipped = 0
    iap_queued = 0
    failed: list[dict[str, Any]] = []

    for row in rows:
        row_num = int(row.get("rowNumber") or 0)
        action = str(row.get("action") or "")
        raw_email = str(row.get("email") or "").strip()
        name = str(row.get("name") or "").strip()
        if action not in {"create", "update"}:
            skipped += 1
            continue
        if action == "update" and not update_existing:
            skipped += 1
            continue
        try:
            email = normalize_email(raw_email)
            if _is_template_sample_row(email, name):
                skipped += 1
                continue
            existing = existing_map.get(email)
            if action == "create":
                if existing is not None:
                    skipped += 1
                    continue
                payload = UserCreate(
                    name=name,
                    email=email,
                    area=str(row["area"]),
                    workplace=str(row["workplace"]),
                    role=ManagementRole(row["role"]),
                    department=Department(row["department"]),
                    mr_experience=str(row.get("mrExperience") or "-"),
                    team=str(row.get("team") or ""),
                    hire_year=row.get("hireYear"),
                    expected_scope_policy_version=expected_scope_policy_version,
                )
                stored = service.create_user(payload, actor=actor)
                if stored.get("registrationOutcome"):
                    skipped += 1
                else:
                    created += 1
                    existing_map[email] = stored
                if stored.get("iapSync"):
                    iap_queued += 1
            else:
                if existing is None or existing.get("is_deleted") is True:
                    raise ManagementError("not_found", "更新対象の既存ユーザーが見つかりませんでした。")
                roster_id = str(existing.get("_document_id") or existing.get("roster_id") or "")
                expected_rev = str(row.get("expectedUpdatedAt") or revision_text(existing.get("updated_at")))
                patch = UserPatch(
                    name=name,
                    area=str(row["area"]),
                    workplace=str(row["workplace"]),
                    role=ManagementRole(row["role"]),
                    department=Department(row["department"]),
                    mr_experience=str(row.get("mrExperience") or "-"),
                    team=str(row.get("team") or ""),
                    hire_year=row.get("hireYear"),
                    expected_updated_at=expected_rev,
                    expected_scope_policy_version=expected_scope_policy_version,
                )
                stored = service.update_user(roster_id, patch, actor=actor)
                updated += 1
                existing_map[email] = stored
                if stored.get("iapSync"):
                    iap_queued += 1
        except (KeyError, ValueError, ManagementError, ValidationError) as exc:
            failed.append({
                "rowNumber": row_num,
                "email": raw_email,
                "name": name,
                "error": str(exc),
            })

    return {
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "failed": failed,
        "iapQueued": iap_queued,
    }
