import { analyticsRosterId, validRosterInput, userTableToolbar, renderUserTable, questionAttempts } from "../components/userTableControls.js";
import { getOverview, getOverviewUsers, getRegions, getEnvironment, getUsageTrend, getNewsUsageOverview, downloadNewsReport, isCancellation } from "../api/client.js";
import {
  activityModel, environmentModel, freshnessModel, kpisModel, overviewEnvelope,
  productsModel, regionsModel, taskModel, usageTrendModel,
} from "../adapters/overviewAdapter.js";
import { usersModel } from "../adapters/usersAdapter.js";
import { newsUsageDashboardModel } from "../adapters/newsUsageDashboardAdapter.js";
import { newsDashboardTrendChart, newsDashboardShareChart, newsCategoryRankingChart } from "../components/newsUsageCharts.js";
import { renderDateRangeControl, bindDateRangeControl, jstDate, normalizeDateRange, requestDateRange, overviewDateFields } from "../components/dateRangeControl.js";
import {
  barChart, destroyChartCanvases, destroyChartsInRoot, deviceChart, doughnutChart, modeChart, stackedChart, usageTrendChart,
} from "../components/charts.js";
import { bindPagination, bindResponsiveCollection, paginate, paginationMarkup } from "../components/collection.js";
import { escapeHtml, moduleMessage, setBusy } from "../components/dom.js";
import { PublicationWarnings } from "../components/freshnessBanner.js";
import { renderJapanMap } from "../components/japanMap.js";
import { productCoverage, productMatrix, productRanking } from "../components/productMatrix.js";
import {
  displayCount, displayDateTime, displayMeasuredDuration, displayMeasuredRate,
  displayRate,
} from "../viewModels/formatters.js";

import { ACTIVITY_LABELS, ACTIVITY_DEFINITIONS } from "../viewModels/labels.js";

const COHORT_LABELS = Object.freeze({ all: "全体", dm: "DM", hcs: "HCS", block: "ブロック" });
const OVERVIEW_MODULES = ["kpis", "activity", "products"];
const DATE_MODULES = Object.keys(overviewDateFields);
const SNAPSHOT_MODULES = ["activity", "products", "map"];

function activityThresholdText({ businessDays, heavyMin, coreMin }) {
  if (businessDays == null) return "";
  if (businessDays === 0) return "この期間に営業日はありません。";
  const heavy = `営業日 ${businessDays}日 · ヘビー ${heavyMin}日以上`;
  if (coreMin === heavyMin) return `${heavy} · ヘビーを優先するため、コアに該当する日数はありません。`;
  const coreMax = heavyMin - 1;
  const coreRange = coreMin === coreMax ? `${coreMin}日` : `${coreMin}日～${coreMax}日`;
  return `${heavy} · コア ${coreRange}`;
}

function moduleRangesFrom(state) {
  return Object.fromEntries(DATE_MODULES.map((name) =>
    [name, normalizeDateRange(state[overviewDateFields[name][0]] || state)]));
}

function sameRange(a, b) {
  return a.preset === b.preset && a.start === b.start && a.end === b.end;
}
const MAX_SNAPSHOT_ATTEMPTS = 3;
const MAX_COMMITTED_ANCHOR_AGE_MS = 4 * 60 * 1000;

function assertCohort(payload, cohort) {
  if ((payload?.cohort || "all") !== cohort) throw new Error("選択したMR区分のデータを確認できません。");
  return payload;
}

function capturedModel(create) {
  try { return { status: "fulfilled", value: create() }; }
  catch (reason) { return { status: "rejected", reason }; }
}

export class OverviewPage {
  constructor(root, { navigate, state, signal, isCurrent, setArea, setAnalyticsSnapshot }) {
    this.root = root;
    this.navigate = navigate;
    this.preset = state.preset;
    this.start = state.start || "";
    this.end = state.end || "";
    this.moduleRanges = moduleRangesFrom(state);
    this.moduleRequests = new Map();
    this.moduleModels = new Map();
    this.moduleErrors = new Map();
    this.moduleDateControls = new Map();
    this.refreshSequence = 0;
    this.areaKey = state.area;
    this.cohort = state.cohort || "all";
    this.productScope = "top";
    this.signal = signal;
    this.isCurrent = isCurrent;
    this.setArea = setArea;
    this.setAnalyticsSnapshot = setAnalyticsSnapshot;
    this.query = state.overviewQuery;
    this.activity = state.overviewActivity;
    this.sort = state.overviewSort;
    this.filters = state.overviewFilters || {};
    this.page = state.overviewPage;
    this.userModel = null;
    this.snapshotKey = "";
    this.committedReceiptGeneration = "none";
    this.exportContextVerified = false;
    this.hasCommittedBody = false;
    this.hasCommittedSnapshot = false;
    this.snapshotMismatch = false;
    this.snapshotTransactionGeneration = 0;
    this.operationGeneration = 0;
    this.userSearchTimer = 0;
    this.warnings = new PublicationWarnings(signal);
    this.userRefreshError = "";
    this.overviewRefreshError = "";
    this.committedAsOf = "";
    this.stagedRenderFailed = false;
    this.initialContext = this.contextFromState(state);
    this.signal.addEventListener("abort", () => {
      window.clearTimeout(this.userSearchTimer);
      for (const request of this.moduleRequests.values()) request.controller.abort();
      this.moduleDateControls.forEach((control) => control?.destroy());
    }, { once: true });
    this.compactCollection = bindResponsiveCollection(this.signal, () => this.renderUserRows());
  }

  async load() {
    this.root.innerHTML = this.shell();
    this.installCohortControls();
    this.installUserControls();
    this.installModuleDateControls();
    return this.refreshAll(this.initialContext);
  }

  async refresh(state) {
    return this.refreshAll(this.contextFromState(state), moduleRangesFrom(state));
  }

  async refreshAll(context, ranges = this.moduleRanges) {
    const sequence = ++this.refreshSequence;
    const scopeChanged = context.areaKey !== this.areaKey || context.cohort !== this.cohort;
    const snapshotRanges = new Map();
    const separateModules = [];
    const main = normalizeDateRange(context);
    for (const name of DATE_MODULES) {
      if (SNAPSHOT_MODULES.includes(name) && sameRange(ranges[name], main)) {
        // These panels are covered by the core snapshot at the inherited dates.
        // Its token stops an older snapshot replacing a later local selection.
        snapshotRanges.set(name, this.startModuleRequest(name));
      } else separateModules.push(name);
    }
    this.setModuleScopeBusy(scopeChanged);
    const asOf = new Date().toISOString();
    const overviewReads = new Map();
    try {
      const results = await Promise.allSettled([
        this.runSnapshotTransaction(context, snapshotRanges, asOf),
        ...separateModules.map((name) => this.refreshModule(name, ranges[name], {
          deferCommit: true, areaKey: context.areaKey, cohort: context.cohort, asOf, overviewReads,
        })),
      ]);
      if (!this.isCurrent() || sequence !== this.refreshSequence) return false;
      const [core, ...outcomes] = results;
      if (core.status === "rejected") throw core.reason;
      if (core.value || !this.hasCommittedBody) {
        separateModules.forEach((name, index) => {
          const outcome = outcomes[index];
          if (outcome.status !== "fulfilled" || !outcome.value) return;
          const { request, range, model, error } = outcome.value;
          if (this.moduleRequests.get(name) !== request) return;
          if (error) {
            // Never relabel a previous scope or period's chart with new dates.
            if (scopeChanged || !sameRange(range, this.moduleRanges[name])) this.moduleModels.delete(name);
            this.moduleErrors.set(name, this.moduleModels.has(name) ? error : "データを取得できませんでした。再読込してください。");
          } else {
            this.moduleModels.set(name, model);
            this.moduleErrors.delete(name);
          }
          this.commitModuleRange(name, range);
          this.renderAuxiliaryModule(name);
        });
      }
      return core.value;
    } finally {
      if (sequence === this.refreshSequence) this.setModuleScopeBusy(false);
    }
  }

  setModuleScopeBusy(busy) {
    this.changingScope = busy;
    for (const host of this.root.querySelectorAll("[data-module-date]")) host.inert = busy;
  }

  startModuleRequest(name) {
    const previous = this.moduleRequests.get(name);
    previous?.controller.abort();
    if (previous?.pending) {
      // A main snapshot may supersede this fetch without issuing another
      // panel request. Its own failure must not leave the old panel busy.
      for (const part of this.moduleNames(name)) setBusy(this.root.querySelector(`[data-module="${part}"]`), false);
    }
    const request = { controller: new AbortController(), pending: false };
    this.moduleRequests.set(name, request);
    return request;
  }

