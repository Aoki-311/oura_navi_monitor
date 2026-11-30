const { reportOption } = require("../export-menu.cjs");
const { test, expect } = require("@playwright/test");
const { installApiMocks, overview } = require("./fixtures");
const { openPeriod, showMonth, selectDate, draftPeriod, applyPreset } = require("./date-range-helpers");

const initialQuery = "preset=custom&start=2026-08-20&end=2026-08-23";
const personalPath = `/dashboard?page=user&roster=roster_1&${initialQuery}`;
const detailRequests = (requests) => requests.filter((row) => row.path === "/api/analytics/users/roster_1");

test.beforeEach(async ({ page }) => {
  await page.clock.setFixedTime(new Date("2026-09-06T03:00:00Z"));
});

for (const scope of ["overview", "user"]) {
  for (const nextAction of ["apply", "cancel"]) {
    test(`${scope} preserves an open main period draft when an older response commits before ${nextAction}`, async ({ page }) => {
      await installApiMocks(page);
      let releaseOlder;
      let olderPending = false;
      const olderGate = new Promise((resolve) => { releaseOlder = resolve; });
      const endpoint = scope === "overview"
        ? /\/api\/analytics\/overview(?:\?.*)?$/
        : /\/api\/analytics\/users\/roster_1(?:\?.*)?$/;
      await page.route(endpoint, async (route) => {
        if (new URL(route.request().url()).searchParams.get("preset") === "last_30d") {
          olderPending = true;
          await olderGate;
        }
        return route.fallback();
      });
      await page.goto(scope === "overview" ? "/dashboard" : "/dashboard?page=user&roster=roster_1");
      await expect(page.locator("#pageRoot")).toHaveAttribute("aria-busy", "false");
      const form = page.locator("#mainPeriod");
      await applyPreset(form, "last_30d");
      await expect.poll(() => olderPending).toBe(true);

      await openPeriod(form);
      await form.locator('[data-range-preset="last_14d"]').click();
      await showMonth(form, "2026-08-24");
      const focusedDate = form.locator('[data-date="2026-08-24"]');
      await focusedDate.focus();
      const originalForm = await form.elementHandle();
      const originalFocus = await focusedDate.elementHandle();
      releaseOlder();
      await expect(page).toHaveURL(/(?:\?|&)preset=last_30d(?:&|$)/);

      expect(await originalForm.evaluate((node) => node.isConnected && document.querySelector("#mainPeriod") === node)).toBe(true);
      expect(await originalFocus.evaluate((node) => document.activeElement === node)).toBe(true);
      await expect(form.locator("[data-range-popup]")).toBeVisible();
      await expect(form.locator("[data-applied-range]")).toHaveText("2026/08/08 — 2026/09/06");
      await expect(form.locator('[name="start"]')).toHaveValue("2026-08-24");
      await expect(form.locator('[name="end"]')).toHaveValue("2026-09-06");
      await expect(form.locator("[data-calendar-month]")).toHaveText("2026年8月");
      await expect(form.locator('[data-range-preset="last_14d"]')).toHaveAttribute("aria-pressed", "true");

      if (nextAction === "apply") {
        await form.locator("[data-range-apply]").click();
        await expect(page).toHaveURL(/(?:\?|&)preset=last_14d(?:&|$)/);
        await expect(form.locator("[data-applied-range]")).toHaveText("2026/08/24 — 2026/09/06");
      } else {
        await form.locator("[data-range-cancel]").click();
        await openPeriod(form);
        await expect(form.locator('[name="start"]')).toHaveValue("2026-08-08");
        await expect(form.locator('[name="end"]')).toHaveValue("2026-09-06");
        await expect(form.locator('[data-range-preset="last_30d"]')).toHaveAttribute("aria-pressed", "true");
        await expect(page).toHaveURL(/(?:\?|&)preset=last_30d(?:&|$)/);
      }
    });
  }
}

