from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.contracts.admin import LabelCreate, LabelPatch, ManagementMetadataResponse, UserCreate, UserDelete, UserPatch
from app.domain.analysis_scopes import AnalysisScope, SCOPE_POLICY_VERSION, membership_for
from app.domain.management_errors import ManagementError, revision_text
from app.services.user_management import UserManagementService


class MemoryDirectory:
    def __init__(self) -> None:
        self.users: dict[str, dict] = {}
        self.labels: dict[str, dict] = {}
        self.audit: list[dict] = []

    def list_users(self, *, include_inactive: bool = True, include_deleted: bool = False) -> list[dict]:
        values = list(self.users.values())
        if not include_deleted:
            values = [item for item in values if item.get("is_deleted") is not True]
        return values if include_inactive else [item for item in values if item["is_active"]]

    def get_user(self, roster_id: str) -> dict | None:
        return self.users.get(roster_id)

    def find_user_by_email(self, email: str) -> dict | None:
        return next((item for item in self.users.values() if item["email"] == email), None)

    def put_user(self, user: dict) -> dict:
        self.users[user["roster_id"]] = dict(user)
        return dict(user)

    def bind_user_identity(
        self,
        roster_id: str,
        *,
        chat_user_id: str,
        user_id: str,
        bound_at,
        change: dict,
    ) -> dict:
        current = self.users[roster_id]
        for other_id, other in self.users.items():
            if other_id == roster_id:
                continue
            if other.get("chat_user_id") == chat_user_id:
                raise ValueError("chat identity already bound")
            if other.get("user_id") == user_id:
                raise ValueError("user identity already bound")
        current.update({
            "chat_user_id": chat_user_id,
            "user_id": user_id,
            "identity_bound_at": bound_at,
            "updated_at": bound_at,
            "updated_by": str(change.get("updated_by") or ""),
        })
        self.audit.append(dict(change))
        return dict(current)

    def put_user_and_change(
        self,
        user: dict,
        change: dict,
        *,
        expected_updated_at: str = "",
    ) -> dict:
        current = self.users.get(user["roster_id"])
        if change.get("action") == "update" and revision_text((current or {}).get("updated_at")) != expected_updated_at:
            raise ManagementError("update_conflict", "user update conflict")
        self.users[user["roster_id"]] = dict(user)
        self.audit.append(dict(change))
        return dict(user)

    def list_labels(self, *, include_inactive: bool = True) -> list[dict]:
        values = list(self.labels.values())
        return values if include_inactive else [item for item in values if item["is_active"]]

    def archive_user_and_change(self, roster_id: str, change: dict, *, expected_updated_at: str) -> dict:
        current = self.users[roster_id]
        if revision_text(current.get("updated_at")) != expected_updated_at:
            raise ManagementError("update_conflict", "user delete conflict")
        current.update({
            "is_deleted": True, "is_active": False,
            "deleted_at": change["updated_at"], "deleted_by": change["updated_by"],
            "updated_at": change["updated_at"], "updated_by": change["updated_by"],
        })
        self.audit.append(dict(change))
        return dict(current)

    def get_label(self, label_id: str) -> dict | None:
        return self.labels.get(label_id)

    def put_label(self, label: dict) -> dict:
        self.labels[label["label_id"]] = dict(label)
        return dict(label)

    def put_label_and_change(
        self,
        label: dict,
        change: dict,
        *,
        expected_updated_at: str = "",
    ) -> dict:
        if change.get("action") == "update":
            current = self.labels.get(label["label_id"])
            if revision_text((current or {}).get("updated_at")) != expected_updated_at:
                raise ManagementError("update_conflict", "label update conflict")
        self.labels[label["label_id"]] = dict(label)
        self.audit.append(dict(change))
        return dict(label)

    def delete_label(self, label_id: str) -> None:
        self.labels.pop(label_id, None)

    def delete_label_and_change(
        self,
        label_id: str,
        change: dict,
        *,
        expected_updated_at: str,
    ) -> None:
        if revision_text((self.labels.get(label_id) or {}).get("updated_at")) != expected_updated_at:
            raise ManagementError("update_conflict", "label delete conflict")
        self.labels.pop(label_id, None)
        self.audit.append(dict(change))

    def label_usage_count(self, label_id: str) -> int:
        return sum(label_id in item.get("label_ids", []) for item in self.users.values())

