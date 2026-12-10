import { getIapOperation, getIapOperations, retryIapOperation, isCancellation } from "../api/client.js";
import { escapeHtml } from "./dom.js";

const stateLabels = {
  pending: "処理待ち", running: "確認中", done: "完了",
  failed: "エラー", superseded: "引き継ぎ済み",
};
const detailStateLabels = {
  pending: "処理の開始を待っています", running: "利用権限を確認しています", done: "完了",
  failed: "利用権限を確認できませんでした", superseded: "新しい操作に引き継ぎました",
};
const IAP_PAGE_SIZE = 10;
const jstShort = new Intl.DateTimeFormat("ja-JP", {
  timeZone: "Asia/Tokyo", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
});
function formatIapTime(iso) {
  if (!iso) return "";
  const t = Date.parse(iso);
  return Number.isFinite(t) ? jstShort.format(t) : "";
}
function actionKindBadge(actions) {
  const hasGrant = actions.some(a => a.grant);
  const hasRevoke = actions.some(a => !a.grant);
  if (hasGrant && hasRevoke) return { cls: "change", label: "権限変更" };
  return hasGrant ? { cls: "grant", label: "権限追加" } : { cls: "revoke", label: "権限解除" };
}
const outcomeLabels = {
  granted: "IAP の利用者一覧に追加しました",
  already_granted: "利用権限を確認しました（変更なし）",
  already_conditional: "条件付きの利用権限を確認しました（変更なし）",
  already_listed: "利用者一覧を確認しました（変更なし）",
  revoked: "lcs-rag-app の利用者一覧から削除しました",
  already_absent: "個別の利用権限はありません（変更なし）",
};
const grantOutcomes = new Set(["granted", "already_granted", "already_conditional", "already_listed"]);
const revokeOutcomes = new Set(["revoked", "already_absent"]);
const active = state => state === "pending" || state === "running";

function checkedOperation(operation, expectedId) {
  const { id, state, actions } = operation ?? {};
  if (typeof id !== "string" || !id || (expectedId && id !== expectedId) ||
      !Object.hasOwn(stateLabels, state) || !Array.isArray(actions) || !actions.length ||
      actions.some(action => !action || typeof action.email !== "string" || !action.email ||
        typeof action.grant !== "boolean" || !Object.hasOwn(stateLabels, action.state) ||
        ((state === "done" || action.state === "done") &&
          (action.state !== "done" || !(action.grant ? grantOutcomes : revokeOutcomes).has(action.outcome))))) {
    throw new Error("IAP の処理結果を確認できません。もう一度取得してください。");
  }
  return operation;
}

function actionMessage(action, dispatchUnconfirmed) {
  let message = detailStateLabels[action.state];
  if (action.state === "done") message = outcomeLabels[action.outcome];
  else if (action.state === "pending" && dispatchUnconfirmed) message = "処理が始まったか確認できませんでした";
  else if (!action.grant && action.state === "pending") message = "利用停止の処理を待っています";
  else if (!action.grant && action.state === "running") message = "利用者一覧からの削除を確認しています";
  return message;
}