  commitModuleRange(name, range) {
    this.moduleRanges[name] = range;
    this.moduleDateControls.get(name)?.setAppliedRange(range);
  }

  contextFromState(state) {
    return {
      preset: state.preset || "last_7d",
      start: state.start || "",
      end: state.end || "",
      areaKey: state.area || "",
      cohort: state.cohort || "all",
      query: state.overviewQuery || "",
      activity: state.overviewActivity || "",
      sort: state.overviewSort || "last_desc",
      filters: state.overviewFilters || {},
      page: Math.max(1, Number(state.overviewPage) || 1),
    };
  }

  currentContext() {
    return {
      preset: this.preset,
      start: this.start,
      end: this.end,
      areaKey: this.areaKey,
      cohort: this.cohort,
      query: this.query,
      activity: this.activity,
      sort: this.sort,
      filters: this.filters,
      page: this.page,
    };
  }

  commitContext(context) {
    this.preset = context.preset;
    this.start = context.start || "";
    this.end = context.end || "";
    this.areaKey = context.areaKey;
    this.cohort = context.cohort;
    this.query = context.query;
    this.activity = context.activity;
    this.sort = context.sort;
    this.filters = context.filters || {};
    this.page = context.page;
    const search = this.root.querySelector("#overviewUserSearch");
    if (search) search.value = this.query;
  }

  restoreCommittedScope() {
    this.navigate("overview", {
      preset: this.preset,
      start: this.start,
      end: this.end,
      area: this.areaKey,
      cohort: this.cohort,
      overviewQuery: this.query,
      overviewActivity: this.activity,
      overviewSort: this.sort,
      overviewFilters: this.filters,
      overviewPage: this.page,
    }, { replace: true, render: false });
  }

  async runSnapshotTransaction(context, snapshotRanges, asOf) {
    setBusy(this.root, true);
    const transactionGeneration = this.snapshotTransactionGeneration + 1;
    try {
      return await this.loadSnapshotTransaction(context, snapshotRanges, asOf);
    } finally {
      if (this.isCurrent() && transactionGeneration === this.snapshotTransactionGeneration) {
        setBusy(this.root, false);
      }
    }
  }

  shell() {
    return `
      <div class="pageHeading overviewHeading">
        <h2>全体サマリー</h2>
        <div class="scopeSummary"><div class="cohortTabs" role="tablist" aria-label="全体サマリーの対象">${Object.entries(COHORT_LABELS).map(([key, label]) => `<button type="button" role="tab" data-cohort="${key}" aria-selected="${key === this.cohort}" tabindex="${key === this.cohort ? 0 : -1}" aria-controls="overviewSummaryPanels">${label}${key === this.cohort ? ' <span data-summary-total aria-live="polite">読込中</span>' : ""}</button>`).join("")}</div><span data-summary-selection hidden></span><div id="areaChip"></div></div>
      </div>
      <div id="overviewSummaryPanels" role="tabpanel" aria-label="${COHORT_LABELS[this.cohort]}の全体サマリー">
      <div class="moduleRefreshError" data-freshness-banner hidden></div>
      <div class="freshnessBanner" data-publication-freshness role="status" hidden></div>
      <p data-publication-status role="status" hidden></p>
      <section class="panel priorityPanel" data-module="kpis"><div class="panelHead"><div><p class="sectionIndex">01</p><h3>主要KPI</h3></div><small>${COHORT_LABELS[this.cohort]}</small></div><div data-module-body>${moduleMessage("読み込み中…", "loading")}</div></section>
      <section class="panel" data-module="environment"><div class="panelHead"><div><p class="sectionIndex">02</p><h3>利用環境・モード</h3></div></div><div class="moduleDateControls" data-module-date="environment"></div><div data-module-body>${moduleMessage("読み込み中…", "loading")}</div></section>
      <section class="twoGrid insightGrid"><article class="panel" data-module="usage"><div class="panelHead"><div><p class="sectionIndex">03</p><h3>利用推移</h3></div></div><div class="moduleDateControls" data-module-date="usage"></div><div data-module-body>${moduleMessage("読み込み中…", "loading")}</div></article><article class="panel" data-module="tasks"><div class="panelHead"><div><p class="sectionIndex">03</p><h3>質問種類</h3></div><small>利用推移と同じ期間</small></div><div data-module-body>${moduleMessage("読み込み中…", "loading")}</div></article></section>
      <section class="panel" data-module="activity"><div class="panelHead"><div><p class="sectionIndex">04</p><h3>活性度分布 <details class="activityHelp"><summary aria-label="活性度の定義">?</summary><div class="activityHelpContent"><strong>営業日の質問日数で判定</strong><p>日本時間の月〜金を数え、祝日も含めます。同じ日に何度質問しても1日です。基準日数は切り上げ、重なる場合は上位を優先します。</p><dl>${Object.entries(ACTIVITY_LABELS).map(([key, label]) => `<div><dt>${label}</dt><dd>${ACTIVITY_DEFINITIONS[key]}</dd></div>`).join("")}</dl></div></details></h3></div></div><div class="moduleDateControls" data-module-date="activity"></div><div data-module-body>${moduleMessage("読み込み中…", "loading")}</div></section>
      <section class="panel" data-module="users"><div class="panelHead"><div><p class="sectionIndex">05</p><h3>ユーザー一覧</h3></div></div><div data-module-body>${moduleMessage("読み込み中…", "loading")}</div></section>
      <section class="twoGrid mapGrid"><article class="panel" data-module="map"><div class="panelHead"><div><p class="sectionIndex">06</p><h3>日本利用マップ</h3></div><small>色の濃さ: 利用率</small></div><div class="moduleDateControls" data-module-date="map"></div><div data-module-body>${moduleMessage("読み込み中…", "loading")}</div></article><article class="panel" data-module="ranking"><div class="panelHead"><h3>地域ランキング</h3><small>利用率順</small></div><div data-module-body>${moduleMessage("読み込み中…", "loading")}</div></article></section>
      <section class="panel" data-module="products"><div class="panelHead"><div><p class="sectionIndex">07</p><h3>製品ニーズ</h3></div></div><div class="moduleDateControls" data-module-date="products"></div><div data-module-body>${moduleMessage("読み込み中…", "loading")}</div></section>
      <section class="twoGrid newsUsageDashboard" aria-label="ニュース・学会の利用状況">
        <article class="panel" data-module="newsTrend"><div class="panelHead"><div><p class="sectionIndex">08</p><h3>ニュース・学会 利用推移</h3></div></div><div class="moduleDateControls" data-module-date="news"></div><div data-module-body>${moduleMessage("読み込み中…", "loading")}</div></article>
        <article class="panel" data-module="newsShare"><div class="panelHead"><div><p class="sectionIndex">09</p><h3>ニュース・学会 クリック割合</h3></div></div><div data-module-body>${moduleMessage("読み込み中…", "loading")}</div></article>
        <article class="panel" data-module="newsCategories"><div class="panelHead"><div><p class="sectionIndex">10</p><h3>ニュース分類ランキング</h3></div></div><div data-module-body>${moduleMessage("読み込み中…", "loading")}</div></article>
        <article class="panel" data-module="societyCategories"><div class="panelHead"><div><p class="sectionIndex">11</p><h3>学会カテゴリランキング</h3></div></div><div data-module-body>${moduleMessage("読み込み中…", "loading")}</div></article>
      </section></div>`;
  }

  installCohortControls() {
    const tabs = [...this.root.querySelectorAll("[data-cohort]")];
    const select = (tab) => {
      if (tab.dataset.cohort !== this.cohort) this.navigate("overview", { cohort: tab.dataset.cohort, overviewPage: 1 }, { focusCohort: true });
    };
    tabs.forEach((tab, index) => {
      tab.addEventListener("click", () => select(tab));
      tab.addEventListener("keydown", (event) => {
        const nextIndex = event.key === "ArrowRight" ? (index + 1) % tabs.length
          : event.key === "ArrowLeft" ? (index + tabs.length - 1) % tabs.length
            : event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : null;
        if (nextIndex == null) return;
        event.preventDefault();
        tabs[nextIndex].focus();
        select(tabs[nextIndex]);
      });
    });
  }

  body(name) { return this.root.querySelector(`[data-module="${name}"] [data-module-body]`); }

