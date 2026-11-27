import {
  createManagedLabel,
  createManagedUser,
  deleteManagedLabel,
  deleteManagedUser,
  getHistoryReplays,
  scheduleHistoryReplay,
  getManagedLabels,
  getManagedUsers,
  getManagementMetadata,
  getPersonDataStatus,
  isCancellation,
  previewManagedUserScope,
  resolveManagedIdentity,
  updateManagedLabel,
  updateManagedUser,
} from "../api/client.js";
import {
  managementLabelsModel,
  managementMetadataModel,
  scopePreviewModel,
  managementUsersModel,
} from "../adapters/managementAdapter.js";
import { chips, compareJapaneseNames, escapeHtml, installDialogLifecycle, moduleMessage, setBusy } from "../components/dom.js";
import { bindPagination, bindResponsiveCollection, compareNullable, paginate, paginationMarkup } from "../components/collection.js";
import { displayDepartment } from "../contracts/analysisScopes.js";
import { displayDateTime } from "../viewModels/formatters.js";
import {
  normalizeCanonicalEmail,
  normalizeCanonicalText,
} from "../contracts/canonicalText.js";

const dataStates = {
  unrostered: "未登録", unbound: "未連携", bound: "本人連携済み", identity_conflict: "本人確認の競合",
  unverified: "連携先を確認できません", source_pending: "記録元・公開待ち", used: "公開済み",
  unused_in_period: "連携済み・確認期間内の利用なし", no_confirmed_activity: "利用の有無を確認できません",
  outside_scope: "集計対象外", publication_pending: "公開済み名簿への反映待ち", completed: "補録完了", partial: "一部のみ補録", pending: "補録待ち",
  superseded: "本人情報が変更されたため終了", running: "補録中", disabled: "記録元未接続",
};
const dataStateLabel = (state) => dataStates[state] || "未確認";

function replayReason(code) {
  const names = {
    publication_retry: "集計の書き込みを確認できません。最後に確認できた位置から再試行します",
    awaiting_person_receipt: "個人分の書き込み結果を確認できないため、同じ範囲を再確認します",
    identity_changed: "最新の本人情報を確認して再依頼してください",
    source_retention_unconfirmed: "原ログの保存期間未確認", source_partitions_start_later: "原ログの一部が保存期間外",
    unattributable_or_conflicting_evidence: "帰属不明または矛盾する記録あり",
    classification_or_products_without_evidence: "分類・製品に裏付けのない記録あり",
    latency_or_result_without_telemetry: "応答時間・結果の記録が一部欠落",
    news_actions_without_raw_event: "原ログのないNews操作は復元不可",
    news_measurement_disabled: "Newsの記録元未接続",
    raw_partition_coverage_incomplete: "確認期間に原ログの保存を確認できない日があります",
    delivery_partition_coverage_incomplete: "遅れて届いたログの保存を確認できない期間があります",
    awaiting_published_roster: "変更後の名簿の公開を待っています",
    outside_published_news_scope: "この名簿ではNews集計の対象外です",
    historical_email_ownership_unconfirmed: "旧メールを本人が使用していた期間を確認できません",
    invalid_historical_email: "旧メールの記録に不備があります",
  };
  const match = /^(lcs|misw)_(invalid_firestore_evidence|unavailable_firestore_evidence|firestore_temporarily_unavailable|retry_shorter_date_interval|conversation_payload_budget_exceeded|conversation_read_budget_exceeded)$/.exec(code);
  if (match) {
    const reasons = {
      retry_shorter_date_interval: "記録が多いため、期間を短くして再試行します",
      conversation_payload_budget_exceeded: "短い期間に絞っても書き込み上限を超えた会話があります",
      conversation_read_budget_exceeded: "会話内のメッセージまたは回答試行の件数が読取上限を超えています",
      invalid_firestore_evidence: "一部の会話記録を確認できません",
      unavailable_firestore_evidence: "会話の所有者または原記録を確認できません",
      firestore_temporarily_unavailable: "会話を取得できません。次回の更新で再試行します" };
    return `${match[1] === "lcs" ? "LCS" : "MisW"}：${reasons[match[2]]}`;
  }
  return names[code] || code;
}

function replayText(value) {
  if (!value || typeof value !== "object") return "補録結果なし";
  const from = value.from ? displayDateTime(value.from) : "";
  const through = value.through ? displayDateTime(value.through) : "";
  const finalCount = Number.isInteger(value.canonicalCount);
  const numbers = [["原ログ由来の確定イベント（重複除外）", value.canonicalCount],
    [finalCount ? "会話から復元した確定イベント" : "会話からの補録処理", value.fallbackCount],
    ["原ログの確認件数（処理区間別）", value.rawCount], ["隔離の確認件数", value.quarantinedCount]]
    .filter(([, count]) => Number.isInteger(count)).map(([label, count]) => `${label} ${count}件`);
  const coverage = Number.isFinite(value.rawPartitionCoverage)
    ? `原ログ保存を確認できた期間 ${(value.rawPartitionCoverage * 100).toFixed(1)}%` : "";
  const deliveries = value.deliveryThrough && value.deliveryHorizon
    ? `到着ログを ${displayDateTime(value.deliveryThrough)} まで確認（対象 ${displayDateTime(value.deliveryHorizon)} まで）` : "";
  return [dataStateLabel(value.state), coverage, deliveries, from && through ? `${from} ～ ${through}` : "", ...numbers,
    ...String(value.reason || "").split(", ").filter(Boolean).map(replayReason),
    ...(Array.isArray(value.unavailableFields) ? value.unavailableFields.map(replayReason) : [])].filter(Boolean).join(" / ");
}

const identityReviewReasons = {
  new_email_already_registered: "確認済みの新メールが別の未連携名簿にも登録されています。",
  duplicate_verified_root: "同じ本番スペースに確認済みの会話所有者が複数あります。",
  invalid_verified_root: "本番の確認済み会話所有者に正しいメールまたはログインIDがありません。",
  invalid_identity_metadata: "過去の本人確認記録の形式が正しくありません。該当者の名簿と原記録を確認してください。",
  previous_employee_email: "このメールには別のユーザーの利用履歴があります。",
  duplicate_email: "このメールは別の名簿で使用または予約されています。",
  verified_identity_conflict: "本番の確認済みメール、ログインID、会話所有者が同じ名簿に一致しません。",
  roster_identity_conflict: "同じログインIDまたは会話所有者を複数の名簿が使用しています。",
  multiple_identity_conflicts: "複数の本人確認情報が矛盾しています。関連する名簿と本番の会話所有者を確認してください。",
  user_deleted: "照合中に名簿が削除されました。",
  duplicate_identity: "このログインIDまたは会話所有者を既に別の名簿が使用しています。",
  update_conflict: "名簿が同時に更新されました。次回の更新で再確認します。",
};

function normalizeManagementText(value) {
  return normalizeCanonicalText(value);
}

function normalizeManagementEmail(value) {
  return normalizeCanonicalEmail(value);
}

export class UserManagementPage {
  constructor(root, { rosterId = "", navigate, toast, state, signal, isCurrent, clearManagementRoster, setLeaveGuard }) {
    this.root = root;
    this.rosterId = rosterId;
    this.navigate = navigate;
    this.toast = toast;
    this.signal = signal;
    this.isCurrent = isCurrent;
    this.clearManagementRoster = clearManagementRoster;
    this.setLeaveGuard = setLeaveGuard;
    this.users = [];
    this.labels = [];
    this.metadata = null;
    this.errors = { users: "", labels: "", metadata: "" };
    this.issues = { users: [], labels: [] };
    this.subtab = state.managementSubtab;
    this.userSearch = "";
    this.userStatus = state.managementStatus;
    this.userDepartment = state.managementDepartment;
    this.userRole = state.managementRole;
    this.userLabel = state.managementLabel;
    this.userSort = state.managementSort;
    this.userPage = state.managementPage;
    this.dialogCleanup = null;
    this.releaseLeaveGuard = null;
    this.labelCatalogComplete = false;
    this.labelCatalogUsable = false;
    this.labelRelationIssueCount = 0;
    this.compactCollection = bindResponsiveCollection(this.signal, () => this.renderUserRows());
  }

  async load() {
    this.errors = { users: "", labels: "", metadata: "" };
    this.issues = { users: [], labels: [] };
    this.metadata = null;
    this.labelCatalogComplete = false;
    this.labelCatalogUsable = false;
    this.labelRelationIssueCount = 0;
    setBusy(this.root, true);
    if (!this.root.querySelector("#managementBody")) this.root.innerHTML = `<div class="pageHeading"><div><h2>ユーザー管理</h2></div></div><div id="managementBody">${moduleMessage("読み込み中…", "loading")}</div><div id="drawerHost"></div>`;
    const results = await Promise.allSettled([
      getManagedUsers({ include_inactive: true }, { signal: this.signal }),
      getManagedLabels({ include_inactive: true }, { signal: this.signal }),
      getManagementMetadata({ signal: this.signal }),
    ]);
    if (!this.isCurrent()) return;
    const [usersResult, labelsResult, metadataResult] = results;
    if (usersResult.status === "fulfilled") {
      try {
        const model = managementUsersModel(usersResult.value);
        this.users = model.items;
        this.issues.users = model.issues;
      } catch (error) { this.errors.users = error.message; }
    } else if (!isCancellation(usersResult.reason)) this.errors.users = usersResult.reason.message;
    if (labelsResult.status === "fulfilled") {
      try {
        const model = managementLabelsModel(labelsResult.value);
        this.labels = model.items;
        this.issues.labels = model.issues;
      } catch (error) { this.errors.labels = error.message; }
    } else if (!isCancellation(labelsResult.reason)) this.errors.labels = labelsResult.reason.message;
    if (metadataResult.status === "fulfilled") {
      try { this.metadata = managementMetadataModel(metadataResult.value); }
      catch (error) { this.errors.metadata = error.message; }
    } else if (!isCancellation(metadataResult.reason)) this.errors.metadata = metadataResult.reason.message;
    this.users.forEach((user) => {
      user.scopePolicyVerified = Boolean(
        this.metadata
        && user.scopePolicyVersion === this.metadata.scopePolicyVersion
      );
      if (!user.scopePolicyVerified && !user.rosterIssues.includes("分析対象ポリシーを確認できません")) {
        user.rosterIssues.push("分析対象ポリシーを確認できません");
      }
    });
    this.recomputeLabelCatalogCompleteness();
    if (this.userLabel && !this.labels.some((row) => row.labelId === this.userLabel)) {
      this.userLabel = "";
      this.navigate("management", { managementLabel: "" }, { replace: true, render: false });
    }
    this.render();
    if (this.rosterId && !this.errors.users) {
      const target = this.users.find((row) => row.rosterId === this.rosterId);
      if (target) this.openUser(target);
      else {
        this.toast("編集対象のユーザーが見つかりません。", "error");
        this.clearManagementRoster?.();
      }
    }
    setBusy(this.root, false);
  }

