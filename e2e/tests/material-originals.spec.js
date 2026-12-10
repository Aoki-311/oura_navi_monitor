const { test, expect } = require("@playwright/test");

const library = {id:"misw-example", bu:"misw", bucket:"misw_rag_source", folder:"原本"};
const folder = library.folder;
const features = {uploadEnabled:true, registrationEnabled:true, existingRegistrationEnabled:true,
  registrationBackground:true, maxFileBytes:2000000, maxFiles:8};

async function setup(page, capabilities = features) {
  const api = {post:[], retries:[], receipt:null, changed:false, denied:false, reject:false, lost:false, extraFiles:[], statusReads:[], listingReads:0};
  const files = ["資料A.pdf","資料B.pdf","登録済み.pdf","要確認.pdf"].map((name,i) =>
    ({name,path:folder+"/"+name,generation:String(100+i), size:80,registrationStatus:["eligible","eligible","registered","review"][i],
      reason:i===3 ? "引用先のリンクが別の資料と重複しています。" : "", documentId:i===2 ? "previous-id" : ""}));
  await page.route("**/api/admin/materials/**", async route => {
    const req = route.request(), url=new URL(req.url()), path=url.pathname;
    const send=(obj,status=200)=>route.fulfill({status,json:obj});
    if (api.denyOnHistoryRefresh && req.method() === "GET" && path.endsWith("/original-registrations"))
      api.denied = true;
    if (api.denied) return send({},403);
    if (path.endsWith("/libraries")) return send({libraries:[library],...capabilities});
    const originals = [...files, ...api.extraFiles].map(f => ({...f,generation:api.changed && f===files[0] ? "200":f.generation}));
    if (path.endsWith("/originals")) {
      api.listingReads++;
      return send({folders:[], files:originals,nextPageToken:""});
    }
    if (path.endsWith("/originals/status")) {
      expect(req.method()).toBe("POST");
      const query = req.postDataJSON();
      api.statusReads.push(query);
      const paths = new Set(query.files.map(file => file.path));
      const found = originals.filter(file => paths.has(file.path));
      return send({files:found, missingPaths:[...paths].filter(p => !found.some(file => file.path === p))});
    }
    if (path.endsWith("/uploads")) return send({batches:[],nextPageToken:""});
    if (path.endsWith("/original-registrations")) {
      if (req.method()==="GET") {
        const receipts=api.receipt ? [{...api.receipt,fileCount:api.receipt.files.length}] : [];
        if (api.historyWait) await api.historyWait;
        return send({receipts,nextPageToken:""});
      }
      api.post.push(req.postDataJSON());
      if (api.reject) { api.changed=true; return send({detail:"原本が更新されました。改めて選んでください。"},409); }
      const {confirmed,batchId,files:selected}=api.post.at(-1);
      expect(confirmed).toBe(true);
      api.receipt={batchId,kind:"existing_originals",bu:library.bu,library:library.id,state:"preparing",
        dispatch:{state:"running",reason:"",canResume:false,token:"dispatch01"},retryable:false,error:"",
        files:selected.map((f,i)=>({...f,fileId:"file-"+i,documentId:"doc-"+i,status:"queued",retryable:false,error:""}))};
      if (api.lost) return route.abort();
      return send(api.receipt);
    }
    if (path.endsWith("/registration")) return send(api.receipt,api.receipt?200:404);
    if (path.endsWith("/advance")) {
      api.retries.push(req.postDataJSON());expect(req.postDataJSON()).toEqual({retry:true});
      api.receipt.files[1].status="verifying";api.receipt.files[1].error="";api.receipt.state="verifying";api.receipt.retryable=false;
      return send(api.receipt);
    }
    throw new Error("unexpected materials request "+req.method()+" "+path);
  });
  return api;
}

async function open(page, { edit = false } = {}) {
  await page.goto("/dashboard?page=materials");
  await page.locator("[data-material-bu=misw]").click();
  await page.locator('[data-material-library="'+library.id+'"]').click();
  if (edit) await page.locator("[data-material-edit-toggle]").click();
}
const enterEdit = (page) => page.locator("[data-material-edit-toggle]").click();
const original = (page,name) => page.locator('[data-material-original="'+folder+"/"+name+'"]');
const submit = (page) => page.locator("[data-material-original-confirm]");

