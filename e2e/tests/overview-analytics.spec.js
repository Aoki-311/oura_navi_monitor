const { chooseReport, reportOption } = require("../export-menu.cjs");
const { nativeExportTest } = require("./export-download-server");
const { test, expect } = require("@playwright/test");
const { applyPreset } = require("./date-range-helpers");
const {
  installApiMocks, makeAnalyticsUsers, overview, overviewUsers, regions, newsUsage,
} = require("./fixtures");


async function applyPeriod(page, preset) {
  await applyPreset(page.locator("#mainPeriod"), preset);
}

const snapshotReceipt = (suffix) => ({
  scopePolicyVersion: "summary_department_v2",
  rosterFingerprint: `roster-${suffix}`,
  contentFingerprint: `content-${suffix}`,
  publishedRunId: `run-${suffix}`,
});

const legacyReceipt = {
  scopePolicyVersion: null,
  rosterFingerprint: null,
  contentFingerprint: null,
  publishedRunId: null,
  windowStart: null,
  windowEnd: null,
  windowTimezone: null,
};

test("overview renders seven analytics modules and preserves charts after refresh", async ({ page }) => {
  await installApiMocks(page);
  await page.goto("/dashboard");
  for (const title of ["主要KPI", "利用環境・モード", "利用推移", "活性度分布", "ユーザー一覧", "日本利用マップ", "製品ニーズ"]) await expect(page.locator("main")).toContainText(title);
  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
  await expect(page.locator('[data-module="usage"] [data-partial-days]')).toHaveText("途中集計：2026-08-23（日本時間）");
  await expect(page.locator('[data-module="usage"]')).not.toContainText("反映済み時刻");
  await expect(page.locator("[data-freshness-banner]")).toBeHidden();
  await expect(page.locator("[data-freshness-banner]")).not.toContainText("反映済み");
  await expect(page.locator("[data-freshness-banner]")).not.toContainText("2026/08/23");
  await expect(page.locator("#overviewUsers tbody tr")).toHaveCount(2);
  await expect(page.locator('[data-module="tasks"] h3')).toHaveText("質問種類");
  await expect(page.locator("main")).toContainText("製品 × 質問種類");
  await expect(page.locator("main")).not.toContainText("依頼タイプ");
  await expect(page.locator("main")).not.toContainText("質問の目的");
  expect(await page.locator("canvas").count()).toBeGreaterThanOrEqual(9);
  for (let index = 0; index < 6; index += 1) await page.locator("#mainPeriod [data-range-refresh]").click();
  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
});

test("summary and KPI headings have no footnotes and count charts use whole numbers", async ({ page }) => {
  await installApiMocks(page);
  await page.goto("/dashboard");
  const kpi = page.locator('[data-module="kpis"]');
  await expect(kpi.locator(".kpiCard")).toHaveCount(6);
  await expect(page.locator(".overviewHeading h2")).toHaveText("全体サマリー");
  await expect(page.locator(".overviewHeading p, .overviewHeading small")).toHaveCount(0);
  await expect(kpi.locator(".panelHead small, .kpiNote, [data-question-attempts]")).toHaveCount(0);
  await expect(kpi).not.toContainText("2日以上利用した割合");
  await expect(page.locator("#usageChart")).toBeVisible();
  const smallCountTicks = await page.evaluate(() => {
    const charts = [
      ["hourChart", ["y"]], ["taskChart", ["x"]], ["usageChart", ["y", "y1"]],
    ];
    return charts.flatMap(([id, axes]) => {
      const chart = window.Chart.getChart(document.getElementById(id));
      chart.data.datasets.forEach((dataset) => { dataset.data = dataset.data.map(() => 1); });
      chart.update("none");
      return axes.map((axis) => chart.scales[axis].ticks.map((tick) => tick.value));
    });
  });
  for (const ticks of smallCountTicks) {
    expect(ticks.length).toBeGreaterThan(1);
    expect(ticks.every(Number.isInteger)).toBe(true);
  }
});

test("manual refresh keeps the committed DOM mounted until a failed transaction settles", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests });
  let failRefresh = false;
  let pendingRequests = 0;
  const refreshAnchors = [];
  let releaseRefresh;
  const refreshGate = new Promise((resolve) => { releaseRefresh = resolve; });
  await page.route(/\/api\/analytics\/(?:overview(?:\/users)?|regions)(?:\?.*)?$/, async (route) => {
    if (!failRefresh) return route.fallback();
    pendingRequests += 1;
    refreshAnchors.push(new URL(route.request().url()).searchParams.get("as_of"));
    await refreshGate;
    return route.fulfill({
      status: 503,
      json: { detail: { code: "source_unavailable", message: "refresh unavailable" } },
    });
  });
  await page.goto("/dashboard");
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  const initialSnapshotRequests = requests.filter((row) => [
    "/api/analytics/overview", "/api/analytics/regions", "/api/analytics/overview/users",
  ].includes(row.path));
  expect(initialSnapshotRequests).toHaveLength(3);
  const initialAnchors = initialSnapshotRequests.map((row) => new URLSearchParams(row.search).get("as_of"));
  expect(initialAnchors.every(Boolean)).toBeTruthy();
  expect(new Set(initialAnchors).size).toBe(1);
  await page.locator('[data-module="kpis"]').evaluate((element) => { element.dataset.committedDom = "kept"; });

  failRefresh = true;
  await page.locator("#mainPeriod [data-range-refresh]").click();
  await expect.poll(() => pendingRequests).toBe(3);
  expect(refreshAnchors.every(Boolean)).toBeTruthy();
  expect(new Set(refreshAnchors).size).toBe(1);
  await expect(page.locator('[data-module="kpis"]')).toHaveAttribute("data-committed-dom", "kept");
  await expect(page.locator("#usageChart")).toHaveCount(1);
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");

  releaseRefresh();
  await expect(page.locator("[data-freshness-banner] [data-overview-refresh-error]")).toHaveText(
    "最新データを取得できませんでした。表示中の内容を保持しています。",
  );
  await expect(page.locator('[data-module="kpis"]')).toHaveAttribute("data-committed-dom", "kept");
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

nativeExportTest("page changes made during a full snapshot refresh commit on the latest page", async ({ page }) => {
  const requests = [];
  const initialUsers = makeAnalyticsUsers(80);
  const refreshedUsers = makeAnalyticsUsers(80).map((user, index) => ({
    ...user,
    area: `全量更新 ${String(index + 1).padStart(2, "0")}`,
  }));
  await installApiMocks(page, { requests, usersOverride: { users: initialUsers } });
  let refreshStarted = false;
  let pendingRefreshResponses = 0;
  let releaseRefresh;
  const refreshGate = new Promise((resolve) => { releaseRefresh = resolve; });
  await page.route(/\/api\/analytics\/(?:overview(?:\/users)?|regions)(?:\?.*)?$/, async (route) => {
    if (!refreshStarted) return route.fallback();
    pendingRefreshResponses += 1;
    await refreshGate;
    const path = new URL(route.request().url()).pathname;
    const receipt = snapshotReceipt("page-refresh");
    if (path === "/api/analytics/overview") {
      return route.fulfill({
        json: { ...overview, ...receipt, kpis: { ...overview.kpis, activeUsers: 42 } },
      });
    }
    if (path === "/api/analytics/regions") {
      return route.fulfill({
        json: {
          ...regions,
          ...receipt,
          regions: [{ ...regions.regions[0], area: "全量更新 関西" }],
        },
      });
    }
    return route.fulfill({
      json: { ...overviewUsers, ...receipt, users: refreshedUsers },
    });
  });

  await page.goto("/dashboard");
  await expect(page.locator('[data-module="users"]')).toContainText("1–15 / 80名");
  refreshStarted = true;
  await page.locator("#mainPeriod [data-range-refresh]").click();
  await expect.poll(() => pendingRefreshResponses).toBe(3);
  await page.getByRole("button", { name: "次のページ" }).click();
  await expect(page).toHaveURL(/overview_page=2/);
  await expect(page.locator('[data-module="users"]')).toContainText("16–30 / 80名");

  releaseRefresh();
  await expect(page.locator("#overviewUsers tbody tr").first()).toContainText("全量更新 16");
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("42");
  await expect(page.locator("#regionRanking")).toContainText("全量更新 関西");
  await expect(page).toHaveURL(/overview_page=2/);
  const downloadPromise = page.waitForEvent("download");
  await chooseReport(page, "overview_users");
  await downloadPromise;
  expect(requests.filter((row) => (
    row.method === "POST" && row.path === "/api/export/jobs"
  )).at(-1)?.body).toMatchObject({
    expectedPublishedRunId: "run-page-refresh",
    expectedRosterFingerprint: "roster-page-refresh",
    expectedContentFingerprint: "content-page-refresh",
    expectedScopePolicyVersion: "summary_department_v2",
    expectedWindowStart: "2026-08-16T15:00:00Z",
    expectedWindowEnd: "2026-08-23T01:00:00Z",
    expectedWindowTimezone: "Asia/Tokyo",
  });
});

