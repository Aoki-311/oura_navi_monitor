// Uses e2e.materials_browser_server with MONITOR_FIXTURE_JOB_STATE and a loopback emulator.
const fs = require("node:fs/promises");
const assert = require("node:assert/strict");
const {chromium, expect} = require("playwright/test");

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
  const manifest = "gs://lcs_rag_source/manifests/";
  const form = {
    old_id: "local-annual-2025", new_id: "local-annual-2026",
    old_manifest: manifest + "local-annual-2025.jsonl", new_manifest: manifest + "local-annual-2026.jsonl",
  };
  const browser = await chromium.launch({executablePath: process.env.MONITOR_CHROMIUM_EXECUTABLE});
  try {
    const page = await browser.newPage({
      baseURL: "http://127.0.0.1:" + port,
      extraHTTPHeaders: {"x-monitor-admin-email": "admin@example.invalid"},
    });
    await page.goto("/dashboard/materials");
    await page.locator("[name=library]").selectOption(library);
    for (const [key, value] of Object.entries(form)) {
      await page.locator("[name=" + key + "]").fill(value);
    }
    const results = [];
    for (const control of ["missing", "reconciling", "failed", "other-image", "cannot-run", "ready"]) {
      await fs.writeFile(stateFile, control);
      const expected = page.waitForResponse(response =>
        response.url().endsWith("/preview") && response.request().method() === "POST");
      await page.locator("#preview").click();
      const response = await expected;
      assert.equal(response.status(), control === "ready" ? 202 : 409);
      if (control === "ready") {
        await expect(page.locator("#register")).toBeEnabled({timeout: 90000});
      } else {
        await expect(page.locator("#notice")).toContainText("資料管理 Job");
        await expect(page.locator("#preview")).toBeEnabled();
      }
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
    await page.reload();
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
