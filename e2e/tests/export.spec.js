const { chooseReport, reportOption } = require("../export-menu.cjs");
const { expect } = require("@playwright/test");
const { nativeExportTest: test } = require("./export-download-server");
const { readFile, readdir } = require("node:fs/promises");
const path = require("node:path");
const { detail, installApiMocks, overviewUsers } = require("./fixtures");
const { applyPreset } = require("./date-range-helpers");

const exportCreates = (requests) => requests.filter((row) => row.method === "POST" && row.path === "/api/export/jobs");
const exportDownloads = (requests, jobId = "") => requests.filter((row) => (
  row.method === "GET"
  && /^\/api\/export\/jobs\/[^/]+\/download$/.test(row.path)
  && (!jobId || row.path === `/api/export/jobs/${jobId}/download`)
));
const exportDeletes = (requests, jobId = "") => requests.filter((row) => (
  row.method === "DELETE"
  && /^\/api\/export\/jobs\/[^/]+$/.test(row.path)
  && (!jobId || row.path === `/api/export/jobs/${jobId}`)
));

async function downloadText(download) {
  const path = await download.path();
  return readFile(path, "utf8");
}

test("the CSV menu shows which reports belong to the current page without requesting a file", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests });
  const entry = page.locator("#exportMenuButton");
  const menu = page.locator("#exportMenuDialog");
  await page.goto("/dashboard");
  await entry.click();
  await expect(menu).toBeVisible();
  await expect(menu.locator("[data-export-kind]")).toHaveCount(4);
  await expect(reportOption(page, "overview_users")).toBeEnabled();
  await expect(reportOption(page, "user_logs")).toBeEnabled();
  await expect(reportOption(page, "news")).toBeEnabled();
  await expect(reportOption(page, "user_detail")).toBeDisabled();
  await page.keyboard.press("Escape");
  await expect(menu).toBeHidden();
  await expect(entry).toBeFocused();
  await entry.click();
  await menu.locator('[data-export-page="user"]').click();
  await expect(page.locator("#userSearch")).toBeVisible();
  await entry.click();
  await expect(reportOption(page, "user_detail")).toBeDisabled();
  await menu.locator('[data-export-page="user"]').click();
  await expect(page.locator("#userSearch")).toBeFocused();
  await page.locator('.userChoice[data-roster="roster_1"]').click();
  await entry.click();
  await expect(reportOption(page, "user_detail")).toBeEnabled();
  await expect(reportOption(page, "overview_users")).toBeDisabled();
  await expect(reportOption(page, "news")).toBeDisabled();
  await menu.locator('[data-export-page="overview"]').click();
  await expect(page.locator("#overviewUsers")).toBeVisible();
  for (const route of ["management", "materials"]) {
    await page.goto("/dashboard?page=" + route);
    await expect(page.getByRole("button", { name: "CSV出力", exact: true })).toBeHidden();
  }
  expect(exportCreates(requests)).toHaveLength(0);
});

test("a News download can be retried and its saved link clears when the News period changes", async ({ page }) => {
  await installApiMocks(page);
  let calls = 0;
  await page.route(/\/api\/news-usage\/report\.csv\?/, (route) => {
    calls += 1;
    return calls === 1 ? route.fulfill({ status: 503, json: { detail: "News CSV unavailable" } })
      : route.fulfill({ contentType: "text/csv", body: "active_users\n4\n" });
  });
  await page.goto("/dashboard");
  await chooseReport(page, "news");
  await expect(page.locator("#exportStatus")).toContainText("少し時間をおいて、もう一度お試しください");
  await expect(page.locator("#exportDownload")).toBeHidden();
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "もう一度試す" }).click();
  expect(await downloadText(await download)).toContain("active_users");
  await expect(page.locator("#exportFeedback")).toHaveAttribute("data-type", "success");
  await expect(page.locator("#exportStatus")).toHaveText("News・学会の利用レポートのダウンロードを開始しました。");
  const saved = page.locator("#exportDownload");
  await expect(saved).toBeVisible();
  const second = page.waitForEvent("download");
  await saved.click();
  expect(await downloadText(await second)).toContain("active_users");
  expect(calls).toBe(2);
  await applyPreset(page.locator("#news-period"), "last_14d");
  await expect(saved).toBeHidden();
  await expect(saved).not.toHaveAttribute("href");
});

async function startSlowFullPeriodNewsExport(page) {
  await page.clock.install({ time: new Date("2026-08-23T12:00:00+09:00") });
  await installApiMocks(page, { newsUsageOverride: {
    windowStart: "2026-03-15T15:00:00Z", windowEnd: "2026-08-23T01:00:00Z",
  } });
  let receiveRoute;
  const pending = new Promise(resolve => { receiveRoute = resolve; });
  await page.route(/\/api\/news-usage\/report\.csv\?/, route => receiveRoute(route));
  await page.goto("/dashboard?preset=all");
  await chooseReport(page, "news");
  const route = await pending;
  await page.clock.fastForward(19000);
  return route;
}