test("history shows the current state only after that request is opened", async ({page}) => {
  await setup(page);
  const history = ["first", "older"].map((batchId, i) => ({
    batchId, library:library.id, bu:library.bu, firstFilename:batchId + ".pdf", fileCount:1,
    updatedAt:"2026-12-05T00:00:00Z", state:i ? "completed" : "failed",
  }));
  const reads = [];
  await page.route("**/original-registrations?*", route => route.fulfill({json:{receipts:history, nextPageToken:""}}));
  await page.route("**/registration?*", route => {
    const id = new URL(route.request().url()).pathname.split("/").at(-2);
    const file = {fileId:id, path:folder + "/" + id + ".pdf", generation:"12", documentId:"doc-" + id,
      status:id === "first" ? "importing" : "verifying", error:"", retryable:false};
    reads.push(id);
    return route.fulfill({json:{batchId:id, kind:"existing_originals", bu:library.bu, library:library.id,
      state:id === "first" ? "importing" : "verifying", observationOnly:id !== "first", files:[file],
      error:"", retryable:false}});
  });
  await open(page);
  const menu = page.locator("[data-original-history]");
  const first = menu.locator('option[value="first"]'), older = menu.locator('option[value="older"]');
  await expect(first).toContainText("RAGへ登録中…");
  await expect(older).toContainText("older.pdf");
  await expect(older).not.toContainText("RAGへ登録中…");
  expect(new Set(reads)).toEqual(new Set(["first"]));
  await menu.selectOption("older");
  await expect(older).toContainText("RAG反映を確認中…");
  await expect(first).not.toContainText("RAGへ登録中…");
  await expect(page.locator("[data-original-receipt]")).toHaveAttribute("data-registration-state", "verifying");
  expect(new Set(reads)).toEqual(new Set(["first", "older"]));
});

test("a parsing failure updates the folder while a sibling is still being indexed", async ({page}) => {
  const api = await setup(page);
  const pdf = {name: "保護あり.pdf", path: folder + "/保護あり.pdf", generation: "200", size: 450, registrationStatus: "eligible"};
  const reason = "PDFを読み取れませんでした。暗号化やパスワード保護の有無を確認してください。";
  api.extraFiles.push(pdf);
  await open(page, { edit: true });
  await original(page, pdf.name).check();
  await original(page, "資料A.pdf").check();
  await page.locator("[data-material-original-review]").click();
  await submit(page).click();
  const receipt = page.locator("[data-original-receipt]");
  await expect(receipt).toHaveAttribute("data-registration-state", "preparing");

  Object.assign(pdf, {registrationStatus: "failed", reason});
  const failed = api.receipt.files.find(file => file.path === pdf.path);
  const sibling = api.receipt.files.find(file => file !== failed);
  Object.assign(failed, {status: "failed", error: reason, retryable: false});
  sibling.status = "verifying";
  api.receipt.state = "verifying";
  await expect(receipt.locator("[data-rag-status=failed]")).toContainText("登録エラー");
  await expect(receipt.locator("[data-rag-status=verifying]")).toContainText("RAG反映を確認中…");
  await enterEdit(page);
  const failedRow = page.locator('[data-material-original-status="failed"]').filter({hasText: pdf.name});
  await expect(failedRow).toHaveClass(/is-attention/);
  await expect(failedRow).toContainText("要確認");
  await expect(failedRow.getByRole("checkbox")).toBeDisabled();
  await failedRow.locator("[data-material-detail-open]").click();
  await expect(page.locator("[data-material-detail-modal]")).toContainText(reason);
  await page.locator("[data-material-detail-close]").click();

  sibling.status = "verified";
  api.receipt.state = "failed";
  await expect(receipt.getByRole("status")).toContainText("登録失敗");
  await expect(receipt.locator("[data-original-retry], [data-original-resume]")).toHaveCount(0);
  expect(api.retries).toHaveLength(0);
});

