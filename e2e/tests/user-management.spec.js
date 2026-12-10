const { test, expect } = require("@playwright/test");
const { openManagedUser, installApiMocks, makeManagedUsers, managedLabels, managedUsers } = require("./fixtures");

test("東京 is a headquarters area at 虎ノ門 and cannot be selected for a field MR", async ({ page }) => {
  await installApiMocks(page);
  await page.goto("/dashboard?page=management");
  await page.locator("#newUser").click();
  const form = page.locator("#userForm");
  const area = form.locator("[name=area]");
  await form.locator("[name=department]").selectOption("DM本社");
  await area.selectOption("東京");
  await expect(form.locator("[name=workplace]")).toHaveValue("虎ノ門");
  await form.locator("[name=department]").selectOption("MR(DM)");
  await expect(area.locator('option[value="東京"]')).toHaveJSProperty("disabled", true);
  await form.locator("[name=workplace]").fill("大阪");
  await form.locator("[name=workplace]").press("Tab");
  await expect(area).toHaveValue("関西");
});

test("opening the staff form immediately focuses the name and lets the operator move straight to email", async ({ page }) => {
  await installApiMocks(page);
  await page.goto("/dashboard?page=management");
  const focus = await page.locator("#newUser").evaluate(async (button) => {
    button.click();
    const initial = document.activeElement.name;
    document.querySelector("#userForm [name=email]").focus();
    await new Promise((resolve) => requestAnimationFrame(resolve));
    return [initial, document.activeElement.name];
  });
  expect(focus).toEqual(["name", "email"]);
  await page.keyboard.type("example@example.invalid");
  await expect(page.locator("#userForm [name=email]")).toHaveValue("example@example.invalid");
  await expect(page.locator("#userForm [name=name]")).toHaveValue("");
});

test("user management edits roster fields without label, employment or manual replay controls", async ({ page }) => {
  const requests = []; await installApiMocks(page, { requests }); await openManagedUser(page);
  await expect(page.locator(".drawer")).toBeVisible();
  await expect(page.locator("#scopeImpact")).toContainText("全体サマリーとユーザー分析");
  await expect(page.locator(".drawer")).not.toContainText("サーバーが判定");
  await expect(page.locator('input[name="scope"]')).toHaveCount(0);
  await expect(page.locator('input[name="email"]')).toHaveAttribute("readonly", "");
  await expect(page.locator("#rosterNumber, #copyRosterNumber")).toHaveCount(0);
  await expect(page.locator("#managementPanel, .drawer").first()).not.toContainText("roster_1");
  await expect(page.locator("#managementUserResults")).not.toContainText("ラベル");
  expect(requests.filter(row => row.path === "/api/admin/labels")).toHaveLength(0);
  const roles = page.locator('select[name="role"] option');
  await expect(roles).toHaveText(["社員MR", "コントラクトMR", "本部メンバー"]);
  await expect(page.locator('select[name="role"]')).toHaveValue("社員MR");
  await expect(page.locator("#employmentType, #historyReplays, #userForm [name=label], #userLabel")).toHaveCount(0);
  await page.locator('select[name="department"]').selectOption("DM本社");
  await expect(page.locator('select[name="department"] option:checked')).toHaveText("本社（DM）");
  await expect(page.locator("#scopeImpact")).toContainText("全体サマリーには含まれません");
  await page.locator('select[name="department"]').selectOption("MR(DM)");
  await page.locator('select[name="role"]').selectOption("社員MR");
  await expect(page.locator('select[name="department"] option:checked')).toHaveText("MR（DM）");
  await page.locator('input[name="hire_year"]').fill("2018");
  await page.locator('input[name="name"]').fill("山田 太郎 更新");
  await page.locator("#userForm").getByRole("button", { name: "保存" }).click();
  await expect.poll(() => requests.some((row) => row.method === "PATCH" && row.path === "/api/admin/users/manage_test_1")).toBeTruthy();
  const update = requests.find((row) => row.method === "PATCH" && row.path === "/api/admin/users/manage_test_1");
  expect(update.body).not.toHaveProperty("label_ids");
  expect(update.body).toEqual({
    name: "山田 太郎 更新",
    hire_year: 2018,
    expected_updated_at: "2026-08-23T01:00:00Z",
    expected_scope_policy_version: "summary_department_v2",
  });
});

test("legacy role values neither filter the list invisibly nor enter a roster write", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, {
    requests,
    managementMetadataOverride: { roles: ["社員MR", "本社MR", "コントラクトMR", "本部メンバー"] },
  });
  await page.goto("/dashboard?page=management&management_role=本社MR&management_department=セールスマーケ本社");
  await expect(page.locator("#userDepartment")).toHaveValue("");
  await expect(page).not.toHaveURL(/management_department=/);
  await expect(page.locator("#userRole")).toHaveValue("");
  await expect(page).not.toHaveURL(/management_role=/);
  await expect(page.locator("#managementUserResults")).toContainText("山田 太郎");
  await page.locator("#newUser").click();
  const role = page.locator('[name="role"]');
  await expect(role.locator("option")).toHaveText(["社員MR", "コントラクトMR", "本部メンバー"]);
  await expect(role).toHaveValue("");
  await role.evaluate((field) => {
    field.add(new Option("本社MR", "本社MR", true, true));
    field.dispatchEvent(new Event("change", { bubbles: true }));
    field.form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
  await expect(page.locator("#userFormError")).toBeVisible();
  expect(requests.some((row) => row.path === "/api/admin/scope-preview" || row.method === "POST")).toBeFalsy();
});