function displayActions(status, item, { dispatchUnconfirmed, historyView }) {
  let list = status.querySelector(".iapResultList");
  if (!list) {
    list = document.createElement("ul");
    list.className = "iapResultList";
    status.replaceChildren(list);
  }
  item.actions.forEach((action, index) => {
    const key = (action.grant ? "grant:" : "revoke:") + action.email;
    let row = list.children[index];
    if (row?.dataset.actionKey !== key) {
      const previous = row;
      row = document.createElement("li");
      row.dataset.actionKey = key;
      row.innerHTML = '<span class="iapStateMark" aria-hidden="true"></span><span class="iapAccessEmail"></span><span class="iapState"></span>';
      const prefix = item.actions.length > 1 ? (action.grant ? "追加 · " : "解除 · ") : "";
      row.querySelector(".iapAccessEmail").textContent = prefix + action.email;
      if (previous) previous.replaceWith(row);
      else list.append(row);
    }
    const previousState = row.dataset.actionState;
    if (previousState !== action.state) {
      row.dataset.actionState = action.state;
      delete row.dataset.motion;
      const changed = action.outcome === "granted" || action.outcome === "revoked";
      if (action.state === "done" && changed && (previousState || !historyView)
          && !window.matchMedia("(prefers-reduced-motion: reduce)").matches) row.dataset.motion = "confirmed";
    }
    row.toggleAttribute("data-start-unconfirmed", action.state === "pending" && dispatchUnconfirmed);
    const text = row.querySelector(".iapState");
    const message = actionMessage(action, dispatchUnconfirmed);
    if (text.textContent !== message) text.textContent = message;
  });
  while (list.children.length > item.actions.length) list.lastElementChild.remove();
}

