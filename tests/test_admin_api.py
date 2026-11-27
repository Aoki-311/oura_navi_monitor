from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.dependencies import get_user_management_service
from app.domain.analysis_scopes import SCOPE_POLICY_VERSION
from app.domain.management_errors import ManagementError
from app.main import app
from app.routers.admin import _label_payload, _user_payload
from app.settings import get_settings


class _AdminService:
    def __init__(self) -> None:
        self.deleted = []

    @staticmethod
    def _user():
        return {
            "roster_id": "roster_1",
            "name": "利用者",
            "email": "user@example.com",
            "area": "関西",
            "area_key": "関西",
            "workplace": "大阪",
            "role": "本社MR",
            "department": "DM専任",
            "mr_experience": "8年",
            "label_ids": [],
            "is_active": True,
            "updated_at": datetime(2026, 8, 24, tzinfo=timezone.utc),
            "updated_by": "admin@example.com",
        }

    def list_users(self, **_kwargs):
        return [self._user()]

    def create_user(self, _payload, *, actor):
        assert actor == "admin@example.com"
        if _payload.expected_scope_policy_version != SCOPE_POLICY_VERSION:
            raise ManagementError("scope_policy_conflict", "scope policy changed")
        return self._user()

    def update_user(self, _roster_id, payload, *, actor):
        assert actor == "admin@example.com"
        if payload.expected_scope_policy_version != SCOPE_POLICY_VERSION:
            raise ManagementError("scope_policy_conflict", "scope policy changed")
        return self._user()

    def list_labels(self, **_kwargs):
        return []

    @staticmethod
    def metadata():
        return {
            "areas": ["関西"],
            "workplaces": ["大阪"],
            "roles": ["本社MR"],
            "summaryRoles": ["社員MR", "本社MR", "コントラクトMR"],
            "departments": ["MR(DM)", "MR(HCS)", "ヘルスケア本社", "DM本社", "管理者"],
            "scopePolicyVersion": SCOPE_POLICY_VERSION,
        }

    @staticmethod
    def scope_preview(**_kwargs):
        return {
            "globalScopeEnabled": True,
            "userMapScopeEnabled": True,
            "scopePolicyVersion": SCOPE_POLICY_VERSION,
        }

    def delete_label(self, label_id, *, actor, expected_updated_at):
        assert actor == "admin@example.com"
        assert expected_updated_at == "2026-08-24T00:00:00+00:00"
        if label_id == "in_use":
            raise ManagementError("label_in_use", "label is in use")
        self.deleted.append(label_id)


def _settings():
    return get_settings().model_copy(
        update={
            "monitor_admin_allowlist": "admin@example.com",
            "monitor_allow_unverified_local": True,
        }
    )


def test_user_delete_contract_readback_and_default_exclusion() -> None:
    class ArchiveService(_AdminService):
        def __init__(self):
            super().__init__()
            self.user = self._user()

        def list_users(self, *, include_inactive=True, include_deleted=False):
            if self.user.get("is_deleted") and not include_deleted:
                return []
            if not include_inactive and not self.user["is_active"]:
                return []
            return [self.user]

        def delete_user(self, roster_id, payload, *, actor):
            assert roster_id == "roster_1" and actor == "admin@example.com"
            if self.user.get("is_deleted"):
                raise ManagementError("user_deleted", "user is already deleted")
            assert payload.expected_updated_at == "2026-08-24T00:00:00+00:00"
            assert payload.expected_scope_policy_version == SCOPE_POLICY_VERSION
            self.user = {
                **self.user, "is_deleted": True, "is_active": False,
                "deleted_at": self.user["updated_at"], "deleted_by": actor,
            }
            return self.user

    service = ArchiveService()
    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_user_management_service] = lambda: service
    client = TestClient(app)
    headers = {"x-monitor-admin-email": "admin@example.com"}
    payload = {"expected_updated_at": "2026-08-24T00:00:00+00:00", "expected_scope_policy_version": SCOPE_POLICY_VERSION}
    try:
        assert client.request("DELETE", "/api/admin/users/roster_1", json=payload).status_code == 401
        missing_receipt = client.request("DELETE", "/api/admin/users/roster_1", json={}, headers=headers)
        assert missing_receipt.status_code == 422
        response = client.request("DELETE", "/api/admin/users/roster_1", json=payload, headers=headers)
        assert response.status_code == 200
        result = response.json()
        assert result["isDeleted"] is True and result["isActive"] is False
        assert result["deletedAt"] == "2026-08-24T00:00:00+00:00"
        assert result["deletedBy"] == "admin@example.com"
        assert result["globalScopeEnabled"] is False and result["userMapScopeEnabled"] is False
        assert client.get("/api/admin/users", headers=headers).json()["users"] == []
        archived = client.get("/api/admin/users?include_deleted=true", headers=headers).json()["users"]
        assert len(archived) == 1 and archived[0]["isDeleted"] is True
        repeated = client.request("DELETE", "/api/admin/users/roster_1", json=payload, headers=headers)
        assert repeated.status_code == 409
        assert repeated.json()["detail"]["code"] == "user_deleted"
    finally:
        app.dependency_overrides.clear()


