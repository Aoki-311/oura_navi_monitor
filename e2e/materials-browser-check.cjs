// Run against e2e.materials_browser_server (Firestore emulator, synthetic GCS/Search).
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const { chromium, expect: baseExpect } = require("playwright/test");
// Registration and receipt lookup traverse the real HTTP and Firestore stack.
const expect = baseExpect.configure({timeout: 90000});

const out = path.resolve(process.argv[2]);
const ledgerFile = process.argv[3];
const baseURL = "http://127.0.0.1:" + (process.env.MONITOR_LOCAL_PORT || "18739");
const api = "/api/admin/rag-versions";
const library = "lcs-common-knowledge_1779621304899";
const oldId = "local-annual-2025", newId = "local-annual-2026";
const root = "gs://lcs_rag_source/manifests/";
const readLedger = async () => JSON.parse(await fs.readFile(ledgerFile, "utf8"));
const restoreCase = process.env.MONITOR_FIXTURE_RESTORE === "1";

async function main() {
  const browser = await chromium.launch({executablePath: process.env.MONITOR_CHROMIUM_EXECUTABLE});
  const errors = [], stages = [];
  async function open() {
    const context = await browser.newContext({ baseURL, extraHTTPHeaders: {"x-monitor-admin-email":"admin@example.invalid"} });
    const page = await context.newPage();
    page.setDefaultTimeout(90000);
    page.on("dialog", dialog => dialog.accept());
    page.on("pageerror", e => errors.push(e.message));
    await page.goto("/dashboard/materials");
    await expect(page.locator("[name=library] option")).toHaveCount(4);
    return {context, page};
  }
  async function stage(page, value) {
    // A background check and a browser receipt refresh can each wait eight
    // seconds, in addition to the six initial in-page polling attempts.
    await expect(page.locator("#details")).toHaveAttribute("data-stage", value);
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
    await expect(page.locator("#notice")).not.toHaveText("");
    await expect(page.locator("#preview")).toBeEnabled();
    await expect(page.locator("#register")).toBeDisabled();
    const badOwner = await page.locator("#notice").innerText();
    assert(!(await readLedger()).events.some(e => ["delete","import"].includes(e.method)));
    await page.locator("[name=new_manifest]").fill(root + newId + ".jsonl");
    await page.locator("#preview").click();
    await expect(page.locator("#register")).toBeEnabled();
    await page.locator("#register").click();
    await stage(page, "prepared");
    const runId = await page.locator("#currentRunId").inputValue();
    await next(page, "deleting");
    const actionBody = page.waitForRequest(req => req.method() === "POST" && new URL(req.url()).pathname === api + "/" + library);
    await page.locator("#next").click();
    const duplicateDelete = (await actionBody).postDataJSON();
    await expect.poll(async () => (await readLedger()).events.filter(e => e.method === "import").length).toBe(1);
    await first.context.close();
    // Fail the first LRO while there is no open page. The worker must record it itself.
    await fs.writeFile(ledgerFile.replace(/\.[^./]+$/, ".release"), "release");
    await expect.poll(async () => (await readLedger()).events.some(e => e.method === "failed-operation")).toBeTruthy();
    const halfway = await readLedger();
    assert.deepEqual(halfway.indexIds, restoreCase
      ? ["keep-other-id", newId, "local-second-2025"]
      : ["keep-other-id"]);
    assert.equal(halfway.events.filter(e => e.method === "delete").length, 1);

    const second = await open();
    const resumed = second.page;
    await stage(resumed, "import_failed");
    await resumed.screenshot({path:path.join(out, "after-import-failure.png")});
    assert.equal(await resumed.locator("[name=library]").inputValue(), library);
    assert.equal(await resumed.locator("#currentRunId").inputValue(), runId);
    await expect(resumed.locator("#next")).toContainText("再試行");
    await expect(resumed.locator("#details")).toContainText("一時的なサービス障害");
    await expect(resumed.locator("#details")).toContainText("失敗件数（報告値） 1");
    await expect(resumed.locator("#details")).not.toContainText("synthetic import failure");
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
    if (restoreCase) {
      await resumed.locator("#restore").click();
      await stage(resumed, "restore_failed");
      await expect(resumed.locator("#details")).toContainText("新版の削除を保留");
      const saved = await (await second.context.request.get(api + "/" + library)).json();
      assert.equal(saved.diagnostic.category, "index_timeout");
      assert(saved.restoreObservation.checks >= 2);
      const beforeRetry = await readLedger();
      assert(beforeRetry.indexIds.includes(newId) && !beforeRetry.indexIds.includes(oldId));
      await resumed.locator("#park").click();
      await stage(resumed, "parked");
      await expect(resumed.locator("#parkedRuns button")).toBeEnabled();
      async function prepareOther(oldDoc, newManifest) {
        const fields = {old_id:oldDoc, new_id:"local-second-2026", old_manifest:root+oldDoc+".jsonl",
          new_manifest:root+newManifest+".jsonl"};
        for (const [key,value] of Object.entries(fields)) await resumed.locator("[name="+key+"]").fill(value);
        await resumed.locator("#preview").click();
        await expect(resumed.locator("#register")).toBeEnabled();
        await resumed.locator("#register").click();
      }
      // The active slot is free, but neither the exact held document nor its
      // underlying original may be reused in a different replacement.
      for (const [oldDoc, manifest] of [[newId,"local-second-2026"], ["local-second-2025","shared-original"]]) {
        await prepareOther(oldDoc, manifest);
        await expect(resumed.locator("#notice")).toContainText("保留中の換版");
        await stage(resumed, "parked");
        assert.deepEqual((await readLedger()).indexIds, beforeRetry.indexIds);
      }
      await prepareOther("local-second-2025","local-second-2026");
      await stage(resumed, "prepared");
      const nextRunId = await resumed.locator("#currentRunId").inputValue();
      assert.notEqual(nextRunId, runId);
      await expect(resumed.locator("#parkedRuns button")).toBeDisabled();
      await next(resumed, "deleting");
      await next(resumed, "completed");
      const whileParked = await readLedger();
      const heldList = await (await second.context.request.get(api + "/activity")).json();
      assert(heldList.parked.some(item => item.runId === runId));
      assert.deepEqual(whileParked.indexIds, ["keep-other-id", newId, "local-second-2026"]);
      await second.context.close();
      const third = await open();
      await expect(third.page.locator("#parkedRuns button")).toBeEnabled();
      await third.page.locator("#parkedRuns button").click();
      await stage(third.page, "restore_failed");
      assert.equal(await third.page.locator("#currentRunId").inputValue(), runId);
      await next(third.page, "restored");
      const restored = await readLedger();
      assert.deepEqual(restored.indexIds, ["keep-other-id", oldId, "local-second-2026"]);
      assert.deepEqual(restored.events.filter(e => e.method === "delete").map(e => e.id), [oldId, "local-second-2025", newId]);
      assert.deepEqual(restored.events.filter(e => e.method === "import").map(e => e.id), [newId,oldId,"local-second-2026",oldId]);
      await third.page.screenshot({path:path.join(out,"old-version-restored.png")});
      assert.deepEqual(errors, []);
      await fs.writeFile(path.join(out,"browser-restore.json"), JSON.stringify({chromium:browser.version(),
        stores, stages, runId, nextRunId, saved, beforeRetry, heldList, whileParked, restored,
        blockedOverlaps:["document ID","original GCS object"], sameStore:library, cloudOperations:false},null,2));
      console.log("Verified same-store replacement while recovery was still held, overlapping IDs/originals refused, and first recovery resumed.");
      return;
    }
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
