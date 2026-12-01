import { validRosterInput, chooserRows, userTableToolbar, renderUserTable, employmentLabel, questionAttempts } from "../components/userTableControls.js";
import {
  getTraceMessages, getUserConversations, getUserComparisons, getUserDetail, getUsers, getNewsUsageUser, isCancellation,
  timeRangeQuery,
} from "../api/client.js";
import {
  conversationsModel, messageModel, userComparisonsModel, userDetailEnvelope,
  userNeedsModel, userProfileModel, userSummaryModel, userTrendModel, usersModel,
} from "../adapters/usersAdapter.js";
import { scopeMetadataModel } from "../adapters/overviewAdapter.js";
import { barChart, destroyChartCanvases, destroyChartsInRoot, deviceChart, doughnutChart, modeChart, trendChart } from "../components/charts.js";
import { bindPagination, bindResponsiveCollection, paginate, paginationMarkup } from "../components/collection.js";
import { escapeHtml, moduleMessage, setBusy } from "../components/dom.js";
import { MODE_LABELS } from "../viewModels/labels.js";
import { normalizeDateRange, requestDateRange } from "../components/dateRangeControl.js";
import { newsUsageDashboardModel } from "../adapters/newsUsageDashboardAdapter.js";
import { renderFreshnessBanner, PublicationWarnings } from "../components/freshnessBanner.js";
import { displayCount, displayDateTime, displayMeasuredDuration, displayMeasuredRate } from "../viewModels/formatters.js";

const DETAIL_MODULES = ["profile", "summary", "trend", "needs"];
const MAX_ANALYSIS_ANCHOR_AGE_MS = 4 * 60 * 1000;

function capturedModel(create) {
  try { return { status: "fulfilled", value: create() }; }
  catch (reason) { return { status: "rejected", reason }; }
}

export class UserAnalysisPage {
  constructor(root, {
    rosterId = "", navigate, toast, getPreset, state, signal, isCurrent,
    setAnalyticsSnapshot, analyticsAsOf = "", returnToUserList,
  }) {
    this.root = root;
    this.rosterId = rosterId;
    this.navigate = navigate;
    this.toast = toast;
    this.getPreset = getPreset;
    this.signal = signal;
    this.isCurrent = isCurrent;
    this.setAnalyticsSnapshot = setAnalyticsSnapshot;
    this.preset = state.preset;
    this.start = state.start;
    this.end = state.end;
    this.returnToUserList = returnToUserList;
    this.chooserCache = null;
    this.newsRequest = null;
    this.warnings = new PublicationWarnings(signal);
    this.analysisAsOf = analyticsAsOf || new Date().toISOString();
    this.userQuery = state.userQuery;
    this.filters = state.userFilters || {};
    this.sort = state.userSort || "id_asc";
    this.userPage = state.userPage;
    this.chooserUsers = [];
    this.conversationSpace = "lcs";
    this.selectedConversation = "";
    this.messageCursor = "";
    this.messageRequest = null;
    this.messageAbortCleanup = null;
    this.messageGeneration = 0;
    this.messageLoading = false;
    this.conversationRequest = null;
    this.conversationAbortCleanup = null;
    this.conversationGeneration = 0;
    this.operationGeneration = 0;
    this.chooserViewRevision = 0;
    this.hasCommittedView = false;
    this.staging = false;
    this.compactCollection = bindResponsiveCollection(this.signal, () => {
      if (!this.rosterId && this.root.querySelector("#userChoices")) this.renderChooserRows();
    });
  }

  async load() {
    return this.transition({
      preset: this.preset,
      start: this.start,
      end: this.end,
      roster: this.rosterId,
      userQuery: this.userQuery,
      userFilters: this.filters,
      userSort: this.sort,
      userPage: this.userPage,
    }, { initial: true });
  }

  requiresAnchorRefresh() {
    const anchorMs = Date.parse(this.analysisAsOf);
    return !Number.isFinite(anchorMs)
      || Math.abs(Date.now() - anchorMs) >= MAX_ANALYSIS_ANCHOR_AGE_MS;
  }

  renderAnchorRefreshIssue() {
    const banner = this.root.querySelector("[data-freshness-banner]");
    if (!banner) return;
    banner.hidden = false;
    let notice = banner.querySelector("[data-user-anchor-error]");
    if (!notice) {
      notice = document.createElement("span");
      notice.dataset.userAnchorError = "true";
      notice.setAttribute("role", "alert");
      banner.appendChild(notice);
    }
    notice.textContent = "分析期間を更新できませんでした。表示中の内容を保持しています。";
  }

  restoreCommittedRoute(rosterId = this.rosterId) {
    this.navigate("user", {
      preset: this.preset,
      start: this.start,
      end: this.end,
      roster: rosterId,
      userQuery: this.userQuery,
      userFilters: this.filters,
      userSort: this.sort,
      userPage: this.userPage,
    }, { replace: true, render: false });
  }

  routeState() {
    return {
      preset: this.preset,
      start: this.start,
      end: this.end,
      roster: this.rosterId,
      userQuery: this.userQuery,
      userFilters: this.filters,
      userSort: this.sort,
      userPage: this.userPage,
    };
  }

  async refreshExpiredAnchor(state) {
    return this.transition(state, { forceAnchor: true });
  }

