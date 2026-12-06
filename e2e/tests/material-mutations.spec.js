const { test, expect } = require("@playwright/test");
const lib = {id:"lcs-product-base_1791122993584",bu:"lcs",folder:"product_base",bucket:"lcs_rag_source"};
const batchId = "12345678-aaaa-4bbb-8ccc-123456789abc", fileId = "22345678-aaaa-4bbb-8ccc-123456789abc";
const old = name => ({path: lib.folder + "/" + name, docId: name === "資料A.pdf" ? "indexed-a" : "indexed-b", generation:"123"});
const uploaded = {batchId, library:lib.id, bu:lib.bu, mode:"replace", prefix:lib.folder, state:"awaiting_confirmation",
  files:[{fileId, relativePath:"資料A.pdf", targetPath:old("資料A.pdf").path, old:old("資料A.pdf"), status:"uploaded"}]};
const digest = "3".repeat(64), repairToken = "4".repeat(64);
const sharepointFolder = "https://365terumo.sharepoint.com/sites/materials/Shared%20Documents/製品情報/";
const sharepoint = sharepointFolder + "sales-and-training-information-".repeat(4) + "新版.pdf";
const oldSharepoint = sharepointFolder + "product-release-information-".repeat(4) + "旧版.pdf";
const review = {digest,groups:[
  {key:"classification",fields:[{key:"category",label:"カテゴリー",before:"取扱説明書",after:"取扱説明書",changed:false}]},
  {key:"products",fields:[{key:"owner",label:"帰属先の製品",before:"製品A",after:"製品A",changed:false}]},
  {key:"links",fields:[{key:"source_url",label:"原文リンク",before:oldSharepoint,after:sharepoint,changed:true}]},
]};

async function fixture(page, withUpload=false) {
  const api = {receipt:null, upload:uploaded, posts:[], transform:x=>x, loseAck:false, legacy:"not_started", reject:false};
  await page.route("**/api/admin/materials/**", async route => {
    const req=route.request(), url=new URL(req.url()), parts=url.pathname.split("/").slice(4);
    const send=(json,status=200)=>route.fulfill({json,status});
    const current=()=>api.receipt.state==="running" && !api.receipt.dispatch
      ? {...api.receipt, dispatch:{state:"running", token:"attempt-1", reason:"", canResume:false}} : api.receipt;
    expect(url.searchParams.get("bu")).toBe("lcs");
    if (parts[0]==="libraries") return send({libraries:[lib],uploadEnabled:true,registrationEnabled:true,registrationBackground:true,
      mutationEnabled:true,mutationBackground:true,maxFileBytes:31457280,maxFiles:100});
    expect(parts[0]).toBe(lib.id);
    if (parts[1]==="folders") return send({folders:[],files:[],nextPageToken:""});
    if (parts[1]==="lookup") {
      const name=url.searchParams.get("q"),o=old(name);
      return send({complete:true,truncated:false,matches:name==="未登録.pdf"?[]:[{name,path:o.path,docIds:[o.docId],generation:o.generation,
        uri:"gs://"+lib.bucket+"/"+o.path,selectable:true,deleteSelection:"a".repeat(64),
        sourceStatus:"present",indexStatus:"present"}]});
    }
    if (parts[1]==="uploads") {
      expect(req.method()).toBe("GET");
      if (!parts[2]) return send({batches:withUpload?[{...api.upload,fileCount:1}]:[],nextPageToken:""});
      if (!parts[3]) return send(api.upload);
      expect(parts[3]).toBe("registration"); expect(url.searchParams.get("existing_only")).toBe("true");
      return send({batchId,library:lib.id,bu:lib.bu,state:api.legacy, files:[{fileId,path:api.upload.files[0].targetPath,status:api.legacy==="completed"?"verified":"pending"}]});
    }
    expect(parts[1]).toBe("mutations");
    if (req.method()==="GET") {
      if (api.reject) return send({detail:"forbidden"},403);
      if (!parts[2]) return send({operations:api.history ?? (api.receipt?[{...api.receipt,fileCount:api.receipt.files.length}]:[]),nextPageToken:""});
      return api.receipt?send(api.transform(current())):send({},404);
    }
    const body=req.postDataJSON();
    api.posts.push({path:parts.slice(2).join("/"),body});
    if (parts[3]==="files" && parts[5]==="confirm-metadata") {
      expect(parts[4]).toBe(fileId);
      expect(body).toEqual({confirmed:true,digest});
      expect(api.receipt.state).toBe("reviewing_metadata");
      api.receipt.state="running";
      api.receipt.files[0]={...api.receipt.files[0],status:"running",stage:"verifying_absence",recoveryActions:[]};
    } else if (parts[3]==="files" && parts[5]==="recover") {
      expect(parts[4]).toBe(fileId);
      expect(body).toEqual({action:"retain",token:repairToken});
      api.receipt.state="running";
      Object.assign(api.receipt.files[0], {stage:"verifying_retained_original", status:"running", recoveryActions:[], error:""});
    } else if (parts[3]==="advance" && api.receipt.dispatch?.canResume) {
      expect(body).toEqual({retry:false,dispatchToken:api.receipt.dispatch.token});
      api.receipt.dispatch={state:"accepted",reason:"",token:"accepted",canResume:false};
    } else if (parts[3]==="advance") {
      expect(body).toEqual({retry:true});
      api.receipt.state="running";api.receipt.retryable=false;
      for (const f of api.receipt.files) if (f.status==="failed") {f.status="running";f.error="";}
    } else {
      expect(parts[2]).toBeUndefined();expect(body.confirmed).toBe(true);
      expect(body.items.every(f => f.old.generation==="123")).toBeTruthy();
      api.receipt={operationId:body.operationId,action:body.action,library:lib.id,bu:lib.bu,state:"running",retryable:false,
        files:body.items.map(f => ({fileId:f.fileId,path:f.old.path,...(body.action==="replace"?{newPath:f.old.path}:{}),status:"running",stage:"verifying_absence",error:""}))};
      if (body.action==="replace") {
        api.receipt.state="reviewing_metadata";
        api.receipt.files[0]={...api.receipt.files[0],status:"reviewing_metadata",stage:"reviewing_metadata",
          metadataReview:review,recoveryActions:["restore"],recoveryToken:repairToken};
      }
      if (api.interrupted) {
        api.receipt.state="running";
        api.receipt.dispatch=api.interrupted;
        Object.assign(api.receipt.files[0],{status:"pending",stage:"queued"});
      }
      if (api.loseAck) {api.loseAck=false;return route.abort();}
    }
    return send(current());
  });
  return api;
}