test("a shrinking full snapshot clamps both the visible page and its URL", async ({ page }) => {
  await installApiMocks(page, { usersOverride: { users: makeAnalyticsUsers(80) } });
  let shrinkStarted = false;
  let pendingShrinkResponses = 0;
  let releaseShrink;
  const shrinkGate = new Promise((resolve) => { releaseShrink = resolve; });
  await page.route(/\/api\/analytics\/(?:overview(?:\/users)?|regions)(?:\?.*)?$/, async (route) => {
    if (!shrinkStarted) return route.fallback();
    pendingShrinkResponses += 1;
    await shrinkGate;
    const path = new URL(route.request().url()).pathname;
    const receipt = snapshotReceipt("shrunk");
    if (path === "/api/analytics/overview") {
      return route.fulfill({ json: { ...overview, ...receipt } });
    }
    if (path === "/api/analytics/regions") {
      return route.fulfill({ json: { ...regions, ...receipt } });
    }
    return route.fulfill({
      json: { ...overviewUsers, ...receipt, users: makeAnalyticsUsers(10) },
    });
  });

  await page.goto("/dashboard?overview_page=6");
  await expect(page.locator('[data-module="users"]')).toContainText("76–80 / 80名");
  shrinkStarted = true;
  await page.locator("#mainPeriod [data-range-refresh]").click();
  await expect.poll(() => pendingShrinkResponses).toBe(3);
  releaseShrink();

  await expect(page.locator('[data-module="users"]')).toContainText("1–10 / 10名");
  await expect(page.locator("#overviewUsers tbody tr").first()).toContainText("roster_1");
  await expect(page).not.toHaveURL(/overview_page=/);
  await expect(reportOption(page, "overview_users")).toBeEnabled();
});