  verifyUserScopes(items) {
    items.forEach((user) => {
      user.scopePolicyVerified = Boolean(
        this.metadata
        && user.scopePolicyVersion === this.metadata.scopePolicyVersion
      );
      if (!user.scopePolicyVerified && !user.rosterIssues.includes("分析対象ポリシーを確認できません")) {
        user.rosterIssues.push("分析対象ポリシーを確認できません");
      }
    });
  }

  recomputeLabelCatalogCompleteness() {
    this.labelCatalogUsable = !this.errors.labels && this.issues.labels.length === 0;
    this.labelCatalogComplete = false;
    this.labelRelationIssueCount = 0;
    if (!this.labelCatalogUsable) return;
    const knownLabels = new Set(this.labels.map((row) => row.labelId));
    const unresolved = this.users.flatMap((user) => user.labelIds.filter((labelId) => !knownLabels.has(labelId)));
    this.labelRelationIssueCount = unresolved.length;
    this.labelCatalogComplete = unresolved.length === 0;
  }

  applyUsersReadback(model) {
    this.users = model.items;
    this.issues.users = model.issues;
    this.errors.users = "";
    this.verifyUserScopes(this.users);
    this.recomputeLabelCatalogCompleteness();
  }

  applyLabelsReadback(model) {
    this.labels = model.items;
    this.issues.labels = model.issues;
    this.errors.labels = "";
    this.recomputeLabelCatalogCompleteness();
  }

  assertSameValues(actual, expected, fields, label) {
    for (const field of fields) {
      if (actual[field] !== expected[field]) throw new Error(`${label}の${field}が保存内容と一致しません。`);
    }
    const actualLabels = [...(actual.labelIds || [])].sort();
    const expectedLabels = [...(expected.labelIds || [])].sort();
    if (JSON.stringify(actualLabels) !== JSON.stringify(expectedLabels)) {
      throw new Error(`${label}の分析ラベルが保存内容と一致しません。`);
    }
  }

  async verifyUserReadback(expected) {
    const raw = await getManagedUsers({ include_inactive: true }, { signal: this.signal });
    if (!raw || !Array.isArray(raw.users)) throw new Error("保存後のユーザー一覧の形式が不正です。");
    let candidates = expected.rosterId
      ? raw.users.filter((row) => row?.rosterId === expected.rosterId)
      : raw.users.filter((row) => normalizeManagementEmail(row?.email) === expected.email);
    if (candidates.length !== 1) throw new Error("保存した対象ユーザーを一意に確認できません。");
    const targetModel = managementUsersModel({ users: candidates });
    if (targetModel.items.length !== 1 || targetModel.issues.length) throw new Error("保存した対象ユーザーの形式が不正です。");
    const target = targetModel.items[0];
    if (expected.rosterId && target.rosterId !== expected.rosterId) throw new Error("保存した対象ユーザーIDが一致しません。");
    if (!target.rosterId || !target.updatedAt) throw new Error("保存した対象ユーザーのIDまたは版を確認できません。");
    if (expected.updatedAt && target.updatedAt !== expected.updatedAt) throw new Error("保存した対象ユーザーの版が一致しません。");
    if (!expected.updatedAt && expected.previousUpdatedAt && target.updatedAt === expected.previousUpdatedAt) {
      throw new Error("保存した対象ユーザーの版が更新されていません。");
    }
    this.assertSameValues(target, expected, [
      "name", "email", "area", "workplace", "role", "department", "team", "mrExperience", "hireYear",
      "isActive", "globalScopeEnabled", "userMapScopeEnabled", "scopePolicyVersion",
    ], "保存したユーザー");
    expected.rosterId = target.rosterId;
    expected.updatedAt = target.updatedAt;
    const allModel = managementUsersModel(raw);
    if (allModel.issues.length) throw new Error("保存後のユーザー一覧に不正な行があり、結果を確定できません。");
    return allModel;
  }

  async verifyLabelReadback(expected) {
    const raw = await getManagedLabels({ include_inactive: true }, { signal: this.signal });
    if (!raw || !Array.isArray(raw.labels)) throw new Error("保存後のラベル一覧の形式が不正です。");
    const candidates = expected.labelId
      ? raw.labels.filter((row) => row?.labelId === expected.labelId)
      : raw.labels.filter((row) => normalizeManagementText(row?.name) === expected.name);
    if (candidates.length !== 1) throw new Error("保存した対象ラベルを一意に確認できません。");
    const targetModel = managementLabelsModel({ labels: candidates });
    if (targetModel.items.length !== 1 || targetModel.issues.length) throw new Error("保存した対象ラベルの形式が不正です。");
    const target = targetModel.items[0];
    if (expected.labelId && target.labelId !== expected.labelId) throw new Error("保存した対象ラベルIDが一致しません。");
    if (!target.labelId || !target.updatedAt) throw new Error("保存した対象ラベルのIDまたは版を確認できません。");
    if (expected.updatedAt && target.updatedAt !== expected.updatedAt) throw new Error("保存した対象ラベルの版が一致しません。");
    if (!expected.updatedAt && expected.previousUpdatedAt && target.updatedAt === expected.previousUpdatedAt) {
      throw new Error("保存した対象ラベルの版が更新されていません。");
    }
    this.assertSameValues(target, expected, ["name", "color", "isActive"], "保存したラベル");
    expected.labelId = target.labelId;
    expected.updatedAt = target.updatedAt;
    const allModel = managementLabelsModel(raw);
    if (allModel.issues.length) throw new Error("保存後のラベル一覧に不正な行があり、結果を確定できません。");
    return allModel;
  }

  async verifyLabelDeletion(labelId) {
    const raw = await getManagedLabels({ include_inactive: true }, { signal: this.signal });
    if (!raw || !Array.isArray(raw.labels)) throw new Error("削除後のラベル一覧の形式が不正です。");
    if (raw.labels.some((row) => row?.labelId === labelId)) throw new Error("削除したラベルが読込結果に残っています。");
    const model = managementLabelsModel(raw);
    if (model.issues.length) throw new Error("削除後のラベル一覧に不正な行があり、結果を確定できません。");
    return model;
  }

  async verifyUserDeletion(expected) {
    const archived = await getManagedUsers({ include_inactive: true, include_deleted: true }, { signal: this.signal });
    if (!archived || !Array.isArray(archived.users)) throw new Error("削除状態を確認する名簿の形式が不正です。");
    const candidates = archived.users.filter((row) => row?.rosterId === expected.rosterId);
    const model = managementUsersModel({ users: candidates }, { includeDeleted: true });
    const target = model.items[0];
    if (candidates.length === 1 && !model.issues.length && target && !target.isDeleted) {
      const error = new Error("確認時点では対象ユーザーは削除されていません。");
      error.code = "user_not_deleted";
      throw error;
    }
    if (candidates.length !== 1 || model.issues.length || !target?.isDeleted || target.isActive || !target.deletedAt || !target.updatedAt) {
      throw new Error("対象ユーザーの削除記録を確認できません。");
    }
    if (expected.updatedAt && target.updatedAt !== expected.updatedAt) throw new Error("削除記録の版が応答と一致しません。");
    const raw = await getManagedUsers({ include_inactive: true }, { signal: this.signal });
    if (!raw || !Array.isArray(raw.users)) throw new Error("削除後のユーザー一覧の形式が不正です。");
    if (raw.users.some((row) => row?.rosterId === expected.rosterId)) throw new Error("対象ユーザーが削除後の一覧に残っています。");
    const remaining = managementUsersModel(raw);
    if (remaining.issues.length) throw new Error("削除後のユーザー一覧を確認できません。");
    return remaining;
  }

  async completeCommittedReadback({ form, lifecycle, errorBox, verify, apply, successMessage, unverifiedMessage = "変更は受付済みですが、保存結果を確認できません。", onUnverified }) {
    const retryId = "committedReadbackRetry";
    const setCommittedState = (message) => {
      lifecycle.setPhase("committed_unverified");
      form.removeAttribute("aria-busy");
      [...form.elements].forEach((element) => { element.disabled = true; });
      errorBox.textContent = message;
      errorBox.hidden = false;
      let retry = form.querySelector(`#${retryId}`);
      if (!retry) {
        retry = document.createElement("button");
        retry.id = retryId;
        retry.type = "button";
        retry.className = "ghostButton";
        retry.textContent = "確認を再試行";
        errorBox.insertAdjacentElement("afterend", retry);
      }
      retry.disabled = false;
      retry.onclick = () => { void attempt(); };
    };
    const attempt = async () => {
      lifecycle.setPhase("committed_unverified");
      form.setAttribute("aria-busy", "true");
      const retry = form.querySelector(`#${retryId}`);
      if (retry) retry.disabled = true;
      try {
        const model = await verify();
        if (!form.isConnected || !this.isCurrent()) return false;
        apply(model);
        lifecycle.setPhase("idle");
        this.closeDrawer();
        this.render();
        this.toast(successMessage, "success");
        return true;
      } catch (error) {
        if (!isCancellation(error) && form.isConnected) {
          setCommittedState(`${unverifiedMessage}${error?.message || "確認を再試行してください。"}`);
          onUnverified?.(error);
          this.toast(unverifiedMessage, "error");
        }
        return false;
      }
    };
    return attempt();
  }

