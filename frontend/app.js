import { analyticsRosterId, parseFilters, userSort } from "./components/userTableControls.js";
import { createExportJob, deleteExportJob, downloadNewsReport, isCancellation } from "./api/client.js";
import { exportJobModel } from "./adapters/exportAdapter.js";
import { destroyAllCharts } from "./components/charts.js";
import { OverviewPage } from "./pages/overviewPage.js";
import { bindDateRangeControl, jstDate, normalizeDateRange, renderDateRangeControl, overviewDateFields, overviewRouteDates } from "./components/dateRangeControl.js";
import { moduleMessage, setBusy } from "./components/dom.js";
import { UserAnalysisPage } from "./pages/userAnalysisPage.js";
import { MaterialsPage } from "./pages/materialBrowserPage.js";
import { MaterialsPage as LegacyReplacementsPage } from "./rag-versions.js";
import { UserManagementPage } from "./pages/userManagementPage.js";
import { bindUserLogDialog } from "./components/userLogExport.js";

const root = document.querySelector("#pageRoot");
const dateRangeHost = document.querySelector("#mainDateRange");
let mainDateControl = null;
let mainDateControlPage = "";
const exportButton = document.querySelector("#exportMenuButton");
const exportMenu = document.querySelector("#exportMenuDialog");
const optionsDialog = document.querySelector("#userLogDialog");
const exportOptions = bindUserLogDialog(optionsDialog, (kind, selection) => void startReport(kind, selection));
const exportFeedback = document.querySelector("#exportFeedback");
const exportLastResult = document.querySelector("#exportLastResult");
const exportRetryButton = document.querySelector("#exportRetryButton");
const exportStatus = document.querySelector("#exportStatus");
const exportDownload = document.querySelector("#exportDownload");
let exportExpiryTimer = 0;
let nativeTransfer = null;
let newsSnapshot = null;
const toastElement = document.querySelector("#toast");
const validPresets = new Set(["today", "last_7d", "last_14d", "last_30d", "last_60d", "all", "custom"]);
const validCohorts = new Set(["all", "dm", "hcs", "block"]);
const validActivities = new Set(["", "high", "middle", "low", "dormant", "unused"]);
const validManagementStatuses = new Set(["all", "active", "inactive"]);

const validManagementSorts = new Set(["name_asc", "updated_desc", "area_asc"]);
let toastTimer = 0;
let renderGeneration = 0;
let renderController = null;
let activePage = null;
let exportTransaction = null;
let exportRetry = null;
const exportCleanupJobs = new Set();
let analyticsSnapshot = null;
let analyticsExportIssue = "";
let pageLeaveGuard = null;
const HISTORY_INDEX_KEY = "monitorHistoryIndex";
let historyIndex = Number.isInteger(window.history.state?.[HISTORY_INDEX_KEY])
  ? window.history.state[HISTORY_INDEX_KEY]
  : 0;
let renderedHistoryIndex = historyIndex;
// Nonstandard legacy keys selected from an authenticated list remain usable
// inside this tab; external links cannot introduce them into a detail request.
const selectedInTab = new Map();
const queriesInTab = new Map();
function historyQuery(params, key) {
  if (params.get("page") === "management") return "";
  const shareable = params.get(key);
  return linkableRoster(shareable) ? shareable : queriesInTab.get(window.history.state?.[HISTORY_INDEX_KEY])?.[key] || "";
}

function linkableRoster(value) {
  return /^(?:[a-f0-9]{5}|roster_(?:[a-f0-9]{20}|[a-f0-9]{40}|[0-9]{1,19}))$/.test(String(value || ""));
}
function cleanDashboardSearch() {
  const url = new URL(window.location.href);
  url.searchParams.delete("management_q");
  url.searchParams.delete("management_tab");
  const management = url.searchParams.get("page") === "management";
  for (const key of [...url.searchParams.keys()]) {
    if (management ? /^(user_|overview_)/.test(key) : key.startsWith("management_")) url.searchParams.delete(key);
  }
  if (url.searchParams.get("page") !== "user" || !linkableRoster(url.searchParams.get("roster"))) url.searchParams.delete("roster");
  for (const key of ["overview_q", "user_q"]) {
    if (!url.searchParams.has(key)) continue;
    const value = analyticsRosterId(url.searchParams.get(key));
    if (linkableRoster(value)) url.searchParams.set(key, value);
    else url.searchParams.delete(key);
  }
  if (url.href !== window.location.href) window.history.replaceState(window.history.state, "", url);
}
cleanDashboardSearch();
let renderedUrl = window.location.href;
let restoringHistory = false;
if (!Number.isInteger(window.history.state?.[HISTORY_INDEX_KEY])) {
  window.history.replaceState(
    { ...(window.history.state || {}), [HISTORY_INDEX_KEY]: historyIndex },
    "",
    window.location.href,
  );
}

function stateFromUrl() {
  const params = new URLSearchParams(window.location.search);
  const page = ["overview", "user", "management", "materials"].includes(params.get("page")) ? params.get("page") : "overview";
  const asOf = new Date().toISOString();
  const readRange = (prefix, fallback) => {
    const keys = ["preset", "start", "end"].map((key) => prefix + key);
    if (fallback && !keys.some((key) => params.has(key))) return { ...fallback };
    const [rawPreset, start, end] = keys.map((key) => params.get(key));
    const preset = validPresets.has(rawPreset) ? rawPreset : "last_7d";
    // Old bookmarks include the dates computed when the dashboard was saved.
    // A relative preset must be resolved on the day the bookmark is opened.
    return normalizeDateRange(preset === "custom" ? { preset, start, end } : { preset }, asOf);
  };
  const mainRange = readRange("");
  const pageNumber = (key) => Math.max(1, Number.parseInt(params.get(key) || "1", 10) || 1);
  return {
    page,
    legacyReplacements: page === "materials" && params.get("view") === "lcs-replacements",
    cohort: validCohorts.has(params.get("cohort")) ? params.get("cohort") : "all",
    roster: page === "user" ? (linkableRoster(params.get("roster")) ? params.get("roster") : selectedInTab.get(window.history.state?.[HISTORY_INDEX_KEY]) || "") : "",
    area: page === "overview" ? (params.get("area") || "") : "",
    ...mainRange,
    ...overviewRouteDates((_name, _field, prefix) => readRange(prefix, mainRange)),
    overviewQuery: historyQuery(params, "overview_q"),
    overviewActivity: validActivities.has(params.get("overview_activity") || "") ? (params.get("overview_activity") || "") : "",
    overviewSort: userSort(params.get("overview_sort"), "last_desc"),
    overviewFilters: parseFilters(params.get("overview_filters")),
    userFilters: parseFilters(params.get("user_filters")),
    userSort: userSort(params.get("user_sort")),
    overviewPage: pageNumber("overview_page"),
    userQuery: historyQuery(params, "user_q"),
    userPage: pageNumber("user_page"),
    managementStatus: validManagementStatuses.has(params.get("management_status") || "all") ? (params.get("management_status") || "all") : "all",
    managementRole: params.get("management_role") || "",
    managementDepartment: params.get("management_department") || "",
    managementSort: validManagementSorts.has(params.get("management_sort") || "name_asc") ? (params.get("management_sort") || "name_asc") : "name_asc",
    managementPage: pageNumber("management_page"),
  };
}