  async transition(state, { forceAnchor = false, initial = false } = {}) {
    const generation = ++this.operationGeneration;
    const chooserViewRevision = this.chooserViewRevision;
    const liveRoot = this.root;
    const previous = {
      preset: this.preset,
      start: this.start,
      end: this.end,
      rosterId: this.rosterId,
      analysisAsOf: this.analysisAsOf,
      userQuery: this.userQuery,
      userFilters: this.filters,
      userSort: this.sort,
      userPage: this.userPage,
      chooserUsers: this.chooserUsers,
    };
    const nextPreset = state.preset || "last_7d";
    const nextRange = normalizeDateRange({ preset: nextPreset, start: state.start, end: state.end });
    const nextRosterId = state.roster || "";
    const shouldRefreshAnchor = forceAnchor || nextPreset !== this.preset || nextRange.start !== this.start || nextRange.end !== this.end || this.requiresAnchorRefresh();
    const nextAsOf = shouldRefreshAnchor ? new Date().toISOString() : this.analysisAsOf;
    const nextQuery = state.userQuery || "";
    const nextPage = Math.max(1, Number(state.userPage) || 1);
    const rosterChanging = nextRosterId !== previous.rosterId;
    let liveChooserContext = null;
    if (rosterChanging) this.cancelConversationRequest();
    if (initial) liveRoot.innerHTML = nextRosterId ? this.shell() : "";
    if (initial && !nextRosterId) this.renderChooserShell();
    if (rosterChanging && nextRosterId && !previous.rosterId) {
      const selected = [...liveRoot.querySelectorAll(".userChoice")].find((button) => button.dataset.roster === nextRosterId);
      selected?.classList.add("isSelected");
      selected?.setAttribute("aria-busy", "true");
      liveRoot.querySelector(".pageHeading")?.insertAdjacentHTML("afterend", `<section class="panel pendingUserDetail" data-pending-user>${moduleMessage("ユーザー分析を読み込んでいます…", "loading")}</section>`);
    }
    setBusy(liveRoot, true);
    this.setAnalyticsSnapshot(null);
    try {
      let chooserResult = null;
      let detailResult = null;
      if (nextRosterId) {
        [detailResult] = await Promise.allSettled([this.fetchDetailPayload(nextRosterId, nextAsOf, nextRange)]);
      }
      const missingPerson = initial && detailResult?.status === "rejected"
        && (detailResult.reason?.status === 404 || detailResult.reason?.code === "user_not_found");
      if (!nextRosterId || missingPerson) {
        const cache = this.chooserCache;
        if (previous.rosterId && !missingPerson && !shouldRefreshAnchor && cache?.asOf === nextAsOf) {
          chooserResult = { status: "fulfilled", value: cache.model };
        } else {
          [chooserResult] = await Promise.allSettled([this.fetchChooserModel(nextAsOf, nextRange)]);
        }
      }
      if (!this.isCurrent() || generation !== this.operationGeneration) return false;
      // Search and pagination are a local view over the fetched roster. They
      // must survive a full chooser refresh, but only while the server-owned
      // roster target is still the same chooser transaction. A newer roster or
      // preset transition increments operationGeneration and cannot be merged.
      if (
        !previous.rosterId
        && !nextRosterId
        && !this.rosterId
        && this.chooserViewRevision !== chooserViewRevision
      ) {
        liveChooserContext = { query: this.userQuery, page: this.userPage, filters: this.filters, sort: this.sort };
      }
      if (!initial && chooserResult?.status === "rejected") throw chooserResult.reason;
      if (!initial && nextRosterId && detailResult.status === "rejected") throw detailResult.reason;
      if (
        !initial
        && this.hasCommittedView
        && nextRosterId
        && detailResult.status === "fulfilled"
        && ["profile", "summary", "trend", "needs"]
          .some((name) => detailResult.value[name]?.status === "rejected")
      ) {
        const failed = ["profile", "summary", "trend", "needs"]
          .map((name) => detailResult.value[name])
          .find((result) => result?.status === "rejected");
        throw failed.reason;
      }
      let committedRosterId = nextRosterId;
      if (missingPerson && chooserResult?.status === "fulfilled") committedRosterId = "";
      const responseId = detailResult?.value?.profile?.value?.rosterId;
      if (responseId && /^[a-f0-9]{5}$/.test(nextRosterId) && responseId !== nextRosterId) {
        throw new Error("選択したユーザーと取得したプロフィールが一致しません。");
      }
      if (responseId && /^[a-f0-9]{5}$/.test(responseId)) committedRosterId = responseId;

      const stageRoot = document.createElement("div");
      const commitChooserContext = liveChooserContext || { query: nextQuery, page: nextPage, filters: state.userFilters || {}, sort: state.userSort || "id_asc" };
      const publishSnapshot = this.setAnalyticsSnapshot;
      let stagedSnapshot = null;
      let chooserRouteNeedsSync = false;
      let carriedConversation = false;
      let carriedConversationPanel = null;
      let carriedConversationParent = null;
      let carriedConversationNextSibling = null;
      this.root = stageRoot;
      this.setAnalyticsSnapshot = (metadata) => { stagedSnapshot = metadata ? { ...metadata } : null; };
      this.preset = nextPreset;
      this.start = nextRange.start;
      this.end = nextRange.end;
      this.analysisAsOf = nextAsOf;
      this.userQuery = commitChooserContext.query;
      this.filters = commitChooserContext.filters;
      this.sort = commitChooserContext.sort;
      this.userPage = commitChooserContext.page;
      this.rosterId = committedRosterId;
      this.staging = true;
      try {
        if (!committedRosterId) {
          this.renderChooserShell();
          if (chooserResult.status === "fulfilled") this.commitChooserModel(chooserResult.value);
          else {
            const error = chooserResult.reason;
            renderFreshnessBanner(stageRoot.querySelector("[data-freshness-banner]"), null, null, [error?.message || "ユーザーを取得できません。"]) ;
            stageRoot.querySelector("#userChoices").innerHTML = moduleMessage(error?.message || "ユーザーを取得できません。", "error");
          }
        } else {
          stageRoot.innerHTML = this.shell();
          stageRoot.querySelector("#changeUser").addEventListener("click", this.returnToUserList);
          // The first usable body is assembled module by module. A local
          // chart/DOM failure must fail only that module and must not replace
          // the valid profile, summary and sibling needs with the chooser.
          // Once a complete view exists, strict mode keeps the previously
          // committed transaction intact on a failed refresh.
          if (detailResult.status === "fulfilled") {
            this.commitDetailPayload(detailResult.value, { strictRender: this.hasCommittedView });
          }
          else {
            const error = detailResult.reason;
            DETAIL_MODULES.forEach((name) => this.fail(name, error));
            renderFreshnessBanner(stageRoot.querySelector("[data-freshness-banner]"), null, null, [error?.message || "個人分析を取得できません。"]) ;
          }
        }
        if (!this.isCurrent() || generation !== this.operationGeneration) {
          throw new DOMException("user analysis transaction superseded", "AbortError");
        }
        chooserRouteNeedsSync = !committedRosterId && this.userPage !== commitChooserContext.page;
        if (
          committedRosterId
          && committedRosterId === previous.rosterId
          && this.hasCommittedView
        ) {
          const previousPanel = liveRoot.querySelector('[data-module="conversations"]');
          const stagedPanel = stageRoot.querySelector('[data-module="conversations"]');
          if (previousPanel?.querySelector(".conversationJourney") && stagedPanel) {
            carriedConversation = true;
            carriedConversationPanel = previousPanel;
            carriedConversationParent = previousPanel.parentNode;
            carriedConversationNextSibling = previousPanel.nextSibling;
            stagedPanel.replaceWith(previousPanel);
          }
        }
        this.root = liveRoot;
        this.setAnalyticsSnapshot = publishSnapshot;
        this.staging = false;
        if (!carriedConversation) this.messageRequest?.abort();
        const previouslyCommittedCanvases = [...liveRoot.querySelectorAll("canvas")];
        if (committedRosterId && committedRosterId === previous.rosterId) {
          const previousNews = liveRoot.querySelector('[data-module="news"]');
          if (previousNews?.dataset.loaded === "true") stageRoot.querySelector('[data-module="news"]')?.replaceWith(previousNews);
        }
        liveRoot.replaceChildren(...stageRoot.childNodes);
        const shown = committedRosterId ? detailResult.value?.envelope : chooserResult.value;
        if (shown) {
          this.warnings.show("chat", liveRoot.querySelector("[data-freshness-banner]"),
            shown.freshness, shown.analyticsQuality, shown.metadataIssues);
        } else this.warnings.clear("chat");
        if (!committedRosterId || committedRosterId !== previous.rosterId) this.warnings.clear("news");
        destroyChartCanvases(previouslyCommittedCanvases);
        publishSnapshot(stagedSnapshot);
        this.hasCommittedView = true;
        if (!committedRosterId && chooserResult.status === "fulfilled") {
          this.chooserCache = { asOf: nextAsOf, model: chooserResult.value };
        } else if (this.chooserCache?.model.scopeMetadata?.publishedRunId !== stagedSnapshot?.publishedRunId
          || this.chooserCache?.model.scopeMetadata?.newsPublishedRunId !== stagedSnapshot?.newsPublishedRunId) {
          this.chooserCache = null;
        }
        // Staging may clamp a now-invalid page after a roster shrinks. URL
        // normalization is a post-commit side effect: never expose the staged
        // route before the new chooser DOM has committed successfully.
        if (chooserRouteNeedsSync) this.restoreCommittedRoute("");
      } catch (error) {
        if (carriedConversationPanel && carriedConversationParent && !liveRoot.contains(carriedConversationPanel)) {
          if (carriedConversationNextSibling?.parentNode === carriedConversationParent) {
            carriedConversationParent.insertBefore(carriedConversationPanel, carriedConversationNextSibling);
          } else {
            carriedConversationParent.appendChild(carriedConversationPanel);
          }
        }
        destroyChartsInRoot(stageRoot);
        this.root = liveRoot;
        this.setAnalyticsSnapshot = publishSnapshot;
        this.staging = false;
        throw error;
      }

      if (
        initial
        && nextRosterId
        && !committedRosterId
        && detailResult.status === "rejected"
      ) {
        this.toast("対象ユーザーは停用済み、または分析対象外です。ユーザー管理から確認してください。", "error");
        this.restoreCommittedRoute("");
      }
      if (initial && committedRosterId && committedRosterId !== nextRosterId) this.restoreCommittedRoute(committedRosterId);
      if (committedRosterId && !carriedConversation) {
        const openHistory = liveRoot.querySelector("[data-open-conversations]");
        openHistory.addEventListener("click", () => this.loadConversations(), { once: true });
        openHistory.disabled = false;
      }
      this.comparisonRequest?.abort();
      if (committedRosterId && detailResult?.value?.envelope.comparisonsDeferred === true) {
        void this.loadComparisons(detailResult.value, committedRosterId, nextRange, nextAsOf, generation);
      }
      if (committedRosterId) void this.loadNewsUsage(committedRosterId, nextRange, nextAsOf);
      return true;
    } catch (error) {
      if (isCancellation(error)) throw error;
      if (!this.isCurrent() || generation !== this.operationGeneration) return false;
      if (
        !liveChooserContext
        && !previous.rosterId
        && !nextRosterId
        && !this.rosterId
        && this.chooserViewRevision !== chooserViewRevision
      ) {
        liveChooserContext = { query: this.userQuery, page: this.userPage, filters: this.filters, sort: this.sort };
      }
      this.root = liveRoot;
      this.preset = previous.preset;
      this.start = previous.start;
      this.end = previous.end;
      this.rosterId = previous.rosterId;
      this.analysisAsOf = previous.analysisAsOf;
      this.userQuery = liveChooserContext?.query ?? previous.userQuery;
      this.userPage = liveChooserContext?.page ?? previous.userPage;
      this.filters = liveChooserContext?.filters ?? previous.userFilters;
      this.sort = liveChooserContext?.sort ?? previous.userSort;
      this.chooserUsers = previous.chooserUsers;
      if (this.hasCommittedView) {
        this.restoreCommittedRoute();
        this.renderAnchorRefreshIssue();
      } else {
        this.renderChooserShell();
        renderFreshnessBanner(liveRoot.querySelector("[data-freshness-banner]"), null, null, [error?.message || "ユーザー分析を取得できません。"]) ;
        liveRoot.querySelector("#userChoices").innerHTML = moduleMessage(error?.message || "ユーザー分析を取得できません。", "error");
      }
      this.setAnalyticsSnapshot(null);
      return false;
    } finally {
      if (this.isCurrent() && generation === this.operationGeneration) {
        setBusy(liveRoot, false);
        liveRoot.querySelector("[data-pending-user]")?.remove();
        liveRoot.querySelectorAll(".userChoice.isSelected").forEach((button) => { button.classList.remove("isSelected"); button.removeAttribute("aria-busy"); });
      }
    }
  }

