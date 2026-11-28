// Keep the same local origin when restarting the web process as the recovery image.
const { chromium } = require("playwright-core");
const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
const fs = require("node:fs/promises");
const path = require("node:path");

(async () => {
  const [mode, origin, dir, project] = process.argv.slice(2);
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
      return { filename: download.suggestedFilename(), bytes: bytes.length, sha256: createHash("sha256").update(bytes).digest("hex") };
    }
    let issued = [];
    if (mode === "candidate") {
      for (const [label, query] of [["summary", "preset=all"], ["person", "page=user&roster=roster_11111111111111111111&preset=all"]]) {
        await page.goto("/dashboard?" + query, { waitUntil: "domcontentloaded" });
        const ready = page.locator("#exportButton:enabled");
        await ready.waitFor();
        const [response, download] = await Promise.all([
          page.waitForResponse(r => r.request().method() === "POST" && r.url().endsWith("/api/export/jobs")),
          page.waitForEvent("download"), ready.click(),
        ]);
        assert.equal(response.status(), 201);
        const job = await response.json(), item = await receipt(download, label);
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
      const template = Buffer.from("\ufeffa,b\r\nold,1\r\n");
      const id = "export_" + "9".repeat(40);
      assert.equal((await context.request.patch(documents + "/" + id, { data: { fields: {
        content: { stringValue: template.toString() }, filename: { stringValue: "old.csv" },
        created_by: { stringValue: "admin@example.invalid" },
        expires_at: { timestampValue: new Date(Date.now()+3600000).toISOString() },
      } } })).status(), 200);
      issued.push({ label:"legacy", jobId:id, url:origin + "/api/export/jobs/" + id + "/download",
        bytes:template.length, sha256:createHash("sha256").update(template).digest("hex"), filename:"old.csv" });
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
        await page.evaluate(url => {
          const a = document.createElement("a"); a.id = "saved-export"; a.href = url; document.body.prepend(a); a.textContent="Download saved CSV";
        }, job.url);
        const [file] = await Promise.all([page.waitForEvent("download"), page.locator("#saved-export").evaluate(a=>a.click())]);
        await page.locator("#saved-export").evaluate(a=>a.remove());
        const got = await receipt(file, job.label);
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