for (const dismiss of ["cancel", "outside", "escape"]) {
  test(`${dismiss} closes the period popup and discards an unapplied range`, async ({ page }) => {
    const requests = [];
    await installApiMocks(page, { requests });
    await page.goto(personalPath);
    await expect(page.locator('[data-news-kpi="tabViews"]')).toBeVisible();
    const form = page.locator("#mainPeriod");
    await expect(form.locator("[data-range-popup]")).toBeHidden();
    await expect(form.locator("[data-range-trigger]")).toHaveAttribute("aria-expanded", "false");
    const before = detailRequests(requests).length;
    await draftPeriod(form, "2026-08-03", "2026-08-07");
    await expect(form.locator("[data-range-trigger]")).toHaveAttribute("aria-expanded", "true");
    await expect(form.locator("[data-applied-range]")).toHaveText("2026/08/20 — 2026/08/23");
    if (dismiss === "cancel") await form.locator("[data-range-cancel]").click();
    else if (dismiss === "outside") await page.locator(".appHeader").click({ position: { x: 10, y: 10 } });
    else await page.keyboard.press("Escape");
    await expect(form.locator("[data-range-popup]")).toBeHidden();
    await expect(form.locator("[data-range-trigger]")).toHaveAttribute("aria-expanded", "false");
    expect(detailRequests(requests)).toHaveLength(before);
    await expect(page).toHaveURL(/start=2026-08-20&end=2026-08-23/);
    await openPeriod(form);
    await expect(form.locator('[name="start"]')).toHaveValue("2026-08-20");
    await expect(form.locator('[name="end"]')).toHaveValue("2026-08-23");
  });
}

test("the calendar highlights a range across months and applies inclusive JST bounds once", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests });
  await page.goto(personalPath);
  await expect(page.locator('[data-news-kpi="tabViews"]')).toBeVisible();
  const form = page.locator("#mainPeriod");
  const before = detailRequests(requests).length;
  await selectDate(form, "2026-08-10");
  await form.locator('[data-date="2026-08-12"]').hover();
  await expect(form.locator(".rangePreview [data-date]")).toHaveCount(3);
  expect(await form.locator(".rangePreview [data-date]").evaluateAll((nodes) => nodes.map((node) => node.dataset.date))).toEqual(["2026-08-10", "2026-08-11", "2026-08-12"]);
  await form.locator("[data-range-clear]").click();
  await selectDate(form, "2026-08-30");
  await expect(form.locator("[data-range-apply]")).toBeDisabled();
  await selectDate(form, "2026-09-03");
  await expect(form.locator("[data-calendar-month]")).toHaveText("2026年9月");
  for (const date of ["2026-09-01", "2026-09-02", "2026-09-03"]) {
    await expect(form.locator(`[data-date="${date}"]`)).toHaveAttribute("aria-pressed", "true");
  }
  await expect(form.locator('[data-date="2026-09-04"]')).toHaveAttribute("aria-pressed", "false");
  await showMonth(form, "2026-08-30");
  await expect(form.locator('[data-date="2026-08-30"]')).toHaveAttribute("aria-pressed", "true");
  await expect(form.locator('[data-date="2026-08-31"]')).toHaveAttribute("aria-pressed", "true");
  await expect(form.locator('[data-date="2026-08-29"]')).toHaveAttribute("aria-pressed", "false");
  expect(detailRequests(requests)).toHaveLength(before);
  await form.locator("[data-range-apply]").click();
  await expect(form.locator("[data-range-popup]")).toBeHidden();
  await expect(page).toHaveURL(/start=2026-08-30&end=2026-09-03/);
  await expect.poll(() => detailRequests(requests).length).toBe(before + 1);
  const bounds = new URLSearchParams(detailRequests(requests).at(-1).search);
  expect(bounds.get("start")).toBe("2026-08-30T00:00:00+09:00");
  expect(bounds.get("end")).toBe("2026-09-04T00:00:00+09:00");
  await expect(form.locator("[data-applied-range]")).toHaveText("2026/08/30 — 2026/09/03");
});

