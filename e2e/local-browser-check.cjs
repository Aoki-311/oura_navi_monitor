const { chooseReport, reportOption } = require("./export-menu.cjs");
// Run against e2e.local_browser_server and a disposable, local Firestore emulator.
const { chromium, expect: baseExpect } = require("playwright/test");
const expect = baseExpect.configure({ timeout: 25000 });
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const { createHash } = require("node:crypto");
const { execFileSync } = require("node:child_process");

async function main() {
  const dir = path.resolve(process.argv[2]);
  const base = "http://127.0.0.1:" + (process.env.MONITOR_LOCAL_PORT || "18439");
  const browser = await chromium.launch({ executablePath: process.env.MONITOR_CHROME_PATH || undefined });
  const context = await browser.newContext({ baseURL: base, acceptDownloads: true });
  await context.addCookies([{ name: "demo_monitor_session", value: "local-admin", url: base, httpOnly: true, sameSite: "Lax" }]);
  const page = await context.newPage();
  const errors = [];
  const traffic = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("request", (r) => traffic.push({ url: r.url(), referer: r.headers().referer || "" }));
  page.on("response", (r) => { if (r.status() >= 400) errors.push([r.status(), r.url()]); });
  const receipts = [];
  try {
    await fs.mkdir(dir, { recursive: true });
    const legacy = await context.request.get("/dashboard?management_q=old-marker&management_q=duplicate&page=management", { maxRedirects: 0 });
    assert.equal(legacy.status(), 303);
    assert.equal(legacy.headers().location, "/dashboard?page=management");
    assert.equal(legacy.headers()["referrer-policy"], "no-referrer");
    await page.goto("/dashboard?page=management&management_q=legacy-marker");
    await expect(page.locator("#userSearch")).toHaveValue("");
    assert(!page.url().includes("legacy-marker"));
    const searchStart = traffic.length;
    for (const term of ["試験社員甲", "employee-a@example.invalid"]) {
      await page.locator("#userSearch").fill(term);
      await expect(page.locator(".desktopTable tbody tr")).toHaveCount(1);
      assert(!decodeURIComponent(page.url()).includes(term));
    }
    await page.locator('.mainNav [data-page="overview"]').click();
    await expect(page.locator("[data-publication-status]")).toContainText("日本時間");
    await page.locator('.mainNav [data-page="user"]').click();
    await page.goBack();
    await page.goBack();
    await expect(page.locator("#userSearch")).toHaveValue("");
    await page.reload();
    await expect(page.locator("#userSearch")).toHaveValue("");
    assert(!traffic.slice(searchStart).some((r) => /management_q|試験社員甲|employee-a@example.invalid/.test(decodeURIComponent(r.url + " " + r.referer))));
    await page.getByRole("row").filter({hasText:"binding-old@example.invalid"}).getByRole("button", {name:"編集"}).click();
    await expect(page.locator("#resolveIdentity")).toBeVisible();
    await expect(page.locator("section[role=status]").filter({ has: page.locator("#resolveIdentity") })).toContainText("試験社員丁（binding-new@example.invalid）");
    await page.goto("/dashboard?page=user&roster=roster_11111111111111111111");
    await page.locator("[data-open-conversations]").click();
    await page.locator(".conversationItem").first().click();
    const messages = page.locator("#messageList .messageBubble p");
    await expect(messages).toHaveText(["Q1 edited", "A1 for edited Q1"]);
    await page.screenshot({ path: path.join(dir, "selected-messages.png") });

    const past = new Date(Date.now() - 3 * 86400000 + 9 * 3600000).toISOString().slice(0, 10);
    for (const kind of ["summary", "user"]) {
      for (const preset of ["today", "last_7d", "last_14d", "last_30d", "last_60d", "all", "custom"]) {
        const params = new URLSearchParams({ preset });
        if (kind === "user") { params.set("page", "user"); params.set("roster", "roster_11111111111111111111"); }
        else if (preset === "last_30d") params.set("overview_sort", "id_desc");
        else params.set("overview_q", "roster_11111111111111111111");
        if (preset === "custom") { params.set("start", past); params.set("end", past); }
        await page.goto("/dashboard?" + params);
        const report = kind === "user" ? "user_detail" : "overview_users";
        const button = reportOption(page, report);
        await expect(button).toBeEnabled({ timeout: 12000 });
        const [created, download] = await Promise.all([
          page.waitForResponse((r) => r.request().method() === "POST" && new URL(r.url()).pathname === "/api/export/jobs"),
          page.waitForEvent("download", { timeout: 15000 }),
          chooseReport(page, report),
        ]);
        assert.equal(created.status(), 201);
        const job = await created.json();
        assert.equal(await download.failure(), null);
        assert.equal(download.suggestedFilename(), job.filename);
        const filename = kind + "-" + preset + ".csv";
        await download.saveAs(path.join(dir, filename));
        const bytes = await fs.readFile(path.join(dir, filename));
        assert.deepEqual([...bytes.subarray(0, 3)], [239, 187, 191]);
        const parseScript = "import csv,json,sys\nwith open(sys.argv[1],encoding='utf-8-sig',newline='') as f: print(json.dumps(list(csv.DictReader(f))))";
        const rows = JSON.parse(execFileSync("python3", ["-B", "-c", parseScript, path.join(dir, filename)], { encoding: "utf8" }));
        assert.equal(rows.length, job.rowCount);
        if (kind === "summary") {
          assert.equal(rows.length, preset === "last_30d" ? 2 : 1);
          assert(rows.every(row => !("roster_id" in row)));
          assert.equal(rows.reduce((sum, row) => sum + Number(row["期間内質問数"]), 0), preset === "custom" ? 0 : 1);
          assert.equal(rows[0]["公開Run"], "browser-local");
        } else {
          assert(!bytes.toString("utf8").includes("roster_11111111111111111111"));
          assert(!bytes.toString("utf8").includes("Q1 edited"));
        }
        const digest = createHash("sha256").update(bytes).digest("hex");
        let retry = false;
        if (preset === "last_7d") {
          const [again] = await Promise.all([page.waitForEvent("download"), page.locator("#exportDownload").click()]);
          const saved = path.join(dir, kind + "-redownload.csv");
          await again.saveAs(saved);
          assert((await fs.readFile(saved)).equals(bytes));
          retry = true;
        }
        receipts.push({ kind, preset, filename, rows: rows.length, bytes: bytes.length, sha256: digest, retry });
      }
    }
    assert.deepEqual(errors, []);
    await fs.writeFile(path.join(dir, "browser-checks.json"), JSON.stringify({
      browser: browser.version(), scope: "loopback FastAPI, Firestore emulator, local analytics facts",
      legacyRedirect: legacy.status(), searchTermsLeaked: false, visibleMessages: 2, storedVersions: 7, receipts,
    }, null, 2));
    console.log("Verified", receipts.length, "browser downloads, two re-downloads, privacy and selected turns.");
  } catch (error) {
    console.error("URL", page.url(), "errors", errors, "body", (await page.locator("body").innerText()).slice(-2500));
    throw error;
  } finally {
    await browser.close();
  }
}
main().catch((error) => { console.error(error); process.exitCode = 1; });