  installModuleDateControls(names = DATE_MODULES) {
    for (const name of names) {
      this.moduleDateControls.get(name)?.destroy();
      const host = this.root.querySelector(`[data-module-date="${name}"]`);
      if (!host) continue;
      const label = name === "news" ? "ニュース・学会の共通期間（08–11）" : "集計期間";
      host.innerHTML = renderDateRangeControl(`${name}-period`, this.moduleRanges[name], { compact: true, label, shortCustom: true });
      this.moduleDateControls.set(name, bindDateRangeControl(host, {
        range: this.moduleRanges[name], signal: this.signal,
        onApply: (range) => this.refreshModule(name, range, { persist: true }),
        onRefresh: () => this.refreshModule(name, this.moduleRanges[name]),
      }));
    }
  }

  moduleNames(name) {
    if (name === "news") return ["newsTrend", "newsShare", "newsCategories", "societyCategories"];
    if (name === "map") return ["map", "ranking"];
    return name === "usage" ? ["usage", "tasks"] : [name];
  }

  async refreshModule(name, selectedRange, {
    persist = false, deferCommit = false, areaKey = this.areaKey, cohort = this.cohort,
    asOf = new Date().toISOString(), overviewReads,
  } = {}) {
    if (!deferCommit && this.changingScope) return false;
    const request = this.startModuleRequest(name);
    request.pending = true;
    const range = normalizeDateRange(selectedRange);
    const panelBusy = (busy) => this.moduleNames(name).forEach((part) => setBusy(this.root.querySelector(`[data-module="${part}"]`), busy));
    panelBusy(true);
    try {
      const params = { ...requestDateRange(range, asOf), cohort, ...(areaKey ? { area_key: areaKey } : {}) };
      const apis = { environment: getEnvironment, usage: getUsageTrend, news: getNewsUsageOverview,
        activity: getOverview, products: getOverview, map: getRegions };
      if (name === "map") delete params.area_key;
      const api = apis[name];
      let response;
      if (overviewReads && api === getOverview) {
        // Activity and product overrides can refer to the same period. Share
        // one published response without tying it to either panel's cancel.
        const key = JSON.stringify(params);
        if (!overviewReads.has(key)) overviewReads.set(key, api(params, { signal: this.signal }));
        response = overviewReads.get(key);
      } else response = api(params, { signal: request.controller.signal });
      const raw = assertCohort(await response, cohort);
      if (!this.isCurrent() || this.moduleRequests.get(name) !== request) return false;
      if (name !== "news" && raw.scope !== "global") throw new Error("データを取得できませんでした。");
      let model;
      switch (name) {
        case "environment": model = environmentModel(raw); break;
        case "usage": model = { usage: usageTrendModel(raw), tasks: taskModel(raw) }; break;
        case "activity": model = activityModel(raw); break;
        case "products": model = productsModel(raw); break;
        case "map": {
          model = regionsModel(raw);
          model.mapStage = await this.buildMapStage(model.regions, areaKey, request.controller.signal);
          if (model.mapStage.error) throw model.mapStage.error;
          break;
        }
        case "news": model = { ...newsUsageDashboardModel(raw), areaKey, cohort }; break;
      }
      if (!this.isCurrent() || this.moduleRequests.get(name) !== request) return false;
      if (name !== "news") {
        try { model.freshness = freshnessModel(raw.freshness); }
        catch { model.freshness = null; }
      }
      if (deferCommit) return { model, range, request };
      this.moduleModels.set(name, model);
      this.moduleErrors.delete(name);
      if (persist) {
        this.commitModuleRange(name, range);
        this.navigate("overview", { [overviewDateFields[name][0]]: range }, { replace: true, render: false });
      }
      this.renderAuxiliaryModule(name);
      return true;
    } catch (error) {
      if (isCancellation(error) || !this.isCurrent() || this.moduleRequests.get(name) !== request) return false;
      const message = this.moduleModels.has(name)
        ? "更新できませんでした。表示中の内容を保持しています。"
        : "データを取得できませんでした。再読込してください。";
      if (deferCommit) return { error: message, range, request };
      this.moduleErrors.set(name, message);
      this.renderAuxiliaryModule(name);
      return false;
    } finally {
      request.pending = false;
      if (this.isCurrent() && this.moduleRequests.get(name) === request) panelBusy(false);
    }
  }

  renderAuxiliaryModules() {
    for (const name of DATE_MODULES) this.renderAuxiliaryModule(name);
  }

  renderModuleFreshness(name) {
    const body = this.body(name);
    if (!body) return;
    this.warnings.clear(name);
    body.querySelector("[data-module-freshness]")?.remove();
    const model = this.moduleModels.get(name);
    const own = model?.freshness;
    const main = this.overviewFreshness;
    // One banner covers matching Chat snapshots. A panel with its own date
    // controls may retain older facts after the main snapshot is refreshed.
    if (!model || (own?.state === main?.state && own?.dataThrough === main?.dataThrough
        && own?.freshUntil === main?.freshUntil)) return;
    const warning = document.createElement("div");
    warning.className = "freshnessBanner";
    warning.dataset.moduleFreshness = name;
    warning.setAttribute("role", "status");
    body.prepend(warning);
    this.warnings.show(name, warning, own);
  }

  renderAuxiliaryModule(name) {
    if (name === "news") this.warnings.clear("news");
    const model = this.moduleModels.get(name);
    const error = this.moduleErrors.get(name);
    for (const part of this.moduleNames(name)) {
      const body = this.body(part);
      if (!body) continue;
      destroyChartsInRoot(body);
      body.replaceChildren();
    }
    if (!model) {
      for (const part of this.moduleNames(name)) {
        const body = this.body(part);
        if (body) body.innerHTML = moduleMessage(error || "読み込み中…", error ? "error" : "loading");
      }
    } else {
      try {
        if (name === "environment") this.renderEnvironment(model);
        else if (name === "usage") { this.renderUsage(model.usage); this.renderTasks(model.tasks); }
        else if (name === "activity") this.renderActivity(model);
        else if (name === "products") this.renderProducts(model);
        else if (name === "map") this.renderRegionCharts(model, model.mapStage);
        else this.renderNewsDashboard(model);
      } catch (_error) {
        for (const part of this.moduleNames(name)) this.fail(part, new Error("グラフを表示できませんでした。再読込してください。"));
      }
      if (error) {
        for (const part of this.moduleNames(name)) this.body(part)?.insertAdjacentHTML("beforeend", moduleMessage(error, "error"));
      }
    }
    if (name !== "news") this.renderModuleFreshness(name);
    if (this.moduleRequests.get(name)?.pending) {
      for (const part of this.moduleNames(name)) setBusy(this.root.querySelector(`[data-module="${part}"]`), true);
    }
  }

  renderNewsDashboard(model) {
    if (!model.available) {
      const unavailable = model.state.availability === "unavailable";
      const message = unavailable ? "利用状況を取得できませんでした。"
        : model.state.availability === "before_measurement" ? "選択した期間は計測開始前です。"
        : "利用状況の計測はまだ始まっていません。";
      for (const part of this.moduleNames("news")) this.body(part).innerHTML = moduleMessage(message, unavailable ? "error" : "empty");
      return;
    }
    const render = (name, hasRows, create, { tall = false } = {}) => {
      const body = this.body(name);
      const issue = model.issues[name];
      body.innerHTML = hasRows ? `<div class="chartBox ${tall ? "tall" : "primaryChart"}"><canvas></canvas></div>` : issue ? "" : moduleMessage("この期間の利用記録はありません。", "empty");
      if (hasRows) create(body.querySelector("canvas"));
      if (issue) body.insertAdjacentHTML("beforeend", moduleMessage(issue, "error"));
    };
    render("newsTrend", model.trend.length > 0, (canvas) => newsDashboardTrendChart(canvas, model.trend));
    render("newsShare", model.totals?.contentClicks > 0, (canvas) => newsDashboardShareChart(canvas, model.totals));
    render("newsCategories", model.newsCategories.some((row) => row.clicks > 0), (canvas) => newsCategoryRankingChart(canvas, model.newsCategories), { tall: true });
    render("societyCategories", model.societyCategories.some((row) => row.clicks > 0), (canvas) => newsCategoryRankingChart(canvas, model.societyCategories, { society: true }), { tall: true });
    const panel = this.body("newsTrend");
    this.warnings.showNews(panel, model.state);
    panel.insertAdjacentHTML("beforeend", '<button type="button" class="ghostButton" data-news-export>News・学会の利用レポートCSV</button><span role="status" data-news-export-status></span> <a data-news-download hidden>CSVをもう一度ダウンロード</a>');
    const button = panel.querySelector("[data-news-export]");
    const status = panel.querySelector("[data-news-export-status]");
    button.addEventListener("click", async () => {
      button.disabled = true;
      status.textContent = "CSVを取得中…";
      try {
        const blob = await downloadNewsReport({
          start: model.windowStart, end: model.windowEnd, cohort: model.cohort, area_key: model.areaKey,
          expected_published_run_id: model.publishedRunId, expected_roster_fingerprint: model.rosterFingerprint,
        }, { signal: this.signal });
        if (!this.isCurrent() || !button.isConnected) return;
        const url = URL.createObjectURL(blob);
        const anchor = panel.querySelector("[data-news-download]");
        if (anchor.hasAttribute("href")) URL.revokeObjectURL(anchor.href);
        anchor.href = url;
        anchor.download = `news-usage-${model.cohort}-${jstDate(model.windowStart)}-${jstDate(Date.parse(model.windowEnd) - 1)}.csv`;
        anchor.hidden = false;
        anchor.click();
        const release = () => {
          URL.revokeObjectURL(url);
          if (anchor.href === url) {
            anchor.removeAttribute("href");
            anchor.hidden = true;
          }
          window.clearTimeout(timer);
          this.signal.removeEventListener("abort", release);
        };
        const timer = window.setTimeout(release, 60 * 60 * 1000);
        this.signal.addEventListener("abort", release, { once: true });
        status.textContent = "表示中の期間・地域のNews・学会レポートのダウンロードを開始しました。";
      } catch (error) {
        if (!isCancellation(error)) status.textContent = error.message;
      } finally { button.disabled = false; }
    });
  }

