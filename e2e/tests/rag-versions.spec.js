const { test, expect } = require("@playwright/test");

const lib = "misw-product-base_1795660923957";
const api = "/api/admin/rag-versions";
const input = {
  library: lib, old_id: "v25", new_id: "v26",
  old_manifest: "gs://misw_rag_source/old.jsonl", new_manifest: "gs://misw_rag_source/new.jsonl",
};
const preview = { id: "a".repeat(64), stage: "prepared", request: input };
const prepared = { ...preview, runId: "b".repeat(32) };
const catalog = [{ id: lib, bu: "misw", folder: "01_Product_base" }];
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
  await page.route("**/api/admin/rag-versions**", async (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname === api) return json(route, catalog);
    if (pathname.includes("/commands/")) {
      const result = [preview, prepared, { ...prepared, stage: "deleting" }][ids.indexOf(pathname.split("/").at(-1))];
      return json(route, {state: "done", result});
    }
    if (route.request().method() === "POST") {
      commands.push({ path: pathname, body: route.request().postDataJSON(), key: route.request().headers()["x-command-key"] });
      return json(route, {commandId: ids[commands.length - 1], state: "queued"}, 202);
    }
    return json(route, null);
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
  expect(commands[2].body).toEqual({action: "next", digest: prepared.id, runId: prepared.runId, stage: "prepared"});
  expect(new Set(commands.map(row => row.key)).size).toBe(3);
});

test("a lost acknowledgement is recovered from the server after reload without submitting again", async ({ page }) => {
  const id = "4".repeat(32);
  let key, posts = 0;
  await page.route("**/api/admin/rag-versions**", async (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname === api) return json(route, catalog);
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
