const { chooseReport, reportOption } = require("./export-menu.cjs");
// Start e2e.local_browser_server on two loopback ports with fresh/stale presentation fixtures.
const { chromium, expect } = require("playwright/test");
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const { execFileSync } = require("node:child_process");

const out = path.resolve(process.argv[2]);
const day = (offset) => new Date(Date.now() + (9 + 24 * offset) * 3600_000).toISOString().slice(0, 10);
const ledger = { days: {}, modes: [], downloads: [] };
const colors = ["#2db77c", "#4f7cff"];
const names = ["社内モード", "社外モード"];

async function download(page, kind, file) {
  const button = reportOption(page, kind);
  await expect(button).toBeEnabled({ timeout: 20000 });
  const [receipt] = await Promise.all([page.waitForEvent("download"), chooseReport(page, kind)]);
  assert.equal(await receipt.failure(), null);
  const local = path.join(out, file);
  await receipt.saveAs(local);
  ledger.downloads.push({ file, suggested: receipt.suggestedFilename(), bytes: (await fs.stat(local)).size });
  return JSON.parse(execFileSync("python3", ["-B", "-c",
    "import csv,json,sys\nwith open(sys.argv[1],newline='',encoding='utf-8-sig') as f: print(json.dumps(list(csv.DictReader(f))))", local]));
}

async function readModes(page, selector, expected) {
  const canvas = page.locator(selector);
  await expect(canvas).toBeVisible();
  await canvas.scrollIntoViewIfNeeded();
  const chart = await canvas.evaluate(element => {
    const c = window.Chart.getChart(element);
    const center = c.getDatasetMeta(0).data[1].getCenterPoint();
    const box = element.getBoundingClientRect();
    return { labels: c.data.labels, values: c.data.datasets[0].data,
      colors: c.legend.legendItems.map(entry => entry.fillStyle), x: box.x + center.x, y: box.y + center.y };
  });
  assert.deepEqual(chart.labels, names);
  assert.deepEqual(chart.colors, colors);
  assert.deepEqual(chart.values, expected);
  await page.mouse.move(chart.x, chart.y);
  await expect.poll(() => canvas.evaluate(el => window.Chart.getChart(el).tooltip.dataPoints?.[0]?.label)).toBe(names[1]);
  const table = canvas.locator("..").locator(".chartDataTable");
  for (const label of names) await expect(table).toContainText(label);
  ledger.modes.push({ chart: selector, labels: chart.labels, values: chart.values, colors: chart.colors, tooltip: names[1] });
}

async function daily(page, module, date, partial = true) {
  const panel = page.locator('[data-module="' + module + '"]');
  const canvas = panel.locator("canvas").first();
  await expect(canvas).toBeVisible();
  const labels = await canvas.evaluate(el => window.Chart.getChart(el).data.labels);
  const mark = partial ? date + "（途中集計）" : date;
  assert(labels.includes(mark), module + " " + JSON.stringify(labels));
  await expect(panel.locator(".chartDataTable").first()).toContainText(mark);
  if (partial) {
    await expect(panel.locator("[data-partial-days]").first()).toBeVisible();
    await expect(panel.locator("[data-partial-days]").first()).toContainText(date);
    await canvas.scrollIntoViewIfNeeded();
    const point = await canvas.evaluate((el, label) => {
      const c = window.Chart.getChart(el);
      const box = el.getBoundingClientRect();
      return { x: box.x + c.scales.x.getPixelForValue(c.data.labels.indexOf(label)),
        y: box.y + (c.chartArea.top + c.chartArea.bottom) / 2 };
    }, mark);
    await page.mouse.move(point.x, point.y);
    await expect.poll(() => canvas.evaluate(el => window.Chart.getChart(el).tooltip.title)).toContain(mark);
  } else {
    await expect(panel.locator("[data-partial-days]")).toHaveCount(0);
  }
  return labels;
}