test("access toggles enable Save synchronously and submit only the access change", async ({ page }) => {
  const requests = [];
  const scopePolicyVersion = "summary_department_v2";
  const scopeChoices = { "社員MR": { "MR(DM)": {
    active: { globalScopeEnabled: true, userMapScopeEnabled: true, scopePolicyVersion },
    inactive: { globalScopeEnabled: false, userMapScopeEnabled: false, scopePolicyVersion },
  } } };
  await installApiMocks(page, { requests, managementMetadataOverride: { scopeChoices }, failScopePreview: true });
  await openManagedUser(page);
  const states = await page.locator("#userForm").evaluate((form) => {
    const save = form.querySelector("[type=submit]");
    const values = [];
    for (let i = 0; i < 3; i++) {
      form.elements.is_active.click();
      values.push([!save.disabled, form.querySelector("#scopeImpact").textContent]);
    }
    save.click();
    return values;
  });
  expect(states).toEqual([
    [true, "全体サマリーとユーザー分析の対象外です。"],
    [true, "全体サマリーとユーザー分析に含まれます。"],
    [true, "全体サマリーとユーザー分析の対象外です。"],
  ]);
  await expect(page.locator("#userForm")).toHaveCount(0);
  expect(requests.filter((r) => r.path === "/api/admin/scope-preview")).toEqual([]);
  const patch = requests.filter((row) => row.method === "PATCH" && row.path === "/api/admin/users/manage_test_1");
  expect(patch).toHaveLength(1);
  expect(patch[0].body).toEqual({
    is_active: false,
    expected_updated_at: "2026-08-23T01:00:00Z",
    expected_scope_policy_version: "summary_department_v2",
  });
});