def service() -> tuple[UserManagementService, MemoryDirectory]:
    directory = MemoryDirectory()
    return UserManagementService(directory=directory), directory


def patch_for(user: dict, **changes) -> UserPatch:
    return UserPatch(
        expected_updated_at=revision_text(user.get("updated_at")),
        expected_scope_policy_version=SCOPE_POLICY_VERSION,
        **changes,
    )


def user_create(**fields) -> UserCreate:
    return UserCreate(
        expected_scope_policy_version=SCOPE_POLICY_VERSION,
        **fields,
    )


def test_create_user_derives_scope_from_department_and_never_from_labels() -> None:
    manager, directory = service()
    created = manager.create_user(
        user_create(
            name="テスト 太郎",
            email="Taro@example.com",
            area="首都圏A",
            workplace="東　京",
            role="社員MR",
            department="DM専任",
            mr_experience="10年",
        ),
        actor="admin@example.com",
    )
    assert created["email"] == "taro@example.com"
    assert membership_for(
        role=created["role"],
        department=created["department"],
        is_active=created["is_active"],
    ).includes(AnalysisScope.GLOBAL)
    stored = directory.users[created["roster_id"]]
    assert "global_scope_enabled" not in stored
    assert "user_map_scope_enabled" not in stored
    assert "admin_scope_enabled" not in stored
    assert directory.audit[0]["expires_at"] > directory.audit[0]["updated_at"]

    label = manager.create_label(LabelCreate(name="重点", color="#23d28f"), actor="admin@example.com")
    updated = manager.update_user(
        created["roster_id"],
        patch_for(created, label_ids=[label["label_id"]]),
        actor="admin@example.com",
    )
    assert membership_for(
        role=updated["role"], department=updated["department"], is_active=updated["is_active"]
    ) == membership_for(
        role=created["role"], department=created["department"], is_active=created["is_active"]
    )


def test_delete_user_archives_identity_and_prevents_reactivation() -> None:
    manager, directory = service()
    original = manager.create_user(
        user_create(name="利用者", email="archive@example.com", area="関西", workplace="大阪",
                    role="社員MR", department="MR(ブロック)", mr_experience="10年"),
        actor="admin@example.com",
    )
    assert original["mr_experience"] == "10年"
    bound = manager.bind_chat_identity(original["roster_id"], chat_user_id="chat-a", user_id="subject-a")
    archived = manager.delete_user(
        bound["roster_id"],
        UserDelete(expected_updated_at=revision_text(bound["updated_at"]), expected_scope_policy_version=SCOPE_POLICY_VERSION),
        actor="admin@example.com",
    )
    assert archived["is_deleted"] is True and archived["is_active"] is False
    assert archived["chat_user_id"] == "chat-a" and archived["user_id"] == "subject-a"
    assert archived["deleted_at"] == archived["updated_at"]
    assert archived["deleted_by"] == "admin@example.com"
    assert manager.list_users() == []
    assert manager.list_users(include_deleted=True) == [archived]
    audit = directory.audit[-1]
    assert audit["action"] == "delete" and "is_deleted" in audit["changed_fields"]
    assert audit["scope_before"]["global_scope_enabled"] is True
    assert audit["scope_after"]["global_scope_enabled"] is False
    with pytest.raises(ManagementError, match="deleted"):
        manager.update_user(archived["roster_id"], patch_for(archived, is_active=True), actor="admin@example.com")
    with pytest.raises(ManagementError, match="deleted"):
        manager.bind_chat_identity(archived["roster_id"], chat_user_id="chat-a", user_id="subject-a")
    with pytest.raises(ManagementError, match="already deleted"):
        manager.delete_user(archived["roster_id"], UserDelete(
            expected_updated_at=revision_text(archived["updated_at"]), expected_scope_policy_version=SCOPE_POLICY_VERSION,
        ), actor="admin@example.com")
    with pytest.raises(ManagementError, match="email already exists"):
        manager.create_user(user_create(name="再登録", email="archive@example.com", area="関西", workplace="大阪",
                                        role="社員MR", department="MR(DM)"), actor="admin@example.com")


