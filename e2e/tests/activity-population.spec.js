const { test, expect } = require("@playwright/test");
const { installApiMocks, overview, users } = require("./fixtures");
const { applyPreset } = require("./date-range-helpers");

function population(counts) {
  const segments = [
    ...overview.activityDistribution.map((row, index) => ({ ...row, count: counts[index], rate: counts[index] / 139 })),
    { key: "pending", label: "判定保留", count: 57, rate: 57 / 139 },
  ];
  return {
    scopeUserCount: 139, activityUnclassified: 57, activityPendingReasons: { unbound: 57 },
    activityDistribution: segments,
    activityByArea: [{ label: "関東A", total: 139, segments }],
    activityByRole: [{ label: "社員MR", total: 139, segments }],
  };
}

test("all MR are counted in five activity bands when the period changes or an older payload is returned", async ({ page }) => {
  const figures = population([9, 12, 23, 95, 0]);
  figures.activityUnclassified = 0;
  figures.activityPendingReasons = {};
  figures.activityDistribution.pop(); // Current API has already merged all 57 into dormant.
  await installApiMocks(page, { overviewOverride: figures });
  await page.goto("/dashboard");
  const module = page.locator('[data-module="activity"]');
  await expect(module.getByRole("heading", { name: "対象MRの内訳（139人）" })).toBeVisible();
  async function checkDormant(count) {
    await expect(module.locator(".activityCounts tr")).toHaveCount(6); // header and five bands
    const row = module.locator(".activityCounts tr").filter({ hasText: "休眠ユーザー" });
    await expect(row).toContainText(count + "人");
    await expect(row).toContainText((100 * count / 139).toFixed(1) + "%");
    await expect(module).not.toContainText("記録なし");
    await expect(module).not.toContainText("利用アカウントと名簿が未連携");
    await expect(module.locator('.moduleMessage[data-state="warning"]')).toHaveCount(0);
    for (const id of ["areaActivityChart", "roleActivityChart"]) {
      const series = await module.locator("#" + id).evaluate(canvas =>
        window.Chart.getChart(canvas).data.datasets.find(item => item.label === "休眠ユーザー").data);
      expect(series[0]).toBeCloseTo(100 * count / 139);
    }
  }
  await checkDormant(95);
  Object.assign(figures, population([7, 20, 26, 29, 0]));
  await applyPreset(module.locator("form"), "last_14d");
  await expect(module.locator(".activityCounts tr").filter({ hasText: "ヘビーユーザー" })).toContainText("7人");
  await checkDormant(86);
});

test("an older response can recover the overall count but cannot invent group membership", async ({ page }) => {
  const figures = population([9, 12, 23, 38, 0]);
  // The mock merges these overrides onto a current payload before serializing it.
  figures.activityUnclassified = undefined;
  figures.activityPendingReasons = undefined;
  figures.activityDistribution = figures.activityDistribution.filter(row => row.key !== "pending");
  for (const group of [...figures.activityByArea, ...figures.activityByRole]) {
    group.total = 82;
    group.segments = figures.activityDistribution;
  }
  await installApiMocks(page, { overviewOverride: figures });
  await page.goto("/dashboard");
  const module = page.locator('[data-module="activity"]');
  await expect(module.getByRole("heading", { name: "対象MRの内訳（139人）" })).toBeVisible();
  await expect(module.locator(".activityCounts tr").filter({ hasText: "内訳不明" })).toContainText("57人");
  await expect(module).toContainText("地域別構成を確認できません。");
  await expect(module).toContainText("役割別構成を確認できません。");
});