for (const repairCase of [
  { name: "empty area and invalid department", area: "", department: "旧部門", role: "本社MR" },
  { name: "invalid area and empty department", area: "旧エリア", department: "", role: "" },
]) {
  test(`existing invalid roster values require an explicit repair: ${repairCase.name}`, async ({ page }) => {
    const requests = [];
    await installApiMocks(page, {
      requests,
      managedUsersOverride: {
        users: [{
          ...managedUsers.users[0],
          area: repairCase.area,
          role: repairCase.role,
          department: repairCase.department,
          rosterIssues: ["invalid_roster_value"],
        }],
      },
    });
    await openManagedUser(page);

    await expect(page.locator('select[name="area"]')).toHaveValue("");
    await expect(page.locator('select[name="role"]')).toHaveValue("");
    await expect(page.locator('select[name="department"]')).toHaveValue("");
    await expect(page.locator("#scopeImpact")).toContainText("要修正");
    await expect(page.locator("#scopeImpact")).toContainText("エリア・役割・部門");
    await expect(page.locator("#userForm").getByRole("button", { name: "保存" })).toBeDisabled();
    expect(requests.some((row) => row.path === "/api/admin/scope-preview")).toBeFalsy();

    await page.locator("#userForm").evaluate((form) => form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
    await expect(page.locator("#userFormError")).toContainText("要修正の名簿項目を選択するまで保存できません");
    expect(requests.some((row) => row.method === "PATCH" && row.path === "/api/admin/users/manage_test_1")).toBeFalsy();

    await page.locator('select[name="area"]').selectOption("関西");
    await page.locator('select[name="role"]').selectOption("社員MR");
    expect(requests.some((row) => row.path === "/api/admin/scope-preview")).toBeFalsy();
    await page.locator('select[name="department"]').selectOption("MR(DM)");
    await expect(page.locator("#scopeImpact")).toContainText("全体サマリーとユーザー分析");
    await expect(page.locator("#userForm").getByRole("button", { name: "保存" })).toBeEnabled();
  });
}

test("a mismatched save response becomes committed-unverified and never repeats the mutation", async ({ page }, testInfo) => {
  let updateBody = null;
  let patchCount = 0;
  let readbacksStarted = 0;
  let readbacksCompleted = 0;
  let releaseRetry;
  const retryPending = new Promise((resolve) => { releaseRetry = resolve; });
  await installApiMocks(page);
  await page.route(/\/api\/admin\/users(?:\?.*)?$/, async (route) => {
    if (route.request().method() !== "GET" || patchCount === 0) return route.fallback();
    readbacksStarted += 1;
    if (readbacksStarted === 2) await retryPending;
    await route.fulfill({ json: managedUsers });
    readbacksCompleted += 1;
  });
  await page.route("**/api/admin/users/manage_test_1", async (route) => {
    if (route.request().method() !== "PATCH") return route.fallback();
    patchCount += 1;
    updateBody = route.request().postDataJSON();
    return route.fulfill({ status: 200, json: { ...managedUsers.users[0], globalScopeEnabled: false } });
  });
  await openManagedUser(page);
  await expect(page.locator("#scopeImpact")).toContainText("全体サマリーとユーザー分析");
  await page.locator('input[name="name"]').fill("不一致を検出");
  await page.locator("#userForm").getByRole("button", { name: "保存" }).click();

  await expect(page.locator(".drawer")).toBeVisible();
  await expect.poll(() => readbacksCompleted).toBe(1);
  await expect(page.locator("#userForm")).not.toHaveAttribute("aria-busy", "true");
  await expect(page.locator("#userFormError")).toContainText("変更は受付済みですが、保存結果を確認できません");
  await expect(page.getByRole("button", { name: "確認を再試行" })).toBeEnabled();
  await page.getByRole("button", { name: "確認を再試行" }).click();
  try {
    await expect.poll(() => readbacksStarted).toBe(2);
    expect(readbacksCompleted).toBe(1);
    await expect(page.locator("#userForm")).toHaveAttribute("aria-busy", "true");
    await expect(page.getByRole("button", { name: "確認を再試行" })).toBeDisabled();
    // This old text is still visible while the current GET is pending.
    await expect(page.locator("#userFormError")).toContainText("保存結果を確認できません");
    expect(patchCount).toBe(1);
  } finally {
    releaseRetry();
  }
  await expect.poll(() => readbacksCompleted).toBe(2);
  await expect(page.locator("#userForm")).toBeVisible();
  await expect(page.locator("#userForm")).not.toHaveAttribute("aria-busy", "true");
  await expect(page.getByRole("button", { name: "確認を再試行" })).toBeEnabled();
  await expect(page.locator("#userFormError")).toContainText("保存結果を確認できません");
  await expect(page.locator("#toast")).not.toContainText("保存しました");
  expect(readbacksStarted).toBe(2);
  expect(patchCount).toBe(1);
  expect(updateBody.expected_scope_policy_version).toBe("summary_department_v2");
  await testInfo.attach("mismatched-save-readbacks", { body: JSON.stringify({ patchCount, readbacksStarted, readbacksCompleted }), contentType: "application/json" });
});

test("role changes recompute summary membership through the server policy", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests });
  await openManagedUser(page);
  await expect(page.locator("#scopeImpact")).toContainText("全体サマリーとユーザー分析");
  await page.locator('select[name="role"]').selectOption("本部メンバー");
  await expect(page.locator("#scopeImpact")).toContainText("ユーザー分析に含まれ、全体サマリーには含まれません");
  await expect.poll(() => requests.filter((row) => row.path === "/api/admin/scope-preview").at(-1)?.body?.role).toBe("本部メンバー");
});

test("an unavailable label catalog still permits registration without labels", async ({ page }) => {
  await installApiMocks(page, { failManagedLabels: true });
  await page.goto("/dashboard?page=management");
  await page.locator("#newUser").click();
  await expect(page.locator('#userForm input[name="email"]')).toBeEditable();
  await expect(page.locator("#userForm")).not.toContainText("管理ラベル");
});

test("a label catalog failure cannot erase existing label assignments on save", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests, failManagedLabels: true });
  await openManagedUser(page);
  await expect(page.locator("#userForm")).not.toContainText("管理ラベル");
  await expect(page.locator('#userForm input[name="label"]')).toHaveCount(0);
  await page.locator('input[name="name"]').fill("ラベル保持更新");
  await page.locator("#userForm").getByRole("button", { name: "保存" }).click();
  await expect.poll(() => requests.some((row) => row.method === "PATCH" && row.path === "/api/admin/users/manage_test_1")).toBeTruthy();
  const update = requests.find((row) => row.method === "PATCH" && row.path === "/api/admin/users/manage_test_1");
  expect(update.body.name).toBe("ラベル保持更新");
  expect(update.body).not.toHaveProperty("label_ids");
});

test("a concurrent update keeps the drawer open with a stable inline error", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests, managementUserConflict: true });
  await openManagedUser(page);
  await page.locator('input[name="name"]').fill("競合中の編集");
  await page.locator("#userForm").getByRole("button", { name: "保存" }).click();
  await expect(page.locator(".drawer")).toBeVisible();
  await expect(page.locator("#userFormError")).toContainText("別の管理者が先に更新しました");
  await expect(page.locator('input[name="name"]')).toHaveValue("競合中の編集");
  expect(requests.filter((row) => row.method === "PATCH" && row.path === "/api/admin/users/manage_test_1")).toHaveLength(1);
});