def test_delete_user_rejects_stale_revision_and_policy_and_keeps_inactive_distinct() -> None:
    manager, directory = service()
    original = manager.create_user(
        user_create(name="停用者", email="inactive@example.com", area="関西", workplace="大阪",
                    role="社員MR", department="MR(DM)", is_active=False), actor="admin@example.com",
    )
    assert manager.list_users() == [original]
    assert original["is_deleted"] is False
    for expected_revision, expected_policy, expected_code in (
        ("stale", SCOPE_POLICY_VERSION, "update_conflict"),
        (revision_text(original["updated_at"]), "old-policy", "scope_policy_conflict"),
    ):
        with pytest.raises(ManagementError) as error:
            manager.delete_user(original["roster_id"], UserDelete(
                expected_updated_at=expected_revision, expected_scope_policy_version=expected_policy,
            ), actor="admin@example.com")
        assert error.value.code == expected_code
    assert len(directory.audit) == 1
    assert manager.list_users() == [original]


def test_hcs_team_roundtrip_edit_clear_and_transfer_preserve_user_identity() -> None:
    manager, directory = service()
    user = manager.create_user(
        user_create(
            name="HCS利用者", email="hcs@example.com", area="関西", workplace="大阪",
            role="社員MR", department="MR（HCS）", mr_experience="20年以上", team=" 関西Ａ チーム ",
        ),
        actor="admin@example.com",
    )
    assert user["department"] == "MR(HCS)"
    assert user["mr_experience"] == "20年以上"
    assert user["team"] == "関西A チーム"
    assert "team" in directory.audit[-1]["changed_fields"]
    bound = manager.bind_chat_identity(user["roster_id"], chat_user_id="chat-hcs", user_id="subject-hcs")
    updated = manager.update_user(
        user["roster_id"], patch_for(bound, team="新チーム"), actor="admin@example.com",
    )
    assert updated["team"] == "新チーム"
    assert updated["roster_id"] == user["roster_id"]
    assert updated["user_id"] == "subject-hcs"
    assert updated["chat_user_id"] == "chat-hcs"
    cleared = manager.update_user(
        user["roster_id"], patch_for(updated, team=""), actor="admin@example.com",
    )
    assert cleared["team"] == ""
    filled = manager.update_user(
        user["roster_id"], patch_for(cleared, team="関西チーム"), actor="admin@example.com",
    )
    transferred = manager.update_user(
        user["roster_id"], patch_for(filled, department="DM専任"), actor="admin@example.com",
    )
    assert transferred["department"] == "MR(DM)"
    assert transferred["team"] == ""
    assert transferred["mr_experience"] == "20年以上"
    assert transferred["user_id"] == "subject-hcs"
    assert directory.audit[-1]["before"]["team"] == "関西チーム"
    assert directory.audit[-1]["after"]["team"] == ""


@pytest.mark.parametrize("department,can_save", [
    ("MR(DM)", True), ("DM専任", True), ("MR(ブロック)", True),
    ("ヘルスケア本社", False), ("DM本社", False), ("管理者", False),
])
def test_only_mr_can_save_team(department: str, can_save: bool) -> None:
    manager, _ = service()
    user = manager.create_user(
        user_create(
            name="利用者", email="field@example.com", area="関西", workplace="大阪",
            role="社員MR", department=department, team="関西チーム",
        ),
        actor="admin@example.com",
    )
    assert user["team"] == ("関西チーム" if can_save else "")
    updated = manager.update_user(
        user["roster_id"], patch_for(user, team="別のチーム"), actor="admin@example.com",
    )
    assert updated["team"] == ("別のチーム" if can_save else "")


def test_hcs_team_is_optional_and_legacy_department_is_canonicalized_on_edit() -> None:
    manager, directory = service()
    user = manager.create_user(
        user_create(name="利用者", email="optional@example.com", area="関西", workplace="大阪", role="社員MR", department="MR(HCS)"),
        actor="admin@example.com",
    )
    assert user["team"] == ""
    directory.users[user["roster_id"]]["department"] = "DM専任"
    directory.users[user["roster_id"]].pop("team")
    updated = manager.update_user(user["roster_id"], patch_for(user, name="改名"), actor="admin@example.com")
    assert updated["department"] == "MR(DM)"
    assert updated["team"] == ""