test("a listed document awaiting its exact search hit stays unselectable after reopening", async ({page}) => {
  const api = await setup(page);
  const pending = {name:"原文.pdf", path:folder+"/原文.pdf", generation:"200", size:450,
    documentId:"document-in-index", registrationStatus:"waiting", reason:""};
  api.extraFiles.push(pending);
  await open(page, { edit: true });
  const row = page.locator("tr[data-material-original-status]").filter({hasText:pending.name});
  await expect(row).toContainText("RAG反映中…");
  await expect(row.getByRole("checkbox")).toBeDisabled();
  await open(page, { edit: true });
  await expect(row).toContainText("RAG反映中…");
  await expect(row.getByRole("checkbox")).toBeDisabled();

  pending.registrationStatus = "registered";
  await open(page, { edit: true });
  await expect(row).toContainText("登録済み");
  await expect(row.getByRole("checkbox")).toBeDisabled();
  expect(api.post).toHaveLength(0);
});

test("an open shared folder updates a waiting file without dropping its rows or selection", async ({page}) => {
  const api = await setup(page);
  const pending = {name:"他の担当者の原本.pdf", path:folder+"/他の担当者の原本.pdf",
    generation:"201", size:13, documentId:"other-admin-document", registrationStatus:"waiting"};
  api.extraFiles.push(pending);
  await page.clock.install();
  await open(page, { edit: true });
  const row = page.locator("tr[data-material-original-status]").filter({hasText:pending.name});
  await expect(row).toContainText("RAG反映中…");
  const selected = original(page,"資料A.pdf");
  await selected.check();
  await expect(page.locator("[data-original-receipt]")).toHaveCount(0);
  let release;
  const responseGate = new Promise(resolve => { release = resolve; });
  let observed;
  const nextRead = new Promise(resolve => { observed = resolve; });
  await page.route("**/originals/status?*", async route => {
    observed();
    await responseGate;
    await route.fallback();
  }, {times:1});
  try {
    await page.clock.fastForward(16000);
    await nextRead;
    await expect(row).toContainText("RAG反映中…");
    await expect(selected).toBeChecked();
    pending.registrationStatus = "registered";
  } finally { release(); }
  await expect(row).toContainText("登録済み");
  await expect(selected).toBeChecked();
  expect(api.post).toHaveLength(0);
});

test("existing originals can be registered and reopened with storage uploads disabled", async ({page}) => {
  const api = await setup(page, {uploadEnabled:false, registrationEnabled:false, existingRegistrationEnabled:true,
    registrationBackground:true, mutationEnabled:false, maxFiles:8});
  const uploads = [];
  page.on("request", request => {
    if (new URL(request.url()).pathname.endsWith("/uploads")) uploads.push(request.method());
  });
  await open(page);
  await expect(page.getByRole("heading", {name:"保存済みのファイルをRAG検索に登録"})).toBeVisible();
  await expect(page.getByText("パソコンからのアップロードは現在ご利用いただけません。")).toBeVisible();
  await expect(page.locator("tbody input[type=checkbox]")).toHaveCount(0);
  await enterEdit(page);
  await expect(page.getByText("「未登録」のファイルにチェックを入れて登録できます。")).toBeVisible();
  await expect(original(page,"資料A.pdf")).toBeEnabled();
  await expect(page.locator("[data-select-files], [data-select-dir], [data-material-mode], [data-material-upload-start]")).toHaveCount(0);
  await original(page,"資料A.pdf").check();
  await page.locator("[data-material-original-review]").click();
  expect(api.post).toHaveLength(0);
  await submit(page).click();
  await expect(page.locator("[data-original-receipt]")).toContainText("準備中");
  await open(page);
  await expect(page.locator("[data-original-receipt]")).toHaveAttribute("data-original-receipt",api.receipt.batchId);
  expect(api.post).toHaveLength(1);
  expect(uploads).toEqual([]);
});

test("a registration-only folder leads to its files and explains why a registered file cannot be added", async ({page}) => {
  await setup(page, {...features, uploadEnabled:false, registrationEnabled:false});
  const subfolder = folder + "/手順書";
  await page.route("**/originals?**", route => {
    const root = new URL(route.request().url()).searchParams.get("prefix") === folder;
    return route.fulfill({json:root
      ? {folders:[{path:subfolder, name:"手順書"}], files:[], nextPageToken:""}
      : {folders:[], files:[{name:"既存.pdf", path:subfolder+"/既存.pdf", size:80,
          generation:"108", registrationStatus:"registered", documentId:"registered-doc"}], nextPageToken:""}});
  });
  await open(page, { edit: true });
  await expect(page.getByText("フォルダを開いて、登録するファイルを選んでください。")).toBeVisible();
  await page.getByRole("button", {name:/手順書/}).click();
  await expect(page.getByText(/表示中のファイルに新しく登録できるものはありません/)).toBeVisible();
  await expect(page.locator("[data-material-original-review]")).toHaveCount(0);
  await expect(page.getByRole("button", {name:"従来のLCS換版手続き"})).toHaveCount(0);
});

