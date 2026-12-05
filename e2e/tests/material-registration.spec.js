const { test, expect } = require("@playwright/test");

const lib = { id: "misw-product-base_1795660923957", bu: "misw", folder: "01_Product_base", bucket: "misw_rag_source" };
const upload = { batchId: "selected-batch", library: lib.id, bu: lib.bu, mode: "add", prefix: lib.folder,
  state: "awaiting_confirmation", files: ["新版.pdf", "旧A.pdf"].map((name, i) =>
    ({ fileId: "file-" + i, relativePath: name, targetPath: lib.folder + "/" + name, generation:String(101 + i), status: "uploaded" })) };
const blockedReason = "同じ引用先が別の資料に登録されています。";
const header = '[data-material-registration-state]';

async function open(page) {
  await page.goto("/dashboard?page=materials");
  await page.locator('[data-material-bu="misw"]').click();
  await page.locator('[data-material-library="' + lib.id + '"]').click();
}

async function registrationApi(page, options = {}) {
  const api = { state: "not_started", background: false, enabled: true, blocked: ["file-1"],
    retryable: false, error: "", writes: [], reads: 0, folderReads: 0, directoryChecks: [], denied: false, ...options };
  const status = () => ({ batchId: upload.batchId, bu: lib.bu, library: lib.id, state: api.state,
    error: api.error, retryable: api.retryable,
    ...(["preparing", "importing", "verifying"].includes(api.state) && api.background
      ? {dispatch: api.dispatch || {state:"running", reason:"", canResume:false, token:"started-1"}} : {}),
    files: upload.files.map(f => {
      const blocked = api.blocked.includes(f.fileId);
      const prepared = ["importing", "verifying", "failed"].includes(api.state);
      return { fileId: f.fileId, path: f.targetPath, status: blocked ? "blocked"
        : api.state === "completed" ? "verified" : prepared ? "prepared" : "pending", error: blocked ? blockedReason : "" };
    }) });
  await page.route("**/api/admin/materials/**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const reply = (json, code = 200) => route.fulfill({ json, status: code });
    const parts = url.pathname.split("/").slice(4);
    expect(url.searchParams.get("bu")).toBe("misw");
    if (parts[0] === "libraries") return reply({ libraries: [lib], uploadEnabled: true, registrationEnabled: api.enabled,
      registrationBackground: api.background, existingRegistrationEnabled: api.showOriginals === true, maxFileBytes: 31457280, maxFiles: 100 });
    expect(parts[0]).toBe(lib.id);
    if (parts[1] === "folders") {
      api.folderReads++;
      return reply({ prefix: lib.folder, folders: [], files: [], nextPageToken: "" });
    }
    if (api.showOriginals && parts[1] === "original-registrations") return reply({receipts:[], nextPageToken:""});
    if (api.showOriginals && parts[1] === "originals") {
      const file = upload.files[0];
      const row = {name:file.relativePath, path:file.targetPath, generation:file.generation, size:80,
        documentId:"selected-document", registrationStatus:api.state === "completed" ? "registered" : "waiting"};
      if (parts[2] === "status") {
        expect(request.method()).toBe("POST");
        const query = request.postDataJSON();
        expect(query).toEqual({prefix:lib.folder, files:[{path:row.path, generation:row.generation}]});
        api.directoryChecks.push(query);
        return reply({files:[row], missingPaths:[]});
      }
      api.folderReads++;
      return reply({prefix:lib.folder, folders:[], files:[row], nextPageToken:""});
    }
    expect(parts[1]).toBe("uploads");
    if (!parts[2]) return reply({ batches: [{ ...upload, fileCount: 2, uploadedCount: 2 }], nextPageToken: "" });
    expect(parts[2]).toBe(upload.batchId);
    if (!parts[3]) return reply(upload);
    expect(parts[3]).toBe("registration");
    if (request.method() === "GET") {
      api.reads++;
      if (api.denied) return reply({ detail: "forbidden" }, 403);
      if (api.nextRead) {
        const next = api.nextRead;
        delete api.nextRead;
        return next(route, status());
      }
    } else {
      expect(request.method()).toBe("POST");
      const body = request.postDataJSON();
      api.writes.push({ action: parts[4] || "confirm", body });
      if (!parts[4]) {
        expect(body).toEqual({ confirm: true, fileIds: upload.files.filter(f => !api.blocked.includes(f.fileId)).map(f => f.fileId) });
        api.state = "preparing";
        if (api.loseAck) { api.loseAck = false; return route.abort(); }
      } else {
        expect(parts[4]).toBe("advance");
        if (api.dispatch?.canResume) {
          expect(body).toEqual({retry:false, dispatchToken:api.dispatch.token});
          api.dispatch = {state:"accepted", reason:"", canResume:false, token:"approved-2"};
          if (api.loseResumeAck) { api.loseResumeAck = false; return route.abort(); }
        } else if (api.state === "failed") {
          expect(body.retry).toBe(true);
          api.state = "verifying"; api.error = ""; api.retryable = false;
        } else {
          expect(body.retry).toBe(false);
          api.state = ({ preparing: "importing", importing: "verifying", verifying: "completed" })[api.state];
        }
      }
    }
    return reply(api.transform ? api.transform(status()) : status());
  });
  return api;
}

