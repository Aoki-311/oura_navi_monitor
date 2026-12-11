const { test, expect } = require("@playwright/test");

const lib = { id: "lcs-product-base_1791122993584", bu: "lcs", folder: "product_base", bucket: "lcs_rag_source" };
const lib2 = { id: "lcs-product-knowledge_1779621185614", bu: "lcs", folder: "product_knowledge", bucket: "lcs_rag_source" };
const opId = "12345678-aaaa-4bbb-8ccc-123456789abc";
const fileId = "22345678-aaaa-4bbb-8ccc-123456789abc";

async function setupMutationApi(page, options = {}) {
  const api = {
    receipt: null,
    history: null,
    posts: [],
    previewPosts: [],
    gcsDeletes: [],
    createdFolders: [],
    searchResults: null,
    recentUpdates: [],
    folderGets: 0,
    folders: [{ name: "01_製品フォルダ", path: lib.folder + "/01_製品フォルダ" }],
    files: [
      { name: "資料A.pdf", path: lib.folder + "/資料A.pdf", generation: "123", size: 4096, registrationStatus: "registered", documentId: "indexed-a", docIds: ["indexed-a"] },
      { name: "未登録表.xlsx", path: lib.folder + "/未登録表.xlsx", generation: "124", size: 2048, registrationStatus: "eligible" },
      { name: "説明資料.pptx", path: lib.folder + "/説明資料.pptx", generation: "125", size: 3072, registrationStatus: "registered", documentId: "indexed-b", docIds: ["indexed-b"] },
    ],
    previewResponse: null,
    transform: x => x,
    loseAck: false,
    reject: false,
    interrupted: null,
    ...options,
  };

  await page.route("**/api/admin/materials/**", async route => {
    const req = route.request();
    const url = new URL(req.url());
    const parts = url.pathname.split("/").slice(4);
    const send = (json, status = 200) => route.fulfill({ json, status });
    const current = () => api.receipt?.state === "running" && !api.receipt.dispatch
      ? { ...api.receipt, dispatch: { state: "running", token: "attempt-1", reason: "", canResume: false } }
      : api.receipt;

    expect(url.searchParams.get("bu")).toBe("lcs");
    if (parts[0] === "libraries") {
      return send({
        libraries: [lib, lib2],
        uploadEnabled: true,
        registrationEnabled: true,
        existingRegistrationEnabled: true,
        directoryStatusEnabled: true,
        registrationBackground: true,
        mutationEnabled: true,
        mutationBackground: true,
        maxFileBytes: 31457280,
        maxFiles: 100,
      });
    }
    if (parts[0] === "recent-updates") {
      api.recentUpdatesQueries = api.recentUpdatesQueries || [];
      api.recentUpdatesQueries.push({
        bu: url.searchParams.get("bu"),
        start_date: url.searchParams.get("start_date") || "",
        end_date: url.searchParams.get("end_date") || "",
      });
      return send({ bu: "lcs", entries: api.recentUpdates });
    }
    expect(parts[0]).toBe(lib.id);
    if (parts[1] === "originals" && parts[2] === "status") {
      return send({ files: api.files, missingPaths: [], unavailablePaths: [] });
    }
    if (parts[1] === "search") {
      const q = (url.searchParams.get("q") || "").toLowerCase();
      const pool = api.searchResults || api.files.map(f => ({ ...f, folder: f.path.slice(0, f.path.lastIndexOf("/")) }));
      const matched = pool.filter(f => f.name.toLowerCase().includes(q) || f.path.toLowerCase().includes(q));
      return send({ query: q, files: matched, total: matched.length, truncated: false, complete: true });
    }
    if (parts[1] === "folders" && req.method() === "POST") {
      const body = req.postDataJSON();
      api.createdFolders.push(body);
      const created = { path: `${body.parent}/${body.name}`, name: body.name };
      api.folders = [...api.folders, created];
      return send(created);
    }
    if (parts[1] === "originals" || parts[1] === "folders") {
      api.folderGets++;
      const reqPrefix = url.searchParams.get("prefix") || lib.folder;
      const isRoot = reqPrefix === lib.folder;
      return send({
        prefix: reqPrefix,
        folders: isRoot ? api.folders : [],
        files: isRoot ? api.files : [],
        nextPageToken: "",
      });
    }
    if (parts[1] === "original-registrations") {
      return send({ receipts: [], nextPageToken: "" });
    }
    if (parts[1] === "uploads") {
      if (typeof api.onUploads === "function") return api.onUploads(req, url, parts, send);
      return send({ batches: [], nextPageToken: "" });
    }
    if (parts[1] === "delete-preview") {
      expect(req.method()).toBe("POST");
      const body = req.postDataJSON();
      api.previewPosts.push(body);
      if (api.previewResponse) return send(api.previewResponse);
      const selected = [];
      for (const p of body.paths || []) {
        const f = api.files.find(item => item.path === p);
        if (!f) continue;
        if (f.registrationStatus === "registered") {
          selected.push({
            path: f.path, name: f.name, size: f.size, generation: f.generation,
            docId: f.documentId, deleteSelection: "a".repeat(64),
            kind: "registered", deletable: true, reason: "",
          });
        } else {
          selected.push({
            path: f.path, name: f.name, size: f.size, generation: f.generation,
            kind: "gcs_only", deletable: true, reason: "",
          });
        }
      }
      return send({ files: selected, emptyFolders: [] });
    }
    if (parts[1] === "delete-unregistered") {
      expect(req.method()).toBe("POST");
      const body = req.postDataJSON();
      expect(body.confirmed).toBe(true);
      api.gcsDeletes.push(body);
      const deletedPaths = new Set((body.files || []).map(f => f.path));
      api.files = api.files.filter(f => !deletedPaths.has(f.path));
      const deletedFolders = body.emptyFolders || [];
      api.folders = api.folders.filter(f => !deletedFolders.includes(f.path));
      return send({
        deleted: (body.files || []).map(f => ({ path: f.path, name: f.path.split("/").pop(), generation: f.generation, status: "deleted" })),
        failed: [],
        deletedFolders,
      });
    }
    expect(parts[1]).toBe("mutations");
    if (req.method() === "GET") {
      if (api.reject) return send({ detail: "forbidden" }, 403);
      if (!parts[2]) {
        return send({
          operations: api.history ?? (api.receipt ? [{ ...api.receipt, fileCount: api.receipt.files.length }] : []),
          nextPageToken: "",
        });
      }
      return api.receipt ? send(api.transform(current())) : send({}, 404);
    }
    const body = req.postDataJSON();
    api.posts.push({ path: parts.slice(2).join("/"), body });
    if (parts[3] === "advance" && api.receipt.dispatch?.canResume) {
      expect(body).toEqual({ retry: false, dispatchToken: api.receipt.dispatch.token });
      api.receipt.dispatch = { state: "accepted", reason: "", token: "accepted", canResume: false };
    } else if (parts[3] === "advance") {
      expect(body).toEqual({ retry: true });
      api.receipt.state = "running";
      api.receipt.retryable = false;
      for (const f of api.receipt.files) if (f.status === "failed") { f.status = "running"; f.error = ""; }
    } else {
      expect(parts[2]).toBeUndefined();
      expect(body.confirmed).toBe(true);
      expect(body.action).toBe("delete");
      api.receipt = {
        operationId: body.operationId,
        action: "delete",
        library: lib.id,
        bu: lib.bu,
        state: "running",
        retryable: false,
        files: body.items.map(f => ({
          fileId: f.fileId, path: f.old.path, status: "running", stage: "verifying_absence", error: "",
        })),
      };
      if (api.interrupted) {
        api.receipt.state = "running";
        api.receipt.dispatch = api.interrupted;
        Object.assign(api.receipt.files[0], { status: "pending", stage: "queued" });
      }
      if (api.loseAck) { api.loseAck = false; return route.abort(); }
    }
    return send(current());
  });
  return api;
}

