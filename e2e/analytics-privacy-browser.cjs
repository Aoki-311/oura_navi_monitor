const { chooseReport, reportOption } = require("./export-menu.cjs");
// Start e2e.local_browser_server with MONITOR_LOCAL_PRESENTATION=fresh.
const { chromium, expect } = require("playwright/test");
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");

async function main() {
  const origin = new URL(process.argv[2]);
  assert.equal(origin.hostname, "127.0.0.1");
  const output = path.resolve(process.argv[3]);
  const browser = await chromium.launch({ executablePath: process.env.MONITOR_CHROME_PATH || undefined });
  const context = await browser.newContext({ baseURL: origin.href });
  await context.addCookies([{ name: "demo_monitor_session", value: "local-admin", url: origin.href, httpOnly: true }]);
  const page = await context.newPage();
  const raw = process.env.MONITOR_LOCAL_PRIVATE_PERSON === "1" ? "legacy.employee@example.invalid" : "";
  const legacyId = raw ? "roster_" + require("node:crypto").createHash("sha256").update("monitor-legacy-person-v1\0" + raw).digest("hex").slice(0, 40)
    : "roster_11111111111111111111";
  const name = "試験社員甲";
  const email = "employee-a@example.invalid";
  const privateLabel = "管理専用個人タグ";
  const findings = {};
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  const requests = [];
  page.on("request", r => requests.push(new URL(r.url()).pathname));
  try {
    const shortNumber = async (legacy) => {
      const response = await context.request.get("/api/analytics/users/" + encodeURIComponent(legacy));
      assert.equal(response.status(), 200);
      const number = (await response.json()).profile.rosterId;
      assert.match(number, /^[0-9a-f]{5}$/);
      return number;
    };
    const id = await shortNumber(legacyId);
    await page.goto("/dashboard");
    const users = page.locator('[data-module="users"]');
    await expect(users).toContainText(id, { timeout: 30000 });
    for (const value of [name, email, privateLabel]) await expect(users).not.toContainText(value);
    if (raw) {
      for (const searched of [await shortNumber("local-02"), id]) {
        const response = page.waitForResponse(r => {
          const url = new URL(r.url());
          return url.pathname === "/api/analytics/overview/users" && url.searchParams.get("q") === searched;
        });
        await page.locator("#overviewUserSearch").fill(searched);
        const filtered = await response;
        assert.equal(filtered.status(), 200);
        assert.deepEqual((await filtered.json()).users.map(person => person.rosterId), [searched]);
        await expect(users).toContainText(searched);
        const report = "overview_users";
        const button = reportOption(page, report);
        await expect(button).toBeEnabled({timeout:15000});
        const [created, file] = await Promise.all([
          page.waitForResponse(r => r.request().method() === "POST" && new URL(r.url()).pathname === "/api/export/jobs"),
          page.waitForEvent("download"), chooseReport(page, report),
        ]);
        assert.equal(created.status(), 201);
        assert.equal(created.request().postDataJSON().q, searched);
        assert.equal((await created.json()).rowCount, 1);
        assert.equal(await file.failure(), null);
        const csv = await fs.readFile(await file.path(), "utf8");
        for (const identity of [searched, raw, email, name]) assert(!csv.includes(identity));
        findings.filteredCsvDownloads = (findings.filteredCsvDownloads || 0) + 1;
      }
    }
    await users.locator('a[data-roster="' + id + '"]').first().click();
    await expect(page.locator('[data-module="profile"]')).toContainText(id);
    await page.locator("[data-open-conversations]").click();
    await page.locator(".conversationItem").first().click();
    await expect(page.locator("#conversationList")).toContainText("無題の会話");
    await expect(page.locator("#messageList")).toContainText("Q1 edited");
    for (const value of [name, email, privateLabel]) await expect(page.locator("main")).not.toContainText(value);
    assert.equal(await page.locator("#editInManagement").count(), 0);
    assert(!requests.some(p => p.startsWith("/api/admin/")));
    findings.summaryAndAnalysis = "Number, profile, selected messages and anonymous conversation title visible";
    async function read(url) {
      const response = await context.request.get(url);
      assert.equal(response.status(), 200, url);
      return response.json();
    }
    const report = await read("/api/news-usage/report");
    for (const [label, doc] of [
      ["summary", await read("/api/analytics/overview/users")],
      ["userList", await read("/api/analytics/users")],
      ["profile", await read("/api/analytics/users/" + id)],
      ["newsReport", report],
      ["newsDetail", await read("/api/news-usage/users/" + id)],
    ]) {
      const serialized = JSON.stringify(doc);
      for (const value of [name, email, raw, privateLabel, "label_private_marker", "managementRef"].filter(Boolean)) {
        assert(!serialized.includes(value), label + " disclosed a private roster field");
      }
      assert(serialized.includes(id), label + " missing the analytics number");
      findings[label] = "No roster name, email, management reference or custom tag";
    }
    for (const term of [name, email, privateLabel, id]) {
      const result = await read("/api/news-usage/report?" + new URLSearchParams({ q: term }));
      assert.equal(result.organizations.users.length, term === id ? 1 : 0);
      assert.equal(result.kpis.totalActions, term === id ? report.kpis.totalActions : 0);
    }
    if (raw) {
      for (const endpoint of ["/api/analytics/users/" + raw, "/api/news-usage/users/" + raw,
        "/api/trace/conversations?" + new URLSearchParams({roster_id:raw})]) {
        assert.equal((await context.request.get(endpoint)).status(), 404);
      }
      findings.legacyDocument = "Public number resolves the original events; raw identifier cannot open analytics, News or trace";
    }
    const old = await context.request.get("/dashboard?page=management&roster=" + id + "&user_q=" + id, { maxRedirects: 0 });
    assert.equal(old.status(), 303);
    assert.equal(old.headers().location, "/dashboard?page=management");
    await page.locator('.mainNav [data-page="management"]').click();
    await expect(page.locator("#userSearch")).toBeVisible();
    await expect(page.locator(".desktopTable")).toContainText(name);
    assert(!page.url().includes(id));
    assert.equal(await page.locator("[role=dialog]:visible, dialog[open]").count(), 0);
    await page.goBack();
    await expect(page.locator('[data-module="profile"]')).toContainText(id);
    await page.goForward();
    await expect(page.locator("#userSearch")).toHaveValue("");
    assert(!page.url().includes(id));
    findings.legacyAndHistory = "Old link redirects to the unselected management list; history stays in its own view";
    assert.deepEqual(errors, []);
    await fs.writeFile(path.join(output, "analytics-privacy-browser.json"), JSON.stringify(findings, null, 2) + "\n");
    process.stdout.write("Verified real dashboard, analytics and News APIs, conversation, old link and browser history.\n");
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