test("a slow full-period News export downloads the CSV for the displayed snapshot", async ({ page }) => {
  const route = await startSlowFullPeriodNewsExport(page);
  const params = new URL(route.request().url()).searchParams;
  expect(Object.fromEntries(params)).toMatchObject({
    start: "2026-03-15T15:00:00Z", end: "2026-08-23T01:00:00Z",
    expected_published_run_id: "news_pub_1", expected_roster_fingerprint: "roster_fixture",
  });
  const csv = "record_type,active_users\nsummary,4\n";
  const [file] = await Promise.all([
    page.waitForEvent("download", { timeout: 10000 }),
    route.fulfill({ contentType: "text/csv; charset=utf-8", body: csv }),
  ]);
  expect(await file.failure()).toBeNull();
  expect(file.suggestedFilename()).toBe("news-usage-all-2026-03-16-2026-08-23.csv");
  expect(await downloadText(file)).toBe(csv);
  await expect(page.locator("#exportFeedback")).toHaveAttribute("data-type", "success");
});

test("changing the News period cancels a slow export without downloading the old dates", async ({ page }) => {
  const downloads = [];
  page.on("download", file => downloads.push(file));
  const route = await startSlowFullPeriodNewsExport(page);
  const cancelled = page.waitForEvent("requestfailed", request => request === route.request());
  await applyPreset(page.locator("#news-period"), "last_14d");
  await route.fulfill({ contentType: "text/csv", body: "active_users\n4\n" });
  expect((await cancelled).failure().errorText).toContain("ERR_ABORTED");
  await expect(reportOption(page, "news")).toBeEnabled();
  await expect(page.locator("#exportDownload")).not.toHaveAttribute("href");
  expect(downloads).toHaveLength(0);
});

test("a change to the News period clears only errors for the previous News report", async ({ page }) => {
  await installApiMocks(page);
  const failed = route => route.fulfill({ status: 503, json: { detail: "unavailable" } });
  await page.route(/\/api\/news-usage\/report\.csv\?/, failed);
  await page.route("**/api/export/jobs", failed);
  await page.goto("/dashboard");
  const status = page.locator("#exportStatus");
  const message = "少し時間をおいて、もう一度お試しください";
  await chooseReport(page, "news");
  await expect(status).toContainText(message);
  await applyPreset(page.locator("#news-period"), "last_14d");
  await expect(status).not.toContainText(message);
  await chooseReport(page, "overview_users");
  await expect(status).toContainText(message);
  await applyPreset(page.locator("#news-period"), "last_7d");
  await expect(reportOption(page, "news")).toBeEnabled();
  await expect(status).toContainText(message);
});

test("leaving News or changing the selected employee cancels their pending download", async ({ page }) => {
  let releaseNews, releasePersonal;
  const newsGate = new Promise(resolve => { releaseNews = resolve; });
  const personalGate = new Promise(resolve => { releasePersonal = resolve; });
  const requests = [];
  await installApiMocks(page, {
    requests,
    beforeExportCreateResponse: job => job.jobId === "job_1" ? personalGate : undefined,
  });
  await page.route(/\/api\/analytics\/users\/roster_2(?:\?.*)?$/, route => route.fulfill({
    json: { ...detail, profile: { ...detail.profile, rosterId: "roster_2" } },
  }));
  await page.route(/\/api\/news-usage\/report\.csv\?/, async route => {
    await newsGate;
    await route.fulfill({ contentType: "text/csv", body: "active_users\n4\n" });
  });
  let downloads = 0;
  page.on("download", () => { downloads += 1; });
  async function startAndLeave(kind, path, leave, release) {
    const arrived = page.waitForRequest(request => new URL(request.url()).pathname === path);
    await chooseReport(page, kind);
    const inflight = await arrived;
    const cancelled = page.waitForEvent("requestfailed", request => request === inflight);
    try { await leave(); } finally { release(); }
    expect((await cancelled).failure().errorText).toContain("ERR_ABORTED");
    await expect(page.locator("#exportDownload")).not.toHaveAttribute("href");
    expect(downloads).toBe(0);
  }
  await page.goto("/dashboard");
  await startAndLeave("news", "/api/news-usage/report.csv",
    () => page.locator('.mainNav [data-page="user"]').click(), releaseNews);
  await page.locator('.userChoice[data-roster="roster_1"]').click();
  await startAndLeave("user_detail", "/api/export/jobs",
    () => page.getByRole("button", { name: "ユーザー一覧に戻る" }).click(), releasePersonal);
  await page.locator('.userChoice[data-roster="roster_2"]').click();
  await expect(reportOption(page, "user_detail")).toBeEnabled();
  const received = page.waitForEvent("download");
  await chooseReport(page, "user_detail");
  expect(await (await received).failure()).toBeNull();
  expect(exportCreates(requests).map(item => item.body.rosterId)).toEqual(["roster_1", "roster_2"]);
});

