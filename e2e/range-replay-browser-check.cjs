const { chooseReport, reportOption } = require("./export-menu.cjs");
// Exercise the user management UI, its real API, and the isolated local worker.
const { chromium, expect } = require("playwright/test");
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const { execFileSync } = require("node:child_process");
const { randomUUID } = require("node:crypto");

async function verify() {
  const dir = path.resolve(process.argv[2]);
  const baseURL = "http://127.0.0.1:" + process.env.MONITOR_LOCAL_PORT;
  const browser = await chromium.launch();
  const context = await browser.newContext({ baseURL, acceptDownloads: true });
  await context.addCookies([{ url: baseURL, name: "demo_monitor_session", value: "local-admin", httpOnly: true }]);
  const page = await context.newPage();
  page.setDefaultNavigationTimeout(90000);
  const errors = [], journal = [];
  page.on("pageerror", err => errors.push(err.message));
  page.on("response", res => { if (res.status() >= 400) errors.push([res.status(), res.url()]); });
  let endpoint;
  async function result(response) {
    assert(response.ok(), response.status() + " " + await response.text());
    return response.json();
  }
  async function runRange(source, available, startDate = "2026-11-15") {
    const intent = {source, startDate, endDate: "2026-11-18", requestId: randomUUID()};
    const response = await context.request.post(endpoint, {data: intent});
    const accepted = await result(response);
    assert.equal(accepted.requestId, intent.requestId);
    const pages = [];
    for (let n = 0; n < 30; n++) {
      const work = await result(await context.request.post("/_fixture/worker/" + source + "?available=" + available));
      pages.push(work.snapshot);
      const listing = await result(await context.request.get(endpoint));
      const request = listing.requests.find(item => item.requestId === accepted.requestId);
      assert(request);
      if (!["pending", "queued", "running"].includes(request.state)) {
        assert.equal(request.state, available ? "completed" : "partial", JSON.stringify({request, work}));
        const repeat = await result(await context.request.post(endpoint, { data: intent }));
        assert.equal(repeat.requestId, accepted.requestId);
        assert.equal((await result(await context.request.get(endpoint))).requests.length, listing.requests.length);
        journal.push({ source, available, startDate, request, pages, worker: work.worker, snapshot: work.snapshot });
        console.log(source, available, request.state, JSON.stringify(work.snapshot));
        return;
      }
    }
    throw new Error("Range worker did not finish " + source);
  }
  async function download(kind, name) {
    const control = reportOption(page, kind);
    await expect(control).toBeEnabled({ timeout: 15000 });
    const [file] = await Promise.all([page.waitForEvent("download"), chooseReport(page, kind)]);
    assert.equal(await file.failure(), null);
    const target = path.join(dir, name);
    await file.saveAs(target);
    return JSON.parse(execFileSync("python3", ["-B", "-c",
      "import csv,json,sys\nwith open(sys.argv[1],encoding='utf-8-sig',newline='') as f: print(json.dumps(list(csv.DictReader(f))))", target]));
  }
  try {
    await page.goto("/dashboard?page=management");
    const edit = page.locator('[data-edit-user]:visible').first();
    endpoint = "/api/admin/users/" + await edit.getAttribute("data-edit-user") + "/history-replays";
    await edit.click();
    await expect(page.locator("#userForm")).toBeVisible();
    await expect(page.locator("#userForm")).not.toContainText("期間を指定して履歴を再集計");
    await expect(page.locator("#submitReplay")).toHaveCount(0);
    for (const available of [false, true, true]) {
      await runRange("chat", available);
      await runRange("news", available);
    }
    await runRange("chat", true, "2026-11-18");
    assert.equal((await result(await context.request.get(endpoint))).requests.length, 7);
    await page.screenshot({ path: path.join(dir, "range-management.png") });
    const first = journal[0].snapshot;
    assert(journal[0].pages.some(p => !p.rawTurnBeforeReceipt && p.facts.some(
      row => row[0] === "r1" && row[1] === "lcs" && row[2] === "t1")));
    assert.deepEqual(first.facts.find(row => row[0] === "r1"), ["r1", "lcs", "t1"]);
    assert.equal(journal[2].request.progress.canonicalCount, 8);
    assert.equal(journal[2].request.progress.fallbackCount, 0);
    assert.equal(journal[3].request.progress.canonicalCount, 2);
    assert.equal(journal[4].request.progress.canonicalCount, 8);
    assert.equal(journal[5].request.progress.canonicalCount, 2);
    assert.equal(journal[6].request.progress.canonicalCount, 6);
    const full = journal[3].snapshot;
    assert.deepEqual(journal[5].snapshot.facts, full.facts);
    assert.equal(journal[5].snapshot.newsCount, 2);
    assert.deepEqual(journal[6].snapshot.facts, full.facts);
    assert.deepEqual(full.facts, [["r0","unattributed","outside"],["r1","lcs","t1"],["r2","lcs","t1"],["r3","lcs","t2"]]);
    const endpoints = ["/api/analytics/overview", "/api/analytics/users/roster_11111111111111111111", "/api/analytics/overview/users",
      "/api/news-usage/overview", "/api/news-usage/users/roster_11111111111111111111"];
    const period = "?preset=all";
    const [overview, detail, people, newsOverview, newsDetail] = await Promise.all(endpoints.map(async u =>
      result(await context.request.get(u + period))));
    assert.equal(people.users.length, 1);
    for (const m of [overview.kpis, detail.summary, people.users[0]]) {
      assert.equal(m.questions ?? m.userMessageCountInPeriod, 2, JSON.stringify(m));
      assert.equal(m.answerAttempts, 4);
      assert.equal(m.unlinkedAttempts, 1);
      assert.equal(m.completeDelivery.measuredCount, 3);
      assert.equal(m.completeDelivery.totalCount, 4);
      assert(Math.abs(m.completeDelivery.value - 2/3) < 0.001);
      assert.equal(m.p95Latency.valueMs, 3000);
      assert.equal(m.p95Latency.measuredCount, 3);
    }
    for (const n of [newsOverview, newsDetail]) assert.equal(n.totals.contentClicks, 2);
    for (const kind of ["summary", "user"]) {
      await page.goto("/dashboard" + period + (kind === "user" ? "&page=user&roster=roster_11111111111111111111" : ""));
      if (kind === "summary") {
        await expect(page.locator("#kpis .kpiCard")).toHaveCount(6);
        await expect(page.locator('[data-module="kpis"] [data-question-attempts]')).toHaveCount(0);
      } else {
        await expect(page.locator("[data-question-attempts]").first()).toHaveText(/初回質問 2件.*回答試行 4件.*対応未確認 1件/);
      }
      const rows = await download(kind === "summary" ? "overview_users" : "user_detail", "range-" + kind + ".csv");
      if (kind === "summary") {
        assert.equal(rows.length, 1);
        for (const [k,v] of Object.entries({"期間内質問数":"2","回答試行数":"4","質問との対応未確認":"1",
          "回答成功率":"66.7%","計測済み件数":"3","対象件数":"4","P95応答時間（ミリ秒）":"3000"}))
          assert.equal(rows[0][k],v,k);
        const news = await download("news", "range-news.csv");
        assert.equal(news.find(r => r.record_type === "user" && !r.key && !r.label && Number(r.actions)).actions, "2");
      } else {
        const values = Object.fromEntries(rows.map(row => [row["項目"], row["値"]]));
        for (const [k,v] of Object.entries({"質問数":"2","回答試行数":"4","質問との対応未確認":"1",
          "回答成功率":"66.7%","P95応答時間":"3000"})) assert.equal(values[k],v,k);
      }
      await page.screenshot({path:path.join(dir,"range-" + kind + ".png")});
    }
    assert.deepEqual(errors, []);
    await fs.writeFile(path.join(dir, "range-browser.json"), JSON.stringify({ browser:browser.version(), journal,
      overview:overview.kpis,detail:detail.summary,newsClicks:newsDetail.totals.contentClicks }, null, 2));
  } finally { await browser.close(); }
}
verify().catch(error => { console.error(error); process.exitCode = 1; });