test("background registration confirms only eligible files and completes only after search verification", async ({ page }) => {
  const api = await registrationApi(page, { background: true });
  await open(page);
  await expect(page.locator("[data-material-mode=replace], [data-material-mode=delete]")).toHaveCount(0);
  await expect(page.getByText("Cloud Storage に2件のファイルを保存しました。")).toBeVisible();
  const region = page.locator(header);
  await expect(region).toContainText("アップロードした2件のうち、1件をRAG検索用に登録しますか？");
  await expect(page.locator('[data-material-registration-file="file-1"]')).toContainText(blockedReason);
  for (const width of [320, 390]) {
    await page.setViewportSize({width, height:800});
    const bounds = await region.evaluate(section => {
      const panel = section.closest(".panel").getBoundingClientRect();
      return [section, ...section.querySelectorAll("strong,p,button")].every(el => {
        const rect = el.getBoundingClientRect();
        return rect.left >= panel.left && rect.right <= panel.right + 1 && rect.right <= innerWidth;
      });
    });
    expect(bounds).toBe(true);
  }
  expect(api.writes).toEqual([]);
  await region.getByRole("button", { name: "RAG検索に登録する", exact: true }).click();
  await expect(region).toHaveAttribute("data-material-registration-state", "preparing");
  api.state = "importing";
  await expect(region).toHaveAttribute("data-material-registration-state", "importing", { timeout: 15000 });
  await page.reload();
  await page.locator('[data-material-bu="misw"]').click();
  await page.locator('[data-material-library="' + lib.id + '"]').click();
  await expect(region).toHaveAttribute("data-material-registration-state", "importing");
  api.state = "verifying";
  await expect(region).toContainText("0件を検索結果で確認済み", { timeout: 15000 });
  await expect(region).not.toContainText("登録が完了しました");
  api.state = "completed";
  await expect(region).toContainText("1件の登録が完了しました", { timeout: 15000 });
  await expect(page.locator('[data-material-registration-file="file-0"]')).toContainText("RAG検索で確認済み");
  expect(api.writes).toEqual([{ action: "confirm", body: { confirm: true, fileIds: ["file-0"] } }]);
});

test("a registration launch failure stays visible on reopening, and resuming the receipt only starts it once", async ({page}) => {
  const reason = "処理を開始する権限がありません。管理者に連絡してください。";
  const api = await registrationApi(page, {background:true, dispatch:{state:"failed", canResume:true, token:"first", reason}});
  await open(page);
  await page.locator("[data-material-register]").click();
  await open(page);
  const region=page.locator(header);
  await expect(region).toHaveAttribute("data-material-dispatch-state","failed");
  await expect(region).toContainText(reason);
  const resume=region.getByRole("button",{name:"この受付から再開",exact:true});
  await expect(resume).toBeVisible();
  api.loseResumeAck=true;
  await resume.evaluate(b=>{b.click();b.click();});
  await expect(region).toHaveAttribute("data-material-dispatch-state","accepted");
  await expect(region).toContainText("処理の開始を待っています");
  await expect(region.locator("[data-material-register-resume]")).toHaveCount(0);
  api.dispatch={state:"running", canResume:false, token:"approved-2", reason:""};
  await expect(region).toHaveAttribute("data-material-dispatch-state","running",{timeout:15000});
  await expect(region).toContainText("原本を照合し");
  api.dispatch={state:"failed",reasonCode:"worker_stopped",canResume:true,token:"approved-2",reason:"保存した進捗から再開できます。"};
  await expect(region).toContainText("処理が途中で止まりました",{timeout:15000});
  await expect(region).not.toContainText("処理を開始できませんでした");
  expect(api.writes.map(x=>x.action)).toEqual(["confirm","advance"]);
});