  shell() {
    return `<div class="pageHeading userAnalysisHeading"><div><h2>ユーザー分析</h2></div><button class="ghostButton" id="changeUser">ユーザー一覧に戻る</button></div>
      <div class="freshnessBanner" data-freshness-banner data-state="loading">更新状況を確認中です。</div>
      <section class="panel" data-module="profile"><div data-module-body>${moduleMessage("読み込み中…")}</div></section>
      <section class="panel" data-module="summary"><div class="panelHead"><h3><span>01</span>個人利用サマリー</h3></div><div data-module-body>${moduleMessage("読み込み中…")}</div><div class="personalNewsModule" data-module="news" aria-label="ニュース・学会の利用"><div data-module-body>${moduleMessage("読み込み中…", "loading")}</div></div></section>
      <section class="panel" data-module="trend"><div class="panelHead"><h3><span>02</span>個人利用推移</h3></div><div data-module-body>${moduleMessage("読み込み中…")}</div></section>
      <section class="panel" data-module="needs"><div class="panelHead"><h3><span>03</span>ユーザーニーズ傾向</h3></div><div data-module-body>${moduleMessage("読み込み中…")}</div></section>
      <section class="panel" data-module="conversations"><div class="panelHead"><h3><span>04</span>会話ジャーニー</h3></div><div data-module-body><button type="button" class="ghostButton" data-open-conversations disabled>会話一覧を開く</button></div></section>`;
  }