async function open(page, mode) {
  await page.goto("/dashboard?page=materials");
  await page.locator('[data-material-bu="lcs"]').click();
  await page.locator('[data-material-library="'+lib.id+'"]').click();
  await page.locator('[data-material-mode="'+mode+'"]').click();
}
async function find(page,i,name) {
  const row=page.locator("[data-material-pair]").nth(i);
  await row.locator("[data-material-query]").fill(name);
  await row.locator("[data-material-find]").click();
  await expect(row.locator("[data-material-results]")).toBeVisible();
  return row;
}
async function finished(page,api) {
  api.receipt.state="completed";
  for(const f of api.receipt.files){f.status="completed";f.stage="completed";f.error="";}
  await expect(page.locator("[data-material-operation-state]")).toHaveAttribute("data-material-operation-state","completed",{timeout:20000});
}

test("bulk deletion confirms precisely the displayed IDs, survives missing acknowledgement and resumes a partial failure",async({page})=>{
  const api=await fixture(page);
  await open(page,"delete");
  await find(page,0,"資料A.pdf");
  await page.locator("[data-material-plus]").click();
  const second=await find(page,1,"未登録.pdf");
  await expect(second).toContainText("該当する資料はありません");
  await expect(page.locator("[data-material-delete-review]")).toBeDisabled();
  await find(page,1,"資料B.pdf");
  await page.locator("[data-material-delete-review]").click();
  const confirm=page.locator("[data-material-mutation-review]");
  await expect(confirm).toContainText("2件の削除を確認");
  for(const id of ["indexed-a","indexed-b"]) await expect(confirm).toContainText(id);
  await expect(confirm.getByText("削除する原本の版　123")).toHaveCount(2);
  expect(api.posts).toEqual([]);
  await confirm.locator("[data-material-mutation-cancel]").click();
  await page.locator("[data-material-delete-review]").click();
  api.loseAck=true;
  await page.locator("[data-material-mutation-confirm]").click();
  await expect(page.locator("[data-material-operation-state]")).toHaveAttribute("data-material-operation-state","running");
  expect(api.posts[0].body.items.map(row=>row.old)).toEqual([old("資料A.pdf"),old("資料B.pdf")]);
  expect(api.posts[0].body.items.map(row=>row.deleteSelection)).toEqual(["a".repeat(64),"a".repeat(64)]);
  api.receipt.files[0].status="completed";api.receipt.files[0].stage="completed";
  api.receipt.files[1].status="failed";api.receipt.files[1].error="検索結果の更新を待っています。";
  api.receipt.state="failed";api.receipt.retryable=true;
  await open(page,"delete");
  await expect(page.locator("[data-material-operation-state]")).toContainText("1 / 2 件完了");
  await expect(page.locator("[data-material-operation-state]")).toContainText(api.receipt.files[1].error);
  await page.locator("[data-material-mutation-retry]").click();
  await expect(page.locator("[data-material-operation-state]")).toHaveAttribute("data-material-operation-state","running");
  await finished(page,api);
  expect(api.posts.map(row=>row.path)).toEqual(["",api.receipt.operationId+"/advance"]);
});