test("user tables, legacy filters and bookmarks use one dormant category", async ({ page }) => {
  const first = { ...users.users[0], activity: null, activityLabel: "判定保留", businessQuestionDays: 0 };
  const gap = { ...users.users[1], activity: null, activityLabel: "集計データ不足", businessQuestionDays: null };
  const dormant = { ...first, rosterId: "fab03", activity: "dormant", activityLabel: "休眠ユーザー" };
  const usersOverride = { users: [first, dormant, gap], filterOptions: { activityLevel: ["no_record", "dormant", "data_gap"] } };
  await installApiMocks(page, { usersOverride });
  for (const [url, id] of [["/dashboard", "overviewUsers"], ["/dashboard?page=user", "chooserUsers"]]) {
    await page.goto(url);
    const table = page.locator("#" + id);
    await expect(table.locator(".activityBadge.dormant")).toHaveCount(2);
    await expect(table.locator(".activityBadge.unknown")).toHaveText("集計データ不足");
    await table.getByRole("button", { name: "活性度を絞り込み" }).click();
    const choices = page.locator(".gridFilterChoices");
    await expect(choices.getByLabel("休眠ユーザー", { exact: true })).toHaveValue("dormant");
    await expect(choices.getByLabel("集計データ不足", { exact: true })).toHaveValue("data_gap");
    await expect(choices.getByLabel("記録なし", { exact: true })).toHaveCount(0);
  }
  const legacy = encodeURIComponent(JSON.stringify({activityLevel:["no_record"]}));
  await page.goto("/dashboard?page=user&user_filters=" + legacy);
  await expect(page.locator("#chooserUsers .activityBadge")).toHaveText(["休眠ユーザー", "休眠ユーザー"]);
});

test("mixed activity totals keep each area's and role's own label in the tooltip and accessible table", async ({ page }) => {
  const figures = population([9, 12, 23, 38, 0]);
  figures.activityPendingReasons = { unbound: 32, question_coverage: 25 };
  figures.activityDistribution.find(row => row.key === "pending").label = "記録なし・集計データ不足";
  function group(label, counts, pendingLabel) {
    const total = counts.reduce((a, b) => a + b, 0);
    return { label, total, segments: figures.activityDistribution.map((row, i) => ({
      ...row, label: row.key === "pending" ? pendingLabel : row.label,
      count: counts[i], rate: counts[i] / total,
    })) };
  }
  figures.activityByArea = [
    group("関東A", [9, 12, 23, 38, 0, 32], "記録なし"),
    group("関西", [0, 0, 0, 0, 0, 25], "集計データ不足"),
  ];
  figures.activityByRole = [
    group("社員MR", [9, 12, 23, 38, 0, 25], "集計データ不足"),
    group("コントラクトMR", [0, 0, 0, 0, 0, 32], "判定保留"),
  ];
  await installApiMocks(page, { overviewOverride: figures });
  await page.goto("/dashboard");
  const module = page.locator('[data-module="activity"]');
  await expect(module.locator(".activityCounts tr").filter({hasText:"休眠ユーザー"})).toContainText("70人");
  await expect(module.locator(".activityCounts tr").filter({hasText:"集計データ不足"})).toContainText("25人");
  await expect(module).not.toContainText("利用アカウントと名簿が未連携");
  for (const [id, expected] of [
    ["areaActivityChart", [["関東A", "休眠ユーザー", 70], ["関西", "集計データ不足", 25]]],
    ["roleActivityChart", [["社員MR", "集計データ不足", 25], ["コントラクトMR", "休眠ユーザー", 32]]],
  ]) {
    const canvas = page.locator("#" + id);
    await canvas.scrollIntoViewIfNeeded();
    for (const [index, [group, label, count]] of expected.entries()) {
      const row = page.locator("#" + id + " + table tr")
        .filter({ has: page.getByRole("cell", {name:group, exact:true}) })
        .filter({ has: page.getByRole("cell", {name:label, exact:true}) });
      await expect(row.getByRole("cell", {name:String(count), exact:true})).toHaveCount(1);
      const point = await canvas.evaluate((element, { index, label }) => {
        const chart = window.Chart.getChart(element);
        chart.stop();
        chart.update("none");
        const series = chart.data.datasets.findIndex(d => d.label === label);
        return chart.getDatasetMeta(series).data[index].getCenterPoint();
      }, {index, label});
      await canvas.hover({position: point});
      await expect.poll(() => canvas.evaluate(element =>
        window.Chart.getChart(element).tooltip.body?.flatMap(entry => entry.lines).join(" ") || ""
      )).toContain(label + "　" + count + "人");
    }
  }
});