  body(name) { return this.root.querySelector(`[data-module="${name}"] [data-module-body]`); }

  fail(name, error) {
    if (!this.isCurrent() || isCancellation(error)) return;
    const target = this.body(name);
    if (target) target.innerHTML = moduleMessage(error?.message || "データを取得できませんでした。", "error");
  }

  renderChooserShell() {
    this.root.innerHTML = `<div class="pageHeading"><h2>ユーザー分析</h2></div><div class="freshnessBanner" data-freshness-banner data-state="loading">更新状況を確認中です。</div><section class="panel chooserPanel">${userTableToolbar("userSearch",this.userQuery)}<div id="userChoices" class="userChoices">${moduleMessage("読み込み中…", "loading")}</div><div id="userChooserPagination"></div></section>`;
  }

  async fetchChooserModel(asOf = this.analysisAsOf, preset = { preset: this.preset, start: this.start, end: this.end }) {
    return usersModel(await getUsers(
      timeRangeQuery(preset, asOf),
      { signal: this.signal },
    ));
  }

  commitChooserModel(model) {
    renderFreshnessBanner(
      this.root.querySelector("[data-freshness-banner]"),
      model.freshness,
      null,
      model.metadataIssues,
    );
    this.chooserUsers = model.users;
    this.chooserOptions = model.filterOptions;
    const search = this.root.querySelector("#userSearch");
    search.addEventListener("input", () => {
      if (!validRosterInput(search, { localPrefix: true })) return;
      this.userQuery = search.value.trim().toLowerCase();
      this.updateChooserTable();
    });
    this.root.querySelector("[data-clear-filters]").addEventListener("click", () => {
      this.filters = {};
      this.userQuery = search.value = "";
      validRosterInput(search);
      this.updateChooserTable();
    });
    this.renderChooserRows();
  }

  updateChooserTable() {
    this.userPage = 1;
    this.chooserViewRevision += 1;
    this.navigate("user", { ...this.routeState(), roster: "" }, { replace: true, render: false });
    this.renderChooserRows();
  }

  renderChooserRows() {
    const rows = chooserRows(this.chooserUsers, this.filters, this.userQuery, this.sort);
    const page = paginate(rows, this.userPage, this.compactCollection.matches ? 8 : 15);
    if (page.page !== this.userPage) {
      this.userPage = page.page;
      if (!this.staging) {
        this.chooserViewRevision += 1;
        this.navigate("user", { roster: "", userQuery: this.userQuery, userPage: page.page }, { replace: true, render: false });
      }
    }
    const choices = this.root.querySelector("#userChoices");
    const pagination = this.root.querySelector("#userChooserPagination");
    const search = this.root.querySelector("#userSearch");
    this.root.querySelector("[data-clear-filters]").hidden = !this.userQuery && !Object.keys(this.filters).length;
    renderUserTable(choices, { id: "chooserUsers", caption: "ユーザー分析の利用者一覧", all: this.chooserUsers, page,
      sort: this.sort, filters: this.filters, query: this.userQuery, options: this.chooserOptions, range: this, search,
      onSort: (sort) => { this.sort = sort; this.updateChooserTable(); },
      onFilters: (filters) => { this.filters = filters; this.updateChooserTable(); },
      onOpen: (roster) => this.navigate("user", { roster }),
    });
    pagination.innerHTML = page.total ? paginationMarkup(page) : "";
    bindPagination(pagination, page, (next) => {
      this.chooserViewRevision += 1;
      this.userPage = next;
      this.navigate("user", { roster: "", userQuery: this.userQuery, userPage: next }, { replace: true, render: false });
      this.renderChooserRows();
    });
  }

  prepareDetailPayload(raw) {
    return {
      envelope: userDetailEnvelope(raw),
      profile: capturedModel(() => userProfileModel(raw)),
      summary: capturedModel(() => ({
        summary: userSummaryModel(raw),
        comparisons: raw.comparisonsDeferred === true ? null : userComparisonsModel(raw),
      })),
      trend: capturedModel(() => userTrendModel(raw)),
      needs: capturedModel(() => userNeedsModel(raw)),
    };
  }

  async fetchDetailPayload(rosterId = this.rosterId, asOf = this.analysisAsOf, preset = { preset: this.preset, start: this.start, end: this.end }) {
    const raw = await getUserDetail(
      rosterId,
      { ...timeRangeQuery(preset, asOf), defer_comparisons: true },
      { signal: this.signal },
    );
    return this.prepareDetailPayload(raw);
  }

  commitDetailPayload(payload, { strictRender = false } = {}) {
    const { envelope } = payload;
    if (envelope.comparisonsDeferred === true && envelope.scopeMetadata.available && envelope.contentDiagnostics.exportAvailable) {
      this.setAnalyticsSnapshot({ ...envelope.scopeMetadata, peerExportIssue: "比較データを確認しています。",
        exportNotice: envelope.contentDiagnostics.notice });
    } else if (envelope.scopeMetadata.available && envelope.contentDiagnostics.exportAvailable) {
      this.setAnalyticsSnapshot({ ...envelope.scopeMetadata, exportNotice: envelope.contentDiagnostics.notice });
    } else {
      this.setAnalyticsSnapshot({ exportBlockedReason: envelope.contentDiagnostics.notice
        ? `選択した利用者または比較対象を確認できません。 ${envelope.contentDiagnostics.notice}`
        : "公開版と対象期間の一致を確認できません。再読込してください。" });
    }
    renderFreshnessBanner(
      this.root.querySelector("[data-freshness-banner]"),
      envelope.freshness,
      envelope.analyticsQuality,
      envelope.metadataIssues,
    );
    const render = (name, result, commit) => {
      if (result.status === "rejected") {
        this.fail(name, result.reason);
        return;
      }
      try { commit(result.value); } catch (error) {
        if (strictRender) throw error;
        this.fail(name, error);
      }
    };
    render("profile", payload.profile, (profile) => this.renderProfile(profile, envelope.contentDiagnostics));
    render("summary", payload.summary, ({ summary, comparisons }) => this.renderSummary(summary, comparisons));
    render("trend", payload.trend, (trend) => this.renderTrend(trend, { strictRender }));
    render("needs", payload.needs, (needs) => this.renderNeeds(needs, { strictRender }));
  }