for (const [kind, columns] of [
  ["overview_users", ["雇用区分", "部門"]],
  ["user_detail", ["セクション", "項目"]],
  ["news", ["record_type", "active_users"]],
]) {
  test(`${kind} exports only the selected column and preserves its report snapshot`, async ({ page }) => {
    const requests = [];
    await installApiMocks(page, { requests });
    await page.route(/\/api\/export\/report-columns\?/, (route) => {
      expect(new URL(route.request().url()).searchParams.get("kind")).toBe(kind);
      return route.fulfill({ json: { columns: columns.map((key) => ({ key, label: key })) } });
    });
    let newsRequest;
    await page.route(/\/api\/news-usage\/report\.csv\?/, (route) => {
      newsRequest = new URL(route.request().url());
      return route.fulfill({ contentType: "text/csv; charset=utf-8", body: "active_users\n3\n" });
    });
    await page.goto(kind === "user_detail" ? "/dashboard?page=user&roster=roster_1" : "/dashboard");
    await page.locator("#exportMenuButton").click();
    await page.locator(`#exportMenuDialog [data-export-columns="${kind}"]`).click();
    const dialog = page.locator("#userLogDialog");
    await expect(dialog.locator("[name=columns]:checked")).toHaveCount(2);
    await dialog.locator("#userLogAllColumns").uncheck();
    await expect(dialog.locator("#userLogSubmit")).toBeDisabled();
    await dialog.getByLabel(columns[1], { exact: true }).check();
    const received = page.waitForEvent("download");
    await dialog.locator("#userLogSubmit").click();
    const file = await received;
    expect(await file.failure()).toBeNull();
    if (kind === "news") {
      expect(JSON.parse(newsRequest.searchParams.get("columns"))).toEqual([columns[1]]);
      expect(newsRequest.searchParams.get("expected_published_run_id")).toBeTruthy();
      expect(await downloadText(file)).toContain("active_users");
    } else {
      expect(exportCreates(requests).at(-1).body).toMatchObject({
        kind, columns: [columns[1]], expectedPublishedRunId: "run-20260823-01",
      });
    }
  });
}

test("user log options require dates and a column and never reuse another selection's file", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests });
  await page.route("**/api/export/user-log-columns", (route) => route.fulfill({ json: { columns: [
    { key: "questionAt", label: "質問日時" }, { key: "team", label: "チーム名" }, { key: "questionText", label: "質問本文" },
  ] } }));
  await page.goto("/dashboard?preset=custom&start=2026-08-14&end=2026-08-15");
  const dialog = page.locator("#userLogDialog");
  const open = async () => {
    await chooseReport(page, "user_logs");
    await expect(dialog.locator("input[name=columns]:checked")).toHaveCount(3);
    await expect(dialog.getByLabel("チーム名")).toBeChecked();
  };
  const save = async () => {
    const download = page.waitForEvent("download");
    await dialog.getByRole("button", { name: "CSVをダウンロード" }).click();
    await downloadText(await download);
    return exportCreates(requests).at(-1).body;
  };
  await open();
  await expect(dialog.locator("[name=startDate]")).toHaveValue("2026-08-14");
  await expect(dialog.locator("[name=endDate]")).toHaveValue("2026-08-15");
  await expect(dialog.locator("[data-log-retention]")).toBeVisible();
  const initial = await save();
  expect(initial.columns).toEqual(["questionAt", "team", "questionText"]);
  await open();
  await dialog.getByLabel("全選択").uncheck();
  await expect(dialog.locator("#userLogSubmit")).toBeDisabled();
  await dialog.getByLabel("質問日時").check();
  await expect(dialog.locator("[data-log-retention]")).toBeHidden();
  await dialog.getByLabel("開始日").fill("2026-08-16");
  await expect(dialog.locator("#userLogSubmit")).toBeDisabled();
  await dialog.getByLabel("終了日").fill("2026-08-16");
  const changed = await save();
  expect(changed).toMatchObject({ kind: "user_logs", columns: ["questionAt"],
    startDate: "2026-08-16", endDate: "2026-08-16" });
  expect(changed).not.toHaveProperty("expectedWindowStart");
  expect(changed.idempotencyKey).not.toBe(initial.idempotencyKey);
});

test("user log column lookup can recover inside the dialog without creating a file", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests });
  let attempts = 0;
  await page.route("**/api/export/user-log-columns", (route) => {
    attempts += 1;
    return attempts === 1 ? route.fulfill({ status: 503, json: { detail: "unavailable" } })
      : route.fulfill({ json: { columns: [{ key: "mode", label: "モード" }] } });
  });
  await page.goto("/dashboard");
  await chooseReport(page, "user_logs");
  const dialog = page.locator("#userLogDialog");
  await expect(dialog.locator("#userLogSubmit")).toBeDisabled();
  await dialog.getByRole("button", { name: "項目を再読み込み" }).click();
  await expect(dialog.getByRole("checkbox", { name: "モード" })).toBeChecked();
  await expect(dialog.locator("#userLogSubmit")).toBeEnabled();
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(page.locator("#exportMenuButton")).toBeFocused();
  expect(exportCreates(requests)).toHaveLength(0);
});