def test_admin_contract_rejects_scope_flags_and_translates_label_conflict() -> None:
    service = _AdminService()
    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_user_management_service] = lambda: service
    client = TestClient(app)
    headers = {"x-monitor-admin-email": "admin@example.com"}
    user_payload = {
        "name": "利用者",
        "email": "user@example.com",
        "area": "関西",
        "workplace": "大阪",
        "role": "本社MR",
        "department": "DM専任",
        "expected_scope_policy_version": SCOPE_POLICY_VERSION,
    }
    try:
        response = client.get("/api/admin/users", headers=headers)
        assert response.status_code == 200
        assert "scope" not in response.json()["users"][0]
        assert response.json()["users"][0]["identityBound"] is False
        assert response.json()["users"][0]["globalScopeEnabled"] is True
        assert response.json()["users"][0]["userMapScopeEnabled"] is True

        metadata = client.get("/api/admin/metadata", headers=headers)
        assert metadata.status_code == 200
        assert metadata.json()["areas"] == ["関西"]
        assert metadata.json()["departments"] == ["MR(DM)", "MR(HCS)", "ヘルスケア本社", "DM本社", "管理者"]
        assert metadata.json()["summaryRoles"] == ["社員MR", "本社MR", "コントラクトMR"]
        assert metadata.json()["scopePolicyVersion"] == SCOPE_POLICY_VERSION
        assert "departmentScopes" not in metadata.json()

        preview = client.post(
            "/api/admin/scope-preview",
            json={"role": "本社MR", "department": "DM専任", "is_active": True},
            headers=headers,
        )
        assert preview.status_code == 200
        assert preview.json()["globalScopeEnabled"] is True

        created = client.post("/api/admin/users", json=user_payload, headers=headers)
        assert created.status_code == 201
        assert created.json()["scopePolicyVersion"] == SCOPE_POLICY_VERSION

        updated = client.patch(
            "/api/admin/users/roster_1",
            json={
                "name": "更新後",
                "expected_updated_at": "2026-08-24T00:00:00+00:00",
                "expected_scope_policy_version": SCOPE_POLICY_VERSION,
            },
            headers=headers,
        )
        assert updated.status_code == 200

        stale_policy = client.post(
            "/api/admin/users",
            json={**user_payload, "expected_scope_policy_version": "summary_role_stale"},
            headers=headers,
        )
        assert stale_policy.status_code == 409
        assert stale_policy.json()["detail"]["code"] == "scope_policy_conflict"

        rejected = client.post(
            "/api/admin/users",
            json={**user_payload, "global_scope_enabled": True},
            headers=headers,
        )
        assert rejected.status_code == 422

        conflict = client.request(
            "DELETE",
            "/api/admin/labels/in_use",
            json={"expected_updated_at": "2026-08-24T00:00:00+00:00"},
            headers=headers,
        )
        assert conflict.status_code == 409
    finally:
        app.dependency_overrides.clear()


def test_management_payload_uses_document_id_to_expose_a_repairable_bad_roster() -> None:
    payload = _user_payload(
        {
            "_document_id": "firestore_doc",
            "roster_id": "",
            "name": "修復対象",
            "email": "repair@example.com",
            "area": "関西",
            "area_key": "関西",
            "workplace": "大阪",
            "role": "本社MR",
            "department": "DM専任",
            "label_ids": [],
            "is_active": True,
        }
    )

    assert payload["rosterId"] == "firestore_doc"
    assert payload["rosterIssues"] == ["missing_roster_id"]