def test_duplicate_email_is_rejected_after_normalization() -> None:
    manager, _ = service()
    payload = user_create(
        name="一人目",
        email="same@example.com",
        area="関西",
        workplace="大阪",
        role="社員MR",
        department="DM専任",
        mr_experience="5年",
    )
    manager.create_user(payload, actor="admin@example.com")
    with pytest.raises(ValueError, match="email already exists"):
        manager.create_user(payload.model_copy(update={"name": "二人目", "email": " SAME@example.com "}), actor="admin@example.com")


def test_admin_update_repairs_internal_roster_id_using_firestore_document_id() -> None:
    manager, directory = service()
    revision = datetime(2026, 8, 24, tzinfo=timezone.utc)
    directory.users["firestore_doc"] = {
        "_document_id": "firestore_doc",
        "roster_id": "wrong_internal_id",
        "name": "修復前",
        "email": "repair@example.com",
        "area": "関西",
        "area_key": "関西",
        "workplace": "大阪",
        "role": "本社MR",
        "department": "DM専任",
        "mr_experience": "5年",
        "label_ids": [],
        "chat_user_id": "",
        "user_id": "",
        "is_active": True,
        "updated_at": revision,
        "updated_by": "old@example.com",
    }

    updated = manager.update_user(
        "firestore_doc",
        UserPatch(
            name="修復後",
            role="社員MR",
            expected_updated_at=revision_text(revision),
            expected_scope_policy_version=SCOPE_POLICY_VERSION,
        ),
        actor="admin@example.com",
    )

    assert updated["roster_id"] == "firestore_doc"
    assert directory.users["firestore_doc"]["name"] == "修復後"


def test_label_mutations_fail_closed_when_catalog_contains_a_structural_bad_row() -> None:
    manager, directory = service()
    directory.labels["broken_label"] = {
        "label_id": "broken_label",
        "name": "壊れたラベル",
        "color": "#23d28f",
        "is_active": "false",
        "usage_count": 0,
    }

    with pytest.raises(ManagementError) as captured:
        manager.create_label(
            LabelCreate(name="新規", color="#386dff"),
            actor="admin@example.com",
        )

    assert captured.value.code == "invalid_label_catalog"
    assert set(directory.labels) == {"broken_label"}


def test_label_name_owner_rejects_normalized_duplicates_and_allows_one_row_repair() -> None:
    manager, directory = service()
    first = manager.create_label(
        LabelCreate(name="ＴＥＳＴ", color="#23d28f"),
        actor="admin@example.com",
    )
    with pytest.raises(ManagementError) as captured:
        manager.create_label(
            LabelCreate(name=" test ", color="#386dff"),
            actor="admin@example.com",
        )
    assert captured.value.code == "duplicate_label"

    duplicate_revision = datetime(2026, 8, 30, tzinfo=timezone.utc)
    directory.labels["label_duplicate"] = {
        "label_id": "label_duplicate",
        "name": " test ",
        "color": "#386dff",
        "is_active": True,
        "usage_count": 0,
        "updated_at": duplicate_revision,
        "updated_by": "old@example.com",
    }
    repaired = manager.update_label(
        "label_duplicate",
        LabelPatch(
            name="別名",
            expected_updated_at=revision_text(duplicate_revision),
        ),
        actor="admin@example.com",
    )

    assert repaired["name"] == "別名"
    assert directory.labels[first["label_id"]]["name"] == "TEST"