function dashboardUrl(state) {
  if (state.page === "materials") return state.legacyReplacements
    ? "/dashboard?page=materials&view=lcs-replacements" : "/dashboard?page=materials";
  const params = new URLSearchParams();
  if (state.page !== "overview") params.set("page", state.page);
  if (state.cohort && state.cohort !== "all") params.set("cohort", state.cohort);
  if (linkableRoster(state.roster) && state.page === "user") params.set("roster", state.roster);
  if (state.area && state.page === "overview") params.set("area", state.area);
  const writeRange = (prefix, range, inherited) => {
    if (!range) return;
    const fixed = range.preset === "custom";
    if (range.preset === inherited.preset && (!fixed || (range.start === inherited.start && range.end === inherited.end))) return;
    params.set(prefix + "preset", range.preset);
    if (fixed) {
      params.set(prefix + "start", range.start);
      params.set(prefix + "end", range.end);
    }
  };
  writeRange("", state, { preset: "last_7d" });
  for (const [field, prefix] of Object.values(overviewDateFields)) writeRange(prefix, state[field], state);
  const optional = {
    overview_q: linkableRoster(state.overviewQuery) ? state.overviewQuery : "",
    overview_filters: Object.keys(state.overviewFilters || {}).length ? JSON.stringify(state.overviewFilters) : "",
    user_filters: Object.keys(state.userFilters || {}).length ? JSON.stringify(state.userFilters) : "",
    user_sort: state.userSort !== "id_asc" ? state.userSort : "",
    overview_activity: state.overviewActivity,
    overview_sort: state.overviewSort !== "last_desc" ? state.overviewSort : "",
    overview_page: state.overviewPage > 1 ? state.overviewPage : "",
    user_q: linkableRoster(state.userQuery) ? state.userQuery : "",
    user_page: state.userPage > 1 ? state.userPage : "",
    management_status: state.managementStatus !== "all" ? state.managementStatus : "",
    management_role: state.managementRole,
    management_department: state.managementDepartment,
    management_sort: state.managementSort !== "name_asc" ? state.managementSort : "",
    management_page: state.managementPage > 1 ? state.managementPage : "",
  };
  for (const [key, value] of Object.entries(optional)) {
    if ((state.page === "management") !== key.startsWith("management_")) continue;
    if (value !== "" && value != null) params.set(key, String(value));
  }
  const query = params.toString();
  return `/dashboard${query ? `?${query}` : ""}`;
}

function writeState(state, { replace = false, fromList = null } = {}) {
  const entry = replace ? historyIndex : historyIndex + 1;
  const local = {};
  if (state.page !== "management") {
    for (const [key, value] of [["overview_q", state.overviewQuery], ["user_q", state.userQuery]]) {
      // Partial searches belong to this history entry, including when opening
      // a match and returning to the list. Only complete IDs appear in the URL.
      const prefix = key === "user_q" && /^(?:[a-f0-9]{1,4}|roster_[a-f0-9]{0,40})$/.test(value || "");
      const legacy = /^(?:local|field|roster|user|member|staff|mr|hq)[_-][0-9]{1,19}$/.test(value || "");
      if ((prefix || legacy) && !linkableRoster(value)) local[key] = value;
    }
  }
  if (Object.keys(local).length) queriesInTab.set(entry, local);
  else queriesInTab.delete(entry);
  if (state.page === "user" && state.roster && !linkableRoster(state.roster)) selectedInTab.set(entry, state.roster);
  else selectedInTab.delete(entry);
  if (replace) {
    window.history.replaceState(
      { ...(window.history.state || {}), [HISTORY_INDEX_KEY]: historyIndex },
      "",
      dashboardUrl(state),
    );
    renderedUrl = dashboardUrl(state);
    updateExportControls();
    return;
  }
  historyIndex += 1;
  window.history.pushState({ [HISTORY_INDEX_KEY]: historyIndex, fromList }, "", dashboardUrl(state));
  // Newly pushed pages use native scroll restoration until a list saves its own position.
  window.history.scrollRestoration = "auto";
  updateExportControls();
}

function rememberListPosition(code) {
  const link = [...root.querySelectorAll("a[data-roster]")].find((item) => item.dataset.roster === code && item.getClientRects().length);
  const scroller = link?.closest(".userGridScroll, .tableScroll");
  const listPosition = {
    code, x: window.scrollX, y: window.scrollY, offset: link?.getBoundingClientRect().top,
    left: scroller?.scrollLeft || 0, top: scroller?.scrollTop || 0,
    width: window.innerWidth, height: window.innerHeight,
  };
  // The browser would otherwise restore its own, later scroll snapshot after
  // the asynchronous list render and move the focused row a second time.
  window.history.scrollRestoration = "manual";
  window.history.replaceState({ ...window.history.state, listPosition }, "");
}

function restoreListPosition(position) {
  const link = [...root.querySelectorAll("a[data-roster]")].find((item) => item.dataset.roster === position.code && item.getClientRects().length);
  const scroller = link?.closest(".userGridScroll, .tableScroll");
  scroller?.scrollTo({ left: position.left, top: position.top, behavior: "instant" });
  // An async freshness banner can still change height while the list mounts.
  // On the same viewport the saved scroll position is already exact.
  const resized = window.innerWidth !== position.width || window.innerHeight !== position.height;
  const y = resized && link && Number.isFinite(position.offset)
    ? window.scrollY + link.getBoundingClientRect().top - position.offset : position.y;
  window.scrollTo({ left: position.x, top: y, behavior: "instant" });
  link?.focus({ preventScroll: true });
}

