import { getIapOperation, getIapOperations, retryIapOperation, isCancellation } from "../api/client.js";
import { escapeHtml } from "./dom.js";

const stateLabels = {
  pending: "受付済み", running: "反映中", done: "反映を確認しました",
  failed: "対応が必要です", superseded: "後続の操作に引き継ぎました",
};
const outcomeLabels = {
  granted: "このメールを lcs-rag-app の IAP 利用者一覧に登録しました。",
  already_granted: "このメールには既に利用権限があります。追加の操作は不要です。",
  already_conditional: "条件付きの個別権限が既にあります。設定されている条件が適用されます。",
  already_listed: "このメールは既に IAP の利用者一覧に登録されています。設定は変更していません。",
  revoked: "このメールの個別の利用権限を解除しました。",
  already_absent: "このメールの個別の利用権限は既に解除されています。",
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

function actionMarkup(action) {
  const message = outcomeLabels[action.outcome] || stateLabels[action.state];
  return `<li><span class="iapAccessEmail">${escapeHtml(action.email)}</span>
    <span>${escapeHtml(action.grant ? "利用権限の付与" : "個別権限の解除")} · ${escapeHtml(message)}</span>
    ${action.state === "failed" && action.message ? `<span>${escapeHtml(action.message)}</span>` : ""}</li>`;
}

// The dialog owns its requests. Closing it or switching pages stops polling,
// while the already accepted operation continues in the background.
export function showIapDialog(root, { signal, operation, rosterMessage = "", noticeOnly = false }) {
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
    <p id="iapRosterResult" hidden></p><section id="iapSyncStatus" role="status" aria-live="polite" aria-atomic="true"></section>
    <div class="iapDialogActions"><button id="iapSyncRefresh" type="button" class="ghostButton" hidden>状況を再確認</button>
    <button id="iapSyncRetry" type="button" class="primaryButton" hidden>連携を再試行</button>
    <button id="iapSyncReturn" type="button" class="ghostButton" hidden>履歴へ戻る</button>
    <button id="iapSyncDone" type="button" class="primaryButton">閉じる</button></div>`;
  root.append(dialog);
  const byId = id => dialog.querySelector("#" + id);
  const status = byId("iapSyncStatus");
  const ctrl = new AbortController();
  const options = {signal:ctrl.signal};
  let currentId = operation?.id || "";
  let timer, busy = false, lastMarkup = "";
  let historyView = !operation;
  let observedState = "", observedSince = 0;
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
    const phaseKey = item.id + ":" + item.state;
    if (phaseKey !== observedState) {
      observedState = phaseKey;
      observedSince = Date.now();
    }
    dialog.dataset.state = item.state;
    byId("iapSyncTitle").textContent = "IAP 利用権限の連携";
    const showReason = (item.state === "failed" || active(item.state)) && item.message &&
      !item.actions.some(action => action.state === "failed" && action.message === item.message);
    const markup = `<p class="iapState"><span class="iapStateMark" aria-hidden="true"></span>${stateLabels[item.state]}</p>
      <ul class="iapResultList">${item.actions.map(actionMarkup).join("")}</ul>
      ${showReason ? `<p>${escapeHtml(item.message)}</p>` : ""}`;
    if (lastMarkup !== markup) {
      status.innerHTML = markup;
      lastMarkup = markup;
    }
    buttons({retry:item.state === "failed" || (active(item.state) && (Boolean(item.message) || Date.now() - observedSince >= 30000)),
      refresh:active(item.state)});
    clearTimeout(timer);
    if (active(item.state) && !document.hidden) timer = setTimeout(read, 2500);
  }
  function showError(error) {
    if (isCancellation(error) || ctrl.signal.aborted) return;
    dialog.dataset.state = "unverified";
    lastMarkup = "";
    status.textContent = error.message || "IAP の状況を取得できません。";
    buttons({refresh:true});
  }
  async function read(retry = false) {
    if (busy || ctrl.signal.aborted) return;
    clearTimeout(timer);
    busy = true;
    byId("iapSyncRefresh").disabled = true;
    byId("iapSyncRetry").disabled = true;
    try {
      if (!currentId) {
        historyView = true;
        const response = await getIapOperations(options);
        if (!dialog.open) return;
        if (!Array.isArray(response?.operations)) throw new Error("IAP 連携履歴を取得できません。");
        const entries = response.operations.map(item => checkedOperation(item));
        dialog.dataset.state = "history";
        byId("iapSyncTitle").textContent = "IAP 連携履歴";
        lastMarkup = "";
        status.innerHTML = entries.length ? `<ul class="iapHistory">${entries.map((item, index) =>
          `<li><button type="button" class="ghostButton" data-history-index="${index}"><strong>${item.actions.map(a => escapeHtml(a.email)).join("、")}</strong><span>${escapeHtml(stateLabels[item.state])}</span></button></li>`).join("")}</ul>` :
          "<p>連携履歴はありません。</p>";
        status.querySelectorAll("[data-history-index]").forEach(button => {
          button.onclick = () => {
            const item = entries[Number(button.dataset.historyIndex)];
            currentId = item.id;
            display(item);
            byId("iapSyncClose").focus();
            void read();
          };
        });
        buttons({refresh:true});
      } else {
        const updated = retry ? await retryIapOperation(currentId, options) : await getIapOperation(currentId, options);
        if (dialog.open) display(updated);
      }
    } catch (error) {
      showError(error);
    } finally {
      busy = false;
      byId("iapSyncRefresh").disabled = false;
      byId("iapSyncRetry").disabled = false;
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
  byId("iapSyncRetry").onclick = () => read(true);
  byId("iapSyncReturn").onclick = () => {
    if (busy) return;
    currentId = "";
    void read();
  };
  dialog.showModal();
  const notice = byId("iapRosterResult");
  notice.hidden = !rosterMessage;
  notice.textContent = rosterMessage;
  if (noticeOnly) {
    byId("iapSyncTitle").textContent = "名簿の登録状況";
    dialog.dataset.state = "recorded";
    buttons();
  } else if (operation) {
    try {display(operation);} catch (error) {showError(error);}
  } else {
    status.textContent = "連携履歴を読み込んでいます。";
    void read();
  }
}