  async loadDetail() {
    try {
      const payload = await this.fetchDetailPayload();
      if (!this.isCurrent()) return;
      this.commitDetailPayload(payload);
    } catch (error) {
      if (isCancellation(error)) throw error;
      if (error?.status === 404 || error?.code === "user_not_found") {
        this.toast("対象ユーザーは停用済み、または分析対象外です。ユーザー管理から確認してください。", "error");
        this.navigate("user", { roster: "" }, { replace: true });
        return;
      }
      DETAIL_MODULES.forEach((name) => this.fail(name, error));
      renderFreshnessBanner(this.root.querySelector("[data-freshness-banner]"), null, null, [error?.message || "個人分析を取得できません。"]) ;
    }
  }

  async loadComparisons(payload, rosterId, range, asOf, generation) {
    const { envelope } = payload;
    const summary = payload.summary?.value?.summary;
    const core = envelope.scopeMetadata;
    const panel = this.body("summary")?.querySelector(".benchmarkGrid");
    if (!panel || !summary) return;
    const controller = new AbortController();
    this.comparisonRequest = controller;
    const cancel = () => controller.abort();
    this.signal.addEventListener("abort", cancel, { once: true });
    const current = () => this.isCurrent() && !controller.signal.aborted
      && this.rosterId === rosterId && panel.isConnected;
    try {
      if (!core.available) throw new Error("比較元の集計を確認できません。");
      const raw = await getUserComparisons(rosterId, {
        ...timeRangeQuery(range, asOf), published_run: core.publishedRunId,
        news_published_run: core.newsPublishedRunId || "",
      }, { signal: controller.signal });
      if (!current()) return;
      const receipt = scopeMetadataModel(raw, "user_map");
      if (!receipt.available || receipt.snapshotKey !== core.snapshotKey
          || raw.rosterId !== payload.profile?.value?.rosterId
          || !core.usageFingerprint || raw.personalUsageFingerprint !== core.usageFingerprint
          || !receipt.usageFingerprint) {
        throw new Error("集計の更新を検知しました。");
      }
      const comparisons = userComparisonsModel(raw);
      if (comparisons.issues.length) throw new Error("比較データを確認できません。");
      this.renderComparisons(summary, comparisons);
      if (generation === this.operationGeneration && envelope.contentDiagnostics.exportAvailable) {
        this.setAnalyticsSnapshot({ ...core, peerUsageFingerprint: receipt.usageFingerprint,
          exportNotice: envelope.contentDiagnostics.notice });
      }
    } catch (error) {
      if (current() && !isCancellation(error)) {
        this.renderComparisons(summary, { area: null, role: null, issues: ["比較データを取得できませんでした。"] });
        if (generation === this.operationGeneration && envelope.contentDiagnostics.exportAvailable) {
          this.setAnalyticsSnapshot({ ...core, peerExportIssue: "比較データを確認できません。ページを再読み込みしてください。",
            exportNotice: envelope.contentDiagnostics.notice });
        }
      }
    } finally {
      this.signal.removeEventListener("abort", cancel);
      if (this.comparisonRequest === controller) this.comparisonRequest = null;
    }
  }

  async loadNewsUsage(rosterId, range, asOf) {
    this.newsRequest?.abort();
    const controller = new AbortController();
    this.newsRequest = controller;
    const cancel = () => controller.abort();
    this.signal.addEventListener("abort", cancel, { once: true });
    const panel = this.root.querySelector('[data-module="news"]');
    const target = panel?.querySelector("[data-module-body]");
    if (!target) return;
    const current = () => this.isCurrent() && !controller.signal.aborted && this.rosterId === rosterId && panel.isConnected;
    setBusy(panel, true);
    panel.querySelector("[data-news-error]")?.remove();
    try {
      const model = newsUsageDashboardModel(await getNewsUsageUser(rosterId, requestDateRange(range, asOf), { signal: controller.signal }), { scope: "user_map", rosterId });
      if (!current()) return;
      if (!model.available) {
        this.warnings.clear("news");
        const messages = { not_enabled: "利用状況の計測はまだ始まっていません。", before_measurement: "選択した期間は計測開始前です。", unavailable: "利用状況を取得できませんでした。" };
        target.innerHTML = moduleMessage(messages[model.state.availability], model.state.availability === "unavailable" ? "error" : "empty");
        panel.dataset.loaded = "false";
        return;
      }
      const values = model.totals;
      if (!values) throw new Error(model.issues.newsShare);
      const breakdown = (rows) => rows.map(([label, count]) => `<span><span>${escapeHtml(label)}</span><b>${displayCount(count)}回</b></span>`).join("");
      const card = (key, label, count, rows) => `<article class="newsKpiCard" tabindex="0" data-news-kpi="${key}" aria-label="${escapeHtml(label)} ${displayCount(count)}回"><span>${escapeHtml(label)}</span><strong>${displayCount(count)}<small>回</small></strong><span class="newsKpiHint">内訳</span><div class="newsHoverDetails" role="tooltip">${breakdown(rows)}</div></article>`;
      target.innerHTML = `<div class="newsKpiGrid">${card("tabViews", "ニュース・学会の訪問", values.tabViews, [["ニュース", values.newsTabViews], ["学会情報", values.societyTabViews]])}${card("newsContentClicks", "ニュースの閲覧・原文クリック", values.newsContentClicks, [["国内", values.newsDomesticClicks], ["海外", values.newsOverseasClicks], ...(values.newsUnknownGeographyClicks > 0 ? [["未分類", values.newsUnknownGeographyClicks]] : [])])}${card("societyContentClicks", "学会情報の閲覧・原文クリック", values.societyContentClicks, model.societyCategories.map((row) => [row.label, row.clicks]))}</div>`;
      if (model.issues.societyCategories) target.insertAdjacentHTML("beforeend", moduleMessage("学会の内訳：" + model.issues.societyCategories, "error"));
      this.warnings.showNews(target, model.state);
      panel.dataset.loaded = "true";
    } catch (error) {
      if (!current() || isCancellation(error)) return;
      if (panel.dataset.loaded === "true") target.insertAdjacentHTML("beforeend", `<div data-news-error>${moduleMessage("更新できませんでした。前回の表示を保持しています。", "error")}</div>`);
      else target.innerHTML = moduleMessage("ニュース・学会の利用状況を取得できませんでした。", "error");
    } finally {
      this.signal.removeEventListener("abort", cancel);
      if (current()) setBusy(panel, false);
    }
  }