function returnToUserList() {
  if (window.history.state?.fromList === historyIndex - 1) window.history.back();
  else navigate("user", { roster: "" });
}

function navigate(page, values = {}, options = {}) {
  const current = stateFromUrl();
  const next = {
    ...current,
    page,
    legacyReplacements: false,
    cohort: values.cohort ?? current.cohort,
    preset: values.preset ?? current.preset,
    start: values.start ?? current.start,
    end: values.end ?? current.end,
    ...overviewRouteDates((_name, field) => values[field] ?? current[field]),
    roster: page === "user" ? (values.roster ?? (current.page === "user" ? current.roster : "")) : "",
    area: values.area ?? ((page === current.page && page === "overview") ? current.area : ""),
    overviewQuery: values.overviewQuery ?? current.overviewQuery,
    overviewActivity: values.overviewActivity ?? current.overviewActivity,
    overviewFilters: values.overviewFilters ?? current.overviewFilters,
    userFilters: values.userFilters ?? current.userFilters,
    userSort: values.userSort ?? current.userSort,
    overviewSort: values.overviewSort ?? current.overviewSort,
    overviewPage: values.overviewPage ?? current.overviewPage,
    userQuery: values.userQuery ?? current.userQuery,
    userPage: values.userPage ?? current.userPage,
    managementStatus: values.managementStatus ?? current.managementStatus,
    managementRole: values.managementRole ?? current.managementRole,
    managementDepartment: values.managementDepartment ?? current.managementDepartment,
    managementSort: values.managementSort ?? current.managementSort,
    managementPage: values.managementPage ?? current.managementPage,
  };
  if (options.render !== false && !canLeaveCurrentPage()) return false;
  if (!options.replace && next.page === "user" && next.roster
      && (current.page === "overview" || (current.page === "user" && !current.roster))) {
    rememberListPosition(next.roster);
    options = { ...options, fromList: historyIndex };
  }
  if (exportRouteKey(current) !== exportRouteKey(next)) {
    const sameNewsScope = current.page === "overview" && next.page === "overview"
      && current.area === next.area && current.cohort === next.cohort
      && current.preset === next.preset && current.start === next.start && current.end === next.end;
    invalidateExportContext({ keepNews: sameNewsScope });
  }
  const canStageSamePage = options.render !== false
    && page === current.page
    && (page === "user" || (page === "overview" && next.cohort === current.cohort))
    && activePage?.name === page
    && activePage.controller === renderController
    && !activePage.controller.signal.aborted;
  if (canStageSamePage) {
    void render({
      focusMain: true,
      requestedState: next,
      navigation: { state: next, options },
    });
    return true;
  }
  writeState(next, options);
  if (options.render !== false) {
    const entry = historyIndex;
    void render({ focusMain: !options.focusCohort, focusCohort: Boolean(options.focusCohort) }).then(() => {
      if (options.fromList != null && historyIndex === entry && stateFromUrl().roster) window.scrollTo({ top: 0, behavior: "instant" });
    });
  }
  return true;
}

function toast(message, type = "info") {
  window.clearTimeout(toastTimer);
  toastElement.textContent = String(message || "");
  toastElement.dataset.type = type;
  toastElement.setAttribute("role", type === "error" ? "alert" : "status");
  toastElement.hidden = false;
  toastTimer = window.setTimeout(() => { toastElement.hidden = true; }, 4200);
}

function activeLeaveState() {
  if (!pageLeaveGuard) return null;
  try {
    const state = pageLeaveGuard.getState?.();
    if (!state || (!state.dirty && state.phase === "idle")) return null;
    return state;
  } catch (_error) {
    return { dirty: true, phase: "idle" };
  }
}

function canLeaveCurrentPage() {
  const state = activeLeaveState();
  if (!state) return true;
  if (state.phase === "saving" || state.phase === "deleting" || state.phase === "committed_unverified") {
    toast(
      state.message || (
        state.phase === "committed_unverified"
          ? "変更は受付済みです。保存結果を確認中です。確認が完了するまでこの画面を離れられません。"
          : state.phase === "deleting"
          ? "削除結果を確認中です。完了するまでこの画面を離れられません。"
          : "保存結果を確認中です。完了するまでこの画面を離れられません。"
      ),
      "error",
    );
    return false;
  }
  return window.confirm(state.confirmMessage || "保存していない変更を破棄しますか？");
}

function registerLeaveGuard(ownerSignal, getState) {
  if (ownerSignal.aborted || typeof getState !== "function") return () => {};
  const guard = { getState };
  pageLeaveGuard = guard;
  const cleanup = () => {
    if (pageLeaveGuard === guard) pageLeaveGuard = null;
  };
  ownerSignal.addEventListener("abort", cleanup, { once: true });
  return cleanup;
}

function pageTitle(page) {
  return { overview: "全体サマリー", user: "ユーザー分析", management: "ユーザー管理", materials: "資料管理" }[page];
}

function renderDateRange(state) {
  dateRangeHost.hidden = ["management", "materials"].includes(state.page);
  document.querySelector("#managementRefreshButton").hidden = state.page !== "management";
  if (mainDateControl && mainDateControlPage === state.page) {
    mainDateControl.setAppliedRange(state);
    return;
  }
  mainDateControl?.destroy();
  mainDateControl = null;
  mainDateControlPage = state.page;
  if (dateRangeHost.hidden) {
    dateRangeHost.replaceChildren();
    return;
  }
  dateRangeHost.innerHTML = renderDateRangeControl("mainPeriod", state, { shortCustom: state.page === "overview" });
  mainDateControl = bindDateRangeControl(dateRangeHost, {
    range: state,
    onApply: (range) => {
      const current = stateFromUrl();
      const resetModules = current.page === "overview" ? overviewRouteDates(() => range) : {};
      navigate(current.page, { ...range, ...resetModules, roster: current.roster, area: current.area, overviewPage: 1, userPage: 1 }, { replace: true });
    },
    onRefresh: () => { if (canLeaveCurrentPage()) void render({ forceAnalyticsRefresh: true }); },
  });
}

