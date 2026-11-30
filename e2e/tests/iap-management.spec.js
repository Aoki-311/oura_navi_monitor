const { test, expect } = require("@playwright/test");
const { installApiMocks, managedUsers } = require("./fixtures");

const user = managedUsers.users[0];
const id = "a".repeat(32);
const receipt = (state, outcome, grant = true) => ({id, state,
  actions:[{email:user.email, grant, state, outcome}]});

async function newUser(page, email) {
  await page.goto("/dashboard?page=management");
  await page.locator("#newUser").click();
  const form = page.locator("#userForm");
  await form.locator("[name=name]").fill("入力された別の氏名");
  await form.locator("[name=email]").fill(email);
  await form.locator("[name=area]").selectOption("関西");
  await form.locator("[name=workplace]").fill("大阪");
  await form.locator("[name=role]").selectOption("社員MR");
  await form.locator("[name=department]").selectOption("MR(DM)");
  await form.getByRole("button",{name:"保存",exact:true}).click();
}

test("registered email keeps its existing profile and shows the actual conditional or direct IAP result", async ({page}) => {
  await installApiMocks(page);
  let creates = 0;
  await page.route(/\/api\/admin\/users$/, route => {
    if (route.request().method() !== "POST") return route.fallback();
    creates += 1;
    return route.fulfill({json:{...user,registrationOutcome:"already_registered",
      iapSync:receipt("pending",null)}});
  });
  await page.route(/\/api\/admin\/iap-sync\/[a-f0-9]+$/, route => route.fulfill({json:receipt("done","already_conditional")}));
  await newUser(page,user.email);
  await expect(page.locator("#iapRosterResult")).toContainText("登録済み");
  await expect(page.locator("#iapSyncDialog")).toHaveAttribute("data-state","done");
  await expect(page.locator("#iapSyncStatus")).toContainText("条件付きの個別権限が既にあります");
  expect(creates).toBe(1);
  await page.keyboard.press("Escape");
  await expect(page.locator("#managementUserResults")).toContainText(user.name);
  await expect(page.locator("#managementUserResults")).not.toContainText("入力された別の氏名");
});

test("a duplicate inactive registration stays inactive and never requests IAP",async({page})=>{
  const inactive = {...user,isActive:false,userMapScopeEnabled:false,globalScopeEnabled:false};
  await installApiMocks(page,{managedUsersOverride:{users:[inactive]}});
  let iapReads = 0;
  await page.route(/\/api\/admin\/iap-sync/,route=>{iapReads++;return route.abort();});
  await page.route(/\/api\/admin\/users$/,route=>route.request().method() === "POST"
    ? route.fulfill({json:{...inactive,registrationOutcome:"already_inactive",iapSync:null}}) : route.fallback());
  await newUser(page,user.email);
  await expect(page.locator("#iapSyncDialog")).toHaveAttribute("data-state","recorded");
  await expect(page.locator("#iapRosterResult")).toContainText("停用中");
  await expect(page.locator("#iapSyncRetry")).toBeHidden();
  expect(iapReads).toBe(0);
});

test("an unconfirmed Job start can be retried and only verified direct access is shown as complete",async({page})=>{
  const pending = {...receipt("pending",null),message:"開始を確認できません。再試行できます。"};
  let current = pending, retries = 0;
  await installApiMocks(page);
  await page.route(/\/api\/admin\/iap-sync(?:\?.*)?$/,route=>route.fulfill({json:{operations:[current]}}));
  await page.route(/\/api\/admin\/iap-sync\/[a-f0-9]+$/,route=>route.fulfill({json:current}));
  await page.route(/\/api\/admin\/iap-sync\/[a-f0-9]+\/retry$/,route=>{
    expect(route.request().method()).toBe("POST");
    retries++;
    current = receipt("done","already_granted");
    return route.fulfill({json:current});
  });
  await page.setViewportSize({width:390,height:844});
  await page.goto("/dashboard?page=management");
  await page.locator("#openIapActivity").click();
  await page.getByRole("button",{name:new RegExp(user.email)}).click();
  await expect(page.locator("#iapSyncStatus")).toContainText(pending.message);
  await page.locator("#iapSyncRetry").click();
  await expect(page.locator("#iapSyncStatus")).toContainText("既に利用権限があります");
  await expect(page.locator("#iapSyncStatus")).not.toContainText(pending.message);
  await expect(page.locator("#iapSyncRetry")).toBeHidden();
  expect(retries).toBe(1);
  expect(await page.locator("#iapSyncDialog").evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  await page.keyboard.press("Escape");
  await expect(page.locator("#openIapActivity")).toBeFocused();
});

test("an incomplete revoke receipt never reports that access was removed",async({page})=>{
  let complete = false;
  const failed = {...receipt("failed",null,false),message:"権限を確認できません。"};
  await installApiMocks(page);
  await page.route(/\/api\/admin\/iap-sync(?:\?.*)?$/,route=>route.fulfill({json:{operations:[failed]}}));
  await page.route(/\/api\/admin\/iap-sync\/[a-f0-9]+$/,route=>route.fulfill({json:complete?receipt("done","already_absent",false):failed}));
  await page.route(/\/api\/admin\/iap-sync\/[a-f0-9]+\/retry$/,route=>{
    complete = true;
    return route.fulfill({json:receipt("done","granted",false)});
  });
  await page.goto("/dashboard?page=management");
  await page.locator("#openIapActivity").click();
  await page.getByRole("button",{name:new RegExp(user.email)}).click();
  await expect(page.locator("#iapSyncStatus")).toContainText(failed.message);
  await page.locator("#iapSyncRetry").click();
  await expect(page.locator("#iapSyncDialog")).toHaveAttribute("data-state","unverified");
  await page.locator("#iapSyncRefresh").click();
  await expect(page.locator("#iapSyncStatus")).toContainText("既に解除されています");
});