test("all blocked files and a disabled registration feature keep registration closed", async ({ page }) => {
  const api = await registrationApi(page, { blocked: ["file-0", "file-1"] });
  await open(page);
  await expect(page.locator(header)).toContainText("この受付に登録できる資料はありません");
  await expect(page.locator("[data-material-register]")).toHaveCount(0);
  const reads = api.reads;
  api.enabled = false;
  await open(page);
  await expect(page.locator("[data-material-await-rag]")).toContainText("この環境では現在、RAG検索への登録を受け付けていません。");
  await expect(page.locator("[data-material-register]")).toHaveCount(0);
  expect(api.reads).toBe(reads);
  expect(api.writes).toEqual([]);
});

test("a lost registration response is recovered by GET and explicit resume does not repeat consent", async ({ page }) => {
  const api = await registrationApi(page, { loseAck: true });
  await open(page);
  await page.locator("[data-material-register]").click();
  await expect(page.locator("[data-material-register-resume]")).toBeVisible();
  expect(api.writes.map(x => x.action)).toEqual(["confirm"]);
  await page.locator("[data-material-register-resume]").click();
  await expect(page.locator(header)).toHaveAttribute("data-material-registration-state", "completed", { timeout: 25000 });
  expect(api.writes.map(x => x.action)).toEqual(["confirm", "advance", "advance", "advance"]);
});

test("a failed batch shows the reason, retries once on request, and clears on access loss", async ({ page }) => {
  const api = await registrationApi(page, { background: true, state: "failed", error: "登録先が一時的に応答していません。", retryable: true });
  await open(page);
  await expect(page.locator(header)).toContainText(api.error);
  expect(api.writes).toEqual([]);
  await page.locator("[data-material-register-retry]").click();
  await expect(page.locator(header)).toHaveAttribute("data-material-registration-state", "verifying");
  api.denied = true;
  await expect(page.getByText("ログイン状態と資料管理の権限を確認してください。")).toBeVisible({ timeout: 15000 });
  await expect(page.getByText("新版.pdf", { exact: true })).toHaveCount(0);
  expect(api.writes).toEqual([{ action: "advance", body: { retry: true } }]);
});

test("rejects another BU's status and refuses to display completion for unverified files", async ({ page }) => {
  const api = await registrationApi(page, { transform: receipt => ({ ...receipt, bu: "lcs" }) });
  await open(page);
  const area = page.locator(header);
  await expect(area).toContainText("登録状況を確認してください");
  await expect(area.locator("[data-material-register]")).toHaveCount(0);
  api.transform = receipt => ({ ...receipt, state: "completed" });
  await area.locator("[data-material-register-refresh]").click();
  await expect(area).not.toContainText("登録が完了しました");
  await expect(area.locator("[data-material-register-refresh]")).toBeVisible();
  delete api.transform;
  await area.locator("[data-material-register-refresh]").click();
  await expect(area.locator("[data-material-register]")).toBeVisible();
  expect(api.writes).toEqual([]);
});

