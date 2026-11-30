const { test, expect } = require("@playwright/test");
const { installApiMocks } = require("./fixtures");

test("old label bookmarks reopen the roster and retain supported filters on reload and Back", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests, failManagedLabels: true });
  await page.goto("/dashboard?page=management&management_tab=labels&management_status=active");
  const expectRoster = async () => {
    await expect(page.locator("#newUser")).toBeEnabled();
    await expect(page.locator("#userStatus")).toHaveValue("active");
    await expect(page.locator("#managementBody")).not.toContainText("ラベル管理");
    await expect(page.locator("[data-subtab], #labelForm, #newLabel")).toHaveCount(0);
    const url = new URL(page.url());
    expect(url.searchParams.has("management_tab")).toBe(false);
    expect(url.searchParams.get("management_status")).toBe("active");
  };
  await expectRoster();
  await page.reload();
  await expectRoster();
  await page.locator('.mainNav [data-page="user"]').click();
  await expect(page).toHaveURL(/page=user/);
  await page.goBack();
  await expectRoster();
  expect(requests.filter(({ path }) => path.startsWith("/api/admin/labels"))).toEqual([]);
});

test("registration works without the former label palette", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests, managementMetadataOverride: { labelColors: null } });
  await page.goto("/dashboard?page=management");
  await page.locator("#newUser").click();
  await expect(page.locator("#userDrawerTitle")).toHaveText("ユーザーを追加");
  await expect(page.locator('[data-edit-label], #labelForm, .colorChoices, #userForm [name=label]')).toHaveCount(0);
  expect(requests.filter(({ path }) => path.startsWith("/api/admin/labels"))).toEqual([]);
});