test("keyboard navigation chooses range dates and future dates cannot be selected", async ({ page }) => {
  await installApiMocks(page);
  await page.goto(personalPath);
  await expect(page.locator('[data-news-kpi="tabViews"]')).toBeVisible();
  const form = page.locator("#mainPeriod");
  await selectDate(form, "2026-08-21", { keyboard: true });
  await form.locator('[data-date="2026-08-21"]').press("ArrowRight");
  await expect(form.locator('[data-date="2026-08-22"]')).toBeFocused();
  await page.keyboard.press("Space");
  await expect(form.locator('[name="start"]')).toHaveValue("2026-08-21");
  await expect(form.locator('[name="end"]')).toHaveValue("2026-08-22");
  await form.locator("[data-range-apply]").click();
  await expect(page).toHaveURL(/start=2026-08-21&end=2026-08-22/);
  await showMonth(form, "2026-09-06");
  await expect(form.locator('[data-date="2026-09-06"]')).toBeEnabled();
  await expect(form.locator('[data-date="2026-09-07"]')).toBeDisabled();
  await expect(form.locator("[data-calendar-next]")).toBeDisabled();
});

test("clear resets only the draft and preset selections remain explicit before applying", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests });
  await page.goto(personalPath);
  await expect(page.locator('[data-news-kpi="tabViews"]')).toBeVisible();
  const form = page.locator("#mainPeriod");
  await openPeriod(form);
  const before = detailRequests(requests).length;
  await form.locator("[data-range-clear]").click();
  await expect(form.locator('[name="start"]')).toHaveValue("");
  await expect(form.locator('[name="end"]')).toHaveValue("");
  await expect(form.locator("[data-range-apply]")).toBeDisabled();
  await expect(form.locator("[data-applied-range]")).toHaveText("2026/08/20 — 2026/08/23");
  for (const [preset, start] of [["today", "2026-09-06"], ["last_7d", "2026-08-31"], ["last_14d", "2026-08-24"], ["last_30d", "2026-08-08"]]) {
    await form.locator(`[data-range-preset="${preset}"]`).click();
    await expect(form.locator('[name="start"]')).toHaveValue(start);
    await expect(form.locator('[name="end"]')).toHaveValue("2026-09-06");
    await expect(form.locator(`[data-range-preset="${preset}"]`)).toHaveAttribute("aria-pressed", "true");
    expect(detailRequests(requests)).toHaveLength(before);
  }
  await form.locator("[data-range-apply]").click();
  await expect(page).toHaveURL(/preset=last_30d/);
  await expect.poll(() => detailRequests(requests).length).toBe(before + 1);
});

test("a custom summary period prints its dates once and keeps the calendar controls accessible", async ({ page }) => {
  await installApiMocks(page);
  const dates = "preset=custom&start=2026-08-03&end=2026-08-05";
  await page.goto("/dashboard?" + dates);
  const controls = page.locator("#mainPeriod, [data-module-date] form");
  await expect(controls).toHaveCount(7);
  for (const control of await controls.all()) {
    await expect(control.locator("[data-applied-range]")).toHaveText("2026/08/03 — 2026/08/05");
    await expect(control.locator("[data-range-trigger-label]")).toHaveText("期間を変更");
  }
  const main = page.locator("#mainPeriod");
  await main.locator("[data-range-trigger]").click();
  await expect(main.locator("[data-range-selection]")).toContainText("2026/08/03");
  await main.locator('[data-range-preset="today"]').click();
  await main.locator("[data-range-apply]").click();
  await expect(main.locator("[data-range-trigger-label]")).toHaveText("今日");
  await page.goto("/dashboard?page=user&" + dates);
  await expect(main.locator("[data-range-trigger-label]")).toHaveText("2026/08/03 — 2026/08/05");
});