  fail(name, error) {
    if (!this.isCurrent() || isCancellation(error)) return;
    const target = this.body(name);
    if (target) target.innerHTML = moduleMessage(error?.message || "データを取得できませんでした。", "error");
  }

  renderPart(name, render) {
    try { render(); } catch (error) {
      if (this.hasCommittedBody) throw error;
      this.stagedRenderFailed = true;
      destroyChartsInRoot(this.body(name));
      this.fail(name, error);
    }
  }

  renderSnapshotIssue() {
    if (!this.snapshotMismatch) return;
    const banner = this.root.querySelector("[data-freshness-banner]");
    if (!banner || banner.querySelector("[data-snapshot-mismatch]")) return;
    const notice = document.createElement("span");
    notice.dataset.snapshotMismatch = "true";
    notice.textContent = "データを更新できませんでした。再読込してください。";
    banner.hidden = false;
    banner.appendChild(notice);
  }

  clearSnapshotIssue() {
    this.root.querySelector("[data-snapshot-mismatch]")?.remove();
    const banner = this.root.querySelector("[data-freshness-banner]");
    if (banner && !banner.children.length) banner.hidden = true;
  }

  renderOverviewRefreshIssue() {
    const banner = this.root.querySelector("[data-freshness-banner]");
    if (!banner) return;
    let notice = banner.querySelector("[data-overview-refresh-error]");
    if (!notice) {
      notice = document.createElement("span");
      notice.dataset.overviewRefreshError = "true";
      notice.setAttribute("role", "alert");
      banner.appendChild(notice);
    }
    notice.textContent = this.overviewRefreshError;
    banner.hidden = false;
  }

  clearOverviewRefreshIssue() {
    this.overviewRefreshError = "";
    this.root.querySelector("[data-overview-refresh-error]")?.remove();
    const banner = this.root.querySelector("[data-freshness-banner]");
    if (banner && !banner.children.length) banner.hidden = true;
  }

  preserveCommittedRefreshFailure() {
    this.exportContextVerified = false;
    this.snapshotMismatch = false;
    this.clearSnapshotIssue();
    this.restoreCommittedScope();
    this.overviewRefreshError = "最新データを取得できませんでした。表示中の内容を保持しています。";
    this.renderOverviewRefreshIssue();
    this.setAnalyticsSnapshot(null);
  }

  renderInitialRenderFailure(error) {
    destroyChartsInRoot(this.root);
    this.root.innerHTML = this.shell();
    this.installCohortControls();
    this.installUserControls();
    this.installModuleDateControls();
    this.overviewRefreshError = "画面を表示できませんでした。再読込してください。";
    this.renderOverviewRefreshIssue();
    [...OVERVIEW_MODULES, "map", "ranking"].forEach((name) => this.fail(name, error));
    const users = this.body("users")?.querySelector("#overviewUserResults");
    if (users) users.innerHTML = moduleMessage(error?.message || "画面を描画できませんでした。", "error");
    this.setAnalyticsSnapshot(null);
  }

  snapshotEntries(results) {
    return results.map((result, index) => {
      if (result.status !== "fulfilled") return { index, receipt: "rejected", snapshotKey: "" };
      const metadata = index === 0
        ? result.value.envelope.scopeMetadata
        : result.value.scopeMetadata;
      return metadata?.available && metadata.snapshotKey
        ? { index, receipt: "complete", snapshotKey: metadata.snapshotKey }
        : { index, receipt: "legacy", snapshotKey: "" };
    });
  }

  coherentSnapshotDecision(results) {
    const entries = this.snapshotEntries(results);
    const fulfilled = entries.filter((entry) => entry.receipt !== "rejected");
    if (!fulfilled.length) {
      return {
        coherent: true,
        acceptedIndices: new Set(),
        snapshotKey: "",
        receiptGeneration: "none",
        allowExport: false,
      };
    }
    if (fulfilled.every((entry) => entry.receipt === "legacy")) {
      return {
        // A legacy response cannot authorize CSV or prove a cross-module
        // snapshot, but that missing receipt is not permission to erase
        // otherwise usable historical bodies. Render every fulfilled module
        // with the explicit legacy notice and keep export closed.
        coherent: true,
        acceptedIndices: new Set(fulfilled.map((entry) => entry.index)),
        snapshotKey: "",
        receiptGeneration: "legacy",
        allowExport: false,
      };
    }
    const completeKeys = new Set(
      fulfilled.filter((entry) => entry.receipt === "complete").map((entry) => entry.snapshotKey),
    );
    if (fulfilled.every((entry) => entry.receipt === "complete") && completeKeys.size === 1) {
      return {
        coherent: true,
        acceptedIndices: new Set(fulfilled.map((entry) => entry.index)),
        snapshotKey: fulfilled[0].snapshotKey,
        receiptGeneration: "complete",
        // A failed sibling API may be rendered as a local module error on the
        // first load, but it is not a complete export snapshot.
        allowExport: fulfilled.length === entries.length,
      };
    }
    return {
      coherent: false,
      acceptedIndices: new Set(),
      snapshotKey: "",
      receiptGeneration: "none",
      allowExport: false,
    };
  }

  boundedSnapshotDecision(results) {
    const entries = this.snapshotEntries(results);
    let snapshotKey = entries[0]?.receipt === "complete" ? entries[0].snapshotKey : "";
    if (!snapshotKey) {
      const counts = new Map();
      entries.slice(1).forEach((entry) => {
        if (entry.receipt === "complete") counts.set(entry.snapshotKey, (counts.get(entry.snapshotKey) || 0) + 1);
      });
      const ranked = [...counts.entries()].sort((left, right) => right[1] - left[1]);
      if (ranked[0]?.[1] >= 2 && ranked[0][1] !== ranked[1]?.[1]) snapshotKey = ranked[0][0];
    }
    return {
      snapshotKey,
      receiptGeneration: snapshotKey ? "complete" : "none",
      acceptedIndices: new Set(entries.flatMap((entry) => (
        snapshotKey && entry.receipt === "complete" && entry.snapshotKey === snapshotKey
          ? [entry.index]
          : []
      ))),
      allowExport: false,
    };
  }

  async fetchSnapshotSet(context, asOf) {
    return Promise.allSettled([
      getOverview(
        { ...requestDateRange(context, asOf), area_key: context.areaKey, cohort: context.cohort },
        { signal: this.signal },
      ).then((raw) => assertCohort(raw, context.cohort)).then((raw) => ({
        envelope: overviewEnvelope(raw),
        models: {
          kpis: capturedModel(() => kpisModel(raw)),
          activity: capturedModel(() => activityModel(raw)),
          products: capturedModel(() => productsModel(raw)),
        },
      })),
      getRegions(
        { ...requestDateRange(context, asOf), cohort: context.cohort },
        { signal: this.signal },
      ).then((raw) => regionsModel(assertCohort(raw, context.cohort))),
      getOverviewUsers({
        ...requestDateRange(context, asOf),
        area_key: context.areaKey,
        cohort: context.cohort,
        q: context.query,
        activity: context.activity,
        sort: context.sort,
        filters: JSON.stringify(context.filters || {}),
      }, { signal: this.signal }).then((raw) => usersModel(assertCohort(raw, context.cohort), "global")),
    ]);
  }