async function openMaterials(page) {
  await page.goto("/dashboard?page=materials");
  await page.locator('[data-material-bu="lcs"]').click();
  await expect(page.getByRole("heading", { name: lib.folder, exact: true })).toBeVisible();
}

test("edit mode selects files and folders, shows paginated 10/page delete confirmation modal, and executes mixed deletions cleanly", async ({ page }) => {
  const folderFiles = Array.from({ length: 11 }, (_, i) => ({
    path: `${lib.folder}/01_製品フォルダ/doc_${String(i + 1).padStart(2, "0")}.pdf`,
    name: `doc_${String(i + 1).padStart(2, "0")}.pdf`,
    size: 1500,
    generation: String(500 + i),
    kind: "gcs_only",
    deletable: true,
    reason: "",
  }));
  const previewResponse = {
    files: [
      { path: lib.folder + "/資料A.pdf", name: "資料A.pdf", size: 4096, generation: "123", docId: "indexed-a", deleteSelection: "a".repeat(64), kind: "registered", deletable: true, reason: "" },
      { path: lib.folder + "/未登録表.xlsx", name: "未登録表.xlsx", size: 2048, generation: "124", kind: "gcs_only", deletable: true, reason: "" },
      { path: lib.folder + "/保護済み.pdf", name: "保護済み.pdf", size: 1024, generation: "199", kind: "blocked", deletable: false, reason: "原本が保護されているため削除できません。" },
      ...folderFiles,
    ],
    emptyFolders: [],
  };
  const api = await setupMutationApi(page, { previewResponse });
  await openMaterials(page);

  // Browse mode: colored file-type badges, NO checkboxes, NO replace/delete mode bar
  await expect(page.locator("[data-material-mode]")).toHaveCount(0);
  await expect(page.locator("tbody input[type=checkbox]")).toHaveCount(0);
  await expect(page.locator(".materialFileType.is-pdf")).toHaveText("PDF");
  await expect(page.locator(".materialFileType.is-xlsx")).toHaveText("XLSX");
  await expect(page.locator(".materialFileType.is-pptx")).toHaveText("PPTX");

  // Enter Edit Mode -> checkboxes appear on folders & files
  await page.locator("[data-material-edit-toggle]").click();
  await expect(page.locator("[data-material-edit-toggle]")).toHaveText("編集を終了");
  await page.locator(`[data-material-edit-folder="${lib.folder}/01_製品フォルダ"]`).check();
  await page.locator(`[data-material-edit-file="${lib.folder}/資料A.pdf"]`).check();
  await page.locator(`[data-material-edit-file="${lib.folder}/未登録表.xlsx"]`).check();
  await expect(page.locator("[data-material-edit-bar]")).toContainText("フォルダ 1件・ファイル 2件を選択中");

  // Open Paginated Delete Confirmation Modal (14 items total -> 10 on page 1, 4 on page 2)
  await page.locator("[data-material-edit-delete]").click();
  const modal = page.locator("[data-material-delete-modal]");
  await expect(modal).toBeVisible();
  await expect(modal).toContainText("削除対象 13件");
  await expect(modal).toContainText("原本＋RAG削除 1件");
  await expect(modal).toContainText("原本のみ削除 12件");
  await expect(modal).toContainText("削除不可 1件");
  await expect(modal.locator("[data-delete-item]")).toHaveCount(10);
  await expect(modal.locator("[data-delete-modal-pager]")).toContainText("全 14 件中 1〜10 件を表示（1ページ 10 件）");

  // Navigate to page 2 inside modal
  await modal.getByRole("button", { name: "2", exact: true }).click();
  await expect(modal.locator("[data-delete-item]")).toHaveCount(4);
  await expect(modal.locator("[data-delete-modal-pager]")).toContainText("全 14 件中 11〜14 件を表示（1ページ 10 件）");

  // Cancel sends zero writes
  await modal.getByRole("button", { name: "キャンセル", exact: true }).click();
  await expect(modal).toHaveCount(0);
  expect(api.posts).toEqual([]);
  expect(api.gcsDeletes).toEqual([]);

  // Re-open and confirm (with lost acknowledgement recovery + blocking wait until complete + single final refresh)
  await page.locator("[data-material-edit-delete]").click();
  await expect(modal).toBeVisible();
  const folderGetsBefore = api.folderGets;
  api.loseAck = true;
  await modal.locator("[data-material-delete-confirm]").click();

  // Modal stays locked open showing calm blocking wait + live stage & elapsed timer while RAG deletion finishes
  await expect(modal.locator("[data-material-delete-waiting]")).toBeVisible();
  await expect(modal.locator("[data-delete-stage]")).not.toBeEmpty();
  await expect(modal.locator("[data-delete-elapsed]")).toContainText("経過");
  await expect(modal.locator("[data-material-delete-waiting]")).not.toContainText("15〜45");
  await expect(modal.locator("[data-material-delete-cancel]")).toBeDisabled();
  await expect(page.locator("[data-material-operation-state]")).toHaveCount(0);
  expect(api.folderGets).toBe(folderGetsBefore);

  // Transition RAG deletion to completed -> modal closes, folder refreshes ONCE, crisp completion banner appears
  api.files = api.files.filter(f => f.path !== lib.folder + "/資料A.pdf");
  api.receipt.state = "completed";
  api.receipt.files[0].status = "completed";
  api.receipt.files[0].stage = "completed";
  await expect(modal).toHaveCount(0, { timeout: 10000 });
  await expect(page.locator(".materialFlashNotice")).toContainText("13件の削除が完了しました。同名の新しいファイルもそのままアップロードできます。");
  expect(api.folderGets).toBe(folderGetsBefore + 1);
  expect(api.gcsDeletes.length).toBeGreaterThanOrEqual(1);
  expect(api.gcsDeletes[0].files).toHaveLength(12);
  expect(api.posts).toHaveLength(1);
  expect(api.posts[0].body.items.map(i => i.old)).toEqual([{ path: lib.folder + "/資料A.pdf", docId: "indexed-a", generation: "123" }]);

  // Partial failure -> reload -> non-duplicate heading + dismissible + retry -> completion -> dismiss
  api.receipt.files[0].status = "failed";
  api.receipt.files[0].stage = "verifying_absence";
  api.receipt.files[0].error = "検索結果の更新を待っています。";
  api.receipt.state = "failed";
  api.receipt.retryable = true;
  await openMaterials(page);
  await expect(page.locator(".materialMutations h4")).toHaveText("削除の状況");
  await expect(page.locator(".materialMutations h5")).toHaveText("削除の確認が必要です");
  await expect(page.locator("[data-material-mutation-dismiss]")).toBeVisible();
  await expect(page.locator("[data-material-operation-state]")).toContainText("検索結果の更新を待っています。");
  // Failed receipt can be dismissed cleanly without trapping the user
  await page.locator("[data-material-mutation-dismiss]").click();
  await expect(page.locator("[data-material-operation-state]")).toHaveCount(0);
  // Reload restores the failed receipt for retry -> completion -> dismiss
  await openMaterials(page);
  await page.locator("[data-material-mutation-retry]").click();
  await expect(page.locator("[data-material-operation-state]")).toHaveAttribute("data-material-operation-state", "running");
  api.receipt.state = "completed";
  api.receipt.files[0].status = "completed";
  api.receipt.files[0].stage = "completed";
  api.receipt.files[0].error = "";
  await expect(page.locator("[data-material-operation-state]")).toHaveAttribute("data-material-operation-state", "completed", { timeout: 15000 });
  await page.locator("[data-material-mutation-dismiss]").click();
  await expect(page.locator("[data-material-operation-state]")).toHaveCount(0);
});

