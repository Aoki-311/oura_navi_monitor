// Run against e2e.materials_browser_server (Firestore emulator, synthetic GCS/Search).
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const { chromium, expect } = require("playwright/test");

const out = path.resolve(process.argv[2]);
const ledgerFile = process.argv[3];
const baseURL = "http://127.0.0.1:" + (process.env.MONITOR_LOCAL_PORT || "18739");
const api = "/api/admin/rag-versions";
const library = "lcs-common-knowledge_1779621304899";
const oldId = "local-annual-2025", newId = "local-annual-2026";
const root = "gs://lcs_rag_source/manifests/";
const readLedger = async () => JSON.parse(await fs.readFile(ledgerFile, "utf8"));

async function main() {
  const browser = await chromium.launch();
  const errors = [], stages = [];
  async function open() {
    const context = await browser.newContext({ baseURL, extraHTTPHeaders: {"x-monitor-admin-email":"admin@example.invalid"} });
    const page = await context.newPage();
    page.on("dialog", dialog => dialog.accept());
    page.on("pageerror", e => errors.push(e.message));
    await page.goto("/dashboard/materials");
    await expect(page.locator("[name=library] option")).toHaveCount(4);
    return {context, page};
  }
  async function stage(page, value) {
    await expect(page.locator("#details")).toHaveAttribute("data-stage", value, {timeout: 20000});
    stages.push(value);
  }
  async function next(page, value) {
    await expect(page.locator("#next")).toBeEnabled();
    await page.locator("#next").click();
    await stage(page, value);
  }
  try {
    const first = await open();
    const {page} = first;
    const stores = await page.locator("[name=library] option").evaluateAll(nodes => nodes.map(n => n.value));
    assert(stores.includes(library) && stores.every(s => s.startsWith("lcs-")));
    const excluded = await first.context.request.get(api + "/misw-product-base_1795660923957");
    assert.equal(excluded.status(), 404);
    await page.locator("[name=library]").selectOption(library);
    await expect(page.locator("#preview")).toBeEnabled();
    for (const [key, value] of Object.entries({
      old_id:oldId, new_id:newId, old_manifest:root + oldId + ".jsonl", new_manifest:root + "wrong-owner.jsonl",
    })) await page.locator("[name=" + key + "]").fill(value);
    await page.locator("#preview").click();
    await expect(page.locator("#notice")).not.toHaveText("", {timeout: 15000});
    await expect(page.locator("#preview")).toBeEnabled();
    await expect(page.locator("#register")).toBeDisabled();
    const badOwner = await page.locator("#notice").innerText();
    assert(!(await readLedger()).events.some(e => ["delete","import"].includes(e.method)));
    await page.locator("[name=new_manifest]").fill(root + newId + ".jsonl");
    await page.locator("#preview").click();
    await expect(page.locator("#register")).toBeEnabled({timeout: 15000});
    await page.locator("#register").click();
    await stage(page, "prepared");
    const runId = await page.locator("#currentRunId").inputValue();
    await next(page, "deleting");
    const actionBody = page.waitForRequest(req => req.method() === "POST" && new URL(req.url()).pathname === api + "/" + library);
    await page.locator("#next").click();
    const duplicateDelete = (await actionBody).postDataJSON();
    await expect.poll(async () => (await readLedger()).events.filter(e => e.method === "import").length,
      {timeout: 20000}).toBe(1);
    await first.context.close();
    // Fail the first LRO while there is no open page. The worker must record it itself.
    await fs.writeFile(ledgerFile.replace(/\.[^./]+$/, ".release"), "release");
    await expect.poll(async () => (await readLedger()).events.some(e => e.method === "failed-operation"),
      {timeout: 30000}).toBeTruthy();
    const halfway = await readLedger();
    assert.deepEqual(halfway.indexIds, ["keep-other-id"]);
    assert.equal(halfway.events.filter(e => e.method === "delete").length, 1);

    const second = await open();
    const resumed = second.page;
    await stage(resumed, "import_failed");
    await resumed.screenshot({path:path.join(out, "after-import-failure.png")});
    assert.equal(await resumed.locator("[name=library]").inputValue(), library);
    assert.equal(await resumed.locator("#currentRunId").inputValue(), runId);
    await expect(resumed.locator("#next")).toContainText("再試行");
    // An old tab's deletion action delivered later must not delete a second time.
    const repeated = await second.context.request.post(api + "/" + library, {
      data: duplicateDelete, headers: {"x-command-key":"late-delete-redelivery-01"},
    });
    assert.equal(repeated.status(), 202);
    const commandUrl = api + "/commands/" + (await repeated.json()).commandId;
    let ack;
    await expect.poll(async () => {
      ack = await (await second.context.request.get(commandUrl)).json();
      return ["done", "error"].includes(ack.state);
    }).toBeTruthy();
    assert.deepEqual((await readLedger()).indexIds, halfway.indexIds);
    await next(resumed, "completed");
    const final = await readLedger();
    assert.deepEqual(final.indexIds, ["keep-other-id",newId]);
    assert(final.newMatchesManifest);
    const readerChecks = final.events.filter(e => e.method === "reader");
    assert(readerChecks.length >= 2 && readerChecks.every(e => e.beforeDelete));
    assert.deepEqual(final.events.filter(e => e.method === "delete").map(e => e.id), [oldId]);
    assert.deepEqual(final.events.filter(e => e.method === "import").map(e => e.id), [newId,newId]);
    assert(final.events.some(e => e.method === "search" && e.id === newId && e.page === 2));
    assert.deepEqual(errors, []);
    await resumed.screenshot({path:path.join(out,"replacement-complete.png")});
    await fs.writeFile(path.join(out,"browser-replacement.json"), JSON.stringify({
      chromium:browser.version(), stores, rejectedOwnership:badOwner, stages, runId,
      afterFailure:halfway, afterRetry:final, duplicateCommand:ack.state,
      freshBrowserSession:true, failedWhileBrowserClosed:true, cloudOperations:false,
    },null,2)+"\n");
    console.log("Verified four stores, ownership rejection, a failed import and fresh-browser recovery with one exact deletion.");
  } finally { await browser.close(); }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
