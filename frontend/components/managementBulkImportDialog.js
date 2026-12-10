import { applyBulkImportUsers, isCancellation, previewBulkImportUsers } from "../api/client.js";
import { displayDepartment } from "../contracts/analysisScopes.js";
import { escapeHtml as h } from "./dom.js";

const PREVIEW_PAGE_SIZE = 10;
const APPLY_BATCH_SIZE = 50;

const ACTION_BADGE = {
  create: { cls: "is-create", label: "新規追加" },
  update: { cls: "is-update", label: "情報更新" },
  skip: { cls: "is-skip", label: "スキップ" },
  error: { cls: "is-error", label: "エラー" },
};

export function showBulkImportDialog(root, { signal, iapEnabled = false, onImported } = {}) {
  const existing = root.querySelector("#bulkImportDialog");
  existing?.close();
  const trigger = document.activeElement;
  const dialog = document.createElement("dialog");
  dialog.id = "bulkImportDialog";
  dialog.className = "bulkImportDialog";
  dialog.setAttribute("role", "dialog");
  dialog.setAttribute("aria-labelledby", "bulkImportTitle");
  dialog.innerHTML = `<header class="panelHead">
      <div><h3 id="bulkImportTitle">ユーザー一括インポート</h3><p class="bulkImportSubtitle">Excel（.xlsx）または CSV（.csv）で複数名を一括登録できます</p></div>
      <button type="button" id="bulkImportClose" class="iconButton" aria-label="閉じる">×</button>
    </header>
    <div id="bulkImportBody" class="bulkImportBody"></div>
    <div id="bulkImportFooter" class="bulkImportFooter"></div>`;
  root.append(dialog);

  const bodyEl = dialog.querySelector("#bulkImportBody");
  const footerEl = dialog.querySelector("#bulkImportFooter");
  const closeBtn = dialog.querySelector("#bulkImportClose");
  const ctrl = new AbortController();

  const state = {
    file: null,
    updateExisting: false,
    loading: false,
    applying: false,
    applyProgress: { done: 0, total: 0 },
    error: "",
    preview: null,
    filter: "all",
    page: 1,
    result: null,
  };

  function close() {
    if (state.applying) return;
    dialog.close();
  }

  function cleanup() {
    ctrl.abort();
    signal?.removeEventListener("abort", close);
    dialog.remove();
    if (!signal?.aborted) {
      const target = trigger?.isConnected && trigger !== document.body ? trigger : root.querySelector("#openBulkImport");
      target?.focus();
    }
  }

  async function runPreview() {
    if (!state.file || state.applying) return;
    state.loading = true;
    state.error = "";
    state.result = null;
    state.preview = null;
    state.filter = "all";
    state.page = 1;
    render();
    try {
      const data = await previewBulkImportUsers(state.file, {
        updateExisting: state.updateExisting,
        signal: ctrl.signal,
      });
      if (!dialog.open) return;
      state.preview = data;
    } catch (err) {
      if (isCancellation(err) || ctrl.signal.aborted) return;
      state.error = err?.message || "ファイルの検証に失敗しました。";
    } finally {
      if (dialog.open) {
        state.loading = false;
        render();
      }
    }
  }

  async function runApply() {
    if (!state.preview || state.loading || state.applying) return;
    const actionable = (state.preview.rows || []).filter((r) => r.action === "create" || (state.updateExisting && r.action === "update"));
    if (!actionable.length) return;
    state.applying = true;
    state.applyProgress = { done: 0, total: actionable.length };
    state.error = "";
    render();
    const totals = { created: 0, updated: 0, skipped: 0, failed: [], iapQueued: 0 };
    try {
      for (let offset = 0; offset < actionable.length; offset += APPLY_BATCH_SIZE) {
        const chunk = actionable.slice(offset, offset + APPLY_BATCH_SIZE);
        const payload = {
          confirmed: true,
          updateExisting: Boolean(state.updateExisting),
          expectedScopePolicyVersion: state.preview.scopePolicyVersion,
          rows: chunk.map((r) => ({
            rowNumber: r.rowNumber,
            action: r.action,
            name: r.name,
            email: r.email,
            area: r.area,
            workplace: r.workplace,
            role: r.role,
            department: r.department,
            mrExperience: r.mrExperience || "-",
            team: r.team || "",
            hireYear: r.hireYear ?? null,
            expectedUpdatedAt: r.expectedUpdatedAt || "",
          })),
        };
        const part = await applyBulkImportUsers(payload, { signal: ctrl.signal });
        if (!dialog.open) return;
        totals.created += Number(part.created || 0);
        totals.updated += Number(part.updated || 0);
        totals.skipped += Number(part.skipped || 0);
        totals.iapQueued += Number(part.iapQueued || 0);
        if (Array.isArray(part.failed)) totals.failed.push(...part.failed);
        state.applyProgress = { done: Math.min(offset + chunk.length, actionable.length), total: actionable.length };
        if (offset + chunk.length < actionable.length) render();
      }
      state.result = totals;
      if (totals.created + totals.updated > 0) {
        onImported?.(totals);
      }
    } catch (err) {
      if (isCancellation(err) || ctrl.signal.aborted) return;
      if (totals.created + totals.updated > 0) {
        totals.failed.push({ rowNumber: 0, email: "", name: "", error: err?.message || "途中で通信エラーが発生しました。" });
        state.result = totals;
        onImported?.(totals);
      } else {
        state.error = err?.message || "インポートの実行に失敗しました。";
      }
    } finally {
      if (dialog.open) {
        state.applying = false;
        render();
      }
    }
  }

  function renderResult() {
    const r = state.result;
    const failed = Array.isArray(r.failed) ? r.failed : [];
    const totalApplied = (r.created || 0) + (r.updated || 0);
    bodyEl.innerHTML = `<div class="bulkImportResult" data-bulk-import-result>
      <div class="bulkImportSummaryRow">
        <span class="bulkImportPill is-create">新規追加 ${r.created || 0}名</span>
        ${r.updated ? `<span class="bulkImportPill is-update">情報更新 ${r.updated}名</span>` : ""}
        ${r.skipped ? `<span class="bulkImportPill is-skip">スキップ ${r.skipped}名</span>` : ""}
        ${failed.length ? `<span class="bulkImportPill is-error">失敗 ${failed.length}件</span>` : ""}
      </div>
      <p class="bulkImportNote">${totalApplied > 0 ? "ユーザー名簿への反映が完了しました。" : "新規に追加・更新されたユーザーはありません。"}</p>
      ${iapEnabled && r.iapQueued > 0 ? `<p class="bulkImportIapNote">IAP の利用権限付与（${r.iapQueued}件）をバックグラウンドで受付しました。進行状況は「IAP 連携履歴」で確認できます。</p>` : ""}
      ${failed.length ? `<div class="bulkImportFailedBox"><strong>反映できなかった行</strong><ul>${failed.map((item) => `<li>${item.rowNumber ? `${item.rowNumber}行目：` : ""}${h(item.email || item.name || "不明")} — ${h(item.error)}</li>`).join("")}</ul></div>` : ""}
    </div>`;
    footerEl.innerHTML = `<button type="button" class="primaryButton" id="bulkImportFinish">閉じる</button>`;
    footerEl.querySelector("#bulkImportFinish").onclick = close;
  }

  function renderPreviewSection() {
    if (state.loading) {
      return `<div class="bulkImportLoading" role="status"><i class="loadingSpinner" aria-hidden="true"></i><span>ファイルを検証しています…</span></div>`;
    }
    if (state.error) {
      return `<p class="formError" role="alert">${h(state.error)}</p>`;
    }
    if (!state.preview) {
      return `<p class="bulkImportHint">テンプレートをダウンロードして名簿を入力し、ファイルを選択すると登録前の確認プレビューが表示されます。</p>`;
    }
    const counts = state.preview.counts || {};
    const allRows = state.preview.rows || [];
    const filtered = state.filter === "all" ? allRows : allRows.filter((r) => r.action === state.filter);
    const totalPages = Math.max(1, Math.ceil(filtered.length / PREVIEW_PAGE_SIZE));
    state.page = Math.min(Math.max(1, state.page), totalPages);
    const start = (state.page - 1) * PREVIEW_PAGE_SIZE;
    const pageRows = filtered.slice(start, start + PREVIEW_PAGE_SIZE);
    const end = Math.min(start + PREVIEW_PAGE_SIZE, filtered.length);

    const tabs = [
      ["all", "すべて", counts.total || allRows.length],
      ["create", "新規追加", counts.create || 0],
      ...(counts.update ? [["update", "情報更新", counts.update]] : []),
      ...(counts.skip ? [["skip", "スキップ", counts.skip]] : []),
      ...(counts.error ? [["error", "エラー", counts.error]] : []),
    ];

    const formatChangeValue = (c, value) => {
      if (!value) return "未設定";
      return c.field === "department" ? (displayDepartment(value) || value) : value;
    };
    const detailCell = (row) => {
      if (row.action === "error") return `<span class="bulkImportErrText">${h(row.error)}</span>`;
      if (row.action === "update" && Array.isArray(row.changes) && row.changes.length) {
        return `<div class="bulkImportDiffList">${row.changes.map((c) => `<span>${h(c.label)}：${h(formatChangeValue(c, c.before))} → <b>${h(formatChangeValue(c, c.after))}</b></span>`).join("")}</div>`;
      }
      return `<span class="muted">${h(row.reason || "")}</span>`;
    };

    const rowsHtml = pageRows.length
      ? `<div class="bulkImportTableWrap"><table class="bulkImportTable">
          <thead><tr><th>行</th><th>区分</th><th>社員名 / メール</th><th>エリア・勤務地</th><th>役割・部門</th><th>内容</th></tr></thead>
          <tbody>${pageRows.map((row) => {
            const badge = ACTION_BADGE[row.action] || ACTION_BADGE.error;
            return `<tr data-bulk-row="${row.rowNumber}" data-bulk-action="${h(row.action)}">
              <td class="bulkImportRowNum">${row.rowNumber}</td>
              <td><span class="bulkImportPill ${badge.cls}">${badge.label}</span></td>
              <td><strong>${h(row.name || "—")}</strong><small>${h(row.email || "—")}</small></td>
              <td>${h(row.area || "—")}<small>${h(row.workplace || "—")}</small></td>
              <td>${h(row.role || "—")}<small>${h(displayDepartment(row.department) || row.department || "—")}</small></td>
              <td>${detailCell(row)}</td>
            </tr>`;
          }).join("")}</tbody>
        </table></div>`
      : `<p class="bulkImportHint">該当する行はありません。</p>`;

    const pagerHtml = filtered.length
      ? `<div class="iapHistoryPager" data-bulk-import-pager>
          <span>全 ${filtered.length} 件中 ${start + 1}〜${end} 件を表示（1ページ ${PREVIEW_PAGE_SIZE} 件）</span>
          ${totalPages > 1 ? `<div class="iapHistoryPagerBtns">
            <button type="button" class="ghostButton" data-bulk-page="${state.page - 1}" ${state.page <= 1 ? "disabled" : ""}>‹ 前へ</button>
            <span class="iapPageNum">${state.page} / ${totalPages}</span>
            <button type="button" class="ghostButton" data-bulk-page="${state.page + 1}" ${state.page >= totalPages ? "disabled" : ""}>次へ ›</button>
          </div>` : ""}
        </div>`
      : "";

    return `<div class="bulkImportPreview" data-bulk-import-preview>
      <div class="bulkImportSummaryRow">
        <span class="bulkImportStat">全 ${counts.total || allRows.length}件</span>
        <span class="bulkImportPill is-create">新規追加 ${counts.create || 0}名</span>
        ${counts.update ? `<span class="bulkImportPill is-update">情報更新 ${counts.update}名</span>` : ""}
        ${counts.skip ? `<span class="bulkImportPill is-skip">スキップ ${counts.skip}名</span>` : ""}
        ${counts.error ? `<span class="bulkImportPill is-error">エラー ${counts.error}件</span>` : ""}
      </div>
      ${counts.error ? `<p class="bulkImportWarn">エラー行（${counts.error}件）はスキップされ、有効な行のみインポートされます。</p>` : ""}
      <div class="iapHistoryTabs" role="group" aria-label="区分で絞り込み">${tabs.map(([k, label, cnt]) =>
        `<button type="button" class="iapHistoryTab" data-bulk-filter="${k}" aria-pressed="${state.filter === k}">${label}<span>${cnt}</span></button>`).join("")}</div>
      ${rowsHtml}
      ${pagerHtml}
    </div>`;
  }

  function render() {
    closeBtn.disabled = state.applying;
    if (state.result) {
      renderResult();
      return;
    }
    const counts = state.preview?.counts || {};
    const actionableCount = (counts.create || 0) + (state.updateExisting ? (counts.update || 0) : 0);

    bodyEl.innerHTML = `<div class="bulkImportSetup">
        <div class="bulkImportStepRow">
          <a class="ghostButton bulkImportTemplateLink" href="/api/admin/users/import-template" download="oura_navi_users_template.xlsx" data-bulk-template-download>Excelテンプレートをダウンロード（.xlsx）</a>
          <label class="primaryButton bulkImportPicker">
            <span>${state.file ? "ファイルを変更" : "Excel / CSV を選択"}</span>
            <input id="bulkImportFile" type="file" accept=".xlsx,.csv" hidden ${state.loading || state.applying ? "disabled" : ""}>
          </label>
          ${state.file ? `<span class="bulkImportFilename" title="${h(state.file.name)}">${h(state.file.name)}</span>` : ""}
        </div>
        <label class="bulkImportToggle">
          <input id="bulkImportUpdateExisting" type="checkbox" ${state.updateExisting ? "checked" : ""} ${state.loading || state.applying ? "disabled" : ""}>
          <span>既存ユーザーの氏名・所属・エリア・役割も上書き更新する（オフの場合は既存メールを自動スキップ）</span>
        </label>
      </div>
      ${state.applying ? `<div class="bulkImportLoading" role="status"><i class="loadingSpinner" aria-hidden="true"></i><span>${state.applyProgress.total > APPLY_BATCH_SIZE ? `インポートと権限設定を実行しています…（${state.applyProgress.done} / ${state.applyProgress.total}名完了）` : `${actionableCount}名のインポートと権限設定を実行しています…`}</span></div>` : renderPreviewSection()}`;

    footerEl.innerHTML = `<button type="button" class="ghostButton" id="bulkImportCancel" ${state.applying ? "disabled" : ""}>キャンセル</button>
      <button type="button" class="primaryButton" id="bulkImportApply" ${state.loading || state.applying || !actionableCount ? "disabled" : ""}>${state.applying ? "インポート実行中…" : actionableCount ? `${actionableCount}名をインポート実行` : "インポート実行"}</button>`;

    const fileInput = bodyEl.querySelector("#bulkImportFile");
    if (fileInput) {
      fileInput.onchange = () => {
        if (!fileInput.files?.length) return;
        state.file = fileInput.files[0];
        void runPreview();
      };
    }
    const updateToggle = bodyEl.querySelector("#bulkImportUpdateExisting");
    if (updateToggle) {
      updateToggle.onchange = () => {
        state.updateExisting = updateToggle.checked;
        if (state.file) void runPreview();
        else render();
      };
    }
    bodyEl.querySelectorAll("[data-bulk-filter]").forEach((btn) => {
      btn.onclick = () => { state.filter = btn.dataset.bulkFilter; state.page = 1; render(); };
    });
    bodyEl.querySelectorAll("[data-bulk-page]").forEach((btn) => {
      btn.onclick = () => { state.page = Number(btn.dataset.bulkPage); render(); };
    });
    footerEl.querySelector("#bulkImportCancel").onclick = close;
    footerEl.querySelector("#bulkImportApply").onclick = () => void runApply();
  }

  dialog.addEventListener("close", cleanup, { once: true });
  dialog.addEventListener("cancel", (event) => {
    if (state.applying) event.preventDefault();
  });
  signal?.addEventListener("abort", close, { once: true });
  closeBtn.onclick = close;

  dialog.showModal();
  render();
}