test("summary CSV is anchored to the visible run and the browser can save and retry the same job", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests });
  await page.goto("/dashboard?overview_q=roster_11111111111111111111&overview_activity=high&overview_sort=id_asc");
  const button = reportOption(page, "overview_users");
  await expect(button).toBeEnabled();
  const downloadPromise = page.waitForEvent("download");
  await chooseReport(page, "overview_users");
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toBe("monitor-job_1.csv");
  expect(await downloadText(download)).toContain('"roster_11111111111111111111","high","id_asc"');
  const feedback = page.locator("#exportFeedback");
  await expect(feedback).toBeVisible();
  await expect(feedback.getByRole("status")).toHaveText("ユーザー一覧のダウンロードを開始しました。");
  await expect(page.locator("#exportControls")).toHaveText("CSV出力");
  await feedback.getByRole("button", { name: "ダウンロードの通知を閉じる" }).click();
  await expect(feedback).toBeHidden();
  await page.getByRole("button", { name: "CSV出力", exact: true }).click();
  await page.getByRole("button", { name: "前回のダウンロードを確認" }).click();
  await expect(feedback).toBeVisible();

  const create = requests.find((row) => row.method === "POST" && row.path === "/api/export/jobs");
  expect(create.body).toMatchObject({
    kind: "overview_users",
    q: "roster_11111111111111111111",
    activity: "high",
    sort: "id_asc",
    expectedPublishedRunId: "run-20260823-01",
    expectedRosterFingerprint: "roster-fingerprint-1",
    expectedContentFingerprint: "content-fingerprint-1",
    expectedScopePolicyVersion: "summary_department_v2",
    expectedWindowStart: "2026-08-16T15:00:00Z",
    expectedWindowEnd: "2026-08-23T01:00:00Z",
    expectedWindowTimezone: "Asia/Tokyo",
  });
  expect(create.body.idempotencyKey.length).toBeGreaterThanOrEqual(8);
  expect(exportDownloads(requests, "job_1")).toHaveLength(1);
  expect(create.body).not.toHaveProperty("start");
  expect(create.body).not.toHaveProperty("end");
  const secondDownload = page.waitForEvent("download");
  await page.locator("#exportDownload").click();
  expect(await downloadText(await secondDownload)).toBe(await downloadText(download));
  expect(exportCreates(requests)).toHaveLength(1);
  expect(exportDeletes(requests)).toHaveLength(0);
});

test("summary CSV waits until the latest filter transaction is visible", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, {
    requests,
    overviewUsersDelayByQuery: { "roster_11111111111111111111": 500 },
  });
  await page.goto("/dashboard");
  const button = reportOption(page, "overview_users");
  await expect(button).toBeEnabled();

  await page.locator("#overviewUserSearch").fill("roster_11111111111111111111");
  await expect(button).toBeDisabled();
  await expect(button).toBeEnabled();

  const downloadPromise = page.waitForEvent("download");
  await chooseReport(page, "overview_users");
  const download = await downloadPromise;
  expect(await downloadText(download)).toContain('"roster_11111111111111111111","","last_desc"');
  const create = exportCreates(requests).at(-1);
  expect(create.body.q).toBe("roster_11111111111111111111");
});

for (const scenario of [
  {
    name: "search",
    mutate: (page) => page.locator("#overviewUserSearch").fill("roster_11111111111111111111"),
    assertRequest: (body) => expect(body.q).toBe("roster_11111111111111111111"),
  },
  {
    name: "activity",
    mutate: async (page) => {
      await page.locator('[data-filter-field="activityLevel"]').click();
      const menu = page.locator(".userFilterPopup:popover-open");
      await menu.locator('input[value="high"]').check();
      await menu.getByRole("button", { name: "適用" }).click();
    },
    assertRequest: (body) => expect(body.filters.activityLevel).toEqual(["high"]),
  },
  {
    name: "sort",
    mutate: (page) => page.locator("#overviewUsers [data-user-sort=id_asc]").click(),
    assertRequest: (body) => expect(body.sort).toBe("id_asc"),
  },
]) {
  test(`summary CSV cancels an in-flight export when ${scenario.name} changes`, async ({ page }) => {
    const requests = [];
    let releaseFirstCreate;
    const firstCreateGate = new Promise((resolve) => { releaseFirstCreate = resolve; });
    await installApiMocks(page, {
      requests,
      beforeExportCreateResponse: (job) => job.jobId === "job_1" ? firstCreateGate : undefined,
    });
    await page.goto("/dashboard");
    const button = reportOption(page, "overview_users");
    await expect(button).toBeEnabled();

    let downloadCount = 0;
    page.on("download", () => { downloadCount += 1; });
    const firstCreate = page.waitForRequest((request) => (
      request.method() === "POST" && new URL(request.url()).pathname === "/api/export/jobs"
    ));
    await chooseReport(page, "overview_users");
    const firstRequest = await firstCreate;
    const cancelled = page.waitForEvent("requestfailed", (request) => request === firstRequest);
    await scenario.mutate(page);
    await expect(button).toBeEnabled();
    releaseFirstCreate();
    expect((await cancelled).failure().errorText).toContain("ERR_ABORTED");
    expect(downloadCount).toBe(0);
    await expect(page.locator("#exportFeedback")).toBeHidden();
    await expect(button).toBeEnabled();
    const firstCreateBody = exportCreates(requests)[0].body;
    expect(exportDownloads(requests, "job_1")).toHaveLength(0);

    const downloadPromise = page.waitForEvent("download");
    await chooseReport(page, "overview_users");
    const download = await downloadPromise;
    expect(downloadCount).toBe(1);
    const latestCreate = exportCreates(requests).at(-1);
    scenario.assertRequest(latestCreate.body);
    expect(latestCreate.body.idempotencyKey).not.toBe(firstCreateBody.idempotencyKey);
    expect(await downloadText(download)).toContain(latestCreate.body.idempotencyKey);
  });
}

