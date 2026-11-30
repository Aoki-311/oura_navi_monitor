import { escapeHtml } from "./dom.js";
import { ACTIVITY_LABELS, ACTIVITY_DATA_GAP, currentModeRows, MODE_LABELS } from "../viewModels/labels.js";
import { compareNullable } from "./collection.js";
import { displayCount, displayMeasuredRate, displayDateTime } from "../viewModels/formatters.js";
import { canonicalDepartment } from "../contracts/analysisScopes.js";
import { jstDate } from "./dateRangeControl.js";

const userColumns = {
  id: ["利用者番号", "rosterId"],
  area: ["エリア", "area"],
  employment: ["雇用区分", "employmentType"],
  last: ["最終利用", "lastDate"],
  days: ["期間内利用日数", "activeDays"],
  messages: ["期間内質問数", "questions"],
  success: ["回答成功率", "successRate"],
  activity: ["活性度", "activityLevel"],
};
const activityLabels = { ...ACTIVITY_LABELS, data_gap: ACTIVITY_DATA_GAP };
const MAX_FILTER_VALUES = 100;
const filterFields = Object.values(userColumns).map(([, field]) => field).filter((field) => field !== "rosterId");
const filterIcon = '<svg aria-hidden="true" width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M2 3h12l-4.7 5.4v4.1l-2.6 1V8.4Z" stroke-linejoin="round"/></svg>';

export function analyticsRosterId(value) {
  const id = String(value || "").trim().toLowerCase();
  return /^(?:[0-9a-f]{5}|roster_(?:[a-f0-9]{20}|[a-f0-9]{40})|(?:local|field|roster|user|member|staff|mr|hq)[_-][0-9]{1,19})$/.test(id) ? id : "";
}

export function validRosterInput(input, { localPrefix = false } = {}) {
  const value = input.value.trim().toLowerCase();
  const partial = /^[0-9a-f]{1,4}$/.test(value);
  const valid = !value || Boolean(analyticsRosterId(value)) || (localPrefix && (partial || /^roster_[a-f0-9]{0,40}$/.test(value)));
  const message = valid ? "" : partial ? "利用者番号を5桁入力してください。" : "利用者番号を確認してください。";
  input.setCustomValidity(message);
  input.setAttribute("aria-invalid", String(Boolean(message)));
  const hint = input.closest("label")?.querySelector("[data-roster-hint]");
  if (hint) hint.textContent = message;
  return valid;
}

export function userSort(value, fallback = "id_asc") {
  if (value === "name_asc") return "id_asc";
  const [key, direction, extra] = String(value || "").split("_");
  return !extra && Object.hasOwn(userColumns, key) && ["asc", "desc"].includes(direction) ? value : fallback;
}

function activityFilterValues(values) {
  return values.flatMap(value => value === "-" ? ["dormant", "data_gap"] : value === "no_record" ? ["dormant"] : [value]);
}

export function parseFilters(value) {
  try {
    const parsed = typeof value === "string" ? JSON.parse(value) : value;
    return Object.fromEntries(filterFields.flatMap((key) => {
      const items = parsed?.[key];
      if (!Array.isArray(items)) return [];
      const valid = items.filter(s => typeof s === "string" && s && s.length <= 120);
      const values = [...new Set(key === "activityLevel" ? activityFilterValues(valid) : valid)].sort();
      return values.length ? [[key, values]] : [];
    }));
  } catch { return {}; }
}

export function employmentLabel(employmentType, role, department) {
  role = String(role || "").normalize("NFKC").trim();
  if (["本部メンバー", "本社メンバー"].includes(role)) return "-";
  const unit = canonicalDepartment(department);
  if (unit && !["MR(DM)", "MR(HCS)", "MR(ブロック)"].includes(unit)) return "-";
  if (["社員MR", "本社MR"].includes(role)) return "社員MR";
  if (role === "コントラクトMR") return role;
  if (!employmentType || employmentType === "-") return "未取得";
  return fieldLabel("employmentType", employmentType);
}

