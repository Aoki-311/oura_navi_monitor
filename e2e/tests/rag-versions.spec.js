const { test, expect } = require("@playwright/test");

const lib = "lcs-product-base_1791122993584";
const api = "/api/admin/rag-versions";
const input = {
  library: lib, old_id: "v25", new_id: "v26",
  old_manifest: "gs://lcs_rag_source/old.jsonl", new_manifest: "gs://lcs_rag_source/new.jsonl",
};
const preview = { id: "a".repeat(64), stage: "prepared", revision: 0, request: input };
const prepared = { ...preview, runId: "b".repeat(32) };
const catalog = [{ id: lib, bu: "lcs", folder: "product_base" }];
const idle = { runs: [], commands: [], openLibraries: [lib] };
const json = (route, payload, status = 200) => route.fulfill({
  status, contentType: "application/json", body: JSON.stringify(payload),
});

async function fill(page) {
  for (const [name, value] of Object.entries(input)) {
    if (name !== "library") await page.locator(`[name="${name}"]`).fill(value);
  }
}

test("the UI waits for preview and registration, then advances the confirmed run once", async ({ page }) => {
  const ids = ["1".repeat(32), "2".repeat(32), "3".repeat(32)];
  const commands = [];
  let current = null;
  await page.route("**/api/admin/rag-versions**", async (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname === api) return json(route, catalog);
    if (pathname === api + "/activity") return json(route, idle);
    if (pathname.includes("/commands/")) {
      const result = [preview, prepared, { ...prepared, stage: "deleting" }][ids.indexOf(pathname.split("/").at(-1))];
      if (result?.runId) current = result;
      return json(route, {state: "done", result});
    }
    if (route.request().method() === "POST") {
      commands.push({ path: pathname, body: route.request().postDataJSON(), key: route.request().headers()["x-command-key"] });
      return json(route, {commandId: ids[commands.length - 1], state: "queued"}, 202);
    }
    return json(route, current);
  });
  await page.goto("/dashboard/materials");
  await fill(page);
  await page.locator("#preview").click();
  await expect(page.locator("#register")).toBeEnabled();
  await expect(page.locator("#previewDigest")).toHaveValue(preview.id);
  await page.locator("#register").click();
  await expect(page.locator("#next")).toBeEnabled();
  await expect(page.locator("#currentDigest")).toHaveValue(preview.id);
  await expect(page.locator("#currentRunId")).toHaveValue(prepared.runId);
  await page.locator("#next").click();
  await expect(page.locator("#details")).toContainText("削除準備完了");
  expect(commands.map(row => row.path)).toEqual([api + "/preview", api + "/register", api + "/" + lib]);
  expect(commands[2].body).toEqual({action: "next", digest: prepared.id, runId: prepared.runId, stage: "prepared", revision: 0});
  expect(new Set(commands.map(row => row.key)).size).toBe(3);
});

test("a lost acknowledgement is recovered from the server after reload without submitting again", async ({ page }) => {
  const id = "4".repeat(32);
  let key, posts = 0;
  await page.route("**/api/admin/rag-versions**", async (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname === api) return json(route, catalog);
    if (pathname === api + "/activity") return json(route, idle);
    if (pathname === api + "/preview") {
      posts++;
      key = route.request().headers()["x-command-key"];
      return route.abort("failed");
    }
    if (pathname === api + "/commands/by-key/" + key) return json(route, {commandId: id, state: "done"});
    if (pathname === api + "/commands/" + id) return json(route, {state: "done", result: preview});
    return json(route, null);
  });
  await page.goto("/dashboard/materials");
  await fill(page);
  await page.locator("#preview").click();
  await expect(page.locator("#notice")).toContainText("再読込");
  await expect(page.locator("#preview")).toBeDisabled();
  const saved = await page.evaluate(() => JSON.stringify(sessionStorage));
  expect(saved).not.toContain(input.old_manifest);
  await page.reload();
  await expect(page.locator("#register")).toBeEnabled();
  await expect(page.locator("[name=old_manifest]")).toHaveValue(input.old_manifest);
  expect(posts).toBe(1);
});

test("an unavailable receipt from a different administrator never blocks the next signed-in account", async ({ page }) => {
  const id = "5".repeat(32);
  await page.addInitScript(({lib, id}) => {
    sessionStorage.setItem("monitor.ragVersion.pending." + lib, JSON.stringify({id, kind: "preview"}));
  }, {lib, id});
  let resumed = false;
  await page.route("**/api/admin/rag-versions**", async (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname === api) return json(route, catalog);
    if (pathname === api + "/activity") return json(route, idle);
    if (pathname.endsWith("/resume")) resumed = true;
    if (pathname.includes("/commands/")) return json(route, {detail: "not found"}, 404);
    return json(route, null);
  });
  await page.goto("/dashboard/materials");
  await expect(page.locator("#notice")).toContainText("現在のアカウント");
  await expect(page.locator("#preview")).toBeEnabled();
  await expect(page.locator("#register")).toBeDisabled();
  await expect(page.locator("[name=old_id]")).toHaveValue("");
  expect(await page.evaluate((lib) => sessionStorage.getItem("monitor.ragVersion.pending." + lib), lib)).toBeNull();
  expect(resumed).toBeFalsy();
});