test("changing filters hides the completed download from the previous context", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests });
  await page.goto("/dashboard");
  const button = reportOption(page, "overview_users");
  const saved = page.waitForEvent("download");
  await chooseReport(page, "overview_users");
  await saved;
  await expect(page.locator("#exportDownload")).toBeVisible();
  await page.locator("#overviewUserSearch").fill("roster_11111111111111111111");
  await expect(page.locator("#exportDownload")).toBeHidden();
  await expect(button).toBeEnabled();
  expect(exportDeletes(requests)).toHaveLength(0);
});

test("a slow stale search cannot replace the latest export context", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, {
    requests,
    overviewUsersDelayByQuery: { "roster_aaaaaaaaaaaaaaaaaaaa": 800, "roster_bbbbbbbbbbbbbbbbbbbb": 50 },
    overviewUsersByQuery: {
      "roster_aaaaaaaaaaaaaaaaaaaa": { users: [{ ...overviewUsers.users[0], area: "検索 A" }] },
      "roster_bbbbbbbbbbbbbbbbbbbb": { users: [{ ...overviewUsers.users[0], area: "検索 B" }] },
    },
  });
  await page.goto("/dashboard");
  const button = reportOption(page, "overview_users");
  const search = page.locator("#overviewUserSearch");
  await expect(button).toBeEnabled();

  const requestA = page.waitForRequest((request) => (
    new URL(request.url()).pathname === "/api/analytics/overview/users"
    && new URL(request.url()).searchParams.get("q") === "roster_aaaaaaaaaaaaaaaaaaaa"
  ));
  await search.fill("roster_aaaaaaaaaaaaaaaaaaaa");
  await requestA;
  const requestB = page.waitForRequest((request) => (
    new URL(request.url()).pathname === "/api/analytics/overview/users"
    && new URL(request.url()).searchParams.get("q") === "roster_bbbbbbbbbbbbbbbbbbbb"
  ));
  await search.fill("roster_bbbbbbbbbbbbbbbbbbbb");
  await requestB;
  await expect(button).toBeEnabled();
  await expect(page.locator("#overviewUsers")).toContainText("検索 B");
  await page.waitForTimeout(850);
  await expect(button).toBeEnabled();
  await expect(page.locator("#overviewUsers")).toContainText("検索 B");
  await expect(page.locator("#overviewUsers")).not.toContainText("検索 A");

  const downloadPromise = page.waitForEvent("download");
  await chooseReport(page, "overview_users");
  const download = await downloadPromise;
  const create = exportCreates(requests).at(-1);
  expect(create.body.q).toBe("roster_bbbbbbbbbbbbbbbbbbbb");
  expect(create.body.expectedContentFingerprint).toBe("content-fingerprint-1");
  expect(await downloadText(download)).toContain('"roster_bbbbbbbbbbbbbbbbbbbb","","last_desc"');
});

for (const scenario of [
  {
    name: "area",
    prepare: (page) => expect(page.locator('#regionRanking [data-area="関西"]')).toBeVisible(),
    mutate: (page) => page.locator('#regionRanking [data-area="関西"]').click(),
    assertRequest: (body) => expect(body.areaKey).toBe("関西"),
  },
  {
    name: "preset",
    prepare: async () => {},
    mutate: async (page) => {
      await applyPreset(page.locator("#mainPeriod"), "last_14d");
    },
    assertRequest: (body) => expect(body.preset).toBe("last_14d"),
  },
]) {
  test(`summary CSV invalidates an in-flight export when ${scenario.name} changes`, async ({ page }) => {
    const requests = [];
    let releaseFirstCreate;
    const firstCreateGate = new Promise((resolve) => { releaseFirstCreate = resolve; });
    await installApiMocks(page, {
      requests,
      beforeExportCreateResponse: (job) => job.jobId === "job_1" ? firstCreateGate : undefined,
    });
    await page.goto("/dashboard");
    const button = reportOption(page, "overview_users");
    await expect(button).toBeEnabled();
    await scenario.prepare(page);

    let downloadCount = 0;
    page.on("download", () => { downloadCount += 1; });
    const firstCreate = page.waitForRequest((request) => (
      request.method() === "POST" && new URL(request.url()).pathname === "/api/export/jobs"
    ));
    await chooseReport(page, "overview_users");
    const firstRequest = await firstCreate;
    const firstCancelled = page.waitForEvent("requestfailed", (request) => request === firstRequest);
    await scenario.mutate(page);
    await expect(button).toBeEnabled();
    releaseFirstCreate();
    expect((await firstCancelled).failure().errorText).toContain("ERR_ABORTED");
    expect(downloadCount).toBe(0);
    expect(exportDownloads(requests)).toHaveLength(0);

    const downloadPromise = page.waitForEvent("download");
    await chooseReport(page, "overview_users");
    const download = await downloadPromise;
    const creates = exportCreates(requests);
    expect(creates).toHaveLength(2);
    scenario.assertRequest(creates[1].body);
    expect(creates[1].body.idempotencyKey).not.toBe(creates[0].body.idempotencyKey);
    expect(await downloadText(download)).toContain(creates[1].body.idempotencyKey);
  });
}