  usesMainPeriod(name, range, snapshotRanges) {
    if (snapshotRanges) return snapshotRanges.has(name) && this.moduleRequests.get(name) === snapshotRanges.get(name);
    return sameRange(this.moduleRanges[name], range);
  }

  async prepareMapStage(results, acceptedIndices, context, snapshotRanges) {
    const regionsResult = results[1];
    if (regionsResult.status !== "fulfilled" || !acceptedIndices.has(1) || !this.usesMainPeriod("map", normalizeDateRange(context), snapshotRanges)) {
      return { container: null, legend: null, error: null };
    }
    return this.buildMapStage(regionsResult.value.regions, context.areaKey, this.signal);
  }

  async buildMapStage(regions, areaKey, signal) {
    try {
      const container = document.createElement("div");
      container.id = "japanMap";
      container.className = "mapCanvas";
      await renderJapanMap(container, regions, {
        selectedAreaKey: areaKey,
        onSelect: (key) => this.setArea(key === this.areaKey ? "" : key),
        signal,
      });
      const legend = document.createElement("div");
      legend.className = "mapLegend";
      legend.setAttribute("aria-label", "地図の色の説明");
      legend.innerHTML = "<span>低い</span><i></i><span>高い</span>";
      return { container, legend, error: null };
    } catch (error) {
      return { container: null, legend: null, error };
    }
  }

  async loadSnapshotTransaction(context = this.currentContext(), snapshotRanges, asOf = new Date().toISOString()) {
    const transactionGeneration = ++this.snapshotTransactionGeneration;
    const operationGeneration = ++this.operationGeneration;
    this.setAnalyticsSnapshot(null);
    let lastResults = null;
    for (let attempt = 0; attempt < MAX_SNAPSHOT_ATTEMPTS; attempt += 1) {
      const results = await this.fetchSnapshotSet(context, asOf);
      if (
        !this.isCurrent()
        || transactionGeneration !== this.snapshotTransactionGeneration
        || operationGeneration !== this.operationGeneration
      ) return false;
      lastResults = results;
      if (this.hasCommittedBody && results.some((result) => result.status !== "fulfilled")) {
        this.preserveCommittedRefreshFailure();
        return false;
      }
      if (
        this.hasCommittedBody
        && results[0].status === "fulfilled"
        && Object.values(results[0].value.models).some((result) => result.status === "rejected")
      ) {
        this.preserveCommittedRefreshFailure();
        return false;
      }
      const decision = this.coherentSnapshotDecision(results);
      if (!decision.coherent) continue;
      if (this.hasCommittedSnapshot && decision.receiptGeneration === "legacy") {
        this.snapshotMismatch = true;
        this.clearOverviewRefreshIssue();
        this.restoreCommittedScope();
        this.renderSnapshotIssue();
        this.setAnalyticsSnapshot(null);
        return false;
      }
      const mapStage = await this.prepareMapStage(results, decision.acceptedIndices, context, snapshotRanges);
      if (
        !this.isCurrent()
        || transactionGeneration !== this.snapshotTransactionGeneration
        || operationGeneration !== this.operationGeneration
      ) return false;
      if (mapStage.error && this.hasCommittedBody) {
        this.preserveCommittedRefreshFailure();
        return false;
      }
      const listDiagnostics = results[2]?.value?.contentDiagnostics;
      const siblingDiagnostics = [results[0]?.value?.envelope?.contentDiagnostics, results[1]?.value?.contentDiagnostics];
      const diagnosticsMatch = siblingDiagnostics.every((item) => item?.rosterDiagnosticsAvailable
        && item.rosterIsolatedCount === listDiagnostics?.rosterIsolatedCount
        && item.issues.every((issue) => Object.hasOwn(item.rosterIssueCounts, issue.replace(/^roster_/, ""))));
      const overviewHealthy = results[0]?.status === "fulfilled"
        && Object.values(results[0].value.models).every((result) => result.status === "fulfilled");
      const commitDecision = {
        ...decision,
        allowExport: decision.allowExport && diagnosticsMatch && overviewHealthy && !mapStage.error,
      };
      try {
        const committed = await this.commitSnapshotResults(
          results,
          transactionGeneration,
          operationGeneration,
          commitDecision,
          context,
          asOf,
          mapStage, snapshotRanges,
        );
        if (!committed) return false;
        this.snapshotKey = decision.snapshotKey;
        this.snapshotMismatch = false;
        return true;
      } catch (error) {
        if (isCancellation(error)) throw error;
        if (this.hasCommittedBody) this.preserveCommittedRefreshFailure();
        else this.renderInitialRenderFailure(error);
        return false;
      }
    }
    if (
      !this.isCurrent()
      || transactionGeneration !== this.snapshotTransactionGeneration
      || operationGeneration !== this.operationGeneration
    ) return false;
    this.snapshotMismatch = true;
    const error = new Error("データを更新できませんでした。再読込してください。");
    if (this.hasCommittedBody) {
      this.clearOverviewRefreshIssue();
      this.restoreCommittedScope();
      this.renderSnapshotIssue();
      this.setAnalyticsSnapshot(null);
      return false;
    }
    const decision = this.boundedSnapshotDecision(lastResults);
    const mapStage = await this.prepareMapStage(lastResults, decision.acceptedIndices, context, snapshotRanges);
    if (
      !this.isCurrent()
      || transactionGeneration !== this.snapshotTransactionGeneration
      || operationGeneration !== this.operationGeneration
    ) return false;
    try {
      const committed = await this.commitSnapshotResults(
        lastResults,
        transactionGeneration,
        operationGeneration,
        { ...decision, mismatchError: error },
        context,
        asOf,
        mapStage, snapshotRanges,
      );
      if (!committed) return false;
      this.snapshotKey = decision.snapshotKey;
    } catch (renderError) {
      if (isCancellation(renderError)) throw renderError;
      this.renderInitialRenderFailure(renderError);
      return false;
    }
    if (
      !this.isCurrent()
      || transactionGeneration !== this.snapshotTransactionGeneration
      || operationGeneration !== this.operationGeneration
    ) return false;
    this.renderSnapshotIssue();
    this.setAnalyticsSnapshot(null);
    return false;
  }