def test_hcs_create_contract_accepts_team_and_returns_it_with_canonical_department() -> None:
    class HcsService(_AdminService):
        def __init__(self):
            super().__init__()
            self.value = super()._user()

        def _user(self):
            return self.value

        def create_user(self, payload, *, actor):
            assert actor == "admin@example.com"
            self.value.update({"role": payload.role, "department": payload.department.value, "team": payload.team})
            return self.value

    service = HcsService()
    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_user_management_service] = lambda: service
    client = TestClient(app)
    try:
        response = client.post(
            "/api/admin/users",
            headers={"x-monitor-admin-email": "admin@example.com"},
            json={
                "name": "利用者", "email": "user@example.com", "area": "関西", "workplace": "大阪",
                "role": "社員MR", "department": "MR（HCS）", "team": "関西チーム",
                "expected_scope_policy_version": SCOPE_POLICY_VERSION,
            },
        )
        assert response.status_code == 201
        assert response.json()["team"] == "関西チーム"
        assert response.json()["department"] == "MR(HCS)"
        assert response.json()["globalScopeEnabled"] is True
    finally:
        app.dependency_overrides.clear()


def test_management_api_keeps_all_duplicate_identity_rows_visible_for_repair() -> None:
    service = _AdminService()
    duplicate_a = {
        **service._user(),
        "roster_id": "duplicate_a",
        "email": " Duplicate@Example.com ",
        "user_id": "shared-subject",
    }
    duplicate_b = {
        **service._user(),
        "roster_id": "duplicate_b",
        "email": "duplicate@example.COM",
        "user_id": "shared-subject",
    }
    safe = {
        **service._user(),
        "roster_id": "safe",
        "email": "safe@example.com",
        "user_id": "safe-subject",
    }
    service.list_users = lambda **_kwargs: [duplicate_a, duplicate_b, safe]
    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_user_management_service] = lambda: service
    client = TestClient(app)
    try:
        response = client.get(
            "/api/admin/users",
            headers={"x-monitor-admin-email": "admin@example.com"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    users = response.json()["users"]
    assert [row["rosterId"] for row in users] == [
        "duplicate_a",
        "duplicate_b",
        "safe",
    ]
    assert all(
        set(row["rosterIssues"]) == {"duplicate_email", "duplicate_identity"}
        for row in users[:2]
    )
    assert all(row["globalScopeEnabled"] is False for row in users[:2])
    assert all(row["userMapScopeEnabled"] is False for row in users[:2])
    assert users[2]["rosterIssues"] == []
    assert users[2]["globalScopeEnabled"] is True
    assert users[2]["userMapScopeEnabled"] is True


def test_management_label_payload_exposes_strict_catalog_issues() -> None:
    payload = _label_payload(
        {
            "_document_id": "firestore_label_doc",
            "label_id": "wrong_label_id",
            "name": "重点",
            "color": "#23d28f",
            "is_active": "false",
            "usage_count": 1,
        }
    )

    assert payload["labelId"] == "firestore_label_doc"
    assert payload["isActive"] is False
    assert payload["labelIssues"] == [
        "label_id_document_mismatch",
        "invalid_label_is_active",
    ]


def test_user_mutation_response_is_resolved_from_the_full_post_write_snapshot() -> None:
    service = _AdminService()
    target = service._user()
    duplicate = {
        **target,
        "roster_id": "roster_2",
        "email": " USER@example.COM ",
    }
    service.list_users = lambda **_kwargs: [target, duplicate]
    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_user_management_service] = lambda: service
    client = TestClient(app)
    try:
        created = client.post(
            "/api/admin/users",
            json={
                "name": "利用者",
                "email": "user@example.com",
                "area": "関西",
                "workplace": "大阪",
                "role": "本社MR",
                "department": "DM専任",
                "expected_scope_policy_version": SCOPE_POLICY_VERSION,
            },
            headers={"x-monitor-admin-email": "admin@example.com"},
        )
        updated = client.patch(
            "/api/admin/users/roster_1",
            json={
                "name": "更新後",
                "expected_updated_at": "2026-08-24T00:00:00+00:00",
                "expected_scope_policy_version": SCOPE_POLICY_VERSION,
            },
            headers={"x-monitor-admin-email": "admin@example.com"},
        )
    finally:
        app.dependency_overrides.clear()

    assert created.status_code == 201
    assert updated.status_code == 200
    for response in (created, updated):
        assert response.json()["rosterIssues"] == ["duplicate_email"]
        assert response.json()["globalScopeEnabled"] is False
        assert response.json()["userMapScopeEnabled"] is False


def test_user_mutation_never_falls_back_when_post_write_target_is_missing() -> None:
    service = _AdminService()
    service.list_users = lambda **_kwargs: []
    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_user_management_service] = lambda: service
    client = TestClient(app)
    try:
        response = client.post(
            "/api/admin/users",
            json={
                "name": "利用者",
                "email": "user@example.com",
                "area": "関西",
                "workplace": "大阪",
                "role": "本社MR",
                "department": "DM専任",
                "expected_scope_policy_version": SCOPE_POLICY_VERSION,
            },
            headers={"x-monitor-admin-email": "admin@example.com"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "readback_conflict"


def test_management_lists_normalized_duplicate_label_names_for_repair() -> None:
    service = _AdminService()
    service.list_labels = lambda **_kwargs: [
        {
            "label_id": "label_a",
            "name": " ＴＥＳＴ ",
            "color": "#23d28f",
            "is_active": True,
            "usage_count": 0,
        },
        {
            "label_id": "label_b",
            "name": "test",
            "color": "#386dff",
            "is_active": True,
            "usage_count": 0,
        },
    ]
    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_user_management_service] = lambda: service
    client = TestClient(app)
    try:
        response = client.get(
            "/api/admin/labels",
            headers={"x-monitor-admin-email": "admin@example.com"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert [label["labelId"] for label in response.json()["labels"]] == [
        "label_a",
        "label_b",
    ]
    assert all(
        label["labelIssues"] == ["duplicate_label_name"]
        for label in response.json()["labels"]
    )


def test_person_data_status_uses_verified_sources_receipts_and_published_facts_per_person():
    from types import SimpleNamespace
    from app.dependencies import get_analytics_repository, get_user_directory_repository
    from app.domain.identity_reconciliation import VerifiedRoot

    def user(rid, **extra):
        return {**_AdminService._user(), "roster_id": rid, "email": f"{rid}@example.com", **extra}
    def root(rid, space="lcs"):
        return VerifiedRoot(space, rid, "sub-" + rid, f"{rid}@example.com")
    def linked(rid, **extra):
        return user(rid, user_id="sub-" + rid, chat_user_id=rid, **extra)
    replay = {"chat": {"state": "completed", "verifiedSpaces": ["lcs"], "sourceProfile": "lcs:chat_users"}, "news": {"state": "completed"}}
    users = [user("unbound"), linked("zero", identity_replay_result=replay), linked("used", identity_replay_pending="pending"),
             linked("pending"), user("clash"), user("broken", user_id=["corrupt legacy value"])]
    roots = [root("zero"), root("used"), root("pending"), root("unrostered"), root("clash"),
             VerifiedRoot("lcs", "second", "sub-clash", "clash@example.com")]
    directory = SimpleNamespace(list_users=lambda **_: users, connection_roots=lambda: (roots, {"lcs": "ready", "misw": "source_pending"}, "lcs:chat_users"))
    publication = SimpleNamespace(published_person_activity=lambda family: ("2026-11-23T00:00:00Z", {("used", "lcs"): 5}, {u["roster_id"] for u in users}) if family == "chat" else ("", {}, set()))
    app.dependency_overrides[get_settings] = _settings
    app.dependency_overrides[get_user_directory_repository] = lambda: directory
    app.dependency_overrides[get_analytics_repository] = lambda: publication
    try:
        client = TestClient(app)
        data = client.get("/api/admin/person-data-status", headers={"x-monitor-admin-email": "admin@example.com"})
        assert data.status_code == 200, data.text
        people = {p["rosterId"]: p for p in data.json()["people"]}
        assert people[""]["identity"] == "unrostered"
        assert people["unbound"]["identity"] == "unbound"
        assert people["clash"]["identity"] == people["broken"]["identity"] == "identity_conflict"
        assert people["used"]["replayPending"]
        assert people["used"]["activity"]["lcs"] == {"state": "used", "publishedEvents": 5}
        assert people["zero"]["activity"]["lcs"] == {"state": "unused_in_period", "publishedEvents": 0}
        for space in ("misw", "news"):
            assert people["zero"]["activity"][space] == {"state": "source_pending", "publishedEvents": None}
        assert people["pending"]["activity"]["lcs"] == {"state": "no_confirmed_activity", "publishedEvents": None}
    finally:
        app.dependency_overrides.clear()