test("delete dispatch issue shows on the active receipt and reconciles one explicit restart", async ({ page }) => {
  const reason = "開始依頼の応答が途切れました。";
  const api = await setupMutationApi(page, {
    interrupted: { state: "uncertain", reason, token: "attempt-1", canResume: false },
  });
  await openMaterials(page);
  await page.locator("[data-material-edit-toggle]").click();
  await page.locator(`[data-material-edit-file="${lib.folder}/資料A.pdf"]`).check();
  await page.locator("[data-material-edit-delete]").click();
  await page.locator("[data-material-delete-confirm]").click();

  await openMaterials(page);
  const region = page.locator("[data-material-operation-state]");
  await expect(region).toHaveAttribute("data-material-dispatch-state", "uncertain");
  await expect(region).toContainText(reason);
  const resumeBtn = region.getByRole("button", { name: "この受付から再開", exact: true });
  await expect(resumeBtn).toHaveCount(0);
  api.receipt.dispatch.canResume = true;
  await region.getByRole("button", { name: "最新の状況を確認" }).click();
  await expect(resumeBtn).toBeVisible();
  const id = api.receipt.operationId;
  await resumeBtn.evaluate(b => { b.click(); b.click(); });
  await expect(region).toHaveAttribute("data-material-dispatch-state", "accepted");
  await expect(region.locator("[data-material-mutation-resume]")).toHaveCount(0);
  api.receipt.dispatch = { state: "running", reason: "", token: "accepted", canResume: false };
  await expect(region).toHaveAttribute("data-material-dispatch-state", "running", { timeout: 15000 });
  expect(api.posts.map(p => p.path)).toEqual(["", id + "/advance"]);
});