test("the top calendar resets all summary modules, local overrides only affect their block", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests });
  await page.goto(`/dashboard?${initialQuery}`);
  await expect(page.locator("#deviceChart")).toBeVisible();
  const modules = {
    environment: ["env_", "/api/analytics/environment"],
    usage: ["trend_", "/api/analytics/trend"],
    activity: ["act_", "/api/analytics/activity"],
    map: ["map_", "/api/analytics/regions"],
    products: ["prod_", "/api/analytics/products"],
    news: ["news_", "/api/news-usage/overview"],
  };
  const newsPanels = page.locator(".newsUsageDashboard [data-module-date]");
  await expect(newsPanels).toHaveCount(1);
  await expect(page.locator('[data-module="newsTrend"] #news-period')).toHaveCount(1);
  for (const [name, [prefix, path]] of Object.entries(modules)) {
    const before = requests.length;
    const form = page.locator(`#${name}-period`);
    await draftPeriod(form, "2026-08-05", "2026-08-11");
    await form.locator("[data-range-apply]").click();
    await expect(page).toHaveURL(new RegExp(prefix + "start=2026-08-05"));
    const calls = requests.slice(before);
    expect(calls.map((row) => row.path)).toEqual([path]);
    const query = new URLSearchParams(calls[0].search);
    expect(query.get("end")).toBe("2026-08-12T00:00:00+09:00");
    await expect(form.locator("[data-applied-range]")).toHaveText("2026/08/05 — 2026/08/11");
    await expect(page.locator("#mainPeriod [data-applied-range]")).toHaveText("2026/08/20 — 2026/08/23");
  }

  const beforeReload = requests.length;
  await page.reload();
  for (const name of Object.keys(modules)) {
    await expect(page.locator(`#${name}-period [data-applied-range]`)).toHaveText("2026/08/05 — 2026/08/11");
  }
  await expect(page.locator("#deviceChart")).toBeVisible();
  // Restoring a local override reads just that chart at its saved dates.
  for (const [path, start] of [["/api/analytics/overview", "2026-08-20"], [modules.activity[1], "2026-08-05"], [modules.products[1], "2026-08-05"]]) {
    const periods = requests.slice(beforeReload).filter((row) => row.path === path)
      .map((row) => new URLSearchParams(row.search).get("start"));
    expect(periods).toEqual([start + "T00:00:00+09:00"]);
  }
  const beforeMain = requests.length;
  await applyPreset(page.locator("#mainPeriod"), "today");
  await expect(page).toHaveURL(/preset=today/);
  for (const [name, [prefix]] of Object.entries(modules)) {
    await expect(page.locator(`#${name}-period [data-applied-range]`)).toHaveText("2026/09/06");
    expect(new URL(page.url()).searchParams.has(prefix + "preset")).toBe(false);
  }
  const inheritedPaths = ["/api/analytics/overview", "/api/analytics/overview/users",
    modules.environment[1], modules.usage[1], modules.map[1], modules.news[1]].sort();
  const inherited = requests.slice(beforeMain);
  expect(inherited.map((row) => row.path).sort()).toEqual(inheritedPaths);
  expect(inherited.every((row) => new URLSearchParams(row.search).get("preset") === "today")).toBe(true);
  const beforeRefresh = requests.length;
  await page.locator("#mainPeriod [data-range-refresh]").click();
  await expect.poll(() => requests.slice(beforeRefresh).map((row) => row.path).sort()).toEqual(inheritedPaths);
});