test("same-name cutover uses the staged replacement, shows consent before dispatch and waits for verified old absence",async({page})=>{
  const api=await fixture(page,true);
  await open(page,"replace");
  const row=await find(page,0,"資料A.pdf");
  await expect(row.locator("[data-material-new-file]")).toHaveCount(1);
  await expect(page.locator("[data-material-register]")).toHaveCount(0);
  await page.locator("[data-material-replacement-review]").click();
  const confirm=page.locator("[data-material-mutation-review]");
  await expect(confirm).toContainText("indexed-a");
  await expect(confirm).toContainText("新版　product_base/資料A.pdf");
  expect(api.posts).toEqual([]);
  await confirm.locator("[data-material-mutation-confirm]").click();
  const metadata=page.locator("[data-material-metadata-review]");
  await expect(metadata.locator('[data-material-review-group="classification"]')).toContainText("取扱説明書");
  await expect(metadata.locator('[data-material-review-group="products"]')).toContainText("製品A");
  await expect(metadata.locator('[data-material-review-group="links"]')).toContainText("1 項目変更");
  const links=metadata.getByRole("link");
  await expect(links.nth(0)).toHaveAttribute("href",new URL(oldSharepoint).href);
  await expect(links.nth(1)).toHaveAttribute("href",new URL(sharepoint).href);
  const initialViewport=page.viewportSize();
  for (const width of [1440,390]) {
    await page.setViewportSize({width,height:900});
    const boxes=await links.evaluateAll(anchors=>anchors.map(a=>{
      const cell=a.closest("td").getBoundingClientRect(), text=document.createRange();
      text.selectNodeContents(a);
      const lines=[...text.getClientRects()];
      return {top:cell.top,bottom:cell.bottom,lines:lines.length,
        contained:cell.left>=-.5 && cell.right<=innerWidth+.5 && lines.every(r=>r.left>=cell.left-.5 && r.right<=cell.right+.5)};
    }));
    expect(boxes.every(b=>b.contained && b.lines>1)).toBeTruthy();
    if (width===390) expect(boxes[1].top).toBeGreaterThanOrEqual(boxes[0].bottom-.5);
  }
  await page.setViewportSize(initialViewport);
  expect(api.posts).toHaveLength(1);
  await page.locator("[data-material-recovery-action=restore]").click();
  await expect(page.locator("[data-material-recovery-confirm]")).toBeVisible();
  await page.locator("[data-material-recovery-cancel]").click();
  expect(api.posts).toHaveLength(1);
  await page.locator("[data-material-metadata-confirm]").click();
  await expect(page.locator("[data-material-operation-state]")).toContainText("旧版が検索結果から消えたことを確認中");
  expect(api.posts[0].body).toEqual({operationId:batchId,action:"replace",confirmed:true,batchId,items:[{fileId,old:old("資料A.pdf")}]});
  await finished(page,api);
  await open(page,"replace");
  await expect(page.locator("[data-material-operation-state]")).toContainText("1件の差し替えが完了しました");
  await page.locator("[data-material-replacement-review]").click();
  await expect(page.locator("[data-material-mutation-confirm]")).toHaveCount(0);
  expect(api.posts.map(row=>row.path)).toEqual(["",`${batchId}/files/${fileId}/confirm-metadata`]);
});

