// Uses e2e.materials_browser_server with MONITOR_FIXTURE_JOB_STATE and a loopback emulator.
const fs = require("node:fs/promises");
const assert = require("node:assert/strict");
const {chromium, expect} = require("playwright/test");
const {api, replacement, uploadForm} = require("./materials-browser-helpers.cjs");

async function main() {
  const [project, output] = process.argv.slice(2);
  const stateFile = process.env.MONITOR_FIXTURE_JOB_STATE;
  const emulator = process.env.FIRESTORE_EMULATOR_HOST;
  const port = process.env.MONITOR_LOCAL_PORT;
  assert(/^demo-monitor-materials-\d+$/.test(project));
  assert(/^127\.0\.0\.1:\d+$/.test(emulator));
  assert(/^\d+$/.test(port));
  assert(stateFile && output);

  const documents = "http://" + emulator + "/v1/projects/" + project + "/databases/(default)/documents/";
  const library = "lcs-common-knowledge_1779621304899";
  const browser = await chromium.launch({executablePath: process.env.MONITOR_CHROMIUM_EXECUTABLE});
  try {
    const page = await browser.newPage({
      baseURL: "http://127.0.0.1:" + port,
      extraHTTPHeaders: {"x-monitor-admin-email": "admin@example.invalid"},
    });
    page.setDefaultTimeout(90000);
    await page.goto("/dashboard/materials", {waitUntil:"commit"});
    await page.locator("[data-material-legacy]").click();
    const results = [];
    for (const control of ["missing", "reconciling", "failed", "other-image", "cannot-run", "ready"]) {
      await fs.writeFile(stateFile, control);
      await page.reload({waitUntil:"commit"});
      await page.locator("[data-material-legacy]").click();
      await page.locator("[name=library]").selectOption(library);
      let response;
      if (control === "ready") {
        await uploadForm(page);
        const sent = page.waitForResponse(r=>new URL(r.url()).pathname===api+"/preview");
        await page.locator("#preview").click();
        response = await sent;
        await expect(page.locator("#register")).toBeEnabled({timeout:90000});
      } else {
        await expect(page.locator("#preview")).not.toBeVisible();
        const blockedUpload = await page.request.post(api+"/"+library+"/documents/local-annual-2025/upload",{
          params:{filename:"new.pdf",version:"a".repeat(64)}, data:Buffer.from("%PDF-1.4")});
        assert.equal(blockedUpload.status(),409);
        response = await page.request.post(api+"/preview",{data:replacement(),headers:{"x-command-key":"unready-preview-"+control}});
      }
      assert.equal(response.status(), control === "ready" ? 202 : 409);
      const rows = await fetch(documents + "monitor_rag_commands");
      assert.equal(rows.status, 200);
      const commands = (await rows.json()).documents || [];
      assert.equal(commands.length, control === "ready" ? 1 : 0);
      results.push({control, httpStatus: response.status(), firestoreCommandCount: commands.length});
    }

    const close = await fetch(documents + "monitor_rag_intake/" + library, {
      method: "PATCH", headers: {"content-type": "application/json"},
      body: JSON.stringify({fields: {enabled: {booleanValue: false}}}),
    });
    assert.equal(close.status, 200);
    await page.reload({waitUntil:"commit"});
    await page.locator("[data-material-legacy]").click();
    await page.locator("[name=library]").selectOption(library);
    await expect(page.locator("#libraryTarget")).toContainText("受付は停止中");
    await expect(page.locator("#preview")).toBeDisabled();
    await fs.writeFile(output, JSON.stringify({
      chromium: browser.version(), productionWrites: false, emulatorProject: project, results,
      fixture: "real FastAPI and Firestore emulator; synthetic Cloud Run metadata and Vertex responses",
      closedLibraryPreviewDisabled: true,
    }, null, 2));
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