async function verify(browser, state, port) {
  const baseURL = "http://127.0.0.1:" + port;
  const context = await browser.newContext({ baseURL, acceptDownloads: true, timezoneId: "America/Los_Angeles",
    reducedMotion: "reduce", viewport: { width: 1440, height: 950 } });
  try {
    await context.addCookies([{ url: baseURL, name: "demo_monitor_session", value: "local-admin", httpOnly: true }]);
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", err => errors.push(err.message));
    page.on("response", res => { if (res.status() >= 400) errors.push(res.status() + " " + res.url()); });
    const today = day(0), yesterday = day(-1);
    const stale = state === "stale";
    const label = stale ? "更新遅延" : "更新済み";
    const result = await context.request.get("/api/analytics/overview?preset=last_7d");
    assert.equal(result.status(), 200);
    const data = await result.json();
    assert.equal(data.freshness.state, state);
    const throughDay = new Date(Date.parse(data.freshness.dataThrough) + 9 * 3600_000).toISOString().slice(0, 10);
    await page.goto("/dashboard?preset=last_7d");
    const status = page.locator("[data-publication-freshness]");
    await expect(status).toHaveAttribute("data-state", state);
    if (stale) {
      await expect(status).toBeVisible();
      await expect(status).toContainText("更新が遅れています");
      await status.screenshot({ path: path.join(out, "stale-overview.png") });
    } else {
      await expect(status).toBeHidden();
    }
    ledger.days[state] = { today, dataThrough: data.freshness.dataThrough, throughDay,
      usage: await daily(page, "usage", throughDay), news: await daily(page, "newsTrend", throughDay) };
    if (!stale) await page.locator('[data-module="usage"]').screenshot({path: path.join(out, "daily-partial.png")});
    const csv = await download(page, "overview_users", state + "-overview.csv");
    assert(csv.every(row => !("roster_id" in row)));
    const person = csv.find(row => Number(row["期間内質問数"]) > 0);
    assert.equal(person["更新状態"], label);
    assert(person["途中集計日"].includes(throughDay));
    for (const [mode, n] of Object.entries({ "社内モード": 5, "社外モード": 7, "旧・標準": 1, "モード判定不可": 1 })) {
      assert.equal(person["初回質問・" + mode], String(n));
    }
    const news = await download(page, "news", state + "-news.csv");
    assert(news.length && news.every(row => row.freshness === state && row.partial_dates.includes(throughDay)));
    await page.goto("/dashboard?page=user&roster=roster_11111111111111111111&preset=last_7d");
    await daily(page, "trend", throughDay);
    const personal = await download(page, "user_detail", state + "-personal.csv");
    assert.equal(personal.find(row => row["項目"] === "更新状態")["値"], label);
    assert(personal.some(row => row["項目"] === throughDay + "・質問数" && row["補足"] === "途中集計"));
    await readModes(page, "#personalModes", [5, 7]);

    if (!stale) {
      // Reopen a saved pre-upgrade 今日 URL containing yesterday's resolved dates.
      await page.goto("/dashboard?preset=today&start=" + yesterday + "&end=" + yesterday);
      await expect(page.locator("#mainPeriod [data-applied-range]")).toHaveText(today.replaceAll("-", "/"));
      await daily(page, "usage", today);
      const todayRows = await download(page, "overview_users", "reopened-today.csv");
      const since = Date.parse(today + "T00:00:00+09:00");
      assert(todayRows.length && todayRows.every(row => Date.parse(row["分析開始時刻"]) === since));
      await download(page, "news", "reopened-today-news.csv");
      assert(ledger.downloads.at(-1).suggested.includes(today + "-" + today));
      for (const [date, expected] of [[day(-2), [4, 1]], [yesterday, [1, 6]]]) {
        const url = "/dashboard?preset=custom&start=" + date + "&end=" + date;
        await page.goto(url);
        await expect(page.locator("#mainPeriod [data-applied-range]")).toHaveText(date.replaceAll("-", "/"));
        await daily(page, "usage", date, false);
        await readModes(page, "#modeChart", expected);
        await page.locator("#modeChart").locator("..").screenshot({ path: path.join(out, "modes-" + date + ".png") });
      }
    }
    assert.deepEqual(errors, []);
  } finally { await context.close(); }
}

(async () => {
  const browser = await chromium.launch();
  try {
    ledger.browser = browser.version();
    await verify(browser, "fresh", process.env.MONITOR_FRESH_PORT || 18639);
    await verify(browser, "stale", process.env.MONITOR_STALE_PORT || 18641);
    await fs.writeFile(path.join(out, "presentation-browser.json"), JSON.stringify(ledger, null, 2) + "\n");
    console.log("Verified publication warnings, JST dates, daily charts, rendered mode colors and actual CSV downloads.");
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
