const { chooseReport, reportOption } = require("../export-menu.cjs");
const { nativeExportTest } = require("./export-download-server");
const { test, expect } = require("@playwright/test");
const { installApiMocks, conversations, newsUsage } = require("./fixtures");

test("the roster number is the only visible identity on both analysis pages and widths", async ({ page }) => {
  await installApiMocks(page);
  for (const width of [390, 1440]) {
    await page.setViewportSize({ width, height: 950 });
    for (const path of ["/dashboard", "/dashboard?page=user", "/dashboard?page=user&roster=roster_1"]) {
      await page.goto(path);
      const panel = page.locator(path.endsWith("roster_1") ? '[data-module="profile"]' : path.includes("user") ? "#userChoices" : "#overviewUserResults");
      await expect(panel).toContainText("roster_1");
      const html = await panel.innerHTML();
      expect(html).not.toMatch(/山田 太郎|user1@example\.com/);
    }
  }
});

nativeExportTest("combined selections and header sort are reused by the summary CSV", async ({ page }) => {
  const requests = [];
  const options = { area: ["関西", "関東A"], employmentType: ["社員"], questions: ["0", "12"] };
  await installApiMocks(page, { requests, usersOverride: { filterOptions: options } });
  await page.goto("/dashboard");
  const select = async (key, values) => {
    await page.locator(`[data-filter-field="${key}"]`).click();
    const menu = page.locator(".userFilterPopup:popover-open");
    for (const value of values) await menu.locator(`input[value="${value}"]`).check();
    await menu.getByRole("button", {name:"適用"}).click();
  };
  await select("area", ["関西", "関東A"]);
  await expect(reportOption(page, "overview_users")).toBeEnabled();
  await select("questions", ["12"]);
  await expect(reportOption(page, "overview_users")).toBeEnabled();
  await page.locator("#overviewUsers [data-user-sort=id_asc]").click();
  await expect(reportOption(page, "overview_users")).toBeEnabled();
  const downloaded = page.waitForEvent("download");
  await chooseReport(page, "overview_users");
  await downloaded;
  const posted = requests.find((entry) => entry.method === "POST" && entry.path === "/api/export/jobs").body;
  const query = new URLSearchParams(requests.filter((entry) => entry.path === "/api/analytics/overview/users").at(-1).search);
  expect(posted.filters).toEqual(JSON.parse(query.get("filters")));
  expect(posted.filters.area).toEqual(expect.arrayContaining(["関西", "関東A"]));
  expect(posted.filters.questions).toEqual(["12"]);
  expect(query.get("sort")).toBe("id_asc");
  expect(posted.sort).toBe("id_asc");
  await page.locator("[data-clear-filters]").click();
  await expect(reportOption(page, "overview_users")).toBeEnabled();
  expect(new URL(page.url()).searchParams.get("overview_filters")).toBeNull();
});

test("conversation pagination retries the same cursor and shows each question's actual mode", async ({ page }) => {
  await installApiMocks(page);
  const cursors = [];
  await page.route(/\/api\/trace\/conversations/, async (route) => {
    const params = new URL(route.request().url()).searchParams;
    if (params.get("space") === "misw") return route.fulfill({ json: { status: "source_pending", conversations: [], page: { nextCursor: "" } } });
    const cursor = params.get("cursor");
    if (!cursor) return route.fulfill({ json: { ...conversations, page: { nextCursor: "older" } } });
    cursors.push(cursor);
    if (cursors.length === 1) return route.fulfill({ status: 503, json: { detail: "temporary" } });
    return route.fulfill({ json: { status: "ready", conversations: [{ ...conversations.conversations[0], conversationId: "older-chat", title: "過去の会話" }], page: { nextCursor: "" } } });
  });
  await page.goto("/dashboard?page=user&roster=roster_1");
  await page.locator("[data-open-conversations]").click();
  await page.locator(".conversationItem").first().click();
  await expect(page.locator("#messageList")).toContainText("社内モード");
  await page.getByRole("button", { name: "過去の会話をさらに読み込む" }).click();
  await expect(page.locator("#messageList")).toContainText("製品の仕様");
  await page.getByRole("button", { name: "会話一覧を再試行" }).click();
  await expect(page.locator("[data-conversation='older-chat']")).toBeVisible();
  expect(cursors).toEqual(["older", "older"]);
  await page.locator("[data-conversation-space]").selectOption("misw");
  await expect(page.locator("#conversationList")).toContainText("まだ接続されていません");
  await expect(page.locator("#messageList .messageBubble")).toHaveCount(0);
});

