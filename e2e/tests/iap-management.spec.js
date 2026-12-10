const { test, expect } = require("@playwright/test");
const { installApiMocks, managedUsers, openManagedUser } = require("./fixtures");

const syncEnabled = { managementMetadataOverride: { iapRosterSyncEnabled: true } };
const user = managedUsers.users[0];
const id = "a".repeat(32);
const receipt = (state, outcome, grant = true) => ({id, state,
  actions:[{email:user.email, grant, state, outcome}]});
const duplicateSummary = "このメールアドレスはすでに登録されています。";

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

for (const [outcome, message] of [
  ["already_conditional", "条件付きの利用権限を確認しました（変更なし）"],
  ["already_listed", "利用者一覧を確認しました（変更なし）"],
  ["granted", "IAP の利用者一覧に追加しました"],
]) {
  test(`registered email keeps its profile and displays the ${outcome} IAP result`, async ({page}) => {
    await installApiMocks(page, syncEnabled);
    let creates = 0;
    await page.route(/\/api\/admin\/users(?:\?|$)/, route => {
      if (route.request().method() !== "POST") return creates
        ? route.fulfill({json:{users:[{...user, iapSync:receipt("pending",null)}]}}) : route.fallback();
      creates += 1;
      return route.fulfill({json:{...user,registrationOutcome:"already_registered",
        iapSync:receipt("pending",null)}});
    });
    await page.route(/\/api\/admin\/iap-sync\/[a-f0-9]+$/, route => route.fulfill({json:receipt("done",outcome)}));
    await newUser(page,user.email);
    const dialog = page.getByRole("dialog", {name:duplicateSummary});
    await expect(dialog).toHaveAttribute("data-state","done");
    await expect(dialog.getByRole("heading", {name:duplicateSummary, exact:true})).toHaveCount(1);
    await expect(page.getByText(duplicateSummary, {exact:true})).toHaveCount(1);
    const status = dialog.getByRole("status");
    await expect(status).not.toContainText("すでに登録");
    await expect(status.locator(".iapAccessEmail")).toHaveText(user.email);
    await expect(status.locator(".iapState")).toHaveText(message);
    if (outcome.startsWith("already_")) {
      await expect(status.locator("[data-motion=confirmed]")).toHaveCount(0);
      const animation = await status.locator(".iapStateMark").evaluate(el => getComputedStyle(el, "::after").animationName);
      expect(animation).toBe("none");
    }
    await expect(page.locator("#iapSyncRetry")).toBeHidden();
    expect(creates).toBe(1);
    await page.keyboard.press("Escape");
    await expect(page.locator("#managementUserResults")).toContainText(user.name);
    await expect(page.locator("#managementUserResults")).not.toContainText("入力された別の氏名");
  });
}

for (const scenario of ["old completed receipt", "wrong direction", "other email", "missing receipt", "reused pending receipt"]) {
  test(`a repeated registration distinguishes ${scenario} from its own confirmed access`, async ({page}) => {
    const pending = receipt("pending", null);
    const completed = receipt("done", "already_granted");
    const allowed = scenario === "reused pending receipt";
    const previous = allowed ? pending : scenario === "old completed receipt" ? completed : null;
    const candidate = scenario === "wrong direction" ? receipt("done", "already_absent", false)
      : scenario === "other email" ? {...completed, actions:[{...completed.actions[0], email:"other@example.invalid"}]}
      : scenario === "missing receipt" ? null : allowed ? pending : completed;
    let posted = false, polls = 0;
    await installApiMocks(page, {...syncEnabled, managedUsersOverride:{users:[{...user, iapSync:previous}]}});
    await page.route(/\/api\/admin\/users(?:\?|$)/, route => {
      if (route.request().method() === "POST") {
        posted = true;
        return route.fulfill({json:{...user, registrationOutcome:"already_registered", iapSync:candidate}});
      }
      return posted ? route.fulfill({json:{users:[{...user, iapSync:candidate}]}}) : route.fallback();
    });
    await page.route(/\/api\/admin\/iap-sync\/[a-f0-9]+$/, route => {
      polls++;
      return route.fulfill({json:completed});
    });
    await newUser(page, user.email);
    const popup = page.locator("#iapSyncDialog");
    await expect(popup).toHaveAttribute("data-state", allowed ? "done" : "unverified");
    if (allowed) {
      expect(polls).toBeGreaterThan(0);
      await expect(popup.getByRole("status").first()).toContainText("利用権限を確認しました");
    } else {
      expect(polls).toBe(0);
      await expect(popup.getByRole("status").first()).toContainText("利用権限が反映されたか、まだ確認できません");
      await expect(popup.locator(".iapStateMark")).toHaveCount(0);
      await expect(popup).not.toContainText("other@example.invalid");
    }
  });
}