  renderProfile(profile, contentDiagnostics = null) {
    const body = this.body("profile");
    const labelNotice = contentDiagnostics?.notice
      ? moduleMessage(contentDiagnostics.notice, "error")
      : "";
    body.innerHTML = `${labelNotice}<div class="profileMain"><div><small>利用者番号</small><h3>${escapeHtml(profile.rosterId)}</h3></div></div><div class="profileFacts"><span><small>エリア</small>${escapeHtml(profile.area)}</span><span><small>勤務地</small>${escapeHtml(profile.workplace)}</span><span><small>部門</small>${escapeHtml(profile.department)}</span><span><small>雇用区分</small>${escapeHtml(employmentLabel(profile.employmentType, profile.role, profile.department))}</span><span><small>MR経験</small>${escapeHtml(profile.mrExperience)}</span></div>`;
    body.closest(".panel").classList.add("profilePanel");
  }

  renderSummary(summary, comparisons = null) {
    const metric = (label, value, unit = "", textStyle = "") => `<article class="kpiCard">
      <span>${label}</span><div><strong class="${textStyle}">${escapeHtml(value)}</strong>${unit && value !== "-" ? `<small>${unit}</small>` : ""}</div></article>`;
    const rate = summary.completeDelivery;
    const latency = summary.p95Latency;
    const cards = [
      metric("最終利用（全期間）", displayDateTime(summary.lastActiveAt), "", "dateValue"),
      metric("期間内利用日数（平日）", displayCount(summary.activeDays), "日"),
      metric("期間内質問数", displayCount(summary.questions), "件"),
      metric("利用した平日1日あたりの質問数", summary.questionsPerActiveDay == null ? "-" : summary.questionsPerActiveDay.toFixed(1), "件"),
      metric("回答成功率", rate ? displayMeasuredRate(rate) : "計測情報なし", "", rate?.value == null ? "textValue" : ""),
      metric("P95応答時間", latency ? displayMeasuredDuration(latency) : "計測情報なし", "", latency?.valueMs == null ? "textValue" : ""),
    ];
    this.body("summary").innerHTML = `${questionAttempts(summary)}<div class="kpiGrid personal">${cards.join("")}</div><div class="benchmarkGrid" aria-live="polite"></div>`;
    this.renderComparisons(summary, comparisons);
  }

  renderComparisons(summary, comparisons) {
    const grid = this.body("summary")?.querySelector(".benchmarkGrid");
    if (!grid) return;
    if (!comparisons) {
      grid.innerHTML = moduleMessage("比較データを読み込んでいます…", "loading");
      return;
    }
    const format = (number, unit, decimals = 0) => number == null ? "—" : `${number.toLocaleString("ja-JP", { minimumFractionDigits: decimals, maximumFractionDigits: decimals })}${unit}`;
    const benchmark = (row, field) => {
      const title = `同じ${field}の利用者との比較`;
      const heading = `<h4>${title}</h4>`;
      if (!row) return `<article class="benchmark">${heading}${moduleMessage("比較データを取得できませんでした。", "error")}</article>`;
      if (["", "-", "未設定"].includes(row.label.trim())) {
        return `<article class="benchmark">${heading}<p>${field}が未設定のため、比較できません。</p></article>`;
      }
      const subtitle = `<p class="benchmarkScope">${escapeHtml(row.label)} · 本人を除く${displayCount(row.peerCount)}人</p>`;
      if (row.peerCount < 2) return `<article class="benchmark">${heading}${subtitle}<p>比較対象が2人未満のため、平均は表示しません。</p></article>`;
      const records = [
        ["質問数", format(summary.questions, "件"), format(row.averageQuestions, "件", 1), row.averageQuestions == null ? null : row.peerCount],
        ["利用日数（平日）", format(summary.activeDays, "日"), format(row.averageActiveDays, "日", 1), row.averageActiveDays == null ? null : row.peerCount],
        ["回答成功率", displayMeasuredRate(summary.completeDelivery), displayMeasuredRate(row.averageCompleteDelivery), row.averageCompleteDelivery.measuredCount],
      ];
      const rows = records.map(([label, own, average, count]) =>
        `<tr><th scope="row">${label}</th><td>${escapeHtml(own)}</td><td>${escapeHtml(average)}</td><td>${format(count, "人")}</td></tr>`).join("");
      return `<article class="benchmark">${heading}${subtitle}<table aria-label="${title}">
        <thead><tr><th scope="col">指標</th><th scope="col">本人</th><th scope="col">グループ平均</th><th scope="col">集計人数</th></tr></thead>
        <tbody>${rows}</tbody></table></article>`;
    };
    grid.innerHTML = benchmark(comparisons.area, "エリア") + benchmark(comparisons.role, "役割");
  }

  renderChart(canvas, create, { strictRender = false } = {}) {
    try {
      create();
    } catch (error) {
      if (strictRender) throw error;
      if (canvas?.parentElement) {
        canvas.parentElement.innerHTML = moduleMessage(
          error?.message || "グラフを表示できませんでした。",
          "error",
        );
      }
    }
  }

  renderTrend(model, { strictRender = false } = {}) {
    const body = this.body("trend");
    if (!model.rows.length) { body.innerHTML = moduleMessage("この期間の利用記録はありません。", "empty"); return; }
    body.innerHTML = `<div class="chartBox tall"><canvas id="personalTrend"></canvas></div>`;
    const canvas = body.querySelector("#personalTrend");
    this.renderChart(
      canvas,
      () => trendChart(canvas, model.rows),
      { strictRender },
    );
  }