test("News has a distinct CSV with its own displayed period, population and region", async ({ page }) => {
  await installApiMocks(page);
  let query;
  await page.route(/\/api\/news-usage\/report\.csv/, async (route) => {
    query = new URL(route.request().url()).searchParams;
    await route.fulfill({ contentType: "text/csv", body: "count\n1\n" });
  });
  await page.goto("/dashboard?cohort=hcs&area=関西");
  const downloaded = page.waitForEvent("download");
  await chooseReport(page, "news");
  expect((await downloaded).suggestedFilename()).toBe("news-usage-hcs-2026-08-17-2026-08-23.csv");
  expect(query.get("start")).toBe(newsUsage.windowStart);
  expect(query.get("end")).toBe(newsUsage.windowEnd);
  expect(query.get("expected_published_run_id")).toBe(newsUsage.publishedRunId);
  expect(query.get("expected_roster_fingerprint")).toBe(newsUsage.rosterFingerprint);
  expect(query.get("area_key")).toBe("関西");
});

test("malformed News rows keep sibling charts and the valid entries in the same breakdown", async ({ page }) => {
  await installApiMocks(page, { newsUsageOverride: {
    newsCategories: [...newsUsage.newsCategories, {key: "incomplete"}], societyCategories: null,
  }});
  await page.goto("/dashboard");
  await expect(page.locator('[data-module=newsTrend] canvas')).toBeVisible();
  await expect(page.locator('[data-module=newsShare] canvas')).toBeVisible();
  const categories = page.locator('[data-module=newsCategories]');
  await expect(categories.locator("canvas")).toBeVisible();
  await expect(categories).toContainText("1行の数値を確認できません");
  await expect(categories.locator("table")).toContainText("規制・安全");
  const societies = page.locator('[data-module=societyCategories]');
  await expect(societies).toContainText("この内訳を確認できません");
  await expect(societies.locator("canvas")).toHaveCount(0);
});

test("both user tables share sortable headers, and an empty filtered result can be cleared", async ({page}) => {
  const population = [{id:"00abc", area:"関西", role:"本社MR", employment:"コントラクト", questions:12},
                      {id:"0000d", area:"関東A", role:"コントラクトMR", employment:"コントラクト", questions:5}];
  const {overviewUsers} = require("./fixtures");
  const users = population.map((row) => ({...overviewUsers.users[0], rosterId:row.id, area:row.area,
    role:row.role, department:"MR(DM)", employmentType:row.employment, userMessageCountInPeriod:row.questions}));
  await installApiMocks(page, {usersOverride:{users}});
  for (const url of ["/dashboard", "/dashboard?page=user"]) {
    await page.goto(url);
    const grid = page.locator(".analyticsUserTable");
    await expect(grid).toBeVisible();
    await expect(grid.locator(".gridSort")).toHaveCount(8);
    await expect(grid.getByRole("columnheader", {name:/入社年度|役割/})).toHaveCount(0);
    await expect(grid.locator("tbody")).not.toContainText("回答試行");
    const link = grid.locator('a[data-roster="00abc"]');
    await expect(link).toHaveAttribute("href", /[?&]roster=00abc(?:&|$)/);
    await expect(grid).toContainText("コントラクトMR");
  }
  const grid = page.locator("#chooserUsers"), menu = page.locator(".userFilterPopup:popover-open");
  await grid.locator('[data-filter-field="area"]').click();
  await menu.locator('input[value="関東A"]').check();
  await menu.getByRole("button",{name:"適用"}).click();
  await expect(grid.locator("tbody tr")).toHaveCount(1);
  await expect(grid.locator("tbody")).toContainText("0000d");
  await grid.locator('[data-filter-field="questions"]').click();
  await menu.locator('input[value="12"]').check();
  await menu.getByRole("button",{name:"適用"}).click();
  await expect(grid).toContainText("条件に一致するユーザーは0名");
  await page.getByRole("button",{name:"絞り込みを解除"}).click();
  await expect(grid.locator("tbody tr")).toHaveCount(2);
  await grid.locator('[data-user-sort="messages_asc"]').click();
  await expect(grid.locator("tbody tr").first()).toContainText("0000d");
  await grid.locator('[data-filter-field="employmentType"]').click();
  await menu.getByLabel("社員MR", {exact:true}).check();
  await menu.getByRole("button",{name:"適用"}).click();
  await expect(grid.locator("tbody tr")).toHaveCount(1);
  await expect(grid.locator("tbody")).toContainText("00abc");
});