  async commitSnapshotResults(results, transactionGeneration, operationGeneration, {
    acceptedIndices,
    allowExport,
    receiptGeneration,
    snapshotKey,
    mismatchError = null,
  }, context, asOf, mapStage, snapshotRanges) {
    if (
      !this.isCurrent()
      || transactionGeneration !== this.snapshotTransactionGeneration
      || operationGeneration !== this.operationGeneration
    ) return false;
    const mainRange = normalizeDateRange(context);
    const fromSnapshot = SNAPSHOT_MODULES.filter((name) => this.usesMainPeriod(name, mainRange, snapshotRanges));
    const liveRoot = this.root;
    const stageRoot = document.createElement("div");
    const previousContext = this.currentContext();
    // Pagination is a local view over the fetched user collection. It does not
    // invalidate a full snapshot fetch, but the atomic commit must honor the
    // latest page selected while that fetch was in flight.
    const commitContext = { ...context, page: previousContext.page };
    const publishSnapshot = this.setAnalyticsSnapshot;
    let stagedSnapshot = null;
    this.root = stageRoot;
    this.setAnalyticsSnapshot = (metadata) => {
      stagedSnapshot = metadata ? { ...metadata } : null;
    };
    this.preset = commitContext.preset;
    this.start = commitContext.start || "";
    this.end = commitContext.end || "";
    this.areaKey = commitContext.areaKey;
    this.cohort = commitContext.cohort;
    this.query = commitContext.query;
    this.activity = commitContext.activity;
    this.sort = commitContext.sort;
    this.filters = commitContext.filters || {};
    this.page = commitContext.page;
    this.staging = true;
    this.stagedRenderFailed = false;
    try {
      stageRoot.innerHTML = this.shell();
      this.installCohortControls();
      this.installUserControls();
      this.commitContext(commitContext);
      const [overviewResult, regionsResult, usersResult] = results;
      const publication = acceptedIndices.has(0) ? overviewResult.value.envelope : null;
      const publicationStatus = stageRoot.querySelector("[data-publication-status]");
      const freshness = publication?.freshness;
      const source = publication?.analyticsQuality?.sourcePipeline;
      const notes = [];
      if (freshness?.state === "stale" && Number.isFinite(Date.parse(freshness.dataThrough))) {
        notes.push(`集計対象は ${displayDateTime(freshness.dataThrough)}（日本時間）まで。`);
      }
      if (source?.quarantinedEventCount > 0) notes.push(`取込時に除外されたイベントは ${source.quarantinedEventCount}件です。`);
      if (source?.unattributedQuestionCount > 0) {
        notes.push(`今回の集計でBUを確認できず、初回質問数に含めていない質問が${source.unattributedQuestionCount}件あります。`);
      }
      if (source?.diagnosticsStatus === "unavailable") notes.push("取込状態を確認できません。");
      notes.push(...(publication?.metadataIssues || []));
      const missing = ["全体指標", "地域", "ユーザー一覧"].filter((_, index) => !acceptedIndices.has(index));
      if (missing.length) notes.push(`未取得の項目：${missing.join("、")}。`);
      publicationStatus.textContent = [...new Set(notes)].join(" ");
      publicationStatus.hidden = !notes.length;
      const resultError = (result, index) => (
        result.status === "fulfilled" && !acceptedIndices.has(index)
          ? mismatchError
          : result.reason
      );
      if (overviewResult.status === "fulfilled" && acceptedIndices.has(0)) {
        this.renderOverviewPayload(overviewResult.value, fromSnapshot);
      } else if (!isCancellation(resultError(overviewResult, 0))) {
        const error = resultError(overviewResult, 0);
        OVERVIEW_MODULES.forEach((name) => this.fail(name, error));
      }
      if (regionsResult.status === "fulfilled" && acceptedIndices.has(1)) {
        this.renderRegionsModel(regionsResult.value, mapStage, fromSnapshot.includes("map"));
      } else if (!isCancellation(resultError(regionsResult, 1))) {
        const error = resultError(regionsResult, 1);
        this.fail("map", error);
        this.fail("ranking", error);
        stageRoot.querySelector("[data-summary-total]").textContent = "人数を確認できません";
      }
      if (
        !this.isCurrent()
        || transactionGeneration !== this.snapshotTransactionGeneration
        || operationGeneration !== this.operationGeneration
      ) {
        throw new DOMException("overview transaction superseded", "AbortError");
      }
      if (usersResult.status === "fulfilled" && acceptedIndices.has(2)) {
        this.commitUsersModel(usersResult.value, { allowExport });
      } else if (!isCancellation(resultError(usersResult, 2))) {
        const error = resultError(usersResult, 2);
        const target = this.body("users")?.querySelector("#overviewUserResults");
        if (target) target.innerHTML = moduleMessage(error?.message || "ユーザーを取得できませんでした。", "error");
        this.setAnalyticsSnapshot(null);
      }
      if (
        !this.isCurrent()
        || transactionGeneration !== this.snapshotTransactionGeneration
        || operationGeneration !== this.operationGeneration
      ) {
        throw new DOMException("overview transaction superseded", "AbortError");
      }
      this.root = liveRoot;
      this.setAnalyticsSnapshot = publishSnapshot;
      this.staging = false;
      const auxiliaryPanels = DATE_MODULES.filter((name) => !fromSnapshot.includes(name))
        .flatMap((name) => this.moduleNames(name))
        .map((name) => ({ name, panel: liveRoot.querySelector(`[data-module="${name}"]`) }))
        .filter(({ panel }) => panel);
      const dateHosts = fromSnapshot.map((name) => liveRoot.querySelector(`[data-module-date="${name}"]`));
      const previouslyCommittedCanvases = [...liveRoot.querySelectorAll("canvas")]
        .filter((canvas) => !auxiliaryPanels.some(({ panel }) => panel.contains(canvas)));
      const restorePopovers = [...this.moduleDateControls.values()]
        .map((control) => control?.preserveOpenPopover());
      liveRoot.replaceChildren(...stageRoot.childNodes);
      this.overviewFreshness = freshness;
      this.warnings.show("chat", liveRoot.querySelector("[data-publication-freshness]"), freshness, publication?.analyticsQuality);
      // These modules own their requests, dates, and charts independently.
      // Carry their existing panels through the main snapshot commit.
      for (const { name, panel } of auxiliaryPanels) {
        liveRoot.querySelector(`[data-module="${name}"]`).replaceWith(panel);
      }
      for (const host of dateHosts) {
        if (host) liveRoot.querySelector(`[data-module-date="${host.dataset.moduleDate}"]`).replaceWith(host);
      }
      for (const name of fromSnapshot) {
        const model = name === "map" ? regionsResult.value : overviewResult.value?.models?.[name]?.value;
        this.moduleErrors.delete(name);
        if (model && acceptedIndices.has(name === "map" ? 1 : 0)) {
          this.moduleModels.set(name, { ...model, freshness, ...(name === "map" ? { mapStage } : {}) });
        } else this.moduleModels.delete(name);
        this.commitModuleRange(name, mainRange);
      }
      for (const name of DATE_MODULES) {
        if (name !== "news") this.renderModuleFreshness(name);
      }
      restorePopovers.forEach((restore) => restore?.());
      // replaceChildren is the atomic DOM commit point. Only after it succeeds
      // may the prior chart instances be released.
      destroyChartCanvases(previouslyCommittedCanvases);
      if (this.page !== commitContext.page) this.restoreCommittedScope();
      this.exportContextVerified = allowExport && !this.stagedRenderFailed;
      if (this.exportContextVerified && stagedSnapshot) publishSnapshot(stagedSnapshot);
      else publishSnapshot({ exportBlockedReason: stagedSnapshot?.exportBlockedReason
        || "総覧の名簿・公開版または表示内容の一致を確認できません。再読込してください。" });
      if (acceptedIndices.size > 0) {
        this.hasCommittedBody = true;
        if (receiptGeneration === "complete" && snapshotKey) {
          this.hasCommittedSnapshot = true;
        }
        this.committedReceiptGeneration = receiptGeneration;
        this.committedAsOf = asOf;
      }
      return true;
    } catch (error) {
      destroyChartsInRoot(stageRoot);
      this.root = liveRoot;
      this.setAnalyticsSnapshot = publishSnapshot;
      this.staging = false;
      this.preset = previousContext.preset;
      this.start = previousContext.start;
      this.end = previousContext.end;
      this.areaKey = previousContext.areaKey;
      this.cohort = previousContext.cohort;
      this.query = previousContext.query;
      this.activity = previousContext.activity;
      this.sort = previousContext.sort;
    this.filters = previousContext.filters || {};
      this.page = previousContext.page;
      this.stagedRenderFailed = false;
      throw error;
    }
  }

  renderOverviewPayload({ envelope, models }, fromSnapshot) {
    const selection = this.root.querySelector("[data-summary-selection]");
    if (this.areaKey) {
      selection.hidden = false;
      selection.textContent = envelope.scopeUserCount == null
        ? "選択地域の対象人数を確認できません"
        : `選択地域 ${envelope.scopeUserCount}名`;
    } else {
      selection.hidden = true;
    }
    const renderModel = (name, result, commit) => {
      if (result.status === "rejected") {
        if (this.hasCommittedBody) throw result.reason;
        this.stagedRenderFailed = true;
        this.fail(name, result.reason);
        return;
      }
      this.renderPart(name, () => commit(result.value));
    };
    renderModel("kpis", models.kpis, (model) => this.renderKpis(model));
    if (fromSnapshot.includes("activity")) renderModel("activity", models.activity, (model) => this.renderActivity(model));
    if (fromSnapshot.includes("products")) renderModel("products", models.products, (model) => this.renderProducts(model));
    if (!this.staging) this.renderAuxiliaryModules();
  }

  renderKpis(model) {
    const activeLabel = this.preset === "today" ? "DAU" : "期間利用者";
    const cards = [
      { label: activeLabel, value: displayCount(model.activeUsers), unit: "人" },
      { label: "利用率", value: displayRate(model.adoptionRate) },
      { label: "再訪率", value: displayRate(model.returnRate), note: model.returnRate == null && this.preset === "today" ? "単日では定義しません" : "2日以上利用した割合" },
      { label: "1人あたり質問", value: model.questionsPerActiveUser == null ? "-" : Number(model.questionsPerActiveUser).toFixed(1), unit: "件" },
      { label: "回答成功率（完全交付）", value: model.completeDelivery ? displayMeasuredRate(model.completeDelivery) : "計測情報なし", measurement: model.completeDelivery },
      { label: "P95応答時間", value: model.p95Latency ? displayMeasuredDuration(model.p95Latency) : "計測情報なし", measurement: model.p95Latency },
    ];
    this.body("kpis").innerHTML = `${questionAttempts(model)}<div id="kpis" class="kpiGrid">${cards.map((card) => `<article class="kpiCard ${card.measurement ? `measurementCard ${escapeHtml(card.measurement.measurementState)}` : ""}"><span>${escapeHtml(card.label)}</span><div><strong class="${String(card.value).length > 9 ? "textValue" : ""}">${escapeHtml(card.value)}</strong>${card.unit ? `<small>${escapeHtml(card.unit)}</small>` : ""}</div>${card.note ? `<small class="kpiNote">${escapeHtml(card.note)}</small>` : ""}</article>`).join("")}</div>`;
  }