function fieldValue(row, field) {
  switch (field) {
    case "employmentType": {
      const label = employmentLabel(row.employmentType, row.role, row.department);
      return ({"社員MR": "社員", "コントラクトMR": "コントラクト"})[label] || label;
    }
    case "lastDate": return Number.isFinite(Date.parse(row.lastActiveAt)) ? jstDate(row.lastActiveAt) : "-";
    case "activeDays": return row.activeDaysInPeriod == null ? "-" : String(row.activeDaysInPeriod);
    case "questions": return String(row.userMessageCountInPeriod);
    case "successRate": return row.completeDelivery?.value == null ? "-" : String(Math.round(row.completeDelivery.value * 1000));
    case "activityLevel":
      if (row.activity) return row.activity;
      return row.activityLabel === ACTIVITY_DATA_GAP ? "data_gap" : "-";
    default: return String(row[field] || "-");
  }
}

function fieldLabel(field, value) {
  if (field === "employmentType") return ({社員: "社員MR", コントラクト: "コントラクトMR"})[value] || value;
  if (field === "successRate" && value !== "-") return (Number(value) / 10).toFixed(1) + "%";
  if (field === "activityLevel") return activityLabels[value] || value;
  if (field === "lastDate") return value === "-" ? value : value.replaceAll("-", "/");
  return value;
}

function compareUserColumn(left, right, direction) {
  // Match the server's ordering for Japanese area labels and fixed-width IDs.
  if (typeof left === "string" && left && typeof right === "string" && right) {
    const result = left < right ? -1 : left > right ? 1 : 0;
    return direction === "asc" ? result : -result;
  }
  return compareNullable(left, right, direction);
}

export function chooserRows(users, filters, query, sort) {
  const [key, direction] = sort.split("_");
  const sortValue = (row) => {
    if (key === "activity") return ["unused", "dormant", "low", "middle", "high"].indexOf(row.activity);
    if (key === "success") return row.completeDelivery?.value;
    if (key === "days") return row.activeDaysInPeriod;
    if (key === "messages") return row.userMessageCountInPeriod;
    if (key === "last") return row.lastActiveAt || null;
    return fieldValue(row, userColumns[key][1]);
  };
  return users.filter((row) => row.rosterId.toLowerCase().includes(query.trim().toLowerCase())
    && Object.entries(filters).every(([field, selected]) => selected.includes(fieldValue(row, field))))
    .sort((a, b) => compareUserColumn(sortValue(a), sortValue(b), direction) || compareUserColumn(a.rosterId, b.rosterId, "asc"));
}

export function userTableToolbar(searchId, query) {
  return `<div class="userGridTools"><label>利用者番号<input type="search" id="${searchId}" value="${escapeHtml(query)}" placeholder="5桁の番号" autocomplete="off" autocapitalize="none" spellcheck="false"><small data-roster-hint aria-live="polite"></small></label><button type="button" class="ghostButton" data-clear-filters hidden>絞り込みを解除</button></div>`;
}

function detailLink(row, range, chooser) {
  const params = new URLSearchParams({ page: "user", roster: row.rosterId });
  if (range.preset) params.set("preset", range.preset);
  if (range.preset === "custom") {
    params.set("start", range.start);
    params.set("end", range.end);
  }
  const cls = chooser ? "userChoice" : "userRowLink";
  const text = chooser ? row.rosterId : "詳細";
  const attrs = `class="${cls}" data-roster="${escapeHtml(row.rosterId)}" aria-label="${escapeHtml(row.rosterId)}の詳細"`;
  return /^(?:[a-f0-9]{5}|roster_(?:[a-f0-9]{20}|[a-f0-9]{40}|[0-9]{1,19}))$/.test(row.rosterId)
    ? `<a ${attrs} href="/dashboard?${escapeHtml(params.toString())}">${escapeHtml(text)}</a>`
    : `<button type="button" ${attrs}>${escapeHtml(text)}</button>`;
}

function columnHeading(key, label, field, sort, filtered) {
  const active = sort.startsWith(key + "_");
  const ascending = active && sort.endsWith("_asc");
  const sortState = ascending ? "ascending" : "descending";
  const nextDirection = ascending ? "desc" : "asc";
  const nextLabel = ascending ? "降順" : "昇順";
  const arrow = active ? (ascending ? "↑" : "↓") : "";
  return `<th scope="col"${active ? ` aria-sort="${sortState}"` : ""}>
    <div class="userGridHead">
      <button type="button" class="gridSort" data-user-sort="${key}_${nextDirection}" aria-label="${label}を${nextLabel}に並べ替え">${label}<span aria-hidden="true">${arrow}</span></button>
      <button type="button" class="gridFilter${filtered ? " isFiltered" : ""}" data-filter-field="${field}" aria-label="${label}を絞り込み${filtered ? "（適用中）" : ""}" aria-expanded="false">${filterIcon}</button>
    </div></th>`;
}