test("legacy matched documents display unified registered status while true anomalies show orange border, attention badge, and detail modal",async({page})=>{
  const api=await setup(page);
  const file=(name, fields)=>({name,path:folder+"/"+name,generation:"110",size:81,registrationStatus:"review",...fields});
  api.extraFiles=[
    file("旧資料.pdf",{documentId:"legacy-doc",docIds:["legacy-doc"],reasonCode:"unknown_generation",reason:"文書IDは見つかりましたが、登録時のGCSバージョンを確認できません。"}),
    file("版の相違.pdf",{documentId:"changed-doc",docIds:["changed-doc"],reason:"登録時の原本と現在のGCSバージョンが異なります。"}),
    file("重複.pdf",{documentId:"",docIds:["duplicate-1","duplicate-2"],reason:"同じ原本に複数の文書IDがあります。"})
  ];
  await page.setViewportSize({width:390,height:844});
  await open(page, { edit: true });
  const row=name=>page.getByRole("row").filter({hasText:name});
  await expect(row("旧資料.pdf").getByText("登録済み",{exact:true})).toBeVisible();
  await expect(row("旧資料.pdf")).not.toHaveClass(/is-attention/);
  await row("旧資料.pdf").locator("[data-material-detail-open]").click();
  const modal = page.locator("[data-material-detail-modal]");
  await expect(modal).toContainText("システム導入前に取り込まれた資料です");
  await modal.locator("summary").click();
  await expect(modal).toContainText("GCSバージョン：110");
  await expect(modal).toContainText("legacy-doc");
  await modal.locator("[data-material-detail-close]").click();
  for (const [name, expectedReason] of [["版の相違.pdf", "GCSバージョンが異なります"], ["重複.pdf", "複数の文書ID"]]) {
    await expect(row(name)).toHaveClass(/is-attention/);
    await expect(row(name).getByText("未登録",{exact:true})).toBeVisible();
    await expect(row(name).getByText("要確認",{exact:true})).toBeVisible();
    await expect(original(page,name)).toBeDisabled();
    await row(name).locator("[data-material-detail-open]").click();
    await expect(modal).toContainText(expectedReason);
    await modal.locator("[data-material-detail-close]").click();
  }
  await expect(original(page,"旧資料.pdf")).toBeDisabled();
  await expect(original(page,"登録済み.pdf")).toBeDisabled();
  await expect(original(page,"資料A.pdf")).toBeEnabled();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
});

