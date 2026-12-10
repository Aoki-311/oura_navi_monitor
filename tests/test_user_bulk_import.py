"""Tests for bulk Excel/CSV user import: template generation, dry-run preview, and apply."""
from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from app.domain.analysis_scopes import SCOPE_POLICY_VERSION
from app.routers.admin import router
from app.dependencies import get_user_management_service
from app.security.auth import require_admin
from app.services.user_bulk_import import build_import_template_xlsx
from app.services.user_management import UserManagementService


class InMemoryDirectory:
    def __init__(self, initial=None):
        self.users = {}
        for row in initial or []:
            self.users[row["roster_id"]] = dict(row)
        self.changes = []
        self.iap_dispatched = []

        class _Queue:
            def __init__(self, outer):
                self.outer = outer

            def dispatch(self, receipt, wake):
                self.outer.iap_dispatched.append(receipt)
                return receipt

        self.iap_queue = _Queue(self)

    def list_users(self, *, include_inactive=True, include_deleted=False):
        out = []
        for row in self.users.values():
            if not include_deleted and row.get("is_deleted"):
                continue
            if not include_inactive and not row.get("is_active"):
                continue
            out.append({**row, "_document_id": row["roster_id"]})
        return out

    def get_user(self, roster_id):
        row = self.users.get(roster_id)
        return {**row, "_document_id": roster_id} if row else None

    def find_user_by_email(self, email):
        norm = email.strip().lower()
        for row in self.users.values():
            if row["email"].strip().lower() == norm and not row.get("merged_into"):
                return {**row, "_document_id": row["roster_id"]}
        return None

    def put_user_and_change(self, user, change, *, expected_updated_at=""):
        stored = dict(user)
        if change and change.get("interactive_iap"):
            stored["iapSync"] = {"id": "a" * 32, "state": "pending", "actions": [{"email": stored["email"], "grant": True, "state": "pending"}]}
        self.users[stored["roster_id"]] = stored
        self.changes.append(change)
        return {**stored, "_document_id": stored["roster_id"]}

    def list_labels(self, *, include_inactive=True):
        return []


