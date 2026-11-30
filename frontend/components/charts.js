import { escapeHtml, moduleMessage } from "./dom.js";
import { ACTIVITY_LABELS, ACTIVITY_DATA_GAP, MIXED_ACTIVITY_DATA, NO_ACTIVITY_RECORD, currentModeRows } from "../viewModels/labels.js";

const instances = new Map();

const palette = Object.freeze({
  blue: "#4f7cff", cyan: "#24b8ae", green: "#2db77c", amber: "#d99b3d",
  red: "#d96b7a", violet: "#8b7be8", slate: "#64748b",
  grid: "rgba(148, 163, 184, .14)", text: "#cbd5e1", muted: "#7f8da8",
});

export const activityColors = [palette.green, palette.blue, palette.amber, palette.slate, palette.violet, "#a8b2bf"];

const centerTotalPlugin = {
  id: "ouraCenterTotal",
  afterDatasetsDraw(chartInstance) {
    const { ctx, chartArea } = chartInstance;
    if (!chartArea) return;
    const total = chartInstance.data.datasets[0]?.data.reduce((sum, value) => sum + Number(value || 0), 0) || 0;
    const x = (chartArea.left + chartArea.right) / 2;
    const y = (chartArea.top + chartArea.bottom) / 2;
    ctx.save();
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillStyle = palette.text;
    ctx.font = "700 21px system-ui, sans-serif";
    ctx.fillText(new Intl.NumberFormat("ja-JP").format(total), x, y - 7);
    ctx.fillStyle = palette.muted;
    ctx.font = "500 11px system-ui, sans-serif";
    ctx.fillText("合計", x, y + 14);
    ctx.restore();
  },
};

function showChartMessage(canvas, message) {
  if (!canvas?.parentElement) return null;
  canvas.parentElement.innerHTML = moduleMessage(message);
  return null;
}

function dataTable(canvas, headers, rows) {
  const existing = canvas.parentElement?.querySelector(".chartDataTable");
  existing?.remove();
  const table = document.createElement("table");
  table.className = "chartDataTable srOnly";
  table.innerHTML = `<caption>${escapeHtml(canvas.getAttribute("aria-label") || "グラフのデータ")}</caption><thead><tr>${headers.map((value) => `<th>${escapeHtml(value)}</th>`).join("")}</tr></thead><tbody>${rows.map((row) => `<tr>${row.map((value) => `<td>${escapeHtml(value)}</td>`).join("")}</tr>`).join("")}</tbody>`;
  canvas.insertAdjacentElement("afterend", table);
  return table;
}

function chart(canvas, config, { summary, headers, rows }) {
  if (!canvas) return null;
  canvas.setAttribute("role", "img");
  canvas.setAttribute("aria-label", summary);
  const table = dataTable(canvas, headers, rows);
  try {
    instances.get(canvas)?.destroy();
    const instance = new window.Chart(canvas.getContext("2d"), config);
    instances.set(canvas, instance);
    return instance;
  } catch {
    // Chart.js may register a partial instance before throwing.
    try { window.Chart?.getChart?.(canvas)?.destroy(); } catch { /* detached canvas */ }
    instances.delete(canvas);
    canvas.hidden = true;
    canvas.parentElement.classList.add("chartFallback");
    table.classList.remove("srOnly");
    table.insertAdjacentHTML("beforebegin", moduleMessage("グラフを表示できないため、数値を表で表示します。"));
    return null;
  }
}

const reducedMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
const baseOptions = {
  responsive: true,
  maintainAspectRatio: false,
  animation: { duration: reducedMotion ? 0 : 300 },
  plugins: {
    legend: { labels: { color: palette.text, usePointStyle: true, boxWidth: 8 } },
    tooltip: { backgroundColor: "rgba(8,15,29,.96)", borderColor: "rgba(120,145,195,.35)", borderWidth: 1 },
  },
  scales: {
    x: { ticks: { color: palette.text }, grid: { color: palette.grid } },
    y: { beginAtZero: true, ticks: { color: palette.text }, grid: { color: palette.grid } },
  },
};

const countTicks = { color: palette.text, precision: 0 };
const countAxis = { ...baseOptions.scales.y, ticks: countTicks };
const countRightAxis = { ...countAxis, position: "right", grid: { drawOnChartArea: false } };

export { chart as managedChart, baseOptions as chartOptions, palette as chartPalette };

function noRows(canvas, rows) {
  if (Array.isArray(rows) && rows.length) return false;
  showChartMessage(canvas, "この期間のデータはありません。");
  return true;
}

export function barChart(canvas, rows, { label = "件数", horizontal = false, color = palette.blue, summary = "件数の棒グラフ" } = {}) {
  if (noRows(canvas, rows)) return null;
  return chart(canvas, {
    type: "bar",
    data: { labels: rows.map((row) => row.label), datasets: [{ label, data: rows.map((row) => row.count), backgroundColor: color, borderRadius: 7 }] },
    options: {
      ...baseOptions, indexAxis: horizontal ? "y" : "x",
      scales: { ...baseOptions.scales, [horizontal ? "x" : "y"]: countAxis },
    },
  }, { summary, headers: ["項目", label], rows: rows.map((row) => [row.label, row.count]) });
}