test("existing originals require explicit consent and recover the same partially completed receipt after reload",async({page})=>{
  const api=await setup(page);
  let releaseHistory;
  api.historyWait=new Promise(resolve=>{ releaseHistory=resolve; });
  await open(page, { edit: true });
  await expect(original(page,"登録済み.pdf")).toBeDisabled();
  const registered = page.locator('[data-material-original-status="registered"]');
  await registered.locator("[data-material-detail-open]").click();
  const modal = page.locator("[data-material-detail-modal]");
  await modal.locator("summary").click();
  await expect(modal).toContainText("GCSバージョン：102");
  await expect(modal).toContainText("previous-id");
  await modal.locator("[data-material-detail-close]").click();
  await expect(original(page,"要確認.pdf")).toBeDisabled();
  const reviewRow = page.locator('[data-material-original-status=review]');
  await expect(reviewRow).toHaveClass(/is-attention/);
  await reviewRow.locator("[data-material-detail-open]").click();
  await expect(modal).toContainText("引用先");
  await modal.locator("[data-material-detail-close]").click();
  await original(page,"資料A.pdf").check();await original(page,"資料B.pdf").check();
  await page.locator("[data-material-original-review]").click();
  const preview=page.locator("[data-original-preview]");
  for(const text of ["2件","MisW",library.id,folder+"/資料A.pdf",folder+"/資料B.pdf"]) await expect(preview).toContainText(text);
  expect(api.post).toEqual([]);
  api.lost=true;await submit(page).click();
  await expect(page.locator("[data-original-receipt]")).toContainText("準備中");
  releaseHistory();
  expect(api.post).toHaveLength(1);
  expect(api.post[0].files).toEqual([{path:folder+"/資料A.pdf",generation:"100"},{path:folder+"/資料B.pdf",generation:"101"}]);
  api.receipt.files[0].status="verified";api.receipt.files[1].status="failed";api.receipt.files[1].error="取り込みが中断されました。";api.receipt.files[1].retryable=true;
  api.receipt.state="failed";api.receipt.retryable=true;
  await open(page);
  await expect(page.locator("[data-original-file][data-rag-status=verified]")).toContainText("資料A.pdf");
  await expect(page.locator("[data-original-file][data-rag-status=failed]")).toContainText("取り込みが中断されました。");
  await page.locator("[data-original-retry]").click();
  await expect(page.locator("[data-original-file][data-rag-status=verifying]")).toContainText("RAG反映を確認中…");
  await expect(page.locator("[data-original-receipt]")).not.toContainText("登録が完了しました");
  api.receipt.files[1].status="verified";api.receipt.state="completed";
  await expect(page.locator("[data-original-receipt]")).toContainText("2 / 2 件完了",{timeout:15000});
  expect(api.post).toHaveLength(1);expect(api.retries).toHaveLength(1);
});

test("an outdated original asks for new folder confirmation and permission loss clears its receipt and filenames",async({page})=>{
  const api=await setup(page);await open(page, { edit: true });
  await original(page,"資料A.pdf").check();await page.locator("[data-material-original-review]").click();
  api.reject=true;await submit(page).click();
  await expect(page.getByRole("alert")).toContainText("原本が更新されました");
  await expect(original(page,"資料A.pdf")).not.toBeChecked();
  await expect(page.locator("[data-material-original-review]")).toHaveCount(0);
  api.reject=false;await original(page,"資料A.pdf").check();await page.locator("[data-material-original-review]").click();await submit(page).click();
  await expect(page.locator("[data-original-receipt]")).toHaveCount(1);
  expect(api.post[0].batchId).not.toBe(api.post[1].batchId);
  expect(api.post[1].files).toEqual([{path:folder+"/資料A.pdf",generation:"200"}]);
  const refresh = page.locator("[data-original-refresh]");
  await expect(refresh).toBeEnabled();
  // Revoke on the history request so an unrelated poll cannot remove the button before the click.
  api.denyOnHistoryRefresh = true;
  const refused = page.waitForResponse(r => new URL(r.url()).pathname.endsWith("/original-registrations") && r.status() === 403);
  await refresh.click();
  await refused;
  await expect(page.locator(".materialBrowser")).not.toContainText("資料A.pdf");
  await expect(page.locator("[data-original-receipt]")).toHaveCount(0);
});

test("a receipt claiming completion for the wrong document cannot mark an original as registered",async({page})=>{
  const api=await setup(page);await page.setViewportSize({width:390,height:844});await open(page, { edit: true });
  const select=original(page,"資料A.pdf");
  await select.focus();await select.press("Space");await expect(select).toBeChecked();await expect(select).toBeFocused();
  await page.locator("[data-material-original-review]").click();await submit(page).click();
  const progress=page.locator("[data-original-receipt]");
  await expect(progress).toContainText("準備中");
  api.receipt.files[0].status="verified";api.receipt.files[0].documentId="different-id";api.receipt.state="completed";
  await expect(page.locator("[data-original-error]")).toContainText("受付の登録状況",{timeout:15000});
  await expect(progress).not.toContainText("登録が完了しました");
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
});