def _make_app(existing_users=None, with_iap=True):
    directory = InMemoryDirectory(existing_users)
    service = UserManagementService(
        directory=directory,
        iap_wake=(lambda op_id, n: None) if with_iap else None,
        iap_readiness=(lambda: None) if with_iap else None,
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(email="admin@tc.terumo.co.jp")
    app.dependency_overrides[get_user_management_service] = lambda: service
    return TestClient(app), directory


def _make_xlsx(rows):
    wb = Workbook()
    ws = wb.active
    ws.title = "名簿"
    ws.append(["エリア", "勤務地", "社員名", "社員メールアドレス", "役割", "テルモMR経歴", "備考", "チーム名", "入社年度"])
    for r in rows:
        ws.append(r)
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_import_template_download_returns_valid_xlsx_with_guide():
    client, _ = _make_app()
    resp = client.get("/api/admin/users/import-template")
    assert resp.status_code == 200
    assert "spreadsheetml" in resp.headers["content-type"]
    assert "oura_navi_users_template.xlsx" in resp.headers["content-disposition"]

    wb = load_workbook(BytesIO(resp.content), read_only=True)
    assert wb.sheetnames == ["ユーザー一括登録", "入力ガイド"]
    first_row = next(wb["ユーザー一括登録"].iter_rows(max_row=1, values_only=True))
    assert first_row[:7] == ("エリア", "勤務地", "社員名", "社員メールアドレス", "役割", "テルモMR経歴", "備考")
    wb.close()


def test_preview_and_apply_option_a_default_skip_vs_update_existing_and_iap_sync():
    now = datetime(2026, 12, 10, 1, 0, 0, tzinfo=timezone.utc)
    existing = [{
        "roster_id": "roster_existing_1",
        "user_id": "",
        "chat_user_id": "",
        "name": "既存 太郎",
        "email": "existing@tc.terumo.co.jp",
        "area": "関東",
        "workplace": "東京",
        "area_key": "関東",
        "role": "社員MR",
        "department": "MR(DM)",
        "mr_experience": "3年",
        "team": "旧チーム",
        "hire_year": 2020,
        "label_ids": [],
        "is_active": True,
        "is_deleted": False,
        "created_at": now,
        "updated_at": now,
        "updated_by": "admin@tc.terumo.co.jp",
    }]
    client, directory = _make_app(existing_users=existing, with_iap=True)

    xlsx = _make_xlsx([
        ["関東", "東京支店", "新規 花子", "new.hanako@tc.terumo.co.jp", "社員MR", "4年", "MR(DM)", "DM2チーム", 2022],
        ["本社", "虎ノ門", "本部 次郎", "hq.jiro@tc.terumo.co.jp", "本部メンバー", "-", "本社(HCS)", "", 2018],
        ["関西", "大阪支店", "既存 太郎", "existing@tc.terumo.co.jp", "社員MR", "6年", "MR(DM)", "関西チーム", 2020],
        ["関東", "東京支店", "重複 三郎", "new.hanako@tc.terumo.co.jp", "社員MR", "1年", "MR(DM)", "", 2024],
        ["関東", "存在しない支店", "不正 四郎", "bad@tc.terumo.co.jp", "社員MR", "1年", "MR(DM)", "", 2024],
    ])

    # Option A default (update_existing=false): existing email is skipped
    prev_skip = client.post(
        "/api/admin/users/import-preview",
        params={"filename": "roster.xlsx", "update_existing": "false"},
        content=xlsx,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert prev_skip.status_code == 200
    body = prev_skip.json()
    assert body["counts"] == {"total": 5, "create": 2, "update": 0, "skip": 1, "error": 2}
    by_row = {r["rowNumber"]: r for r in body["rows"]}
    assert by_row[2]["action"] == "create" and by_row[2]["workplace"] == "東京"
    assert by_row[3]["action"] == "create" and by_row[3]["department"] == "HCS本社"
    assert by_row[4]["action"] == "skip"
    assert by_row[5]["action"] == "error" and "重複" in by_row[5]["error"]
    assert by_row[6]["action"] == "error"

    # Opt-in update_existing=true: existing row becomes update with exact diff
    prev_upd = client.post(
        "/api/admin/users/import-preview",
        params={"filename": "roster.xlsx", "update_existing": "true"},
        content=xlsx,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert prev_upd.status_code == 200
    upd_body = prev_upd.json()
    assert upd_body["counts"] == {"total": 5, "create": 2, "update": 1, "skip": 0, "error": 2}
    upd_row = next(r for r in upd_body["rows"] if r["rowNumber"] == 4)
    assert upd_row["action"] == "update"
    changed_fields = {c["field"] for c in upd_row["changes"]}
    assert {"area", "workplace", "mr_experience", "team"} <= changed_fields

    # Apply confirmed creates + update
    actionable = [
        {k: r[k] for k in ("rowNumber", "action", "name", "email", "area", "workplace", "role", "department", "mrExperience", "team", "hireYear", "expectedUpdatedAt")}
        for r in upd_body["rows"]
        if r["action"] in {"create", "update"}
    ]
    bad_confirm = client.post(
        "/api/admin/users/import-apply",
        json={"confirmed": False, "updateExisting": True, "expectedScopePolicyVersion": SCOPE_POLICY_VERSION, "rows": actionable},
    )
    assert bad_confirm.status_code == 400

    applied = client.post(
        "/api/admin/users/import-apply",
        json={"confirmed": True, "updateExisting": True, "expectedScopePolicyVersion": SCOPE_POLICY_VERSION, "rows": actionable},
    )
    assert applied.status_code == 200
    res = applied.json()
    assert res["created"] == 2
    assert res["updated"] == 1
    assert res["failed"] == []
    assert res["iapQueued"] == 2  # 2 new users trigger IAP grant
    assert directory.find_user_by_email("new.hanako@tc.terumo.co.jp")["department"] == "MR(DM)"
    assert directory.find_user_by_email("existing@tc.terumo.co.jp")["area"] == "関西"


def test_preview_supports_shift_jis_csv():
    client, _ = _make_app()
    csv_text = "エリア,勤務地,社員名,社員メールアドレス,役割,テルモMR経歴,備考,チーム名,入社年度\r\n関東,東京支店,佐藤 一郎,sato.ichiro@tc.terumo.co.jp,社員MR,2年,MR(HCS),HCS1,2023\r\n"
    resp = client.post(
        "/api/admin/users/import-preview",
        params={"filename": "users.csv", "update_existing": "false"},
        content=csv_text.encode("cp932"),
        headers={"Content-Type": "application/octet-stream"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["counts"] == {"total": 1, "create": 1, "update": 0, "skip": 0, "error": 0}
    assert body["rows"][0]["name"] == "佐藤 一郎"
    assert body["rows"][0]["department"] == "MR(HCS)"


def test_template_sample_rows_are_auto_skipped_in_preview_and_apply():
    client, directory = _make_app()
    wb = load_workbook(BytesIO(build_import_template_xlsx()))
    ws = wb["ユーザー一括登録"]
    ws.append(["関東", "東京支店", "実在 社員", "real.employee@tc.terumo.co.jp", "社員MR", "3年", "MR(DM)", "DM1", 2022])
    buf = BytesIO()
    wb.save(buf)

    preview = client.post(
        "/api/admin/users/import-preview",
        params={"filename": "oura_navi_users_template.xlsx", "update_existing": "false"},
        content=buf.getvalue(),
        headers={"Content-Type": "application/octet-stream"},
    )
    assert preview.status_code == 200
    body = preview.json()
    assert body["counts"] == {"total": 3, "create": 1, "update": 0, "skip": 2, "error": 0}
    by_email = {r["email"]: r for r in body["rows"]}
    assert by_email["yamada.taro@tc.terumo.co.jp"]["action"] == "skip"
    assert "記入例" in by_email["yamada.taro@tc.terumo.co.jp"]["reason"]
    assert by_email["suzuki.hanako@tc.terumo.co.jp"]["action"] == "skip"
    assert by_email["real.employee@tc.terumo.co.jp"]["action"] == "create"

    # Defense-in-depth: even direct apply with a template sample row skips it safely
    applied = client.post(
        "/api/admin/users/import-apply",
        json={
            "confirmed": True,
            "updateExisting": False,
            "expectedScopePolicyVersion": SCOPE_POLICY_VERSION,
            "rows": [{
                "rowNumber": 2,
                "action": "create",
                "name": "山田 太郎",
                "email": "yamada.taro@tc.terumo.co.jp",
                "area": "関東",
                "workplace": "東京",
                "role": "社員MR",
                "department": "MR(DM)",
                "mrExperience": "5年",
                "team": "DM1",
                "hireYear": 2021,
                "expectedUpdatedAt": "",
            }],
        },
    )
    assert applied.status_code == 200
    res = applied.json()
    assert res["created"] == 0
    assert res["skipped"] == 1
    assert directory.find_user_by_email("yamada.taro@tc.terumo.co.jp") is None
