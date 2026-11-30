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

test("the selected MR population includes employees with unconfirmed history in every chart", async ({ page }) => {
  const figures = population([9, 12, 23, 38, 0]);
  await installApiMocks(page, { overviewOverride: figures });
  await page.goto("/dashboard");
  const module = page.locator('[data-module="activity"]');
  const pending = module.locator(".activityCounts tr").filter({ hasText: "記録なし" });
  await expect(module.getByRole("heading", { name: "対象MRの内訳（139人）" })).toBeVisible();
  await expect(pending).toContainText("57人");
  await expect(pending).toContainText("41.0%");
  await expect(module).toContainText("利用アカウントと名簿が未連携");
  for (const id of ["areaActivityChart", "roleActivityChart"]) {
    const counts = await page.locator("#" + id).evaluate(canvas => {
      const data = window.Chart.getChart(canvas).data;
      return data.datasets.find(series => series.label === "記録なし").data;
    });
    expect(counts[0]).toBeCloseTo(100 * 57 / 139);
  }
  Object.assign(figures, population([7, 20, 26, 29, 0]));
  figures.activityDistribution.find(row => row.key === "pending").label = "記録なし";
  await applyPreset(module.locator("form"), "last_14d");
  await expect(module.locator(".activityCounts tr").filter({ hasText: "ヘビーユーザー" })).toContainText("7人");
  await expect(pending).toContainText("57人");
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

test("both user tables distinguish no attributable record from incomplete statistics", async ({ page }) => {
  const first = { ...users.users[0], activity: null, activityLabel: "判定保留", businessQuestionDays: 0 };
  const second = { ...users.users[1], activity: null, activityLabel: "集計データ不足", businessQuestionDays: null };
  const usersOverride = { users: [first, second], filterOptions: { activityLevel: ["no_record", "data_gap"] } };
  await installApiMocks(page, { usersOverride });
  for (const [url, id] of [["/dashboard", "overviewUsers"], ["/dashboard?page=user", "chooserUsers"]]) {
    await page.goto(url);
    const table = page.locator("#" + id);
    await expect(table.locator(".activityBadge")).toHaveText(["記録なし", "集計データ不足"]);
    await table.getByRole("button", { name: "活性度を絞り込み" }).click();
    const choices = page.locator(".gridFilterChoices");
    await expect(choices.getByLabel("記録なし", { exact: true })).toHaveValue("no_record");
    await expect(choices.getByLabel("集計データ不足", { exact: true })).toHaveValue("data_gap");
    if (id === "chooserUsers") {
      await choices.getByLabel("記録なし", { exact: true }).check();
      await page.getByRole("button", { name: "適用", exact: true }).click();
      await expect(table.locator(".activityBadge")).toHaveText(["記録なし"]);
    }
  }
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
  await expect(module.locator(".activityCounts tr").filter({hasText:"記録なし・集計データ不足"})).toContainText("57人");
  for (const [id, expected] of [
    ["areaActivityChart", [["記録なし", 32], ["集計データ不足", 25]]],
    ["roleActivityChart", [["集計データ不足", 25], ["内訳不明", 32]]],
  ]) {
    const canvas = page.locator("#" + id);
    await canvas.scrollIntoViewIfNeeded();
    for (const [index, [label, count]] of expected.entries()) {
      const table = page.locator("#" + id + " + table");
      await expect(table.getByRole("cell", {name:label, exact:true})).toHaveCount(1);
      const point = await canvas.evaluate((element, index) => {
        const chart = window.Chart.getChart(element);
        chart.stop();
        chart.update("none");
        const series = chart.data.datasets.findIndex(d => d.label === "記録なし・集計データ不足");
        return chart.getDatasetMeta(series).data[index].getCenterPoint();
      }, index);
      await canvas.hover({position: point});
      await expect.poll(() => canvas.evaluate(element =>
        window.Chart.getChart(element).tooltip.body?.flatMap(entry => entry.lines).join(" ") || ""
      )).toContain(label + "　" + count + "人");
    }
  }
});