  renderEnvironment(model) {
    const body = this.body("environment");
    const dimension = (measurement, rows, canvasId, missingLabel) => {
      const content = Array.isArray(rows)
        ? `<div class="chartBox compactChart"><canvas id="${canvasId}"></canvas></div>`
        : moduleMessage(`${missingLabel}の内訳を確認できません。`, "error");
      if (measurement?.measurementState === "no_usage") return moduleMessage("この期間の利用記録はありません。", "empty");
      if (measurement?.measurementState === "not_measured") return moduleMessage(`${missingLabel}の記録はありません。`, "empty");
      return content;
    };
    const hourly = Array.isArray(model.hourlyQuestions)
      ? '<div class="chartBox compactChart"><canvas id="hourChart"></canvas></div>'
      : moduleMessage("時間帯別質問を確認できません。", "error");
    body.innerHTML = `<div class="threeGrid"><article class="subPanel"><h4>時間帯別質問</h4>${hourly}</article><article class="subPanel"><h4>デバイス</h4>${dimension(model.deviceMeasurement, model.deviceDistribution, "deviceChart", "デバイス")}</article><article class="subPanel"><h4>初回質問モード</h4>${dimension(model.modeMeasurement, model.modeDistribution, "modeChart", "利用モード")}</article></div>`;
    if (body.querySelector("#hourChart")) barChart(body.querySelector("#hourChart"), model.hourlyQuestions, { label: "質問数", summary: "時間帯別の質問数" });
    if (body.querySelector("#deviceChart")) deviceChart(body.querySelector("#deviceChart"), model.deviceDistribution, "デバイス別の利用構成");
    if (body.querySelector("#modeChart")) modeChart(body.querySelector("#modeChart"), model.modeDistribution, { showShare: true });
  }

  renderUsage(model) {
    const body = this.body("usage");
    if (!Array.isArray(model.rows)) { body.innerHTML = moduleMessage("利用推移を確認できません。", "error"); return; }
    body.innerHTML = `<div class="chartBox primaryChart"><canvas id="usageChart"></canvas></div>`;
    usageTrendChart(body.querySelector("#usageChart"), model.rows);
  }

  renderTasks(model) {
    const body = this.body("tasks");
    if (model.measurement?.measurementState === "no_usage") { body.innerHTML = moduleMessage("この期間に利用記録はありません。", "empty"); return; }
    if (model.measurement?.measurementState === "not_measured") { body.innerHTML = moduleMessage("この期間の質問種類の記録はありません。", "empty"); return; }
    const content = Array.isArray(model.rows) ? '<div class="chartBox primaryChart"><canvas id="taskChart"></canvas></div>' : moduleMessage("質問種類の内訳を確認できません。", "error");
    body.innerHTML = content;
    if (body.querySelector("#taskChart")) barChart(body.querySelector("#taskChart"), model.rows, { horizontal: true, label: "質問数", color: "#2fd5c4", summary: "質問種類別の質問数" });
  }

  renderActivity(model) {
    const body = this.body("activity");
    const chartBox = (rows, id, label, className = "") => Array.isArray(rows) ? `<div class="chartBox ${className}"><canvas id="${id}"></canvas></div>` : moduleMessage(`${label}を確認できません。`, "error");
    const thresholds = activityThresholdText(model);
    const coverage = model.unclassified > 0
      ? moduleMessage(`履歴を確認できない${displayCount(model.unclassified)}人は、5区分の集計から除外しています。`, "warning") : "";
    const totals = (model.distribution || []).map((row) =>
      `<tr><th scope="row"><i class="activitySwatch ${escapeHtml(row.key)}" aria-hidden="true"></i>${escapeHtml(row.label)}</th><td>${displayCount(row.count)}人</td><td>${displayRate(row.rate)}</td></tr>`
    ).join("");
    body.innerHTML = `${coverage}<p class="activityThresholds">${thresholds}</p><div class="activityGrid"><article><h4>全体構成</h4>${chartBox(model.distribution, "activityChart", "全体構成", "donut")}${totals ? `<table class="activityCounts" aria-label="活性度別の人数と構成比"><thead><tr><th scope="col">活性度</th><th scope="col">人数</th><th scope="col">構成比</th></tr></thead><tbody>${totals}</tbody></table>` : ""}</article><article><h4>地域別構成</h4>${chartBox(model.byArea, "areaActivityChart", "地域別構成")}</article><article><h4>役割別構成</h4>${chartBox(model.byRole, "roleActivityChart", "役割別構成")}</article></div>`;
    if (body.querySelector("#activityChart")) doughnutChart(body.querySelector("#activityChart"), model.distribution, { summary: "全体の活性度構成", shareUnit: "人", showLegend: false });
    if (body.querySelector("#areaActivityChart")) stackedChart(body.querySelector("#areaActivityChart"), model.byArea, { summary: "地域別の活性度構成" });
    if (body.querySelector("#roleActivityChart")) stackedChart(body.querySelector("#roleActivityChart"), model.byRole, { summary: "役割別の活性度構成" });
  }

  renderProducts(model) {
    const body = this.body("products");
    const coverage = productCoverage(model.breakdown);
    if (!Array.isArray(model.ranking)) {
      body.innerHTML = coverage + moduleMessage("製品別の質問数を取得できません。", "error");
      return;
    }
    if (!model.ranking.length) {
      const message = model.resolution?.measurementState === "no_usage" ? "この期間に初回質問はありません。"
        : model.resolution?.measurementState === "not_measured" ? "この期間の製品情報は記録されていません。"
        : "この期間に主製品を特定できた初回質問はありません。";
      body.innerHTML = coverage + moduleMessage(message, "empty");
      return;
    }
    const hasMore = model.completeRanking && model.ranking.length > 10;
    const showAll = hasMore && this.productScope === "all";
    const rows = showAll ? model.ranking : model.ranking.slice(0, 10);
    const shownCount = rows.reduce((sum, row) => sum + row.count, 0);
    const remainder = model.breakdown && hasMore
      ? `<span>11位以下 ${displayCount(model.ranking.length - 10)}製品・${displayCount(model.breakdown.primaryProductQuestions - model.breakdown.topTenQuestions)}件</span>` : "";
    const scope = hasMore ? `<div class="productScope" role="group" aria-label="ランキングと質問種類に表示する製品">
      <button type="button" data-product-scope="top" aria-pressed="${!showAll}">上位10製品</button>
      <button type="button" data-product-scope="all" aria-pressed="${showAll}">全製品（${displayCount(model.ranking.length)}）</button></div>` : "";
    const included = showAll ? "全製品" : model.completeRanking && !hasMore ? `全${displayCount(rows.length)}製品` : "上位製品";
    const matrix = Array.isArray(model.matrix) ? productMatrix(model.matrix, rows) : moduleMessage("質問種類の内訳を取得できません。", "error");
    const manyTypes = new Set((model.matrix || []).map(row => row.task)).size > 7;
    const detailsOpen = body.querySelector(".productExplanation")?.open;
    body.innerHTML = `${coverage}<div class="productScopeBar">${scope}
      <div class="productScopeCounts"><strong>${included}の初回質問 <span data-product-metric="${showAll ? "allQuestions" : "topTenQuestions"}">${displayCount(shownCount)}</span>件</strong>${remainder}</div></div>
      <div class="productGrid${manyTypes ? " manyTypes" : ""}">
        <article class="subPanel"><h4>製品別の初回質問</h4>${productRanking(rows)}</article>
        <article class="subPanel"><h4>製品 × 質問種類</h4><p class="productMatrixUnit">初回質問は1問につき1件。複数の質問種類に該当する場合は、各種類に1件ずつ計上します。</p>${matrix}</article>
      </div>`;
    if (detailsOpen && coverage) body.querySelector(".productExplanation").open = true;
    body.querySelectorAll("[data-product-scope]").forEach(button => {
      button.addEventListener("click", () => {
        if (button.dataset.productScope === this.productScope) return;
        this.productScope = button.dataset.productScope;
        this.renderProducts(model);
        body.querySelector(`[data-product-scope="${this.productScope}"]`)?.focus({ preventScroll: true });
      });
    });
  }