test("an unreadable deletion receipt reports an error and access loss clears all filenames", async ({ page }) => {
  const api = await setupMutationApi(page, {
    receipt: {
      operationId: opId, action: "delete", library: lib.id, bu: lib.bu, state: "running", retryable: false,
      files: [{ fileId, path: lib.folder + "/資料A.pdf", status: "running", stage: "verifying_absence", error: "" }],
    },
    transform: r => ({ ...r, bu: "misw", state: "completed" }),
  });
  await openMaterials(page);
  await expect(page.locator(".materialMutations")).toContainText("受付の内容を確認できません");
  await expect(page.locator("[data-material-operation-state]")).toHaveCount(0);

  api.transform = r => r;
  await page.locator("[data-material-mutation-refresh]").click();
  await expect(page.locator("[data-material-operation-state]")).toContainText("資料A.pdf");

  api.reject = true;
  await expect(page.getByText("ログイン状態と資料管理の権限を確認してください。")).toBeVisible({ timeout: 15000 });
  await expect(page.getByText("資料A.pdf", { exact: false })).toHaveCount(0);
  expect(api.posts).toEqual([]);
});

test("stale completed receipts stay hidden on page load while BU-wide update history modal paginates and filters cleanly", async ({ page }) => {
  const manyFiles = Array.from({ length: 6 }, (_, i) => ({
    path: `${lib.folder}/batch_file_${i + 1}.pdf`,
    name: `batch_file_${i + 1}.pdf`,
    status: "verified",
    error: "",
  }));
  const recentUpdates = Array.from({ length: 10 }, (_, i) => ({
    id: `entry-${i + 1}`,
    updatedAt: `2026-12-${String(10 - i).padStart(2, "0")}T03:00:00Z`,
    libraryId: i % 2 === 0 ? lib.id : lib2.id,
    libraryFolder: i % 2 === 0 ? lib.folder : lib2.folder,
    action: i % 3 === 0 ? "delete" : "add",
    state: i === 1 ? "waiting" : i === 2 ? "closed" : "completed",
    actorName: i % 2 === 0 ? "青木 太郎" : "山田 花子",
    actorEmail: i % 2 === 0 ? "aoki@tc.terumo.co.jp" : "yamada@tc.terumo.co.jp",
    fileCount: i === 0 ? 6 : 1,
    files: i === 0 ? manyFiles : [{ path: `${i % 2 === 0 ? lib.folder : lib2.folder}/item_${i + 1}.pdf`, name: `item_${i + 1}.pdf`, status: i % 3 === 0 ? "deleted" : "verified", error: "" }],
  }));
  await setupMutationApi(page, {
    receipt: {
      operationId: opId, action: "delete", library: lib.id, bu: lib.bu, state: "completed", retryable: false,
      files: [{ fileId, path: lib.folder + "/old.pdf", status: "completed", stage: "completed", error: "" }],
    },
    recentUpdates,
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await openMaterials(page);

  // Stale completed receipt is NOT pinned on the main screen
  await expect(page.locator("[data-material-operation-state]")).toHaveCount(0);

  // Open BU-wide 更新履歴 popup modal (10 entries -> 8 on page 1, 2 on page 2)
  await page.locator("[data-material-updates-open]").click();
  const modal = page.locator("[data-material-updates-modal]");
  await expect(modal).toBeVisible();
  await expect(modal.locator("[data-update-entry]")).toHaveCount(8);
  await expect(modal.locator("[data-updates-modal-pager]")).toContainText("全 10 件中 1〜8 件を表示（1ページ 8 件）");

  // Expand >4 files on first entry + verify unmasked operator name & Japanese waiting/closed labels
  const firstEntry = modal.locator('[data-update-entry="entry-1"]');
  await expect(firstEntry.locator("[data-update-actor]")).toContainText("青木 太郎（aoki@tc.terumo.co.jp）");
  await expect(modal.locator('[data-update-entry="entry-2"]')).toContainText("RAG登録待ち");
  await expect(modal.locator('[data-update-entry="entry-2"] [data-update-actor]')).toContainText("山田 花子（yamada@tc.terumo.co.jp）");
  await expect(modal.locator('[data-update-entry="entry-3"]')).toContainText("終了");
  await expect(firstEntry.locator(".materialUpdateFiles li")).toHaveCount(4);
  await firstEntry.locator("[data-updates-expand]").click();
  await expect(firstEntry.locator(".materialUpdateFiles li")).toHaveCount(6);

  // Page 2 shows remaining 2 entries
  await modal.getByRole("button", { name: "2", exact: true }).click();
  await expect(modal.locator("[data-update-entry]")).toHaveCount(2);

  // Filter by action = delete (entries 1, 4, 7, 10 -> 4 items)
  await modal.locator('[data-updates-action="delete"]').click();
  await expect(modal.locator("[data-update-entry]")).toHaveCount(4);

  // Filter by library = product_knowledge (even-indexed vs odd-indexed -> entries 4, 10 -> 2 items)
  await modal.locator("[data-updates-library]").selectOption(lib2.id);
  await expect(modal.locator("[data-update-entry]")).toHaveCount(2);

  // Mobile zero horizontal overflow inside modal
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);

  await page.keyboard.press("Escape");
  await expect(modal).toHaveCount(0);
});

test("cross-folder library search, detail preview/download links, and new folder creation work end-to-end", async ({ page }) => {
  const api = await setupMutationApi(page, {
    searchResults: [
      {
        name: "深層マニュアル.pdf",
        path: `${lib.folder}/01_製品フォルダ/sub/深層マニュアル.pdf`,
        folder: `${lib.folder}/01_製品フォルダ/sub`,
        generation: "801",
        size: 5120,
        registrationStatus: "registered",
        documentId: "doc-deep",
        docIds: ["doc-deep"],
      },
      {
        name: "価格表.xlsx",
        path: `${lib.folder}/01_製品フォルダ/価格表.xlsx`,
        folder: `${lib.folder}/01_製品フォルダ`,
        generation: "802",
        size: 2048,
        registrationStatus: "eligible",
      },
    ],
  });
  await openMaterials(page);

  // Detail modal exposes inline Preview for PDF and Download for all formats
  await page.locator(`[data-material-detail-open="${lib.folder}/資料A.pdf"]`).click();
  const detailModal = page.locator("[data-material-detail-modal]");
  await expect(detailModal.locator("[data-material-preview-link]")).toHaveAttribute("href", /\/content\?bu=lcs&.*download=false/);
  await expect(detailModal.locator("[data-material-download-link]")).toHaveAttribute("href", /\/content\?bu=lcs&.*download=true/);
  await page.locator("[data-material-detail-close]").click();

  await page.locator(`[data-material-detail-open="${lib.folder}/未登録表.xlsx"]`).click();
  await expect(detailModal.locator("[data-material-preview-link]")).toHaveCount(0);
  await expect(detailModal.locator("[data-material-download-link]")).toBeVisible();
  await page.locator("[data-material-detail-close]").click();

  // Switch to cross-folder library search and find nested PDF
  await page.locator('[data-material-search-scope="library"]').click();
  await page.locator("#material-dir-search").fill("深層");
  await expect(page.locator(".materialDirectory tbody tr")).toHaveCount(1);
  await expect(page.locator(".materialSearchFolderLink")).toContainText("01_製品フォルダ/sub");
  await page.locator(".materialSearchFolderLink").click();
  await expect(page.getByRole("heading", { name: "sub", exact: true })).toBeVisible();

  // Create a new folder and navigate directly into it
  await page.locator("[data-material-new-folder-open]").click();
  const folderModal = page.locator("[data-material-new-folder-modal]");
  await expect(folderModal).toBeVisible();
  await folderModal.locator("#material-new-folder-name").fill("09_テスト資料");
  await folderModal.locator("[data-material-new-folder-submit]").click();
  await expect(folderModal).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "09_テスト資料", exact: true })).toBeVisible();
  await expect(page.locator(".materialFlashNotice")).toContainText("フォルダ「09_テスト資料」を作成しました。");
  expect(api.createdFolders).toEqual([{ parent: `${lib.folder}/01_製品フォルダ/sub`, name: "09_テスト資料" }]);
});