  renderNeeds(model, { strictRender = false } = {}) {
    const panel = (title, content) => `<article class="subPanel"><h4>${title}</h4>${content}</article>`;
    const canvasBox = (id, compact = false) => `<div class="chartBox${compact ? " compactChart" : ""}"><canvas id="${id}"></canvas></div>`;
    const distribution = (rows, coverage, id, label, { compact = false, emptyMessage = "" } = {}) => {
      if (!Array.isArray(rows)) return moduleMessage(`${label}を取得できませんでした。`, "error");
      if (coverage?.measurementState === "no_usage") return moduleMessage("この期間の初回質問はありません。", "empty");
      if (coverage?.measurementState === "not_measured") {
        const message = coverage.measurementReason === "historical_unavailable"
          ? `この期間の過去の質問には${label}が記録されていません。`
          : `この期間の${label}は確認できません。`;
        return moduleMessage(message, "not_measured");
      }
      if (rows.some((row) => row.count > 0)) return canvasBox(id, compact);
      if (!coverage) return moduleMessage(`${label}の記録を確認できません。`, "error");
      return moduleMessage(emptyMessage || `この期間の${label}は確認できません。`, "empty");
    };
    const resolution = model.productResolution;
    let products = distribution(model.products, resolution, "personalProducts", "主製品", {
      emptyMessage: resolution?.unresolvedQuestions > 0
        ? "製品の候補はありましたが、主製品の名前を特定できませんでした。"
        : "製品情報が記録された初回質問の中に、主製品を特定できた質問はありません。",
    });
    const primaryCount = resolution?.primaryProductQuestionCount;
    if (primaryCount != null && primaryCount > 0 && primaryCount < resolution.totalCount && model.products?.length) {
      products += `<p class="needsCoverage">初回質問${displayCount(resolution.totalCount)}件のうち、主製品を特定できた${displayCount(primaryCount)}件を集計しています。</p>`;
    }
    const categoryMeasurement = model.questionCategoryMeasurement;
    let categories = distribution(model.questionCategories, categoryMeasurement, "personalCategories", "質問テーマ");
    if (categoryMeasurement?.measurementState === "partial" && model.questionCategories?.length) {
      categories += `<p class="needsCoverage">初回質問${displayCount(categoryMeasurement.totalCount)}件のうち、テーマの記録がある${displayCount(categoryMeasurement.measuredCount)}件を集計しています。</p>`;
    }
    const modes = distribution(model.modes, model.modeMeasurement, "personalModes", "利用モード", { compact: true });
    const devices = distribution(model.devices, model.deviceMeasurement, "personalDevices", "デバイス", { compact: true });
    const body = this.body("needs");
    body.innerHTML = `<div class="needsPrimary">${panel("よく聞く製品（主製品別）", products)}${panel("質問テーマ", categories)}</div>
      <div class="needsSecondary">${panel("初回質問モード", modes)}${panel("デバイス", devices)}</div>`;
    const charts = [
      ["#personalProducts", (canvas) => barChart(canvas, model.products, { horizontal: true, label: "質問数", color: "#7f88ff", summary: "初回質問の主製品（上位10製品）" })],
      ["#personalCategories", (canvas) => barChart(canvas, model.questionCategories, { horizontal: true, label: "質問数", color: "#2fd5c4", summary: "質問テーマ別の初回質問数" })],
      ["#personalModes", (canvas) => modeChart(canvas, model.modes, { showShare: true })],
      ["#personalDevices", (canvas) => deviceChart(canvas, model.devices, "初回質問のデバイス構成", { showShare: true })],
    ];
    charts.forEach(([selector, create]) => {
      const canvas = body.querySelector(selector);
      if (canvas) this.renderChart(canvas, () => create(canvas), { strictRender });
    });
  }

  cancelConversationRequest() {
    this.conversationRequest?.abort();
    this.conversationAbortCleanup?.();
    this.conversationRequest = null;
    this.conversationAbortCleanup = null;
    this.conversationGeneration += 1;
  }

  newConversationController() {
    this.cancelConversationRequest();
    const controller = new AbortController();
    const abort = () => controller.abort(this.signal.reason);
    if (this.signal.aborted) abort(); else this.signal.addEventListener("abort", abort, { once: true });
    this.conversationAbortCleanup = () => this.signal.removeEventListener("abort", abort);
    this.conversationRequest = controller;
    return { controller, generation: this.conversationGeneration };
  }

