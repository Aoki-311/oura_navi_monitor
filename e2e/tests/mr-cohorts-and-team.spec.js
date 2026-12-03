const { chooseReport, reportOption } = require("../export-menu.cjs");
const { nativeExportTest } = require("./export-download-server");
const { test, expect } = require("@playwright/test");
const { openManagedUser, installApiMocks, overview, overviewUsers, regions, newsUsage, managedUsers } = require("./fixtures");

const cohortPaths = [
  "/api/analytics/overview", "/api/analytics/regions", "/api/analytics/overview/users",
  "/api/analytics/environment", "/api/analytics/trend", "/api/news-usage/overview",
];

async function installCohortMocks(page, requests, { delayedCohort = "", failCohort = "", mismatchedCohort = "" } = {}) {
  await installApiMocks(page, { requests });
  await page.route(/\/api\/(analytics|news-usage)\//, async (route) => {
    const url = new URL(route.request().url());
    if (!cohortPaths.includes(url.pathname)) return route.fallback();
    const cohort = url.searchParams.get("cohort") || "all";
    requests.push({ path: url.pathname, search: url.search, method: "GET" });
    if (cohort === delayedCohort) await new Promise((resolve) => setTimeout(resolve, 400));
    if (cohort === failCohort) return route.fulfill({ status: 503, json: { detail: "unavailable" } });
    const count = { all: 155, dm: 69, hcs: 75, block: 11 }[cohort];
    const users = [
      { ...overviewUsers.users[0], rosterId: "dm_1", name: "DM利用者", department: "MR(DM)" },
      { ...overviewUsers.users[0], rosterId: "hcs_1", name: "HCS利用者", role: "社員MR", department: "MR(HCS)" },
      { ...overviewUsers.users[0], rosterId: "block_1", name: "ブロック利用者", role: "社員MR", department: "MR(ブロック)" },
    ].filter((row) => cohort === "all" || row.department === ({ dm: "MR(DM)", hcs: "MR(HCS)", block: "MR(ブロック)" })[cohort]);
    const base = url.pathname.endsWith("/regions") ? regions
      : url.pathname.endsWith("/overview/users") ? { ...overviewUsers, users }
        : url.pathname.startsWith("/api/news-usage/") ? newsUsage
          : { ...overview, kpis: { ...overview.kpis, activeUsers: count } };
    return route.fulfill({ json: { ...base, scopeUserCount: count, cohort: cohort === mismatchedCohort ? "all" : cohort } });
  });
}

async function expectCohort(page, requests, cohort, count) {
  await expect(page.locator(`[data-cohort="${cohort}"]`)).toHaveAttribute("aria-selected", "true");
  await expect(page.locator("[data-summary-total]")).toHaveText(`${count}名`);
  for (const path of cohortPaths) {
    await expect.poll(() => requests.some((row) => row.path === path && new URLSearchParams(row.search).get("cohort") === cohort)).toBeTruthy();
  }
}

nativeExportTest("MR tabs scope every overview module, preserve filters and roundtrip through export and history", async ({ page }) => {
  const requests = [];
  await installCohortMocks(page, requests, { delayedCohort: "hcs" });
  await page.goto("/dashboard?preset=last_30d&area=%E9%96%A2%E8%A5%BF");
  await expectCohort(page, requests, "all", 155);
  await expect(page.locator("#overviewUsers")).toContainText("dm_1");
  await expect(page.locator("#overviewUsers")).toContainText("hcs_1");
  await expect(page.locator("#overviewUsers")).toContainText("block_1");
  await page.getByRole("tab", { name: "HCS", exact: true }).click();
  await expect(page).toHaveURL(/cohort=hcs/);
  await expect(page.locator("#overviewUsers")).toHaveCount(0);
  await expectCohort(page, requests, "hcs", 75);
  await expect(page.locator("#overviewUsers")).toContainText("hcs_1");
  await expect(page.locator("#overviewUsers")).not.toContainText("dm_1");
  expect(new URL(page.url()).searchParams.get("preset")).toBe("last_30d");
  expect(new URL(page.url()).searchParams.get("area")).toBe("関西");
  for (const path of cohortPaths.filter((path) => !path.endsWith("/regions"))) {
    const call = requests.find((row) => row.path === path && new URLSearchParams(row.search).get("cohort") === "hcs");
    expect(new URLSearchParams(call.search).get("area_key")).toBe("関西");
  }
  const download = page.waitForEvent("download");
  await chooseReport(page, "overview_users");
  await download;
  expect(requests.find((row) => row.path === "/api/export/jobs" && row.method === "POST").body).toMatchObject({ cohort: "hcs", areaKey: "関西", preset: "last_30d" });
  await page.getByRole("tab", { name: "DM", exact: true }).click();
  await expectCohort(page, requests, "dm", 69);
  await expect(page.locator("#overviewUsers")).toContainText("dm_1");
  await page.goBack();
  await expectCohort(page, requests, "hcs", 75);
  await page.reload();
  await expectCohort(page, requests, "hcs", 75);
});

