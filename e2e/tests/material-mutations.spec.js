const { test, expect } = require("@playwright/test");
const lib = {id:"lcs-product-base_1791122993584",bu:"lcs",folder:"product_base",bucket:"lcs_rag_source"};
const batchId = "12345678-aaaa-4bbb-8ccc-123456789abc", fileId = "22345678-aaaa-4bbb-8ccc-123456789abc";
const old = name => ({path: lib.folder + "/" + name, docId: name === "資料A.pdf" ? "indexed-a" : "indexed-b", generation:"123"});
const uploaded = {batchId, library:lib.id, bu:lib.bu, mode:"replace", prefix:lib.folder, state:"awaiting_confirmation",
  files:[{fileId, relativePath:"資料A.pdf", targetPath:old("資料A.pdf").path, old:old("資料A.pdf"), status:"uploaded"}]};

async function fixture(page, withUpload=false) {
  const api = {receipt:null, posts:[], transform:x=>x, loseAck:false, legacy:"not_started", reject:false};
  await page.route("**/api/admin/materials/**", async route => {
    const req=route.request(), url=new URL(req.url()), parts=url.pathname.split("/").slice(4);
    const send=(json,status=200)=>route.fulfill({json,status});
    expect(url.searchParams.get("bu")).toBe("lcs");
    if (parts[0]==="libraries") return send({libraries:[lib],uploadEnabled:true,registrationEnabled:true,registrationBackground:true,
      mutationEnabled:true,mutationBackground:true,maxFileBytes:31457280,maxFiles:100});
    expect(parts[0]).toBe(lib.id);
    if (parts[1]==="folders") return send({folders:[],files:[],nextPageToken:""});
    if (parts[1]==="lookup") {
      const name=url.searchParams.get("q"),o=old(name);
      return send({complete:true,truncated:false,matches:name==="未登録.pdf"?[]:[{name,path:o.path,docIds:[o.docId],generation:o.generation,
        uri:"gs://"+lib.bucket+"/"+o.path,selectable:true,sourceStatus:"present",indexStatus:"present"}]});
    }
    if (parts[1]==="uploads") {
      expect(req.method()).toBe("GET");
      if (!parts[2]) return send({batches:withUpload?[{...uploaded,fileCount:1}]:[],nextPageToken:""});
      if (!parts[3]) return send(uploaded);
      expect(parts[3]).toBe("registration"); expect(url.searchParams.get("existing_only")).toBe("true");
      return send({batchId,library:lib.id,bu:lib.bu,state:api.legacy, files:[{fileId,status:api.legacy==="completed"?"verified":"pending"}]});
    }
    expect(parts[1]).toBe("mutations");
    if (req.method()==="GET") {
      if (api.reject) return send({detail:"forbidden"},403);
      if (!parts[2]) return send({operations:api.receipt?[{...api.receipt,fileCount:api.receipt.files.length}]:[],nextPageToken:""});
      return api.receipt?send(api.transform(api.receipt)):send({},404);
    }
    const body=req.postDataJSON();
    api.posts.push({path:parts.slice(2).join("/"),body});
    if (parts[3]==="advance") {
      expect(body).toEqual({retry:true});
      api.receipt.state="running";api.receipt.retryable=false;
      for (const f of api.receipt.files) if (f.status==="failed") {f.status="running";f.error="";}
    } else {
      expect(parts[2]).toBeUndefined();expect(body.confirmed).toBe(true);
      expect(body.items.every(f => f.old.generation==="123")).toBeTruthy();
      api.receipt={operationId:body.operationId,action:body.action,library:lib.id,bu:lib.bu,state:"running",retryable:false,
        files:body.items.map(f => ({fileId:f.fileId,path:f.old.path,...(body.action==="replace"?{newPath:f.old.path}:{}),status:"running",stage:"verifying_absence",error:""}))};
      if (api.loseAck) {api.loseAck=false;return route.abort();}
    }
    return send(api.receipt);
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
  expect(api.posts).toEqual([]);
  await confirm.locator("[data-material-mutation-cancel]").click();
  await page.locator("[data-material-delete-review]").click();
  api.loseAck=true;
  await page.locator("[data-material-mutation-confirm]").click();
  await expect(page.locator("[data-material-operation-state]")).toHaveAttribute("data-material-operation-state","running");
  expect(api.posts[0].body.items.map(row=>row.old)).toEqual([old("資料A.pdf"),old("資料B.pdf")]);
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
  await expect(page.locator("[data-material-operation-state]")).toContainText("旧版が検索結果から消えたことを確認中");
  expect(api.posts[0].body).toEqual({operationId:batchId,action:"replace",confirmed:true,batchId,items:[{fileId,old:old("資料A.pdf")}]});
  await finished(page,api);
  await open(page,"replace");
  await expect(page.locator("[data-material-operation-state]")).toContainText("1件の差し替えが完了しました");
  await page.locator("[data-material-replacement-review]").click();
  await expect(page.locator("[data-material-mutation-confirm]")).toHaveCount(0);
  expect(api.posts).toHaveLength(1);
});

test("previous registration stays visible and refuses an overlapping cutover",async({page})=>{
  const api=await fixture(page,true);api.legacy="completed";
  await open(page,"replace");
  await expect(page.locator("[data-material-registration-state]")).toContainText("1件の登録が完了しました");
  await expect(page.locator("[data-material-replacement-review]")).toHaveCount(0);
  expect(api.posts).toEqual([]);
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