test("dirty user edits guard navigation, refresh, hidden date controls, history, and browser unload", async ({ page }) => {
  await installApiMocks(page);
  await page.goto("/dashboard");
  await page.getByRole("button", { name: "ユーザー管理" }).click();
  await page.locator('[data-edit-user="manage_test_1"]').first().click();
  const name = page.locator('input[name="name"]');
  await name.fill("破棄していない編集");
  await page.evaluate(() => {
    window.__discardPrompts = [];
    window.confirm = (message) => { window.__discardPrompts.push(String(message)); return false; };
  });

  const dismissDiscard = async (action) => {
    const before = await page.evaluate(() => window.__discardPrompts.length);
    await action();
    await expect.poll(() => page.evaluate(() => window.__discardPrompts.length)).toBe(before + 1);
    const messages = await page.evaluate(() => window.__discardPrompts);
    expect(messages.at(-1)).toContain("保存していない変更");
  };

  await dismissDiscard(() => page.evaluate(() => document.querySelector('.mainNav [data-page="overview"]').click()));
  await expect(page).toHaveURL(/page=management/);
  await expect(name).toHaveValue("破棄していない編集");

  await dismissDiscard(() => page.evaluate(() => document.querySelector("#managementRefreshButton").click()));
  await expect(name).toHaveValue("破棄していない編集");

  await expect(page.locator("#mainDateRange")).toBeHidden();
  await expect(name).toHaveValue("破棄していない編集");

  const unload = await page.evaluate(() => {
    const event = new Event("beforeunload", { cancelable: true });
    const dispatched = window.dispatchEvent(event);
    return { dispatched, defaultPrevented: event.defaultPrevented };
  });
  expect(unload).toEqual({ dispatched: false, defaultPrevented: true });

  await dismissDiscard(() => page.evaluate(() => window.history.back()));
  await expect(page).toHaveURL(/page=management/);
  await expect(name).toHaveValue("破棄していない編集");
});

test("a user save is a hard leave barrier until its verified response and readback return", async ({ page }) => {
  let releasePatch;
  let markPatchStarted;
  let releaseReadback;
  let markReadbackStarted;
  let patchCommitted = false;
  const patchStarted = new Promise((resolve) => { markPatchStarted = resolve; });
  const patchReleased = new Promise((resolve) => { releasePatch = resolve; });
  const readbackStarted = new Promise((resolve) => { markReadbackStarted = resolve; });
  const readbackReleased = new Promise((resolve) => { releaseReadback = resolve; });
  await installApiMocks(page);
  await page.route("**/api/admin/users/manage_test_1", async (route) => {
    if (route.request().method() !== "PATCH") return route.fallback();
    markPatchStarted();
    await patchReleased;
    patchCommitted = true;
    return route.fulfill({ status: 200, json: {
      ...managedUsers.users[0],
      name: "保存処理中",
      updatedAt: "2026-08-24T01:00:01Z",
    } });
  });
  await page.route(/\/api\/admin\/users(?:\?.*)?$/, async (route) => {
    if (route.request().method() !== "GET" || !patchCommitted) return route.fallback();
    markReadbackStarted();
    await readbackReleased;
    return route.fulfill({ status: 200, json: { users: [{
      ...managedUsers.users[0],
      name: "保存処理中",
      updatedAt: "2026-08-24T01:00:01Z",
    }] } });
  });
  await openManagedUser(page);
  await page.locator('input[name="name"]').fill("保存処理中");
  await page.locator("#userForm").getByRole("button", { name: "保存" }).click();
  await patchStarted;
  await expect(page.locator("#userForm")).toHaveAttribute("aria-busy", "true");

  await page.evaluate(() => {
    window.__unexpectedPrompts = [];
    window.confirm = (message) => { window.__unexpectedPrompts.push(String(message)); return false; };
  });
  await page.evaluate(() => document.querySelector('.mainNav [data-page="overview"]').click());
  await expect(page).toHaveURL(/page=management/);
  await expect(page.locator(".drawer")).toBeVisible();
  await expect(page.locator("#toast")).toContainText("保存結果を確認中");
  expect(await page.evaluate(() => window.__unexpectedPrompts)).toEqual([]);

  releasePatch();
  await readbackStarted;
  await page.evaluate(() => document.querySelector('.mainNav [data-page="overview"]').click());
  await expect(page).toHaveURL(/page=management/);
  await expect(page.locator("#toast")).toContainText("保存結果を確認中");

  releaseReadback();
  await expect(page.locator(".drawer")).toHaveCount(0);
  await page.getByRole("button", { name: "全体サマリー" }).click();
  await expect(page).toHaveURL(url => url.pathname === "/dashboard" && !url.search);
  await expect(page.locator("#mainPeriod [data-range-trigger-label]")).toHaveText("過去7日");
});