test("CSV receipt errors explain whether to retry or check configuration and keep the same key", async ({ page }) => {
  await installApiMocks(page, { requests: [] });
  const keys = [];
  const diagnostics = [
    { code: "export_receipt_unavailable", message: "CSVの作成結果を確認できません。少し待って、同じ条件で再試行してください。" },
    { code: "export_receipt_configuration", message: "CSVの作成記録にアクセスできません。管理者に保存先と権限の確認を依頼してください。" },
  ];
  await page.route("**/api/export/jobs", async route => {
    keys.push(route.request().postDataJSON().idempotencyKey);
    const detail = diagnostics[keys.length - 1];
    if (detail) return route.fulfill({ status: 503, json: { detail } });
    return route.fallback();
  });
  await page.goto("/dashboard");
  const button = reportOption(page, "overview_users");
  for (const diagnostic of diagnostics) {
    await chooseReport(page, "overview_users");
    const expected = diagnostic.code === "export_receipt_configuration"
      ? "CSVを保存できませんでした。管理者にお問い合わせください。"
      : "CSVを用意できませんでした。少し時間をおいて、もう一度お試しください。";
    await expect(page.locator("#exportStatus")).toHaveText(expected);
    await expect(page.locator("#exportRetryButton")).toBeVisible({ visible: diagnostic.code === "export_receipt_unavailable" });
    await expect(button).toBeEnabled();
  }
  const download = page.waitForEvent("download");
  await chooseReport(page, "overview_users");
  expect(await downloadText(await download)).toContain(keys[0]);
  expect(keys).toHaveLength(3);
  expect(new Set(keys).size).toBe(1);
});

test("same export context reuses its idempotency key but a changed context gets a new key", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests });
  await page.goto("/dashboard");
  const button = reportOption(page, "overview_users");
  const first = page.waitForEvent("download");
  await chooseReport(page, "overview_users");
  await first;
  await expect(button).toBeEnabled();
  const retryDownloadPromise = page.waitForEvent("download");
  await chooseReport(page, "overview_users");
  const retryDownload = await retryDownloadPromise;
  expect(await downloadText(retryDownload)).toContain('"job_1"');
  const retryCreates = exportCreates(requests);
  expect(retryCreates).toHaveLength(2);
  expect(retryCreates[1].body.idempotencyKey).toBe(retryCreates[0].body.idempotencyKey);

  await page.locator("#overviewUserSearch").fill("roster_11111111111111111111");
  await expect(button).toBeEnabled();
  const changedDownloadPromise = page.waitForEvent("download");
  await chooseReport(page, "overview_users");
  const changedDownload = await changedDownloadPromise;
  const changedCreate = exportCreates(requests).at(-1);
  expect(changedCreate.body.idempotencyKey).not.toBe(retryCreates[0].body.idempotencyKey);
  expect(await downloadText(changedDownload)).toContain('"roster_11111111111111111111","","last_desc"');
});

test("user CSV stays disabled when personal analytics fails even if conversations remain", async ({ page }) => {
  await installApiMocks(page, { failDetail: true });
  await page.goto("/dashboard?page=user&roster=roster_1");
  await page.locator("[data-open-conversations]").click();
  await expect(page.locator("#conversationList")).toContainText("製品情報の確認");
  await expect(reportOption(page, "user_detail")).toBeDisabled();
});

test("an invalid export response cannot start a download or show false success", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests, invalidExportResponse: true });
  await page.goto("/dashboard");
  await chooseReport(page, "overview_users");
  await expect(page.locator("#exportStatus")).toContainText("CSVを用意できませんでした");
  expect(requests.some((row) => row.path.endsWith("/download"))).toBeFalsy();
  await expect(page.locator("#exportStatus")).not.toContainText("ダウンロードを開始");
});

async function expectSavedCsv(page, jobId, dir) {
  const filename = `monitor-${jobId}.csv`;
  const expected = page.attachmentServer.sentAttachments.get(filename);
  expect(expected).toContain(`idempotency_key\n"${jobId}",`);
  await expect.poll(async () => {
    try {
      return await readFile(path.join(dir, filename));
    } catch (error) {
      if (error.code === "ENOENT") return null;
      throw error;
    }
  }, { message: `Chromium must save the complete ${filename}` }).toEqual(Buffer.from(expected, "utf8"));
}

async function downloadNewCsv(page, jobId, dir) {
  await chooseReport(page, "overview_users");
  await expect(page.locator("#exportFeedback")).toHaveAttribute("data-type", "success");
  await expectSavedCsv(page, jobId, dir);
  const retry = page.locator("#exportDownload");
  await expect(retry).toBeVisible();
  await expect(retry).toHaveAttribute("href", `/api/export/jobs/${jobId}/download`);
}

async function openTimedExport(page, time, dir) {
  let now = Date.parse(time);
  await page.clock.install({ time: new Date(now) });
  await installApiMocks(page, { exportNow: () => now });
  await page.goto("/dashboard?preset=today");
  await downloadNewCsv(page, "job_1", dir);
  return {
    oldUrl: await page.locator("#exportDownload").getAttribute("href"),
    advanceMinutes: async (minutes) => {
      const elapsed = minutes * 60 * 1000;
      now += elapsed;
      await page.clock.fastForward(elapsed);
    },
  };
}

