const { test, expect } = require("@playwright/test");
const { installApiMocks, overview } = require("./fixtures");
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
  const pending = module.locator(".activityCounts tr").filter({ hasText: "判定保留" });
  await expect(module.getByRole("heading", { name: "対象MRの内訳（139人）" })).toBeVisible();
  await expect(pending).toContainText("57人");
  await expect(pending).toContainText("41.0%");
  await expect(module).toContainText("利用アカウントと名簿が未連携");
  for (const id of ["areaActivityChart", "roleActivityChart"]) {
    const counts = await page.locator("#" + id).evaluate(canvas => {
      const data = window.Chart.getChart(canvas).data;
      return data.datasets.find(series => series.label === "判定保留").data;
    });
    expect(counts[0]).toBeCloseTo(100 * 57 / 139);
  }
  Object.assign(figures, population([7, 20, 26, 29, 0]));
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
  await expect(module.locator(".activityCounts tr").filter({ hasText: "判定保留" })).toContainText("57人");
  await expect(module).toContainText("地域別構成を確認できません。");
  await expect(module).toContainText("役割別構成を確認できません。");
});
