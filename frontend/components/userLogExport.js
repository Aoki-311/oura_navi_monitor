import { getUserLogColumns, isCancellation } from "../api/client.js";
import { jstDate } from "./dateRangeControl.js";

export function bindUserLogDialog(dialog, onExport) {
  const form = dialog.querySelector("form");
  const start = form.elements.startDate;
  const end = form.elements.endDate;
  const all = form.querySelector("#userLogAllColumns");
  const submit = form.querySelector("#userLogSubmit");
  const fields = form.querySelector("[data-log-columns]");
  const count = form.querySelector("[data-log-count]");
  const message = form.querySelector("[data-log-message]");
  const retention = form.querySelector("[data-log-retention]");
  const retry = form.querySelector("[data-log-retry]");
  let request = null;

  function choices() { return [...fields.querySelectorAll("input:checked")].map((item) => item.value); }

  function update() {
    const columns = choices();
    const total = fields.childElementCount;
    all.checked = total > 0 && columns.length === total;
    all.indeterminate = columns.length > 0 && columns.length < total;
    all.disabled = !total;
    count.textContent = total ? `${columns.length} / ${total} 列` : "";
    retention.hidden = !columns.some((key) => key === "questionText" || key === "answerText");
    const datesValid = start.validity.valid && end.validity.valid && start.value <= end.value;
    submit.disabled = !columns.length || !datesValid;
    if (total) {
      message.textContent = !datesValid ? "今日以前の開始日と終了日を順に指定してください。"
        : !columns.length ? "出力する列を1つ以上選択してください。" : "";
    }
  }

  async function loadColumns() {
    request?.abort();
    const controller = new AbortController();
    request = controller;
    fields.replaceChildren();
    update();
    retry.hidden = true;
    message.textContent = "出力項目を読み込み中…";
    try {
      const { columns } = await getUserLogColumns({ signal: controller.signal });
      if (controller.signal.aborted || !dialog.open) return;
      if (!Array.isArray(columns) || !columns.length || columns.some((item) =>
        !item || typeof item.key !== "string" || !item.key || typeof item.label !== "string" || !item.label
      ) || new Set(columns.map((item) => item.key)).size !== columns.length) {
        throw new Error("出力項目を取得できませんでした。");
      }
      for (const { key, label } of columns) {
        const option = document.createElement("label");
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.name = "columns";
        checkbox.value = key;
        checkbox.checked = true;
        option.append(checkbox, document.createTextNode(label));
        fields.append(option);
      }
      update();
    } catch (error) {
      if (controller.signal.aborted || isCancellation(error)) return;
      message.textContent = error.message || "出力項目を取得できませんでした。";
      retry.hidden = false;
    }
  }

  function close() {
    request?.abort();
    if (dialog.open) dialog.close();
  }
  dialog.addEventListener("close", () => { if (!dialog.open) request?.abort(); });
  for (const button of form.querySelectorAll("[data-log-close]")) button.addEventListener("click", close);
  retry.addEventListener("click", loadColumns);
  all.addEventListener("change", () => {
    for (const input of fields.querySelectorAll("input")) input.checked = all.checked;
    update();
  });
  fields.addEventListener("change", update);
  start.addEventListener("input", update);
  end.addEventListener("input", update);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    update();
    if (submit.disabled) return;
    const selection = { startDate: start.value, endDate: end.value, columns: choices() };
    close();
    onExport(selection);
  });
  return {
    close,
    open(state, snapshot) {
      start.max = end.max = jstDate();
      // The published window ends at an exclusive instant. Whole-period pages
      // have no calendar fields of their own, so show their actual date span.
      start.value = state.start || jstDate(snapshot.windowStart);
      end.value = state.end || jstDate(Date.parse(snapshot.windowEnd) - 1);
      form.querySelector("#userLogScope").textContent = state.page === "user"
        ? "選択中のユーザーが対象です。" : "全体サマリーの絞り込み条件を適用します。";
      dialog.showModal();
      void loadColumns();
    },
  };
}