test("registration updates loaded folder pages without clearing unrelated checked files", async ({page}) => {
  const api = await setup(page);
  const first = {name:"選択済み.pdf", path:folder+"/選択済み.pdf", generation:"11", size:10,registrationStatus:"eligible"};
  const second = {...first,name:"二頁目.pdf",path:folder+"/二頁目.pdf",generation:"22"};
  let pageReads = 0;
  api.extraFiles.push(first,second);
  await page.route("**/originals?**", route => {
    pageReads++;
    const more = new URL(route.request().url()).searchParams.has("page_token");
    const row = more && api.receipt?.state === "completed" ? {...second,registrationStatus:"registered",documentId:"doc-0"} : second;
    return route.fulfill({json:{folders:[],files:[more?row:first],nextPageToken:more?"":"page-2"}});
  });
  await open(page, { edit: true });
  await page.locator("[data-material-more]").click();
  await original(page,second.name).check();
  await page.locator("[data-material-original-review]").click();
  await submit(page).click();
  await expect(page.locator("[data-original-receipt]")).toBeVisible();
  await enterEdit(page);
  await original(page,first.name).check();
  const before = pageReads;
  api.receipt.state="completed";api.receipt.files[0].status="verified";
  Object.assign(second,{registrationStatus:"registered",documentId:"doc-0"});
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(page.locator("[data-original-receipt]")).toContainText("1 / 1 件完了");
  await expect(original(page,second.name)).toBeDisabled();
  await expect(original(page,first.name)).toBeChecked();
  await expect(original(page,second.name).locator("xpath=ancestor::tr")).toContainText("登録済み");
  expect(pageReads).toBe(before);
  expect(api.statusReads.at(-1).files).toEqual([{path:second.path,generation:second.generation}]);
  expect(api.post).toHaveLength(1);
});

test("a temporary search or HTTP failure retries just affected files and keeps open details", async ({page}) => {
  const api = await setup(page);
  const other = {name:"確認中.pdf", path:folder+"/確認中.pdf", generation:"112", size:40, registrationStatus:"waiting"};
  api.extraFiles.push(other);
  await page.clock.install();
  await open(page, { edit: true });
  await original(page,"資料A.pdf").check();
  const row = page.getByRole("row").filter({hasText:other.name});
  await row.locator("[data-material-detail-open]").click();
  const modal = page.locator("[data-material-detail-modal]");
  const details = modal.locator("details");
  await details.locator("summary").click();
  let checks = 0;
  await page.route("**/originals/status?*", async route => {
    checks++;
    expect(route.request().postDataJSON().files).toEqual([{path:other.path,generation:"112"}]);
    if (checks === 1) return route.fulfill({status:503,json:{detail:"temporarily unavailable"}});
    return route.fallback();
  });
  await page.clock.fastForward(16000);
  await expect(row).toContainText("状態を再確認中");
  await expect(details).toHaveAttribute("open","");
  await expect(original(page,"資料A.pdf")).toBeChecked();
  Object.assign(other,{registrationStatus:"review",retryable:true,reason:"検索結果を確認できません。"});
  await page.clock.fastForward(60000);
  await expect(modal).toContainText(other.reason);
  Object.assign(other,{registrationStatus:"registered",retryable:false,reason:"",documentId:"exact"});
  await page.clock.fastForward(61000);
  await expect(row).toContainText("登録済み");
  await expect(details).toHaveAttribute("open","");
  await modal.locator("[data-material-detail-close]").click();
  await expect(original(page,"資料A.pdf")).toBeChecked();
  expect(api.listingReads).toBe(1);
  expect(checks).toBe(3);
});

test("reopening a completed receipt observes new conflicts and search recovery without a write", async ({page}) => {
  const api = await setup(page);
  await open(page, { edit: true });await original(page,"資料A.pdf").check();
  await page.locator("[data-material-original-review]").click();await submit(page).click();
  await expect(page.locator("[data-original-receipt]")).toBeVisible();
  const file = api.receipt.files[0];
  Object.assign(api.receipt,{state:"verifying",observationOnly:true,dispatch:null});
  Object.assign(file,{status:"verifying"});
  await open(page);
  const receipt = page.locator("[data-original-receipt]");
  await expect(receipt).toContainText("現在の検索結果を確認しています");
  await expect(receipt.locator("[data-original-retry],[data-original-resume]")).toHaveCount(0);
  Object.assign(file,{status:"failed", reasonCode:"identity_conflict",error:"GCSバージョンが変わりました。"});
  api.receipt.state="failed";
  await expect(receipt.getByRole("status")).toContainText("要確認");
  await expect(receipt.locator("[data-original-file]")).toContainText("要確認");
  await expect(receipt.locator("[data-original-retry],[data-original-resume]")).toHaveCount(0);
  Object.assign(api.receipt,{state:"completed",observationOnly:false});
  Object.assign(file,{status:"verified",reasonCode:"",error:""});
  await page.locator("[data-original-refresh]").click();
  await expect(receipt).toContainText("1 / 1 件完了");
  expect(api.post).toHaveLength(1);
  expect(api.retries).toHaveLength(0);
});

