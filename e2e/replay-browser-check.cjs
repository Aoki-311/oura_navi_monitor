const { chooseReport, reportOption } = require("./export-menu.cjs");
// Real loopback UI/API against local_browser_server with MONITOR_LOCAL_REPLAY=1.
const { chromium, expect } = require("playwright/test");
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const { execFileSync } = require("node:child_process");

async function verify() {
  const dir = path.resolve(process.argv[2]);
  const baseURL = "http://127.0.0.1:" + (process.env.MONITOR_LOCAL_PORT || "18539");
  const browser = await chromium.launch();
  const context = await browser.newContext({ baseURL, acceptDownloads: true });
  await context.addCookies([{ url: baseURL, name: "demo_monitor_session", value: "local-admin", httpOnly: true }]);
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  page.on("response", r => { if (r.status() >= 400) errors.push([r.status(), r.url()]); });
  const period = "?preset=last_7d";
  const fetchJson = async endpoint => {
    const res = await context.request.get(endpoint + period);
    assert.equal(res.status(), 200, endpoint);
    return res.json();
  };
  const downloadRows = async (kind, filename) => {
    const control = reportOption(page, kind);
    await expect(control).toBeEnabled({ timeout: 20000 });
    const [download] = await Promise.all([page.waitForEvent("download"), chooseReport(page, kind)]);
    assert.equal(await download.failure(), null);
    const target = path.join(dir, filename);
    await download.saveAs(target);
    assert((await fs.stat(target)).size > 100);
    return JSON.parse(execFileSync("python3", ["-B", "-c",
      "import csv,json,sys\nwith open(sys.argv[1],encoding='utf-8-sig',newline='') as f: print(json.dumps(list(csv.DictReader(f))))", target]));
  };
  try {
    const data = await Promise.all([
      "/api/analytics/overview", "/api/analytics/users/roster_11111111111111111111", "/api/analytics/overview/users",
      "/api/news-usage/overview", "/api/news-usage/users/roster_11111111111111111111",
    ].map(fetchJson));
    const [overview, detail, people, newsOverview, newsDetail] = data;
    assert.equal(people.users.length, 1);
    const row = people.users[0];
    assert.match(row.rosterId, /^[0-9a-f]{5}$/);
    assert.equal(detail.profile.rosterId, row.rosterId);
    for (const metric of [overview.kpis, detail.summary, row]) {
      assert.equal(metric.questions ?? metric.userMessageCountInPeriod, 8);
      assert.equal(metric.answerAttempts, 11);
      assert.equal(metric.unlinkedAttempts, 1);
      assert.equal(metric.completeDelivery.value, 0.9);
      assert.equal(metric.completeDelivery.measuredCount, 10);
      assert.equal(metric.completeDelivery.totalCount, 11);
      assert.equal(metric.p95Latency.valueMs, 10000);
      assert.equal(metric.p95Latency.measuredCount, 10);
    }
    const counts = rows => Object.fromEntries(rows.map(r => [r.key, r.count]));
    for (const modes of [overview.modeDistribution, detail.modes, row.modes]) {
      assert.deepEqual(counts(modes), { internal: 6, websearch: 1, standard: 1 });
    }
    for (const modes of [overview.attemptModes, detail.attemptModes, row.attemptModes]) {
      assert.deepEqual(counts(modes), { internal: 6, websearch: 3, standard: 1 });
    }
    assert.equal(overview.attemptModeMeasurement.totalCount - overview.attemptModeMeasurement.measuredCount, 1);
    assert.equal(newsOverview.totals.contentClicks, 2);
    assert.equal(newsDetail.totals.contentClicks, 2);
    for (const kind of ["summary", "user"]) {
      await page.goto("/dashboard" + period + (kind === "user" ? "&page=user&roster=roster_11111111111111111111" : ""));
      if (kind === "summary") {
        await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
        await expect(page.locator('[data-module="kpis"] [data-question-attempts]')).toHaveCount(0);
      } else {
        await expect(page.locator("[data-question-attempts]").first()).toHaveText(
          /初回質問 8件.*回答試行 11件.*対応未確認 1件/, { timeout: 25000 });
      }
      await expect(page.locator("body")).toContainText(/90(?:\.0)?%/);
      const rows = await downloadRows(kind === "summary" ? "overview_users" : "user_detail", kind + "-replayed.csv");
      if (kind === "summary") {
        assert.equal(rows.length, 1);
        const s = rows[0];
        const expected = { "期間内質問数": "8", "回答試行数": "11", "質問との対応未確認": "1",
          "回答成功率": "90.0%", "計測済み件数": "10", "対象件数": "11", "P95応答時間（ミリ秒）": "10000", "応答時間の計測件数": "10",
          "初回質問・社内モード": "6", "初回質問・社外モード": "1", "初回質問・旧・標準": "1", "初回質問・モード判定不可": "0",
          "回答試行・社内モード": "6", "回答試行・社外モード": "3", "回答試行・旧・標準": "1", "回答試行・モード判定不可": "1" };
        for (const [key, value] of Object.entries(expected)) assert.equal(s[key], value, key);
        const news = await downloadRows("news", "news-replayed.csv");
        assert.equal(news.find(r => r.record_type === "user" && !r.key && !r.label && Number(r.actions)).actions, "2");
      } else {
        const values = Object.fromEntries(rows.map(r => [r["項目"], r["値"]]));
        for (const [k, v] of Object.entries({ "質問数": "8", "回答試行数": "11", "質問との対応未確認": "1",
          "回答成功率": "90.0%", "P95応答時間": "10000" })) assert.equal(values[k], v, k);
      }
      await page.screenshot({ path: path.join(dir, kind + "-replayed.png") });
    }
    await page.goto("/dashboard?page=management");
    await page.locator("#personDataDiagnostics summary").click();
    await page.locator("#loadPersonDataStatus").click();
    const person = page.locator("#personDataResult tbody tr").filter({ hasText: "current@example.invalid" });
    for (const text of ["本人連携済み", "MISW: 記録元・公開待ち", "NEWS: 公開済み", "原ログ"]) {
      await expect(person).toContainText(text);
    }
    await page.screenshot({ path: path.join(dir, "management-replay.png") });
    assert.deepEqual(errors, []);
    const ledger = { browser: browser.version(), rosterId: row.rosterId, asOf: detail.freshness.dataThrough,
      overview: overview.kpis, detail: detail.summary, firstModes: counts(detail.modes), attemptModes: counts(detail.attemptModes),
      newsClicks: newsDetail.totals.contentClicks, downloads: ["summary-replayed.csv", "user-replayed.csv", "news-replayed.csv"] };
    await fs.writeFile(path.join(dir, "browser-reconciliation.json"), JSON.stringify(ledger, null, 2));
    console.log("Verified two pages, three CSV files and the same employee's chat and News counts.");
  } finally { await browser.close(); }
}
verify().catch(err => { console.error(err); process.exitCode = 1; });
