const { test, expect } = require("@playwright/test");

const library = {id:"misw-example", bu:"misw", bucket:"misw_rag_source", folder:"原本"};
const folder = library.folder;
const features = {uploadEnabled:true, registrationEnabled:true, existingRegistrationEnabled:true,
  registrationBackground:true, maxFileBytes:2000000, maxFiles:8};

async function setup(page, capabilities = features) {
  const api = {post:[], retries:[], receipt:null, changed:false, denied:false, reject:false, lost:false, extraFiles:[]};
  const files = ["資料A.pdf","資料B.pdf","登録済み.pdf","要確認.pdf"].map((name,i) =>
    ({name,path:folder+"/"+name,generation:String(100+i), size:80,registrationStatus:["eligible","eligible","registered","review"][i],
      reason:i===3 ? "引用先のリンクが別の資料と重複しています。" : "", documentId:i===2 ? "previous-id" : ""}));
  await page.route("**/api/admin/materials/**", async route => {
    const req = route.request(), url=new URL(req.url()), path=url.pathname;
    const send=(obj,status=200)=>route.fulfill({status,json:obj});
    if (api.denied) return send({},403);
    if (path.endsWith("/libraries")) return send({libraries:[library],...capabilities});
    if (path.endsWith("/originals")) return send({folders:[], files:[...files, ...api.extraFiles].map(f =>
      ({...f,generation:api.changed && f===files[0] ? "200":f.generation})),nextPageToken:""});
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

async function open(page) {
  await page.goto("/dashboard?page=materials");
  await page.locator("[data-material-bu=misw]").click();
  await page.locator('[data-material-library="'+library.id+'"]').click();
}
const original = (page,name) => page.locator('[data-material-original="'+folder+"/"+name+'"]');
const submit = (page) => page.locator("[data-material-original-confirm]");

test("a parsing failure updates the folder while a sibling is still being indexed", async ({page}) => {
  const api = await setup(page);
  const pdf = {name: "保護あり.pdf", path: folder + "/保護あり.pdf", generation: "200", size: 450, registrationStatus: "eligible"};
  const reason = "PDFを読み取れませんでした。暗号化やパスワード保護の有無を確認してください。";
  api.extraFiles.push(pdf);
  await open(page);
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
  await expect(receipt.locator("[data-rag-status=failed]")).toContainText("登録失敗");
  await expect(receipt.locator("[data-rag-status=verifying]")).toContainText("検索への反映待ち");
  const failedRow = page.locator('[data-material-original-status="failed"]').filter({hasText: pdf.name});
  await expect(failedRow).toContainText(reason);
  await expect(failedRow.getByRole("checkbox")).toBeDisabled();

  sibling.status = "verified";
  api.receipt.state = "failed";
  await expect(receipt.getByRole("status")).toContainText("登録失敗");
  await expect(receipt.locator("[data-original-retry], [data-original-resume]")).toHaveCount(0);
  expect(api.retries).toHaveLength(0);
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
  await expect(page.getByText("「登録可能」のファイルにチェックを入れてください。")).toBeVisible();
  await expect(original(page,"資料A.pdf")).toBeEnabled();
  await expect(page.locator("[data-select-files], [data-select-dir], [data-material-mode], [data-material-upload-start]")).toHaveCount(0);
  await original(page,"資料A.pdf").check();
  await page.locator("[data-material-original-review]").click();
  expect(api.post).toHaveLength(0);
  await submit(page).click();
  await expect(page.locator("[data-original-receipt]")).toContainText("取り込み待ち");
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
  await open(page);
  await expect(page.getByText("フォルダを開いて、登録するファイルを選んでください。")).toBeVisible();
  await page.getByRole("button", {name:"手順書", exact:true}).click();
  await expect(page.getByText(/表示中のファイルに登録できるものはありません/)).toBeVisible();
  await expect(page.getByRole("button", {name:"RAG検索に登録する", exact:true})).toBeDisabled();
  await expect(page.getByRole("button", {name:"従来のLCS換版手続き"})).toHaveCount(0);
});

test("only a uniquely matched document without version proof receives the registered but unverified label",async({page})=>{
  const api=await setup(page);
  const file=(name, fields)=>({name,path:folder+"/"+name,generation:"110",size:81,registrationStatus:"review",...fields});
  api.extraFiles=[
    file("旧資料.pdf",{documentId:"legacy-doc",docIds:["legacy-doc"],reasonCode:"unknown_generation",reason:"文書IDは見つかりましたが、登録時の原本の版を確認できません。"}),
    file("版の相違.pdf",{documentId:"changed-doc",docIds:["changed-doc"],reason:"登録時の原本と現在の原本の版が異なります。"}),
    file("重複.pdf",{documentId:"",docIds:["duplicate-1","duplicate-2"],reason:"同じ原本に複数の文書IDがあります。"})
  ];
  await page.setViewportSize({width:390,height:844});
  await open(page);
  const row=name=>page.getByRole("row").filter({hasText:name});
  await expect(row("旧資料.pdf").getByText("登録あり・版は未確認",{exact:true})).toBeVisible();
  await expect(page.locator('[data-status="version-unconfirmed"]')).toHaveCount(1);
  await row("旧資料.pdf").getByText("照合情報").click();
  await expect(row("旧資料.pdf").getByText("現在の原本の版　110")).toBeVisible();
  await expect(row("旧資料.pdf").getByText("文書IDは見つかりましたが、登録時の原本の版を確認できません。")).toBeVisible();
  await expect(row("旧資料.pdf").getByText("legacy-doc")).toBeVisible();
  for (const name of ["版の相違.pdf","重複.pdf"]) {
    await expect(row(name).getByText("要確認",{exact:true})).toBeVisible();
    await expect(original(page,name)).toBeDisabled();
  }
  await expect(row("版の相違.pdf")).toContainText("版が異なります");
  await expect(row("重複.pdf")).toContainText("複数の文書ID");
  await expect(original(page,"旧資料.pdf")).toBeDisabled();
  await expect(original(page,"登録済み.pdf")).toBeDisabled();
  await expect(original(page,"資料A.pdf")).toBeEnabled();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
});

test("existing originals require explicit consent and recover the same partially completed receipt after reload",async({page})=>{
  const api=await setup(page);
  let releaseHistory;
  api.historyWait=new Promise(resolve=>{ releaseHistory=resolve; });
  await open(page);
  await expect(original(page,"登録済み.pdf")).toBeDisabled();
  const registered = page.locator('[data-material-original-status="registered"]');
  await registered.getByText("照合情報").click();
  await expect(registered).toContainText("原本の版　102");
  await expect(registered).toContainText("previous-id");
  await expect(original(page,"要確認.pdf")).toBeDisabled();
  await expect(page.locator('[data-material-original-status=review]')).toContainText("引用先");
  await original(page,"資料A.pdf").check();await original(page,"資料B.pdf").check();
  await page.locator("[data-material-original-review]").click();
  const preview=page.locator("[data-original-preview]");
  for(const text of ["2件","MisW",library.id,folder+"/資料A.pdf",folder+"/資料B.pdf"]) await expect(preview).toContainText(text);
  expect(api.post).toEqual([]);
  api.lost=true;await submit(page).click();
  await expect(page.locator("[data-original-receipt]")).toContainText("取り込み待ち");
  releaseHistory();
  expect(api.post).toHaveLength(1);
  expect(api.post[0].files).toEqual([{path:folder+"/資料A.pdf",generation:"100"},{path:folder+"/資料B.pdf",generation:"101"}]);
  api.receipt.files[0].status="verified";api.receipt.files[1].status="failed";api.receipt.files[1].error="取り込みが中断されました。";api.receipt.files[1].retryable=true;
  api.receipt.state="failed";api.receipt.retryable=true;
  await open(page);
  await expect(page.locator("[data-original-file][data-rag-status=verified]")).toContainText("資料A.pdf");
  await expect(page.locator("[data-original-file][data-rag-status=failed]")).toContainText("取り込みが中断されました。");
  await page.locator("[data-original-retry]").click();
  await expect(page.locator("[data-original-file][data-rag-status=verifying]")).toContainText("検索への反映待ち");
  await expect(page.locator("[data-original-receipt]")).not.toContainText("登録が完了しました");
  api.receipt.files[1].status="verified";api.receipt.state="completed";
  await expect(page.locator("[data-original-receipt]")).toContainText("2 / 2 件完了",{timeout:15000});
  expect(api.post).toHaveLength(1);expect(api.retries).toHaveLength(1);
});

test("an outdated original asks for new folder confirmation and permission loss clears its receipt and filenames",async({page})=>{
  const api=await setup(page);await open(page);
  await original(page,"資料A.pdf").check();await page.locator("[data-material-original-review]").click();
  api.reject=true;await submit(page).click();
  await expect(page.getByRole("alert")).toContainText("原本が更新されました");
  await expect(original(page,"資料A.pdf")).not.toBeChecked();
  await expect(page.locator("[data-material-original-review]")).toBeDisabled();
  api.reject=false;await original(page,"資料A.pdf").check();await page.locator("[data-material-original-review]").click();await submit(page).click();
  await expect(page.locator("[data-original-receipt]")).toHaveCount(1);
  expect(api.post[0].batchId).not.toBe(api.post[1].batchId);
  expect(api.post[1].files).toEqual([{path:folder+"/資料A.pdf",generation:"200"}]);
  api.denied=true;await page.locator("[data-original-refresh]").click();
  await expect(page.locator(".materialBrowser")).not.toContainText("資料A.pdf");
  await expect(page.locator("[data-original-receipt]")).toHaveCount(0);
});

test("a receipt claiming completion for the wrong document cannot mark an original as registered",async({page})=>{
  const api=await setup(page);await page.setViewportSize({width:390,height:844});await open(page);
  const select=original(page,"資料A.pdf");
  await select.focus();await select.press("Space");await expect(select).toBeChecked();await expect(select).toBeFocused();
  await page.locator("[data-material-original-review]").click();await submit(page).click();
  const progress=page.locator("[data-original-receipt]");
  await expect(progress).toContainText("取り込み待ち");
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
  await page.route("**/originals?**", route => {
    pageReads++;
    const more = new URL(route.request().url()).searchParams.has("page_token");
    const row = more && api.receipt?.state === "completed" ? {...second,registrationStatus:"registered",documentId:"doc-0"} : second;
    return route.fulfill({json:{folders:[],files:[more?row:first],nextPageToken:more?"":"page-2"}});
  });
  await open(page);
  await page.locator("[data-material-more]").click();
  await original(page,second.name).check();
  await page.locator("[data-material-original-review]").click();
  await submit(page).click();
  await expect(page.locator("[data-original-receipt]")).toBeVisible();
  await original(page,first.name).check();
  const before = pageReads;
  api.receipt.state="completed";api.receipt.files[0].status="verified";
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(page.locator("[data-original-receipt]")).toContainText("1 / 1 件完了");
  await expect(original(page,second.name)).toBeDisabled();
  await expect(original(page,first.name)).toBeChecked();
  expect(pageReads).toBe(before+2);
  expect(api.post).toHaveLength(1);
});