test("a committed user write with a failed readback can only retry the GET verification", async ({ page }) => {
  let patchCount = 0;
  let readbackCount = 0;
  let committed = false;
  const savedUser = {
    ...managedUsers.users[0],
    name: "読込確認待ち",
    updatedAt: "2026-08-24T01:00:02Z",
  };
  await installApiMocks(page);
  await page.route("**/api/admin/users/manage_test_1", async (route) => {
    if (route.request().method() !== "PATCH") return route.fallback();
    patchCount += 1;
    committed = true;
    return route.fulfill({ status: 200, json: savedUser });
  });
  await page.route(/\/api\/admin\/users(?:\?.*)?$/, async (route) => {
    if (route.request().method() !== "GET" || !committed) return route.fallback();
    readbackCount += 1;
    if (readbackCount === 1) {
      return route.fulfill({ status: 503, json: { detail: { code: "source_unavailable", message: "readback unavailable" } } });
    }
    return route.fulfill({ status: 200, json: { users: [savedUser] } });
  });
  await openManagedUser(page);
  await page.locator('input[name="name"]').fill("読込確認待ち");
  await page.locator("#userForm").getByRole("button", { name: "保存" }).click();

  await expect(page.locator("#userFormError")).toContainText("変更は受付済みですが、保存結果を確認できません");
  await expect(page.getByRole("button", { name: "確認を再試行" })).toBeEnabled();
  await page.evaluate(() => document.querySelector('.mainNav [data-page="overview"]').click());
  await expect(page).toHaveURL(/page=management/);
  expect(patchCount).toBe(1);
  await page.getByRole("button", { name: "確認を再試行" }).click();
  await expect(page.locator(".drawer")).toHaveCount(0);
  await expect(page.locator("#toast")).toContainText("ユーザー情報を保存しました");
  expect(patchCount).toBe(1);
  expect(readbackCount).toBe(2);
});

test("a readback_conflict response is treated as committed and can only retry canonical GET", async ({ page }) => {
  let patchCount = 0;
  let readbackCount = 0;
  let committed = false;
  const savedUser = {
    ...managedUsers.users[0],
    name: "409確認待ち",
    updatedAt: "2026-08-24T01:00:03Z",
  };
  await installApiMocks(page);
  await page.route("**/api/admin/users/manage_test_1", async (route) => {
    if (route.request().method() !== "PATCH") return route.fallback();
    patchCount += 1;
    committed = true;
    return route.fulfill({
      status: 409,
      json: { detail: { code: "readback_conflict", message: "write committed but readback failed" } },
    });
  });
  await page.route(/\/api\/admin\/users(?:\?.*)?$/, async (route) => {
    if (route.request().method() !== "GET" || !committed) return route.fallback();
    readbackCount += 1;
    if (readbackCount === 1) {
      return route.fulfill({
        status: 503,
        json: { detail: { code: "source_unavailable", message: "canonical readback unavailable" } },
      });
    }
    return route.fulfill({ status: 200, json: { users: [savedUser] } });
  });
  await openManagedUser(page);
  await page.locator('input[name="name"]').fill("409確認待ち");
  await page.locator("#userForm").getByRole("button", { name: "保存" }).click();

  await expect(page.locator("#userFormError")).toContainText("変更は受付済みですが、保存結果を確認できません");
  await expect(page.getByRole("button", { name: "確認を再試行" })).toBeEnabled();
  await page.locator("#userForm").evaluate((form) => form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
  expect(patchCount).toBe(1);
  await page.getByRole("button", { name: "確認を再試行" }).click();
  await expect(page.locator(".drawer")).toHaveCount(0);
  await expect(page.locator("#toast")).toContainText("ユーザー情報を保存しました");
  expect(patchCount).toBe(1);
  expect(readbackCount).toBe(2);
});

test("editing the roster leaves active, inactive and orphan label assignments untouched", async ({ page }) => {
  const requests = [];
  const existing = { ...managedUsers.users[0], labelIds: ["label_1", "label_old", "label_missing"] };
  await installApiMocks(page, {
    requests,
    managedUsersOverride: { users: [existing] },
    managedLabelsOverride: { labels: [...managedLabels.labels, {
      labelId: "label_old", name: "旧分類", color: "#5f6285", usageCount: 1,
      isActive: false, labelIssues: [], updatedAt: "2026-08-22T01:00:00Z", updatedBy: "admin@example.com",
    }] },
  });
  await openManagedUser(page);
  await expect(page.locator("#userForm")).not.toContainText("管理ラベル");
  await page.locator('input[name="name"]').fill("所属先確認済み");
  await page.locator("#userForm").getByRole("button", { name: "保存" }).click();
  await expect(page.locator(".drawer")).toHaveCount(0);
  const writes = requests.filter((row) => row.method === "PATCH" && row.path === "/api/admin/users/manage_test_1");
  expect(writes).toHaveLength(1);
  expect(writes[0].body).not.toHaveProperty("label_ids");
  const after = await page.evaluate(async () => (await (await fetch("/api/admin/users")).json()).users);
  expect(after[0].labelIds).toEqual(existing.labelIds);
});

test("frontend canonical text and email folding match the backend write owner", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, {
    requests,
    managedUsersOverride: {
      users: [{ ...managedUsers.users[0], identityBound: false }],
    },
  });
  await openManagedUser(page);

  const canonical = await page.evaluate(async () => {
    const module = await import("/dashboard-assets/contracts/canonicalText.js");
    return {
      text: module.normalizeCanonicalText("\u3000Ａ\u001c\u001cＢ\u3000"),
      email: module.normalizeCanonicalEmail("\u3000ＳＴＲＡẞＥ＠ＥＸＡＭＰＬＥ．ＣＯＭ\u3000"),
    };
  });
  expect(canonical).toEqual({ text: "A B", email: "strasse@example.com" });

  await page.locator('input[name="name"]').fill("\u3000山田\u3000\u3000太郎\u3000");
  await page.locator('input[name="email"]').fill("USER1@EXAMPLE.COM");
  await page.locator("#userForm").getByRole("button", { name: "保存" }).click();
  await expect(page.locator(".drawer")).toHaveCount(0);
  const patches = () => requests.filter((row) => row.method === "PATCH" && row.path === "/api/admin/users/manage_test_1");
  expect(patches()).toHaveLength(1);
  expect(patches()[0].body).toEqual({
    expected_updated_at: "2026-08-23T01:00:00Z",
    expected_scope_policy_version: "summary_department_v2",
  });
  await page.locator('[data-edit-user="manage_test_1"]:visible').click();
  await expect(page.locator('[name="email"]')).toHaveValue("user1@example.com");
  await expect(page.locator('[name="name"]')).toHaveValue("山田 太郎");
  await page.locator('[name="email"]').fill("CHANGED@EXAMPLE.COM");
  await page.locator("#userForm").getByRole("button", { name: "保存" }).click();
  await expect(page.locator(".drawer")).toHaveCount(0);
  expect(patches()).toHaveLength(2);
  expect(patches()[1].body.email).toBe("CHANGED@EXAMPLE.COM");
  expect(patches()[1].body).not.toHaveProperty("name");
  await page.locator('[data-edit-user="manage_test_1"]:visible').click();
  await expect(page.locator('[name="email"]')).toHaveValue("changed@example.com");
});