test("a failed cohort switch never leaves the previous cohort data under the new tab", async ({ page }) => {
  const requests = [];
  await installCohortMocks(page, requests, { failCohort: "hcs" });
  await page.goto("/dashboard");
  await expectCohort(page, requests, "all", 155);
  await page.getByRole("tab", { name: "HCS", exact: true }).click();
  await expect(page.locator('[data-cohort="hcs"]')).toHaveAttribute("aria-selected", "true");
  await expect(page.locator('[data-module="kpis"]')).toContainText("データを読み込めませんでした");
  await expect(page.locator("#overviewUsers")).toHaveCount(0);
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("a response from another cohort is rejected", async ({ page }) => {
  await installCohortMocks(page, [], { mismatchedCohort: "hcs" });
  await page.goto("/dashboard?cohort=hcs");
  await expect(page.locator('[data-module="kpis"]')).toContainText("選択したMR区分のデータを確認できません");
  await expect(page.locator("#overviewUsers")).toHaveCount(0);
  await expect(reportOption(page, "overview_users")).toBeDisabled();
});

test("MR teams save and reopen without carrying an old team across departments", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests });
  await page.goto("/dashboard?page=management");
  await page.getByRole("button", { name: "ユーザーを追加", exact: true }).click();
  await page.locator('[name="name"]').fill("HCS 新規ユーザー");
  await page.locator('[name="email"]').fill("new-hcs@example.com");
  await page.locator('[name="area"]').selectOption("関西");
  await page.locator('[name="workplace"]').fill("大阪");
  await page.locator('[name="role"]').selectOption("社員MR");
  await page.locator('[name="department"]').selectOption("MR(HCS)");
  await expect(page.locator('[name="team"]')).toBeEnabled();
  await expect(page.locator('[name="team"]')).not.toHaveAttribute("required");
  await page.locator('[name="team"]').fill("西日本チーム");
  await page.locator('[name="mr_experience"]').fill("11~20年");
  await expect(page.locator("#scopeImpact")).toContainText("全体サマリーとユーザー分析");
  await page.locator("#userForm").getByRole("button", { name: "保存", exact: true }).click();
  await expect(page.locator(".drawer")).toHaveCount(0);
  const created = requests.find((row) => row.path === "/api/admin/users" && row.method === "POST");
  expect(created.body).toMatchObject({ department: "MR(HCS)", team: "西日本チーム", mr_experience: "11~20年" });
  const row = page.locator("#managementUserResults tbody tr").filter({ hasText: "new-hcs@example.com" });
  await expect(row).toContainText("チーム: 西日本チーム");
  await row.getByRole("button", { name: "編集", exact: true }).click();
  await expect(page.locator('[name="team"]')).toHaveValue("西日本チーム");
  await page.locator('[name="team"]').fill("大阪チーム");
  await page.locator('[name="mr_experience"]').fill("20年以上");
  await page.locator('[name="department"]').selectOption("DM本社");
  await expect(page.locator('[name="team"]')).toBeDisabled();
  await expect(page.locator('[name="team"]')).toHaveValue("");
  await expect(page.locator('[name="mr_experience"]')).toHaveValue("-");
  await page.locator('[name="department"]').selectOption("MR(HCS)");
  await expect(page.locator('[name="team"]')).toHaveValue("大阪チーム");
  await expect(page.locator('[name="mr_experience"]')).toHaveValue("20年以上");
  await page.locator('[name="department"]').selectOption("MR(DM)");
  await expect(page.locator('[name="team"]')).toBeEnabled();
  await expect(page.locator('[name="team"]')).toHaveValue("");
  await page.locator('[name="team"]').fill("関西DM");
  await expect(page.locator("#userForm").getByRole("button", { name: "保存", exact: true })).toBeEnabled();
  await page.locator("#userForm").getByRole("button", { name: "保存", exact: true }).click();
  await expect(page.locator(".drawer")).toHaveCount(0);
  expect(requests.find((row) => row.path.startsWith("/api/admin/users/") && row.method === "PATCH").body).toMatchObject({ department: "MR(DM)", team: "関西DM", mr_experience: "20年以上" });
  await row.getByRole("button", { name: "編集", exact: true }).click();
  await expect(page.locator('[name="team"]')).toHaveValue("関西DM");
});