def test_user_label_relationship_edit_fails_closed_during_catalog_collision() -> None:
    manager, directory = service()
    revision = datetime(2026, 8, 30, tzinfo=timezone.utc)
    directory.labels = {
        "label_a": {
            "label_id": "label_a",
            "name": "ＴＥＳＴ",
            "color": "#23d28f",
            "is_active": True,
            "usage_count": 0,
        },
        "label_b": {
            "label_id": "label_b",
            "name": "test",
            "color": "#386dff",
            "is_active": True,
            "usage_count": 0,
        },
    }
    directory.users["roster_1"] = {
        "roster_id": "roster_1",
        "name": "利用者",
        "email": "user@example.com",
        "area": "関西",
        "area_key": "関西",
        "workplace": "大阪",
        "role": "本社MR",
        "department": "DM専任",
        "mr_experience": "5年",
        "label_ids": [],
        "chat_user_id": "",
        "user_id": "",
        "is_active": True,
        "updated_at": revision,
        "updated_by": "old@example.com",
    }

    with pytest.raises(ManagementError) as captured:
        manager.update_user(
            "roster_1",
            patch_for(directory.users["roster_1"], label_ids=["label_a"]),
            actor="admin@example.com",
        )

    assert captured.value.code == "invalid_label_catalog"
    assert directory.users["roster_1"]["label_ids"] == []


def test_audit_scope_uses_strict_activity_instead_of_truthy_legacy_text() -> None:
    manager, _directory = service()

    change = manager._change(
        action="update",
        target_type="user",
        target_id="legacy_false",
        actor="admin@example.com",
        before={
            "role": "本社MR",
            "department": "DM専任",
            "is_active": "false",
        },
        after={
            "role": "本社MR",
            "department": "DM専任",
            "is_active": True,
        },
    )

    assert change["scope_before"] == {
        "global_scope_enabled": False,
        "user_map_scope_enabled": False,
    }
    assert change["scope_after"] == {
        "global_scope_enabled": True,
        "user_map_scope_enabled": True,
    }


def test_create_and_update_reject_a_stale_scope_policy_before_writing() -> None:
    manager, directory = service()
    stale_create = user_create(
        name="旧ポリシー利用者",
        email="stale-policy@example.com",
        area="関西",
        workplace="大阪",
        role="社員MR",
        department="DM専任",
    ).model_copy(update={"expected_scope_policy_version": "summary_role_stale"})

    with pytest.raises(ManagementError) as captured:
        manager.create_user(stale_create, actor="admin@example.com")
    assert captured.value.code == "scope_policy_conflict"
    assert directory.users == {}
    assert directory.audit == []

    created = manager.create_user(
        user_create(
            name="現行ポリシー利用者",
            email="current-policy@example.com",
            area="関西",
            workplace="大阪",
            role="社員MR",
            department="DM専任",
        ),
        actor="admin@example.com",
    )
    audit_count = len(directory.audit)
    with pytest.raises(ManagementError) as captured:
        manager.update_user(
            created["roster_id"],
            UserPatch(
                name="保存されない変更",
                expected_updated_at=revision_text(created["updated_at"]),
                expected_scope_policy_version="summary_role_stale",
            ),
            actor="admin@example.com",
        )
    assert captured.value.code == "scope_policy_conflict"
    assert directory.users[created["roster_id"]]["name"] == "現行ポリシー利用者"
    assert len(directory.audit) == audit_count


def test_department_change_recomputes_scope_and_tag_cannot_grant_access() -> None:
    manager, _ = service()
    user = manager.create_user(
        user_create(
            name="管理者",
            email="admin-user@example.com",
            area="本社",
            workplace="虎ノ門",
            role="本部メンバー",
            department="管理者",
            mr_experience="-",
        ),
        actor="admin@example.com",
    )
    initial_scope = membership_for(
        role=user["role"], department=user["department"], is_active=user["is_active"]
    )
    assert not initial_scope.includes(AnalysisScope.GLOBAL)
    assert initial_scope.includes(AnalysisScope.USER_MAP)
    updated = manager.update_user(
        user["roster_id"],
        patch_for(user, area="関西", workplace="大阪", role="社員MR", department="MR(DM)"),
        actor="admin@example.com",
    )
    updated_scope = membership_for(
        role=updated["role"], department=updated["department"], is_active=updated["is_active"]
    )
    assert updated_scope.includes(AnalysisScope.GLOBAL)
    assert updated_scope.includes(AnalysisScope.USER_MAP)
    assert "iap" not in " ".join(updated.keys()).lower()


