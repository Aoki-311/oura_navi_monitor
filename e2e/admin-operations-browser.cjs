const { reportOption } = require("./export-menu.cjs");
const { chromium, expect } = require("playwright/test");
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");

async function main() {
  const baseURL = "http://127.0.0.1:" + (process.env.MONITOR_LOCAL_PORT || "18983");
  const browser = await chromium.launch({executablePath: process.env.MONITOR_CHROMIUM_EXECUTABLE});
  const ctx = await browser.newContext({baseURL, extraHTTPHeaders: {"x-monitor-admin-email":"admin@example.invalid"}});
  const page = await ctx.newPage();
  page.setDefaultTimeout(90000);
  page.on("pageerror", error => console.error(error));
  const receipt = {};
  try {
    const unauth = await browser.newContext({baseURL});
    for (const path of ["/dashboard", "/api/admin/users", "/api/export/jobs/sample/download"]) {
      const r = await unauth.request.get(path, {headers: {"x-goog-authenticated-user-email": "admin@example.invalid"}});
      assert.equal(r.status(), 401);
    }
    await unauth.close();
    const ordinary = await browser.newContext({baseURL, extraHTTPHeaders: {"x-monitor-admin-email": "employee@example.invalid"}});
    assert.equal((await ordinary.request.get("/dashboard")).status(), 403);
    await ordinary.close();
    receipt.signedAdmin = (await page.goto("/dashboard?page=management")).status();
    assert.equal(receipt.signedAdmin, 200);
    await page.locator("#newUser").click();
    const form = page.getByRole("dialog");
    await form.locator('[name="name"]').fill("地域検証");
    const email = "branch-" + Date.now() + "@example.invalid";
    await form.locator('[name="email"]').fill(email);
    await form.locator('[name="role"]').selectOption("社員MR");
    await form.locator('[name="department"]').selectOption("MR(DM)");
    const workplace = form.locator('[name="workplace"]');
    await workplace.fill("新湯");
    await workplace.press("Tab");
    await expect(form.locator("#scopeImpact")).toContainText("管理対象の支店");
    await expect(form.locator('[type="submit"]')).toBeDisabled();
    const raw = { name:"地域検証",email,role:"社員MR",department:"MR(DM)",area:"関東A",workplace:"新湯",
                  mr_experience:"1年",expected_scope_policy_version:"summary_department_v3" };
    const invalid = await ctx.request.post("/api/admin/users", {data:raw});
    assert.ok([400,409,422].includes(invalid.status()), String(invalid.status()));
    await workplace.fill("新 潟支店");
    await workplace.press("Tab");
    await expect(form.locator('[name="area"]')).toHaveValue("関東A");
    await form.locator('[name="mr_experience"]').fill("1年");
    await expect(form.locator('[type="submit"]')).toBeEnabled();
    const [created] = await Promise.all([page.waitForResponse(r=>r.url().endsWith("/api/admin/users") && r.request().method()==="POST"),form.locator('[type="submit"]').click()]);
    assert.equal(created.status(),201, await created.text());
    const user=await created.json();
    assert.match(user.managementRef,/^mg1_/);
    assert.equal(user.rosterId, undefined);
    assert.equal(user.area,"関東A");
    assert.equal(user.workplace,"新潟");
    receipt.branch = {invalidStatus:invalid.status(), canonical:user.workplace, area:user.area};
    const legacy = await ctx.request.get("/dashboard?roster=private%40example.invalid&overview_q=private%40example.invalid&page=overview",{maxRedirects:0});
    assert.equal(legacy.status(),303); assert.equal(legacy.headers().location,"/dashboard?page=overview");
    await page.goto("/dashboard");
    await expect(reportOption(page, "overview_users")).toBeEnabled({timeout: 90000});
    const ref = "private@example.invalid";
    const sent=[];
    page.on("request",r=>sent.push(decodeURIComponent(r.url())+" "+(r.postData()||"")));
    const search=page.locator("#overviewUserSearch");
    await search.fill(ref);
    await expect(search).toHaveAttribute("aria-invalid","true");
    await expect(page.locator("[data-roster-hint]").first()).toContainText("利用者番号");
    assert.ok(!page.url().includes("private"));
    const analysisNumber = await page.locator("[data-roster]:visible").evaluateAll(buttons =>
      buttons.map(button => button.dataset.roster).find(number => /^[a-f0-9]{5}$/.test(number)));
    assert.ok(analysisNumber, "expected a published analytics number");
    const wait=page.waitForResponse(r=>new URL(r.url()).searchParams.get("q")===analysisNumber);
    await search.fill(analysisNumber);
    assert.equal((await wait).status(),200);
    await expect(page).toHaveURL(new RegExp("overview_q="+analysisNumber));
    await page.reload();
    await expect(search).toHaveValue(analysisNumber);
    await page.goto("/dashboard?page=user");
    const choice=page.locator("#userSearch");
    await choice.fill(ref);
    await expect(choice).toHaveAttribute("aria-invalid","true");
    await page.goBack();
    await expect(search).toHaveValue(analysisNumber);
    assert.ok(!sent.some(value=>value.includes(ref)));
    receipt.privateSearch = {legacyRedirect:303, privateInputTransmitted:false, validQueryAndHistory:true};
    const marker=page.locator('[data-area-key="本社・虎ノ門"].mapMarker');
    await marker.scrollIntoViewIfNeeded();
    await marker.focus(); await marker.press("Enter");
    await expect(page.locator(".mapTooltip:visible")).toContainText("本部は集計対象外");
    assert.ok(!new URL(page.url()).searchParams.has("area"));
    const colors=await page.evaluate(async()=>{
      const {deviceChart} = await import("/dashboard-assets/components/charts.js");
      const data = [{key:"desktop",label:"PC",count:9},{key:"mobile",label:"モバイル",count:1}];
      function mapping(rows) {
        const host=document.createElement("div"),canvas=document.createElement("canvas");
        host.append(canvas); document.body.append(host);
        const chart=deviceChart(canvas,rows,"テスト");
        const result=Object.fromEntries(chart.data.labels.map((key,i)=>[key,chart.data.datasets[0].backgroundColor[i]]));
        chart.destroy();host.remove();return result;
      }
      return [mapping(data),mapping([...data].reverse())];
    });
    assert.deepEqual(colors[0],colors[1]);receipt.devices=colors[0];receipt.headquarters="本部は集計対象外";
    await fs.writeFile(process.argv[2],JSON.stringify(receipt,null,2)+"\n");
  } finally {await browser.close();}
}
main().catch(e=>{console.error(e);process.exitCode=1;});