test("previous registration stays visible and refuses an overlapping cutover",async({page})=>{
  const api=await fixture(page,true);api.legacy="completed";
  await open(page,"replace");
  await expect(page.locator("[data-material-registration-state]")).toContainText("1件の登録が完了しました");
  await expect(page.locator("[data-material-replacement-review]")).toHaveCount(0);
  expect(api.posts).toEqual([]);
});

test("a replacement awaiting search can report a PDF parse failure without offering another import", async ({page}) => {
  const api = await fixture(page);
  const file = {
    fileId, path:old("資料A.pdf").path, newPath:old("資料A.pdf").path,
    stage:"verifying_new", status:"running", error:""
  };
  api.receipt = {operationId:batchId, action:"replace", library:lib.id, bu:lib.bu,
    state:"running", retryable:false, files:[file]};
  await open(page, "replace");
  const progress = page.locator("[data-material-operation-state]");
  await expect(progress).toContainText("検索への反映待ち");

  api.receipt.state = "failed";
  Object.assign(file, {status:"failed", errorKind:"parse_failure",
    error:"PDFにパスワードが設定されていないか確認してください。", recoveryActions:["restore"], recoveryToken:repairToken});
  await page.locator("[data-material-mutation-refresh]").first().click();
  await expect(progress).toContainText("登録失敗");
  await expect(progress).toContainText(file.error);
  await expect(progress.getByRole("button", {name:"旧版に戻す"})).toBeVisible();
  await expect(progress.locator("[data-material-mutation-retry]")).toHaveCount(0);
  expect(api.posts).toEqual([]);
});

for (const operation of ["delete", "replace"]) {
  test(`${operation} shows the dispatch issue on the open receipt and reconciles one explicit restart`, async ({page})=>{
    const api=await fixture(page,operation==="replace");
    const reason="開始依頼の応答が途切れました。";
    api.interrupted={state:"uncertain", reason, token:"attempt-1", canResume:false};
    await open(page,operation);
    if (operation==="delete") {
      await find(page,0,"資料A.pdf");
      await page.locator("[data-material-delete-review]").click();
    } else await page.locator("[data-material-replacement-review]").click();
    await page.locator("[data-material-mutation-confirm]").click();
    await open(page,operation);
    const region=page.locator("[data-material-operation-state]");
    await expect(region).toHaveAttribute("data-material-dispatch-state","uncertain");
    await expect(region).toContainText(reason);
    const button=region.getByRole("button",{name:"この受付から再開",exact:true});
    await expect(button).toHaveCount(0);
    api.receipt.dispatch.canResume=true;
    await region.getByRole("button",{name:"最新の状況を確認"}).click();
    await expect(button).toBeVisible();
    const id=api.receipt.operationId;
    await button.evaluate(b=>{b.click();b.click();});
    await expect(region).toHaveAttribute("data-material-dispatch-state","accepted");
    await expect(region.locator("[data-material-mutation-resume]")).toHaveCount(0);
    api.receipt.dispatch={state:"running",reason:"",token:"accepted",canResume:false};
    await expect(region).toHaveAttribute("data-material-dispatch-state","running",{timeout:15000});
    expect(api.posts.map(p=>p.path)).toEqual(["",id+"/advance"]);
  });
}

test("the upload and replacement confirmation show the server's exact destination spelling", async ({page})=>{
  const api=await fixture(page,true);
  const filename="ガイド.pdf".normalize("NFD"), source=old(filename);
  api.upload={...uploaded, files:[{...uploaded.files[0], relativePath:"ガイド.PDF", targetPath:source.path, old:source}]};
  await open(page,"replace");
  await expect(page.locator("[data-material-target-path]")).toHaveText("保存先　"+source.path);
  await page.locator("[data-material-replacement-review]").click();
  const proposed=page.locator("[data-material-mutation-review]");
  await expect(proposed).toContainText("新版　"+source.path);
  expect(await proposed.innerText()).not.toContain("ガイド.PDF");
});