test("searching employees during first load keeps News export and independently dated charts", async ({ page }) => {
  await installApiMocks(page);
  let firstOverview = true;
  let releaseFirst;
  const gate = new Promise((resolve) => { releaseFirst = resolve; });
  await page.route(/\/api\/analytics\/overview(?:\?.*)?$/, async (route) => {
    if (firstOverview) {
      firstOverview = false;
      await gate;
    }
    return route.fallback();
  });
  try {
    await page.goto("/dashboard?preset=last_7d&prod_preset=last_14d");
    await expect.poll(() => firstOverview).toBe(false);
    const input = page.locator("#overviewUserSearch");
    await input.fill("00008");
    await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
    await expect(input).toHaveValue("00008");
  } finally {
    releaseFirst();
  }
  await expect(reportOption(page, "news")).toBeEnabled();
  await expect(page.locator("#deviceChart")).toBeVisible();
  await expect(page.locator('#products-period [data-range-trigger-label]')).toContainText("14日");
  await expect(page.locator('[data-module="products"] [data-module-body]')).not.toContainText("読み込み中");
});

test("News keeps its applied period after a failed local request and clears stale charts on a global change", async ({ page }) => {
  await installApiMocks(page);
  let failNews = false;
  await page.route(/\/api\/news-usage\/overview(?:\?.*)?$/, (route) =>
    failNews ? route.fulfill({ status: 503, json: { detail: "fixture unavailable" } }) : route.fallback());
  await page.goto(`/dashboard?${initialQuery}`);
  const form = page.locator("#news-period");
  await expect(reportOption(page, "news")).toBeEnabled();
  failNews = true;
  await applyPreset(form, "last_14d");
  await expect(page.locator('[data-module="newsTrend"] [role="alert"]')).toContainText("表示中の内容を保持");
  await expect(form.locator("[data-applied-range]")).toHaveText("2026/08/20 — 2026/08/23");
  expect(new URL(page.url()).searchParams.has("news_preset")).toBe(false);
  await expect(reportOption(page, "news")).toBeEnabled();
  await applyPreset(page.locator("#mainPeriod"), "today");
  await expect(page).toHaveURL(/preset=today/);
  await expect(form.locator("[data-applied-range]")).toHaveText("2026/09/06");
  for (const name of ["newsTrend", "newsShare", "newsCategories", "societyCategories"]) {
    await expect(page.locator(`[data-module="${name}"] [role="alert"]`)).toContainText("再読込");
  }
  await expect(page.locator(".newsUsageDashboard canvas")).toHaveCount(0);
  await expect(reportOption(page, "news")).toBeDisabled();
  failNews = false;
  await form.locator("[data-range-refresh]").click();
  await expect(reportOption(page, "news")).toBeEnabled();
});

test("a completed environment update preserves the usage popup and its pending draft", async ({ page }) => {
  await installApiMocks(page);
  let release;
  let pending = false;
  const gate = new Promise((resolve) => { release = resolve; });
  await page.route(/\/api\/analytics\/environment(?:\?.*)?$/, async (route) => {
    if (new URL(route.request().url()).searchParams.get("preset") !== "last_14d") return route.fallback();
    pending = true;
    await gate;
    return route.fallback();
  });
  await page.goto(`/dashboard?${initialQuery}`);
  await expect(page.locator("#deviceChart")).toBeVisible();
  await expect(page.locator("#usageChart")).toHaveCount(1);
  await applyPreset(page.locator("#environment-period"), "last_14d");
  await expect.poll(() => pending).toBe(true);
  const usage = page.locator("#usage-period");
  await draftPeriod(usage, "2026-08-10", "2026-08-12");
  const draftPopup = await usage.locator("[data-range-popup]").elementHandle();
  release();
  await expect(page).toHaveURL(/env_preset=last_14d/);
  await expect(page.locator('[data-module="environment"]')).toHaveAttribute("aria-busy", "false");
  expect(await draftPopup.evaluate((node) => node.isConnected && document.querySelector("#usage-period [data-range-popup]") === node)).toBe(true);
  await expect(usage.locator("[data-range-popup]")).toBeVisible();
  await expect(usage.locator('[name="start"]')).toHaveValue("2026-08-10");
  await expect(usage.locator('[name="end"]')).toHaveValue("2026-08-12");
  await usage.locator("[data-range-apply]").click();
  await expect(page).toHaveURL(/trend_start=2026-08-10&trend_end=2026-08-12/);
});