// The dialog owns its requests. Closing it or switching pages stops polling,
// while the already accepted operation continues in the background.
export function showIapDialog(root, { signal, operation, rosterMessage = "", noticeOnly = false, accessUnverified = false }) {
  const existing = root.querySelector("#iapSyncDialog");
  existing?.close();
  const trigger = document.activeElement;
  const dialog = document.createElement("dialog");
  dialog.id = "iapSyncDialog";
  dialog.className = "iapFeedbackDialog";
  dialog.setAttribute("role", "dialog");
  dialog.setAttribute("aria-labelledby", "iapSyncTitle");
  dialog.innerHTML = `<header class="panelHead"><h3 id="iapSyncTitle">IAP 連携履歴</h3>
    <button type="button" id="iapSyncClose" class="iconButton" aria-label="閉じる" autofocus>×</button></header>
    <section id="iapSyncStatus" role="status" aria-live="polite" aria-atomic="true"></section>
    <p id="iapWaitHint" class="iapDetail" hidden>この画面を閉じても処理は続きます。結果は「IAP 連携履歴」で確認できます。</p>
    <p id="iapPollNotice" role="status" class="iapDetail" hidden>通信状況を確認しています。結果は自動で再取得します。</p>
    <details id="iapErrorDetails" class="iapDetail" hidden><summary>エラーの詳細</summary><ul></ul></details>
    <details id="iapStallRecovery" class="iapDetail" hidden><summary>処理が進まない場合</summary>
    <p>しばらく更新されていません。登録済みの手続きを再開できます。</p>
    <button type="button" id="iapResume" class="ghostButton">処理を再開</button></details>
    <div class="iapDialogActions"><button id="iapSyncRefresh" type="button" class="ghostButton" hidden>結果を再取得</button>
    <button id="iapSyncRetry" type="button" class="primaryButton" hidden>もう一度試す</button>
    <button id="iapSyncReturn" type="button" class="ghostButton" hidden>履歴へ戻る</button>
    <button id="iapSyncDone" type="button" class="primaryButton">閉じる</button></div>`;
  root.append(dialog);
  const byId = id => dialog.querySelector("#" + id);
  const status = byId("iapSyncStatus");
  function finishConfirmation(event) {
    if (event.animationName !== "iapConfirmRing") return;
    const row = event.target.closest("[data-motion]");
    if (row) delete row.dataset.motion;
  }
  status.addEventListener("animationend", finishConfirmation);
  status.addEventListener("animationcancel", finishConfirmation);
  const ctrl = new AbortController();
  const options = {signal:ctrl.signal};
  let currentId = operation?.id || "";
  let timer, busy = false;
  let retryAfterRead = false;
  let historyView = !operation;
  let historyEntries = [];
  let historyQuery = "";
  let historyFilter = "all";
  let historyPage = 1;
  let receiptId, actionKeys;
  function close() {
    dialog.close();
  }
  function cleanup() {
    ctrl.abort();
    clearTimeout(timer);
    signal?.removeEventListener("abort", close);
    document.removeEventListener("visibilitychange", visibility);
    dialog.remove();
    if (!signal?.aborted) {
      const target = trigger?.isConnected && trigger !== document.body ? trigger : root.querySelector("#openIapActivity");
      target?.focus();
    }
  }
  function buttons({refresh = false, retry = false} = {}) {
    byId("iapSyncRefresh").hidden = !refresh;
    byId("iapSyncRetry").hidden = !retry;
    byId("iapSyncReturn").hidden = !historyView || !currentId;
  }
  function display(value) {
    const item = checkedOperation(value, currentId);
    const keys = JSON.stringify(item.actions.map(a => [a.email, a.grant]));
    if (receiptId === item.id && keys !== actionKeys) throw new Error("この操作の対象を確認できません。連携履歴でご確認ください。");
    receiptId = item.id;
    actionKeys = keys;
    const waiting = active(item.state);
    const dispatchUnconfirmed = item.state === "pending" && item.retryReason === "dispatch_unconfirmed";
    dialog.dataset.state = item.state;
    byId("iapPollNotice").hidden = true;
    byId("iapWaitHint").hidden = !waiting || dispatchUnconfirmed;
    const recovery = byId("iapStallRecovery");
    recovery.hidden = !(historyView && waiting && item.retryReason === "no_recent_progress");
    if (recovery.hidden) recovery.open = false;
    displayActions(status, item, { dispatchUnconfirmed, historyView });
    const errors = item.actions.filter(action => action.state === "failed" && action.message)
      .map(action => [item.actions.length > 1 ? action.email : "", action.message]);
    if (item.state === "failed" && item.message && !errors.some(([, text]) => text === item.message)) {
      errors.push(["", item.message]);
    }
    const details = byId("iapErrorDetails");
    const list = details.querySelector("ul");
    const messages = errors.map(([email, text]) => `<li>${email ? escapeHtml(email) + "：" : ""}${escapeHtml(text)}</li>`).join("");
    if (list.innerHTML !== messages) list.innerHTML = messages;
    details.hidden = !messages;
    if (details.hidden) details.open = false;
    buttons({retry:item.state === "failed" || dispatchUnconfirmed});
    clearTimeout(timer);
    if (active(item.state) && !document.hidden) timer = setTimeout(read, 2500);
  }
  function clearExtras() {
    for (const id of ["iapWaitHint", "iapErrorDetails", "iapStallRecovery", "iapPollNotice"]) byId(id).hidden = true;
    byId("iapErrorDetails").open = byId("iapStallRecovery").open = false;
  }
  function showError(error) {
    if (isCancellation(error) || ctrl.signal.aborted) return;
    clearExtras();
    dialog.dataset.state = "unverified";
    status.textContent = error.message || "IAP の状況を取得できません。";
    buttons({refresh:true});
  }
  function renderHistoryList() {
    if (!historyEntries.length) {
      status.innerHTML = "<p>Monitor で受け付けた操作はまだありません。</p>";
      return;
    }
    const q = historyQuery.trim().toLowerCase();
    const matchesFilter = (item) => {
      if (historyFilter === "active") return active(item.state);
      if (historyFilter === "done") return item.state === "done";
      if (historyFilter === "failed") return item.state === "failed";
      return true;
    };
    const filtered = historyEntries.filter((item) =>
      matchesFilter(item) && (!q || item.actions.some((a) => a.email.toLowerCase().includes(q)))
    );
    const totalPages = Math.max(1, Math.ceil(filtered.length / IAP_PAGE_SIZE));
    historyPage = Math.min(Math.max(1, historyPage), totalPages);
    const start = (historyPage - 1) * IAP_PAGE_SIZE;
    const slice = filtered.slice(start, start + IAP_PAGE_SIZE);
    const activeCount = historyEntries.filter((i) => active(i.state)).length;
    const doneCount = historyEntries.filter((i) => i.state === "done").length;
    const failedCount = historyEntries.filter((i) => i.state === "failed").length;
    const tabs = [
      ["all", "すべて", historyEntries.length],
      ...(activeCount ? [["active", "進行中", activeCount]] : []),
      ["done", "完了", doneCount],
      ...(failedCount ? [["failed", "エラー", failedCount]] : []),
    ];
    const rowsHtml = slice.length
      ? `<ul class="iapHistory">${slice.map((item) => {
          const origIdx = historyEntries.indexOf(item);
          const kind = actionKindBadge(item.actions);
          const emails = item.actions.map((a) => escapeHtml(a.email)).join("、");
          const ts = formatIapTime(item.updatedAt);
          return `<li><button type="button" class="iapHistoryRow" data-history-index="${origIdx}">
            <span class="iapHistoryKind" data-kind="${kind.cls}">${kind.label}</span>
            <strong class="iapHistoryEmail" title="${emails}">${emails}</strong>
            <span class="iapHistoryBadge" data-state="${item.state}">${escapeHtml(stateLabels[item.state])}</span>
            ${ts ? `<time class="iapHistoryTime">${escapeHtml(ts)}</time>` : ""}
          </button></li>`;
        }).join("")}</ul>`
      : '<p class="iapEmptyFilter">条件に一致する履歴はありません。</p>';
    const pagerHtml = totalPages > 1
      ? `<div class="iapHistoryPager">
          <span>全 ${filtered.length} 件中 ${start + 1}〜${Math.min(start + IAP_PAGE_SIZE, filtered.length)} 件</span>
          <div class="iapHistoryPagerBtns">
            <button type="button" class="ghostButton" data-iap-page="${historyPage - 1}" ${historyPage <= 1 ? "disabled" : ""}>‹ 前へ</button>
            <span class="iapPageNum">${historyPage} / ${totalPages}</span>
            <button type="button" class="ghostButton" data-iap-page="${historyPage + 1}" ${historyPage >= totalPages ? "disabled" : ""}>次へ ›</button>
          </div></div>`
      : filtered.length ? `<div class="iapHistoryPager"><span>全 ${filtered.length} 件</span></div>` : "";
    const hadFocus = document.activeElement?.id === "iapHistorySearch";
    const selStart = hadFocus ? document.activeElement.selectionStart : null;
    const selEnd = hadFocus ? document.activeElement.selectionEnd : null;
    status.innerHTML = `<div class="iapHistoryToolbar">
        <input id="iapHistorySearch" type="search" class="iapHistorySearch" value="${escapeHtml(historyQuery)}" placeholder="メールで絞り込み…" autocomplete="off">
        <div class="iapHistoryTabs" role="group" aria-label="状態で絞り込み">${tabs.map(([k, label, cnt]) =>
          `<button type="button" class="iapHistoryTab" data-iap-filter="${k}" aria-pressed="${historyFilter === k}">${label}<span>${cnt}</span></button>`).join("")}</div>
      </div>${rowsHtml}${pagerHtml}`;
    const searchEl = status.querySelector("#iapHistorySearch");
    if (searchEl) {
      let composing = false;
      searchEl.addEventListener("compositionstart", () => { composing = true; });
      searchEl.addEventListener("compositionend", () => { composing = false; historyQuery = searchEl.value; historyPage = 1; renderHistoryList(); });
      searchEl.addEventListener("input", () => { if (composing) return; historyQuery = searchEl.value; historyPage = 1; renderHistoryList(); });
      if (hadFocus) { searchEl.focus(); if (selStart != null) searchEl.setSelectionRange(selStart, selEnd); }
    }
    status.querySelectorAll("[data-iap-filter]").forEach((btn) => {
      btn.onclick = () => { historyFilter = btn.dataset.iapFilter; historyPage = 1; renderHistoryList(); };
    });
    status.querySelectorAll("[data-iap-page]").forEach((btn) => {
      btn.onclick = () => { historyPage = Number(btn.dataset.iapPage); renderHistoryList(); };
    });
    status.querySelectorAll("[data-history-index]").forEach((button) => {
      button.onclick = () => {
        const item = historyEntries[Number(button.dataset.historyIndex)];
        currentId = item.id;
        byId("iapSyncTitle").textContent = "利用権限の処理状況";
        display(item);
        byId("iapSyncClose").focus();
        void read();
      };
    });
  }
  async function read(retry = false) {
    if (ctrl.signal.aborted) return;
    if (busy) {
      if (retry && !byId("iapSyncRetry").disabled) retryAfterRead = true;
      return;
    }
    clearTimeout(timer);
    busy = true;
    if (retry) {
      byId("iapSyncRetry").disabled = true;
      byId("iapResume").disabled = true;
    }
    try {
      if (!currentId) {
        historyView = true;
        const response = await getIapOperations(options);
        if (!dialog.open) return;
        if (!Array.isArray(response?.operations)) throw new Error("IAP 連携履歴を取得できません。");
        historyEntries = response.operations.map(item => checkedOperation(item));
        clearExtras();
        dialog.dataset.state = "history";
        byId("iapSyncTitle").textContent = "IAP 連携履歴";
        renderHistoryList();
        buttons({refresh:true});
      } else {
        const updated = retry ? await retryIapOperation(currentId, options) : await getIapOperation(currentId, options);
        if (dialog.open) display(updated);
      }
    } catch (error) {
      retryAfterRead = false;
      const transientReadError = error instanceof TypeError || (error?.name === "ApiError" &&
        (!error.status || error.status === 408 || error.status === 429 || error.status >= 500));
      if (currentId && !retry && active(dialog.dataset.state) && transientReadError && !ctrl.signal.aborted) {
        byId("iapPollNotice").hidden = false;
        if (!document.hidden) timer = setTimeout(read, 5000);
      } else {
        showError(error);
      }
    } finally {
      busy = false;
      if (retry) {
        byId("iapSyncRetry").disabled = false;
        byId("iapResume").disabled = false;
      }
      if (retryAfterRead) {
        retryAfterRead = false;
        // A click may coincide with a read-only poll. Recheck the fresh receipt
        // before acting; a completed operation must never be submitted again.
        if (dialog.open && (!byId("iapSyncRetry").hidden || !byId("iapStallRecovery").hidden)) void read(true);
      }
    }
  }
  function visibility() {
    clearTimeout(timer);
    if (!document.hidden && active(dialog.dataset.state)) void read();
  }
  dialog.addEventListener("close", cleanup, {once:true});
  signal?.addEventListener("abort", close, {once:true});
  document.addEventListener("visibilitychange", visibility);
  byId("iapSyncClose").onclick = close;
  byId("iapSyncDone").onclick = close;
  byId("iapSyncRefresh").onclick = () => read();
  byId("iapSyncRetry").onclick = byId("iapResume").onclick = () => read(true);
  byId("iapSyncReturn").onclick = () => {
    if (busy) return;
    currentId = "";
    void read();
  };
  if (rosterMessage) byId("iapSyncTitle").textContent = rosterMessage;
  else if (operation) byId("iapSyncTitle").textContent = "利用権限の処理状況";
  dialog.showModal();
  if (noticeOnly) {
    dialog.dataset.state = accessUnverified ? "unverified" : "recorded";
    if (accessUnverified) status.textContent = "利用権限が反映されたか、まだ確認できません。「IAP 連携履歴」でご確認ください。";
    buttons();
  } else if (operation) {
    try {
      display(operation);
      // The queued receipt may have changed while the roster was being read back.
      if (active(operation.state)) void read();
    } catch (error) {showError(error);}
  } else {
    status.textContent = "連携履歴を読み込んでいます。";
    void read();
  }
}