test("a failed preset transaction restores the committed preset and keeps every module body", async ({ page }) => {
  await installApiMocks(page, {
    overviewByPreset: { last_14d: { kpis: { ...overview.kpis, activeUsers: 14 } } },
  });
  await page.route(/\/api\/analytics\/regions(?:\?.*)?$/, async (route) => {
    const selectedPreset = new URL(route.request().url()).searchParams.get("preset");
    if (selectedPreset !== "last_14d") return route.fallback();
    return route.fulfill({
      status: 503,
      json: { detail: { code: "source_unavailable", message: "regions unavailable" } },
    });
  });
  await page.goto("/dashboard");
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");

  await applyPeriod(page, "last_14d");
  await expect(page.locator("[data-freshness-banner] [data-overview-refresh-error]")).toHaveText(
    "最新データを取得できませんでした。表示中の内容を保持しています。",
  );
  await expect(page.locator('#mainPeriod [data-range-preset="last_7d"]')).toHaveAttribute("aria-pressed", "true");
  await expect(page).not.toHaveURL(/preset=last_14d/);
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  await expect(page.locator('[data-module="kpis"]')).not.toContainText("14");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("a failed area transaction restores the committed area without clearing the overview", async ({ page }) => {
  await installApiMocks(page);
  await page.route(/\/api\/analytics\/overview(?:\?.*)?$/, async (route) => {
    const areaKey = new URL(route.request().url()).searchParams.get("area_key");
    if (areaKey !== "関西") return route.fallback();
    return route.fulfill({
      status: 503,
      json: { detail: { code: "source_unavailable", message: "overview unavailable" } },
    });
  });
  await page.goto("/dashboard");
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");

  await page.locator('.rankingRow[data-area="関西"]').click();
  await expect(page.locator("[data-freshness-banner] [data-overview-refresh-error]")).toHaveText(
    "最新データを取得できませんでした。表示中の内容を保持しています。",
  );
  await expect(page).not.toHaveURL(/area=/);
  await expect(page.locator("#areaChip")).toBeEmpty();
  await expect(page.locator('.rankingRow[data-area="関西"]')).toHaveAttribute("aria-pressed", "false");
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("an expired filter anchor refreshes all Summary modules with one new anchor", async ({ page }) => {
  const observedRequests = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (["/api/analytics/overview", "/api/analytics/regions", "/api/analytics/overview/users"].includes(url.pathname)) {
      observedRequests.push({ path: url.pathname, search: url.search });
    }
  });
  await installApiMocks(page);
  await page.goto("/dashboard");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  expect(observedRequests).toHaveLength(3);
  const committedAnchor = new URLSearchParams(observedRequests[0].search).get("as_of");
  expect(committedAnchor).toBeTruthy();

  await page.clock.setFixedTime(new Date(Date.parse(committedAnchor) + 5 * 60 * 1000));
  await page.locator("#overviewUserSearch").fill("roster_00000000000000000001");
  await expect.poll(() => observedRequests.filter((row) => row.path === "/api/analytics/overview").length).toBe(2);
  await expect.poll(() => observedRequests.filter((row) => row.path === "/api/analytics/regions").length).toBe(2);
  await expect.poll(() => observedRequests.filter((row) => row.path === "/api/analytics/overview/users").length).toBe(2);

  const refreshedRequests = observedRequests.slice(3);
  expect(refreshedRequests).toHaveLength(3);
  const refreshedAnchors = refreshedRequests.map((row) => new URLSearchParams(row.search).get("as_of"));
  expect(refreshedAnchors.every(Boolean)).toBeTruthy();
  expect(new Set(refreshedAnchors).size).toBe(1);
  expect(refreshedAnchors[0]).not.toBe(committedAnchor);
  expect(new URLSearchParams(
    refreshedRequests.find((row) => row.path === "/api/analytics/overview/users").search,
  ).get("q")).toBe("roster_00000000000000000001");
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(reportOption(page, "overview_users")).toBeEnabled();
});

test("a failed expired-anchor transaction keeps the committed Summary and disables CSV", async ({ page }) => {
  const observedRequests = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (["/api/analytics/overview", "/api/analytics/regions", "/api/analytics/overview/users"].includes(url.pathname)) {
      observedRequests.push({ path: url.pathname, search: url.search });
    }
  });
  let failRegions = false;
  await installApiMocks(page);
  await page.route(/\/api\/analytics\/regions(?:\?.*)?$/, async (route) => {
    if (!failRegions) return route.fallback();
    return route.fulfill({
      status: 503,
      json: { detail: { code: "source_unavailable", message: "regions unavailable" } },
    });
  });
  await page.goto("/dashboard");
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  const committedAnchor = new URLSearchParams(observedRequests[0].search).get("as_of");
  await page.locator('[data-module="kpis"]').evaluate((element) => { element.dataset.expiredAnchorDom = "kept"; });

  failRegions = true;
  await page.clock.setFixedTime(new Date(Date.parse(committedAnchor) + 5 * 60 * 1000));
  await page.locator("#overviewUserSearch").fill("roster_00000000000000000002");
  await expect(page.locator("[data-freshness-banner] [data-overview-refresh-error]")).toHaveText(
    "最新データを取得できませんでした。表示中の内容を保持しています。",
  );
  const refreshedRequests = observedRequests.slice(3);
  expect(refreshedRequests).toHaveLength(3);
  expect(new Set(refreshedRequests.map((row) => new URLSearchParams(row.search).get("as_of"))).size).toBe(1);
  expect(new URLSearchParams(refreshedRequests[0].search).get("as_of")).not.toBe(committedAnchor);
  await expect(page.locator('[data-module="kpis"]')).toHaveAttribute("data-expired-anchor-dom", "kept");
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("a malformed refreshed overview payload is rejected before any committed module changes", async ({ page }) => {
  let malformedRefresh = false;
  await installApiMocks(page);
  await page.route(/\/api\/analytics\/overview(?:\?.*)?$/, async (route) => {
    if (!malformedRefresh) return route.fallback();
    return route.fulfill({ json: { ...overview, kpis: null } });
  });
  await page.goto("/dashboard");
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  await page.locator('[data-module="kpis"]').evaluate((element) => { element.dataset.adapterDom = "kept"; });

  malformedRefresh = true;
  await page.locator("#mainPeriod [data-range-refresh]").click();
  await expect(page.locator("[data-freshness-banner] [data-overview-refresh-error]")).toHaveText(
    "最新データを取得できませんでした。表示中の内容を保持しています。",
  );
  await expect(page.locator('[data-module="kpis"]')).toHaveAttribute("data-adapter-dom", "kept");
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("a failed staged map refresh keeps the committed SVG and disables CSV", async ({ page }) => {
  let failMapRefresh = false;
  await installApiMocks(page);
  await page.route(/\/dashboard-assets\/assets\/japan-regions\.svg(?:\?.*)?$/, async (route) => {
    if (!failMapRefresh) return route.fallback();
    return route.fulfill({ status: 503, body: "map unavailable" });
  });
  await page.goto("/dashboard");
  await expect(page.locator("#japanMap svg")).toHaveCount(1);
  await page.locator("#japanMap").evaluate((element) => { element.dataset.committedMap = "kept"; });

  failMapRefresh = true;
  await page.locator("#mainPeriod [data-range-refresh]").click();
  await expect(page.locator("[data-freshness-banner] [data-overview-refresh-error]")).toHaveText(
    "最新データを取得できませんでした。表示中の内容を保持しています。",
  );
  await expect(page.locator("#japanMap")).toHaveAttribute("data-committed-map", "kept");
  await expect(page.locator("#japanMap svg")).toHaveCount(1);
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("activity threshold text only lists core days that can actually occur", async ({ page }) => {
  const figures = {};
  await installApiMocks(page, { overviewOverride: figures });
  const examples = [
    [0, 0, 0, "この期間に営業日はありません。"],
    [1, 1, 1, "営業日 1日 · ヘビー 1日以上 · ヘビーを優先するため、コアに該当する日数はありません。"],
    [2, 1, 1, "営業日 2日 · ヘビー 1日以上 · ヘビーを優先するため、コアに該当する日数はありません。"],
    [3, 2, 1, "営業日 3日 · ヘビー 2日以上 · コア 1日"],
    [22, 11, 6, "営業日 22日 · ヘビー 11日以上 · コア 6日～10日"],
  ];
  for (const [days, heavy, core, label] of examples) {
    Object.assign(figures, { activityBusinessDays: days, activityHeavyMinDays: heavy, activityCoreMinDays: core });
    await page.goto("/dashboard");
    await expect(page.locator(".activityThresholds")).toHaveText(label);
  }
});

test("a chart library failure preserves numerical tables and export", async ({ page }) => {
  await installApiMocks(page);
  await page.goto("/dashboard");
  await expect(page.locator("#usageChart")).toBeVisible();
  await page.evaluate(() => { window.Chart = function BrokenChart() { throw new Error("chart render failed"); }; });
  await page.locator("#mainPeriod [data-range-refresh]").click();
  const fallback = page.locator('[data-module="activity"] .chartFallback table').first();
  await expect(fallback).toBeVisible();
  await expect(fallback.locator("thead")).toContainText("人数");
  await expect(page.locator('[data-module="usage"] .chartFallback table')).toBeVisible();
  await page.locator("#usage-period [data-range-refresh]").click();
  const usageFallback = page.locator('[data-module="usage"] .chartFallback table');
  await expect(usageFallback).toBeVisible();
  await expect(usageFallback).toContainText("質問数");
  await expect(page.locator('[data-module="kpis"]')).toContainText("24");
  await expect(reportOption(page, "overview_users")).toBeEnabled();
});

test("a DOM commit fault cannot destroy the previously committed Overview charts", async ({ page }) => {
  await installApiMocks(page);
  await page.goto("/dashboard");
  await expect(page.locator("#usageChart")).toHaveCount(1);
  await page.locator("#usageChart").evaluate((element) => { element.dataset.commitFaultChart = "kept"; });
  await page.locator('[data-module="kpis"]').evaluate((element) => { element.dataset.commitFaultBody = "kept"; });
  await page.evaluate(() => {
    const originalDestroy = window.Chart.prototype.destroy;
    window.__committedOverviewDestroyCount = 0;
    window.Chart.prototype.destroy = function trackedDestroy(...args) {
      if (this.canvas?.dataset?.commitFaultChart === "kept") window.__committedOverviewDestroyCount += 1;
      return originalDestroy.apply(this, args);
    };
    const pageRoot = document.querySelector("#pageRoot");
    pageRoot.replaceChildren = () => { throw new Error("overview DOM commit failed"); };
  });

  await page.locator("#mainPeriod [data-range-refresh]").click();

  await expect(page.locator("[data-freshness-banner] [data-overview-refresh-error]")).toHaveText(
    "最新データを取得できませんでした。表示中の内容を保持しています。",
  );
  await expect(page.locator('[data-module="kpis"]')).toHaveAttribute("data-commit-fault-body", "kept");
  await expect(page.locator("#usageChart")).toHaveAttribute("data-commit-fault-chart", "kept");
  expect(await page.evaluate(() => window.__committedOverviewDestroyCount)).toBe(0);
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("an initial map staging failure stays local and renders an explicit module error", async ({ page }) => {
  await installApiMocks(page);
  await page.route(/\/dashboard-assets\/assets\/japan-regions\.svg(?:\?.*)?$/, async (route) => route.fulfill({
    status: 503,
    body: "map unavailable",
  }));
  await page.goto("/dashboard");

  await expect(page.locator('[data-module="map"]')).toContainText("日本地図を読み込めませんでした");
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("an initial adapter failure stays inside its module and cannot publish an export snapshot", async ({ page }) => {
  await installApiMocks(page, { overviewOverride: { kpis: null } });
  await page.goto("/dashboard");

  await expect(page.locator('[data-module="kpis"]')).toContainText("主要KPIを表示できません");
  await expect(page.locator('[data-module="usage"] [data-partial-days]')).toHaveText("途中集計：2026-08-23（日本時間）");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("one analytics API failure stays local and does not turn missing data into zero", async ({ page }) => {
  await installApiMocks(page, { failOverview: true });
  await page.goto("/dashboard");
  await expect(page.locator('[data-module="kpis"]')).toContainText("データを読み込めませんでした");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(page.locator("#regionRanking")).toContainText("関西");
});

test("a user-list failure cannot erase KPI or region bodies and cannot export stale rows", async ({ page }) => {
  await installApiMocks(page, { failOverviewUsers: true });
  await page.goto("/dashboard");

  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator('[data-module="users"]')).toContainText("データを読み込めませんでした");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

for (const diagnosticsCase of [
  {
    status: "unavailable",
    issues: ["label_catalog_unavailable"],
    message: "ラベル情報を取得できません。利用状況は表示しています。",
  },
  {
    status: "partial",
    issues: ["unknown_label_reference"],
    message: "一部のラベル情報を除外しました。利用状況は表示しています。",
  },
]) {
  test(`label catalog ${diagnosticsCase.status} keeps usage bodies and allows usage CSV when roster scope is complete`, async ({ page }) => {
    await installApiMocks(page, {
      usersOverride: {
        contentDiagnostics: {
          state: "degraded",
          labelCatalogStatus: diagnosticsCase.status,
          rosterStatus: "available",
          rosterIsolatedCount: 0,
          rosterIssueCounts: {},
          issues: diagnosticsCase.issues,
          labelIssues: diagnosticsCase.issues,
        },
      },
    });
    await page.goto("/dashboard");

    await expect(page.locator("#overviewUsers")).toContainText("roster_1");
    await expect(page.locator('[data-module="users"] [data-content-diagnostics]')).toHaveCount(0);
    await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
    await expect(page.locator("#regionRanking")).toContainText("関西");
    await expect(reportOption(page, "overview_users")).toBeEnabled();
  });
}

test("partial roster diagnostics keep valid users visible, keep diagnostics out of the page and disable export", async ({ page }) => {
  await installApiMocks(page, {
    usersOverride: {
      contentDiagnostics: {
        state: "degraded",
        labelCatalogStatus: "available",
        rosterStatus: "partial",
        rosterIsolatedCount: 1,
        rosterIssueCounts: { missing_area_key: 1 },
        issues: ["roster_missing_area_key"],
      },
    },
  });
  await page.goto("/dashboard");

  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(page.locator('[data-module="users"] [data-content-diagnostics]')).toHaveCount(0);
  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("Overview roster isolation remains internal without hiding valid KPI bodies", async ({ page }) => {
  await installApiMocks(page, {
    overviewOverride: {
      contentDiagnostics: {
        state: "degraded",
        labelCatalogStatus: "not_applicable",
        rosterStatus: "partial",
        rosterIsolatedCount: 2,
        rosterIssueCounts: { duplicate_email: 2 },
        issues: ["roster_duplicate_email"],
      },
    },
  });
  await page.goto("/dashboard");

  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
  await expect(page.locator("[data-freshness-banner]")).toBeHidden();
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("invalid regional rates show a missing ranking and cannot appear as zero usage", async ({ page }) => {
  await installApiMocks(page, {
    overviewOverride: { kpis: { ...overview.kpis, adoptionRate: 1.2 } },
    regionsOverride: { regions: [{ ...regions.regions[0], returnRate: -0.1 }] },
  });
  await page.goto("/dashboard");
  await expect(page.locator("#regionRanking")).toContainText("1件の地域データを確認できません");
  await expect(page.locator("#regionRanking")).not.toContainText("地域データはありません");
  await expect(page.locator("#kpis .kpiCard").filter({ hasText: "利用率" }).locator("strong")).toHaveText("-");
  await expect(page.locator("#kpis .kpiCard").first()).toContainText("24");
});

test("Regions roster isolation remains internal beside the ranking and keeps the map data visible", async ({ page }) => {
  await installApiMocks(page, {
    regionsOverride: {
      contentDiagnostics: {
        state: "degraded",
        labelCatalogStatus: "not_applicable",
        rosterStatus: "partial",
        rosterIsolatedCount: 1,
        rosterIssueCounts: { missing_area_key: 1 },
        issues: ["roster_missing_area_key"],
      },
    },
  });
  await page.goto("/dashboard");

  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator('[data-module="ranking"] [data-region-content-diagnostics]')).toHaveCount(0);
  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("contradictory or rolling-old roster diagnostics keep bodies but fail export closed", async ({ page }) => {
  await installApiMocks(page, {
    overviewOverride: {
      contentDiagnostics: {
        state: "complete",
        labelCatalogStatus: "available",
        rosterStatus: "partial",
        rosterIsolatedCount: 1,
        rosterIssueCounts: { duplicate_email: 1 },
        issues: [],
      },
    },
    regionsOverride: {
      contentDiagnostics: {
        state: "complete",
        labelCatalogStatus: "not_applicable",
        issues: [],
      },
    },
  });
  await page.goto("/dashboard");

  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
  await expect(page.locator("[data-freshness-banner]")).toBeHidden();
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator('[data-module="ranking"] [data-region-content-diagnostics]')).toHaveCount(0);
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("an A/A/B mismatch retries three times and commits only the overview-owned A modules", async ({ page }) => {
  const requestCounts = { overview: 0, regions: 0, users: 0 };
  const transactionAnchors = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    const path = url.pathname;
    if (path === "/api/analytics/overview") requestCounts.overview += 1;
    if (path === "/api/analytics/regions") requestCounts.regions += 1;
    if (path === "/api/analytics/overview/users") requestCounts.users += 1;
    if (["/api/analytics/overview", "/api/analytics/regions", "/api/analytics/overview/users"].includes(path)) {
      transactionAnchors.push(url.searchParams.get("as_of"));
    }
  });
  await installApiMocks(page, {
    regionsOverride: {
      rosterFingerprint: "stale-region-roster",
      publishedRunId: "stale-region-run",
    },
  });
  await page.goto("/dashboard");

  await expect(page.locator("[data-freshness-banner]")).toContainText("データを更新できませんでした");
  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(page.locator("#regionRanking")).toHaveCount(0);
  await expect(page.locator('[data-module="ranking"]')).toContainText("データを更新できませんでした");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
  expect(requestCounts).toEqual({ overview: 3, regions: 3, users: 3 });
  expect(transactionAnchors.every(Boolean)).toBeTruthy();
  expect(new Set(transactionAnchors).size).toBe(1);
});

test("a transient snapshot mismatch converges within the bounded retry and commits one complete version", async ({ page }) => {
  const requestCounts = { overview: 0, regions: 0, users: 0 };
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (path === "/api/analytics/overview") requestCounts.overview += 1;
    if (path === "/api/analytics/regions") requestCounts.regions += 1;
    if (path === "/api/analytics/overview/users") requestCounts.users += 1;
  });
  await installApiMocks(page, {
    usersOverride: {
      contentDiagnostics: {
        state: "complete", labelCatalogStatus: "available", rosterStatus: "available",
        rosterIsolatedCount: 0, rosterIssueCounts: {}, issues: [], exportAvailable: true,
      },
    },
  });
  let regionAttempt = 0;
  await page.route(/\/api\/analytics\/regions(?:\?.*)?$/, async (route) => {
    regionAttempt += 1;
    return route.fulfill({
      json: regionAttempt === 1 ? { ...regions, ...snapshotReceipt("transient") } : regions,
    });
  });
  await page.goto("/dashboard");

  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(page.locator("[data-freshness-banner]")).not.toContainText("データを更新できませんでした");
  await expect(reportOption(page, "overview_users")).toBeEnabled();
  expect(requestCounts).toEqual({ overview: 2, regions: 2, users: 2 });
});

for (const receipt of ["contentFingerprint", "newsPublishedRunId"]) {
  test(`a ${receipt} mismatch fails the sibling locally and disables CSV`, async ({ page }) => {
    await installApiMocks(page, { regionsOverride: { [receipt]: "other-publication" } });
    await page.goto("/dashboard");

    await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
    await expect(page.locator("#overviewUsers")).toContainText("roster_1");
    await expect(page.locator("#regionRanking")).toHaveCount(0);
    await expect(page.locator('[data-module="ranking"]')).toContainText("データを更新できませんでした");
    await expect(reportOption(page, "overview_users")).toBeDisabled();
  });
}

test("a content-only mismatch on refresh preserves the verified Summary body", async ({ page }) => {
  await installApiMocks(page);
  let regionCalls = 0;
  await page.route(/\/api\/analytics\/regions(?:\?.*)?$/, async (route) => {
    regionCalls += 1;
    return route.fulfill({
      json: regionCalls === 1 ? regions : {
        ...regions,
        contentFingerprint: "content-drifted-label-snapshot",
        regions: [{
          areaKey: "不整合", area: "不整合地域", rosterUsers: 1,
          activeUsers: 1, questions: 999, adoptionRate: 1, returnRate: 1,
        }],
      },
    });
  });
  await page.goto("/dashboard");
  await expect(page.locator("#regionRanking")).toContainText("関西");

  await page.locator("#mainPeriod [data-range-refresh]").click();
  await expect(page.locator("[data-freshness-banner]")).toContainText("データを更新できませんでした");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#regionRanking")).not.toContainText("不整合地域");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("new and legacy receipts select the complete sibling majority without co-committing legacy", async ({ page }) => {
  const requestCounts = { overview: 0, regions: 0, users: 0 };
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (path === "/api/analytics/overview") requestCounts.overview += 1;
    if (path === "/api/analytics/regions") requestCounts.regions += 1;
    if (path === "/api/analytics/overview/users") requestCounts.users += 1;
  });
  await installApiMocks(page, { overviewOverride: legacyReceipt });
  await page.goto("/dashboard");

  await expect(page.locator("#kpis .kpiCard")).toHaveCount(0);
  await expect(page.locator('[data-module="kpis"]')).toContainText("データを更新できませんでした");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
  expect(requestCounts).toEqual({ overview: 3, regions: 3, users: 3 });
});

test("an A/B/C mismatch keeps only the overview owner and rejects both sibling bodies", async ({ page }) => {
  await installApiMocks(page, {
    regionsOverride: snapshotReceipt("B"),
    usersOverride: snapshotReceipt("C"),
  });
  await page.goto("/dashboard");

  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
  await expect(page.locator("#regionRanking")).toHaveCount(0);
  await expect(page.locator("#overviewUsers")).toHaveCount(0);
  await expect(page.locator('[data-module="ranking"]')).toContainText("データを更新できませんでした");
  await expect(page.locator('[data-module="users"]')).toContainText("データを更新できませんでした");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("a persistent mismatch on a later refresh preserves the previously committed body", async ({ page }) => {
  await installApiMocks(page);
  let overviewCalls = 0;
  let regionCalls = 0;
  let userCalls = 0;
  await page.route(/\/api\/analytics\/overview(?:\?.*)?$/, async (route) => {
    overviewCalls += 1;
    return route.fulfill({ json: overviewCalls === 1 ? overview : {
      ...overview,
      kpis: { ...overview.kpis, activeUsers: 999 },
    } });
  });
  await page.route(/\/api\/analytics\/regions(?:\?.*)?$/, async (route) => {
    regionCalls += 1;
    return route.fulfill({ json: regionCalls === 1 ? regions : {
      ...regions,
      ...snapshotReceipt("B"),
      regions: [{
        areaKey: "不整合", area: "不整合地域", rosterUsers: 1,
        activeUsers: 1, questions: 999, adoptionRate: 1, returnRate: 1,
      }],
    } });
  });
  await page.route(/\/api\/analytics\/overview\/users(?:\?.*)?$/, async (route) => {
    userCalls += 1;
    return route.fulfill({ json: userCalls === 1 ? overviewUsers : {
      ...overviewUsers,
      ...snapshotReceipt("C"),
      users: [{ ...overviewUsers.users[0], area: "不整合ユーザー" }],
    } });
  });
  await page.goto("/dashboard");
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");

  await page.locator("#overviewUserSearch").fill("roster_00000000000000000003");
  await expect(page.locator("[data-freshness-banner]")).toContainText("データを更新できませんでした");
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  await expect(page.locator('[data-module="kpis"]')).not.toContainText("999");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#regionRanking")).not.toContainText("不整合地域");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(page.locator("#overviewUsers")).not.toContainText("不整合ユーザー");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
  expect({ overviewCalls, regionCalls, userCalls }).toEqual({ overviewCalls: 4, regionCalls: 4, userCalls: 5 });
});

test("a complete-to-legacy user refresh transition runs the full transaction and preserves committed rows", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, {
    requests,
    overviewUsersByQuery: {
      "roster_00000000000000000004": {
        ...legacyReceipt,
        users: [{ ...overviewUsers.users[0], area: "混在した旧形式ユーザー" }],
      },
    },
  });
  await page.goto("/dashboard");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(reportOption(page, "overview_users")).toBeEnabled();

  await page.locator("#overviewUserSearch").fill("roster_00000000000000000004");
  await expect(page.locator("[data-freshness-banner]")).toContainText("データを更新できませんでした");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(page.locator("#overviewUsers")).not.toContainText("混在した旧形式ユーザー");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
  expect(requests.filter((row) => row.path === "/api/analytics/overview")).toHaveLength(4);
  expect(requests.filter((row) => row.path === "/api/analytics/regions")).toHaveLength(4);
  expect(requests.filter((row) => row.path === "/api/analytics/overview/users")).toHaveLength(5);
});

nativeExportTest("a slow full transaction started by search A cannot overwrite newer search B", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests });
  let slowFullStarted = false;
  let pendingSlowResponses = 0;
  let completedSlowResponses = 0;
  let releaseSlowResponses;
  const slowGate = new Promise((resolve) => { releaseSlowResponses = resolve; });
  await page.route(/\/api\/analytics\/overview(?:\?.*)?$/, async (route) => {
    if (!slowFullStarted) return route.fallback();
    pendingSlowResponses += 1;
    await slowGate;
    await route.fulfill({
      json: { ...overview, kpis: { ...overview.kpis, activeUsers: 999 } },
    });
    completedSlowResponses += 1;
  });
  await page.route(/\/api\/analytics\/regions(?:\?.*)?$/, async (route) => {
    if (!slowFullStarted) return route.fallback();
    pendingSlowResponses += 1;
    await slowGate;
    await route.fulfill({
      json: {
        ...regions,
        regions: [{
          areaKey: "roster_00000000000000000005", area: "遅いA地域", rosterUsers: 1,
          activeUsers: 1, questions: 999, adoptionRate: 1, returnRate: 1,
        }],
      },
    });
    completedSlowResponses += 1;
  });
  let slowAUserCalls = 0;
  await page.route(/\/api\/analytics\/overview\/users(?:\?.*)?$/, async (route) => {
    const query = new URL(route.request().url()).searchParams.get("q") || "";
    if (query === "roster_00000000000000000005") {
      slowAUserCalls += 1;
      if (slowAUserCalls === 1) {
        slowFullStarted = true;
        return route.fulfill({
          json: {
            ...overviewUsers,
            ...legacyReceipt,
            users: [{ ...overviewUsers.users[0], name: "旧形式Aユーザー" }],
          },
        });
      }
      pendingSlowResponses += 1;
      await slowGate;
      await route.fulfill({
        json: {
          ...overviewUsers,
          users: [{ ...overviewUsers.users[0], area: "遅いAユーザー" }],
        },
      });
      completedSlowResponses += 1;
      return undefined;
    }
    if (query === "roster_00000000000000000006") {
      return route.fulfill({
        json: {
          ...overviewUsers,
          users: [{ ...overviewUsers.users[0], area: "高速Bユーザー" }],
        },
      });
    }
    return route.fallback();
  });

  await page.goto("/dashboard");
  await page.locator("#japanMap").evaluate((element) => { element.dataset.raceCommittedMap = "kept"; });
  await page.locator("#overviewUserSearch").fill("roster_00000000000000000005");
  await expect.poll(() => pendingSlowResponses).toBe(3);

  await page.locator("#overviewUserSearch").fill("roster_00000000000000000006");
  await expect(page.locator("#overviewUsers")).toContainText("高速Bユーザー");
  await expect(reportOption(page, "overview_users")).toBeEnabled();

  releaseSlowResponses();
  await expect.poll(() => completedSlowResponses).toBe(3);
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  await expect(page.locator('[data-module="kpis"]')).not.toContainText("999");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#regionRanking")).not.toContainText("遅いA地域");
  await expect(page.locator("#japanMap")).toHaveAttribute("data-race-committed-map", "kept");
  await expect(page.locator("#japanMap svg")).toHaveCount(1);
  await expect(page.locator("#overviewUsers")).toContainText("高速Bユーザー");
  await expect(page.locator("#overviewUsers")).not.toContainText("遅いAユーザー");
  const downloadPromise = page.waitForEvent("download");
  await chooseReport(page, "overview_users");
  await downloadPromise;
  await expect(page.locator("#exportFeedback")).toContainText("ユーザー一覧のダウンロードを開始しました");
  expect(requests.filter((row) => (
    row.method === "POST" && row.path === "/api/export/jobs"
  )).at(-1)?.body).toMatchObject({
    q: "roster_00000000000000000006",
    expectedPublishedRunId: "run-20260823-01",
    expectedRosterFingerprint: "roster-fingerprint-1",
    expectedContentFingerprint: "content-fingerprint-1",
    expectedScopePolicyVersion: "summary_department_v2",
    expectedWindowStart: "2026-08-16T15:00:00Z",
    expectedWindowEnd: "2026-08-23T01:00:00Z",
    expectedWindowTimezone: "Asia/Tokyo",
  });
});

test("an all-legacy Overview preserves usable bodies but fails CSV closed", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, {
    requests,
    overviewOverride: legacyReceipt,
    regionsOverride: legacyReceipt,
    usersOverride: legacyReceipt,
  });
  await page.goto("/dashboard");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
  await expect(page.locator("[data-freshness-banner]")).toBeHidden();
  await expect(reportOption(page, "overview_users")).toBeDisabled();
  expect(requests.filter((row) => row.path === "/api/analytics/overview")).toHaveLength(1);
  expect(requests.filter((row) => row.path === "/api/analytics/regions")).toHaveLength(1);
  expect(requests.filter((row) => row.path === "/api/analytics/overview/users")).toHaveLength(1);
});

test("an all-legacy refresh cannot overwrite a previously verified Overview snapshot", async ({ page }) => {
  await installApiMocks(page);
  let serveLegacy = false;
  await page.route(/\/api\/analytics\/overview(?:\?.*)?$/, async (route) => {
    if (!serveLegacy) return route.fallback();
    return route.fulfill({
      json: {
        ...overview,
        ...legacyReceipt,
        kpis: { ...overview.kpis, activeUsers: 999 },
      },
    });
  });
  await page.route(/\/api\/analytics\/regions(?:\?.*)?$/, async (route) => {
    if (!serveLegacy) return route.fallback();
    return route.fulfill({
      json: {
        ...regions,
        ...legacyReceipt,
        regions: [{
          areaKey: "旧形式", area: "旧形式地域", rosterUsers: 1,
          activeUsers: 1, questions: 999, adoptionRate: 1, returnRate: 1,
        }],
      },
    });
  });
  await page.route(/\/api\/analytics\/overview\/users(?:\?.*)?$/, async (route) => {
    if (!serveLegacy) return route.fallback();
    return route.fulfill({
      json: {
        ...overviewUsers,
        ...legacyReceipt,
        users: [{ ...overviewUsers.users[0], area: "旧形式ユーザー" }],
      },
    });
  });

  await page.goto("/dashboard");
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(reportOption(page, "overview_users")).toBeEnabled();

  serveLegacy = true;
  await page.locator("#mainPeriod [data-range-refresh]").click();
  await expect(page.locator("[data-freshness-banner]")).toContainText("データを更新できませんでした");
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  await expect(page.locator('[data-module="kpis"]')).not.toContainText("999");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#regionRanking")).not.toContainText("旧形式地域");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(page.locator("#overviewUsers")).not.toContainText("旧形式ユーザー");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("a refresh failure cannot erase initially rendered legacy bodies", async ({ page }) => {
  await installApiMocks(page, {
    overviewOverride: legacyReceipt,
    regionsOverride: legacyReceipt,
    usersOverride: legacyReceipt,
  });
  let failRefresh = false;
  await page.route(/\/api\/analytics\/(?:overview(?:\/users)?|regions)(?:\?.*)?$/, async (route) => {
    if (!failRefresh) return route.fallback();
    return route.fulfill({
      status: 503,
      json: { detail: { code: "source_unavailable", message: "legacy refresh unavailable" } },
    });
  });

  await page.goto("/dashboard");
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(page.locator("[data-freshness-banner]")).toBeHidden();

  failRefresh = true;
  await page.locator("#mainPeriod [data-range-refresh]").click();
  await expect(page.locator("[data-freshness-banner]")).toContainText("最新データを取得できませんでした。表示中の内容を保持しています。");
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("24");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("a failed filtered-user refresh keeps committed rows with one stable inline error", async ({ page }) => {
  await installApiMocks(page);
  await page.route(/\/api\/analytics\/overview\/users(?:\?.*)?$/, async (route) => {
    const query = new URL(route.request().url()).searchParams.get("q") || "";
    if (query !== "roster_00000000000000000007") return route.fallback();
    return route.fulfill({
      status: 503,
      json: { detail: { code: "source_unavailable", message: "filtered users unavailable" } },
    });
  });
  await page.goto("/dashboard");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(reportOption(page, "overview_users")).toBeEnabled();

  await page.locator("#overviewUserSearch").fill("roster_00000000000000000007");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(page.locator('[data-module="users"] [data-user-refresh-error]')).toHaveText(
    "ユーザー一覧を更新できませんでした。表示中の内容を保持しています。",
  );
  await expect(page.locator('[data-module="users"] [data-user-refresh-error]')).toHaveCount(1);
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("historical environment gaps are explained without fake unknown charts", async ({ page }) => {
  await installApiMocks(page, {
    overviewOverride: {
      deviceDistribution: [],
      deviceMeasurement: { measuredCount: 0, totalCount: 77, measurementState: "not_measured", measurementReason: "historical_unavailable" },
      modeDistribution: [],
      modeMeasurement: { measuredCount: 0, totalCount: 77, measurementState: "not_measured", measurementReason: "historical_unavailable" },
    },
  });
  await page.goto("/dashboard");
  const environment = page.locator('[data-module="environment"]');
  await expect(environment.getByText("の記録はありません。", { exact: false })).toHaveCount(2);
  await expect(environment.locator("#deviceChart")).toHaveCount(0);
  await expect(environment.locator("#modeChart")).toHaveCount(0);
  await expect(page.locator('[data-module="kpis"] .kpiCard')).toHaveCount(6);
});

test("one broken environment axis cannot erase valid hourly and device analytics", async ({ page }) => {
  await installApiMocks(page, {
    overviewOverride: {
      modeMeasurement: { measuredCount: 78, totalCount: 77, measurementState: "measured", measurementReason: "complete" },
    },
  });
  await page.goto("/dashboard");

  const environment = page.locator('[data-module="environment"]');
  await expect(environment.locator("#hourChart")).toHaveCount(1);
  await expect(environment.locator("#deviceChart")).toHaveCount(1);
  await expect(environment).not.toContainText("モード分析の計測範囲");
  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
});

test("one malformed product or trend row is isolated without erasing valid rows", async ({ page }) => {
  await installApiMocks(page, {
    overviewOverride: {
      usageTrend: [
        overview.usageTrend[0],
        { date: "2026-08-23", activeUsers: -1, questions: 62, isPartial: true },
      ],
      productTaskMatrix: [
        overview.productTaskMatrix[0],
        { product: "破損行", task: "fact_lookup", taskLabel: "情報確認", count: -1 },
      ],
    },
  });
  await page.goto("/dashboard");

  await expect(page.locator('[data-module="usage"] #usageChart')).toHaveCount(1);
  const usage = page.locator('[data-module="usage"]');
  await expect(usage).toContainText("確認できた分を表示しています");
  const day = usage.locator("tbody tr").filter({ hasText: "2026-08-23" }).last();
  await expect(day.locator("td").nth(1)).toHaveText("62");
  await expect(day.locator("td").nth(2)).toHaveText("未確認");
  expect(await usage.locator("canvas").evaluate(canvas => window.Chart.getChart(canvas).data.datasets[1].data.at(-1))).toBeNull();
  await expect(page.locator('[data-module="products"] #productChart')).toHaveCount(1);
  await expect(page.locator('[data-module="products"] #productMatrix')).toContainText("テルフュージョン");
  await expect(page.locator('[data-module="products"]')).not.toContainText("製品マトリクス 2行目");
});

test("product scope switches both charts and keeps unique questions separate from task counts on desktop and mobile", async ({ page }) => {
  const primary = "メディセーフウィズSmartリモコン";
  const products = Array.from({ length: 12 }, (_, i) => ({ label: i === 0 ? primary : `製品${i + 1}`, count: i === 0 ? 3 : 1 }));
  const matrix = products.map(({label, count}, i) => ({
    product: label, task: i === 11 ? "type_not_recorded" : "fact_lookup",
    taskLabel: i === 11 ? "種類未判定" : "情報確認", count,
  }));
  matrix.push({ product: primary, task: "comparison_selection", taskLabel: "比較・選定", count: 1 });
  await installApiMocks(page, { overviewOverride: {
    productRanking: products, topProducts: products.slice(0, 10), productTaskMatrix: matrix,
    productBreakdown: {
      answerAttempts: 22, firstQuestions: 20, linkedExtraAttempts: 1, unlinkedAttempts: 1,
      primaryProductQuestions: 14, topTenQuestions: 12, typedProductQuestions: 13,
      untypedProductQuestions: 1, taskAssignments: 14,
      missingProductReasons: { noCandidate: 3, unresolved: 1, noPrimary: 1, unmeasured: 1 },
    },
  } });
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.goto("/dashboard");
  const panel = page.locator('[data-module="products"]');
  await expect(panel.locator('[data-product-metric="primaryProductQuestions"]')).toHaveText("14");
  await expect(panel.locator('[data-product-metric="topTenQuestions"]')).toHaveText("12");
  await expect(panel.locator("#productChart li")).toHaveCount(10);
  await expect(panel.locator("#productMatrix tbody tr")).toHaveCount(10);
  const first = panel.locator(`#productMatrix tr[data-product="${primary}"]`);
  await expect(first).toHaveAttribute("data-count", "3");
  await expect(first.locator('[data-task="fact_lookup"]')).toHaveAttribute("data-count", "3");
  await expect(first.locator('[data-task="comparison_selection"]')).toHaveAttribute("data-count", "1");
  await panel.locator('[data-product-scope="all"]').click();
  await expect(panel.locator("#productChart li")).toHaveCount(12);
  await expect(panel.locator("#productMatrix tbody tr")).toHaveCount(12);
  const unknownType = panel.locator('tr[data-product="製品12"] [data-task="type_not_recorded"]');
  await expect(unknownType).toHaveAttribute("data-count", "1");
  for (const width of [1440, 390, 360]) {
    await page.setViewportSize({ width, height: 900 });
    await expect(unknownType).toBeVisible();
    expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBeTruthy();
    expect(await unknownType.evaluate(el => parseFloat(getComputedStyle(el).fontSize))).toBeGreaterThanOrEqual(14);
    expect(await first.locator("th").evaluate(el => parseFloat(getComputedStyle(el).fontSize))).toBeGreaterThanOrEqual(14);
    if (width < 400) {
      const title = await first.locator("th").boundingBox();
      const count = await first.locator(".productQuestionTotal").boundingBox();
      expect(count.y).toBeGreaterThanOrEqual(title.y + title.height - 1);
    }
  }
  await expect(unknownType.locator(".productMobileLabel")).toBeVisible();
  await panel.locator('[data-product-scope="top"]').click();
  await expect(panel.locator("#productMatrix tbody tr")).toHaveCount(10);
});

test("unresolved product candidates do not add technical notes beside product analytics", async ({ page }) => {
  await installApiMocks(page, {
    overviewOverride: {
      productResolution: {
        candidateCount: 12,
        resolvedCount: 10,
        unresolvedQuestions: 2,
        resolutionRate: 10 / 12,
        measuredCount: 12,
        totalCount: 12,
        measurementState: "measured",
        measurementReason: "complete",
      },
    },
  });
  await page.goto("/dashboard");
  await expect(page.locator('[data-module="products"]')).not.toContainText("正式な製品名を確認できなかった質問 2件");
});

test("an unknown historical category is shown as unclassified without hiding valid modules", async ({ page }) => {
  await installApiMocks(page, {
    overviewOverride: {
      questionCategories: [{ key: "unclassified", label: "判定不能", count: 1, rate: 1 }],
    },
  });
  await page.goto("/dashboard");
  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
  await expect(page.locator("main")).toContainText("判定不能");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
});

test("one user with missing analytics does not hide other valid users", async ({ page }) => {
  await installApiMocks(page, {
    usersOverride: {
      users: [{
        rosterId: "roster_ok",
        name: "正常ユーザー",
        email: "ok@example.com",
        role: "本社MR",
        department: "MR(DM)",
        workplace: "大阪",
        area: "関西",
        areaKey: "関西",
        labels: [],
        lastActiveAt: "",
        activeDays7: 0,
        userMessageCount7: 0,
        activeDaysInPeriod: 0,
        userMessageCountInPeriod: 0,
        completeDelivery: { value: null, measuredCount: 0, totalCount: 0, measurementState: "no_usage", measurementReason: "no_usage" },
        activity: "dormant",
        activityLabel: "休眠ユーザー",
      }, {
        rosterId: "roster_bad",
        name: "契約欠落",
        email: "missing@example.com",
        role: "コントラクトMR",
        department: "MR(DM)",
        workplace: "大阪",
        area: "関西",
        areaKey: "関西",
        labels: [],
        lastActiveAt: "",
        activeDays7: 0,
        userMessageCount7: 0,
        activeDaysInPeriod: 0,
        userMessageCountInPeriod: 0,
        completeDelivery: { value: null, measuredCount: 0, totalCount: 0, measurementState: "no_usage", measurementReason: "no_usage" },
        activityLabel: "休眠ユーザー",
      }],
    },
  });
  await page.goto("/dashboard");
  await expect(page.locator("#overviewUsers")).toContainText("roster_ok");
  await expect(page.locator("#overviewUsers")).toContainText("roster_bad");
  await expect(page.locator("#overviewUsers")).toContainText("未測定");
  await expect(page.locator('[data-module="users"]')).not.toContainText("契約上の欠落を 1件");
  await expect(page.locator("#regionRanking")).toContainText("関西");
});

test("stale freshness metadata never hides otherwise available data", async ({ page }) => {
  const staleFreshness = {
    ...overview.freshness,
    state: "stale",
    dataThrough: "2026-08-20T00:00:00Z",
    publishedAt: "2026-08-20T00:05:00Z",
  };
  await installApiMocks(page, {
    overviewOverride: { freshness: staleFreshness },
    usersOverride: { freshness: staleFreshness },
  });
  await page.goto("/dashboard");
  await expect(page.locator("[data-freshness-banner]")).not.toContainText("3時間ごと");
  await expect(page.locator("[data-freshness-banner]")).not.toContainText("反映済み");
  await expect(page.locator("[data-freshness-banner]")).not.toContainText("2026/08/20");
  await expect(page.locator("[data-freshness-banner]")).toBeHidden();
  await expect(page.locator("[data-publication-freshness]")).toBeVisible();
  await expect(page.locator("[data-publication-freshness]")).toContainText("更新が遅れています");
  await expect(page.locator("[data-publication-status]")).toContainText("2026/08/20 09:00");
  await expect(page.locator("[data-publication-status]")).not.toContainText("前回の集計完了");
  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(page.locator("#regionRanking")).toContainText("関西");
});

test("a displayed publication warns when its server freshness deadline passes", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-08-23T01:00:00Z") });
  const before = { ...overview.freshness, state: "fresh", freshUntil: "2026-08-23T01:05:00Z" };
  await installApiMocks(page, { overviewOverride: { freshness: before } });
  await page.goto("/dashboard");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  const warning = page.locator("[data-publication-freshness]");
  await expect(warning).toBeHidden();
  await page.clock.fastForward(301_000);
  await expect(warning).toBeVisible();
  await expect(warning).toContainText("更新が遅れています");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
});

test("module freshness follows its endpoint after a top-level period change", async ({ page }) => {
  await page.clock.install({ time: new Date("2026-08-23T01:00:00Z") });
  const first = { state: "fresh", dataThrough: "2026-08-22T23:03:00Z", freshUntil: "2026-08-23T01:03:00Z" };
  const later = { state: "fresh", dataThrough: "2026-08-22T23:10:00Z", freshUntil: "2026-08-23T01:10:00Z" };
  const requests = [];
  await installApiMocks(page, { overviewOverride: { freshness: first },
    overviewByPreset: { last_14d: { freshness: later } }, requests });
  // The independent endpoint may still serve an older publication even after
  // every panel has applied the top calendar's date range.
  await page.route(/\/api\/analytics\/(?:environment|trend)(?:\?.*)?$/, async (route) => {
    if (new URL(route.request().url()).searchParams.get("preset") !== "last_14d") return route.fallback();
    requests.push({ path: new URL(route.request().url()).pathname });
    return route.fulfill({ json: { ...overview, freshness: first } });
  });
  await page.goto("/dashboard");
  await expect(page.locator("#usageChart")).toBeVisible();
  await expect(page.locator("[data-module-freshness]")).toHaveCount(0);
  const trendRequests = () => requests.filter((r) => r.path === "/api/analytics/trend").length;
  const initial = trendRequests();
  await applyPeriod(page, "last_14d");
  await expect(page.locator('[data-module-freshness="usage"]')).toBeAttached();
  expect(trendRequests()).toBe(initial + 1);
  await page.clock.fastForward(181_000);
  await expect(page.locator("[data-publication-freshness]")).toBeHidden();
  await expect(page.locator('[data-module-freshness="environment"]')).toBeVisible();
  await expect(page.locator('[data-module-freshness="usage"]')).toContainText("更新が遅れています");
  await expect(page.locator("#usageChart")).toBeVisible();
});

for (const [view, path, chatSelector] of [
  ["overview", "/dashboard", "[data-publication-freshness]"],
  ["personal", "/dashboard?page=user&roster=roster_1", "[data-freshness-banner]"],
]) {
  test(`${view} News expires independently of the displayed Chat publication`, async ({ page }) => {
    await page.clock.install({ time: new Date("2026-08-23T01:00:00Z") });
    const chat = { ...overview.freshness, freshUntil: "2026-08-23T01:10:00Z" };
    await installApiMocks(page, {
      overviewOverride: { freshness: chat }, detailOverride: { freshness: chat },
      newsUsageOverride: { state: { ...newsUsage.state, freshUntil: "2026-08-23T01:03:00Z" } },
    });
    await page.goto(path);
    const news = page.locator("[data-news-freshness]");
    const primary = page.locator(chatSelector);
    await expect(news).toHaveCount(1);
    await expect(news).toBeHidden();
    await page.clock.fastForward(181_000);
    await expect(news).toBeVisible();
    await expect(news).toContainText("更新が遅れています");
    await expect(primary).toBeHidden();
    await page.clock.fastForward(420_000);
    await expect(primary).toBeVisible();
    await expect(primary).toContainText("更新が遅れています");
  });
}

test("malformed update metadata is isolated and never erases valid overview modules", async ({ page }) => {
  await installApiMocks(page, {
    overviewOverride: {
      scopeUserCount: null,
      freshness: { state: "broken" },
      analyticsQuality: { contractVersion: "broken" },
    },
  });
  await page.goto("/dashboard");

  await expect(page.locator("[data-freshness-banner]")).toBeHidden();
  await expect(page.locator("[data-freshness-banner]")).toBeHidden();
  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
  await expect(page.locator('[data-module="usage"] [data-partial-days]')).toHaveText("途中集計：2026-08-23（日本時間）");
  await expect(page.locator('[data-module="products"]')).toContainText("テルフュージョン");
});

test("rolling old response fields keep valid bodies visible but never enable an unverifiable CSV", async ({ page }) => {
  const legacyComplete = { ...overview.kpis.completeDelivery };
  delete legacyComplete.measurementReason;
  const legacyKpis = { ...overview.kpis, completeDelivery: legacyComplete };
  delete legacyKpis.p95Latency;
  await installApiMocks(page, {
    overviewOverride: {
      scopePolicyVersion: null,
      rosterFingerprint: null,
      publishedRunId: null,
      kpis: legacyKpis,
    },
    usersOverride: {
      scopePolicyVersion: null,
      rosterFingerprint: null,
      publishedRunId: null,
    },
    regionsOverride: {
      scopePolicyVersion: null,
      rosterFingerprint: null,
      publishedRunId: null,
    },
  });
  await page.goto("/dashboard");

  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
  await expect(page.locator('[data-module="kpis"]')).toContainText("回答成功率");
  await expect(page.locator('[data-module="kpis"]')).not.toContainText("P95応答時間: 計測範囲を確認できません");
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("[data-freshness-banner]")).toBeHidden();
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("an invalid analysis window cannot be co-committed with complete summary receipts", async ({ page }) => {
  await installApiMocks(page, {
    usersOverride: { windowStart: "not-a-date" },
  });
  await page.goto("/dashboard");

  await expect(page.locator('[data-module="kpis"]')).toContainText("24");
  await expect(page.locator("#overviewUsers")).toHaveCount(0);
  await expect(page.locator('[data-module="users"]')).toContainText("データを更新できませんでした");
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("one broken KPI field cannot erase valid sibling KPI cards", async ({ page }) => {
  await installApiMocks(page, {
    overviewOverride: {
      kpis: {
        ...overview.kpis,
        p95Latency: { valueMs: 5000, measuredCount: 8, totalCount: 7, measurementState: "measured", measurementReason: "complete" },
      },
    },
  });
  await page.goto("/dashboard");

  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
  await expect(page.locator('[data-module="kpis"]')).toContainText("91.0%");
  await expect(page.locator('[data-module="kpis"]')).toContainText("計測情報なし");
  await expect(page.locator('[data-module="usage"] [data-partial-days]')).toHaveText("途中集計：2026-08-23（日本時間）");
});

test("unavailable pipeline diagnostics are explicit while published facts remain visible", async ({ page }) => {
  const analyticsQuality = {
    ...overview.analyticsQuality,
    sourcePipeline: {
      publishedRunId: "run-20260823-01",
      latestRunId: "",
      latestRunStatus: "",
      latestRunErrorCode: "",
      latestRunFinishedAt: "",
      diagnosticsStatus: "unavailable",
      diagnosticsErrorCode: "schema_unavailable",
      state: "unavailable",
      quarantinedEventCount: 0,
      deduplicatedDeliveryCount: 0,
      repairedDuplicateFactCount: 0,
      axisUnmeasuredFindingCount: 0,
      batchBlockingFailureCount: 0,
    },
  };
  await installApiMocks(page, { overviewOverride: { analyticsQuality } });
  await page.goto("/dashboard");

  await expect(page.locator("[data-freshness-banner]")).toBeHidden();
  await expect(page.locator("[data-freshness-banner]")).toBeHidden();
  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
});

test("published BU attribution gaps show their count and keep the dashboard available", async ({ page }) => {
  const sourcePipeline = { ...overview.analyticsQuality.sourcePipeline, state: "degraded",
    quarantinedEventCount: 0, axisUnmeasuredFindingCount: 0, unattributedQuestionCount: 2 };
  await installApiMocks(page, {
    overviewOverride: { analyticsQuality: { ...overview.analyticsQuality, sourcePipeline } },
  });
  await page.goto("/dashboard");
  await expect(page.locator("[data-publication-status]")).toContainText("初回質問数に含めていない質問が2件");
  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
});

test("rolling compatibility and independent region-user metadata failures preserve each body", async ({ page }) => {
  const legacySourcePipeline = { ...overview.analyticsQuality.sourcePipeline };
  delete legacySourcePipeline.diagnosticsStatus;
  delete legacySourcePipeline.diagnosticsErrorCode;
  await installApiMocks(page, {
    overviewOverride: {
      analyticsQuality: {
        ...overview.analyticsQuality,
        sourcePipeline: legacySourcePipeline,
      },
    },
    usersOverride: { scopeUserCount: null, freshness: null },
    regionsOverride: { scopeUserCount: null, freshness: null },
  });
  await page.goto("/dashboard");

  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
  await expect(page.locator("#overviewUsers")).toContainText("roster_1");
  await expect(page.locator("#regionRanking")).toContainText("関西");
  await expect(page.locator("[data-freshness-banner]")).toBeHidden();
  await expect(page.locator("[data-freshness-banner]")).not.toContainText("反映済み");
  await expect(page.locator("[data-freshness-banner]")).not.toContainText("2026/08/23");
  await expect(page.locator("[data-freshness-banner]")).not.toContainText("3時間ごと");
});

test("a blocked latest refresh keeps the previous published dashboard and explains the failure", async ({ page }) => {
  const analyticsQuality = {
    ...overview.analyticsQuality,
    sourcePipeline: {
      ...overview.analyticsQuality.sourcePipeline,
      latestRunId: "run-blocked",
      latestRunStatus: "failed",
      latestRunErrorCode: "DataQualityGateError",
      latestRunFinishedAt: "2026-08-23T02:00:00Z",
      state: "blocked",
      batchBlockingFailureCount: 2,
    },
  };
  await installApiMocks(page, { overviewOverride: { analyticsQuality } });
  await page.goto("/dashboard");

  await expect(page.locator("[data-freshness-banner]")).toBeHidden();
  await expect(page.locator("[data-freshness-banner]")).toBeHidden();
  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
});

test("a slower obsolete period request cannot overwrite the latest selection", async ({ page }) => {
  await installApiMocks(page, {
    overviewByPreset: {
      last_30d: { kpis: { ...overview.kpis, activeUsers: 30 } },
      last_14d: { kpis: { ...overview.kpis, activeUsers: 14 } },
    },
  });
  let releaseOlder;
  let olderPending = false;
  let olderFinished;
  const olderGate = new Promise((resolve) => { releaseOlder = resolve; });
  const olderResponse = new Promise((resolve) => { olderFinished = resolve; });
  await page.route(/\/api\/analytics\/overview(?:\?.*)?$/, async (route) => {
    if (new URL(route.request().url()).searchParams.get("preset") !== "last_30d") return route.fallback();
    olderPending = true;
    await olderGate;
    try { return await route.fallback(); }
    finally { olderFinished(); }
  });
  await page.goto("/dashboard");
  await expect(page.locator("#pageRoot")).toHaveAttribute("aria-busy", "false");
  await applyPeriod(page, "last_30d");
  await expect.poll(() => olderPending).toBe(true);
  await applyPeriod(page, "last_14d");
  await expect(page).toHaveURL(/(?:\?|&)preset=last_14d(?:&|$)/);
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("14");
  releaseOlder();
  await olderResponse;
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await expect(page).toHaveURL(/(?:\?|&)preset=last_14d(?:&|$)/);
  await expect(page.locator('[data-module="kpis"] .kpiCard').first()).toContainText("14");
});

test("the real 80-person overview is paginated and never rendered as one long table", async ({ page }) => {
  await installApiMocks(page, { usersOverride: { users: makeAnalyticsUsers(80) } });
  await page.goto("/dashboard");
  await expect(page.locator("#overviewUsers tbody tr")).toHaveCount(15);
  await expect(page.locator('[data-module="users"]')).toContainText("1–15 / 80名");
  await page.locator("#overviewUsers [data-user-sort=id_asc]").click();
  await page.getByRole("button", { name: "次のページ" }).click();
  await expect(page.locator("#overviewUsers tbody tr").first()).toContainText("roster_16");
});

test("local pagination cannot cancel an in-flight user filter refresh", async ({ page }) => {
  const filteredUsers = makeAnalyticsUsers(80).map((user, index) => ({
    ...user,
    area: `検索結果 ${String(index + 1).padStart(2, "0")}`,
  }));
  const requests = [];
  await installApiMocks(page, {
    requests,
    usersOverride: { users: makeAnalyticsUsers(80) },
    overviewUsersDelayByQuery: { "roster_00000000000000000008": 700 },
    overviewUsersByQuery: { "roster_00000000000000000008": { users: filteredUsers } },
  });
  await page.goto("/dashboard");
  await expect(page.locator('[data-module="users"]')).toContainText("1–15 / 80名");

  const filteredRequest = page.waitForRequest((request) => {
    const url = new URL(request.url());
    return url.pathname === "/api/analytics/overview/users"
      && url.searchParams.get("q") === "roster_00000000000000000008";
  });
  await page.locator("#overviewUserSearch").fill("roster_00000000000000000008");
  await filteredRequest;
  await page.getByRole("button", { name: "次のページ" }).click();

  await expect(page.locator('[data-module="users"]')).toContainText("16–30 / 80名");
  await expect(page.locator("#overviewUsers tbody tr").first()).toContainText("検索結果 16");
  await expect(reportOption(page, "overview_users")).toBeEnabled();
  expect(new URLSearchParams(
    requests.filter((row) => row.path === "/api/analytics/overview/users").at(-1).search,
  ).get("q")).toBe("roster_00000000000000000008");
});

test("historical not-measured completion is not presented as a global zero", async ({ page }) => {
  await installApiMocks(page, {
    overviewOverride: {
      kpis: {
        ...overview.kpis,
        completeDelivery: measurementForTest(null, 0, 77, "not_measured"),
      },
    },
  });
  await page.goto("/dashboard");
  const card = page.locator('[data-module="kpis"] .kpiCard').filter({ hasText: "回答成功率" });
  await expect(card).toContainText("過去データ未記録");
  await expect(card).not.toContainText("0.0%");
});

function measurementForTest(value, measuredCount, totalCount, measurementState) {
  const measurementReason = measurementState === "measured" ? "complete"
    : measurementState === "no_usage" ? "no_usage" : "historical_unavailable";
  return { value, measuredCount, totalCount, measurementState, measurementReason };
}