test("a delayed main refresh preserves an open environment popup and its pending draft", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests });
  let release;
  let delayRefresh = false;
  let pending = false;
  const gate = new Promise((resolve) => { release = resolve; });
  await page.route(/\/api\/analytics\/overview(?:\?.*)?$/, async (route) => {
    if (!delayRefresh) return route.fallback();
    pending = true;
    await gate;
    return route.fallback();
  });
  await page.goto(`/dashboard?${initialQuery}`);
  await expect(page.locator("#deviceChart")).toBeVisible();
  await expect(page.locator("#pageRoot")).toHaveAttribute("aria-busy", "false");
  delayRefresh = true;
  await page.locator("#mainPeriod [data-range-refresh]").click();
  await expect.poll(() => pending).toBe(true);
  const environment = page.locator("#environment-period");
  await draftPeriod(environment, "2026-08-01", "2026-08-05");
  const popup = await environment.locator("[data-range-popup]").elementHandle();
  release();
  await expect(page.locator("#pageRoot")).toHaveAttribute("aria-busy", "false");
  expect(await popup.evaluate((node) => node.isConnected && document.querySelector("#environment-period [data-range-popup]") === node)).toBe(true);
  await expect(environment.locator("[data-range-popup]")).toBeVisible();
  await expect(environment.locator("[data-range-trigger]")).toHaveAttribute("aria-expanded", "true");
  await expect(environment.locator('[name="start"]')).toHaveValue("2026-08-01");
  await expect(environment.locator('[name="end"]')).toHaveValue("2026-08-05");
  const beforeApply = requests.length;
  await environment.locator("[data-range-apply]").click();
  await expect(page).toHaveURL(/env_start=2026-08-01&env_end=2026-08-05/);
  const updated = requests.slice(beforeApply).filter((row) => row.path === "/api/analytics/environment");
  expect(updated).toHaveLength(1);
  expect(new URLSearchParams(updated[0].search).get("start")).toBe("2026-08-01T00:00:00+09:00");
  expect(new URLSearchParams(updated[0].search).get("end")).toBe("2026-08-06T00:00:00+09:00");
});

test("an initial main response cannot overwrite a newer independently applied environment result", async ({ page }) => {
  await installApiMocks(page);
  let releaseMain;
  let mainPending = false;
  let initialEnvironmentCompleted = false;
  const gate = new Promise((resolve) => { releaseMain = resolve; });
  await page.route(/\/api\/analytics\/overview(?:\?.*)?$/, async (route) => {
    mainPending = true;
    await gate;
    return route.fallback();
  });
  await page.route(/\/api\/analytics\/environment(?:\?.*)?$/, async (route) => {
    const latest = new URL(route.request().url()).searchParams.get("preset") === "last_14d";
    const raw = JSON.parse(JSON.stringify(overview));
    raw.deviceDistribution = [{ key: "desktop", label: "PC", count: latest ? 140 : 70, rate: 1 }];
    await route.fulfill({ json: raw });
    if (!latest) initialEnvironmentCompleted = true;
  });
  await page.goto(`/dashboard?${initialQuery}`);
  await expect.poll(() => mainPending && initialEnvironmentCompleted).toBe(true);
  await applyPreset(page.locator("#environment-period"), "last_14d");
  await expect(page).toHaveURL(/env_preset=last_14d/);
  const count = () => page.locator("#deviceChart").evaluate((node) => window.Chart.getChart(node).data.datasets[0].data[0]);
  await expect.poll(count).toBe(140);
  releaseMain();
  await expect(page.locator("#pageRoot")).toHaveAttribute("aria-busy", "false");
  await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
  await expect.poll(count).toBe(140);
  await expect(page.locator("#environment-period [data-applied-range]")).toHaveText("2026/08/24 — 2026/09/06");
});