function activityCell(row, chooser) {
  const badge = `<span class="activityBadge ${escapeHtml(row.activity || "unknown")}">${escapeHtml(row.activityLabel)}</span>`;
  if (chooser || !Number.isInteger(row.businessQuestionDays)) return badge;
  const facts = [
    ["営業日の質問日数", displayCount(row.businessQuestionDays) + "日"],
    ["営業日の質問数", displayCount(row.businessQuestionCount) + "件"],
    ["営業日の利用日数", row.businessUsageDays == null ? "未確認" : displayCount(row.businessUsageDays) + "日"],
    ["確認済みの最終利用", displayDateTime(row.activityLastUsedAt)],
    ["土日の質問数", displayCount(row.weekendQuestionCount) + "件"],
  ];
  return `<details class="activityFacts"><summary>${badge}</summary><dl>${facts.map(([label, value]) =>
    `<div><dt>${label}</dt><dd>${escapeHtml(value)}</dd></div>`).join("")}</dl></details>`;
}

function tableRow(row, range, chooser) {
  const link = detailLink(row, range, chooser);
  const employment = employmentLabel(row.employmentType, row.role, row.department);
  const lastActive = displayDateTime(row.lastActiveAt).replace(/:\d{2}$/, "");
  return `<tr>
    <td class="userGridId">${chooser ? link : escapeHtml(row.rosterId)}</td>
    <td>${escapeHtml(row.area)}</td>
    <td>${escapeHtml(employment)}</td>
    <td>${escapeHtml(lastActive)}</td>
    <td class="gridNumber">${displayCount(row.activeDaysInPeriod)}</td>
    <td class="gridNumber">${displayCount(row.userMessageCountInPeriod)}</td>
    <td class="gridNumber">${escapeHtml(displayMeasuredRate(row.completeDelivery))}</td>
    <td>${activityCell(row, chooser)}</td>
    ${chooser ? "" : `<td>${link}</td>`}
  </tr>`;
}

function positionFilter(popup, button) {
  const rect = button.getBoundingClientRect();
  const below = window.innerHeight - rect.bottom;
  const opensBelow = below >= popup.offsetHeight || below >= rect.top;
  popup.style.left = Math.max(8, Math.min(rect.left, window.innerWidth - popup.offsetWidth - 8)) + "px";
  popup.style.top = (opensBelow
    ? Math.min(rect.bottom + 4, window.innerHeight - popup.offsetHeight - 8)
    : Math.max(8, rect.top - popup.offsetHeight - 4)) + "px";
}