test("same-day expiry removes the old CSV link and a new file downloads", async ({ page, nativeDownloadDir }) => {
  const { oldUrl, advanceMinutes } = await openTimedExport(page, "2026-08-23T12:18:00+09:00", nativeDownloadDir);
  await advanceMinutes(59);
  await expect(page.locator("#exportDownload")).toBeVisible();
  await advanceMinutes(2);
  await expect(page.locator("#exportDownload")).toBeHidden();
  await expect(page.locator("#exportDownload")).not.toHaveAttribute("href");
  await expect(page.locator("#exportStatus")).toContainText("期限が切れました");
  expect((await page.request.get(oldUrl)).status()).toBe(410);
  await downloadNewCsv(page, "job_2", nativeDownloadDir);
  expect((await page.request.get(oldUrl)).status()).toBe(410);
});

test("Tokyo midnight removes yesterday's CSV link and a new file downloads", async ({ page, nativeDownloadDir }) => {
  const { oldUrl, advanceMinutes } = await openTimedExport(page, "2026-08-23T23:55:00+09:00", nativeDownloadDir);
  const period = page.locator("#mainPeriod [data-applied-range]");
  await expect(period).toHaveText("2026/08/23");
  // A relative report expires at Tokyo midnight even inside its first hour.
  await advanceMinutes(10);
  await expect(period).toHaveText("2026/08/24");
  await expect(page.locator("#exportDownload")).toBeHidden();
  await expect(page.locator("#exportDownload")).not.toHaveAttribute("href");
  expect((await page.request.get(oldUrl)).status()).toBe(410);
  await downloadNewCsv(page, "job_2", nativeDownloadDir);
  expect((await page.request.get(oldUrl)).status()).toBe(410);
  await expect(page.locator("#exportDownload")).toBeVisible();
});

test("a failed native transfer reports failure and retries the same file", async ({ page }) => {
  const requests = [];
  await installApiMocks(page, { requests, exportDownloadFailures: 1 });
  await page.goto("/dashboard");
  await chooseReport(page, "overview_users");
  await expect.poll(() => exportDownloads(requests).length).toBe(1);
  await expect(page.locator("#exportStatus")).toContainText("CSVをダウンロードできませんでした");
  await expect(page.locator("#exportFeedback")).toHaveAttribute("data-type", "error");
  await expect(page.locator("#exportDownload")).toBeVisible();
  const retry = page.waitForEvent("download", download => download.failure().then(error => error === null));
  await page.locator("#exportDownload").click();
  const downloaded = await retry;
  expect(await downloadText(downloaded)).toContain('"job_1"');
  await expect(page.locator("#exportFeedback")).toHaveAttribute("data-type", "success");
  expect(exportCreates(requests)).toHaveLength(1);
});

test("a gateway error without a Monitor receipt offers a retry instead of a CSV", async ({ page }) => {
  await installApiMocks(page);
  const normal = page.attachmentServer.download;
  let first = true;
  page.attachmentServer.download = pathname => {
    if (!first) return normal(pathname);
    first = false;
    return { status: 503, omitReceipt: true };
  };
  await page.goto("/dashboard");
  await chooseReport(page, "overview_users");
  await expect(page.locator("#exportFeedback")).toHaveAttribute("data-type", "error");
  const saved = page.waitForEvent("download");
  await page.locator("#exportDownload").click();
  expect(await downloadText(await saved)).toContain('"job_1"');
  await expect(page.locator("#exportFeedback")).toHaveAttribute("data-type", "success");
});

test("each tab waits for its own download and reports an unconfirmed response on timeout", async ({ page, context }) => {
  await page.clock.install();
  await installApiMocks(page);
  const second = await context.newPage();
  second.attachmentServer = page.attachmentServer;
  await installApiMocks(second);
  let intercept;
  const intercepted = new Promise(resolve => { intercept = resolve; });
  await page.route(/\/download\?transfer=/, route => intercept(route));
  await Promise.all([page.goto("/dashboard"), second.goto("/dashboard")]);
  await chooseReport(page, "overview_users");
  const held = await intercepted;
  const saved = second.waitForEvent("download");
  await chooseReport(second, "overview_users");
  expect(await downloadText(await saved)).toContain('"job_1"');
  await expect(second.locator("#exportFeedback")).toHaveAttribute("data-type", "success");
  await expect(page.locator("#exportStatus")).toHaveText("CSVを取得しています。");
  await page.clock.fastForward(121000);
  await expect(page.locator("#exportStatus")).toContainText("開始を確認できませんでした");
  await expect(page.locator("#exportDownload")).toBeVisible();
  await held.abort().catch(() => {});
  await second.close();
});

async function fillTransportSlots(page, count) {
  await page.evaluate(count => {
    for (let index = 0; index < count; index++) {
      const frame = document.createElement("iframe");
      frame.hidden = true;
      frame.dataset.csvTransport = "";
      document.body.append(frame);
    }
  }, count);
}