test("a delayed main period apply preserves a newer module date in the URL and after reload", async ({ page }) => {
  await installApiMocks(page);
  let releaseMain;
  let mainPending = false;
  const gate = new Promise((resolve) => { releaseMain = resolve; });
  await page.route(/\/api\/analytics\/overview(?:\?.*)?$/, async (route) => {
    if (new URL(route.request().url()).searchParams.get("preset") !== "today") return route.fallback();
    mainPending = true;
    await gate;
    return route.fallback();
  });
  await page.goto(`/dashboard?${initialQuery}`);
  await expect(page.locator("#deviceChart")).toBeVisible();
  await expect(page.locator("#pageRoot")).toHaveAttribute("aria-busy", "false");
  await applyPreset(page.locator("#mainPeriod"), "today");
  await expect.poll(() => mainPending).toBe(true);
  await applyPreset(page.locator("#environment-period"), "last_14d");
  await expect(page).toHaveURL(/env_preset=last_14d/);
  await expect(page.locator("#environment-period [data-applied-range]")).toHaveText("2026/08/24 — 2026/09/06");
  releaseMain();
  await expect(page.locator("#pageRoot")).toHaveAttribute("aria-busy", "false");
  await expect(page).toHaveURL(/preset=today/);
  await expect(page).toHaveURL(/env_preset=last_14d/);
  expect(new URL(page.url()).searchParams.has("env_start")).toBe(false);
  await expect(page.locator("#environment-period [data-applied-range]")).toHaveText("2026/08/24 — 2026/09/06");
  await page.reload();
  await expect(page.locator("#deviceChart")).toBeVisible();
  await expect(page.locator("#mainPeriod [data-applied-range]")).toHaveText("2026/09/06");
  await expect(page.locator("#environment-period [data-applied-range]")).toHaveText("2026/08/24 — 2026/09/06");
});

for (const width of [1440, 390]) {
  test(`period popovers remain fully inside the viewport at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 844 });
    await installApiMocks(page);
    await page.goto(`/dashboard?${initialQuery}`);
    await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
    for (const id of ["mainPeriod", "environment-period", "usage-period"]) {
      const form = page.locator(`#${id}`);
      const popup = await openPeriod(form);
      const box = await popup.boundingBox();
      expect(box.x).toBeGreaterThanOrEqual(0);
      expect(box.y).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width).toBeLessThanOrEqual(width);
      expect(box.y + box.height).toBeLessThanOrEqual(844);
      await expect(form.locator("[data-range-apply]")).toBeVisible();
      await expect(form.locator("[data-range-cancel]")).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
      if (process.env.MONITOR_E2E_CAPTURE_ARTIFACTS === "1") {
        await page.screenshot({ path: testInfo.outputPath(`${id}-${width}.png`) });
      }
      await page.keyboard.press("Escape");
      await expect(popup).toBeHidden();
    }
  });
}