def test_label_in_use_cannot_be_deleted() -> None:
    manager, _ = service()
    user = manager.create_user(
        user_create(
            name="利用者",
            email="user@example.com",
            area="九州",
            workplace="福岡",
            role="社員MR",
            department="DM専任",
            mr_experience="8年",
        ),
        actor="admin@example.com",
    )
    label = manager.create_label(LabelCreate(name="研修対象", color="#386dff"), actor="admin@example.com")
    manager.update_user(
        user["roster_id"], patch_for(user, label_ids=[label["label_id"]]), actor="admin@example.com"
    )
    with pytest.raises(ValueError, match="label is in use"):
        manager.delete_label(
            label["label_id"],
            actor="admin@example.com",
            expected_updated_at=revision_text(label["updated_at"]),
        )


def test_bound_user_email_cannot_be_changed() -> None:
    manager, _ = service()
    created = manager.create_user(
        user_create(
            name="利用者",
            email="old@example.com",
            area="関西",
            workplace="大阪",
            role="社員MR",
            department="DM専任",
            mr_experience="8年",
        ),
        actor="admin@example.com",
    )
    bound = manager.bind_chat_identity(
        created["roster_id"], chat_user_id="chat-1", user_id="subject-1"
    )
    assert bound["user_id"] == "subject-1"
    with pytest.raises(ManagementError) as captured:
        manager.update_user(
            created["roster_id"],
            patch_for(bound, email="new@example.com"),
            actor="admin@example.com",
        )
    assert captured.value.code == "bound_email"


def test_inactive_assigned_label_is_preserved_and_cannot_be_newly_assigned() -> None:
    manager, directory = service()
    label = manager.create_label(
        LabelCreate(name="旧分類", color="#386dff"), actor="admin@example.com"
    )
    user = manager.create_user(
        user_create(
            name="利用者",
            email="inactive-label@example.com",
            area="関西",
            workplace="大阪",
            role="社員MR",
            department="DM専任",
            label_ids=[label["label_id"]],
        ),
        actor="admin@example.com",
    )
    directory.labels[label["label_id"]]["is_active"] = False

    updated = manager.update_user(
        user["roster_id"],
        patch_for(user, name="更新後"),
        actor="admin@example.com",
    )
    assert updated["label_ids"] == [label["label_id"]]

    other = manager.create_user(
        user_create(
            name="別利用者",
            email="other-inactive-label@example.com",
            area="九州",
            workplace="福岡",
            role="社員MR",
            department="DM専任",
        ),
        actor="admin@example.com",
    )
    with pytest.raises(ManagementError) as captured:
        manager.update_user(
            other["roster_id"],
            patch_for(other, label_ids=[label["label_id"]]),
            actor="admin@example.com",
        )
    assert captured.value.code == "invalid_roster_value"


def test_user_update_requires_current_revision_and_non_mr_experience_is_dash() -> None:
    manager, _ = service()
    user = manager.create_user(
        user_create(
            name="本社員",
            email="hq@example.com",
            area="本社",
            workplace="虎ノ門",
            role="本部メンバー",
            department="ヘルスケア本社",
            mr_experience="20年",
        ),
        actor="admin@example.com",
    )
    assert user["mr_experience"] == "-"
    with pytest.raises(ManagementError) as captured:
        manager.update_user(
            user["roster_id"],
            UserPatch(
                name="競合更新",
                expected_scope_policy_version=SCOPE_POLICY_VERSION,
            ),
            actor="admin@example.com",
        )
    assert captured.value.code == "update_conflict"


def test_label_update_and_delete_require_the_current_revision() -> None:
    manager, directory = service()
    label = manager.create_label(
        LabelCreate(name="重点", color="#386dff"), actor="admin@example.com"
    )

    with pytest.raises(ManagementError) as captured:
        manager.update_label(
            label["label_id"],
            LabelPatch(name="競合", expected_updated_at="stale"),
            actor="admin@example.com",
        )
    assert captured.value.code == "update_conflict"

    current_revision = revision_text(directory.labels[label["label_id"]]["updated_at"])
    updated = manager.update_label(
        label["label_id"],
        LabelPatch(name="更新済み", expected_updated_at=current_revision),
        actor="admin@example.com",
    )
    with pytest.raises(ManagementError) as captured:
        manager.delete_label(
            label["label_id"],
            actor="admin@example.com",
            expected_updated_at=current_revision,
        )
    assert captured.value.code == "update_conflict"

    manager.delete_label(
        label["label_id"],
        actor="admin@example.com",
        expected_updated_at=revision_text(updated["updated_at"]),
    )
    assert label["label_id"] not in directory.labels


