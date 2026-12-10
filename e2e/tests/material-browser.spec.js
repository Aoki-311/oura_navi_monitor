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
  await expect(page.getByRole("heading", {name:libraries[bu].folder, exact:true})).toBeVisible();
}

function file(name) {
  return { name, mimeType: "application/pdf", buffer: Buffer.from("%PDF-1.4\nlocal selection\n%%EOF\n") };
}

test("browse mode shows file-type badges without checkboxes or replace mode, and preserves local upload drafts across BU switches", async ({ page }) => {
  const methods = [];
  await page.route("**/api/admin/materials/**", async route => {
    const request = route.request();
    methods.push(request.method());
    const url = new URL(request.url());
    const item = libraries[url.searchParams.get("bu")];
    if (url.pathname.endsWith("/libraries")) return route.fulfill({ json: { libraries: [item] } });
    expect(url.pathname).toMatch(/\/folders$/);
    return route.fulfill({
      json: {
        prefix: item.folder,
        folders: [{ name: "01_製品", path: item.folder + "/01_製品" }],
        files: [
          { name: "spec.pdf", path: item.folder + "/spec.pdf", size: 1024 },
          { name: "sheet.xlsx", path: item.folder + "/sheet.xlsx", size: 2048 },
          { name: "deck.pptx", path: item.folder + "/deck.pptx", size: 3072 },
        ],
        nextPageToken: "",
      },
    });
  });
  await page.goto("/dashboard?page=materials");
  await selectLibrary(page, "misw");
  await expect(page.locator("[data-material-mode]")).toHaveCount(0);
  await expect(page.locator("tbody input[type=checkbox]")).toHaveCount(0);
  await expect(page.locator(".materialFileType.is-pdf")).toHaveText("PDF");
  await expect(page.locator(".materialFileType.is-xlsx")).toHaveText("XLSX");
  await expect(page.locator(".materialFileType.is-pptx")).toHaveText("PPTX");
  await page.locator("[data-material-files]").setInputFiles(file("A-new.pdf"));
  await expect(page.locator("[data-material-draft-file]")).toContainText("A-new.pdf");
  await selectLibrary(page, "lcs");
  await expect(page.locator("[data-material-draft-file]")).toHaveCount(0);
  await selectLibrary(page, "misw");
  await expect(page.locator("[data-material-draft-file]")).toContainText("A-new.pdf");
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

async function installUploadApi(page) {
  const { createHash } = require("node:crypto");
  const batches = new Map();
  const attempted = [];
  const unexpected = [];
  let retryFails = true;
  const snapshot = batch => {
    const uploaded = batch.files.filter(item => item.status === "uploaded").length;
    const included = batch.files.filter(item => item.status !== "excluded").length;
    batch.state = included === 0 ? "closed" : uploaded === included ? "awaiting_confirmation"
      : batch.files.some(item => item.status === "failed") ? "partial" : "uploading";
    return batch;
  };
  await page.route("**/api/admin/materials/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const lib = libraries[url.searchParams.get("bu")];
    const reply = (json, status = 200) => route.fulfill({ status, json });
    const parts = url.pathname.split("/").slice(4);
    if (request.method() === "GET" && parts[0] === "libraries") {
      return reply({ libraries: [lib], uploadEnabled: true, maxFileBytes: 31457280, maxFiles: 100 });
    }
    if (lib && parts[0] === lib.id) {
      if (parts[1] === "folders" && request.method() === "GET") {
        return reply({ prefix: lib.folder, folders: [], files: [], nextPageToken: "" });
      }
      if (parts[1] === "uploads") {
        const batch = batches.get(parts[2]);
        if (request.method() === "POST" && !parts[2]) {
          const data = request.postDataJSON();
          const created = { ...data, library: lib.id, bu: lib.bu, updatedAt: "2026-12-03T12:00:00Z",
            files: data.files.map(item => ({ ...item, targetPath: data.prefix + "/" + item.relativePath, status: "pending" })) };
          batches.set(data.batchId, created);
          return reply(snapshot(created));
        }
        if (request.method() === "GET" && !parts[2]) {
          return reply({ batches: Array.from(batches.values()).filter(b => b.library === lib.id).map(b => ({
            batchId: b.batchId, library: b.library, bu: b.bu, mode: b.mode, prefix: b.prefix,
            updatedAt: b.updatedAt, state: b.state, fileCount: b.files.length,
            uploadedCount: b.files.filter(f => f.status === "uploaded").length,
          })) });
        }
        if (batch?.library === lib.id && request.method() === "GET" && !parts[3]) return reply(snapshot(batch));
        if (batch?.library === lib.id && request.method() === "POST" && parts[3] === "files" && parts[5] === "exclude") {
          const item = batch.files.find(f => f.fileId === parts[4]);
          expect(item.canExclude).toBe(true);
          Object.assign(item, { status: "excluded", canExclude: false });
          return reply(snapshot(batch));
        }
        if (batch?.library === lib.id && request.method() === "PUT" && parts[3] === "files") {
          const item = batch.files.find(f => f.fileId === parts[4]);
          const bytes = request.postDataBuffer();
          expect(bytes.length).toBe(item.size);
          expect(createHash("sha256").update(bytes).digest("hex")).toBe(item.sha256);
          attempted.push(item.relativePath);
          if (item.relativePath === "taken.pdf") {
            Object.assign(item, { status: "failed", canExclude: true, error: "保存先に同名のファイルがあります。" });
            snapshot(batch);
            return reply({ detail: item.error }, 409);
          }
          if (retryFails && item.relativePath === "retry.pdf") {
            retryFails = false;
            item.error = "一時的に保存できませんでした。";
            item.status = "failed";
            snapshot(batch);
            return reply({ detail: item.error }, 503);
          }
          Object.assign(item, { status: "uploaded", uri: "gs://" + lib.bucket + "/" + item.targetPath, generation: "123" });
          delete item.error;
          return reply(snapshot(batch));
        }
      }
    }
    unexpected.push(request.method() + " " + url.pathname);
    return reply({ detail: "Unexpected request in materials browser test" }, 404);
  });
  return { batches, attempted, unexpected };
}

test("failed file can resume after reload without resending the other file or entering RAG registration", async ({ page }) => {
  const api = await installUploadApi(page);
  await page.goto("/dashboard?page=materials");
  await selectLibrary(page, "misw");
  const files = page.locator("[data-material-files]");
  const good = file("ready.pdf");
  const retry = file("retry.pdf");
  await files.setInputFiles(good);
  await files.setInputFiles(retry);
  await page.locator("[data-material-upload-start]").click();
  const row = status => page.locator('[data-material-batch-item][data-upload-status="' + status + '"]');
  await expect(row("uploaded")).toContainText("ready.pdf");
  await expect(row("failed")).toContainText("retry.pdf");
  expect(api.attempted.filter(path => path === "ready.pdf")).toHaveLength(1);

  await page.reload();
  await selectLibrary(page, "lcs");
  await expect(page.locator("[data-material-batch-item]")).toHaveCount(0);
  await selectLibrary(page, "misw");
  await expect(row("failed")).toContainText("retry.pdf");
  const replacementInput = row("failed").locator("[data-material-reselect]");
  await replacementInput.setInputFiles({ ...retry, buffer: Buffer.from("%PDF-1.4\nwrong selection\n%%EOF\n") });
  await expect(row("failed")).toContainText("最初に選んだファイルと内容が異なります。");
  await replacementInput.setInputFiles(retry);
  await expect(page.locator("[data-material-await-rag]")).toContainText("2件のアップロードが完了しました");
  await expect(row("uploaded")).toHaveCount(2);
  expect(api.attempted.filter(path => path === "ready.pdf")).toHaveLength(1);
  expect(api.attempted.filter(path => path === "retry.pdf")).toHaveLength(2);
  expect(api.batches.size).toBe(1);
  expect(api.unexpected).toEqual([]);
});

test("a permanent collision stays visible and only the explicitly retained uploads reach RAG confirmation", async ({ page }) => {
  const api = await installUploadApi(page);
  await page.goto("/dashboard?page=materials");
  await selectLibrary(page, "misw");
  await page.locator("[data-material-files]").setInputFiles([file("ready.pdf"), file("taken.pdf")]);
  await page.locator("[data-material-upload-start]").click();
  const conflict = page.locator("[data-material-batch-item]").filter({ hasText: "taken.pdf" });
  await expect(conflict).toContainText("保存先に同名のファイルがあります。");
  await conflict.locator("[data-material-exclude]").click();
  await conflict.locator("[data-material-exclude-cancel]").click();
  await expect(conflict).toHaveAttribute("data-upload-status", "failed");
  await expect(page.locator("[data-material-await-rag]")).toHaveCount(0);
  await conflict.locator("[data-material-exclude]").click();
  await conflict.locator("[data-material-exclude-confirm]").click();
  await expect(conflict).toHaveAttribute("data-upload-status", "excluded");
  await expect(page.locator("[data-material-await-rag]")).toContainText("1件のアップロードが完了しました");
  expect(api.attempted.sort()).toEqual(["ready.pdf", "taken.pdf"]);
  expect(api.unexpected).toEqual([]);
});

test("Japan midnight preserves the selected library and an upload in progress", async ({ page }) => {
  const api = await installUploadApi(page);
  await page.clock.setFixedTime(new Date("2026-12-03T23:58:00+09:00"));
  let markStarted;
  let finish;
  const started = new Promise(resolve => { markStarted = resolve; });
  const hold = new Promise(resolve => { finish = resolve; });
  await page.route("**/uploads/*/files/*?bu=misw", async route => {
    markStarted();
    await hold;
    return route.fallback();
  });
  await page.goto("/dashboard?page=materials");
  await selectLibrary(page, "misw");
  await page.locator("[data-material-files]").setInputFiles(file("overnight.pdf"));
  await page.locator("[data-material-upload-start]").click();
  try {
    await started;
    await page.clock.setFixedTime(new Date("2026-12-04T00:01:00+09:00"));
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(page.locator('[data-material-bu="misw"]')).toHaveAttribute("aria-pressed", "true");
    await expect(page.locator('[data-material-batch-item][data-upload-status="sending"]')).toContainText("overnight.pdf");
  } finally {
    finish();
  }
  await expect(page.locator("[data-material-await-rag]")).toContainText("1件のアップロードが完了しました");
  expect(api.attempted).toEqual(["overnight.pdf"]);
});

test("a mixed release lists folders without offering actions on a shared receipt", async ({ page }) => {
  const reason = "現在、資料管理画面を切り替えています。この画面ではフォルダを閲覧できます。";
  const files = ["例.pdf"];
  const operations = [];
  await page.route("**/api/admin/materials/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    operations.push(url.pathname);
    const lib = libraries.misw;
    if (url.pathname.endsWith("/libraries")) return route.fulfill({json: {
      libraries: [lib], maxFiles: 10, maxFileBytes: 1024, registrationReadOnlyReason: reason,
      directoryStatusEnabled: true, existingRegistrationEnabled: false, uploadEnabled: false, mutationEnabled: false,
    }});
    expect(url.pathname).toMatch(/\/originals$/);
    return route.fulfill({json: {prefix: lib.folder, folders: [], files: files.map(name => ({
      path: lib.folder + "/" + name, name, generation: "1", size: 20, registrationStatus: "eligible"
    })), nextPageToken: ""}});
  });
  await page.goto("/dashboard?page=materials");
  await selectLibrary(page, "misw");
  await expect(page.locator("[data-material-read-only]")).toHaveText(reason);
  await expect(page.getByText(files[0], {exact: true})).toBeVisible();
  await expect(page.locator("[data-material-mode], [data-select-files], [data-material-original], [data-material-original-review]")).toHaveCount(0);
  expect(operations.every(path => path.endsWith("/libraries") || path.endsWith("/originals"))).toBeTruthy();
});