export function renderUserTable(host, {
  id, caption, all, page, sort, filters, query, options, range, onSort, onFilters, onOpen, search,
}) {
  const chooser = id === "chooserUsers";
  const headings = Object.entries(userColumns).map(([key, [label, field]]) => {
    const filtered = field === "rosterId" ? Boolean(query) : Boolean(filters[field]?.length);
    return columnHeading(key, label, field, sort, filtered);
  }).join("");
  const viewRows = page.items.map((row) => tableRow(row, range, chooser)).join("");
  const x = host.querySelector(".tableScroll")?.scrollLeft || 0;
  host.innerHTML = `<div class="tableScroll userGridScroll" tabindex="0" aria-label="${caption}"><table id="${id}" class="analyticsUserTable"><caption class="srOnly">${caption}</caption><thead><tr>${headings}${chooser ? "" : "<th scope=col><span class=srOnly>詳細</span></th>"}</tr></thead><tbody>${viewRows || `<tr><td colspan="${chooser ? 8:9}" class="gridEmpty">条件に一致するユーザーは0名です。</td></tr>`}</tbody></table></div><div class="userFilterPopup" popover="auto" role="dialog"></div>`;
  host.querySelector(".tableScroll").scrollLeft = x;
  const popup = host.querySelector("[popover]");
  host.querySelectorAll("[data-roster]").forEach((link) => link.addEventListener("click", (event) => {
    if (event.button || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
    event.preventDefault();
    onOpen(link.dataset.roster);
  }));
  host.querySelectorAll("[data-user-sort]").forEach((button) => button.addEventListener("click", () => onSort(button.dataset.userSort)));
  let trigger;
  popup.addEventListener("toggle", () => trigger?.setAttribute("aria-expanded", String(popup.matches(":popover-open"))));
  host.querySelectorAll("[data-filter-field]").forEach((button) => button.addEventListener("click", () => {
    const field = button.dataset.filterField;
    const label = Object.values(userColumns).find(([, key]) => key === field)[0];
    const isNumber = field === "rosterId";
    const selected = filters[field] || [];
    const selectedOptions = options?.[field]?.length ? options[field] : all.map((row) => fieldValue(row, field));
    const optionsForField = field === "activityLevel" ? activityFilterValues(selectedOptions) : selectedOptions;
    const values = [...new Set([...optionsForField, ...selected])].sort((a, b) => String(a).localeCompare(String(b), "ja", { numeric: true }));
    popup.setAttribute("aria-label",label + "の絞り込み");
    const choices = isNumber
      ? `<label class="gridFilterNumber">利用者番号<input type="text" autocomplete="off" value="${escapeHtml(query)}" placeholder="5桁の番号"><small data-roster-hint aria-live="polite"></small></label>`
      : `<div class="gridFilterChoices">${values.map((v) => `<label><input type="checkbox" value="${escapeHtml(v)}" ${selected.includes(v) ? "checked":""}>${escapeHtml(fieldLabel(field, v))}</label>`).join("") || "<p>選択肢はありません。</p>"}</div>`;
    popup.innerHTML = `<form><strong>${label}の絞り込み</strong>${choices}<div class="gridFilterActions"><button type="button" class="ghostButton" data-reset>解除</button><button class="primaryButton" type="submit">適用</button></div></form>`;
    if (popup.matches(":popover-open")) popup.hidePopover();
    trigger?.setAttribute("aria-expanded", "false");
    trigger = button;
    popup.showPopover();
    positionFilter(popup, button);
    button.setAttribute("aria-expanded", "true");
    const submit = (values) => {
      popup.hidePopover();
      const next = { ...filters };
      if (values.length) next[field] = values; else delete next[field];
      onFilters(parseFilters(next));
      host.querySelector(`[data-filter-field="${field}"]`)?.focus({ preventScroll: true });
    };
    const form = popup.querySelector("form");
    if (isNumber) {
      const input = form.querySelector("input");
      const applyNumber = (value) => {
        popup.hidePopover();
        search.value = value;
        search.dispatchEvent(new Event("input"));
        search.focus({ preventScroll: true });
      };
      form.querySelector("[data-reset]").onclick = () => applyNumber("");
      input.oninput = () => validRosterInput(input);
      form.onsubmit = (event) => {
        event.preventDefault();
        if (validRosterInput(input)) applyNumber(input.value.trim().toLowerCase());
      };
      input.focus({ preventScroll: true });
      input.select();
      return;
    }
    form.querySelector("[data-reset]").onclick = () => submit([]);
    const checks = Array.from(form.querySelectorAll("input"));
    const limitNotice = document.createElement("small");
    limitNotice.setAttribute("aria-live", "polite");
    form.querySelector(".gridFilterActions").before(limitNotice);
    const updateLimit = () => {
      const count = checks.filter((item) => item.checked).length;
      const limited = count >= MAX_FILTER_VALUES && checks.length > MAX_FILTER_VALUES;
      checks.forEach((item) => { item.disabled = !item.checked && limited; });
      limitNotice.hidden = !limited;
      limitNotice.textContent = limited ? `一度に選択できるのは${MAX_FILTER_VALUES}件までです。` : "";
    };
    form.onchange = updateLimit;
    updateLimit();
    form.onsubmit = (event) => { event.preventDefault(); submit(checks.filter((x) => x.checked).map((x) => x.value)); };
    (checks[0] || form.querySelector("button"))?.focus({ preventScroll: true });
  }));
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