export function modeChart(canvas, rows, { showShare = false } = {}) {
  const current = currentModeRows(rows);
  if (!current.some((row) => row.count > 0)) {
    return showChartMessage(canvas, "社内モード・社外モードに該当する質問はありません。");
  }
  const colors = { internal: palette.green, websearch: palette.blue };
  return doughnutChart(canvas, current, {
    summary: "初回質問の社内モード・社外モードの構成",
    colors: current.map((row) => colors[row.key]),
    shareUnit: showShare ? "件" : "",
  });
}

export function deviceChart(canvas, rows, summary) {
  const colors = { desktop: palette.blue, mobile: palette.green, tablet: palette.amber };
  return doughnutChart(canvas, rows, { summary, colors: rows.map((row) => colors[row.key] || palette.slate) });
}

export function doughnutChart(canvas, rows, {
  summary = "構成比の円グラフ",
  colors = [palette.green, palette.blue, palette.amber, palette.slate, palette.violet, palette.cyan],
  shareUnit = "", showLegend = true,
} = {}) {
  if (noRows(canvas, rows) || rows.every((row) => Number(row.count) === 0)) return showChartMessage(canvas, "この期間のデータはありません。");
  const total = rows.reduce((sum, row) => sum + row.count, 0);
  const percent = (count) => new Intl.NumberFormat("ja-JP", {
    style: "percent", maximumFractionDigits: 1,
  }).format(count / total);
  const plugins = { ...baseOptions.plugins, legend: { ...baseOptions.plugins.legend, display: showLegend } };
  if (shareUnit) {
    plugins.tooltip = { ...plugins.tooltip, callbacks: {
      title: () => "",
      label: ({ raw, label }) => `${label}　${Number(raw).toLocaleString("ja-JP")}${shareUnit}（${percent(raw)}）`,
    } };
  }
  return chart(canvas, {
    type: "doughnut",
    data: {
      labels: rows.map((row) => row.label),
      datasets: [{ data: rows.map((row) => row.count), backgroundColor: colors, borderWidth: 0 }],
    },
    options: { responsive: true, maintainAspectRatio: false, cutout: "70%", plugins, animation: baseOptions.animation },
    plugins: [centerTotalPlugin],
  }, { summary, headers: shareUnit ? ["項目", shareUnit === "人" ? "人数" : "件数", "構成比"] : ["項目", "件数"],
    rows: rows.map((row) => shareUnit ? [row.label, row.count, percent(row.count)] : [row.label, row.count]) });
}

// Chart labels also supply tooltip titles. The visible caption remains readable
// on narrow screens and long ranges where Chart.js skips some axis ticks.
export function dailyChart(canvas, rows, config, table) {
  const partial = rows.filter((row) => row.isPartial).map((row) => row.date);
  const box = canvas.parentElement;
  if (box.previousElementSibling?.matches("[data-partial-days]")) box.previousElementSibling.remove();
  if (partial.length) {
    const caption = document.createElement("p");
    caption.className = "measurementNote";
    caption.dataset.partialDays = "";
    caption.textContent = `途中集計：${partial.join("、")}（日本時間）`;
    box.before(caption);
  }
  const labels = rows.map((row) => row.isPartial ? `${row.date}（途中集計）` : row.date);
  config.data.labels = labels;
  return chart(canvas, config, { ...table, rows: table.rows.map((row, i) => [labels[i], ...row.slice(1)]) });
}

export function trendChart(canvas, rows) {
  if (noRows(canvas, rows)) return null;
  return dailyChart(canvas, rows, {
    data: {
      datasets: [
        { type: "bar", label: "質問数", data: rows.map((row) => row.questions), backgroundColor: "rgba(79,124,255,.76)", borderRadius: 6, borderSkipped: false, yAxisID: "y" },
        { type: "line", label: "回答成功率", data: rows.map((row) => row.completeDelivery?.value == null ? null : row.completeDelivery.value * 100), borderColor: palette.cyan, backgroundColor: "rgba(39,217,210,.12)", tension: .34, pointRadius: 3, yAxisID: "y1" },
      ],
    },
    options: {
      ...baseOptions,
      interaction: { intersect: false, mode: "index" },
      scales: {
        y: countAxis,
        y1: { beginAtZero: true, max: 100, position: "right", ticks: { color: palette.text, callback: (value) => `${value}%` }, grid: { drawOnChartArea: false } },
        x: { ticks: { color: palette.text }, grid: { display: false } },
      },
    },
  }, { summary: "日別の質問数と回答成功率", headers: ["日付", "質問数", "回答成功率"], rows: rows.map((row) => [row.date, row.questions, row.completeDelivery?.value == null ? "未計測" : `${(row.completeDelivery.value * 100).toFixed(1)}%`]) });
}