test("a receipt with incomplete metadata cannot authorize a cutover", async ({page}) => {
  const api = await fixture(page);
  const waiting = {fileId, path:old("資料A.pdf").path, newPath:old("資料A.pdf").path,
    stage:"reviewing_metadata", status:"reviewing_metadata", metadataReview:{digest, groups:review.groups.slice(0, 2)}};
  api.receipt = {operationId:batchId, action:"replace", library:lib.id, bu:lib.bu,
    state:"reviewing_metadata", retryable:false, files:[waiting]};
  await open(page, "replace");
  await expect(page.locator(".materialMutations")).toContainText("受付の内容を確認できません");
  await expect(page.locator("[data-material-metadata-confirm]")).toHaveCount(0);
  expect(api.posts).toEqual([]);
});

test("a historical restoration shows its current evidence and can resume only after confirmation", async ({page}) => {
  const api = await fixture(page);
  const row = {fileId, path:old("資料A.pdf").path, status:"restored", stage:"restored", archivedOriginal:true};
  api.receipt = {operationId:batchId, action:"replace", library:lib.id, bu:lib.bu,
    state:"restored", retryable:false, files:[row]};
  await open(page, "replace");
  const panel = page.locator("[data-material-operation-state]");
  await expect(panel.getByRole("heading")).toHaveText("復元の履歴");
  await expect(panel).toContainText("現在の原本は更新または移動されています");
  api.receipt.state = "running";
  api.receipt.observationOnly = true;
  Object.assign(row, {status:"running", stage:"awaiting_restore", archivedOriginal:false,
    observationOnly:true, recoveryToken:repairToken, recoveryActions:["restore"]});
  await page.locator("[data-material-mutation-refresh]").first().click();
  await panel.locator("[data-material-recovery-action=restore]").click();
  await expect(panel.locator("[data-material-recovery-confirm]")).toBeVisible();
  expect(api.posts).toEqual([]);
});

test("preserving an externally updated original waits for both ID checks and identifies the retained source", async ({page}) => {
  const api = await fixture(page);
  const row = {fileId, path:old("資料A.pdf").path, newPath:lib.folder+"/資料B.pdf",
    stage:"removing_old_source", status:"failed", error:"原本が更新されました。",
    recoveryToken:repairToken, recoveryActions:["retain"]};
  api.receipt = {operationId:batchId, action:"replace", library:lib.id, bu:lib.bu,
    state:"failed", retryable:false, files:[row]};
  await open(page, "replace");
  await expect(page.locator("[data-material-operation-state]")).toContainText("新版が検索でき、旧版の文書IDが検索結果から消えたこと");
  expect(api.posts).toEqual([]);
  await page.getByRole("button", {name:"更新された原本を残して終了"}).click();
  await expect(page.locator("[data-material-mutation-stage=verifying_retained_original]")).toBeVisible();
  expect(api.posts).toEqual([{path:`${batchId}/files/${fileId}/recover`, body:{action:"retain",token:repairToken}}]);
  row.keptConcurrentSource=true;
  await finished(page, api);
  await expect(page.locator("[data-material-operation-state]")).toContainText("更新された原本は元の場所に残しました。");
});

test("an unreadable operation does not offer writes and access loss clears all material names",async({page})=>{
  const api=await fixture(page);
  const tag={fileId,path:old("資料A.pdf").path,status:"running",stage:"verifying_absence",error:""};
  api.receipt={operationId:batchId,action:"delete",library:lib.id,bu:lib.bu,state:"running",retryable:false,files:[tag]};
  api.transform=r=>({...r,bu:"misw",state:"completed"});
  await open(page,"delete");
  await expect(page.locator(".materialMutations")).toContainText("受付の内容を確認できません");
  await expect(page.locator("[data-material-operation-state]")).toHaveCount(0);
  await find(page, 0, "資料A.pdf");
  await expect(page.locator("[data-material-delete-review]")).toBeDisabled();
  api.transform=r=>({...r,state:"completed"});
  await page.locator("[data-material-mutation-refresh]").click();
  await expect(page.locator(".materialMutations")).toContainText("受付の内容を確認できません");
  api.transform=r=>r;
  await page.locator("[data-material-mutation-refresh]").click();
  await expect(page.locator("[data-material-operation-state]")).toContainText("資料A.pdf");
  api.reject=true;
  await expect(page.getByText("ログイン状態と資料管理の権限を確認してください。")).toBeVisible({timeout:15000});
  await expect(page.getByText("資料A.pdf",{exact:false})).toHaveCount(0);
  expect(api.posts).toEqual([]);
});

