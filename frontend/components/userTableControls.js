import { escapeHtml } from "./dom.js";
import { currentModeRows, MODE_LABELS } from "../viewModels/labels.js";
import { compareNullable } from "./collection.js";

const facets = { area: "エリア", role: "役割", employmentType: "雇用区分", hireYear: "入社年度" };
export const userColumns = {
  id: ["利用者番号", "rosterId"], role: ["役割", "role"], area: ["エリア", "area"],
  employment: ["雇用区分", "employmentType"], year: ["入社年度", "hireYear"],
  last: ["最終利用", "lastActiveAt"], days: ["期間内利用日数", "activeDaysInPeriod"],
  messages: ["期間内質問数", "userMessageCountInPeriod"], success: ["回答成功率", "completeDelivery"],
  activity: ["活性度", "activity"],
};

// Only a complete immutable personnel number may leave the input element.
export function analyticsRosterId(value) {
  const id = String(value || "").trim().toLowerCase();
  return /^(?:roster_(?:[a-f0-9]{20}|[a-f0-9]{40})|(?:local|field|roster|user|member|staff|mr|hq)[_-][0-9]{1,19})$/.test(id) ? id : "";
}

export function validRosterInput(input, { localPrefix = false } = {}) {
  const value = input.value.trim().toLowerCase();
  const valid = !value || Boolean(analyticsRosterId(value)) || (localPrefix && /^roster_[a-f0-9]{0,40}$/.test(value));
  const message = valid ? "" : "利用者番号をすべて入力してください。";
  input.setCustomValidity(message);
  input.setAttribute("aria-invalid", String(!valid));
  const hint = input.closest("label")?.querySelector("[data-roster-hint]");
  if (hint) hint.textContent = message;
  return valid;
}

export function userSort(value, fallback = "id_asc") {
  if (value === "name_asc") return "id_asc";
  const [key, direction, extra] = String(value || "").split("_");
  return !extra && Object.hasOwn(userColumns, key) && ["asc", "desc"].includes(direction) ? `${key}_${direction}` : fallback;
}

export function parseFilters(value) {
  try {
    const parsed = typeof value === "string" ? JSON.parse(value) : value;
    return Object.fromEntries(Object.keys(facets).flatMap((key) => {
      const values = parsed?.[key];
      return Array.isArray(values) && values.length
        ? [[key, [...new Set(values.filter((v) => typeof v === "string" && v && v.length <= 120))].sort().slice(0, 100)]]
        : [];
    }));
  } catch { return {}; }
}

export function sortOptions(selected) {
  return Object.entries(userColumns).flatMap(([key, [label]]) => ["asc", "desc"].map((direction) =>
    `<option value="${key}_${direction}" ${selected === key + "_" + direction ? "selected" : ""}>${label}（${direction === "asc" ? "昇順" : "降順"}）</option>`
  )).join("");
}

export function sortHeader(key, sort) {
  const current = sort.startsWith(key + "_");
  const ascending = sort.endsWith("_asc");
  const direction = current && ascending ? "desc" : "asc";
  return `<th scope="col" aria-sort="${current ? ascending ? "ascending" : "descending" : "none"}"><button type="button" class="linkButton" data-user-sort="${key}_${direction}">${userColumns[key][0]}${current ? ascending ? " ↑" : " ↓" : ""}</button></th>`;
}

export function filterOptions(rows) {
  return Object.fromEntries(Object.keys(facets).map((key) =>
    [key, [...new Set(rows.map((row) => String(row[key] ?? "未設定")))].sort()]
  ));
}

export function renderFacets(root, options, filters, change) {
  root.innerHTML = Object.entries(facets).map(([key, label]) => {
    const values = [...new Set([...(options?.[key] || []), ...(filters[key] || [])])];
    return `<label>${label}<select multiple size="3" data-facet="${key}" aria-label="${label}（複数選択）">${values.map((v) =>
      `<option value="${escapeHtml(v)}" ${filters[key]?.includes(v) ? "selected" : ""}>${escapeHtml(v)}</option>`).join("")}</select></label>`;
  }).join("") + '<button type="button" class="ghostButton" data-clear-filters>条件をクリア</button>';
  const selectors = Array.from(root.querySelectorAll("[data-facet]"));
  selectors.forEach((select) => select.addEventListener("change", () => {
    const selections = selectors.map((field) => [
      field.dataset.facet, Array.from(field.selectedOptions, (option) => option.value),
    ]);
    change(parseFilters(Object.fromEntries(selections)));
  }));
  root.querySelector("[data-clear-filters]").addEventListener("click", () => change({}, true));
}

export function chooserRows(users, filters, query, sort) {
  const [key, direction] = sort.split("_");
  const value = (row) => {
    if (key === "success") return row.completeDelivery?.value;
    if (key === "activity") return ["dormant", "low", "middle", "high"].indexOf(row.activity);
    return row[userColumns[key][1]];
  };
  return users.filter((row) => row.rosterId.toLowerCase().includes(query.trim().toLowerCase())
    && Object.entries(filters).every(([field, selected]) => selected.includes(String(row[field] ?? "未設定"))))
    .sort((a, b) => compareNullable(value(a), value(b), direction) || compareNullable(a.rosterId, b.rosterId, "asc"));
}

export function questionAttempts(metrics) {
  if (!Number.isInteger(metrics?.answerAttempts)) return "";
  return `<p data-question-attempts>初回質問 ${Number(metrics.questions)}件 ／ 回答試行 ${Number(metrics.answerAttempts)}件（質問との対応未確認 ${Number(metrics.unlinkedAttempts)}件）</p>`;
}

export function modeCoverage(measurement, rows, unit = "質問") {
  if (!measurement || !Array.isArray(rows)) return "";
  const known = currentModeRows(rows);
  const denominator = known.reduce((total, row) => total + row.count, 0);
  const counts = known.map((row) => `${row.label} ${row.count}件（${denominator ? (row.count * 100 / denominator).toFixed(1) + "%" : "－"}）`).join(" / ");
  const legacy = rows.find((row) => row.key === "standard")?.count || 0;
  return `<p class="measurementNote">${escapeHtml(counts)}　社内・社外の割合の分母 ${denominator}件 / ${MODE_LABELS.standard} ${legacy}件 / ${MODE_LABELS.unknown} ${measurement.totalCount - measurement.measuredCount}件（${unit}全${measurement.totalCount}件）</p>`;
}