  renderRegionsModel(model, mapStage, renderCharts) {
    this.root.querySelector("[data-summary-total]").textContent = model.scopeUserCount == null
      ? "人数を確認できません"
      : `${model.scopeUserCount}名`;
    this.renderAreaChip(model.regions);
    if (renderCharts) this.renderRegionCharts(model, mapStage);
  }

  renderRegionCharts(model, mapStage) {
    this.renderRanking(model.regions, model.issues, model.contentDiagnostics?.notice || "");
    if (mapStage.error) this.fail("map", mapStage.error);
    else if (mapStage.container && mapStage.legend) {
      this.body("map").replaceChildren(mapStage.container, mapStage.legend);
    }
  }

  renderRanking(rows, issues = [], diagnosticsNotice = "") {
    const body = this.body("ranking");
    body.innerHTML = `<div id="regionRanking" class="rankingList">${rows.map((row, index) => `<button class="rankingRow ${row.areaKey === this.areaKey ? "isSelected" : ""}" data-area="${escapeHtml(row.areaKey)}" aria-pressed="${row.areaKey === this.areaKey}"><b>${index + 1}</b><span class="rankingLabel"><strong>${escapeHtml(row.area)}</strong><small>${displayCount(row.activeUsers)} / ${displayCount(row.rosterUsers)}人 · ${displayCount(row.questions)}件</small></span><span class="rankingValue">${displayRate(row.adoptionRate)}</span><i class="rankingBar" style="--bar:${Math.max(0, Math.min(100, Number(row.adoptionRate || 0) * 100))}%"></i></button>`).join("") || moduleMessage("この期間に地域利用はありません。", "empty")}</div>`;
    body.querySelectorAll(".rankingRow").forEach((button) => button.addEventListener("click", () => this.setArea(button.dataset.area === this.areaKey ? "" : button.dataset.area)));
  }

  renderAreaChip(rows) {
    const selected = rows.find((row) => row.areaKey === this.areaKey)?.area || this.areaKey;
    this.root.querySelector("#areaChip").innerHTML = selected ? `<button class="filterChip" id="clearArea" aria-label="${escapeHtml(selected)}の絞り込みを解除">${escapeHtml(selected)} <span aria-hidden="true">×</span></button>` : "";
    this.root.querySelector("#clearArea")?.addEventListener("click", () => this.setArea(""));
  }

  installUserControls() {
    const body = this.body("users");
    body.innerHTML = `${userTableToolbar("overviewUserSearch",this.query)}<div id="overviewUserResults">${moduleMessage("読み込み中…", "loading")}</div><div data-users-pagination></div>`;
    body.querySelector("#overviewUserSearch").addEventListener("input", (event) => {
      if (!validRosterInput(event.target)) return;
      this.updateUserCollection({ query: analyticsRosterId(event.target.value), page: 1 });
      this.setAnalyticsSnapshot(null);
      window.clearTimeout(this.userSearchTimer);
      this.userSearchTimer = window.setTimeout(() => this.refreshUsers(), 250);
    });
    body.querySelector("[data-clear-filters]").addEventListener("click", () => {
      this.updateUserCollection({ filters: {}, query: "", activity: "", page: 1 });
      this.commitContext(this.currentContext());
      this.refreshUsers();
    });
  }

  async refreshUsers() {
    const generation = ++this.operationGeneration;
    this.setAnalyticsSnapshot(null);
    const committedAsOfMs = Date.parse(this.committedAsOf);
    if (
      !Number.isFinite(committedAsOfMs)
      || Math.abs(Date.now() - committedAsOfMs) >= MAX_COMMITTED_ANCHOR_AGE_MS
    ) {
      await this.runSnapshotTransaction(this.currentContext());
      return;
    }
    try {
      const raw = await getOverviewUsers({
        ...requestDateRange(this.currentContext(), this.committedAsOf),
        area_key: this.areaKey,
        cohort: this.cohort,
        q: this.query,
        activity: this.activity,
        sort: this.sort,
        filters: JSON.stringify(this.filters),
      }, { signal: this.signal });
      if (!this.isCurrent() || generation !== this.operationGeneration) return;
      const model = usersModel(assertCohort(raw, this.cohort), "global");
      const incomingReceiptGeneration = model.scopeMetadata.available ? "complete" : "legacy";
      const receiptGenerationChanged = this.committedReceiptGeneration !== "none"
        && incomingReceiptGeneration !== this.committedReceiptGeneration;
      const completeKeyChanged = incomingReceiptGeneration === "complete"
        && this.committedReceiptGeneration === "complete"
        && model.scopeMetadata.snapshotKey !== this.snapshotKey;
      if (!this.exportContextVerified || this.snapshotMismatch || receiptGenerationChanged || completeKeyChanged) {
        await this.runSnapshotTransaction(this.currentContext());
        return;
      }
      this.commitUsersModel(model);
    } catch (error) {
      if (isCancellation(error)) throw error;
      if (generation !== this.operationGeneration) return;
      const target = this.body("users")?.querySelector("#overviewUserResults");
      if (this.userModel) {
        this.userRefreshError = "ユーザー一覧を更新できませんでした。表示中の内容を保持しています。";
        this.renderUserRows();
      } else if (target) {
        target.innerHTML = moduleMessage(error?.message || "ユーザーを取得できませんでした。", "error");
      }
      this.setAnalyticsSnapshot(null);
    }
  }

  commitUsersModel(model, { allowExport = true } = {}) {
    if (
      allowExport
      && model.scopeMetadata.available
      && model.contentDiagnostics.exportAvailable === true
    ) this.setAnalyticsSnapshot({ ...model.scopeMetadata, exportNotice: model.contentDiagnostics.notice });
    else this.setAnalyticsSnapshot({ exportBlockedReason: model.contentDiagnostics?.notice
      ? `CSVを作成できません。対象名簿・ラベルの範囲を確認してください。 ${model.contentDiagnostics.notice}`
      : "公開版と対象期間の一致を確認できません。再読込してください。" });
    this.userRefreshError = "";
    this.userModel = model;
    this.renderUserRows();
  }

  updateUserCollection({ query = this.query, activity = this.activity, sort = this.sort, filters = this.filters, page = this.page }) {
    const serverFilterChanged = query !== this.query
      || activity !== this.activity
      || sort !== this.sort || JSON.stringify(filters) !== JSON.stringify(this.filters);
    if (serverFilterChanged) ++this.operationGeneration;
    this.query = query;
    this.activity = activity;
    this.sort = sort;
    this.filters = filters;
    this.page = page;
    this.navigate("overview", { overviewQuery: query, overviewActivity: activity, overviewSort: sort, overviewFilters: filters, overviewPage: page }, { replace: true, render: false });
    this.renderUserRows();
  }

  renderUserRows() {
    const target = this.body("users")?.querySelector("#overviewUserResults");
    if (!target || !this.userModel) return;
    const rows = [...this.userModel.users];
    const page = paginate(rows, this.page, this.compactCollection.matches ? 6 : 15);
    if (page.page !== this.page) {
      this.page = page.page;
      if (!this.staging) this.navigate("overview", { overviewPage: this.page }, { replace: true, render: false });
    }
    const filters = this.activity ? {...this.filters, activityLevel:[this.activity]} : this.filters;
    const body = this.body("users");
    const search = body.querySelector("#overviewUserSearch");
    body.querySelector("[data-clear-filters]").hidden = !this.query && !Object.keys(filters).length;
    const update = (choice) => {
      this.updateUserCollection({ ...choice, page: 1 });
      this.commitContext(this.currentContext());
      this.refreshUsers();
    };
    renderUserTable(target, { id: "overviewUsers", caption: COHORT_LABELS[this.cohort] + "の利用状況", all: rows, page,
      sort: this.sort, filters, query: this.query, options: this.userModel.filterOptions, range: this, search,
      onSort: (sort) => update({sort}), onFilters: (next) => update({filters:next,activity:""}),
      onOpen: (roster) => this.navigate("user", {roster}),
    });
    if (this.userRefreshError) {
      const warning = document.createElement("p");
      warning.className = "measurementNote";
      warning.dataset.userRefreshError = "";
      warning.setAttribute("role","alert");
      warning.textContent = this.userRefreshError;
      target.appendChild(warning);
    }
    const pagination = body.querySelector("[data-users-pagination]");
    pagination.innerHTML = page.total ? paginationMarkup(page) : "";
    bindPagination(pagination, page, (next) => this.updateUserCollection({page: next}));
  }
}