  async loadConversations(rosterId = this.rosterId, cursor = "") {
    if (!rosterId) return;
    const space = this.conversationSpace;
    const body = this.body("conversations");
    if (!body) return;
    if (!cursor) {
      this.messageRequest?.abort();
      this.selectedConversation = "";
      this.messageCursor = "";
      body.innerHTML = `<label>会話の記録元（全期間） <select data-conversation-space><option value="lcs">LCS</option><option value="misw">MisW</option></select></label><div class="conversationJourney"><aside id="conversationList" class="conversationList" aria-label="会話一覧"></aside><div id="messageList" class="messageList" aria-live="polite"></div></div>`;
      const picker = body.querySelector("[data-conversation-space]");
      picker.value = space;
      picker.addEventListener("change", () => {
        this.conversationSpace = picker.value;
        void this.loadConversations();
      });
    }
    const list = body.querySelector("#conversationList");
    const messages = body.querySelector("#messageList");
    if (!cursor) list.innerHTML = moduleMessage("読み込み中…", "loading");
    list.querySelector("[data-history-action]")?.remove();
    const { controller, generation } = this.newConversationController();
    const current = () => this.isCurrent() && generation === this.conversationGeneration
      && rosterId === this.rosterId && space === this.conversationSpace;
    const action = (label, next, error = "") => {
      list.insertAdjacentHTML("beforeend", `<div data-history-action>${error ? moduleMessage(error, "error") : ""}<button class="ghostButton" type="button">${label}</button></div>`);
      list.querySelector("[data-history-action] button").addEventListener("click", () => this.loadConversations(rosterId, next));
    };
    try {
      const model = conversationsModel(await getUserConversations(
        { roster_id: rosterId, space, cursor, limit: 25 }, { signal: controller.signal },
      ));
      if (!current()) return;
      if (!cursor) list.replaceChildren();
      const notices = {
        identity_unmatched: "利用履歴との紐付けがまだありません。",
        identity_conflict: "複数の本人記録があり、会話を特定できません。",
        source_pending: "この記録元はまだ接続されていません。",
        never_used: "この記録元には会話がありません。",
      };
      if (model.status !== "ready") {
        list.innerHTML = moduleMessage(notices[model.status]);
        messages.replaceChildren();
        return;
      }
      const shown = new Set([...list.querySelectorAll("[data-conversation]")].map((item) => item.dataset.conversation));
      for (const row of model.conversations) {
        if (shown.has(row.conversationId)) continue;
        shown.add(row.conversationId);
        const button = document.createElement("button");
        button.className = "conversationItem";
        button.dataset.conversation = row.conversationId;
        const badges = row.modes.map((mode) =>
          `<span class="conversationMode" data-mode="${mode}">${MODE_LABELS[mode]}</span>`).join("");
        button.innerHTML = `<span class="conversationInfo"><strong>${escapeHtml(row.title || "無題の会話")}</strong><small>${escapeHtml(row.updatedAtJst || row.updatedAt || "-")} · ${row.messageCount == null ? "件数未確認" : displayCount(row.messageCount) + "件"}</small></span><span class="conversationModes">${badges}</span>`;
        list.append(button);
        button.addEventListener("click", () => {
          list.querySelector(".isSelected")?.classList.remove("isSelected");
          button.classList.add("isSelected");
          this.selectedConversation = row.conversationId;
          this.messageCursor = "";
          void this.loadMessages(false);
        });
      }
      if (!shown.size && !model.nextCursor) list.innerHTML = moduleMessage("会話はありません。");
      if (model.issues.length) list.insertAdjacentHTML("beforeend", moduleMessage(model.issues.join(" "), "error"));
      if (model.nextCursor) action("過去の会話をさらに読み込む", model.nextCursor);
      if (shown.size && !this.selectedConversation) messages.textContent = "会話を選択してください。";
    } catch (error) {
      if (!current() || isCancellation(error)) return;
      if (!cursor) list.replaceChildren();
      action("会話一覧を再試行", cursor, error.message);
    } finally {
      if (generation === this.conversationGeneration) {
        this.conversationAbortCleanup?.();
        this.conversationAbortCleanup = null;
        this.conversationRequest = null;
      }
    }
  }

  newMessageController() {
    this.messageRequest?.abort();
    this.messageAbortCleanup?.();
    const controller = new AbortController();
    const abort = () => controller.abort(this.signal.reason);
    if (this.signal.aborted) abort(); else this.signal.addEventListener("abort", abort, { once: true });
    this.messageAbortCleanup = () => this.signal.removeEventListener("abort", abort);
    this.messageRequest = controller;
    return controller;
  }

  async loadMessages(append) {
    if (append && this.messageLoading) return;
    const target = this.root.querySelector("#messageList");
    if (!target || !this.selectedConversation) return;
    const conversationId = this.selectedConversation;
    const cursor = append ? this.messageCursor : "";
    const generation = ++this.messageGeneration;
    const controller = this.newMessageController();
    this.messageLoading = true;
    target.querySelector("[data-message-retry]")?.remove();
    if (!append) target.innerHTML = moduleMessage("読み込み中…");
    else target.querySelector("#loadMoreMessages")?.setAttribute("disabled", "");
    try {
      const model = messageModel(await getTraceMessages({ roster_id: this.rosterId, space: this.conversationSpace, conversation_id: conversationId, cursor, limit: 100 }, { signal: controller.signal }));
      if (!this.isCurrent() || generation !== this.messageGeneration || conversationId !== this.selectedConversation) return;
      if (model.status !== "ready") {
        target.innerHTML = moduleMessage("この記録元の会話を参照できません。");
        this.messageCursor = "";
        return;
      }
      const unknownReasons = { conflicting: "記録の不一致", invalid: "記録値が不正", missing: "判定根拠なし" };
      const messageMode = (row) => {
        if (row.role !== "user") return "";
        const known = row.mode !== "unknown" && Object.hasOwn(MODE_LABELS, row.mode);
        const label = known ? MODE_LABELS[row.mode] : MODE_LABELS.unknown;
        const source = known ? (row.modeStatus === "recovered" ? "履歴から復元" : "")
          : (Object.hasOwn(unknownReasons, row.modeStatus) ? unknownReasons[row.modeStatus] : unknownReasons.missing);
        return `<span class="conversationMode" data-mode="${known ? row.mode : "unknown"}"${source ? ` title="${source}" aria-label="${label}（${source}）"` : ""}>${label}</span>`;
      };
      const statusLabels = {
        cancelled: "キャンセル", canceled: "キャンセル", failed: "失敗", error: "失敗",
        interrupted: "中断", streaming: "生成中", pending: "待機中",
      };
      const html = model.messages.map((row) => `<article class="messageBubble ${escapeHtml(row.role)}"><header><span class="messageAuthor"><strong>${escapeHtml(row.roleLabel || row.role)}</strong>${messageMode(row)}${statusLabels[row.status] ? `<small>${statusLabels[row.status]}</small>` : ""}</span><time>${escapeHtml(row.timestampJst || "-")}</time></header><p>${escapeHtml(row.content || "-")}</p></article>`).join("") || moduleMessage("メッセージはありません。");
      if (append) target.querySelector("#loadMoreMessages")?.remove();
      if (append) target.insertAdjacentHTML("beforeend", html); else target.innerHTML = html;
      this.messageCursor = model.nextCursor;
      if (this.messageCursor) {
        target.insertAdjacentHTML("beforeend", '<button id="loadMoreMessages" class="ghostButton">さらに読み込む</button>');
        target.querySelector("#loadMoreMessages").addEventListener("click", () => this.loadMessages(true));
      }
    } catch (error) {
      if (!isCancellation(error) && this.isCurrent() && generation === this.messageGeneration) {
        const restart = append && [401, 403, 404, 409, 422].includes(error.status);
        if (!append || restart) target.replaceChildren();
        target.querySelector("#loadMoreMessages")?.remove();
        target.insertAdjacentHTML("beforeend", `<div data-message-retry>${moduleMessage(error.message, "error")}<button type="button" class="ghostButton">メッセージを再試行</button></div>`);
        target.querySelector("[data-message-retry] button").addEventListener("click", () => this.loadMessages(append && !restart));
      }
    } finally {
      if (generation === this.messageGeneration) {
        this.messageLoading = false;
        this.messageAbortCleanup?.();
        this.messageAbortCleanup = null;
      }
    }
  }
}