test("silent initial upload history never flashes completed receipts, updates modal has zero horizontal overflow with calendar filter, and cross-folder search supports RAG registration", async ({ page }) => {
  await page.setViewportSize({ width: 1920, height: 1080 });
  const oldBatchId = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
  const oldFileId = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
  const longPath = "product_knowledge/01_血糖計/06_メディセーフフィットプロIII/01_カタログ/メディセーフフィットプロIII_総合カタログ_2026年改訂版_営業配布用_非常に長いファイル名テスト.pdf";
  const api = await setupMutationApi(page, {
    searchResults: [
      {
        name: "未登録サブ資料.pdf",
        path: `${lib.folder}/01_製品フォルダ/sub/未登録サブ資料.pdf`,
        folder: `${lib.folder}/01_製品フォルダ/sub`,
        generation: "901",
        size: 4096,
        registrationStatus: "eligible",
      },
    ],
    recentUpdates: [
      {
        id: "entry-long",
        updatedAt: "2026-12-10T01:23:00Z",
        libraryId: lib2.id,
        libraryFolder: lib2.folder,
        action: "add",
        state: "completed",
        actorName: "青木 太郎",
        actorEmail: "aoki@tc.terumo.co.jp",
        fileCount: 2,
        files: [
          { path: longPath, name: longPath.split("/").pop(), status: "verified", error: "" },
          { path: "product_knowledge/07_HRジョイント関連/04_パルスオキシメーター/01_カタログ/26T264_パルスオキシメーター総合案内.pdf", name: "26T264_パルスオキシメーター総合案内.pdf", status: "verified", error: "" },
        ],
      },
    ],
    onUploads: async (_req, _url, parts, send) => {
      if (!parts[2]) {
        return send({
          batches: [{
            batchId: oldBatchId, library: lib.id, bu: lib.bu, mode: "add", prefix: lib.folder,
            state: "awaiting_confirmation", updatedAt: "2026-12-09T01:00:00Z", fileCount: 1, uploadedCount: 1,
          }],
          nextPageToken: "",
        });
      }
      if (!parts[3]) {
        return send({
          batchId: oldBatchId, library: lib.id, bu: lib.bu, mode: "add", prefix: lib.folder,
          state: "awaiting_confirmation", updatedAt: "2026-12-09T01:00:00Z",
          files: [{ fileId: oldFileId, relativePath: "old.pdf", targetPath: `${lib.folder}/old.pdf`, status: "uploaded", generation: "111", size: 100 }],
        });
      }
      if (parts[3] === "registration") {
        // Simulate real network latency between batch read and registration read.
        await new Promise(r => setTimeout(r, 150));
        return send({
          batchId: oldBatchId, library: lib.id, bu: lib.bu, state: "completed",
          files: [{ fileId: oldFileId, path: `${lib.folder}/old.pdf`, status: "verified", generation: "111", documentId: "doc-old-1" }],
          error: "", retryable: false,
        });
      }
      return send({ batches: [], nextPageToken: "" });
    },
  });

  await page.goto("/dashboard?page=materials");
  // Attach MutationObserver BEFORE selecting BU so even a 1-frame flash of .materialUploads is caught.
  await page.evaluate(() => {
    window.__sawMaterialUploads = false;
    const obs = new MutationObserver(() => {
      if (document.querySelector(".materialUploads")) window.__sawMaterialUploads = true;
    });
    obs.observe(document.body, { childList: true, subtree: true });
  });
  await page.locator('[data-material-bu="lcs"]').click();
  await expect(page.getByRole("heading", { name: lib.folder, exact: true })).toBeVisible();
  await page.waitForTimeout(300);
  expect(await page.evaluate(() => window.__sawMaterialUploads)).toBe(false);
  await expect(page.locator(".materialUploads")).toHaveCount(0);

  // Open 更新履歴 modal on 1920px wide monitor: responsive width, ZERO horizontal scrollbar, right metadata visible
  await page.locator("[data-material-updates-open]").click();
  const modal = page.locator("[data-material-updates-modal]");
  await expect(modal).toBeVisible();
  const desktopMetrics = await modal.evaluate(el => {
    const scroll = el.querySelector(".materialModalScroll");
    const actor = el.querySelector("[data-update-actor]");
    const state = el.querySelector(".materialUpdateFileState");
    const modalRect = el.getBoundingClientRect();
    const actorRect = actor.getBoundingClientRect();
    const stateRect = state.getBoundingClientRect();
    return {
      modalWidth: modalRect.width,
      overflowX: scroll.scrollWidth > scroll.clientWidth + 1,
      actorVisibleInside: actorRect.right <= modalRect.right + 1 && actorRect.width > 0,
      stateVisibleInside: stateRect.right <= modalRect.right + 1 && stateRect.width > 0,
    };
  });
  expect(desktopMetrics.modalWidth).toBeGreaterThanOrEqual(1000);
  expect(desktopMetrics.overflowX).toBe(false);
  expect(desktopMetrics.actorVisibleInside).toBe(true);
  expect(desktopMetrics.stateVisibleInside).toBe(true);

  // Calendar date picker: open popover, press Escape -> closes ONLY popover (modal stays open!)
  await modal.locator("[data-range-trigger]").click();
  const popup = modal.locator("[data-range-popup]");
  await expect(popup).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(popup).not.toBeVisible();
  await expect(modal).toBeVisible();

  // Select a single day on the calendar and apply -> requests start_date & end_date
  await modal.locator("[data-range-trigger]").click();
  const firstEnabledDay = popup.locator("[data-date]:not(:disabled)").first();
  const pickedDate = await firstEnabledDay.getAttribute("data-date");
  await firstEnabledDay.click();
  await popup.locator("[data-range-apply]").click();
  await expect.poll(() => api.recentUpdatesQueries.at(-1)).toEqual({
    bu: "lcs",
    start_date: pickedDate,
    end_date: pickedDate,
  });
  await expect(modal.locator("[data-range-trigger-label]")).toContainText(pickedDate.replaceAll("-", "/"));

  // Reset back to 全期間
  await modal.locator("[data-range-trigger]").click();
  await popup.locator('[data-range-preset="all"]').click();
  await popup.locator("[data-range-apply]").click();
  await expect.poll(() => api.recentUpdatesQueries.at(-1)).toEqual({ bu: "lcs", start_date: "", end_date: "" });

  await modal.locator("[data-material-updates-close]").click();
  await expect(modal).toHaveCount(0);

  // Cross-folder library search + Edit Mode exposes RAG registration button for subfolder eligible files
  await page.locator('[data-material-search-scope="library"]').click();
  await page.locator("#material-dir-search").fill("未登録サブ");
  await expect(page.locator(".materialDirectory tbody tr")).toHaveCount(1);
  await page.locator("[data-material-edit-toggle]").click();
  await page.locator(`[data-material-edit-file="${lib.folder}/01_製品フォルダ/sub/未登録サブ資料.pdf"]`).check();
  await expect(page.locator("[data-material-edit-register]")).toBeVisible();
});