test("v2 layout uses two-tier BU/library nav, clean folders, unified statuses, orange attention rows, detail modal, 20/page pagination, and drag-and-drop", async ({ page }) => {
  const api = await installUploadApi(page);
  const longName = "260828_HRJ_TypeV切替・C217物量対応_MR説明会資料(配信用)_非常に長いファイル名テスト.pdf";
  const extraFiles = Array.from({ length: 20 }, (_, i) => ({
    name: `参考資料_${String(i + 1).padStart(2, "0")}.pdf`,
    path: libraries.misw.folder + `/参考資料_${String(i + 1).padStart(2, "0")}.pdf`,
    generation: String(200 + i),
    size: 300000,
    registrationStatus: "registered",
    documentId: "doc-extra-" + i,
    docIds: ["doc-extra-" + i],
  }));
  const files = [
    { name: longName, path: libraries.misw.folder + "/" + longName, generation: "101", size: 1030000, registrationStatus: "review", reasonCode: "unknown_generation", documentId: "doc-1", docIds: ["doc-1"], reason: "文書IDは見つかりましたが、登録時のGCSバージョンを確認できません。" },
    { name: "未登録マニュアル.pdf", path: libraries.misw.folder + "/未登録マニュアル.pdf", generation: "102", size: 204800, registrationStatus: "eligible" },
    { name: "暗号化エラー資料.pdf", path: libraries.misw.folder + "/暗号化エラー資料.pdf", generation: "103", size: 512000, registrationStatus: "failed", reasonCode: "parse_failure", reason: "PDFを読み取れませんでした。暗号化やパスワード保護の有無を確認してください。" },
    ...extraFiles,
  ];
  await page.route("**/api/admin/materials/**", async route => {
    const url = new URL(route.request().url());
    const lib = libraries[url.searchParams.get("bu")];
    if (url.pathname.endsWith("/libraries")) {
      return route.fulfill({ json: { libraries: [lib], uploadEnabled: true, existingRegistrationEnabled: true, directoryStatusEnabled: true, maxFileBytes: 31457280, maxFiles: 100 } });
    }
    if (url.pathname.endsWith("/originals")) {
      return route.fulfill({ json: { prefix: lib.folder, folders: [{ name: "01_メディセーフフィット", path: lib.folder + "/01_メディセーフフィット" }], files, nextPageToken: "" } });
    }
    if (url.pathname.endsWith("/original-registrations")) {
      return route.fulfill({ json: { receipts: [], nextPageToken: "" } });
    }
    if (url.pathname.endsWith("/recent-updates")) {
      return route.fulfill({ json: { bu: "misw", entries: [] } });
    }
    return route.fallback();
  });
  await page.goto("/dashboard?page=materials");
  await page.locator('[data-material-bu="misw"]').click();
  await expect(page.getByRole("heading", { name: libraries.misw.folder, exact: true })).toBeVisible();

  // Two-tier nav, no left sidebar, no technical info toggle, no checkboxes in browse mode, file-type badges visible
  await expect(page.locator(".materialBrowserSide, [data-material-tech], [data-material-mode]")).toHaveCount(0);
  await expect(page.locator("tbody input[type=checkbox]")).toHaveCount(0);
  await expect(page.locator(".materialFileType.is-pdf").first()).toHaveText("PDF");
  await expect(page.locator("[data-material-updates-open]")).toBeVisible();
  await expect(page.locator("[data-material-edit-toggle]")).toHaveText("編集");
  await expect(page.locator(".materialNavCard [data-material-library]")).toHaveText(libraries.misw.folder);
  await expect(page.locator(".materialFolderRow")).toContainText("01_メディセーフフィット");

  // 20 items per page pagination (1 folder + 23 files = 24 total -> page 1 has 20, page 2 has 4)
  await expect(page.locator("tbody tr")).toHaveCount(20);
  await expect(page.locator("[data-material-pager]")).toContainText("全 24 件中 1〜20 件を表示");
  await page.getByRole("button", { name: "2", exact: true }).click();
  await expect(page.locator("tbody tr")).toHaveCount(4);
  await expect(page.locator("[data-material-pager]")).toContainText("全 24 件中 21〜24 件を表示");
  await page.getByRole("button", { name: "1", exact: true }).click();

  // Legacy doc displays unified 登録済み (not attention); true anomaly displays orange border + 未登録 + 要確認
  const legacyRow = page.locator("tr", { hasText: longName });
  await expect(legacyRow).toContainText("登録済み");
  await expect(legacyRow).not.toHaveClass(/is-attention/);

  const errRow = page.locator("tr", { hasText: "暗号化エラー資料.pdf" });
  await expect(errRow).toHaveClass(/is-attention/);
  await expect(errRow).toContainText("未登録");
  await expect(errRow).toContainText("要確認");

  // Detail modal displays error reason and collapsed GCSバージョン
  await errRow.locator("[data-material-detail-open]").click();
  const modal = page.locator("[data-material-detail-modal]");
  await expect(modal).toBeVisible();
  await expect(modal).toContainText("PDFを読み取れませんでした");
  await modal.locator("summary").click();
  await expect(modal).toContainText("GCSバージョン：103");
  await page.keyboard.press("Escape");
  await expect(modal).toHaveCount(0);

  // Long filename does NOT overlap the status badge cell
  const overlap = await legacyRow.evaluate(tr => {
    const nameEl = tr.querySelector(".originalFileName");
    const statusEl = tr.querySelector(".materialStatusCell");
    const n = nameEl.getBoundingClientRect();
    const s = statusEl.getBoundingClientRect();
    return n.right > s.left + 1;
  });
  expect(overlap).toBe(false);

  // In-folder status filter (すべて / 未登録 / 登録済み) & search
  await page.locator('[data-material-filter-status="unregistered"]').click();
  await expect(page.locator("tbody tr")).toHaveCount(2); // only the 2 unregistered files (folders hidden while status-filtered)
  await page.locator('[data-material-filter-status="all"]').click();
  await page.locator("[data-material-filter-query]").fill("未登録マニュアル");
  await expect(page.locator("tbody tr")).toHaveCount(1);
  await expect(page.locator("tbody tr")).toContainText("未登録マニュアル.pdf");
  await page.locator("[data-material-filter-query]").fill("");

  // Drag-and-drop file onto drop bar & file table + clear all + upload
  await page.locator(".materialDropBar[data-material-dropzone]").evaluate(zone => {
    const dt = new DataTransfer();
    dt.items.add(new File(["%PDF-1.4\ndropped\n%%EOF\n"], "dropped-guide.pdf", { type: "application/pdf" }));
    zone.dispatchEvent(new DragEvent("dragenter", { bubbles: true, cancelable: true, dataTransfer: dt }));
    zone.dispatchEvent(new DragEvent("dragover", { bubbles: true, cancelable: true, dataTransfer: dt }));
    zone.dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: dt }));
  });
  await expect(page.locator("[data-material-draft-file]")).toContainText("dropped-guide.pdf");
  await page.locator(".materialDirectory[data-material-dropzone]").evaluate(zone => {
    const dt = new DataTransfer();
    dt.items.add(new File(["%PDF-1.4\nsecond\n%%EOF\n"], "table-dropped.pdf", { type: "application/pdf" }));
    zone.dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: dt }));
  });
  await expect(page.locator("[data-material-draft-file]")).toHaveCount(2);
  await page.locator("[data-material-clear-draft]").click();
  await expect(page.locator("[data-material-draft-file]")).toHaveCount(0);

  await page.locator(".materialDropBar[data-material-dropzone]").evaluate(zone => {
    const dt = new DataTransfer();
    dt.items.add(new File(["%PDF-1.4\ndropped\n%%EOF\n"], "dropped-guide.pdf", { type: "application/pdf" }));
    zone.dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: dt }));
  });
  await page.locator("[data-material-upload-start]").click();
  await expect(page.locator("[data-material-await-rag]")).toContainText("1件のアップロードが完了しました");
  await expect(page.locator(".materialStepper .materialStep")).toHaveCount(3);
  expect(api.attempted).toEqual(["dropped-guide.pdf"]);
});
