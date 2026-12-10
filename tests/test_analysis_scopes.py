import pytest

from app.domain.analysis_scopes import (
    AnalysisScope,
    Department,
    SCOPE_POLICY_VERSION,
    SUMMARY_ROLES,
    SummaryCohort,
    display_department,
    employment_type,
    evaluate_membership,
    membership_for,
    summary_cohort_matches,
)


def membership(role: str, department: Department, *, is_active: bool = True):
    return membership_for(
        role=role,
        department=department,
        is_active=is_active,
    )


def test_summary_scope_is_owned_by_exact_canonical_role() -> None:
    for role in SUMMARY_ROLES:
        result = membership(role, Department.DM_FIELD)
        assert result.includes(AnalysisScope.GLOBAL)
        assert result.includes(AnalysisScope.USER_MAP)

    for role in ("本部メンバー", "ヘルスケア本社", "本社MR候補"):
        result = membership(role, Department.DM_FIELD)
        assert not result.includes(AnalysisScope.GLOBAL)
        assert result.includes(AnalysisScope.USER_MAP)

    assert SCOPE_POLICY_VERSION == "summary_department_v4"


def test_headquarters_and_admin_never_join_field_summary() -> None:
    contract = membership("コントラクトMR", Department.DM_HQ)
    assert not contract.includes(AnalysisScope.GLOBAL)
    assert contract.includes(AnalysisScope.USER_MAP)

    admin = membership("本社MR", Department.ADMIN)
    assert not admin.includes(AnalysisScope.GLOBAL)
    assert admin.includes(AnalysisScope.USER_MAP)


@pytest.mark.parametrize("department", ["DM専任", "MR(DM)", " ＭＲ（ＤＭ） "])
def test_legacy_department_and_fullwidth_names_select_the_dm_cohort(department: str) -> None:
    row = {"role": "社員MR", "department": department, "is_active": True}
    assert summary_cohort_matches(row)
    assert summary_cohort_matches(row, SummaryCohort.DM)
    assert not summary_cohort_matches(row, SummaryCohort.HCS)


def test_hcs_cohort_requires_active_field_mr_and_never_admits_hq() -> None:
    row = {"role": "社員MR", "department": "MR（HCS）", "is_active": True}
    assert summary_cohort_matches(row, "all")
    assert summary_cohort_matches(row, "hcs")
    assert not summary_cohort_matches(row, "dm")
    for changes in (
        {"is_active": False}, {"is_active": "true"}, {"role": "本部メンバー"},
        {"department": "DM本社"}, {"department": "ヘルスケア本社"},
        {"department": "管理者"},
    ):
        assert not summary_cohort_matches({**row, **changes})
    with pytest.raises(ValueError):
        summary_cohort_matches(row, "other")


def test_inactive_user_is_excluded_from_every_analysis_scope() -> None:
    result = membership("本社MR", Department.DM_FIELD, is_active=False)
    assert not result.includes(AnalysisScope.GLOBAL)
    assert not result.includes(AnalysisScope.USER_MAP)


@pytest.mark.parametrize("role", SUMMARY_ROLES)
def test_block_is_an_independent_field_cohort(role: str) -> None:
    row = {"role": role, "department": "MR（ブロック）", "is_active": True}
    assert summary_cohort_matches(row, "all")
    assert summary_cohort_matches(row, "block")
    assert not summary_cohort_matches(row, "dm")
    assert not summary_cohort_matches(row, "hcs")
    assert membership(role, Department.BLOCK_FIELD).user_map_enabled


def test_new_headquarters_follow_their_distinct_statistics_boundaries() -> None:
    misw = membership("社員MR", Department.MISW_HQ)
    assert not misw.global_enabled
    assert misw.user_map_enabled
    hcs_hq = membership("本部メンバー", Department.HCS_HQ)
    assert not hcs_hq.global_enabled
    assert hcs_hq.user_map_enabled
    sales = membership("本部メンバー", Department.SALES_MARKETING_HQ)
    assert not sales.global_enabled
    assert sales.user_map_enabled


def test_deleted_users_never_gain_membership_from_an_active_flag() -> None:
    result = membership_for(
        role="社員MR", department=Department.BLOCK_FIELD,
        is_active=True, is_deleted=True,
    )
    assert not result.global_enabled
    assert not result.user_map_enabled
    assert not summary_cohort_matches({
        "role": "社員MR", "department": "MR(ブロック)",
        "is_active": True, "is_deleted": True,
    }, "block")


def test_initial_roster_shape_produces_61_80_83_without_count_constants() -> None:
    rows = (
        [("本社MR", Department.DM_FIELD)] * 39
        + [("コントラクトMR", Department.DM_FIELD)] * 22
        + [("本部メンバー", Department.DM_HQ)] * 19
        + [("本部メンバー", Department.ADMIN)] * 3
    )
    memberships = [membership(role, department) for role, department in rows]
    assert sum(item.includes(AnalysisScope.GLOBAL) for item in memberships) == 61
    assert sum(item.includes(AnalysisScope.USER_MAP) for item in memberships) == 83
    assert len(memberships) == 83


def test_monitor_labels_never_change_scope_membership_even_when_named_like_role() -> None:
    baseline = membership_for(
        role="本部メンバー",
        department=Department.DM_HQ,
        is_active=True,
    )
    with_labels = membership_for(
        role="本部メンバー",
        department=Department.DM_HQ,
        is_active=True,
        label_ids=["本社MR", "コントラクトMR"],
    )
    assert with_labels == baseline
    assert not with_labels.includes(AnalysisScope.GLOBAL)


def test_invalid_roster_values_only_close_the_scope_owned_by_that_field() -> None:
    missing_role = evaluate_membership(
        role="",
        department=Department.DM_FIELD,
        is_active=True,
    )
    assert missing_role.issues == ("missing_role",)
    assert not missing_role.membership.includes(AnalysisScope.GLOBAL)
    assert missing_role.membership.includes(AnalysisScope.USER_MAP)

    invalid_department = evaluate_membership(
        role="本社MR",
        department="未知部門",
        is_active=True,
    )
    assert invalid_department.issues == ("invalid_department",)
    assert not invalid_department.membership.includes(AnalysisScope.GLOBAL)
    assert not invalid_department.membership.includes(AnalysisScope.USER_MAP)

def test_public_department_labels_and_employment_remain_separate_from_membership() -> None:
    for raw in ("DM本社", "本社（DM）", "本社(DM)"):
        assert Department(raw) == Department.DM_HQ
        assert display_department(raw) == "本社（DM）"
        assert employment_type("社員MR", raw) == "-"
    assert Department("本社（HCS）") == Department.HCS_HQ
    assert display_department("DM専任") == "MR（DM）"
    assert employment_type("社員MR", "MR(HCS)") == "社員"
    assert employment_type("コントラクトMR", "MR(DM)") == "コントラクト"


def test_historical_field_role_and_unknown_employment_are_distinct_from_headquarters():
    assert employment_type("本社MR", "MR(DM)") == "社員"
    assert employment_type("", "MR(HCS)") == "未設定"
    assert employment_type("未分類", "MR(ブロック)") == "要確認"
    assert employment_type("本社MR", "本社（DM）") == "-"
