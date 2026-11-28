// Issue new exports in the actual archived v2 UI, then download and inspect each file.
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const { createHash } = require("node:crypto");
const { execFileSync } = require("node:child_process");
const { chromium } = require("playwright-core");

(async () => {
  const [origin, out] = process.argv.slice(2);
  assert.equal(new URL(origin).hostname, "127.0.0.1");
  await fs.mkdir(out, {recursive:true});
  const browser = await chromium.launch({executablePath:process.env.MONITOR_CHROME_PATH});
  const context = await browser.newContext({baseURL:origin, acceptDownloads:true});
  const page = await context.newPage();
  page.setDefaultTimeout(90000);
  const rid = "roster_" + "a".repeat(20);
  const receipts = [];
  async function save(file, label) {
    assert.equal(await file.failure(), null);
    const dest=path.join(out,label+".csv");
    await file.saveAs(dest);
    const raw=await fs.readFile(dest);
    assert.deepEqual([...raw.subarray(0,3)], [239,187,191]);
    const name=file.suggestedFilename();
    for (const field of ["roster_", "回退検証社員", "recovery-employee@", "社員名", "利用者番号", "分析ラベル", "メール"])
      assert(!(raw.toString("utf8")+name).includes(field), "private identity in "+label);
    const parser="import csv,json,sys\nwith open(sys.argv[1],encoding='utf-8-sig',newline='') as f: print(json.dumps(list(csv.DictReader(f))))";
    const rows=JSON.parse(execFileSync("python3",["-B","-c",parser,dest],{encoding:"utf8"}));
    return {rows, receipt:{filename:name,bytes:raw.length,sha256:createHash("sha256").update(raw).digest("hex"),rowCount:rows.length}};
  }
  async function news(label, expectedArea, expectedActions) {
    const action=page.locator("[data-news-export]");
    await action.waitFor();
    const started=page.waitForResponse(r=>new URL(r.url()).pathname==="/api/news-usage/report.csv");
    const saved=page.waitForEvent("download");
    await action.click();
    const response=await started;
    assert.equal(response.status(),200,await response.text());
    const q=new URL(response.url()).searchParams;
    assert.equal(q.get("area_key")||"",expectedArea);
    for(const k of ["start","end","expected_published_run_id","expected_roster_fingerprint"]) assert(q.get(k));
    const result=await save(await saved,label);
    const users=result.rows.filter(r=>r.record_type==="user");
    assert(users.every(r=>!r.key && !r.label));
    const actions=users.reduce((total,r)=>total+Number(r.actions||0),0);
    assert.equal(actions,expectedActions);
    receipts.push({label,status:200,actions,area:expectedArea,...result.receipt});
  }
  try {
    await context.addCookies([{name:"demo_monitor_session",value:"local-admin",url:origin,httpOnly:true}]);
    const jstDay=n=>new Date(Date.now()+9*3600000+n*86400000).toISOString().slice(0,10);
    for(const preset of ["last_7d","custom"]) for(const kind of ["overview_users","user_detail"]) {
      const query=new URLSearchParams();
      if(kind==="user_detail"){query.set("page","user");query.set("roster",rid);}
      if(preset==="custom"){query.set("preset",preset);query.set("start",jstDay(-2));query.set("end",jstDay(0));}
      const apiPath=kind==="user_detail" ? "/api/analytics/users/"+rid : "/api/analytics/overview/users";
      const loaded=page.waitForResponse(r=>new URL(r.url()).pathname===apiPath && r.ok());
      await page.goto("/dashboard?"+query,{waitUntil:"domcontentloaded"});
      const api=await (await loaded).json();
      const button=page.locator("#exportButton:enabled");
      await button.waitFor();
      const created=page.waitForResponse(r=>r.request().method()==="POST" && new URL(r.url()).pathname==="/api/export/jobs");
      const pending=page.waitForEvent("download");
      await button.click();
      const response=await created;
      assert.equal(response.status(),201,await response.text());
      const job=await response.json(), body=response.request().postDataJSON();
      assert(!("start" in body) && !("end" in body));
      assert.equal(body.expectedWindowStart,api.windowStart); assert.equal(body.expectedWindowEnd,api.windowEnd);
      assert.equal(body.expectedPublishedRunId,api.publishedRunId); assert.equal(body.preset,preset); assert.equal(body.kind,kind);
      const label=preset+"-"+kind;
      const got=await save(await pending,label);
      assert.equal(got.receipt.filename,job.filename); assert.equal(got.rows.length,job.rowCount);
      const questions=kind==="user_detail" ? Number(got.rows.find(row=>row["セクション"]==="個人サマリー" && row["項目"]==="質問数")?.["値"])
                                          : got.rows.reduce((n,row)=>n+Number(row["期間内質問数"]),0);
      assert.equal(questions,1);
      assert.equal(questions,kind==="user_detail" ? api.summary.questions : api.users.reduce((n,user)=>n+user.userMessageCountInPeriod,0));
      assert.equal(await page.locator("#exportDownload").getAttribute("href"),job.downloadUrl);
      assert.equal((await context.request.get(job.downloadUrl.replace(/\/download$/,""))).status(),200);
      const [repeated]=await Promise.all([page.waitForEvent("download"),page.locator("#exportDownload").click()]);
      assert.equal((await save(repeated,label+"-repeat")).receipt.sha256,got.receipt.sha256);
      receipts.push({label,questions,creationStatus:201,retried:true,...got.receipt});
      if(kind==="overview_users" && preset==="last_7d") await news("news-default","",1);
    }
    for(const [area,count] of [["関西",1],["関東",0]]) {
      await page.goto("/dashboard?area="+encodeURIComponent(area),{waitUntil:"domcontentloaded"});
      await news("news-area-"+count,area,count);
    }
    await fs.writeFile(path.join(out,"fresh-exports.json"),JSON.stringify({browser:browser.version(),receipts},null,2)+"\n");
  } catch(error) {
    console.error("Page:",page.url(), (await page.locator("body").innerText()).slice(-1200),receipts);
    throw error;
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});