test("an existing HCS user can save an empty optional team and legacy DM remains editable", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests, managedUsersOverride: { users: [{ ...managedUsers.users[0], department: "MR(HCS)", team: "" }] } });
  await openManagedUser(page);
  await expect(page.locator('[name="team"]')).toBeEnabled();
  await page.locator('[name="name"]').fill("HCS チーム未定");
  await page.locator("#userForm").getByRole("button", { name: "保存", exact: true }).click();
  await expect(page.locator(".drawer")).toHaveCount(0);
  expect(requests.find((row) => row.method === "PATCH").body).not.toHaveProperty("team");
  await installApiMocks(page, { managedUsersOverride: { users: [{ ...managedUsers.users[0], department: "DM専任" }] } });
  await openManagedUser(page);
  await expect(page.locator('[name="department"]')).toHaveValue("MR(DM)");
  await expect(page.locator('[name="team"]')).toBeEnabled();
});


test("MR tabs support keyboard navigation without losing tab focus", async ({ page }) => {
  const requests = [];
  await installCohortMocks(page, requests);
  await page.goto("/dashboard");
  await expectCohort(page, requests, "all", 155);
  await page.locator('[data-cohort="all"]').focus();
  await page.keyboard.press("ArrowRight");
  await expectCohort(page, requests, "dm", 69);
  await expect(page.locator('[data-cohort="dm"]')).toBeFocused();
  await page.keyboard.press("ArrowRight");
  await expectCohort(page, requests, "hcs", 75);
  await expect(page.locator('[data-cohort="hcs"]')).toBeFocused();
  await page.keyboard.press("ArrowRight");
  await expectCohort(page, requests, "block", 11);
  await expect(page.locator('[data-cohort="block"]')).toBeFocused();
});

nativeExportTest("block has its own overview, news, users and export and survives a reload", async ({ page }) => {
  const requests = [];
  await installCohortMocks(page, requests);
  await page.goto("/dashboard?cohort=block");
  await expectCohort(page, requests, "block", 11);
  await expect(page.locator("#overviewUsers")).toContainText("block_1");
  await expect(page.locator("#overviewUsers")).not.toContainText("dm_1");
  await expect(page.locator("#overviewUsers")).not.toContainText("hcs_1");
  const download = page.waitForEvent("download");
  await chooseReport(page, "overview_users");
  await download;
  expect(requests.find((row) => row.path === "/api/export/jobs" && row.method === "POST").body.cohort).toBe("block");
  await page.reload();
  await expectCohort(page, requests, "block", 11);
  await page.locator('[data-cohort="all"]').click();
  await expectCohort(page, requests, "all", 69 + 75 + 11);
  await expect(page.locator("#overviewUsers")).toContainText("dm_1");
  await expect(page.locator("#overviewUsers")).toContainText("hcs_1");
  await expect(page.locator("#overviewUsers")).toContainText("block_1");
});