test.describe("relative dates across Tokyo midnight", () => {
  test.use({ timezoneId: "America/Los_Angeles" });

  test("a saved 今日 URL rolls its dashboard, News and independent periods; fixed dates survive", async ({ page }) => {
    const requests = [];
    await page.clock.install({ time: new Date("2026-09-06T14:58:00Z") });
    await installApiMocks(page, { requests });
    const link = "/dashboard?preset=today&start=2026-08-23&end=2026-08-23&env_preset=custom&env_start=2026-08-01&env_end=2026-08-03&trend_start=2026-08-17&trend_end=2026-08-23";
    await page.goto(link);
    const label = (id) => page.locator(`#${id} [data-applied-range]`);
    await expect(label("mainPeriod")).toHaveText("2026/09/06");
    await expect(label("usage-period")).toHaveText("2026/08/31 — 2026/09/06");
    await expect(label("environment-period")).toHaveText("2026/08/01 — 2026/08/03");
    await expect(reportOption(page, "overview_users")).toBeEnabled();
    let url = new URL(page.url());
    expect(url.searchParams.has("start")).toBe(false);
    expect(url.searchParams.get("trend_preset")).toBe("last_7d");
    expect(url.searchParams.has("trend_start")).toBe(false);
    const first = requests.length;
    await page.clock.fastForward(125000);
    await expect(label("mainPeriod")).toHaveText("2026/09/07");
    await expect(label("usage-period")).toHaveText("2026/09/01 — 2026/09/07");
    await expect(label("environment-period")).toHaveText("2026/08/01 — 2026/08/03");
    await expect(reportOption(page, "overview_users")).toBeEnabled();
    const query = (path) => new URLSearchParams(requests.slice(first).find((row) => row.path === path)?.search || "");
    for (const path of ["/api/analytics/overview", "/api/news-usage/overview"]) {
      expect(query(path).get("start")).toBe("2026-09-07T00:00:00+09:00");
      expect(query(path).get("end")).toBe("2026-09-08T00:00:00+09:00");
    }
    expect(query("/api/analytics/trend").get("start")).toBe("2026-09-01T00:00:00+09:00");
    expect(query("/api/analytics/environment").get("start")).toBe("2026-08-01T00:00:00+09:00");
    await page.goto(link);
    await expect(label("mainPeriod")).toHaveText("2026/09/07");
  });

  test("a failed first load of the new day cannot retain yesterday's figures or CSV receipt", async ({ page }) => {
    let offline = false;
    await page.clock.install({ time: new Date("2026-09-06T14:58:00Z") });
    await installApiMocks(page);
    await page.route(/\/api\/analytics\/overview(?:\?.*)?$/, (route) => offline
      ? route.fulfill({ status: 503, json: { detail: "unavailable" } }) : route.fallback());
    await page.goto("/dashboard?preset=today");
    await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
    await expect(reportOption(page, "overview_users")).toBeEnabled();
    offline = true;
    await page.clock.fastForward(125000);
    await expect(page.locator("#mainPeriod [data-applied-range]")).toHaveText("2026/09/07");
    await expect(page.locator("#pageRoot")).toHaveAttribute("aria-busy", "false");
    await expect(page.locator("#kpis .kpiCard")).toHaveCount(0);
    await expect(reportOption(page, "overview_users")).toBeDisabled();
    await expect(page.locator("#exportDownload")).toBeHidden();
  });

  test("a personal 今日 link ignores legacy dates on reopening and refreshes the personal News after resume", async ({ page }) => {
    const requests = [];
    await page.clock.setFixedTime(new Date("2026-09-06T14:58:00Z"));
    await installApiMocks(page, { requests });
    const link = "/dashboard?page=user&roster=roster_1&preset=today&start=2026-08-23&end=2026-08-23";
    await page.goto(link);
    await expect(page.locator('[data-news-kpi="tabViews"]')).toBeVisible();
    await expect(page.locator("#mainPeriod [data-applied-range]")).toHaveText("2026/09/06");
    const first = requests.length;
    await page.clock.setFixedTime(new Date("2026-09-06T15:01:00Z"));
    await page.evaluate(() => window.dispatchEvent(new Event("pageshow")));
    await expect(page.locator("#mainPeriod [data-applied-range]")).toHaveText("2026/09/07");
    await expect(page.locator('[data-news-kpi="tabViews"]')).toBeVisible();
    for (const path of ["/api/analytics/users/roster_1", "/api/news-usage/users/roster_1"]) {
      const params = new URLSearchParams(requests.slice(first).find((row) => row.path === path)?.search || "");
      expect(params.get("start")).toBe("2026-09-07T00:00:00+09:00");
      expect(params.get("end")).toBe("2026-09-08T00:00:00+09:00");
    }
    await page.goto(link);
    await expect(page.locator("#mainPeriod [data-applied-range]")).toHaveText("2026/09/07");
  });
});