test("deletion cannot reuse an old revocation from the archive readback", async ({page}) => {
  const prior = receipt("done", "revoked", false);
  const before = {...user, iapSync:prior};
  const after = {...before, isDeleted:true, isActive:false, globalScopeEnabled:false, userMapScopeEnabled:false,
    deletedAt:"2026-11-30T01:00:00Z", updatedAt:"2026-11-30T01:00:00Z"};
  let deleted = false;
  await installApiMocks(page,{...syncEnabled, managedUsersOverride:{users:[before]}});
  await page.route(/\/api\/admin\/users(?:\/[^?]*|\?.*|$)/, route => {
    if (route.request().method() === "DELETE") {
      deleted = true;
      return route.fulfill({json:after});
    }
    if (!deleted) return route.fallback();
    const archived = new URL(route.request().url()).searchParams.get("include_deleted") === "true";
    return route.fulfill({json:{users:archived ? [after] : []}});
  });
  await page.goto("/dashboard?page=management");
  await openManagedUser(page, user.managementRef);
  await page.locator("#deleteUser").click();
  await page.locator("#confirmDeleteUser").click();
  await expect(page.locator("#iapSyncDialog")).toHaveAttribute("data-state","unverified");
  await expect(page.locator("#iapSyncStatus")).not.toContainText("利用者一覧から削除しました");
  await expect(page.locator("#iapSyncStatus")).toContainText("まだ確認できません");
});

test("a duplicate inactive registration stays inactive and never requests IAP",async({page})=>{
  const inactive = {...user,isActive:false,userMapScopeEnabled:false,globalScopeEnabled:false};
  await installApiMocks(page,{...syncEnabled, managedUsersOverride:{users:[inactive]}});
  let iapReads = 0;
  await page.route(/\/api\/admin\/iap-sync/,route=>{iapReads++;return route.abort();});
  await page.route(/\/api\/admin\/users$/,route=>route.request().method() === "POST"
    ? route.fulfill({json:{...inactive,registrationOutcome:"already_inactive",iapSync:null}}) : route.fallback());
  await newUser(page,user.email);
  await expect(page.locator("#iapSyncDialog")).toHaveAttribute("data-state","recorded");
  await expect(page.locator("#iapSyncDialog").getByRole("heading")).toHaveText("このメールアドレスのユーザーは利用停止中です。");
  await expect(page.locator("#iapSyncStatus .iapStateMark")).toHaveCount(0);
  await expect(page.locator("#iapSyncRetry")).toBeHidden();
  expect(iapReads).toBe(0);
});