test("returning to a completed replacement rechecks a retired ID without submitting another operation", async ({page}) => {
  const api = await fixture(page);
  const source = old("資料A.pdf");
  const file = {fileId, path:source.path, newPath:source.path, oldDocumentId:source.docId,
    status:"completed", stage:"completed"};
  api.receipt = {operationId:batchId, action:"replace", library:lib.id, bu:lib.bu,
    state:"completed", retryable:false, files:[file]};
  await open(page, "replace");
  const panel = page.locator("[data-material-operation-state]");
  await expect(panel).toHaveAttribute("data-material-operation-state", "completed");

  api.receipt.state = "failed";
  api.receipt.observationOnly = true;
  Object.assign(file, {status:"failed", stage:"verifying_absence", observationOnly:true,
    errorKind:"retired_document_visible", error:"旧版の文書IDが再び見つかりました。検索結果を再確認してください。"});
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(panel).toContainText("旧版の文書IDが再び見つかりました");
  await expect(panel).toContainText(source.docId);
  await expect(panel.locator("[data-material-mutation-retry], [data-material-recovery-action]")).toHaveCount(0);

  Object.assign(api.receipt, {state:"completed", observationOnly:false});
  Object.assign(file, {status:"completed", stage:"completed", observationOnly:false, error:"", errorKind:""});
  await expect(panel).toHaveAttribute("data-material-operation-state", "completed", {timeout:15000});
  expect(api.posts).toEqual([]);
});

test("a reopened rollback shows completion only after the old ID is searchable and the new ID is absent", async ({page}) => {
  const api = await fixture(page);
  const path = old("資料A.pdf").path;
  const file = {fileId, path, newPath:path, newDocumentId:"candidate", oldDocumentId:"indexed-a",
    stage:"verifying_restoration", status:"running", observationOnly:true};
  api.receipt = {operationId:batchId, action:"replace", library:lib.id, bu:lib.bu,
    state:"running", observationOnly:true, retryable:false, files:[file]};
  await open(page, "replace");
  const panel = page.locator("[data-material-operation-state]");
  await expect(panel).toContainText("旧版の原本と検索結果を照合中");
  await expect(panel).not.toContainText("旧版に復元済み");

  Object.assign(file, {status:"restored", stage:"restored", observationOnly:false, restoredReplacement:true});
  Object.assign(api.receipt, {state:"restored", observationOnly:false});
  await expect(panel).toContainText("旧版に復元済み", {timeout:15000});

  Object.assign(file, {status:"running", stage:"verifying_restoration", observationOnly:true, recoveryActions:[]});
  Object.assign(api.receipt, {state:"running", observationOnly:true});
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(panel).toContainText("旧版の原本と検索結果を照合中");
  await expect(panel).not.toContainText("旧版に復元済み");
  await expect(panel.locator("[data-material-recovery-action], [data-material-mutation-retry]")).toHaveCount(0);
  expect(api.posts).toEqual([]);
});

test("returning to a deletion refreshes the selected receipt and leaves unopened history unlabelled", async ({page}) => {
  const api = await fixture(page);
  const row = {fileId, path:old("資料A.pdf").path, oldDocumentId:"indexed-a", status:"completed", stage:"completed"};
  api.receipt = {operationId:batchId, action:"delete", library:lib.id, bu:lib.bu, state:"completed", retryable:false, files:[row]};
  api.history = [{...api.receipt, fileCount:1}, {...api.receipt, operationId:"33333333-aaaa-4bbb-8ccc-123456789abc", fileCount:2}];
  await open(page, "delete");
  const menu = page.locator("[data-material-mutation-select]");
  await expect(menu.locator("option:checked")).toContainText("完了");
  await expect(menu.locator("option").nth(1)).toHaveText("削除 2件");

  Object.assign(api.receipt, {state:"failed", observationOnly:true});
  Object.assign(row, {status:"failed", stage:"verifying_absence", errorKind:"delete_conflict", observationOnly:true});
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(menu.locator("option:checked")).toContainText("要確認");
  await expect(page.locator("[data-material-operation-state]")).toHaveAttribute("data-material-operation-state", "failed");
  expect(api.posts).toEqual([]);
});