def test_verified_chat_identity_is_unique_and_not_a_scope_owner() -> None:
    manager, _ = service()
    first = manager.create_user(
        user_create(name="一人目", email="one@example.com", area="関西", workplace="大阪", role="社員MR", department="DM専任"),
        actor="admin@example.com",
    )
    second = manager.create_user(
        user_create(name="二人目", email="two@example.com", area="九州", workplace="福岡", role="社員MR", department="DM専任"),
        actor="admin@example.com",
    )
    bound = manager.bind_chat_identity(first["roster_id"], chat_user_id="chat-1", user_id="subject-1")
    assert membership_for(
        role=bound["role"], department=bound["department"], is_active=bound["is_active"]
    ) == membership_for(
        role=first["role"], department=first["department"], is_active=first["is_active"]
    )
    with pytest.raises(ValueError, match="already bound"):
        manager.bind_chat_identity(second["roster_id"], chat_user_id="chat-1", user_id="subject-2")

    with pytest.raises(ValueError, match="already bound"):
        manager.bind_chat_identity(second["roster_id"], chat_user_id="chat-2", user_id="subject-1")

    with pytest.raises(ValueError, match="cannot be rebound"):
        manager.bind_chat_identity(first["roster_id"], chat_user_id="chat-1", user_id="subject-new")

def test_edit_or_clear_hire_year_without_overwriting_personnel_role() -> None:
    manager, directory = service()
    user = manager.create_user(user_create(
        name="人事", email="hr@example.com", area="本社", workplace="虎ノ門",
        role="本部メンバー", department="本社（HCS）", hire_year=2016,
    ), actor="admin@example.com")
    assert user["hire_year"] == 2016
    revised = manager.update_user(user["roster_id"], patch_for(user, name="人事更新"), actor="admin@example.com")
    assert revised["hire_year"] == 2016
    cleared = manager.update_user(user["roster_id"], patch_for(revised, hire_year=None), actor="admin@example.com")
    assert cleared["hire_year"] is None
    assert cleared["role"] == "本部メンバー" and directory.audit[-1]["changed_fields"] == ["hire_year"]


def test_admin_cannot_assign_niigata_to_a_different_field_area() -> None:
    manager, _ = service()
    with pytest.raises(ManagementError, match="関東A"):
        manager.create_user(user_create(
            name="検証", email="field@example.com", area="北海道東北", workplace="新　潟",
            role="社員MR", department="MR（HCS）",
        ), actor="admin@example.com")


def test_reused_unbound_email_does_not_overwrite_the_original_archive():
    manager, directory = service()
    fields = dict(name="利用者", email="old@example.com", area="関東A", workplace="新潟支店",
                  role="社員MR", department="MR(DM)")
    original = manager.create_user(user_create(**fields), actor="admin@example.com")
    manager.update_user(original["roster_id"], patch_for(original, email="new@example.com"), actor="admin@example.com")
    fresh = manager.create_user(user_create(**fields), actor="admin@example.com")
    assert original["workplace"] == "新潟"
    assert fresh["roster_id"] != original["roster_id"]
    assert directory.get_user(original["roster_id"])["email"] == "new@example.com"
    assert directory.get_user(fresh["roster_id"])["email"] == "old@example.com"