for (const [failed, retryLabel, running] of [
  ["import_failed", "新版のインポートを再試行", "importing"],
  ["restore_failed", "旧版の復旧を再試行", "restoring"],
]) {
  test(`a fresh browser continues only the stored ${failed} import in the second library`, async ({ page }) => {
    const other = { id: "lcs-competitor_1779621411205", bu: "lcs", folder: "lcs_competitor" };
    const retryId = "6".repeat(32);
    let current = { ...prepared, request: { ...input, library: other.id }, stage: failed, revision: 5,
      ownership: {old: "legacy_registry", new: "unresolved"} };
    const submitted = [];
    await page.route("**/api/admin/rag-versions**", async route => {
      const path = new URL(route.request().url()).pathname;
      if (path === api) return json(route, [...catalog, other]);
      if (path === api + "/activity") return json(route, {commands: [], runs: [{library: other.id, stage: current.stage}]});
      if (path === api + "/" + other.id && route.request().method() === "POST") {
        submitted.push(route.request().postDataJSON());
        return json(route, {commandId: retryId}, 202);
      }
      if (path === api + "/commands/" + retryId) {
        current = {...current, stage: running, revision: 6};
        return json(route, {state: "done", result: {...current, monitoringPaused: true}});
      }
      if (path === api + "/" + other.id) return json(route, current);
      throw new Error("Unexpected endpoint: " + path);
    });
    await page.goto("/dashboard/materials");
    await expect(page.locator("[name=library]")).toHaveValue(other.id);
    await expect(page.locator("#details")).toContainText("失敗");
    await expect(page.locator("#details")).toContainText("旧台帳で確認済み（同じ旧版の復旧用）");
    await expect(page.locator("#details")).toContainText("製品未特定");
    await expect(page.locator("#register")).toBeDisabled();
    await expect(page.locator("#currentNewManifest")).toHaveValue(input.new_manifest);
    await page.getByRole("button", {name: retryLabel}).click();
    await expect(page.locator("#details")).toHaveAttribute("data-stage", running);
    await expect(page.locator("#notice")).toContainText("現在の段階は保存されています");
    expect(submitted).toEqual([{action:"next",stage:failed,digest:prepared.id,runId:prepared.runId,revision:5}]);
  });
}

test("an empty browser session finds a queued registration and wakes the same command", async ({ page }) => {
  const id = "7".repeat(32);
  let woken = 0;
  await page.route("**/api/admin/rag-versions**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === api) return json(route, catalog);
    if (path === api + "/activity") return json(route, {runs: [], commands: woken ? [] : [{library: lib, commandId: id, kind: "register"}]});
    if (path === api + "/commands/" + id + "/resume") { woken++; return json(route, {state:"queued"}); }
    if (path === api + "/commands/" + id) return json(route, woken ? {state:"done", result:prepared} : {state:"queued"});
    if (path === api + "/" + lib && route.request().method() === "GET") return json(route, woken ? prepared : null);
    throw new Error("Unexpected endpoint: " + path);
  });
  await page.goto("/dashboard/materials");
  await expect(page.locator("#notice")).toContainText("登録済みの処理は実行待ち");
  await expect(page.locator("#preview")).toBeDisabled();
  await page.locator("#reload").click();
  await expect(page.locator("#resumeCommand")).toBeEnabled();
  expect(woken).toBe(0);
  await page.locator("#resumeCommand").click();
  await expect(page.locator("#next")).toBeEnabled();
  await expect(page.locator("#currentRunId")).toHaveValue(prepared.runId);
  expect(woken).toBe(1);
});

test("multiple server receipts keep new actions locked until the current run is reconciled", async ({page}) => {
  const first = "8".repeat(32), second = "9".repeat(32);
  let poll = 0;
  const commands = [first, second].map(id => ({library: lib, commandId: id, kind: "advance"}));
  const current = {...prepared, stage: "import_failed", revision: 8};
  const writes = [];
  await page.route("**/api/admin/rag-versions**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (route.request().method() === "POST") writes.push(path);
    if (path === api) return json(route, catalog);
    if (path === api + "/activity") return json(route, {runs:[{library:lib,stage:current.stage}],commands});
    if (path === api + "/commands/" + first) {
      commands.shift();
      return json(route, {state:"done", result:{...current,stage:"deleted",revision:5}});
    }
    if (path === api + "/commands/" + second) {
      if (poll++ === 0) return json(route, {state:"running",canResume:false});
      commands.shift();
      return json(route, {state:"done",result:current});
    }
    if (path === api + "/" + lib) return json(route, current);
    throw new Error("Unexpected endpoint: " + path);
  });
  await page.goto("/dashboard/materials");
  await expect(page.locator("#notice")).toContainText("別の登録済み操作");
  await expect(page.locator("#next")).toBeDisabled();
  await page.locator("#reload").click();
  await expect(page.locator("#notice")).toContainText("Job が処理中");
  await expect(page.locator("#resumeCommand")).toBeHidden();
  await expect(page.locator("#next")).toBeDisabled();
  await page.locator("#reload").click();
  await expect(page.locator("#next")).toBeEnabled();
  await expect(page.locator("#details")).toHaveAttribute("data-stage", "import_failed");
  expect(writes).toEqual([]);
});

test("a stored run without a revision remains viewable and requests a reload before mutation", async ({page}) => {
  const snapshot = {...prepared, stage: "import_failed"};
  delete snapshot.revision;
  await page.route("**/api/admin/rag-versions**", async route => {
    expect(route.request().method()).toBe("GET");
    const path = new URL(route.request().url()).pathname;
    if (path === api) return json(route, catalog);
    if (path === api + "/activity") return json(route, {runs: [{library: lib, stage: snapshot.stage}], commands: []});
    return json(route, snapshot);
  });
  await page.goto("/dashboard/materials");
  await expect(page.locator("#details")).toContainText("画面を再読み込み");
  await expect(page.locator("#next")).toBeDisabled();
  await expect(page.locator("#restore")).toBeDisabled();
  snapshot.revision = 4;
  await page.locator("#reload").click();
  await expect(page.locator("#next")).toBeEnabled();
});