test("an unconfirmed Job start can be retried and only verified direct access is shown as complete",async({page})=>{
  const pending = {...receipt("pending",null),message:"IAP の処理依頼は保存済みです。開始を確認できません。再試行できます。",retryReason:"dispatch_unconfirmed"};
  let current = pending, retries = 0;
  await installApiMocks(page, syncEnabled);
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
  await expect(page.locator("#iapSyncStatus")).toContainText("処理が始まったか確認できませんでした");
  await page.locator("#iapSyncRetry").click();
  await expect(page.locator("#iapSyncStatus")).toContainText("利用権限を確認しました（変更なし）");
  await expect(page.locator("#iapSyncStatus")).not.toContainText(pending.message);
  await expect(page.locator("#iapSyncRetry")).toBeHidden();
  expect(retries).toBe(1);
  expect(await page.locator("#iapSyncDialog").evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  await page.keyboard.press("Escape");
  await expect(page.locator("#openIapActivity")).toBeFocused();
});

test("a recovery click during a poll does not rerun an already completed operation",async({page})=>{
  await installApiMocks(page,syncEnabled);
  const pending = {...receipt("pending",null),retryReason:"dispatch_unconfirmed"};
  let confirm;
  const gate = new Promise(resolve=>{confirm=resolve;});
  let retries = 0;
  await page.route(/\/api\/admin\/iap-sync(?:\?.*)?$/,route=>route.fulfill({json:{operations:[pending]}}));
  await page.route(/\/api\/admin\/iap-sync\/[a-f0-9]+$/,async route=>{
    await gate;
    return route.fulfill({json:receipt("done","already_listed")});
  });
  await page.route(/\/api\/admin\/iap-sync\/[a-f0-9]+\/retry$/,route=>{retries++; return route.abort();});
  await page.goto("/dashboard?page=management");
  await page.locator("#openIapActivity").click();
  const requested = page.waitForRequest(r=>r.url().endsWith("/iap-sync/"+id));
  await page.getByRole("button",{name:new RegExp(user.email)}).click();
  await requested;
  await page.locator("#iapSyncRetry").click();
  confirm();
  await expect(page.locator("#iapSyncDialog")).toHaveAttribute("data-state","done");
  await expect(page.locator("#iapSyncRetry")).toBeHidden();
  expect(retries).toBe(0);
});

test("an incomplete revoke receipt never reports that access was removed",async({page})=>{
  let complete = false;
  const failed = {...receipt("failed",null,false),message:"権限を確認できません。"};
  await installApiMocks(page, syncEnabled);
  await page.route(/\/api\/admin\/iap-sync(?:\?.*)?$/,route=>route.fulfill({json:{operations:[failed]}}));
  await page.route(/\/api\/admin\/iap-sync\/[a-f0-9]+$/,route=>route.fulfill({json:complete?receipt("done","already_absent",false):failed}));
  await page.route(/\/api\/admin\/iap-sync\/[a-f0-9]+\/retry$/,route=>{
    complete = true;
    return route.fulfill({json:receipt("done","granted",false)});
  });
  await page.goto("/dashboard?page=management");
  await page.locator("#openIapActivity").click();
  await page.getByRole("button",{name:new RegExp(user.email)}).click();
  await expect(page.locator("#iapSyncStatus")).toContainText("利用権限を確認できませんでした");
  await page.locator("#iapErrorDetails summary").click();
  await expect(page.locator("#iapErrorDetails li")).toHaveText(failed.message);
  await page.locator("#iapSyncRetry").click();
  await expect(page.locator("#iapSyncDialog")).toHaveAttribute("data-state","unverified");
  await page.locator("#iapSyncRefresh").click();
  await expect(page.locator("#iapSyncStatus")).toContainText("個別の利用権限はありません（変更なし）");
});

test("open history explains an empty queue and shows real progress when a receipt arrives",async({page})=>{
  await installApiMocks(page, syncEnabled);
  const started = new Date("2026-12-01T03:00:00Z");
  await page.clock.setFixedTime(started);
  let current = null;
  await page.route(/\/api\/admin\/iap-sync(?:\?.*)?$/,route=>route.fulfill({json:{operations:current ? [current] : []}}));
  await page.route(/\/api\/admin\/iap-sync\/[a-f0-9]+$/,route=>route.fulfill({json:current}));
  await page.goto("/dashboard?page=management");
  await page.locator("#openIapActivity").click();
  const dialog = page.locator("#iapSyncDialog");
  const status = dialog.getByRole("status");
  await expect(status).toHaveText("Monitor で受け付けた操作はまだありません。");
  await expect(dialog.locator(".iapStateMark")).toHaveCount(0);
  await page.locator("#iapSyncClose").click();
  current = receipt("pending",null);
  await page.locator("#openIapActivity").click();
  await dialog.getByRole("button",{name:new RegExp(user.email)}).click();
  await expect(dialog).toHaveAttribute("data-state","pending");
  await expect(status).toHaveAttribute("aria-live","polite");
  await expect(status.locator(".iapState")).toHaveText("処理の開始を待っています");
  await expect(status.locator(".iapStateMark")).toBeVisible();
  await expect(status.locator("[aria-valuenow]")).toHaveCount(0);
  await page.emulateMedia({reducedMotion:"no-preference"});
  const hasMotion = () => status.evaluate(el => el.getAnimations({subtree:true}).length > 0);
  const loopingEffects = () => status.evaluate(el => el.getAnimations({subtree:true})
    .filter(animation => animation.effect.getTiming().iterations === Infinity)
    .map(animation => animation.animationName).sort());
  await expect.poll(hasMotion).toBe(true);
  const pendingEffects = await loopingEffects();
  expect(pendingEffects.length).toBeGreaterThan(0);
  await page.emulateMedia({reducedMotion:"reduce"});
  await expect.poll(hasMotion).toBe(false);
  await expect(page.locator("#iapWaitHint")).toBeVisible();
  await page.emulateMedia({reducedMotion:"no-preference"});
  await expect.poll(loopingEffects).toEqual(pendingEffects);
  const activeEffect = await status.locator(".iapStateMark").evaluateHandle(mark => ({
    mark, loop:mark.getAnimations({subtree:true}).find(animation => animation.effect.getTiming().iterations === Infinity),
  }));
  await page.clock.setFixedTime(new Date(started.getTime()+90_000));
  await page.waitForResponse(r=>r.url().endsWith("/iap-sync/"+id) && r.request().method()==="GET");
  expect(await activeEffect.evaluate(({mark, loop}) => mark.isConnected && mark.getAnimations({subtree:true}).includes(loop))).toBe(true);
  await expect(page.locator("#iapSyncRetry")).toBeHidden();
  await expect(page.locator("#iapSyncRefresh")).toBeHidden();
  await expect(page.locator("#iapResume")).toBeHidden();
  await page.emulateMedia({reducedMotion:"reduce"});
  current = receipt("running",null);
  await expect(dialog).toHaveAttribute("data-state","running");
  await expect(status.locator(".iapState")).toHaveText("利用権限を確認しています");
  await expect(page.locator("#iapWaitHint")).toBeVisible();
  await expect(status.locator(".iapStateMark")).toBeVisible();
  await expect(dialog.getByText(/\d+\s*[%％]/)).toHaveCount(0);
  await expect.poll(hasMotion).toBe(false);
  await page.emulateMedia({reducedMotion:"no-preference"});
  await expect.poll(loopingEffects).not.toHaveLength(0);
  expect(await loopingEffects()).not.toEqual(pendingEffects);

  // Capture short completion effects even on machines where the assertion
  // reaches the dialog after the final frame has already been painted.
  await status.evaluate(el => {
    window.iapCompletionEffects = [];
    el.addEventListener("animationstart", event => {
      if (!event.target.closest('[data-action-state="done"]')) return;
      const style = getComputedStyle(event.target, event.pseudoElement || null);
      window.iapCompletionEffects.push({effect:event.animationName, iterations:style.animationIterationCount});
    });
  });
  current = receipt("done","granted");
  await expect(dialog).toHaveAttribute("data-state","done");
  await expect(status.locator(".iapState")).toHaveText("IAP の利用者一覧に追加しました");
  await expect.poll(() => page.evaluate(() => window.iapCompletionEffects.length)).toBeGreaterThan(0);
  expect(await page.evaluate(() => window.iapCompletionEffects.every(effect => effect.iterations === "1"))).toBe(true);
  await expect.poll(hasMotion).toBe(false);
  await expect(status.locator("[data-motion=confirmed]")).toHaveCount(0);
  const effectsAtRest = await page.evaluate(() => window.iapCompletionEffects.length);
  await page.emulateMedia({reducedMotion:"reduce"});
  await page.emulateMedia({reducedMotion:"no-preference"});
  expect(await status.locator(".iapStateMark").evaluate(el => getComputedStyle(el, "::after").animationName)).toBe("none");
  expect(await page.evaluate(() => window.iapCompletionEffects.length)).toBe(effectsAtRest);
  await expect(page.locator("#iapSyncRetry")).toBeHidden();
});

test("an interrupted status read preserves the last revoke state and recovers without resubmitting",async({page})=>{
  await installApiMocks(page,syncEnabled);
  const pending = receipt("pending",null,false);
  let reads = 0, writes = 0;
  await page.route(/\/api\/admin\/iap-sync(?:\?.*)?$/,route=>route.fulfill({json:{operations:[pending]}}));
  await page.route(/\/api\/admin\/iap-sync\/[a-f0-9]+$/,route=>{
    reads++;
    if (reads === 1) return route.fulfill({status:503,json:{}});
    if (reads === 2) return route.abort("internetdisconnected");
    return route.fulfill({json:receipt("done","revoked",false)});
  });
  await page.route(/\/api\/admin\/iap-sync\/[a-f0-9]+\/retry$/,route=>{ writes++; return route.abort(); });
  await page.goto("/dashboard?page=management");
  await page.locator("#openIapActivity").click();
  await page.getByRole("button",{name:new RegExp(user.email)}).click();
  await expect(page.locator("#iapPollNotice")).toBeVisible();
  await expect(page.locator("#iapSyncStatus .iapState")).toHaveText("利用停止の処理を待っています");
  await expect(page.locator("#iapSyncRetry")).toBeHidden();
  await expect(page.locator("#iapSyncStatus .iapState")).toHaveText("lcs-rag-app の利用者一覧から削除しました", {timeout:20000});
  await expect(page.locator("#iapPollNotice")).toBeHidden();
  expect(writes).toBe(0);
});

test("a stalled receipt can be resumed explicitly in history, without another roster change",async({page})=>{
  await installApiMocks(page,syncEnabled);
  let current = {...receipt("running",null),retryReason:"no_recent_progress"};
  let resumes = 0;
  await page.route(/\/api\/admin\/iap-sync(?:\?.*)?$/,route=>route.fulfill({json:{operations:[current]}}));
  await page.route(/\/api\/admin\/iap-sync\/[a-f0-9]+$/,route=>route.fulfill({json:current}));
  await page.route(/\/api\/admin\/iap-sync\/[a-f0-9]+\/retry$/,route=>{
    resumes++;
    current = receipt("done","already_listed");
    return route.fulfill({json:current});
  });
  await page.route(/\/api\/admin\/users(?:\?|$)/, route => route.request().method() === "POST"
    ? route.fulfill({json:{...user,registrationOutcome:"already_registered",iapSync:current}})
    : route.fulfill({json:{users:[{...user, iapSync:current}]}}));
  await newUser(page,user.email);
  await expect(page.locator("#iapSyncDialog")).toHaveAttribute("data-state","running");
  await expect(page.locator("#iapSyncRetry")).toBeHidden();
  await expect(page.locator("#iapStallRecovery")).toBeHidden();
  await page.locator("#iapSyncClose").click();
  await page.locator("#openIapActivity").click();
  await page.getByRole("button",{name:new RegExp(user.email)}).click();
  await expect(page.locator("#iapSyncRetry")).toBeHidden();
  await expect(page.locator("#iapResume")).toBeHidden();
  await page.locator("#iapStallRecovery summary").click();
  await page.locator("#iapResume").click();
  await expect(page.locator("#iapSyncDialog")).toHaveAttribute("data-state","done");
  await expect(page.locator("#iapStallRecovery")).toBeHidden();
  expect(resumes).toBe(1);
});

test("a partially completed operation keeps the result and failure linked to their own addresses",async({page})=>{
  await installApiMocks(page, syncEnabled);
  const previousEmail = "former@example.invalid";
  const reason = "利用権限を確認できませんでした。";
  const failed = {id,state:"failed",message:reason,actions:[
    {email:previousEmail,grant:false,state:"done",outcome:"revoked"},
    {email:user.email,grant:true,state:"failed",message:reason},
  ]};
  let current = {id,state:"pending",actions:[
    failed.actions[0], {email:user.email,grant:true,state:"pending",outcome:null},
  ]};
  await page.route(/\/api\/admin\/iap-sync(?:\?.*)?$/,route=>route.fulfill({json:{operations:[current]}}));
  await page.route(/\/api\/admin\/iap-sync\/[a-f0-9]+$/,route=>route.fulfill({json:current}));
  await page.goto("/dashboard?page=management");
  await page.locator("#openIapActivity").click();
  const dialog = page.locator("#iapSyncDialog");
  await dialog.getByRole("button",{name:new RegExp(user.email)}).click();
  const status = dialog.getByRole("status");
  const completed = status.locator("[data-action-state=done]");
  await expect(dialog).toHaveAttribute("data-state","pending");
  const completedMark = await completed.locator(".iapStateMark").elementHandle();
  const successMotion = () => completed.locator(".iapStateMark").evaluate(el => getComputedStyle(el, "::after").animationName);
  expect(await successMotion()).toBe("none");
  current = failed;
  await expect(dialog).toHaveAttribute("data-state","failed");
  expect(await completedMark.evaluate(el => el.isConnected)).toBe(true);
  expect(await successMotion()).toBe("none");
  const unavailable = status.locator("[data-action-state=failed]");
  await expect(completed).toContainText(previousEmail);
  await expect(completed).toContainText("lcs-rag-app の利用者一覧から削除しました");
  await expect(unavailable).toContainText(user.email);
  await expect(unavailable).toContainText("利用権限を確認できませんでした");
  const details = page.locator("#iapErrorDetails");
  await expect(details.locator("li")).toBeHidden();
  await details.locator("summary").click();
  await expect(details.locator("li")).toHaveText(user.email+"："+reason);
  await expect(page.locator("#iapSyncRetry")).toBeVisible();
});

test("roster-only release displays the actual effect of grants and deletions", async ({page}) => {
  await installApiMocks(page);
  await page.goto("/dashboard?page=management");
  await expect(page.locator("#newUser")).toBeEnabled();
  await expect(page.locator("#openIapActivity")).toHaveCount(0);
  await page.locator("#newUser").click();
  await expect(page.locator("#accessImpact")).toContainText("利用権限は変わりません");
  await page.locator("#cancelUser").click();
  await openManagedUser(page, user.managementRef);
  await page.locator("#deleteUser").click();
  await expect(page.locator("#deleteUserDescription")).toContainText("利用権限は変わりません");
});

test("IAP history dialog paginates 10 compact rows per page and supports email search and status filters", async ({ page }) => {
  const ops = Array.from({ length: 15 }, (_, i) => ({
    id: String(i + 1).padStart(32, "a"),
    state: i === 0 ? "failed" : i === 1 ? "running" : "done",
    updatedAt: `2026-12-10T0${i % 9}:15:00Z`,
    actions: [{
      email: `member${String(i + 1).padStart(2, "0")}@tc.terumo.co.jp`,
      grant: i % 2 === 0,
      state: i === 0 ? "failed" : i === 1 ? "running" : "done",
      outcome: i >= 2 ? (i % 2 === 0 ? "granted" : "revoked") : null,
    }],
  }));
  await installApiMocks(page, syncEnabled);
  await page.route(/\/api\/admin\/iap-sync(?:\?.*)?$/, route => route.fulfill({ json: { operations: ops } }));
  await page.route(/\/api\/admin\/iap-sync\/[a-f0-9]+$/, route => {
    const id = route.request().url().split("/").pop();
    return route.fulfill({ json: ops.find(o => o.id === id) || ops[0] });
  });
  await page.goto("/dashboard?page=management");
  await page.locator("#openIapActivity").click();
  const dialog = page.locator("#iapSyncDialog");
  await expect(dialog.locator(".iapHistoryRow")).toHaveCount(10);
  await expect(dialog.locator(".iapHistoryPager")).toContainText("全 15 件中 1〜10 件");
  await expect(dialog.locator(".iapHistoryRow").first()).toContainText("権限追加");
  await expect(dialog.locator(".iapHistoryRow").first()).toContainText("エラー");

  await dialog.locator('[data-iap-page="2"]').click();
  await expect(dialog.locator(".iapHistoryRow")).toHaveCount(5);
  await expect(dialog.locator(".iapHistoryPager")).toContainText("全 15 件中 11〜15 件");

  await dialog.locator('[data-iap-filter="failed"]').click();
  await expect(dialog.locator(".iapHistoryRow")).toHaveCount(1);
  await expect(dialog.locator(".iapHistoryRow").first()).toContainText("member01@tc.terumo.co.jp");

  await dialog.locator('[data-iap-filter="all"]').click();
  await dialog.locator("#iapHistorySearch").fill("member12");
  await expect(dialog.locator(".iapHistoryRow")).toHaveCount(1);
  await expect(dialog.locator(".iapHistoryRow").first()).toContainText("member12@tc.terumo.co.jp");
  await expect(dialog.locator(".iapHistoryRow").first()).toContainText("権限解除");
});