test("rolling old management rows remain visible while unverified scope edits stay disabled", async ({ page }) => {
  const legacyUser = { ...managedUsers.users[0] };
  delete legacyUser.scopePolicyVersion;
  delete legacyUser.rosterIssues;
  await installApiMocks(page, {
    managedUsersOverride: { users: [legacyUser] },
    managementMetadataOverride: { summaryRoles: null, scopePolicyVersion: null },
  });
  await page.goto("/dashboard?page=management");

  await expect(page.locator("#managementPanel")).toContainText("山田 太郎");
  await expect(page.locator("#managementPanel")).toContainText("対象判定未確認");
  await expect(page.locator("#managementPanel")).toContainText("旧形式のため分析対象を再確認してください");
  const editButtons = page.locator('[data-edit-user="manage_test_1"]');
  await expect(editButtons).toHaveCount(2);
  expect(await editButtons.evaluateAll((buttons) => buttons.every((button) => button.disabled))).toBeTruthy();
});

test("a bundled scope choice from a different policy cannot enable Save", async ({ page }) => {
  const requests = [];
  const scopeChoices = { "社員MR": { "MR(DM)": {
    active: { globalScopeEnabled: true, userMapScopeEnabled: true, scopePolicyVersion: "expired" },
  } } };
  await installApiMocks(page, { requests, managementMetadataOverride: { scopeChoices } });
  await openManagedUser(page);
  await expect(page.locator("#scopeImpact")).toContainText("画面を再読込");
  await expect(page.locator("#userForm button[type=submit]")).toBeDisabled();
  expect(requests.some((r) => r.method === "PATCH")).toBe(false);
});

test("a failed server scope preview cannot save an unverified roster change", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests, failScopePreview: true });
  await openManagedUser(page);

  await expect(page.locator("#scopeImpact")).toContainText("データを読み込めませんでした");
  await expect(page.locator("#userForm").getByRole("button", { name: "保存" })).toBeDisabled();
  await page.locator("#userForm").evaluate((form) => form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
  await expect(page.locator("#userFormError")).toContainText("分析対象の確認が完了していないため保存できません");
  expect(requests.some((row) => row.method === "PATCH" && row.path === "/api/admin/users/manage_test_1")).toBeFalsy();
});

test("the 83-person management table keeps search focus and paginates", async ({ page }) => {
  await installApiMocks(page, { managedUsersOverride: { users: makeManagedUsers(83) } });
  await page.goto("/dashboard?page=management");
  await expect(page.locator("#managementPanel tbody tr")).toHaveCount(20);
  const search = page.locator("#userSearch");
  await search.focus();
  await search.pressSequentially("利用者 83");
  await expect(search).toBeFocused();
  await expect(search).toHaveValue("利用者 83");
  await expect(page.locator("#managementPanel tbody tr")).toHaveCount(1);
  await expect(page.locator("#managementPanel tbody")).toContainText("利用者 83");
});