  render() {
    const body = this.root.querySelector("#managementBody");
    if (!body) return;
    body.innerHTML = `
      <div class="managementScopeSummary" aria-label="名簿の分析範囲"><span>名簿 ${this.users.length}名</span><span>有効 ${this.users.filter((row) => row.isActive).length}名</span><span>停用 ${this.users.filter((row) => !row.isActive).length}名</span><span>全体サマリー ${this.users.filter((row) => row.scopePolicyVerified && row.globalScopeEnabled).length}名</span><span>ユーザー分析 ${this.users.filter((row) => row.scopePolicyVerified && row.userMapScopeEnabled).length}名</span><span>要修正 ${this.users.filter((row) => row.rosterIssues.length).length}名</span>${this.users.some((row) => row.identityReview) ? `<span>本人確認待ち ${this.users.filter((row) => row.identityReview).length}名</span>` : ""}</div>
      <div class="subtabs" role="tablist" aria-label="管理対象">
        <button role="tab" aria-selected="${this.subtab === "users"}" data-subtab="users" class="${this.subtab === "users" ? "isActive" : ""}">ユーザー管理 <span>${this.users.length}</span></button>
        <button role="tab" aria-selected="${this.subtab === "labels"}" data-subtab="labels" class="${this.subtab === "labels" ? "isActive" : ""}">ラベル管理 <span>${this.labels.length}</span></button>
      </div>
      <section class="panel" id="managementPanel"></section>`;
    body.querySelectorAll("[data-subtab]").forEach((button) => button.addEventListener("click", () => {
      const closeButton = this.root.querySelector("#closeDrawer");
      if (closeButton) {
        closeButton.click();
        if (this.root.querySelector(".drawer")) return;
      }
      this.subtab = button.dataset.subtab;
      this.navigate("management", { managementSubtab: this.subtab }, { replace: true, render: false });
      this.render();
    }));
    if (this.subtab === "users") this.renderUsers(); else this.renderLabels();
  }

  filteredUsers() {
    const query = this.userSearch.trim().toLocaleLowerCase("ja-JP");
    return this.users.filter((row) => {
      const matchesStatus = this.userStatus === "all" || (this.userStatus === "active" ? row.isActive : !row.isActive);
      const matchesDepartment = !this.userDepartment || row.department === this.userDepartment;
      const matchesRole = !this.userRole || row.role === this.userRole;
      const matchesLabel = !this.userLabel || row.labelIds.includes(this.userLabel);
      const haystack = [row.name, row.email, row.area, row.workplace, row.role, row.department, displayDepartment(row.department), row.team, row.rosterId].join(" ").toLocaleLowerCase("ja-JP");
      return matchesStatus && matchesDepartment && matchesRole && matchesLabel && (!query || haystack.includes(query));
    });
  }

  renderUsers() {
    const panel = this.root.querySelector("#managementPanel");
    if (this.errors.users) {
      panel.innerHTML = `<div class="panelHead"><h3>登録ユーザー</h3></div>${moduleMessage(this.errors.users, "error")}`;
      return;
    }
    panel.innerHTML = `
      <div class="panelHead"><div><h3>登録ユーザー</h3></div><button id="newUser" class="primaryButton" ${this.metadata && this.labelCatalogUsable ? "" : "disabled"}>ユーザーを追加</button></div>
      ${this.errors.metadata ? moduleMessage(`編集用の選択肢を読み込めません: ${this.errors.metadata}`, "error") : ""}
      ${!this.labelCatalogUsable ? moduleMessage(`分析ラベルの台帳を確認できないため、ラベル関係の編集と新規ユーザー登録を停止しています。${this.errors.labels ? ` ${this.errors.labels}` : ""}`, "error") : ""}
      ${this.labelCatalogUsable && this.labelRelationIssueCount ? moduleMessage(`${this.labelRelationIssueCount}件の未解決ラベル関係があります。該当ユーザーを編集して保存すると、存在しないラベル参照だけを削除できます。`, "error") : ""}
      ${this.users.some((row) => row.rosterIssues.length) ? moduleMessage(`${this.users.filter((row) => row.rosterIssues.length).length}件の名簿行に修正が必要です。行は削除せず表示しています。`, "error") : ""}
      <div class="managementFilters collectionToolbar"><label>ユーザー検索<input id="userSearch" type="search" value="${escapeHtml(this.userSearch)}" placeholder="氏名・メール・地域"></label><label>状態<select id="userStatus"><option value="all">すべて</option><option value="active" ${this.userStatus === "active" ? "selected" : ""}>有効</option><option value="inactive" ${this.userStatus === "inactive" ? "selected" : ""}>停用</option></select></label><label>役割<select id="userRole"><option value="">すべて</option>${(this.metadata?.roles || []).map((value) => `<option value="${escapeHtml(value)}" ${this.userRole === value ? "selected" : ""}>${escapeHtml(value)}</option>`).join("")}</select></label><label>部門<select id="userDepartment"><option value="">すべて</option>${(this.metadata?.departments || []).map((value) => `<option value="${escapeHtml(value)}" ${this.userDepartment === value ? "selected" : ""}>${escapeHtml(displayDepartment(value))}</option>`).join("")}</select></label><label>分析ラベル<select id="userLabel"><option value="">すべて</option>${this.labels.map((row) => `<option value="${escapeHtml(row.labelId)}" ${this.userLabel === row.labelId ? "selected" : ""}>${escapeHtml(row.name)}</option>`).join("")}</select></label><label>並び順<select id="userSort"><option value="name_asc" ${this.userSort === "name_asc" ? "selected" : ""}>社員名順</option><option value="updated_desc" ${this.userSort === "updated_desc" ? "selected" : ""}>更新が新しい順</option><option value="area_asc" ${this.userSort === "area_asc" ? "selected" : ""}>地域順</option></select></label></div>
      <details id="personDataDiagnostics"><summary>利用ログの連携状況</summary>
        <button type="button" class="ghostButton" id="loadPersonDataStatus">本番の記録元と名簿を照合</button>
        <div id="personDataResult" role="status"></div></details>
      <div id="managementUserResults"></div>`;
    panel.querySelector("#loadPersonDataStatus").addEventListener("click", async (event) => {
      const button = event.currentTarget;
      const target = panel.querySelector("#personDataResult");
      button.disabled = true;
      target.textContent = "本番の本人確認情報・公開済みログを照合しています。";
      try {
        const result = await getPersonDataStatus({ signal: this.signal });
        const through = result.publishedThrough;
        const activity = (data) => Object.entries(data).map(([space, row]) =>
          `${space === "unattributed" ? "BU未確認" : space.toUpperCase()}: ${dataStateLabel(row.state)}${row.state === "used" ? `（${row.publishedEvents}ログ）` : ""}`);
        const rows = result.people.map((person) => {
          const status = [...activity(person.activity), ...(person.spaces || [])].map(escapeHtml).join("<br>");
          return `<tr><td>${escapeHtml(person.email)}<small>${escapeHtml(person.rosterId || "未登録")}</small></td>
            <td>${escapeHtml(dataStateLabel(person.identity))}</td><td>${status}</td><td>
            ${person.replayPending ? "補録待ち<br>" : ""}問答: ${escapeHtml(replayText(person.replay.chat))}<br>
            News: ${escapeHtml(replayText(person.replay.news))}</td></tr>`;
        });
        target.innerHTML = `<p>公開済み期間の終了時刻　問答 ${escapeHtml(through.chat ? displayDateTime(through.chat) : "未確認")}　News ${escapeHtml(through.news ? displayDateTime(through.news) : "未確認")}</p>
          <div class="tableScroll"><table><thead><tr><th>メール・ユーザー番号</th><th>本人確認</th><th>記録元別の利用</th><th>過去の履歴</th></tr></thead><tbody>${rows.join("")}</tbody></table></div>`;
      } catch (error) {
        if (!isCancellation(error)) target.textContent = error?.message || "利用ログの連携状況を確認できません。";
      } finally {
        button.disabled = false;
      }
    });
    panel.querySelector("#newUser")?.addEventListener("click", () => this.openUser(null));
    panel.querySelector("#userSearch").addEventListener("input", (event) => this.updateUserCollection({ search: event.target.value, page: 1 }));
    panel.querySelector("#userStatus").addEventListener("change", (event) => this.updateUserCollection({ status: event.target.value, page: 1 }));
    panel.querySelector("#userRole").addEventListener("change", (event) => this.updateUserCollection({ role: event.target.value, page: 1 }));
    panel.querySelector("#userDepartment").addEventListener("change", (event) => this.updateUserCollection({ department: event.target.value, page: 1 }));
    panel.querySelector("#userLabel").addEventListener("change", (event) => this.updateUserCollection({ label: event.target.value, page: 1 }));
    panel.querySelector("#userSort").addEventListener("change", (event) => this.updateUserCollection({ sort: event.target.value, page: 1 }));
    this.renderUserRows();
  }

