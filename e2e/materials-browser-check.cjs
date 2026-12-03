// Run against e2e.materials_browser_server (Firestore emulator, synthetic GCS/Search).
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const crypto = require("node:crypto");
const {api, library, oldId, filename, samplePdf, replacement, uploadForm, command} = require("./materials-browser-helpers.cjs");
const { chromium, expect: baseExpect } = require("playwright/test");
// Registration and receipt lookup traverse the real HTTP and Firestore stack.
const expect = baseExpect.configure({timeout: 90000});

const out = path.resolve(process.argv[2]);
const ledgerFile = process.argv[3];
const baseURL = "http://127.0.0.1:" + (process.env.MONITOR_LOCAL_PORT || "18739");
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
    await page.goto("/dashboard/materials", {waitUntil:"commit"});
    await page.locator("[data-material-legacy]").click();
    await expect(page).toHaveURL(/dashboard\?page=materials$/);
    await expect(page.locator("button[data-page]").last()).toHaveAttribute("data-page","materials");
    await expect(page.locator("button[data-page]")).toHaveCount(4);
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
    assert.deepEqual(stores, ["lcs-product-base_1791122993584","lcs-product-knowledge_1779621185614",
      library,"lcs-competitor_1779621411205"]);
    const client = first.context.request;
    const excluded = api + "/misw-product-base_1795660923957";
    for (const response of [await client.get(excluded), await client.get(excluded+"/documents"),
      await client.post(excluded+"/documents/"+oldId+"/upload?filename=x.pdf&version="+"a".repeat(64),{data:samplePdf()})]) {
      assert.equal(response.status(),404);
    }
    const invalid = await command(client,"/preview",replacement(oldId,"local-annual-2026","wrong-owner"),
      "invalid-owner-manifest-01");
    assert.equal(invalid.state,"error");
    const badOwner = invalid.detail;
    const uninterrupted = process.env.MONITOR_FIXTURE_SUCCESS === "1";
    const edition = uninterrupted ? {name:"取扱いガイド_2026.txt",mimeType:"text/plain",buffer:Buffer.from("新版の本文です。\n")} :
      {name:filename,mimeType:"application/pdf",buffer:samplePdf()};
    await uploadForm(page, edition);
    assert.equal(await page.locator("[name=old_id], [name=new_id], [name=old_manifest], [name=new_manifest]").count(),0);
    await page.screenshot({fullPage:true, path:path.join(out,"select-and-upload.png")});
    const draftResponse = page.waitForResponse(r=>new URL(r.url()).pathname.endsWith("/upload"));
    await page.locator("#preview").click();
    const response = await draftResponse;
    assert(response.ok(), await response.text());
    const draft = await response.json(), newId = draft.request.new_id;
    assert.notEqual(newId, oldId);
    assert.notEqual(draft.request.old_manifest, draft.request.new_manifest);
    if (uninterrupted) assert.equal(draft.filename,edition.name);
    else assert.notEqual(draft.filename,filename);
    await expect(page.locator("#register")).toBeEnabled();
    assert(!(await readLedger()).events.some(e=>["delete","import"].includes(e.method)));
    await page.screenshot({fullPage:true, path:path.join(out,"review-before-start.png")});
    await page.locator("#register").click();
    if (uninterrupted) {
      await stage(page, "completed");
      const final = await readLedger();
      assert.deepEqual(final.indexIds, ["keep-other-id", newId].sort());
      assert.deepEqual(final.events.filter(e=>e.method==="delete").map(e=>e.id),[oldId]);
      assert.deepEqual(final.events.filter(e=>e.method==="import").map(e=>e.id),[newId]);
      assert.equal(final.uploaded[newId].matchesIndex,true);
      assert.equal(final.uploaded[newId].sha256,crypto.createHash("sha256").update(edition.buffer).digest("hex"));
      assert.equal(final.uploaded[newId].url,draft.source_url);
      assert.deepEqual(errors,[]);
      await page.screenshot({fullPage:true,path:path.join(out,"replacement-complete.png")});
      await fs.writeFile(path.join(out,"browser-uninterrupted.json"),JSON.stringify({stores,final,
        firstAttempt:true,chromium:browser.version(),cloudOperations:false},null,2));
      return;
    }
    await expect.poll(async () => (await readLedger()).events.filter(e => e.method === "import").length).toBe(1);
    const active = await (await client.get(api+"/"+library)).json();
    const runId = active.runId;
    const duplicateDelete = {runId,digest:active.id,stage:"deleting",revision:1,action:"next"};
    stages.push(active.stage);
    await first.context.close();
    // Fail the first LRO while there is no open page. The worker must record it itself.
    await fs.writeFile(ledgerFile.replace(/\.[^./]+$/, ".release"), "release");
    await expect.poll(async () => (await readLedger()).events.some(e => e.method === "failed-operation")).toBeTruthy();
    const halfway = await readLedger();
    assert.deepEqual(halfway.indexIds, restoreCase
      ? ["keep-other-id", newId, "local-second-2025"].sort()
      : ["keep-other-id"]);
    assert.equal(halfway.events.filter(e => e.method === "delete").length, 1);

    const second = await open();
    const resumed = second.page;
    await stage(resumed, "import_failed");
    await resumed.screenshot({fullPage:true, path:path.join(out, "after-import-failure.png")});
    assert.equal(await resumed.locator("[name=library]").inputValue(), library);
    assert.equal((await (await second.context.request.get(api+"/"+library)).json()).runId, runId);
    await expect(resumed.locator("#next")).toContainText("再試行");
    await expect(resumed.locator("#details")).toContainText("一時的なサービス障害");
    assert.equal((await (await second.context.request.get(api+"/"+library)).json()).diagnostic.failureCount, 1);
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
      async function prepareOther(oldDoc,newManifest) {
        const req = replacement(oldDoc,"local-second-2026",newManifest);
        if (oldDoc === newId) req.old_manifest = draft.request.new_manifest;
        const preview = await command(second.context.request,"/preview",req,crypto.randomUUID());
        assert.equal(preview.state,"done",JSON.stringify(preview));
        return command(second.context.request,"/register",{request:req,digest:preview.result.id},crypto.randomUUID());
      }
      for (const [oldDoc, manifest] of [[newId,"local-second-2026"], ["local-second-2025","shared-original"]]) {
        const rejected = await prepareOther(oldDoc,manifest);
        assert.equal(rejected.state,"error");
        assert.match(rejected.detail,/保留中の換版/);
        assert.deepEqual((await readLedger()).indexIds, beforeRetry.indexIds);
      }
      const other = await prepareOther("local-second-2025","local-second-2026");
      assert.equal(other.state,"done",JSON.stringify(other));
      const nextRunId = other.result.runId;
      assert.notEqual(nextRunId,runId);
      await resumed.reload({waitUntil:"commit"});
      await stage(resumed, "prepared");
      await expect(resumed.locator("#parkedRuns button")).toBeDisabled();
      await next(resumed, "completed");
      const whileParked = await readLedger();
      const heldList = await (await second.context.request.get(api + "/activity")).json();
      assert(heldList.parked.some(item => item.runId === runId));
      assert.deepEqual(whileParked.indexIds, ["keep-other-id", newId, "local-second-2026"].sort());
      await second.context.close();
      const third = await open();
      await expect(third.page.locator("#parkedRuns button")).toBeEnabled();
      await third.page.locator("#parkedRuns button").click();
      await stage(third.page, "restore_failed");
      assert.equal((await (await third.context.request.get(api+"/"+library)).json()).runId, runId);
      await next(third.page, "restored");
      const restored = await readLedger();
      assert.deepEqual(restored.indexIds, ["keep-other-id", oldId, "local-second-2026"]);
      assert.deepEqual(restored.events.filter(e => e.method === "delete").map(e => e.id), [oldId, "local-second-2025", newId]);
      assert.deepEqual(restored.events.filter(e => e.method === "import").map(e => e.id), [newId,oldId,"local-second-2026",oldId]);
      await third.page.screenshot({fullPage:true, path:path.join(out,"old-version-restored.png")});
      assert.deepEqual(errors, []);
      await fs.writeFile(path.join(out,"browser-restore.json"), JSON.stringify({chromium:browser.version(),
        stores, stages, runId, nextRunId, saved, beforeRetry, heldList, whileParked, restored,
        blockedOverlaps:["document ID","original GCS object"], sameStore:library, cloudOperations:false},null,2));
      console.log("Verified same-store replacement while recovery was still held, overlapping IDs/originals refused, and first recovery resumed.");
      return;
    }
    await next(resumed, "completed");
    const final = await readLedger();
    assert.deepEqual(final.indexIds, ["keep-other-id",newId].sort());
    assert.equal(final.uploaded[newId].matchesIndex,true);
    assert.equal(final.uploaded[newId].sha256,crypto.createHash("sha256").update(samplePdf()).digest("hex"));
    assert.equal(final.uploaded[newId].url, draft.source_url);
    assert.equal(new URL(draft.source_url).hostname,"365terumo.sharepoint.com");
    const readerChecks = final.events.filter(e => e.method === "reader");
    assert(readerChecks.length >= 2 && readerChecks.every(e => e.beforeDelete));
    assert.deepEqual(final.events.filter(e => e.method === "delete").map(e => e.id), [oldId]);
    assert.deepEqual(final.events.filter(e => e.method === "import").map(e => e.id), [newId,newId]);
    assert(final.events.some(e => e.method === "search" && e.id === newId && e.page === 2));
    assert.deepEqual(errors, []);
    await resumed.screenshot({fullPage:true, path:path.join(out,"replacement-complete.png")});
    await fs.writeFile(path.join(out,"browser-replacement.json"), JSON.stringify({
      chromium:browser.version(), stores, rejectedOwnership:badOwner, stages, runId,
      afterFailure:halfway, afterRetry:final, duplicateCommand:ack.state,
      generatedDocument:newId,generatedFilename:draft.filename,uploadedBytes:samplePdf().length,freshBrowserSession:true, failedWhileBrowserClosed:true, cloudOperations:false,
    },null,2)+"\n");
    console.log("Verified four stores, ownership rejection, a failed import and fresh-browser recovery with one exact deletion.");
  } finally { await browser.close(); }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