function exportRouteContext(state) {
  const isOverview = state.page === "overview";
  const isUser = state.page === "user";
  return {
    page: state.page,
    preset: state.preset,
    start: state.start,
    end: state.end,
    roster: isUser ? state.roster : "",
    area: isOverview ? state.area : "",
    cohort: isOverview ? state.cohort : "all",
    q: isOverview ? state.overviewQuery : "",
    activity: isOverview ? state.overviewActivity : "",
    sort: isOverview ? state.overviewSort : "",
    filters: isOverview ? state.overviewFilters : {},
  };
}

function exportRouteKey(state) {
  return JSON.stringify(exportRouteContext(state));
}

function exportContextKey(state, snapshot) {
  return JSON.stringify({
    ...exportRouteContext(state),
    publishedRunId: String(snapshot?.publishedRunId || ""),
    newsPublishedRunId: snapshot?.newsPublishedRunId ?? null,
    rosterFingerprint: String(snapshot?.rosterFingerprint || ""),
    contentFingerprint: String(snapshot?.contentFingerprint || ""),
    usageFingerprint: String(snapshot?.usageFingerprint || ""),
    scopePolicyVersion: String(snapshot?.scopePolicyVersion || ""),
    windowStart: String(snapshot?.windowStart || ""),
    windowEnd: String(snapshot?.windowEnd || ""),
    windowTimezone: String(snapshot?.windowTimezone || ""),
  });
}