  updateUserCollection({ search = this.userSearch, status = this.userStatus, role = this.userRole, department = this.userDepartment, label = this.userLabel, sort = this.userSort, page = this.userPage }) {
    this.userSearch = search;
    this.userStatus = status;
    this.userRole = role;
    this.userDepartment = department;
    this.userLabel = label;
    this.userSort = sort;
    this.userPage = page;
    this.navigate("management", { managementStatus: status, managementRole: role, managementDepartment: department, managementLabel: label, managementSort: sort, managementPage: page }, { replace: true, render: false });
    this.renderUserRows();
  }

  clearRestoredSearch() {
    this.userSearch = "";
    const input = this.root.querySelector("#userSearch");
    if (input) input.value = "";
    this.renderUserRows();
  }

  renderUserRows() {
    const target = this.root.querySelector("#managementUserResults");
    if (!target) return;
    const labelMap = new Map(this.labels.map((row) => [row.labelId, row]));
    const labelFor = (id) => labelMap.get(id) || { labelId: id, name: `未解決: ${id}`, color: "#5f6285" };
    const rows = this.filteredUsers();
    const sorters = {
      name_asc: (a, b) => compareJapaneseNames(a.name, b.name) || compareJapaneseNames(a.email, b.email),
      updated_desc: (a, b) => compareNullable(a.updatedAt, b.updatedAt),
      area_asc: (a, b) => compareNullable(`${a.area} ${a.name}`, `${b.area} ${b.name}`, "asc"),
    };
    rows.sort(sorters[this.userSort] || sorters.name_asc);
    const page = paginate(rows, this.userPage, this.compactCollection.matches ? 8 : 20);
    if (page.page !== this.userPage) {
      this.userPage = page.page;
      this.navigate("management", { managementPage: page.page }, { replace: true, render: false });
    }
    const scopeText = (row) => !row.scopePolicyVerified ? "対象判定未確認" : row.globalScopeEnabled ? "全体サマリー・ユーザー分析" : row.userMapScopeEnabled ? "ユーザー分析のみ" : "管理のみ";
    const issueText = (row) => row.rosterIssues.length ? `<small class="rowIssue">要修正: ${escapeHtml(row.rosterIssues.join(", "))}</small>` : "";
    const tableRows = page.items.map((row) => `<tr class="${row.isActive ? "" : "isInactive"}"><td><strong>${escapeHtml(row.name)}</strong><small>${escapeHtml(row.email)}</small><small>${escapeHtml(row.rosterId)}</small>${issueText(row)}</td><td>${escapeHtml(row.area)}<small>${escapeHtml(row.workplace)}</small></td><td>${escapeHtml(row.role || "未設定")}<small>${escapeHtml(displayDepartment(row.department) || "未設定")}</small>${row.department === "MR(HCS)" ? `<small>チーム: ${escapeHtml(row.team || "未設定")}</small>` : ""}</td><td>${row.labelIds.length ? `<div class="chips">${chips(row.labelIds.map(labelFor))}</div>` : ""}</td><td><span class="scopeBadge">${scopeText(row)}</span></td><td><span class="statusBadge ${row.isActive ? "active" : "inactive"}">${row.isActive ? "有効" : "停用"}</span></td><td>${displayDateTime(row.updatedAt)}</td><td><button class="linkButton" data-edit-user="${escapeHtml(row.rosterId)}" ${row.rosterId && this.metadata ? "" : "disabled"}>編集</button></td></tr>`).join("");
    const cards = page.items.map((row) => `<article class="userCard managementCard"><header><div><strong>${escapeHtml(row.name)}</strong><small>${escapeHtml(row.email)}</small><small>${escapeHtml(row.rosterId)}</small>${issueText(row)}</div><span class="statusBadge ${row.isActive ? "active" : "inactive"}">${row.isActive ? "有効" : "停用"}</span></header><dl><div><dt>地域</dt><dd>${escapeHtml(row.area)}・${escapeHtml(row.workplace)}</dd></div><div><dt>役割・部門</dt><dd>${escapeHtml(row.role || "未設定")}・${escapeHtml(displayDepartment(row.department) || "未設定")}</dd></div>${row.department === "MR(HCS)" ? `<div><dt>チーム</dt><dd>${escapeHtml(row.team || "未設定")}</dd></div>` : ""}<div><dt>分析範囲</dt><dd>${scopeText(row)}</dd></div><div><dt>分析ラベル</dt><dd>${row.labelIds.length ? `<span class="chips">${chips(row.labelIds.map(labelFor))}</span>` : "なし"}</dd></div></dl><button class="linkButton" data-edit-user="${escapeHtml(row.rosterId)}" ${row.rosterId && this.metadata ? "" : "disabled"}>編集</button></article>`).join("");
    target.innerHTML = page.total ? `<div class="desktopTable"><div class="tableScroll" tabindex="0" aria-label="管理ユーザー一覧"><table><caption>Monitorに登録されたユーザー</caption><thead><tr><th>社員名 / メール</th><th>地域・勤務地</th><th>役割・部門</th><th>ラベル</th><th>分析範囲</th><th>状態</th><th>最終更新</th><th></th></tr></thead><tbody>${tableRows}</tbody></table></div></div><div class="mobileCards">${cards}</div>${paginationMarkup(page)}` : moduleMessage("条件に一致するユーザーはいません。", "empty");
    target.querySelectorAll("[data-edit-user]").forEach((button) => button.addEventListener("click", () => this.openUser(this.users.find((row) => row.rosterId === button.dataset.editUser))));
    bindPagination(target, page, (next) => this.updateUserCollection({ page: next }));
  }

  closeDrawer() {
    this.dialogCleanup?.();
    this.dialogCleanup = null;
    this.releaseLeaveGuard?.();
    this.releaseLeaveGuard = null;
    this.root.querySelector("#drawerHost")?.replaceChildren();
    this.rosterId = "";
    this.clearManagementRoster?.();
  }

  installDrawer(form, initialFocus) {
    let cleanValue = JSON.stringify([...new FormData(form).entries()]);
    let phase = "idle";
    const dirty = () => cleanValue !== JSON.stringify([...new FormData(form).entries()]);
    this.releaseLeaveGuard?.();
    this.releaseLeaveGuard = this.setLeaveGuard?.(() => ({ dirty: dirty(), phase })) || null;
    const close = () => {
      if (phase === "saving" || phase === "deleting" || phase === "committed_unverified") {
        this.toast(
          phase === "committed_unverified"
            ? "変更は受付済みですが、保存結果を確認できていません。確認が完了するまで編集画面を閉じられません。"
            : phase === "deleting"
            ? "削除結果を確認中です。完了するまで編集画面を閉じられません。"
            : "保存結果を確認中です。完了するまで編集画面を閉じられません。",
          "error",
        );
        return;
      }
      if (dirty() && !window.confirm("保存していない変更を破棄しますか？")) return;
      cleanValue = JSON.stringify([...new FormData(form).entries()]);
      this.closeDrawer();
    };
    this.dialogCleanup = installDialogLifecycle(form.closest("[role=dialog]"), { onClose: close, initialFocus });
    return {
      close,
      markClean: () => { cleanValue = JSON.stringify([...new FormData(form).entries()]); },
      setPhase: (nextPhase) => { phase = nextPhase; },
      getPhase: () => phase,
    };
  }

  bindHistoryReplays(panel, rosterId) {
    const field = (id) => panel.querySelector("#" + id);
    const notice = field("replayNotice"), rows = field("replayRequests");
    const send = field("submitReplay"), refresh = field("refreshReplays");
    const signal = this.signal;
    const more = field("moreReplays");
    let attempt, cursor, busy = false;
    async function load(append = false) {
      const model = await getHistoryReplays(rosterId, { params: append ? {before: cursor} : {}, signal });
      if (!panel.isConnected) return;
      if (!Array.isArray(model?.requests)) throw new Error("依頼一覧を確認できません。");
      const items = model.requests.map((entry) => {
        const li = document.createElement("li");
        const progress = entry.progress?.state ? replayText(entry.progress) : dataStateLabel(entry.state);
        li.textContent = `${entry.source === "news" ? "News" : "問答"}　${entry.startDate} ～ ${entry.endDate}　${progress}`;
        return li;
      });
      if (append) rows.append(...items);
      else rows.replaceChildren(...items);
      cursor = model.nextCursor;
      more.hidden = !cursor;
      if (!rows.children.length) rows.textContent = "依頼はありません。";
    }
    async function run(action) {
      if (busy) return;
      busy = send.disabled = refresh.disabled = more.disabled = true;
      notice.textContent = "";
      try { await action(); }
      catch (error) { if (panel.isConnected && !isCancellation(error)) notice.textContent = error.message; }
      finally { busy = send.disabled = refresh.disabled = more.disabled = false; }
    }
    panel.addEventListener("toggle", () => { if (panel.open) void run(load); });
    refresh.addEventListener("click", () => void run(load));
    more.addEventListener("click", () => void run(() => load(true)));
    send.addEventListener("click", () => void run(async () => {
      const source = field("replaySource").value;
      const startDate = field("replayStartDate").value, endDate = field("replayEndDate").value;
      if (!startDate || !endDate || startDate > endDate) throw new Error("開始日と終了日を確認してください。");
      const key = [source, startDate, endDate].join("|");
      if (!attempt || attempt.key !== key) attempt = { key, id: crypto.randomUUID() };
      const result = await scheduleHistoryReplay(rosterId, { source, startDate, endDate, requestId: attempt.id }, { signal });
      if (result?.requestId !== attempt.id || result?.rosterId !== rosterId) throw new Error("再集計依頼の受付結果を確認できません。");
      attempt = null;
      await load();
      notice.textContent = "再集計を受け付けました。進捗は依頼一覧で確認できます。";
    }));
  }

