// Browser acceptance on the locally staged recovery revision.
const {chromium, expect} = require("playwright/test");
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");

async function main() {
  const origin = process.argv[2], dir = process.argv[3];
  assert.equal(new URL(origin).hostname, "127.0.0.1");
  const browser = await chromium.launch(process.env.CHROMIUM_EXECUTABLE ? {executablePath:process.env.CHROMIUM_EXECUTABLE} : {});
  const context = await browser.newContext({baseURL:origin});
  await context.addCookies([{url:origin, name:"demo_monitor_session", value:"local-admin", httpOnly:true}]);
  const page = await context.newPage();
  const keyMode = process.env.MONITOR_LOCAL_RECOVERY_KEY || "";
  const privateKey = "old.recovery.employee@example.invalid";
  const legacyId = keyMode === "email" ? "roster_" + require("node:crypto").createHash("sha256").update("monitor-legacy-person-v1\0" + privateKey).digest("hex").slice(0,40)
    : keyMode === "numeric" ? "local-03" : "roster_" + "a".repeat(20);
  const name = "回退検証社員", email = "recovery-employee@example.invalid";
  const report = {browser:browser.version()}, errors=[];
  page.on("pageerror", error => errors.push(error.message));
  const json = async(url) => {
    const response = await context.request.get(url);
    assert.equal(response.status(), 200, url + " " + await response.text());
    return response.json();
  };
  const noFields = (obj, forbidden) => {
    if (!obj || typeof obj !== "object") return;
    for (const [key,v] of Object.entries(obj)) {
      assert(!forbidden.has(key), "unexpected wire field " + key);
      noFields(v, forbidden);
    }
  };
  const checkAnonymous = (payload) => {
    const raw = JSON.stringify(payload);
    assert(!raw.includes(name) && !raw.includes(email) && !raw.includes(privateKey) && !raw.includes("mg1_"));
  };
  try {
    await fs.mkdir(dir, {recursive:true});
    const rid = (await json("/api/analytics/users/" + legacyId)).profile.rosterId;
    assert.match(rid, /^[0-9a-f]{5}$/);
    const redirect = await context.request.get("/dashboard?page=management&roster="+rid+"&management_q="+email,
                                               {maxRedirects:0});
    assert.equal(redirect.status(), 303);
    assert.equal(redirect.headers().location, "/dashboard?page=management");
    report.oldManagementLink=redirect.status();
    const managed = await json("/api/admin/users");
    noFields(managed, new Set(["rosterId","user_id","chat_user_id","roster_id"]));
    assert(!JSON.stringify(managed).includes(rid));
    const entry = managed.users.find(row=>row.email === email);
    assert.equal(entry.name,name); assert.match(entry.managementRef,/^mg1_/);
    await page.goto("/dashboard?page=management");
    const row=page.getByRole("row").filter({hasText:email});
    await expect(row).toContainText(name);
    await row.getByRole("button",{name:"編集"}).click();
    await expect(page.locator("#userForm input[name=name]")).toHaveValue(name);
    assert(!(await page.content()).includes(rid));
    await page.locator("#userForm input[name=name]").fill(name+"更新");
    const [mutation]=await Promise.all([
      page.waitForResponse(r=>r.request().method()==="PATCH" && r.url().endsWith(entry.managementRef)),
      page.locator('#userForm [type=submit]').click(),
    ]);
    assert.equal(mutation.status(),200,await mutation.text());
    const saved=await mutation.json();
    assert.equal(saved.managementRef,entry.managementRef);
    noFields(saved,new Set(["rosterId"]));
    assert(!JSON.stringify(saved).includes(rid));
    await expect(page.locator("#userForm")).toHaveCount(0);
    await expect(row).toContainText(name+"更新");
    const forbidden=await context.request.patch("/api/admin/users/"+rid,{data:{
      name:"disallowed",expected_scope_policy_version:entry.scopePolicyVersion,expected_updated_at:saved.updatedAt}});
    assert.equal(forbidden.status(),404);
    report.management={nativeEdit:mutation.status(), publicIdAddressing:forbidden.status(), postReadback:true};
    await page.screenshot({path:path.join(dir,"management.png")});

    const period="?preset=last_7d";
    const overview=await json("/api/analytics/overview/users"+period);
    const detail=await json("/api/analytics/users/"+rid+period);
    const news=await json("/api/news-usage/users/"+rid+period);
    const newsOverview=await json("/api/news-usage/overview"+period);
    const full=await json("/api/news-usage/report"+period);
    for (const data of [overview,detail,news,newsOverview,full]) checkAnonymous(data);
    assert.equal(overview.users[0].rosterId,rid);
    assert.equal(overview.users[0].userMessageCountInPeriod,1);
    assert.equal(detail.profile.rosterId,rid);
    assert.equal(news.totals.contentClicks,1);
    assert.equal(newsOverview.totals.contentClicks,1);
    assert(full.organizations.users.some(row=>row.rosterId===rid));
    await page.goto("/dashboard"+period);
    await expect(page.locator("#overviewUsers")).toContainText(rid);
    await expect(page.locator('[data-module="newsTrend"] canvas')).toHaveCount(1);
    assert(!(await page.content()).includes(email));
    assert(!(await page.locator("body").innerText()).includes(name));
    await page.screenshot({path:path.join(dir,"overview.png")});
    if (keyMode === "email") {
      for (const endpoint of ["/api/analytics/users/", "/api/news-usage/users/", "/api/trace/conversations?roster_id="]) {
        assert.equal((await context.request.get(endpoint + encodeURIComponent(privateKey))).status(),404);
      }
    }
    if (keyMode === "numeric") {
      const query=page.waitForResponse(r=>new URL(r.url()).pathname.endsWith("/overview/users")
        && new URL(r.url()).searchParams.get("q")===rid);
      await page.locator("#overviewUserSearch").fill(rid);
      const exact=await query;
      assert.equal(exact.status(),200);
      assert.deepEqual((await exact.json()).users.map(person=>person.rosterId),[rid]);
      await expect(page.locator("#overviewUserSearch")).toHaveValue(rid);
      assert(page.url().includes(rid));
      await page.locator('a[data-roster="' + rid + '"]').first().click();
      await expect(page.locator('[data-module="profile"]')).toContainText(rid);
      assert(page.url().includes(rid));
      await page.goBack(); await page.goForward();
      await expect(page.locator('[data-module="profile"]')).toContainText(rid);
      assert(page.url().includes(rid));
    } else {
      await page.goto("/dashboard?page=user&roster="+rid+"&preset=last_7d");
    }
    await expect(page.locator('[data-module="profile"]')).toContainText(rid);
    assert(!(await page.content()).includes(email));
    assert(!(await page.locator("body").innerText()).includes(name));
    await page.screenshot({path:path.join(dir,"person.png")});
    assert.deepEqual(errors,[]);
    report.legacyKeyMode=keyMode || "normal";
    report.analytics={overviewQuestions:1,personIdVisible:true,overviewNewsClicks:1,personNewsClicks:1,newsReportAnonymous:true};
    await fs.writeFile(path.join(dir,"recovery-privacy.json"),JSON.stringify(report,null,2));
  } finally { await browser.close(); }
}
main().catch(error=>{console.error(error); process.exitCode=1;});