for (const oldResponse of ["old progress", "old error"]) {
  test(`an older background read cannot cover completed registration (${oldResponse})`, async ({page}) => {
    const api = await registrationApi(page, {background:true, state:"verifying", showOriginals:true});
    await open(page);
    const panel = page.locator(header);
    await expect(panel).toHaveAttribute("data-material-registration-state", "verifying");
    const row = page.locator(`tr[data-material-path="${upload.files[0].targetPath}"]`);
    await expect(row).toContainText("検索への反映待ち");
    let started, release;
    const firstRead = new Promise(resolve => { started = resolve; });
    const gate = new Promise(resolve => { release = resolve; });
    api.nextRead = async (route, receipt) => {
      started();
      await gate;
      return oldResponse === "old error"
        ? route.fulfill({status:503, json:{detail:"古い照会エラー"}})
        : route.fulfill({json:receipt});
    };
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    await firstRead;
    const readsBefore = api.folderReads;
    api.state = "completed";
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    await expect(panel).toContainText("1件の登録が完了しました");
    await expect(row).toContainText("登録済み");
    expect(api.directoryChecks.length).toBeGreaterThan(0);
    expect(api.folderReads).toBe(readsBefore);
    const delivered = page.waitForResponse(r => r.url().includes("/registration?"));
    release();
    await (await delivered).finished();
    await page.evaluate(() => new Promise(ok => requestAnimationFrame(() => requestAnimationFrame(ok))));
    await expect(panel).toContainText("1件の登録が完了しました");
    await expect(row).toContainText("登録済み");
    await expect(panel.locator("[data-material-register-refresh]")).toHaveCount(0);
    expect(api.writes).toEqual([]);
  });
}

test("background status polling recovers after a network error without resubmission", async ({page}) => {
  const api = await registrationApi(page, {background:true, state:"verifying"});
  await open(page);
  await expect(page.locator(header)).toHaveAttribute("data-material-registration-state", "verifying");
  api.nextRead = route => route.fulfill({status:503, json:{detail:"一時的に接続できません"}});
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(page.locator(header)).toContainText("一時的に接続できません");
  api.state = "completed";
  await expect(page.locator(header)).toContainText("1件の登録が完了しました", {timeout:15000});
  expect(api.writes).toEqual([]);
});


test("ordinary per-file registration preserves verified siblings and rejects a mismatched generation", async ({page}) => {
  const api = await registrationApi(page, {background:true, state:"importing", blocked:[]});
  const perFile = receipt => ({...receipt,kind:"uploaded_files",files:receipt.files.map((f,i) =>
    ({...f,generation:upload.files[i].generation,documentId:"doc-"+i,status:i===0 ? "verified" : "importing"}))});
  api.transform=perFile;
  await open(page);
  const panel=page.locator(header);
  await expect(page.locator('[data-material-registration-file="file-0"]')).toContainText("RAG検索で確認済み");
  await expect(page.locator('[data-material-registration-file="file-1"]')).toContainText("取り込み中");
  api.state="failed";
  api.transform=receipt => {
    const data=perFile(receipt);
    Object.assign(data.files[1],{status:"failed",error:"受付番号を確認できません。"});
    return data;
  };
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(panel).toContainText("2件中1件を検索結果で確認済み");
  await expect(page.locator('[data-material-registration-file="file-1"]')).toContainText("受付番号を確認できません");
  api.state="completed";
  api.transform=receipt=>({...perFile(receipt),files:perFile(receipt).files.map((f,i)=>({...f,status:"verified",generation:i?"incorrect":f.generation}))});
  await page.locator("[data-material-upload-refresh]").click();
  await expect(panel).toContainText("登録状況を確認してください");
  await expect(panel).not.toContainText("登録が完了しました");
  expect(api.writes).toEqual([]);
});


test("leaving a library discards its in-flight receipt and reopening loads the saved result", async ({page}) => {
  const api=await registrationApi(page,{background:true,state:"verifying"});
  await page.route("**/libraries?bu=lcs",route => route.fulfill({json:{libraries:[],uploadEnabled:false,registrationEnabled:false}}));
  await open(page);
  await expect(page.locator(header)).toHaveAttribute("data-material-registration-state","verifying");
  let started, release;
  const readStarted = new Promise(ok => { started = ok; });
  const gate = new Promise(ok => { release = ok; });
  api.nextRead = async (route,receipt) => {
    started();
    await gate;
    await route.fulfill({json:receipt});
  };
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await readStarted;
  await page.locator("[data-material-bu=lcs]").click();
  await expect(page.locator(header)).toHaveCount(0);
  const oldFolderReads=api.folderReads;
  api.state="completed";release();
  await expect(page.locator("[data-material-bu=lcs]")).toHaveAttribute("aria-pressed","true");
  expect(api.folderReads).toBe(oldFolderReads);
  await page.locator("[data-material-bu=misw]").click();
  await page.locator('[data-material-library="'+lib.id+'"]').click();
  await expect(page.locator(header)).toContainText("1件の登録が完了しました");
  expect(api.writes).toEqual([]);
});
