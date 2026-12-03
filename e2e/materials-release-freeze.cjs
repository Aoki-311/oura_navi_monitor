// Run only against e2e.materials_browser_server and its loopback Firestore emulator.
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs/promises");
const {chromium, expect} = require("playwright/test");
const {uploadForm} = require("./materials-browser-helpers.cjs");

async function main() {
  const [project, out] = process.argv.slice(2);
  assert(/^demo-monitor-materials-\d+$/.test(project));
  const emulator = process.env.FIRESTORE_EMULATOR_HOST;
  assert(/^127\.0\.0\.1:\d+$/.test(emulator));
  const port = process.env.MONITOR_LOCAL_PORT;
  assert(/^\d+$/.test(port));
  const lockId = crypto.createHash("sha256").update("lcs-developer-483404|us-central1|oura-navi-monitor").digest("hex");
  const firestore = "http://" + emulator + "/v1/projects/" + project + "/databases/(default)/documents/";
  const lock = firestore + "monitor_release_locks/" + lockId;
  const api = "/api/admin/rag-versions";
  const lib = "lcs-common-knowledge_1779621304899";
  const prefix = "gs://lcs_rag_source/manifests/";
  const req = {library:lib, old_id:"local-annual-2025", new_id:"local-annual-2026",
    old_manifest:prefix+"local-annual-2025.jsonl", new_manifest:prefix+"local-annual-2026.jsonl"};
  const browser = await chromium.launch({executablePath:process.env.MONITOR_CHROMIUM_EXECUTABLE});
  let locked = false;
  try {
    const context = await browser.newContext({baseURL:"http://127.0.0.1:"+port,
      extraHTTPHeaders:{"x-monitor-admin-email":"admin@example.invalid"}});
    const page = await context.newPage(), client = context.request;
    page.setDefaultTimeout(90000);
    const post = (route, data, key) => client.post(api+route, {data,headers:{"x-command-key":key}});
    const oldKey = "pre-freeze-receipt-01";
    const accepted = await post("/preview",req,oldKey);
    assert.equal(accepted.status(),202);
    const oldId = (await accepted.json()).commandId;
    await expect.poll(async () => (await (await client.get(api+"/commands/"+oldId)).json()).state,
      {timeout:90000}).toBe("done");
    const result = (await (await client.get(api+"/commands/"+oldId)).json()).result;
    await page.goto("/dashboard/materials", {waitUntil:"commit"});
    await page.locator("[data-material-legacy]").click();
    await uploadForm(page);
    const fields = Object.fromEntries(Object.entries({
      contractVersion:"monitor.promotion-lock.v1",project:"lcs-developer-483404",region:"us-central1",
      service:"oura-navi-monitor",targetRevision:"local-freeze",firestoreDatabase:"lcs-user-data",
      releaseLockCollection:"monitor_release_locks",intentPayloadSha256:"a".repeat(64),staticContractSha256:"b".repeat(64),
    }).map(([key,value])=>[key,{stringValue:value}]));
    fields.acquiredAt = {timestampValue:new Date().toISOString()};
    assert.equal((await fetch(lock+"?currentDocument.exists=false",{method:"PATCH",
      headers:{"content-type":"application/json"},body:JSON.stringify({fields})})).status,200);
    locked = true;
    const rejected = page.waitForResponse(r=>r.request().method()==="POST" && new URL(r.url()).pathname.endsWith("/upload"));
    await page.locator("#preview").click();
    const frozen = await rejected;
    assert.equal(frozen.status(),409);
    await expect(page.locator("#notice")).toContainText("リリース中",{timeout:90000});
    const failedKeys = [];
    const saved = await post("/preview",req,oldKey);
    assert.equal(saved.status(),202);
    assert.equal((await saved.json()).commandId,oldId);
    for (const [route,body,key] of [["/preview",req,"preview-in-freeze-01"], ["/start",{request:req,digest:result.id},"start-in-freeze-01"], ["/register",{request:req,digest:result.id},"register-in-freeze-01"],
      ["/"+lib,{runId:"2".repeat(32),digest:result.id,action:"next",stage:"prepared",revision:0},"advance-in-freeze-01"]]) {
      assert.equal((await post(route,body,key)).status(),409);
      failedKeys.push(key);
    }
    for (const key of failedKeys) {
      assert.equal((await client.get(api+"/commands/by-key/"+key)).status(),404);
    }
    const rows = await (await fetch(firestore+"monitor_rag_commands")).json();
    assert.deepEqual(rows.documents.map(d=>d.name.split("/").pop()),[oldId]);
    assert.equal((await fetch(lock,{method:"DELETE"})).status,200);
    locked = false;
    await page.locator("#preview").click();
    await expect(page.locator("#register")).toBeEnabled({timeout:90000});
    // The full replacement suite exercises Start. Leave this release-lock
    // fixture with a registered run and no outstanding import operation.
    const registered = await post("/register",{request:req,digest:result.id},"register-after-release-01");
    assert.equal(registered.status(),202);
    let active;
    await expect.poll(async () => {
      active = await (await client.get(api+"/"+lib)).json();
      return active?.stage;
    }, {timeout:90000}).toBe("prepared");
    assert.match(active.runId,/^[0-9a-f]{32}$/);
    await fs.writeFile(out,JSON.stringify({chromium:browser.version(),blockedUploads:1,blockedCommands:failedKeys.length,
      blockedReceiptsFound:0,receiptCountWhileFrozen:rows.documents.length,oldReceipt:oldId,
      duplicateReceipt:oldId,afterRelease:{stage:active.stage,run:active.runId},cloudOperations:false},null,2));
  } finally {
    if (locked) await fetch(lock,{method:"DELETE"});
    await browser.close();
  }
}
main().catch(err=>{console.error(err);process.exitCode=1;});
