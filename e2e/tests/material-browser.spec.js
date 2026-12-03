const { test, expect } = require("@playwright/test");

const libraries = {
  lcs: { id: "lcs-product-base_1791122993584", folder: "product_base", bu: "lcs", bucket: "lcs_rag_source" },
  misw: { id: "misw-product-base_1795660923957", folder: "01_Product_base", bu: "misw", bucket: "misw_rag_source" },
};

async function openBrowser(page) {
  const methods = [];
  await page.route("**/api/admin/materials/**", async route => {
    const request = route.request();
    methods.push(request.method());
    const url = new URL(request.url());
    const item = libraries[url.searchParams.get("bu")];
    const send = json => route.fulfill({ json });
    if (url.pathname.endsWith("/libraries")) return send({ libraries: [item] });
    expect(url.pathname).toContain("/" + item.id + "/");
    if (url.pathname.endsWith("/folders")) {
      return send({ prefix: item.folder, folders: [], files: [], nextPageToken: "" });
    }
    expect(url.pathname).toMatch(/\/lookup$/);
    const name = url.searchParams.get("q");
    const path = item.folder + "/" + name;
    const match = { name, path, uri: "gs://" + item.bucket + "/" + path, generation: "1", size: 17,
      docIds: ["id-" + name], indexStatus: "present", sourceStatus: "present", selectable: true };
    return send({ matches: [match], complete: true, truncated: false });
  });
  await page.goto("/dashboard?page=materials");
  await selectLibrary(page, "misw");
  return methods;
}

async function selectLibrary(page, bu) {
  await page.locator('[data-material-bu="' + bu + '"]').click();
  await page.locator('[data-material-library="' + libraries[bu].id + '"]').click();
  await expect(page.locator("[data-material-mode=replace]")).toBeVisible();
}

function file(name) {
  return { name, mimeType: "application/pdf", buffer: Buffer.from("local selection") };
}

test("each old document keeps its own replacement when adding another row or switching BU", async ({ page }) => {
  const methods = await openBrowser(page);
  await page.locator("[data-material-mode=replace]").click();
  const rows = page.locator("[data-material-pair]");
  for (const [index, name] of ["A", "B"].entries()) {
    if (index) await page.locator("[data-material-plus]").click();
    const row = rows.nth(index);
    await row.locator("[data-material-query]").fill(name + "-old.pdf");
    await row.locator("[data-material-find]").click();
    const match = row.locator("[data-material-result]").filter({ hasText: name + "-old.pdf" });
    await match.locator("[data-material-new-file]").setInputFiles(file(name + "-new.pdf"));
    await expect(match).toContainText(name + "-new.pdf");
  }
  await page.locator("[data-material-plus]").click();
  await rows.last().locator("[data-material-remove-pair]").click();
  await expect(rows).toHaveCount(2);
  await selectLibrary(page, "lcs");
  await page.locator("[data-material-mode=replace]").click();
  await expect(page.locator("[data-material-new-file]")).toHaveCount(0);
  await selectLibrary(page, "misw");
  await expect(rows.first()).toContainText("A-new.pdf");
  await expect(rows.last()).toContainText("B-new.pdf");
  expect(new Set(methods)).toEqual(new Set(["GET"]));
});

test("separate file selections build one editable local list and send no file data", async ({ page }) => {
  const methods = await openBrowser(page);
  await page.locator("[data-material-files]").setInputFiles(file("first.pdf"));
  await page.locator("[data-material-files]").setInputFiles(file("second.pdf"));
  const drafts = page.locator("[data-material-draft-file]");
  await expect(drafts).toHaveCount(2);
  await drafts.first().locator("[data-material-remove-file]").click();
  await expect(drafts).toHaveCount(1);
  await expect(drafts.first()).toContainText("second.pdf");
  expect(new Set(methods)).toEqual(new Set(["GET"]));
});