  openUser(user) {
    if (user === undefined || !this.metadata) return;
    this.dialogCleanup?.();
    this.releaseLeaveGuard?.();
    this.releaseLeaveGuard = null;
    const host = this.root.querySelector("#drawerHost");
    const isNew = !user;
    const review = user?.identityReview;
    const duplicate = review?.code === "new_email_already_registered" && user.identityBound && review.relatedRosterIds.length === 1
      ? this.users.find((row) => row.rosterId === review.relatedRosterIds[0] && !row.identityBound)
      : null;
    const selectedLabels = new Set(user?.labelIds || []);
    const knownLabelIds = new Set(this.labels.map((row) => row.labelId));
    const danglingLabelIds = [...selectedLabels].filter((labelId) => !knownLabelIds.has(labelId));
    const labelChoices = this.labels.filter((row) => row.isActive || selectedLabels.has(row.labelId));
    const roleChoices = [...new Set([...(this.metadata.roles || []), ...(user?.role ? [user.role] : [])])];
    const labelEditingEnabled = this.labelCatalogUsable;
    const areaNeedsRepair = !isNew && !this.metadata.areas.includes(user?.area);
    const roleNeedsRepair = !isNew && !String(user?.role || "").trim();
    const departmentNeedsRepair = !isNew && !this.metadata.departments.includes(user?.department);
    const repairOption = (field, value) => `<option value="" selected disabled>要修正: ${field}${value ? `（現在値: ${escapeHtml(value)}）` : "（未設定）"}</option>`;
    const areaOptions = `${areaNeedsRepair ? repairOption("エリア", user?.area) : ""}${this.metadata.areas.map((value) => `<option value="${escapeHtml(value)}" ${user?.area === value ? "selected" : ""}>${escapeHtml(value)}</option>`).join("")}`;
    const roleOptions = `${roleNeedsRepair ? repairOption("役割", user?.role) : ""}${roleChoices.map((value) => `<option value="${escapeHtml(value)}" ${user?.role === value ? "selected" : ""}>${escapeHtml(value)}</option>`).join("")}`;
    const departmentOptions = `${departmentNeedsRepair ? repairOption("部門", user?.department) : ""}${this.metadata.departments.map((value) => `<option value="${escapeHtml(value)}" ${user?.department === value ? "selected" : ""}>${escapeHtml(displayDepartment(value))}</option>`).join("")}`;
    host.innerHTML = `<div class="drawerBackdrop"><aside class="drawer" role="dialog" aria-modal="true" aria-labelledby="userDrawerTitle"><div class="drawerHead"><div><p class="eyebrow">${isNew ? "新規登録" : "名簿編集"}</p><h3 id="userDrawerTitle">${isNew ? "ユーザーを追加" : escapeHtml(user.name)}</h3></div><button id="closeDrawer" type="button" class="iconButton" aria-label="編集画面を閉じる">×</button></div><form id="userForm" class="formGrid">
      ${isNew ? "" : `<label>ユーザー番号<input id="rosterNumber" readonly value="${escapeHtml(user.rosterId)}"></label><button type="button" class="ghostButton" id="copyRosterNumber">ユーザー番号をコピー</button>`}
      ${review ? `<section role="status"><strong>本人確認待ち</strong><p>${escapeHtml(identityReviewReasons[review.code] || "本番のログイン情報と名簿の対応を確認してください。")} 確認開始 ${escapeHtml(displayDateTime(review.detectedAt))}</p>${review.verifiedEmail ? `<p>確認済みメール ${escapeHtml(review.verifiedEmail)}</p>` : ""}${review.relatedRosterIds.length ? `<p>関連するユーザー番号 ${review.relatedRosterIds.map(escapeHtml).join("、")}</p>` : ""}${duplicate ? '<button type="button" class="ghostButton" id="resolveIdentity">未連携の重複名簿をこのユーザーに統合</button>' : ""}</section>` : ""}
      ${user?.replayPending ? '<p class="fieldNote">過去の履歴は再集計待ちです。</p>' : ""}
      <label>社員名<input name="name" required maxlength="120" value="${escapeHtml(user?.name || "")}"></label>
      <label>メール<input name="email" type="email" required ${user?.identityBound ? "readonly aria-describedby=boundEmailNote" : ""} value="${escapeHtml(user?.email || "")}"></label>
      ${user?.identityBound ? '<p id="boundEmailNote" class="fieldNote">メール変更は本番の本人確認情報と照合し、元のユーザー番号に反映します。</p>' : ""}
      <label>エリア<select name="area" required>${areaOptions}</select></label>
      <label>勤務地<input name="workplace" list="workplaceOptions" required maxlength="80" value="${escapeHtml(user?.workplace || "")}"><datalist id="workplaceOptions">${this.metadata.workplaces.map((value) => `<option value="${escapeHtml(value)}"></option>`).join("")}</datalist></label>
      <label>役割<select name="role" required>${roleOptions}</select></label>
      <label>部門<select name="department" required>${departmentOptions}</select></label>
      <label>チーム<input name="team" maxlength="120" value="${escapeHtml(user?.team || "")}" aria-describedby="teamNote"><small id="teamNote" class="fieldNote">MR(HCS)の場合に入力できます（任意）。</small></label>
      <label>雇用区分<output id="employmentType">${escapeHtml(user?.employmentType || "-")}</output></label>
      <label>入社年度<input name="hire_year" type="number" min="1000" max="9999" step="1" value="${escapeHtml(String(user?.hireYear ?? ""))}"></label>
      <label>MR経験<input name="mr_experience" maxlength="80" value="${escapeHtml(user?.mrExperience || "-")}"></label>
      <fieldset ${labelEditingEnabled ? "" : "disabled"}><legend>分析ラベル</legend><div class="labelChoices">${labelChoices.map((row) => `<label><input type="checkbox" name="label" value="${escapeHtml(row.labelId)}" ${selectedLabels.has(row.labelId) ? "checked" : ""} ${row.isActive ? "" : "disabled"}><span style="--chip:${escapeHtml(row.color)}">${escapeHtml(row.name)}${row.isActive ? "" : "（停用・保持）"}</span></label>`).join("") || '<span class="muted">利用可能な分析ラベルはありません</span>'}</div>${!labelEditingEnabled ? '<p class="fieldNote">ラベル台帳を確認できないため、現在の関係を変更せず保存します。</p>' : danglingLabelIds.length ? `<p class="fieldNote">存在しないラベル参照（${escapeHtml(danglingLabelIds.join("、"))}）は、このユーザーを保存すると削除されます。</p>` : ""}</fieldset>
      ${isNew ? '<label class="switchRow"><input name="is_active" type="checkbox" checked>登録時から有効</label>' : `<label class="switchRow"><input name="is_active" type="checkbox" ${user.isActive ? "checked" : ""}>このユーザーを有効にする</label>`}
      <p class="scopeImpact" id="scopeImpact" role="status"></p><p class="formError" id="userFormError" role="alert" hidden></p>
      <div class="formActions">${!isNew ? `<button type="button" class="dangerButton deleteUserEntry" id="deleteUser" ${user.rosterId && user.updatedAt ? "" : "disabled"}>ユーザーを削除</button>` : ""}<button type="button" class="ghostButton" id="cancelUser">キャンセル</button><button type="submit" class="primaryButton" disabled>保存</button></div>
    </form>${isNew ? "" : `<details id="historyReplays"><summary>期間を指定して履歴を再集計</summary>
      <label>対象<select id="replaySource"><option value="chat">問答</option><option value="news">News</option></select></label>
      <label>開始日（日本時間）<input type="date" id="replayStartDate"></label>
      <label>終了日（日本時間）<input type="date" id="replayEndDate"></label>
      <button type="button" class="primaryButton" id="submitReplay">指定期間を再集計</button>
      <button type="button" class="ghostButton" id="refreshReplays">依頼一覧を更新</button>
      <p id="replayNotice" role="status"></p><ul id="replayRequests" aria-label="再集計依頼"></ul>
      <button type="button" class="ghostButton" hidden id="moreReplays">以前の依頼を表示</button></details>`}
    </aside></div>`;
    const form = host.querySelector("#userForm");
    if (user) this.bindHistoryReplays(host.querySelector("#historyReplays"), user.rosterId);
    host.querySelector("#copyRosterNumber")?.addEventListener("click", async () => {
      const input = form.querySelector("#rosterNumber");
      try {
        await navigator.clipboard.writeText(input.value);
        this.toast("ユーザー番号をコピーしました");
      } catch {
        input.focus();
        input.select();
        this.toast("ユーザー番号を選択しました。コピー操作で取得できます。");
      }
    });
    const lifecycle = this.installDrawer(form, form.elements.name);
    host.querySelector("#resolveIdentity")?.addEventListener("click", async (event) => {
      if (lifecycle.getPhase() !== "idle" || !duplicate) return;
      if (!window.confirm(`元のユーザー番号 ${user.rosterId} を保持し、${duplicate.name}（${duplicate.email}、${duplicate.rosterId}）の未連携名簿を統合します。編集中の他の項目は保存されません。続行しますか？`)) return;
      const button = event.currentTarget;
      button.disabled = true;
      lifecycle.setPhase("saving");
      const verify = async () => {
        const raw = await getManagedUsers({ include_inactive: true }, { signal: this.signal });
        const model = managementUsersModel(raw);
        const current = model.items.find((row) => row.rosterId === user.rosterId);
        if (!current || current.email !== review.verifiedEmail || current.identityReview ||
            !current.replayPending || model.items.some((row) => row.rosterId === duplicate.rosterId)) {
          throw new Error("元のユーザーと重複名簿の統合結果を確認できません。");
        }
        return model;
      };
      try {
        await resolveManagedIdentity(user.rosterId, { expected_updated_at: user.updatedAt,
          expected_scope_policy_version: user.scopePolicyVersion, duplicate_roster_id: duplicate.rosterId,
          duplicate_updated_at: duplicate.updatedAt }, { signal: this.signal });
      } catch (error) {
        if (isCancellation(error)) return;
        if (error.status >= 400 && error.status < 500 && error.status !== 408 && error.code !== "readback_conflict") {
          lifecycle.setPhase("idle");
          button.disabled = false;
          this.toast(error.message, "error");
          return;
        }
      }
      lifecycle.markClean();
      await this.completeCommittedReadback({ form, lifecycle, errorBox: form.querySelector("#userFormError"),
        verify, apply: (model) => this.applyUsersReadback(model),
        successMessage: "元のユーザー番号に統合しました。履歴の再集計は待機中です。",
        unverifiedMessage: "統合結果を確認できません。再送せずに読込結果を再確認してください。" });
    });
    const submitButton = form.querySelector('[type="submit"]');
    const updateDepartmentFields = () => {
      const department = form.elements.department.value;
      const isMr = ["MR(DM)", "MR(HCS)", "MR(ブロック)"].includes(department);
      const locations = isMr ? Object.keys(this.metadata.branchAreas) : this.metadata.workplaces;
      form.querySelector("#workplaceOptions").replaceChildren(...locations.map((value) => new Option(value)));
      const role = form.elements.role.value;
      form.querySelector("#employmentType").textContent = !isMr ? "-"
        : ["社員MR", "本社MR"].includes(role) ? "社員" : role === "コントラクトMR" ? "コントラクト" : role ? "要確認" : "未設定";
      form.elements.team.disabled = department !== "MR(HCS)";
      if (department !== "MR(HCS)") form.elements.team.value = "";
      form.elements.mr_experience.disabled = !isMr;
      if (this.metadata.departments.includes(department) && !isMr) form.elements.mr_experience.value = "-";
    };
    let previewGeneration = 0;
    let scopePreviewVerified = false;
    let verifiedScopePreview = null;
    let verifiedScopeInput = "";
    const scopeInput = () => ({
      role: form.elements.role.value,
      department: form.elements.department.value,
      is_active: form.elements.is_active.checked,
    });
    const scopeInputKey = () => JSON.stringify(scopeInput());
    const workplaceIssue = () => {
      const { department, area, workplace } = form.elements;
      const office = normalizeManagementText(workplace.value).replace(/\s/g, "").replace(/支店$/, "");
      const field = ["MR(DM)", "MR(HCS)", "MR(ブロック)"].includes(department.value);
      if (area.value === "本社" && !field) return office === "虎ノ門" ? "" : "本社の勤務地（虎ノ門）";
      if (!field) return "";
      const expected = this.metadata.branchAreas[office];
      return expected === area.value ? "" : "勤務地（管理対象の支店とエリア）";
    };
    const repairFields = () => [
      this.metadata.areas.includes(form.elements.area.value) ? "" : "エリア",
      workplaceIssue(),
      String(form.elements.role.value || "").trim() ? "" : "役割",
      this.metadata.departments.includes(form.elements.department.value) ? "" : "部門",
    ].filter(Boolean);
    const updateScopeImpact = async () => {
      const generation = ++previewGeneration;
      const target = form.querySelector("#scopeImpact");
      scopePreviewVerified = false;
      verifiedScopePreview = null;
      verifiedScopeInput = "";
      submitButton.disabled = true;
      const unresolvedFields = repairFields();
      if (unresolvedFields.length) {
        target.textContent = `要修正: ${unresolvedFields.join("・")}を選択してください。選択するまで保存できません。`;
        return;
      }
      target.textContent = "保存後の分析対象を確認中です。";
      try {
        const input = scopeInput();
        const inputKey = JSON.stringify(input);
        const preview = scopePreviewModel(
          await previewManagedUserScope(input, { signal: this.signal }),
          this.metadata.scopePolicyVersion,
        );
        if (!form.isConnected || generation !== previewGeneration) return;
        scopePreviewVerified = true;
        verifiedScopePreview = preview;
        verifiedScopeInput = inputKey;
        submitButton.disabled = false;
        target.textContent = preview.globalScopeEnabled
          ? "保存後: 全体サマリーとユーザー分析の両方に含まれます。"
          : preview.userMapScopeEnabled
            ? "保存後: ユーザー分析に含まれ、全体サマリーには含まれません。"
            : "保存後: ユーザー管理だけに表示され、分析対象には含まれません。";
      } catch (error) {
        if (!isCancellation(error) && form.isConnected && generation === previewGeneration) {
          scopePreviewVerified = false;
          submitButton.disabled = true;
          target.textContent = error?.message || "分析対象を確認できません。";
        }
      }
    };
    const updateHeadquarters = () => {
      if (form.elements.area.value === "本社") form.elements.workplace.value = "虎ノ門";
    };
    updateDepartmentFields();
    if (isNew) updateHeadquarters();
    lifecycle.markClean();
    updateScopeImpact();
    form.elements.role.addEventListener("change", () => { updateDepartmentFields(); updateScopeImpact(); });
    form.elements.department.addEventListener("change", () => { updateDepartmentFields(); updateScopeImpact(); });
    form.elements.area.addEventListener("change", () => { updateHeadquarters(); updateScopeImpact(); });
    form.elements.workplace.addEventListener("change", () => {
      const office = normalizeManagementText(form.elements.workplace.value).replace(/\s/g, "").replace(/支店$/, "");
      if (Object.hasOwn(this.metadata.branchAreas, office)) {
        form.elements.workplace.value = office;
        form.elements.area.value = this.metadata.branchAreas[office];
      }
      updateScopeImpact();
    });
    form.elements.is_active.addEventListener("change", updateScopeImpact);
    host.querySelector("#closeDrawer").addEventListener("click", lifecycle.close);
    host.querySelector("#cancelUser").addEventListener("click", lifecycle.close);
    host.querySelector("#deleteUser")?.addEventListener("click", () => {
      if (lifecycle.getPhase() !== "idle") return;
      lifecycle.close();
      if (!form.isConnected) this.openUserDeletion(user);
    });
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (lifecycle.getPhase() !== "idle") return;
      const submit = submitButton;
      const errorBox = form.querySelector("#userFormError");
      if (!scopePreviewVerified || !verifiedScopePreview || verifiedScopeInput !== scopeInputKey() || repairFields().length) {
        errorBox.textContent = repairFields().length
          ? "要修正の名簿項目を選択するまで保存できません。"
          : "分析対象の確認が完了していないため保存できません。";
        errorBox.hidden = false;
        submit.disabled = true;
        return;
      }
      submit.disabled = true;
      form.setAttribute("aria-busy", "true");
      lifecycle.setPhase("saving");
      errorBox.hidden = true;
      const data = new FormData(form);
      const fields = {
        name: data.get("name"), email: data.get("email"), area: data.get("area"),
        workplace: this.metadata.workplaces.find((value) => value === normalizeManagementText(data.get("workplace")).replace(/\s/g, "")) || data.get("workplace"),
        role: data.get("role"), department: data.get("department"), mr_experience: data.get("mr_experience") || "-",
        hire_year: data.get("hire_year") ? Number(data.get("hire_year")) : null,
        team: data.get("department") === "MR(HCS)" ? (data.get("team") || "") : "",
        is_active: data.get("is_active") === "on",
        expected_scope_policy_version: verifiedScopePreview.scopePolicyVersion,
      };
      if (labelEditingEnabled) {
        const preservedInactiveLabelIds = labelChoices
          .filter((row) => !row.isActive && selectedLabels.has(row.labelId))
          .map((row) => row.labelId);
        fields.label_ids = [
          ...new Set([
            ...data.getAll("label"),
            ...preservedInactiveLabelIds,
          ]),
        ];
      }
      const expected = {
        rosterId: isNew ? "" : user.rosterId,
        previousUpdatedAt: user?.updatedAt || "",
        updatedAt: "",
        name: normalizeManagementText(fields.name),
        email: normalizeManagementEmail(fields.email),
        area: normalizeManagementText(fields.area),
        workplace: normalizeManagementText(fields.workplace),
        role: normalizeManagementText(fields.role),
        department: normalizeManagementText(fields.department),
        team: normalizeManagementText(fields.team),
        hireYear: fields.hire_year,
        mrExperience: normalizeManagementText(fields.mr_experience) || "-",
        labelIds: Object.hasOwn(fields, "label_ids") ? [...fields.label_ids] : [...(user?.labelIds || [])],
        isActive: fields.is_active,
        globalScopeEnabled: verifiedScopePreview.globalScopeEnabled,
        userMapScopeEnabled: verifiedScopePreview.userMapScopeEnabled,
        scopePolicyVersion: verifiedScopePreview.scopePolicyVersion,
      };
      let writeSucceeded = false;
      const verifyCommitted = () => this.completeCommittedReadback({
        form,
        lifecycle,
        errorBox,
        verify: () => this.verifyUserReadback(expected),
        apply: (model) => this.applyUsersReadback(model),
        successMessage: "ユーザー情報を保存しました",
      });
      try {
        const saved = isNew
          ? await createManagedUser(fields, { signal: this.signal })
          : await updateManagedUser(user.rosterId, { ...fields, expected_updated_at: user.updatedAt }, { signal: this.signal });
        writeSucceeded = true;
        lifecycle.markClean();
        lifecycle.setPhase("committed_unverified");
        try {
          const responseModel = managementUsersModel({ users: [saved] });
          const responseUser = responseModel.items[0];
          if (!responseUser || responseModel.issues.length) throw new Error("保存応答のユーザー形式が不正です。");
          if (!isNew && responseUser.rosterId !== user.rosterId) throw new Error("保存応答のユーザーIDが一致しません。");
          this.assertSameValues(responseUser, expected, [
            "name", "email", "area", "workplace", "role", "department", "team", "mrExperience", "hireYear",
            "isActive", "globalScopeEnabled", "userMapScopeEnabled", "scopePolicyVersion",
          ], "保存応答");
          expected.rosterId = responseUser.rosterId;
          expected.updatedAt = responseUser.updatedAt;
        } catch (_responseError) {
          // The write may already be committed. Only the canonical GET readback
          // can settle it; never repeat the mutation from this point onward.
        }
        await verifyCommitted();
      } catch (error) {
        if (error?.code === "readback_conflict") {
          writeSucceeded = true;
          lifecycle.markClean();
          lifecycle.setPhase("committed_unverified");
          await verifyCommitted();
        } else if (error?.code === "user_deleted") {
          writeSucceeded = true;
          lifecycle.markClean();
          await this.completeCommittedReadback({
            form, lifecycle, errorBox,
            verify: () => this.verifyUserDeletion({ rosterId: user.rosterId }),
            apply: (model) => this.applyUsersReadback(model),
            successMessage: "対象ユーザーは既に削除されています。最新の一覧に更新しました。",
            unverifiedMessage: "対象ユーザーの削除状態を確認できません。",
          });
        } else if (!isCancellation(error)) {
          if (error?.code === "scope_policy_conflict") {
            scopePreviewVerified = false;
            verifiedScopePreview = null;
            form.querySelector("#scopeImpact").textContent = error.message;
          }
          errorBox.textContent = error.message;
          errorBox.hidden = false;
          this.toast(error.message, "error");
        }
      } finally {
        if (!writeSucceeded) {
          lifecycle.setPhase("idle");
          if (submit.isConnected) submit.disabled = !scopePreviewVerified;
          if (form.isConnected) form.removeAttribute("aria-busy");
        }
      }
    });
  }

  openUserDeletion(user, { notice = "" } = {}) {
    if (!user?.rosterId || !user.updatedAt || !this.metadata) return;
    this.dialogCleanup?.();
    this.releaseLeaveGuard?.();
    const host = this.root.querySelector("#drawerHost");
    host.innerHTML = `<div class="drawerBackdrop"><aside class="drawer" role="dialog" aria-modal="true" aria-labelledby="deleteUserTitle" aria-describedby="deleteUserDescription">
      <div class="drawerHead"><h3 id="deleteUserTitle">ユーザーを削除しますか？</h3><button id="closeDrawer" type="button" class="iconButton" aria-label="削除確認を閉じる">×</button></div>
      <form id="deleteUserForm" class="formGrid">
        <div class="deleteUserIdentity"><strong>${escapeHtml(user.name)}</strong><span>${escapeHtml(user.email)}</span></div>
        <p id="deleteUserDescription" class="fieldNote">Monitorの名簿から削除します。過去の会話・利用ログは保持します。分析への反映は次回データ更新後です。OurA-Naviのログイン権限は変更されません。削除後はこの画面から編集・再有効化できません。</p>
        <p class="fieldNote">一時的にMonitorの分析対象から外す場合は、編集画面で「このユーザーを有効にする」をオフにしてください。停用ユーザーは名簿に残ります。</p>
        <p class="formError" id="deleteUserError" role="alert" ${notice ? "" : "hidden"}>${escapeHtml(notice)}</p>
        <div class="formActions"><button id="cancelDeleteUser" type="button" class="ghostButton">キャンセル</button><button id="confirmDeleteUser" type="submit" class="dangerButton">このユーザーを削除</button></div>
      </form></aside></div>`;
    const form = host.querySelector("#deleteUserForm");
    const confirm = host.querySelector("#confirmDeleteUser");
    const errorBox = host.querySelector("#deleteUserError");
    const lifecycle = this.installDrawer(form, host.querySelector("#cancelDeleteUser"));
    host.querySelector("#closeDrawer").addEventListener("click", lifecycle.close);
    host.querySelector("#cancelDeleteUser").addEventListener("click", lifecycle.close);
    const reload = async () => {
      lifecycle.setPhase("deleting");
      form.setAttribute("aria-busy", "true");
      confirm.disabled = true;
      const retry = host.querySelector("#reloadDeleteUser");
      if (retry) retry.disabled = true;
      try {
        const [raw, metadata] = await Promise.all([
          getManagedUsers({ include_inactive: true }, { signal: this.signal }),
          getManagementMetadata({ signal: this.signal }),
        ]);
        if (!form.isConnected || !this.isCurrent()) return;
        const model = managementUsersModel(raw);
        if (model.issues.length) throw new Error("最新のユーザー一覧を確認できません。");
        this.metadata = managementMetadataModel(metadata);
        this.applyUsersReadback(model);
        const latest = this.users.find((row) => row.rosterId === user.rosterId);
        if (!latest) {
          this.applyUsersReadback(await this.verifyUserDeletion({ rosterId: user.rosterId }));
          if (!form.isConnected || !this.isCurrent()) return;
          lifecycle.setPhase("idle");
          this.closeDrawer();
          this.render();
          this.toast("対象ユーザーは既に削除されています。最新の一覧に更新しました。", "success");
          return;
        }
        this.openUserDeletion(latest, { notice: "最新の内容に更新しました。氏名・メールを確認し、削除する場合はもう一度操作してください。" });
      } catch (error) {
        if (!isCancellation(error) && form.isConnected) {
          errorBox.textContent = `最新の内容を確認できません。${error.message}`;
          errorBox.hidden = false;
          let button = host.querySelector("#reloadDeleteUser");
          if (!button) {
            button = document.createElement("button");
            button.id = "reloadDeleteUser";
            button.type = "button";
            button.className = "ghostButton";
            button.textContent = "最新の内容を読み直す";
            errorBox.insertAdjacentElement("afterend", button);
          }
          button.disabled = false;
          button.onclick = () => { void reload(); };
        }
      } finally {
        if (form.isConnected) {
          lifecycle.setPhase("idle");
          form.removeAttribute("aria-busy");
        }
      }
    };
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (lifecycle.getPhase() !== "idle" || confirm.disabled) return;
      confirm.disabled = true;
      form.setAttribute("aria-busy", "true");
      lifecycle.setPhase("deleting");
      errorBox.hidden = true;
      let committedOrUncertain = false;
      const expected = { rosterId: user.rosterId };
      const offerReturnToList = (error) => {
        if (error?.code !== "user_not_deleted") return;
        let back = form.querySelector("#returnToUserList");
        if (!back) {
          back = document.createElement("button");
          back.id = "returnToUserList";
          back.type = "button";
          back.className = "ghostButton";
          back.textContent = "最新の一覧に戻る";
          errorBox.insertAdjacentElement("afterend", back);
        }
        back.disabled = false;
        back.onclick = async () => {
          back.disabled = true;
          form.setAttribute("aria-busy", "true");
          const retry = form.querySelector("#committedReadbackRetry");
          if (retry) retry.disabled = true;
          try {
            const model = managementUsersModel(await getManagedUsers({ include_inactive: true }, { signal: this.signal }));
            if (!form.isConnected || !this.isCurrent()) return;
            if (model.issues.length) throw new Error("最新のユーザー一覧を確認できません。");
            this.applyUsersReadback(model);
            lifecycle.setPhase("idle");
            this.closeDrawer();
            this.render();
            this.toast("削除完了は確認できていません。最新の一覧を表示しました。", "error");
          } catch (readError) {
            if (!isCancellation(readError) && form.isConnected) {
              errorBox.textContent = `一覧を更新できません。${readError.message}`;
              back.disabled = false;
              if (retry) retry.disabled = false;
            }
          } finally {
            if (form.isConnected) form.removeAttribute("aria-busy");
          }
        };
      };
      const verifyCommitted = (successMessage = "ユーザーを削除しました。分析には次回のデータ更新後に反映されます。") => this.completeCommittedReadback({
        form, lifecycle, errorBox,
        verify: () => this.verifyUserDeletion(expected),
        apply: (model) => this.applyUsersReadback(model),
        successMessage,
        unverifiedMessage: "削除結果を確認できません。削除操作は繰り返さず、確認を再試行してください。",
        onUnverified: offerReturnToList,
      });
      try {
        const saved = await deleteManagedUser(user.rosterId, {
          expected_updated_at: user.updatedAt,
          expected_scope_policy_version: this.metadata.scopePolicyVersion,
        }, { signal: this.signal });
        committedOrUncertain = true;
        lifecycle.markClean();
        const response = managementUsersModel({ users: [saved] }, { includeDeleted: true });
        if (!response.issues.length && response.items[0]?.rosterId === user.rosterId && response.items[0].isDeleted) {
          expected.updatedAt = response.items[0].updatedAt;
        }
        await verifyCommitted();
      } catch (error) {
        if (error?.code === "update_conflict" || error?.code === "scope_policy_conflict") {
          this.toast(error.message, "error");
          await reload();
        } else if (error?.code === "user_deleted") {
          committedOrUncertain = true;
          await verifyCommitted("対象ユーザーは既に削除されています。最新の一覧に更新しました。");
        } else if (committedOrUncertain || error?.code === "readback_conflict" || error?.status >= 500 || error?.status === 408 || error instanceof TypeError || error instanceof SyntaxError) {
          committedOrUncertain = true;
          await verifyCommitted();
        } else if (!isCancellation(error) && form.isConnected) {
          errorBox.textContent = error.message;
          errorBox.hidden = false;
          this.toast(error.message, "error");
        }
      } finally {
        if (!committedOrUncertain && form.isConnected) {
          lifecycle.setPhase("idle");
          if (!host.querySelector("#reloadDeleteUser")) confirm.disabled = false;
          form.removeAttribute("aria-busy");
        }
      }
    });
  }

  renderLabels() {
    const panel = this.root.querySelector("#managementPanel");
    if (this.errors.labels) {
      panel.innerHTML = `<div class="panelHead"><h3>分析ラベル</h3></div>${moduleMessage(this.errors.labels, "error")}`;
      return;
    }
    const hasRepairableConflict = this.labels.some((row) => this.isRepairableLabel(row));
    const catalogIssue = this.issues.labels.length
      ? hasRepairableConflict
        ? moduleMessage("同名として判定されたラベルがあります。対象行は名称の修復だけ可能です。新規追加・削除・色や状態・ユーザーとの関係変更は停止しています。", "error")
        : moduleMessage(`${this.issues.labels.length}件のラベル異常を検出したため、ラベル編集を停止しています。`, "error")
      : "";
    panel.innerHTML = `<div class="panelHead"><div><h3>分析ラベル</h3></div><button id="newLabel" class="primaryButton" ${this.metadata && this.labelCatalogUsable ? "" : "disabled"}>ラベルを追加</button></div>${this.errors.metadata ? moduleMessage(`色の選択肢を読み込めません: ${this.errors.metadata}`, "error") : ""}${catalogIssue}<div class="labelCards">${this.labels.map((row) => `<article class="labelCard ${row.isActive ? "" : "isInactive"}"><span class="labelSwatch" style="--chip:${escapeHtml(row.color)}"></span><div><strong>${escapeHtml(row.name)}</strong><small>${row.usageCount}名で使用 · ${row.isActive ? "有効" : "停用"}</small>${row.labelIssues.length ? `<small>${escapeHtml(row.labelIssues.join(" / "))}</small>` : ""}</div><button data-edit-label="${escapeHtml(row.labelId)}" class="linkButton" ${this.labelCatalogUsable || this.isRepairableLabel(row) ? "" : "disabled"}>${this.isRepairableLabel(row) ? "名称を修復" : "編集"}</button></article>`).join("") || moduleMessage("ラベルはありません")}</div>`;
    panel.querySelector("#newLabel")?.addEventListener("click", () => this.openLabel(null));
    panel.querySelectorAll("[data-edit-label]").forEach((button) => button.addEventListener("click", () => this.openLabel(this.labels.find((row) => row.labelId === button.dataset.editLabel))));
  }

  isRepairableLabel(label) {
    return Boolean(
      label?.labelId
      && Array.isArray(label.labelIssues)
      && label.labelIssues.length === 1
      && label.labelIssues[0] === "duplicate_label_name"
    );
  }

  openLabel(label) {
    const repairMode = !this.labelCatalogUsable && this.isRepairableLabel(label);
    if (!this.metadata || (!this.labelCatalogUsable && !repairMode)) return;
    this.dialogCleanup?.();
    this.releaseLeaveGuard?.();
    this.releaseLeaveGuard = null;
    const host = this.root.querySelector("#drawerHost");
    const isNew = !label;
    const colors = this.metadata.labelColors;
    host.innerHTML = `<div class="drawerBackdrop"><aside class="drawer compact" role="dialog" aria-modal="true" aria-labelledby="labelDrawerTitle"><div class="drawerHead"><h3 id="labelDrawerTitle">${repairMode ? "重複したラベル名を修復" : isNew ? "ラベルを追加" : "ラベルを編集"}</h3><button id="closeDrawer" type="button" class="iconButton" aria-label="ラベル編集画面を閉じる">×</button></div><form id="labelForm" class="formGrid">${repairMode ? '<p class="fieldNote">この行の名称だけ変更できます。保存後にラベル全体を再確認し、競合が解消した場合だけ完了します。</p>' : ""}<label>名称<input name="name" required maxlength="40" value="${escapeHtml(label?.name || "")}"></label><fieldset ${repairMode ? "disabled" : ""}><legend>色</legend><div class="colorChoices">${colors.map((color, index) => `<label><input type="radio" name="color" value="${escapeHtml(color)}" ${(label?.color || colors[0]) === color ? "checked" : ""}><span style="--chip:${escapeHtml(color)}" aria-label="色${index + 1}"></span></label>`).join("")}</div></fieldset>${isNew ? "" : `<label class="switchRow"><input type="checkbox" name="is_active" ${label.isActive ? "checked" : ""} ${repairMode ? "disabled" : ""}>有効</label>`}<p class="formError" id="labelFormError" role="alert" hidden></p><div class="formActions">${!isNew ? `<button type="button" id="deleteLabel" class="dangerButton" ${repairMode || label.usageCount > 0 ? "disabled aria-describedby=deleteLabelNote" : ""}>削除</button>` : ""}<button type="button" id="cancelLabel" class="ghostButton">キャンセル</button><button type="submit" class="primaryButton">${repairMode ? "名称を修復" : "保存"}</button></div>${!isNew && (repairMode || label.usageCount > 0) ? `<p id="deleteLabelNote" class="fieldNote">${repairMode ? "修復中は削除・色・有効状態を変更できません。" : `${label.usageCount}名に割り当て中のため削除できません。停用は可能です。`}</p>` : ""}</form></aside></div>`;
    const form = host.querySelector("#labelForm");
    const lifecycle = this.installDrawer(form, form.elements.name);
    host.querySelector("#closeDrawer").addEventListener("click", lifecycle.close);
    host.querySelector("#cancelLabel").addEventListener("click", lifecycle.close);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (lifecycle.getPhase() !== "idle") return;
      const submit = form.querySelector('[type="submit"]');
      const errorBox = form.querySelector("#labelFormError");
      const data = new FormData(form);
      const requestedColor = String(data.get("color") || label?.color || "").trim();
      const requestedActive = repairMode ? Boolean(label?.isActive) : isNew ? true : data.get("is_active") === "on";
      submit.disabled = true;
      form.setAttribute("aria-busy", "true");
      lifecycle.setPhase("saving");
      errorBox.hidden = true;
      const expected = {
        labelId: isNew ? "" : label.labelId,
        previousUpdatedAt: label?.updatedAt || "",
        updatedAt: "",
        name: normalizeManagementText(data.get("name")),
        color: requestedColor.toLocaleLowerCase("und"),
        isActive: requestedActive,
      };
      let writeSucceeded = false;
      const verifyCommitted = () => this.completeCommittedReadback({
        form,
        lifecycle,
        errorBox,
        verify: () => this.verifyLabelReadback(expected),
        apply: (model) => this.applyLabelsReadback(model),
        successMessage: "ラベルを保存しました",
      });
      try {
        const saved = isNew
          ? await createManagedLabel({ name: data.get("name"), color: requestedColor }, { signal: this.signal })
          : await updateManagedLabel(label.labelId, { name: data.get("name"), color: requestedColor, is_active: requestedActive, expected_updated_at: label.updatedAt }, { signal: this.signal });
        writeSucceeded = true;
        lifecycle.markClean();
        lifecycle.setPhase("committed_unverified");
        try {
          const responseModel = managementLabelsModel({ labels: [saved] });
          const responseLabel = responseModel.items[0];
          if (!responseLabel || responseModel.issues.length) throw new Error("保存応答のラベル形式が不正です。");
          if (!isNew && responseLabel.labelId !== label.labelId) throw new Error("保存応答のラベルIDが一致しません。");
          this.assertSameValues(responseLabel, expected, ["name", "color", "isActive"], "保存応答");
          expected.labelId = responseLabel.labelId;
          expected.updatedAt = responseLabel.updatedAt;
        } catch (_responseError) {
          // A successful mutation response is irreversible here. The retry
          // owner below is read-only even when the response contract is bad.
        }
        await verifyCommitted();
      } catch (error) {
        if (error?.code === "readback_conflict") {
          writeSucceeded = true;
          lifecycle.markClean();
          lifecycle.setPhase("committed_unverified");
          await verifyCommitted();
        } else if (!isCancellation(error)) {
          errorBox.textContent = error.message;
          errorBox.hidden = false;
          this.toast(error.message, "error");
        }
      } finally {
        if (!writeSucceeded) {
          lifecycle.setPhase("idle");
          if (submit.isConnected) submit.disabled = false;
          if (form.isConnected) form.removeAttribute("aria-busy");
        }
      }
    });
    host.querySelector("#deleteLabel")?.addEventListener("click", async (event) => {
      if (lifecycle.getPhase() !== "idle") return;
      if (!window.confirm("この未使用ラベルを削除しますか？")) return;
      event.currentTarget.disabled = true;
      lifecycle.setPhase("deleting");
      const errorBox = form.querySelector("#labelFormError");
      errorBox.hidden = true;
      let writeSucceeded = false;
      const verifyCommitted = () => this.completeCommittedReadback({
        form,
        lifecycle,
        errorBox,
        verify: () => this.verifyLabelDeletion(label.labelId),
        apply: (model) => this.applyLabelsReadback(model),
        successMessage: "ラベルを削除しました",
      });
      try {
        await deleteManagedLabel(label.labelId, { expected_updated_at: label.updatedAt }, { signal: this.signal });
        writeSucceeded = true;
        lifecycle.markClean();
        lifecycle.setPhase("committed_unverified");
        await verifyCommitted();
      } catch (error) {
        if (error?.code === "readback_conflict") {
          writeSucceeded = true;
          lifecycle.markClean();
          lifecycle.setPhase("committed_unverified");
          await verifyCommitted();
        } else if (!isCancellation(error)) {
          errorBox.textContent = error.message;
          errorBox.hidden = false;
          this.toast(error.message, "error");
        }
      } finally {
        if (!writeSucceeded) {
          lifecycle.setPhase("idle");
          if (event.currentTarget.isConnected) event.currentTarget.disabled = false;
        }
      }
    });
  }
}