test("one unavailable object does not hide a sibling, and only the unresolved path is checked again", async ({page}) => {
  const api = await setup(page);
  const make = name => ({name,path:folder+"/"+name,generation:"120",size:42,registrationStatus:"waiting"});
  const a = make("進行中A.pdf"), b = make("進行中B.pdf"), c = make("消えた原本.pdf");
  api.extraFiles.push(a,b,c);
  await page.clock.install();
  await open(page, { edit: true });
  await expect(original(page,a.name)).toBeVisible();
  const reads=[];
  await page.route("**/originals/status?*", route => {
    const query = route.request().postDataJSON();
    reads.push(query.files.map(file=>file.path));
    return route.fulfill({json:reads.length === 1
      ? {files:[{...a,registrationStatus:"registered",documentId:"a-verified"}],missingPaths:[c.path],unavailablePaths:[b.path]}
      : {files:[{...b,generation:"121",registrationStatus:"eligible"}],missingPaths:[]}});
  });
  await page.clock.fastForward(16000);
  const row = name => page.getByRole("row").filter({hasText:name});
  await expect(row(a.name)).toContainText("登録済み");
  await expect(row(b.name)).toContainText("状態を再確認中");
  await expect(original(page,b.name)).toBeDisabled();
  await expect(row(c.name)).toHaveCount(0);
  await page.clock.fastForward(61000);
  await expect(original(page,b.name)).toBeEnabled();
  await original(page,b.name).check();await page.locator("[data-material-original-review]").click();await submit(page).click();
  await expect(page.locator("[data-original-receipt]")).toBeVisible();
  expect(api.post[0].files).toEqual([{path:b.path,generation:"121"}]);
  expect(reads.slice(0,2)).toEqual([[a.path,b.path,c.path],[b.path]]);
});

test("an uncertain import explains how to verify its existing attempt and shows its reference", async ({page}) => {
  const api = await setup(page);
  await open(page, { edit: true });await original(page,"資料A.pdf").check();
  await page.locator("[data-material-original-review]").click();await submit(page).click();
  const receipt = page.locator("[data-original-receipt]");
  await expect(receipt).toBeVisible();
  const reference = "5f1011c5-fb4f-4e58-b706-fe37be24ec3b";
  Object.assign(api.receipt,{state:"failed",retryable:true,recoveryAction:"verify"});
  Object.assign(api.receipt.files[0],{status:"failed",retryable:true,
    recoveryNote:"前回の登録結果を確認しています。同じファイルは再送しません。",recoveryReference:reference});
  await page.locator("[data-original-refresh]").click();
  await expect(receipt.getByRole("status")).toHaveText("登録状況の確認待ち");
  await expect(receipt.getByRole("button",{name:"登録状況を再確認",exact:true})).toBeEnabled();
  const file = receipt.locator("[data-original-file]");
  await expect(file).toHaveAttribute("data-checking","");
  await expect(file).toContainText("同じファイルは再送しません");
  await expect(file).toContainText("照会番号　"+reference);
  await expect(file.locator(".materialBrowserError")).toHaveCount(0);
  Object.assign(api.receipt.files[0], {reasonCode:"manual_confirmation_required",
    recoveryNote:"管理者が検索結果と処理履歴を確認してください。"});
  await page.locator("[data-original-refresh]").click();
  await expect(receipt.getByRole("status")).toHaveText("登録結果の確認が必要です");
  await expect(file).toContainText("要確認");
  await expect(file).toContainText("管理者が検索結果と処理履歴を確認してください");
  await expect(receipt.getByRole("button",{name:"登録状況を再確認",exact:true})).toBeEnabled();
  expect(api.retries).toHaveLength(0);
});
