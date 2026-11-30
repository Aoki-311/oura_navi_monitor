import { displayCount } from "../viewModels/formatters.js";
import { escapeHtml, moduleMessage } from "./dom.js";

const missingProductLabels = {
  noCandidate: "製品候補なし",
  unresolved: "候補はあるが製品を特定できず",
  noPrimary: "製品は特定済み・主製品の指定なし",
  unmeasured: "製品情報を計測できず",
};

export function productCoverage(data) {
  if (!data) return "";
  const metric = (field, label) => `<div><dt>${label}</dt><dd><strong data-product-metric="${field}">${displayCount(data[field])}</strong><span>件</span></dd></div>`;
  const reasonRows = Object.entries(missingProductLabels).map(([key, label]) =>
    `<div><dt>${label}</dt><dd>${displayCount(data.missingProductReasons[key])}件</dd></div>`).join("");
  return `<dl class="productCoverage">
      ${metric("answerAttempts", "回答試行")}${metric("firstQuestions", "初回質問")}${metric("primaryProductQuestions", "主製品を特定した初回質問")}
    </dl><details class="productExplanation"><summary>集計の内訳</summary>
      <p>回答試行のうち、同じ質問への追加試行は${displayCount(data.linkedExtraAttempts)}件、質問との対応が確認できない試行は${displayCount(data.unlinkedAttempts)}件です。</p>
      <dl class="productReasons">${reasonRows}</dl>
      <p>主製品を特定した初回質問のうち、質問種類の判定済みは${displayCount(data.typedProductQuestions)}件、未判定は${displayCount(data.untypedProductQuestions)}件です。</p>
    </details>`;
}

export function productRanking(rows) {
  const max = Math.max(1, ...rows.map(row => row.count));
  return `<ol id="productChart" class="productRanking" aria-label="主製品別の初回質問数">${rows.map(({label, count}) =>
    `<li data-product="${escapeHtml(label)}" data-count="${count}"><span class="productName">${escapeHtml(label)}</span>
       <strong>${displayCount(count)}<small>件</small></strong>
       <span class="productBar" aria-hidden="true"><i style="width:${count / max * 100}%"></i></span></li>`).join("")}</ol>`;
}

export function productMatrix(rows, ranking) {
  const visible = new Set(ranking.map(row => row.label));
  const cells = new Map();
  const tasks = new Map();
  let max = 1;
  for (const { product, task, taskLabel, count } of rows) {
    if (!visible.has(product)) continue;
    if (!cells.has(product)) cells.set(product, new Map());
    const values = cells.get(product);
    if (values.has(task)) return moduleMessage("同じ製品と質問種類の集計が重複しています。", "error");
    values.set(task, count);
    if (!tasks.has(task)) tasks.set(task, { key: task, label: taskLabel, count: 0 });
    tasks.get(task).count += count;
    max = Math.max(max, count);
  }
  if (!tasks.size) return moduleMessage("この期間に質問種類の内訳が記録された製品はありません。", "empty");
  const columns = [...tasks.values()].sort((a, b) =>
    Number(a.key === "type_not_recorded") - Number(b.key === "type_not_recorded") ||
    b.count - a.count || a.label.localeCompare(b.label, "ja") || a.key.localeCompare(b.key));
  const header = columns.map(column => `<th scope="col">${escapeHtml(column.label)}</th>`).join("");
  const body = ranking.map(({ label, count }) => {
    const values = cells.get(label);
    const data = !values ? `<td class="productMissingTypes" colspan="${columns.length}">種類の内訳なし</td>` : columns.map(({ key, label: taskLabel }) => {
      const n = values.get(key) ?? 0;
      return `<td data-task="${escapeHtml(key)}" data-count="${n}" style="--heat:${n ? 0.10 + 0.38 * n / max : 0}">
        <span class="productMobileLabel" aria-hidden="true">${escapeHtml(taskLabel)}</span>${displayCount(n)}</td>`;
    }).join("");
    return `<tr data-product="${escapeHtml(label)}" data-count="${count}"><th scope="row">${escapeHtml(label)}</th><td class="productQuestionTotal"><span class="productMobileLabel" aria-hidden="true">初回質問</span>${displayCount(count)}<span class="productMobileUnit" aria-hidden="true">件</span></td>${data}</tr>`;
  }).join("");
  return `<table id="productMatrix" class="productMatrix"><caption class="srOnly">製品別の初回質問数と質問種類別の件数</caption>
    <thead><tr><th scope="col">製品</th><th scope="col" class="productQuestionTotal">初回質問</th>${header}</tr></thead><tbody>${body}</tbody></table>`;
}