export function usageTrendChart(canvas, rows) {
  if (noRows(canvas, rows)) return null;
  return dailyChart(canvas, rows, {
    data: {
      datasets: [
        { type: "bar", label: "質問数", data: rows.map((row) => row.questions), backgroundColor: "rgba(79,124,255,.72)", borderRadius: 6, borderSkipped: false, yAxisID: "y" },
        { type: "line", label: "利用人数", data: rows.map((row) => row.activeUsers), borderColor: palette.cyan, tension: .3, pointRadius: 3, yAxisID: "y1" },
      ],
    },
    options: { ...baseOptions, interaction: { intersect: false, mode: "index" }, scales: { ...baseOptions.scales, y: countAxis, y1: countRightAxis } },
  }, { summary: "日別の質問数と利用人数", headers: ["日付", "質問数", "利用人数"], rows: rows.map((row) => [row.date, row.questions ?? "未確認", row.activeUsers ?? "未確認"]) });
}

export function newsUsageTrendChart(canvas, rows) {
  if (noRows(canvas, rows)) return null;
  return dailyChart(canvas, rows, {
    data: {
      datasets: [
        { type: "bar", label: "記事詳細", data: rows.map((row) => row.detailViews), backgroundColor: "rgba(79,124,255,.72)", borderRadius: 6, borderSkipped: false, yAxisID: "y" },
        { type: "line", label: "利用人数", data: rows.map((row) => row.activeUsers), borderColor: palette.cyan, tension: .3, pointRadius: 3, yAxisID: "y1" },
        { type: "line", label: "外部リンク", data: rows.map((row) => row.outboundClicks), borderColor: palette.amber, tension: .3, pointRadius: 2, yAxisID: "y" },
      ],
    },
    options: { ...baseOptions, interaction: { intersect: false, mode: "index" }, scales: { ...baseOptions.scales, y: countAxis, y1: countRightAxis } },
  }, {
    summary: "日別の記事詳細、外部リンク、利用人数",
    headers: ["日付", "記事詳細", "外部リンク", "利用人数", "公開範囲"],
    rows: rows.map((row) => [row.date, row.detailViews, row.outboundClicks, row.activeUsers, row.isPartial ? "途中集計" : "終日"]),
  });
}

export function stackedChart(canvas, rows, { summary = "活性度構成の100パーセント積み上げ棒グラフ", pendingLabel = "内訳不明" } = {}) {
  if (noRows(canvas, rows)) return null;
  const labels = { ...ACTIVITY_LABELS };
  if (rows.some(row => row.segments?.some(segment => segment.key === "pending"))) labels.pending = pendingLabel;
  const keys = Object.keys(labels);
  function segmentLabel(key, segment) {
    if (key !== "pending" || !segment) return labels[key];
    if ([NO_ACTIVITY_RECORD, ACTIVITY_DATA_GAP, MIXED_ACTIVITY_DATA].includes(segment.label)) return segment.label;
    return pendingLabel === MIXED_ACTIVITY_DATA ? "内訳不明" : pendingLabel;
  }
  const tableRows = [];
  const datasets = keys.map((key, index) => ({
    label: labels[key],
    data: rows.map((row) => {
      const segment = Array.isArray(row.segments) ? row.segments.find((item) => item.key === key) : null;
      const value = key === "pending" && !segment ? 0 : segment?.rate == null ? null : Number(segment.rate) * 100;
      tableRows.push([row.label, segmentLabel(key, segment), segment?.count ?? (key === "pending" ? 0 : "—"), value == null ? "未計測" : `${value.toFixed(1)}%`]);
      return value;
    }),
    backgroundColor: activityColors[index],
  }));
  return chart(canvas, {
    type: "bar",
    data: { labels: rows.map((row) => row.label), datasets },
    options: { ...baseOptions, indexAxis: "y", plugins: { ...baseOptions.plugins, tooltip: { callbacks: {
      label: ({ dataIndex, datasetIndex, raw }) => {
        const segment = rows[dataIndex].segments.find(row => row.key === keys[datasetIndex]);
        return `${segmentLabel(keys[datasetIndex], segment)}　${(segment?.count ?? 0).toLocaleString("ja-JP")}人（${Number(raw).toFixed(1)}%）`;
      },
    } } }, scales: { x: { stacked: true, max: 100, ticks: { color: palette.text, callback: (value) => `${value}%` }, grid: { color: palette.grid } }, y: { stacked: true, ticks: { color: palette.text }, grid: { display: false } } } },
  }, { summary, headers: ["比較対象", "活性度", "人数", "構成比"], rows: tableRows });
}

export function destroyAllCharts() {
  instances.forEach((instance) => {
    try { instance.destroy(); } catch (_error) { /* cleanup must not break page transactions */ }
  });
  instances.clear();
}

export function destroyChartCanvases(canvases) {
  for (const canvas of canvases || []) {
    const instance = instances.get(canvas);
    if (!instance) continue;
    try { instance.destroy(); } catch (_error) { /* the DOM commit already succeeded */ }
    instances.delete(canvas);
  }
}

export function destroyChartsInRoot(root) {
  if (!root) return;
  destroyChartCanvases(
    [...instances.keys()].filter((canvas) => canvas === root || root.contains?.(canvas)),
  );
}