test("staff drawer keeps its inputs aligned on desktop and stacks them on a phone", async ({ page }) => {
  await installApiMocks(page);
  await page.goto("/dashboard?page=management");
  for (const edit of [false, true]) {
    await page.setViewportSize({ width: 1280, height: 900 });
    if (edit) await page.locator('[data-edit-user="manage_test_1"]:visible').click();
    else await page.locator("#newUser").click();
    const form = page.locator("#userForm");
    const pairs = [["name", "email"], ["area", "workplace"], ["role", "department"], ["team", "hire_year"]];
    const box = async (name) => form.locator(`[name=${name}]`).boundingBox();
    const retired = form.locator('[name=department] option[value="セールスマーケ本社"]');
    await expect(retired).toHaveCount(0);
    for (const [left, right] of pairs) {
      const [a, b] = await Promise.all([box(left), box(right)]);
      expect(Math.abs(a.width - b.width)).toBeLessThan(1);
      expect(Math.abs(a.y - b.y)).toBeLessThan(1);
      expect(a.height).toEqual(b.height);
      expect(b.x).toBeGreaterThan(a.x + a.width);
    }
    await page.setViewportSize({ width: 390, height: 844 });
    for (const [left, right] of pairs) {
      const [a, b] = await Promise.all([box(left), box(right)]);
      expect(Math.abs(a.width - b.width)).toBeLessThan(1);
      expect(a.x).toEqual(b.x);
      expect(b.y).toBeGreaterThan(a.y);
      expect(b.x + b.width).toBeLessThanOrEqual(390);
    }
    await page.locator("#closeDrawer").click();
  }
});

test("an existing retired department remains selected when editing an unrelated field", async ({ page }) => {
  const old = "セールスマーケ本社";
  const requests = [];
  await installApiMocks(page, { requests, managedUsersOverride: { users: [
    { ...managedUsers.users[0], department: old, area: "本社", workplace: "虎ノ門", role: "本部メンバー" },
  ] } });
  await openManagedUser(page);
  const select = page.locator("#userForm select[name=department]");
  await expect(select).toHaveValue(old);
  await expect(select.locator("option:checked")).toContainText("旧部門");
  await page.locator("#userForm input[name=name]").fill("本部担当 更新");
  await page.locator("#userForm button[type=submit]").click();
  await expect.poll(() => requests.find(r => r.method === "PATCH")?.body.name).toEqual("本部担当 更新");
  expect(requests.find(r => r.method === "PATCH").body).not.toHaveProperty("department");
  await page.locator('[data-edit-user="manage_test_1"]:visible').click();
  await expect(select).toHaveValue(old);
});

test("zero-count inactive and issue pills stay hidden and HQ/admin departments display ユーザー分析のみ", async ({ page }) => {
  await installApiMocks(page, {
    managedUsersOverride: {
      users: [
        { ...managedUsers.users[0], managementRef: "m1", name: "現場MR担当", department: "MR(DM)", role: "社員MR", isActive: true, globalScopeEnabled: true, userMapScopeEnabled: true, rosterIssues: [] },
        { ...managedUsers.users[0], managementRef: "m2", name: "HCS本部", email: "hcs@tc.terumo.co.jp", department: "HCS本社", role: "本部メンバー", isActive: true, globalScopeEnabled: false, userMapScopeEnabled: true, rosterIssues: [] },
        { ...managedUsers.users[0], managementRef: "m3", name: "MisW本部", email: "misw@tc.terumo.co.jp", department: "MisW本社", role: "本部メンバー", isActive: true, globalScopeEnabled: false, userMapScopeEnabled: true, rosterIssues: [] },
        { ...managedUsers.users[0], managementRef: "m4", name: "管理者担当", email: "admin2@tc.terumo.co.jp", department: "管理者", role: "本部メンバー", isActive: true, globalScopeEnabled: false, userMapScopeEnabled: true, rosterIssues: [] },
      ],
    },
  });
  await page.goto("/dashboard?page=management");
  const summary = page.locator(".managementScopeSummary");
  await expect(summary).toContainText("名簿 4名");
  await expect(summary).toContainText("有効 4名");
  await expect(summary).toContainText("全体サマリー 1名");
  await expect(summary).toContainText("ユーザー分析 4名");
  await expect(summary).not.toContainText("停用");
  await expect(summary).not.toContainText("要修正");
  await expect(page.locator("#managementUserResults")).not.toContainText("管理のみ");
  await expect(page.locator("#managementUserResults")).toContainText("ユーザー分析のみ");
});

