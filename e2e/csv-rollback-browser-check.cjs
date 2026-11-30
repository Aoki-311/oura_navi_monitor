const { chooseReport } = require("./export-menu.cjs");
// Keep the same local origin when restarting the web process as the recovery image.
const { chromium } = require("playwright-core");
const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs/promises");
const path = require("node:path");

(async () => {
  const [mode, origin, dir, project, legacyManifest] = process.argv.slice(2);
  assert(["candidate", "recovery"].includes(mode));
  assert.equal(new URL(origin).hostname, "127.0.0.1");
  assert.match(project, /^demo-monitor-fixture-\d+$/);
  const emulator = process.env.FIRESTORE_EMULATOR_HOST;
  assert.match(emulator, /^127\.0\.0\.1:\d+$/);
  const documents = "http://" + emulator + "/v1/projects/" + project + "/databases/(default)/documents/monitor_export_jobs";
  await fs.mkdir(dir, { recursive: true });
  const browser = await chromium.launch({ executablePath: process.env.MONITOR_CHROME_PATH });
  try {
    const context = await browser.newContext({ baseURL: origin, acceptDownloads: true });
    await context.addCookies([{ name: "demo_monitor_session", value: "local-admin", url: origin, httpOnly: true }]);
    const page = await context.newPage();
    page.setDefaultTimeout(200000);
    const saved = path.join(dir, "issued.json");
    async function receipt(download, label) {
      assert.equal(await download.failure(), null);
      const dest = path.join(dir, mode + "-" + label + ".csv");
      await download.saveAs(dest);
      const bytes = await fs.readFile(dest);
      assert.deepEqual([...bytes.slice(0, 3)], [239, 187, 191]);
      const filename = download.suggestedFilename();
      const contents = bytes.toString("utf8");
      for (const token of ["roster_", "local-02", "試験社員", "社員名", "利用者番号", "分析ラベル", "旧版テスト社員", "@example.invalid", "メール"]) {
        assert(!contents.includes(token) && !filename.includes(token), "employee field in " + label);
      }
      if (label.startsWith("legacy-")) assert(contents.includes("37"), "legacy metric lost");
      return { filename, bytes: bytes.length, sha256: createHash("sha256").update(bytes).digest("hex") };
    }
    async function openSaved(url) {
      await page.evaluate(href => {
        const link = document.createElement("a");
        link.id = "saved-export"; link.href = href; link.textContent = "保存したCSV"; document.body.prepend(link);
      }, url);
      const [file] = await Promise.all([page.waitForEvent("download"), page.locator("#saved-export").evaluate(a => a.click())]);
      await page.locator("#saved-export").evaluate(a => a.remove());
      return file;
    }
    function csvMetrics(label) {
      const script = [
        "import csv,json,sys",
        "with open(sys.argv[1], encoding='utf-8-sig', newline='') as f: rows=list(csv.DictReader(f))",
        "if sys.argv[2]=='summary': result=[(int(r['期間内質問数']),int(r['回答試行数'])) for r in rows if int(r['期間内質問数'])>0]",
        "elif sys.argv[2]=='person': result=[[int(next(r['値'] for r in rows if r['セクション']=='個人サマリー' and r['項目']==k)) for k in ('質問数','回答試行数')]]",
        "else: result=sum(int(r['actions'] or 0) for r in rows if r['record_type']=='user')",
        "print(json.dumps(result))",
      ].join("\n");
      return JSON.parse(execFileSync("python3", ["-B", "-c", script, path.join(dir,"candidate-" + label + ".csv"), label], {encoding:"utf8"}));
    }
    let issued = [];
    if (mode === "candidate") {
      const metrics = {};
      for (const [label, query] of [["summary", "preset=all"], ["person", "page=user&roster=roster_11111111111111111111&preset=all"]]) {
        const expectedApi = label === "summary" ? "/api/analytics/overview/users" : "/api/analytics/users/roster_11111111111111111111";
        const payloadResponse = page.waitForResponse(r => new URL(r.url()).pathname === expectedApi && r.ok());
        await page.goto("/dashboard?" + query, { waitUntil: "domcontentloaded" });
        const kind = label === "summary" ? "overview_users" : "user_detail";
        const [response, download] = await Promise.all([
          page.waitForResponse(r => r.request().method() === "POST" && r.url().endsWith("/api/export/jobs")),
          page.waitForEvent("download"), chooseReport(page, kind),
        ]);
        assert.equal(response.status(), 201);
        const job = await response.json(), item = await receipt(download, label);
        const payload = await (await payloadResponse).json();
        const values = label === "summary" ? payload.users.filter(r => r.userMessageCountInPeriod > 0).map(r => [r.userMessageCountInPeriod, r.answerAttempts])
          : [[payload.summary.questions, payload.summary.answerAttempts]];
        assert.deepEqual(csvMetrics(label), values);
        metrics[label] = {questionCount: values[0][0], answerAttempts: values[0][1], publication: payload.publishedRunId};
        assert.equal(job.filename, item.filename);
        assert.equal(response.request().postDataJSON().kind, label === "summary" ? "overview_users" : "user_detail");
        const stored = await context.request.get(documents + "/" + job.jobId);
        assert.equal(stored.status(), 200);
        const fields = (await stored.json()).fields;
        assert(!fields.content && Number(fields.file.mapValue.fields.size.integerValue) === item.bytes);
        assert(job.rowCount > 0);
        if (label === "summary") assert(item.bytes > 1048576);
        issued.push({ label, url: new URL(job.downloadUrl, origin).href, jobId: job.jobId, rows: job.rowCount, ...item });
      }
      for (const legacy of JSON.parse(await fs.readFile(legacyManifest, "utf8"))) {
        const url = origin + "/api/export/jobs/" + legacy.jobId + "/download";
        const response = await context.request.get(url.replace(/\/download$/, ""));
        assert.equal(response.status(), 200);
        const metadata = await response.json();
        assert.equal(metadata.rowCount, legacy.rows);
        const got = await receipt(await openSaved(url), legacy.label);
        assert.notEqual(got.sha256, legacy.sourceSha256);
        assert.equal(metadata.filename, got.filename);
        issued.push({ ...legacy, url, ...got });
      }
      await page.goto("/dashboard?preset=last_7d&overview_q=roster_11111111111111111111", { waitUntil: "domcontentloaded" });
      const [newsFile, newsResponse] = await Promise.all([page.waitForEvent("download"), page.waitForResponse(r => new URL(r.url()).pathname === "/api/news-usage/report.csv" && r.ok()), chooseReport(page, "news")]);
      const news = await receipt(newsFile, "news");
      const reportUrl = new URL(newsResponse.url());
      reportUrl.pathname = "/api/news-usage/report";
      reportUrl.searchParams.delete("expected_published_run_id");
      reportUrl.searchParams.delete("expected_roster_fingerprint");
      const reportResponse = await context.request.get(reportUrl.href);
      assert.equal(reportResponse.status(), 200);
      const report = await reportResponse.json();
      const actions = report.organizations.users.reduce((total, user) => total + user.actions, 0);
      assert.equal(csvMetrics("news"), actions);
      assert.equal(actions, report.kpis.totalActions);
      assert.deepEqual(metrics.summary, metrics.person);
      metrics.news = {actions, publication: report.publishedRunId};
      await fs.writeFile(path.join(dir,"csv-metrics.json"), JSON.stringify(metrics, null, 2));
      const newsText = await fs.readFile(path.join(dir, "candidate-news.csv"), "utf8");
      assert(/^user,,,/m.test(newsText), "News row must contain metrics without a user key or label");
      await fs.writeFile(path.join(dir, "news.json"), JSON.stringify(news));
      await fs.writeFile(saved, JSON.stringify(issued, null, 2));
    } else {
      issued = JSON.parse(await fs.readFile(saved, "utf8"));
      const other = await browser.newContext({ extraHTTPHeaders: { "x-monitor-admin-email":"second@example.invalid" } });
      const guest = await browser.newContext();
      const records = [];
      // Use a native browser link, the original hostname and the unchanged job path.
      await page.route("**/api/**", route => route.request().url().includes("/api/export/jobs/") ? route.continue() : route.abort());
      await page.goto("/dashboard", { waitUntil:"domcontentloaded" });
      for (const job of issued) {
        assert.equal(new URL(job.url).origin, origin);
        const info = await context.request.get(job.url.replace(/\/download$/, ""));
        assert.equal(info.status(), 200);
        const metadata = await info.json();
        assert.equal(metadata.filename, job.filename);
        assert.equal(metadata.rowCount, job.rows);
        const got = await receipt(await openSaved(job.url), job.label);
        assert.equal(got.sha256, job.sha256);
        assert.equal(got.bytes, job.bytes);
        assert.equal(got.filename, job.filename);
        const forbidden = (await other.request.get(job.url)).status(), missing = (await guest.request.get(job.url)).status();
        assert.equal(forbidden, 404); assert.equal(missing, 401);
        records.push({ ...job, recovery:got, foreignAdmin:forbidden, unauthenticated:missing });
      }
      for (const job of issued) {
        assert.equal((await context.request.patch(documents + "/" + job.jobId + "?updateMask.fieldPaths=expires_at",
          { data:{ fields:{ expires_at:{ timestampValue:"2020-01-01T00:00:00Z" } } } })).status(),200);
        assert.equal((await context.request.get(job.url)).status(),410);
      }
      await fs.writeFile(path.join(dir,"rollback.json"), JSON.stringify({ chromium:browser.version(), origin, records, expired:410 },null,2));
    }
  } finally { await browser.close(); }
})().catch(err => { console.error(err); process.exitCode=1; });