test("a pending browser handoff survives a second native download when this tab's targets are occupied", async ({ page, nativeDownloadDir }) => {
  await installApiMocks(page);
  await page.goto("/dashboard");
  await fillTransportSlots(page, 15);
  const cdp = await page.context().newCDPSession(page);
  try {
    await cdp.send("Fetch.enable", { patterns: [{ urlPattern: "*/api/export/jobs/job_1/download?transfer=*", requestStage: "Response" }] });
    const paused = new Promise(resolve => cdp.once("Fetch.requestPaused", resolve));
    await chooseReport(page, "overview_users");
    const first = await paused;
    await expect(page.locator("#exportFeedback")).toHaveAttribute("data-type", "success");
    expect(await readdir(nativeDownloadDir)).toEqual([]);
    // Chromium has received the cookie but has not yet handed off the attachment.
    await page.locator("#overviewUserSearch").fill("roster_11111111111111111111");
    await chooseReport(page, "overview_users");
    const link = page.locator("#exportDownload");
    await expect(link).toHaveText("ダウンロードする");
    await expect(link).toHaveAttribute("target", "_blank");
    await expect(link).not.toHaveAttribute("download");
    await link.click();
    await expectSavedCsv(page, "job_2", nativeDownloadDir);
    await expect(link).toHaveAttribute("href", "/api/export/jobs/job_2/download");
    await cdp.send("Fetch.continueResponse", { requestId: first.requestId });
    await expectSavedCsv(page, "job_1", nativeDownloadDir);
    await expect(page.locator("iframe[data-csv-transport]")).toHaveCount(16);
  } finally {
    await cdp.detach();
  }
});

test("a sign-in response for the separate download link leaves the dashboard open and saves no CSV", async ({ page, context, nativeDownloadDir }) => {
  await page.clock.install();
  await installApiMocks(page);
  page.attachmentServer.download = () => ({ status: 200, omitReceipt: true, html: "<h1>Sign in</h1>" });
  await page.goto("/dashboard");
  await fillTransportSlots(page, 16);
  await chooseReport(page, "overview_users");
  const opened = context.waitForEvent("page");
  await page.locator("#exportDownload").click();
  const signIn = await opened;
  await expect(signIn.getByRole("heading", { name: "Sign in" })).toBeVisible();
  await expect(page).toHaveURL(/\/dashboard(?:\?|$)/);
  await page.clock.fastForward(121000);
  await expect(page.locator("#exportStatus")).toContainText("開始を確認できませんでした");
  expect(await readdir(nativeDownloadDir)).toEqual([]);
});

test("an authorization error releases its native target without saving a CSV", async ({ page, nativeDownloadDir }) => {
  await installApiMocks(page);
  page.attachmentServer.download = () => ({ status: 403 });
  await page.goto("/dashboard");
  await chooseReport(page, "overview_users");
  await expect(page.locator("#exportFeedback")).toHaveAttribute("data-type", "error");
  await expect(page.locator("#exportStatus")).toContainText("ダウンロードする権限を確認できません");
  await expect(page.locator("#exportDownload")).toBeHidden();
  await expect(page.locator("iframe[data-csv-transport]")).toHaveCount(0);
  expect(await readdir(nativeDownloadDir)).toEqual([]);
});

test("dismissed download progress stays closed and the completed result can be reopened", async ({ page, nativeDownloadDir }) => {
  await installApiMocks(page);
  await page.goto("/dashboard");
  let hold;
  const held = new Promise(resolve => { hold = resolve; });
  await page.route(/job_1\/download\?transfer=/, route => hold(route));
  await chooseReport(page, "overview_users");
  const transfer = await held;
  const feedback = page.locator("#exportFeedback");
  await expect(feedback).toBeVisible();
  await page.locator("#exportDismiss").click();
  await transfer.continue();
  await expect(feedback).toHaveAttribute("data-type", "success");
  await expect(feedback).toBeHidden();
  await expectSavedCsv(page, "job_1", nativeDownloadDir);
  await page.locator("#exportMenuButton").click();
  await page.locator("#exportLastResult").click();
  await expect(feedback).toBeVisible();
  await expect(page.locator("#exportStatus")).toContainText("ダウンロードを開始しました");
});

test("an older slow transfer cannot overwrite the latest download error", async ({ page, nativeDownloadDir }) => {
  await installApiMocks(page);
  const normal = page.attachmentServer.download;
  page.attachmentServer.download = pathname => pathname.includes("/job_2/") ? { status: 403 } : normal(pathname);
  let hold;
  const held = new Promise(resolve => { hold = resolve; });
  await page.route(/job_1\/download\?transfer=/, route => hold(route));
  await page.goto("/dashboard");
  await chooseReport(page, "overview_users");
  const first = await held;
  await page.locator("#overviewUserSearch").fill("roster_11111111111111111111");
  await chooseReport(page, "overview_users");
  await expect(page.locator("#exportStatus")).toContainText("ダウンロードする権限を確認できません");
  await first.continue();
  await expect.poll(() => page.attachmentServer.sentAttachments.size).toBe(1);
  await expectSavedCsv(page, "job_1", nativeDownloadDir);
  await expect(page.locator("#exportFeedback")).toHaveAttribute("data-type", "error");
  await expect(page.locator("#exportStatus")).toContainText("ダウンロードする権限を確認できません");
});
