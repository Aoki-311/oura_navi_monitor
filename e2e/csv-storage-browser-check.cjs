const { chooseReport, reportOption } = require("./export-menu.cjs");
// Run with e2e.local_browser_server, MONITOR_LOCAL_BULK_CSV=1 and a fresh Firestore emulator.
const { chromium, expect } = require("playwright/test");
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const { createHash } = require("node:crypto");
const { spawnSync } = require("node:child_process");

async function main() {
  const [dir, project, mode = "all"] = process.argv.slice(2);
  assert(["all", "large", "periods", "lifetime"].includes(mode));
  const roster = mode === "periods" ? "roster_11111111111111111111" : "roster_00000000000000000001";
  assert(/^demo-monitor-fixture-[0-9]+$/.test(project));
  const emulator = process.env.FIRESTORE_EMULATOR_HOST;
  assert(/^127\.0\.0\.1:\d+$/.test(emulator));
  const base = "http://127.0.0.1:" + process.env.MONITOR_LOCAL_PORT;
  const browser = await chromium.launch({ executablePath: process.env.MONITOR_CHROME_PATH || undefined });
  const context = await browser.newContext({ baseURL: base, acceptDownloads: true });
  context.setDefaultNavigationTimeout(240000);
  const other = await browser.newContext({ baseURL: base, extraHTTPHeaders: { "x-monitor-admin-email": "second@example.invalid" } });
  const guest = await browser.newContext({ baseURL: base });
  const py = process.env.MONITOR_FIXTURE_PYTHON || "python3";
  const page = await context.newPage();
  const receipts = [];
  try {
    await fs.mkdir(dir, { recursive: true });
    page.on("pageerror", error => console.error("Page error:", error.message));
    await context.addCookies([{ name: "demo_monitor_session", value: "local-admin", url: base, httpOnly: true }]);
    async function save(label, query, expectedRows) {
      const url = "/dashboard?" + new URLSearchParams(query);
      if (page.url() === "about:blank") {
        await page.goto(url, { waitUntil: "domcontentloaded" });
      } else {
        // The real router restores bookmarked filters and reloads the new snapshot.
        await page.evaluate(next => {
          history.pushState(null, "", next);
          window.dispatchEvent(new PopStateEvent("popstate"));
        }, url);
      }
      const report = query.page === "user" ? "user_detail" : "overview_users";
      const button = reportOption(page, report);
      await expect(button).toBeEnabled({ timeout: 160000 });
      const [response, file] = await Promise.all([
        page.waitForResponse(r => r.request().method() === "POST" && r.url().endsWith("/api/export/jobs"), { timeout: 160000 }),
        page.waitForEvent("download", { timeout: 160000 }), chooseReport(page, report),
      ]);
      assert.equal(response.status(), 201);
      const job = await response.json();
      const raw = response.request().postDataJSON();
      assert.equal(raw.preset, query.preset);
      assert.equal(raw.rosterId || "", query.roster || "");
      assert.equal(raw.q || "", query.overview_q || "");
      const jstDay = (ms) => new Date(ms + 9 * 3600000).toISOString().slice(0, 10);
      assert(job.filename.includes(jstDay(Date.parse(raw.expectedWindowStart)) + "_" + jstDay(Date.parse(raw.expectedWindowEnd) - 1)));
      assert(job.filename.endsWith("_JST.csv"));
      const target = path.join(dir, label + ".csv");
      assert.equal(await file.failure(), null);
      assert.equal(job.filename, file.suggestedFilename());
      await file.saveAs(target);
      const bytes = await fs.readFile(target);
      assert.deepEqual([...bytes.slice(0, 3)], [239, 187, 191]);
      const probe = spawnSync(py, ["-B", "-c", [
        "import csv,json,sys",
        "with open(sys.argv[1], encoding='utf-8-sig', newline='') as f:",
        " r=csv.DictReader(f); rows=list(r)",
        " print(json.dumps({'rows':len(rows),'headers':len(r.fieldnames),'private':bool({'roster_id','社員名','メール','利用者番号','分析ラベル'} & set(r.fieldnames))}))",
      ].join("\n"), target], { encoding: "utf8" });
      assert.equal(probe.status, 0, probe.stderr);
      const result = JSON.parse(probe.stdout);
      assert.equal(result.rows, job.rowCount);
      if (expectedRows !== null) assert.equal(result.rows, expectedRows);
      assert.equal(result.private, false);
      assert(!bytes.toString("utf8").includes(roster));
      const metadataUrl = "http://" + emulator + "/v1/projects/" + project + "/databases/(default)/documents/monitor_export_jobs/" + job.jobId;
      const meta = await context.request.get(metadataUrl);
      assert.equal(meta.status(), 200);
      const doc = await meta.json();
      assert.equal(doc.fields.content, undefined);
      assert.equal(Number(doc.fields.file.mapValue.fields.size.integerValue), bytes.length);
      receipts.push({ label, filename: job.filename, rows: result.rows, bytes: bytes.length,
        firestoreMetadataBytes: JSON.stringify(doc).length, sha256: createHash("sha256").update(bytes).digest("hex") });
      console.log("Downloaded", label, job.rowCount, bytes.length);
      return { job, bytes, raw, url: metadataUrl };
    }
    const results = { chromium: browser.version(), mode, files: receipts };
    if (mode === "lifetime") {
      const clockFile = process.env.MONITOR_LOCAL_EXPORT_CLOCK;
      assert(clockFile, "Start the loopback fixture with a shared export clock file");
      const day = new Date(Date.now() + 9 * 3600000).toISOString().slice(0, 10);
      const midnight = Date.parse(day + "T00:00:00+09:00") + 86400000;
      async function clockAt(time) {
        await fs.writeFile(clockFile + ".next", new Date(time).toISOString());
        await fs.rename(clockFile + ".next", clockFile);
      }
      async function issue(data) {
        const response = await context.request.post("/api/export/jobs", { data });
        assert.equal(response.status(), 201, await response.text());
        return response.json();
      }
      await clockAt(midnight - 120000);
      const relative = await save("relative", { preset: "today" }, null);
      const fixed = await save("fixed", { preset: "custom", start: day, end: day }, null);
      assert.equal(Date.parse(relative.job.expiresAt), midnight);
      assert.equal(Date.parse(fixed.job.expiresAt), midnight + 58 * 60000);
      assert.equal((await issue(relative.raw)).jobId, relative.job.jobId);
      await clockAt(midnight);
      assert.equal((await context.request.get(relative.job.downloadUrl)).status(), 410);
      assert.equal((await context.request.get(fixed.job.downloadUrl)).status(), 200);
      const [first, retry] = await Promise.all([issue(relative.raw), issue(relative.raw)]);
      assert.equal(first.jobId, retry.jobId);
      assert.notEqual(first.downloadUrl, relative.job.downloadUrl);
      const oldStatus = (await context.request.get(relative.job.downloadUrl)).status();
      assert([404, 410].includes(oldStatus));
      const transfer = page.waitForEvent("download");
      await page.evaluate(url => {
        const a = document.createElement("a"); a.href = url; a.download = "";
        document.body.append(a); a.click(); a.remove();
      }, first.downloadUrl);
      const renewed = await transfer;
      assert.equal(await renewed.failure(), null);
      const renewedPath = path.join(dir, "renewed.csv");
      await renewed.saveAs(renewedPath);
      assert((await fs.readFile(renewedPath)).equals(relative.bytes));
      await clockAt(Date.parse(fixed.job.expiresAt));
      assert.equal((await context.request.get(fixed.job.downloadUrl)).status(), 410);
      results.lifetime = { relativeExpiry: relative.job.expiresAt, fixedExpiry: fixed.job.expiresAt,
        oldStatusAfterRenewal: oldStatus, concurrentSameKeySameReceipt: true, renewedBytes: relative.bytes.length };
    }
    if (mode === "all" || mode === "large") {
      const large = await save("large", { preset: "all" }, 4402);
      assert(large.bytes.length > 1048576);
      const repeated = await context.request.get(large.job.downloadUrl);
      assert((await repeated.body()).equals(large.bytes));
      assert.equal((await other.request.get(large.job.downloadUrl)).status(), 404);
      assert.equal((await guest.request.get(large.job.downloadUrl)).status(), 401);
      const empty = await save("empty", { preset: "all", overview_q: "roster_ffffffffffffffffffff" }, 0);
      assert(empty.job.filename.includes("_0rows_asof-"));
      await expect(page.locator("#exportFeedback")).toBeVisible();
      await expect(page.locator("#exportStatus")).toContainText("対象のデータがないため、ファイルには見出しだけが入っています。");
      const expired = await context.request.patch(empty.url + "?updateMask.fieldPaths=expires_at",
        { data: { fields: { expires_at: { timestampValue: "2020-01-01T00:00:00Z" } } } });
      assert.equal(expired.status(), 200);
      assert.equal((await context.request.get(empty.job.downloadUrl)).status(), 410);
      results.access = { anonymous: 401, otherAdmin: 404, expired: 410, repeatMatches: true };
    }
    if (mode === "all" || mode === "periods") {
      const day = n => new Date(Date.now() - n * 86400000 + 9 * 3600000).toISOString().slice(0,10);
      const presets = ["today", "last_7d", "last_14d", "last_30d", "last_60d", "all", "custom"];
      for (const preset of presets) {
        const extra = preset === "custom" ? { start: day(4), end: day(2) } : {};
        await save("user-" + preset, { page: "user", roster, preset, ...extra }, null);
        await save("summary-" + preset, { overview_q: roster, preset, ...extra }, 1);
      }
      const [news] = await Promise.all([page.waitForEvent("download"), chooseReport(page, "news")]);
      assert.equal(await news.failure(), null);
      await news.saveAs(path.join(dir, "news.csv"));
      const newsBytes = await fs.readFile(path.join(dir, "news.csv"));
      assert(newsBytes.length > 100 && news.suggestedFilename().startsWith("news-usage-"));
      results.news = { name: news.suggestedFilename(), bytes: newsBytes.length };
    }
    await fs.writeFile(path.join(dir, "acceptance.json"), JSON.stringify(results, null, 2));
    console.log("Verified production HTTP/download paths, jobs persisted in Firestore emulator and files over local GCS media protocol.", receipts.length);
  } catch (err) {
    console.error(err.message, page.url(), (await page.locator("body").innerText()).slice(-1400), receipts);
    throw err;
  } finally { await browser.close(); }
}
main().catch(e => { console.error(e); process.exitCode = 1; });