def test_unknown_field_branch_is_visible_for_repair_and_cannot_be_published() -> None:
    from app.domain.roster_records import read_canonical_roster
    from app.services.user_management import area_key_for

    fields = dict(area="関東A", workplace="新湯", department="MR(DM)")
    with pytest.raises(ManagementError, match="支店"):
        area_key_for(**fields)
    row = read_canonical_roster(dict(roster_id="old", name="利用者", email="old@example.invalid",
                                     area_key="関東A", role="社員MR", is_active=True, **fields))
    assert "unknown_branch" in row.issues and not row.analytics_eligible
    assert row.identity_eligible
    assert area_key_for(area="関東A", workplace=" 新 潟支店 ", department="MR(HCS)") == "関東A"
    assert area_key_for(area="九州", workplace="沖縄支店", department="MR(ブロック)") == "九州"
    assert area_key_for(area="本社", workplace="虎ノ門", department="本社（DM）") == "本社・虎ノ門"
    assert area_key_for(area="東京", workplace="虎ノ門", department="HCS本社") == "本社・虎ノ門"
    assert area_key_for(area="首都圏A", workplace="東京支店", department="MR(DM)") == "首都圏A"
    for department, workplace in (("MR(DM)", "虎ノ門"), ("MR(DM)", "東京"), ("HCS本社", "大阪")):
        with pytest.raises(ManagementError):
            area_key_for(area="東京", workplace=workplace, department=department)
    hq = read_canonical_roster({**row.value, "department": "HCS本社", "role": "本部メンバー",
                                "area": "東京", "area_key": "本社・虎ノ門", "workplace": "虎ノ門"})
    assert hq.value["area"] == "東京" and hq.analytics_eligible and not hq.evaluation.membership.global_enabled
    with pytest.raises(ManagementError, match="支店"):
        area_key_for(area="本社", workplace="虎ノ門", department="MR(DM)")
    invalid_hq = read_canonical_roster({**row.value, "area": "本社", "area_key": "本社・虎ノ門", "workplace": "虎ノ門"})
    assert "unknown_branch" in invalid_hq.issues and not invalid_hq.analytics_eligible


def test_management_roles_exclude_observed_legacy_values_and_require_explicit_repair():
    manager, directory = service()
    fields = dict(name="検証", email="legacy@example.invalid", area="本社", workplace="虎ノ門",
                  role="本部メンバー", department="本社（DM）")
    user = manager.create_user(user_create(**fields), actor="admin@example.com")
    roster_id = user["roster_id"]
    directory.users[roster_id].update(role="本社MR", label_ids=["existing-label"])
    assert manager.metadata()["roles"] == ["社員MR", "コントラクトMR", "本部メンバー"]
    assert manager.list_users()[0]["role"] == "本社MR"
    with pytest.raises(ManagementError, match="役割"):
        manager.update_user(roster_id, patch_for(user, name="変更"), actor="admin@example.com")
    assert directory.users[roster_id]["name"] == "検証"
    updated = manager.update_user(
        roster_id, patch_for(user, role="本部メンバー"), actor="admin@example.com",
    )
    assert updated["role"] == "本部メンバー" and updated["department"] == "DM本社"
    assert updated["label_ids"] == ["existing-label"]


def test_retired_department_can_be_retained_or_left_but_never_newly_assigned():
    manager, directory = service()
    metadata = manager.metadata()
    retired = "セールスマーケ本社"
    assert retired not in metadata["departments"]
    assert retired in metadata["retiredDepartments"]
    fields = dict(name="本部担当", email="hq@example.com", role="本部メンバー",
                  area="本社", workplace="虎ノ門")
    actor = "admin@example.com"
    with pytest.raises(ManagementError, match="新しく選択できません"):
        manager.create_user(user_create(**fields, department="本社（セールスマーケ）"), actor=actor)
    assert not directory.users

    current = manager.create_user(user_create(**fields, department="DM本社"), actor=actor)
    key = current["roster_id"]
    with pytest.raises(ManagementError, match="新しく選択できません"):
        manager.update_user(key, patch_for(current, department=retired), actor=actor)
    directory.users[key]["department"] = "本社（セールスマーケ）"
    retained = manager.update_user(key, patch_for(current, department=retired, name="本部担当 更新"), actor=actor)
    assert retained["department"] == retired
    moved = manager.update_user(key, patch_for(retained, department="DM本社"), actor=actor)
    assert moved["department"] == "DM本社"


def test_metadata_contains_server_verified_scope_choices_for_each_role_and_department():
    manager, _ = service()
    metadata = ManagementMetadataResponse(**manager.metadata(), labelColors=[]).model_dump(mode="json")
    choices = metadata["scopeChoices"]
    assert set(choices) == set(metadata["roles"])
    for role, departments in choices.items():
        assert set(departments) == set(metadata["departments"] + metadata["retiredDepartments"])
        for department, states in departments.items():
            for status, active in (("active", True), ("inactive", False)):
                assert states[status] == manager.scope_preview(role=role, department=department, is_active=active)