test("edit drawer explains 停用 vs 削除 and bulk import dialog paginates preview and applies Option A cleanly", async ({ page }) => {
  await installApiMocks(page);
  const previewCalls = [];
  const applyCalls = [];

  await page.route("**/api/admin/users/import-preview**", async (route) => {
    const url = new URL(route.request().url());
    const updateExisting = url.searchParams.get("update_existing") === "true";
    previewCalls.push({ filename: url.searchParams.get("filename"), updateExisting });
    const rows = Array.from({ length: 12 }, (_, idx) => {
      if (idx === 10) {
        return updateExisting
          ? { rowNumber: 12, action: "update", name: "既存 太郎", email: "existing@tc.terumo.co.jp", area: "関西", workplace: "大阪", role: "社員MR", department: "MR(DM)", mrExperience: "5年", team: "関西1", hireYear: 2020, changes: [{ field: "area", label: "エリア", before: "関東", after: "関西" }], reason: "エリア を更新", error: "", expectedUpdatedAt: "2026-12-01T00:00:00Z" }
          : { rowNumber: 12, action: "skip", name: "既存 太郎", email: "existing@tc.terumo.co.jp", area: "関西", workplace: "大阪", role: "社員MR", department: "MR(DM)", mrExperience: "5年", team: "関西1", hireYear: 2020, changes: [], reason: "登録済みのためスキップ（現在：有効）", error: "", expectedUpdatedAt: "" };
      }
      if (idx === 11) {
        return { rowNumber: 13, action: "error", name: "不正 太郎", email: "bad-email", area: "関東", workplace: "東京", role: "社員MR", department: "MR(DM)", mrExperience: "-", team: "", hireYear: null, changes: [], reason: "", error: "メールアドレスの形式が正しくありません", expectedUpdatedAt: "" };
      }
      return {
        rowNumber: idx + 2, action: "create", name: `新規社員 ${idx + 1}`, email: `new${idx + 1}@tc.terumo.co.jp`,
        area: "関東", workplace: "東京", role: "社員MR", department: "MR(DM)", mrExperience: "2年", team: "DM1", hireYear: 2024,
        changes: [], reason: "新規追加＋IAP権限付与", error: "", expectedUpdatedAt: "",
      };
    });
    await route.fulfill({
      json: {
        filename: "new_users.csv",
        scopePolicyVersion: "summary_department_v4",
        updateExisting,
        counts: { total: 12, create: 10, update: updateExisting ? 1 : 0, skip: updateExisting ? 0 : 1, error: 1 },
        rows,
      },
    });
  });

  await page.route("**/api/admin/users/import-apply", async (route) => {
    const body = route.request().postDataJSON();
    applyCalls.push(body);
    await route.fulfill({
      json: { created: 10, updated: body.updateExisting ? 1 : 0, skipped: 0, failed: [], iapQueued: 10 },
    });
  });

  await page.goto("/dashboard?page=management");
  await page.locator('[data-edit-user="manage_test_1"]:visible').click();
  await expect(page.locator("[data-status-compare-note]")).toContainText("停用と削除の違い");
  await expect(page.locator("[data-status-compare-note]")).toContainText("一時停止");
  await expect(page.locator("[data-status-compare-note]")).toContainText("再有効化できません");
  await page.locator("#closeDrawer").click();

  await page.locator("#openBulkImport").click();
  const dialog = page.locator("#bulkImportDialog");
  await expect(dialog).toBeVisible();
  await expect(dialog.locator("[data-bulk-template-download]")).toHaveAttribute("href", "/api/admin/users/import-template");
  // Primary "Excel / CSV を選択" button sits to the left of the template download button
  const pickerBeforeTemplate = await dialog.evaluate((el) => {
    const picker = el.querySelector(".bulkImportPicker").getBoundingClientRect();
    const tpl = el.querySelector("[data-bulk-template-download]").getBoundingClientRect();
    return picker.left < tpl.left;
  });
  expect(pickerBeforeTemplate).toBe(true);
  await expect(dialog.locator("#bulkImportUpdateExisting")).not.toBeChecked();

  await dialog.locator("#bulkImportFile").setInputFiles({
    name: "new_users.csv",
    mimeType: "text/csv",
    buffer: Buffer.from("エリア,勤務地,社員名,社員メールアドレス,役割,テルモMR経歴,備考\n関東,東京,新規社員 1,new1@tc.terumo.co.jp,社員MR,2年,MR(DM)\n"),
  });

  await expect(dialog.locator("[data-bulk-import-preview]")).toBeVisible();
  await expect(dialog.locator("[data-bulk-row]")).toHaveCount(10);
  await expect(dialog.locator("[data-bulk-import-pager]")).toContainText("全 12 件中 1〜10 件を表示（1ページ 10 件）");
  await expect(dialog.locator("#bulkImportApply")).toContainText("10名をインポート実行");

  // Page 2 shows skip + error rows
  await dialog.locator('[data-bulk-page="2"]').click();
  await expect(dialog.locator("[data-bulk-row]")).toHaveCount(2);
  await expect(dialog).toContainText("登録済みのためスキップ");

  // Opt-in toggle re-previews and flips existing row to update
  await dialog.locator("#bulkImportUpdateExisting").check();
  await expect(dialog.locator("#bulkImportApply")).toContainText("11名をインポート実行");
  expect(previewCalls.map((c) => c.updateExisting)).toEqual([false, true]);

  // Execute confirmed bulk import
  await dialog.locator("#bulkImportApply").click();
  await expect(dialog.locator("[data-bulk-import-result]")).toContainText("新規追加 10名");
  await expect(dialog.locator("[data-bulk-import-result]")).toContainText("情報更新 1名");
  expect(applyCalls).toHaveLength(1);
  expect(applyCalls[0].confirmed).toBe(true);
  expect(applyCalls[0].rows).toHaveLength(11);
  await dialog.locator("#bulkImportFinish").click();
  await expect(dialog).toHaveCount(0);
});