function newIdempotencyKey() {
  return window.crypto?.randomUUID?.() || `csv-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function idempotencyKeyFor(contextKey) {
  if (exportRetry?.contextKey === contextKey) return exportRetry.idempotencyKey;
  exportRetry = { contextKey, idempotencyKey: newIdempotencyKey() };
  return exportRetry.idempotencyKey;
}

function bestEffortDeleteExportJob(jobId) {
  const normalizedJobId = String(jobId || "").trim();
  if (!normalizedJobId || exportCleanupJobs.has(normalizedJobId)) return;
  exportCleanupJobs.add(normalizedJobId);
  void deleteExportJob(normalizedJobId)
    .catch(() => {})
    .finally(() => exportCleanupJobs.delete(normalizedJobId));
}

function reportAvailable(kind, state = stateFromUrl()) {
  if (exportTransaction) return false;
  if (kind === "news") return state.page === "overview" && newsSnapshot
    && state.area === newsSnapshot.areaKey && state.cohort === newsSnapshot.cohort;
  if (!analyticsSnapshot?.publishedRunId) return false;
  if (state.page === "overview" && analyticsSnapshot.scope === "global") return kind === "overview_users" || kind === "user_logs";
  return state.page === "user" && state.roster && analyticsSnapshot.scope === "user_map"
    && ((kind === "user_detail" && !analyticsSnapshot.peerExportIssue) || kind === "user_logs");
}

function displayedPeriod(snapshot) {
  return snapshot?.windowStart && snapshot.windowEnd
    ? `${jstDate(snapshot.windowStart)} ～ ${jstDate(Date.parse(snapshot.windowEnd) - 1)}` : "";
}

function updateExportControls() {
  const state = stateFromUrl();
  const overview = state.page === "overview";
  const choosingUser = state.page === "user" && !state.roster;
  document.querySelector("#exportControls").hidden = !overview && state.page !== "user";
  if (document.querySelector("#exportControls").hidden && exportMenu.open) exportMenu.close();
  const range = displayedPeriod(analyticsSnapshot);
  const pending = analyticsExportIssue || "表示対象の集計を確認後に出力できます。";
  const userScope = "選択中のユーザー";
  const chooseUser = "ユーザー分析で対象者を選択してください。";
  const hints = {
    user_logs: reportAvailable("user_logs", state) ? (overview ? "絞り込み中のユーザー" : userScope) + "のログ。期間と列を選択できます。" : choosingUser ? chooseUser : pending,
    overview_users: overview ? (range ? `全列をダウンロード · ${range}` : pending) : "全体サマリーで出力できます。",
    user_detail: reportAvailable("user_detail", state) ? `${userScope}の全列 · ${range}` : state.page === "user" && state.roster ? analyticsSnapshot?.peerExportIssue || pending : chooseUser,
    news: reportAvailable("news", state) ? `08–11 の全列 · ${displayedPeriod(newsSnapshot)}`
      : overview ? "News・学会の集計を確認後に出力できます。" : "全体サマリーで出力できます。",
  };
  for (const button of exportMenu.querySelectorAll("[data-export-kind]")) {
    const kind = button.dataset.exportKind;
    button.disabled = !reportAvailable(kind, state);
    document.getElementById(button.getAttribute("aria-describedby")).textContent = hints[kind];
    const columns = exportMenu.querySelector(`[data-export-columns="${kind}"]`);
    if (columns) columns.disabled = button.disabled;
  }
  exportMenu.querySelector('[data-export-page="overview"]').hidden = overview;
  exportMenu.querySelector('[data-export-page="user"]').hidden = !overview && !choosingUser;
  exportButton.disabled = Boolean(exportTransaction);
  if (exportTransaction) exportButton.setAttribute("aria-busy", "true");
  else exportButton.removeAttribute("aria-busy");
}

function clearDownload() {
  nativeTransfer?.abort();
  nativeTransfer = null;
  window.clearTimeout(exportExpiryTimer);
  if (exportDownload.href.startsWith("blob:")) URL.revokeObjectURL(exportDownload.href);
  exportDownload.hidden = true;
  exportDownload.removeAttribute("href");
  delete exportDownload.dataset.kind;
}

function setExportStatus(message = "", kind = "", type = "info", retry = null, show = true) {
  exportFeedback.hidden = !message || !show;
  exportFeedback.dataset.type = type;
  exportStatus.textContent = message;
  exportStatus.dataset.kind = kind;
  exportLastResult.hidden = !message;
  exportRetryButton.hidden = !retry;
  exportRetryButton.onclick = retry;
}

function showExportError(error, kind, selection) {
  let message = "CSVを用意できませんでした。少し時間をおいて、もう一度お試しください。";
  let retry = () => void startReport(kind, selection);
  if (error.code === "export_receipt_configuration") {
    message = "CSVを保存できませんでした。管理者にお問い合わせください。";
    retry = null;
  } else if (error.status === 401 || error.status === 403) {
    message = "ダウンロードする権限を確認できませんでした。ログインし直してお試しください。";
    retry = null;
  } else if (error.status === 409 || ["snapshot_unavailable", "content_snapshot_incomplete", "publication_snapshot_conflict"].includes(error.code)) {
    message = "集計データが更新されたか、一部を読み込めませんでした。画面を再読み込みしてからお試しください。";
    retry = null;
  } else if (error.status === 422) {
    message = "指定した条件では出力できませんでした。期間と項目を選び直してください。";
    retry = null;
  }
  setExportStatus(message, kind, "error", retry);
}

function downloadStartedMessage(kind, empty = false) {
  const name = exportMenu.querySelector(`[data-export-kind="${kind}"]`).textContent.replace(/CSV$/, "");
  return `${name}のダウンロードを開始しました。` + (empty ? "対象のデータがないため、ファイルには見出しだけが入っています。" : "");
}

function setNewsSnapshot(snapshot) {
  if (newsSnapshot === snapshot) return;
  newsSnapshot = snapshot;
  if (exportTransaction?.kind === "news") {
    exportTransaction.controller.abort();
    exportTransaction = null;
  }
  if (exportDownload.dataset.kind === "news") clearDownload();
  if (exportStatus.dataset.kind === "news") setExportStatus();
  if (optionsDialog.open && optionsDialog.dataset.kind === "news") exportOptions.close();
  updateExportControls();
}

function invalidateExportContext({ clearSnapshot = true, resetIdempotency = true, keepNews = false } = {}) {
  const transaction = exportTransaction;
  if (transaction && !(keepNews && transaction.kind === "news")) {
    transaction.controller.abort();
    exportTransaction = null;
    if (transaction.jobId && transaction.phase !== "committed") {
      bestEffortDeleteExportJob(transaction.jobId);
    }
  }
  if (!keepNews || exportDownload.dataset.kind !== "news") clearDownload();
  if (clearSnapshot) {
    if (!keepNews) setNewsSnapshot(null);
    if (!keepNews || optionsDialog.dataset.kind !== "news") exportOptions.close();
    analyticsSnapshot = null;
    analyticsExportIssue = "";
    if (!(keepNews && exportStatus.dataset.kind === "news")) setExportStatus();
  }
  if (resetIdempotency) exportRetry = null;
  updateExportControls();
}

function isCurrentExportTransaction(transaction) {
  return exportTransaction === transaction
    && !transaction.controller.signal.aborted
    && (transaction.kind === "news" ? newsSnapshot === transaction.snapshot
      : exportContextKey(stateFromUrl(), analyticsSnapshot) === transaction.contextKey);
}

async function render({ focusMain = false, focusCohort = false, requestedState = null, navigation = null, forceAnalyticsRefresh = false } = {}) {
  const state = requestedState || stateFromUrl();
  if (!navigation) {
    renderedHistoryIndex = historyIndex;
    renderedUrl = dashboardUrl(state);
  }
  renderDateRange(navigation ? stateFromUrl() : state);
  document.title = `${pageTitle(state.page)} | OurA-Navi ユーザーモニター`;
  document.querySelectorAll(".mainNav [data-page]").forEach((button) => {
    const active = button.dataset.page === state.page;
    button.classList.toggle("isActive", active);
    if (active) button.setAttribute("aria-current", "page"); else button.removeAttribute("aria-current");
  });
  invalidateExportContext();
  if (state.page === "management" && activePage?.name === "management" && activePage.isCurrent()) {
    try { await activePage.instance.load(); }
    catch (error) { if (!isCancellation(error)) toast(error?.message || "画面を表示できませんでした。", "error"); }
    finally { if (activePage.isCurrent()) setBusy(root, false); }
    return;
  }
  if (
    state.page === "overview"
    && activePage?.name === "overview"
    && activePage.instance.cohort === state.cohort
    && activePage.controller === renderController
    && !activePage.controller.signal.aborted
  ) {
    let committed = false;
    try {
      committed = await activePage.instance.refresh(state);
    } catch (error) {
      if (!isCancellation(error) && activePage.isCurrent()) toast(error?.message || "画面を表示できませんでした。", "error");
    }
    if (committed && navigation && activePage.isCurrent()) {
      const context = activePage.instance.currentContext();
      const committedState = {
        ...navigation.state,
        ...overviewRouteDates((name) => activePage.instance.moduleRanges[name]),
        preset: context.preset,
        area: context.areaKey,
        cohort: context.cohort,
        overviewQuery: context.query,
        overviewActivity: context.activity,
        overviewSort: context.sort,
        overviewFilters: context.filters,
        overviewPage: context.page,
      };
      writeState(committedState, navigation.options);
      renderedHistoryIndex = historyIndex;
      renderedUrl = dashboardUrl(committedState);
      activePage.preset = context.preset;
    }
    const currentState = stateFromUrl();
    renderDateRange(currentState);
    renderedUrl = dashboardUrl(currentState);
    if (focusMain && activePage.isCurrent() && !document.querySelector("[data-range-popup]:popover-open")) root.focus({ preventScroll: true });
    return;
  }
  const reusableUserPage = activePage;
  if (
    state.page === "user"
    && reusableUserPage?.name === "user"
    && reusableUserPage.controller === renderController
    && !reusableUserPage.controller.signal.aborted
  ) {
    let committed = false;
    try {
      committed = await reusableUserPage.instance.transition(state, {
        forceAnchor: forceAnalyticsRefresh || reusableUserPage.preset !== state.preset || reusableUserPage.instance.start !== state.start || reusableUserPage.instance.end !== state.end,
      });
    } catch (error) {
      if (!isCancellation(error) && reusableUserPage.isCurrent()) toast(error?.message || "画面を表示できませんでした。", "error");
    }
    if (activePage !== reusableUserPage || !reusableUserPage.isCurrent()) return;
    if (committed && navigation) {
      const route = reusableUserPage.instance.routeState();
      const committedState = {
        ...navigation.state,
        preset: route.preset,
        start: route.start,
        end: route.end,
        roster: route.roster,
        userQuery: route.userQuery,
        userFilters: route.userFilters,
        userSort: route.userSort,
        userPage: route.userPage,
      };
      writeState(committedState, navigation.options);
      renderedHistoryIndex = historyIndex;
      renderedUrl = dashboardUrl(committedState);
      if (navigation.options.fromList != null && committedState.roster) window.scrollTo({ top: 0, behavior: "instant" });
    }
    reusableUserPage.analyticsAsOf = reusableUserPage.instance.analysisAsOf;
    reusableUserPage.preset = reusableUserPage.instance.preset;
    const currentState = stateFromUrl();
    renderDateRange(currentState);
    renderedUrl = dashboardUrl(currentState);
    if (focusMain && !document.querySelector("[data-range-popup]:popover-open")) root.focus({ preventScroll: true });
    return;
  }
  const analyticsAsOf = state.page === "user"
    ? (
      activePage?.name === "user"
      && activePage.preset === state.preset
      && !activePage.controller.signal.aborted
        ? activePage.analyticsAsOf
        : new Date().toISOString()
    )
    : "";
  renderController?.abort();
  const controller = new AbortController();
  renderController = controller;
  const generation = ++renderGeneration;
  const isCurrent = () => generation === renderGeneration && !controller.signal.aborted;
  destroyAllCharts();
  root.innerHTML = moduleMessage("読み込み中…", "loading");
  setBusy(root, true);
  const shared = {
    navigate,
    returnToUserList,
    toast,
    state,
    getPreset: () => stateFromUrl().preset,
    analyticsAsOf,
    signal: controller.signal,
    isCurrent,
    setArea: (area) => {
      const currentState = stateFromUrl();
      return navigate("overview", { preset: currentState.preset, area, overviewPage: 1 });
    },
    setLeaveGuard: (getState) => registerLeaveGuard(controller.signal, getState),
    setNewsExportSnapshot: (model) => { if (isCurrent()) setNewsSnapshot(model); },
    setAnalyticsSnapshot: (metadata) => {
      if (!isCurrent()) return;
      if (!metadata) {
        invalidateExportContext({ keepNews: true });
        return;
      }
      if (metadata.exportBlockedReason) {
        invalidateExportContext({ keepNews: true });
        analyticsExportIssue = metadata.exportBlockedReason;
        updateExportControls();
        return;
      }
      const expectedScope = state.page === "overview" ? "global" : "user_map";
      if (!metadata?.publishedRunId || metadata.scope !== expectedScope) return;
      const currentState = stateFromUrl();
      if (
        analyticsSnapshot
        && exportContextKey(currentState, analyticsSnapshot) !== exportContextKey(currentState, metadata)
      ) {
        invalidateExportContext({ keepNews: true });
      }
      analyticsSnapshot = { ...metadata };
      analyticsExportIssue = "";
      updateExportControls();
    },
  };
  const MaterialView = state.legacyReplacements ? LegacyReplacementsPage : MaterialsPage;
  const instance = state.page === "overview"
    ? new OverviewPage(root, shared)
    : state.page === "user"
      ? new UserAnalysisPage(root, { ...shared, rosterId: state.roster })
      : state.page === "materials" ? new MaterialView(root, shared) : new UserManagementPage(root, shared);
  activePage = { name: state.page, preset: state.preset, analyticsAsOf, instance, controller, isCurrent };
  try {
    await instance.load();
  } catch (error) {
    if (!isCancellation(error) && isCurrent()) toast(error?.message || "画面を表示できませんでした。", "error");
  } finally {
    if (isCurrent()) setBusy(root, false);
  }
  if (focusCohort && isCurrent()) root.querySelector('[data-cohort][aria-selected="true"]')?.focus({ preventScroll: true });
  else if (focusMain && isCurrent() && !document.querySelector("[data-range-popup]:popover-open")) root.focus({ preventScroll: true });
}

document.querySelectorAll(".mainNav [data-page]").forEach((button) => button.addEventListener("click", () => navigate(button.dataset.page)));
document.querySelector("#managementRefreshButton").addEventListener("click", () => {
  if (canLeaveCurrentPage()) void render({ forceAnalyticsRefresh: true });
});
window.addEventListener("popstate", (event) => {
  cleanDashboardSearch();
  const targetIndex = Number.isInteger(event.state?.[HISTORY_INDEX_KEY])
    ? event.state[HISTORY_INDEX_KEY]
    : null;
  if (restoringHistory) {
    restoringHistory = false;
    historyIndex = targetIndex ?? renderedHistoryIndex;
    return;
  }
  historyIndex = targetIndex ?? historyIndex;
  if (!canLeaveCurrentPage()) {
    if (targetIndex != null && targetIndex !== renderedHistoryIndex) {
      restoringHistory = true;
      window.history.go(renderedHistoryIndex - targetIndex);
    } else if (targetIndex == null) {
      historyIndex = renderedHistoryIndex;
      window.history.replaceState(
        { ...(window.history.state || {}), [HISTORY_INDEX_KEY]: renderedHistoryIndex },
        "",
        renderedUrl,
      );
    }
    return;
  }
  const entry = window.history.state;
  void render({ focusMain: true }).then(() => {
    if (historyIndex !== targetIndex) return;
    const route = stateFromUrl();
    if (entry?.listPosition && (route.page === "overview" || (route.page === "user" && !route.roster))) {
      restoreListPosition(entry.listPosition);
    }
  });
});
window.addEventListener("beforeunload", (event) => {
  if (!activeLeaveState()) return;
  event.preventDefault();
  event.returnValue = "";
});
window.addEventListener("pageshow", (event) => {
  if (event.persisted && activePage?.name === "management") activePage.instance.clearRestoredSearch();
});

let displayedCalendarDay = jstDate();
let midnightTimer;
function checkCalendarDay() {
  window.clearTimeout(midnightTimer);
  const now = Date.now();
  const today = jstDate(now);
  const nextMidnight = Date.parse(today + "T00:00:00+09:00") + 86_400_000;
  // A window ending at exactly 00:00:00 would have zero duration.
  midnightTimer = window.setTimeout(checkCalendarDay, nextMidnight - now + 1);
  if (displayedCalendarDay === today) return false;
  displayedCalendarDay = today;
  if (["management", "materials"].includes(stateFromUrl().page)) return false;
  // Drop the previous day's charts, News links and export receipt together.
  // Even if the new day's request fails, no old values are labelled as 今日.
  renderController?.abort();
  void render();
  return true;
}
window.addEventListener("pageshow", checkCalendarDay);
window.addEventListener("focus", checkCalendarDay);
document.addEventListener("visibilitychange", () => { if (!document.hidden) checkCalendarDay(); });
document.addEventListener("click", (event) => {
  if (event.target.closest?.("#exportMenuButton, #exportMenuDialog button, #userLogSubmit, #exportDownload") && checkCalendarDay()) {
    event.preventDefault();
    event.stopImmediatePropagation();
  }
}, true);
checkCalendarDay();

document.querySelector("#exportDismiss").addEventListener("click", () => {
  exportFeedback.hidden = true;
  exportButton.focus();
});
exportLastResult.addEventListener("click", () => {
  exportMenu.close();
  exportFeedback.hidden = false;
  document.querySelector("#exportDismiss").focus();
});
exportButton.addEventListener("click", () => {
  exportFeedback.hidden = true;
  updateExportControls();
  exportMenu.showModal();
  (exportMenu.querySelector("[data-export-kind]:enabled") || exportMenu.querySelector("[data-export-page]:not([hidden])"))?.focus();
});
exportMenu.addEventListener("click", (event) => {
  const button = event.target.closest("button");
  if (!button || button.disabled) return;
  if (button.dataset.exportPage) {
    exportMenu.close();
    const state = stateFromUrl();
    if (button.dataset.exportPage === "user" && state.page === "user" && !state.roster) {
      root.querySelector("#userSearch")?.focus();
    } else navigate(button.dataset.exportPage, { roster: "" });
    return;
  }
  const kind = button.dataset.exportKind || button.dataset.exportColumns;
  if (!kind || !reportAvailable(kind)) return;
  exportMenu.close();
  if (kind === "user_logs" || button.dataset.exportColumns) {
    const choice = exportMenu.querySelector(`[data-export-kind="${kind}"]`);
    const hint = kind === "user_logs" ? document.getElementById(choice.getAttribute("aria-describedby")).textContent
      : displayedPeriod(kind === "news" ? newsSnapshot : analyticsSnapshot);
    exportOptions.open(kind, choice.textContent, hint, stateFromUrl(), analyticsSnapshot);
  } else {
    void startReport(kind);
  }
});

// A response cookie can reach this page before Chromium has accepted the
// attachment. Completed attachments have no DOM event. Keep their navigation
// targets alive and use an ordinary link when this tab has enough targets.
const MAX_CSV_TARGETS = 16;
const CSV_TARGET = "iframe[data-csv-transport]";

function csvTargetPoolFull() {
  return document.querySelectorAll(CSV_TARGET).length >= MAX_CSV_TARGETS;
}

function prepareDirectCsvLink() {
  exportDownload.removeAttribute("download");
  exportDownload.target = "_blank";
  exportDownload.rel = "noopener";
  exportDownload.textContent = "ダウンロードする";
}

function nativeDownloadStatus(url, signal, directLink = null) {
  // Keep the file on the browser's download stream. Only the response status
  // crosses back into the dashboard; each tab and each retry has its own token.
  const token = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
  const name = "monitor_csv_" + token;
  const frame = directLink ? null : document.createElement("iframe");
  const target = new URL(url);
  target.searchParams.delete("transfer");
  const canonicalPath = target.pathname + target.search + target.hash;
  target.searchParams.set("transfer", token);
  return new Promise(resolve => {
    const receipt = () => Number(document.cookie.split("; ").find(value => value.startsWith(name + "="))?.split("=")[1]) || 0;
    let settled = false;
    const releaseFrame = () => {
      if (frame) {
        frame.onload = null;
        frame.remove();
      }
    };
    const done = (status, documentLoaded = false) => {
      if (documentLoaded || status >= 400) releaseFrame();
      if (settled) return;
      settled = true;
      window.clearInterval(poll);
      window.clearTimeout(timeout);
      signal.removeEventListener("abort", cancel);
      document.cookie = name + "=; Path=/dashboard; Max-Age=0; SameSite=Strict";
      resolve(status);
    };
    const cancel = () => done(0);
    const poll = window.setInterval(() => {
      const status = receipt();
      if (status) done(status);
    }, 100);
    const timeout = window.setTimeout(() => done(-1), 120000);
    signal.addEventListener("abort", cancel, { once: true });
    if (directLink) {
      // The trusted link click will perform the navigation after its event
      // listeners return. Its Content-Disposition controls whether a file is saved.
      directLink.href = target.href;
      // Restore the copyable URL after the link's default action. Another
      // report or a newer click owns its own URL and must be left alone.
      window.setTimeout(() => {
        if (directLink.getAttribute("href") === target.href) directLink.setAttribute("href", canonicalPath);
      }, 0);
      return;
    }
    frame.hidden = true;
    frame.title = "CSVダウンロード";
    frame.dataset.csvTransport = "";
    frame.onload = () => {
      // Attachments don't replace the frame document. An error page from IAP
      // or a proxy does, even when the request didn't reach Monitor.
      try { if (frame.contentWindow.location.href === "about:blank") return; } catch { /* cross-origin error or sign-in */ }
      const status = receipt();
      done(status >= 400 ? status : 0, true);
    };
    frame.src = target.href;
    document.body.append(frame);
  });
}

exportDownload.addEventListener("click", async event => {
  const kind = exportDownload.dataset.kind;
  if (!kind || kind === "news") return;
  if (exportDownload.target !== "_blank" && csvTargetPoolFull()) prepareDirectCsvLink();
  const directLink = exportDownload.target === "_blank" ? exportDownload : null;
  if (!directLink) event.preventDefault();
  nativeTransfer?.abort();
  const controller = new AbortController();
  nativeTransfer = controller;
  setExportStatus("CSVを取得しています。", kind);
  const status = await nativeDownloadStatus(exportDownload.href, controller.signal, directLink);
  if (controller.signal.aborted) return;
  nativeTransfer = null;
  if (directLink) directLink.textContent = "もう一度ダウンロード";
  const finish = (message, type) => setExportStatus(message, kind, type, null, !exportFeedback.hidden);
  if (status === 200) {
    finish(downloadStartedMessage(kind, exportDownload.dataset.empty === "true"), "success");
  } else if (status === -1) {
    finish("ダウンロードの開始を確認できませんでした。ブラウザのダウンロード履歴を確認し、見当たらない場合はもう一度お試しください。", "error");
  } else if (status === 404 || status === 410) {
    clearDownload();
    finish("このダウンロードリンクは使えません。「CSV出力」からもう一度作成してください。", "error");
  } else if (status === 401 || status === 403) {
    clearDownload();
    finish("ダウンロードする権限を確認できませんでした。ログインし直してお試しください。", "error");
  } else {
    finish("CSVをダウンロードできませんでした。少し時間をおいて「もう一度ダウンロード」を押してください。", "error");
  }
});

function offerDownload(kind, url, filename, expiresAt, empty = false) {
  clearDownload();
  exportDownload.href = url;
  const direct = kind !== "news" && csvTargetPoolFull();
  if (direct) {
    prepareDirectCsvLink();
  } else {
    exportDownload.download = filename;
    exportDownload.removeAttribute("target");
    exportDownload.removeAttribute("rel");
    exportDownload.textContent = "もう一度ダウンロード";
  }
  exportDownload.dataset.kind = kind;
  exportDownload.dataset.empty = String(empty);
  exportDownload.hidden = false;
  exportExpiryTimer = window.setTimeout(() => {
    clearDownload();
    exportRetry = null;
    setExportStatus("リンクの期限が切れました。もう一度「CSV出力」からダウンロードしてください。", kind, "info", null, !exportFeedback.hidden);
  }, Math.max(0, expiresAt - Date.now()));
  if (direct) {
    setExportStatus("CSVの準備ができました。「ダウンロードする」を押してください。", kind);
  } else {
    exportDownload.click();
  }
}

async function startReport(kind, selection = {}) {
  const state = stateFromUrl();
  if (!reportAvailable(kind, state)) return;
  if (kind === "news") {
    await startNewsReport(selection.columns);
    return;
  }
  const invalidSearch = root.querySelector("input[aria-invalid=true][type=search]");
  if (invalidSearch) { invalidSearch.reportValidity(); return; }
  const snapshot = { ...analyticsSnapshot };
  const contextKey = exportContextKey(state, snapshot);
  const scope = state.page === "user" ? { rosterId: state.roster } : {
    areaKey: state.area, cohort: state.cohort, q: state.overviewQuery,
    activity: state.overviewActivity, sort: state.overviewSort, filters: state.overviewFilters,
  };
  const report = kind === "user_logs" ? { kind, ...selection,
    selectionWindowStart: snapshot.windowStart, selectionWindowEnd: snapshot.windowEnd } : {
    kind, ...selection,
    preset: state.preset, expectedWindowStart: snapshot.windowStart,
    expectedWindowEnd: snapshot.windowEnd, expectedWindowTimezone: snapshot.windowTimezone,
  };
  invalidateExportContext({ clearSnapshot: false, resetIdempotency: false });
  const controller = new AbortController();
  const transaction = {
    kind,
    controller,
    contextKey,
    idempotencyKey: idempotencyKeyFor(JSON.stringify([contextKey, report])),
    jobId: "",
    phase: "creating",
  };
  exportTransaction = transaction;
  updateExportControls();
  setExportStatus();
  try {
    const job = exportJobModel(await createExportJob({
      ...scope,
      ...report,
      expectedPublishedRunId: snapshot.publishedRunId,
      ...(snapshot.newsPublishedRunId != null ? { expectedNewsPublishedRunId: snapshot.newsPublishedRunId } : {}),
      expectedRosterFingerprint: snapshot.rosterFingerprint,
      expectedContentFingerprint: snapshot.contentFingerprint,
      ...(snapshot.usageFingerprint && (kind !== "user_logs" || (state.page === "overview" &&
        (state.overviewActivity || ["activeDays", "lastDate", "activityLevel", "questions", "successRate"].some(key => state.overviewFilters?.[key]?.length))))
        ? { expectedUsageFingerprint: kind === "user_detail" ? snapshot.peerUsageFingerprint || snapshot.usageFingerprint : snapshot.usageFingerprint } : {}),
      expectedScopePolicyVersion: snapshot.scopePolicyVersion,
      idempotencyKey: transaction.idempotencyKey,
    }, { signal: controller.signal }));
    transaction.jobId = job.jobId;
    transaction.phase = "ready";
    if (!isCurrentExportTransaction(transaction)) {
      bestEffortDeleteExportJob(job.jobId);
      return;
    }
    transaction.phase = "committed";
    offerDownload(kind, job.downloadUrl, job.filename, Date.parse(job.expiresAt), job.rowCount === 0);
  } catch (error) {
    if (!isCancellation(error) && isCurrentExportTransaction(transaction)) {
      showExportError(error, kind, selection);
    }
  } finally {
    if (exportTransaction === transaction) {
      exportTransaction = null;
      updateExportControls();
    }
  }
}

async function startNewsReport(columns) {
  const snapshot = newsSnapshot;
  const transaction = { kind: "news", snapshot, controller: new AbortController() };
  clearDownload();
  exportTransaction = transaction;
  updateExportControls();
  setExportStatus();
  try {
    const blob = await downloadNewsReport({
      start: snapshot.windowStart, end: snapshot.windowEnd, cohort: snapshot.cohort, area_key: snapshot.areaKey,
      expected_published_run_id: snapshot.publishedRunId, expected_roster_fingerprint: snapshot.rosterFingerprint,
      ...(columns ? { columns: JSON.stringify(columns) } : {}),
    }, { signal: transaction.controller.signal });
    if (!isCurrentExportTransaction(transaction)) return;
    const filename = `news-usage-${snapshot.cohort}-${jstDate(snapshot.windowStart)}-${jstDate(Date.parse(snapshot.windowEnd) - 1)}.csv`;
    offerDownload("news", URL.createObjectURL(blob), filename, Date.now() + 60 * 60 * 1000);
    setExportStatus(downloadStartedMessage("news"), "news", "success");
  } catch (error) {
    if (!isCancellation(error) && isCurrentExportTransaction(transaction)) {
      showExportError(error, "news", { columns });
    }
  } finally {
    if (exportTransaction === transaction) {
      exportTransaction = null;
      updateExportControls();
    }
  }
}

writeState(stateFromUrl(), { replace: true });
render();
