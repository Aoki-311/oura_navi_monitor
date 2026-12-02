const { test, expect } = require("@playwright/test");
const { installApiMocks } = require("./fixtures");

const cases = [
  { name: "external leads", values: { websearch: 6, internal: 2, standard: 3 }, missing: 1 },
  { name: "tied", values: { websearch: 2, internal: 2 }, missing: 0 },
  { name: "external only", values: { websearch: 1 }, missing: 0 },
  { name: "legacy and unknown only", values: { standard: 3 }, missing: 2 },
];

for (const { name, values, missing } of cases) {
  test(`mode charts, legends and tables keep their meaning when ${name}`, async ({ page }) => {
    const measuredCount = Object.values(values).reduce((sum, n) => sum + n, 0);
    const totalCount = measuredCount + missing;
    const modeMeasurement = { measuredCount, totalCount, measurementState: missing ? "partial" : "measured",
      measurementReason: missing ? "historical_unavailable" : "complete" };
    const rows = Object.entries(values).map(([key, count]) => ({
      key, count, rate: key === "standard" ? null : count / ((values.internal || 0) + (values.websearch || 0)),
      label: key === "websearch" ? "Web検索モード" : key,
    }));
    const modeData = { modeMeasurement, attemptModeMeasurement: modeMeasurement, attemptModes: rows };
    await installApiMocks(page, { overviewOverride: { modeDistribution: rows, ...modeData }, detailOverride: { modes: rows, ...modeData } });
    for (const [url, selector] of [["/dashboard", "modeChart"], ["/dashboard?page=user&roster=roster_1", "personalModes"]]) {
      await page.goto(url);
      const panel = page.locator("article").filter({ has: page.getByRole("heading", { name: "初回質問モード", exact: true }) }).last();
      await expect(panel.getByText("回答試行モード")).toHaveCount(0);
      await expect(panel.locator(".measurementNote")).toHaveCount(0);
      await expect(panel).not.toContainText("Web検索モード");
      const canvas = page.locator("#" + selector);
      if (!values.internal && !values.websearch) {
        await expect(panel).toContainText("社内モード・社外モードに該当する質問はありません");
        await expect(canvas).toHaveCount(0);
        continue;
      }
      await expect(canvas).toBeVisible();
      const legend = await canvas.evaluate(element => {
        const chart = window.Chart.getChart(element);
        return chart.legend.legendItems.map(({ text, fillStyle, index }) => ({
          text, fillStyle, count: chart.data.datasets[0].data[index],
        }));
      });
      expect(legend).toEqual([
        {text: "社内モード", fillStyle: "#2db77c", count: values.internal || 0},
        {text: "社外モード", fillStyle: "#4f7cff", count: values.websearch || 0},
      ]);
      const index = values.websearch ? 1 : 0;
      await canvas.scrollIntoViewIfNeeded();
      const point = await canvas.evaluate((element, i) => {
        const chart = window.Chart.getChart(element);
        const center = chart.getDatasetMeta(0).data[i].getCenterPoint(true);
        const bounds = element.getBoundingClientRect();
        return { x: bounds.left + center.x, y: bounds.top + center.y };
      }, index);
      await page.mouse.move(point.x, point.y);
      const count = index ? values.websearch : values.internal;
      const share = new Intl.NumberFormat("ja-JP", { style: "percent", maximumFractionDigits: 1 })
        .format(count / ((values.internal || 0) + (values.websearch || 0)));
      await expect.poll(() => canvas.evaluate((el) =>
        window.Chart.getChart(el).tooltip.body?.flatMap((row) => row.lines).join("")))
        .toContain(`${count}件（${share}）`);
      const table = canvas.locator("..").locator(".chartDataTable");
      await expect(table.locator("tbody tr").first()).toContainText("社内モード");
      await expect(table.locator("tbody tr").last()).toContainText("社外モード");
    }
  });
}

test("conversation badges stay side by side in a narrow list and missing evidence leaves messages unlabelled", async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 760 });
  await installApiMocks(page);
  const examples = [
    ["internal", "recorded", "社内モード"],
    ["websearch", "recovered", "社外モード（履歴から復元）"],
    ["standard", "recorded", "旧・標準"],
    ["unknown", "conflicting", ""],
    ["unknown", "missing", ""],
    ["unknown", "invalid", ""],
  ];
  await page.route("**/api/trace/conversations?**", route => route.fulfill({
    json: { status: "ready", page: { nextCursor: "" }, conversations:
      [["a", ["internal", "websearch"]], ["b", ["websearch"]], ["c", []]].map(([id, modes]) =>
        ({ conversationId: id, modes, title: id, messageCount: 1, spaceId: "unattributed" })) },
  }));
  await page.route("**/api/trace/messages?**", route => route.fulfill({
    json: { status: "ready", page: { nextCursor: "" },
      messages: examples.map(([mode, modeStatus], i) => ({
        messageId: String(i), role: "user", mode, modeStatus, content: String(i),
      })) },
  }));
  await page.goto("/dashboard?page=user&roster=roster_1");
  await page.locator("[data-open-conversations]").click();
  const items = page.locator(".conversationItem");
  await expect(items.nth(0).locator(".conversationMode")).toHaveText(["社内モード", "社外モード"]);
  const bounds = await items.first().evaluate(el => {
    const [left, right] = [...el.querySelectorAll(".conversationMode")].map(node => node.getBoundingClientRect());
    return { sameRow: left.top === right.top, adjacent: left.right <= right.left, fits: right.right <= el.getBoundingClientRect().right };
  });
  expect(bounds).toEqual({ sameRow: true, adjacent: true, fits: true });
  await expect(items.nth(1).locator(".conversationMode")).toHaveText(["社外モード"]);
  await expect(items.nth(2).locator(".conversationMode")).toHaveCount(0);
  await expect(page.getByText("所属不明", { exact: false })).toHaveCount(0);
  await items.first().click();
  const authors = page.locator("#messageList .messageBubble header .messageAuthor");
  await expect(authors).toHaveCount(examples.length);
  for (let index = 0; index < examples.length; index += 1) {
    const badge = authors.nth(index).locator(".conversationMode");
    if (!examples[index][2]) {
      await expect(badge).toHaveCount(0);
      await expect(authors.nth(index)).toHaveText("ユーザー");
      continue;
    }
    await expect(badge).toHaveText(examples[index][2].split("（")[0]);
    if (examples[index][2].includes("（")) await expect(badge).toHaveAttribute("aria-label", examples[index][2]);
    const sameSize = await authors.nth(index).evaluate(el =>
      getComputedStyle(el.querySelector("strong")).fontSize === getComputedStyle(el.querySelector(".conversationMode")).fontSize);
    expect(sameSize).toBe(true);
  }
});
