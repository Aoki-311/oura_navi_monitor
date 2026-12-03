import { escapeHtml as h } from "../components/dom.js";

const stageLabels = {
  queued: "受付済み", freezing: "旧版と復旧用の原本を確認中", promoting: "新版の原本を保存中",
  submitting: "新版の登録情報を送信中", awaiting_import: "新版を検索に登録中", verifying_new: "新版の検索結果を確認中",
  removing_old_document: "旧版の検索登録を削除中", removing_old_source: "旧版の原本を整理中",
  verifying_absence: "旧版が検索結果から消えたことを確認中", completed: "確認完了"
};
const operationNames = {replace: "差し替え", delete: "削除"};
const states = new Set(["running", "failed", "completed"]);
const itemStates = new Set(["pending", "running", "failed", "completed"]);
const validId = id => typeof id === "string" && /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i.test(id);
const statusError = "受付の内容を確認できません。状況を再読み込みしてください。";
const control = (attr, text, primary = false, disabled = false) =>
  `<button type="button" class="${primary ? "primaryButton" : "ghostButton"}" ${attr} ${disabled ? "disabled" : ""}>${h(text)}</button>`;
const jst = new Intl.DateTimeFormat("ja-JP", {timeZone:"Asia/Tokyo", month:"numeric", day:"numeric", hour:"2-digit", minute:"2-digit"});
function displayTime(value) {
  const time = Date.parse(value);
  return Number.isFinite(time) ? " · " + jst.format(time) : "";
}
const stateLabel = { running: "処理中", completed: "完了", failed: "要確認" };

function validate(lib, receipt, expectedId, plan) {
  const {files, state, operationId, action} = receipt;
  if (!validId(operationId) || operationId !== expectedId || receipt.library !== lib.id || receipt.bu !== lib.bu
      || !Object.hasOwn(operationNames, action) || !states.has(state) || !Array.isArray(files) || !files.length
      || new Set(files.map(f => f.fileId)).size !== files.length) throw new Error(statusError);
  const inside = path => typeof path === "string" && path.startsWith(lib.folder + "/")
    && path.slice(lib.folder.length + 1).split("/").every(p => p && p !== "." && p !== "..");
  if (files.some(f => !validId(f.fileId) || !inside(f.path) || f.newPath && !inside(f.newPath)
      || !Object.hasOwn(stageLabels, f.stage) || !itemStates.has(f.status)
      || (f.status === "completed") !== (f.stage === "completed"))) throw new Error(statusError);
  if (state === "completed" && files.some(f => f.status !== "completed")) throw new Error(statusError);
  if (plan) {
    const actual = new Map(files.map(f => [f.fileId, f]));
    if (plan.action !== action || files.length !== plan.items.length || plan.items.some((item, i) => {
      const row = actual.get(item.fileId);
      return row?.path !== item.old.path || (action === "replace" && row?.newPath !== plan.newPaths[i]);
    }))
      throw new Error(statusError);
  }
}

export class MaterialMutations {
  constructor(library, background, signal, render, onDenied, onComplete) {
    this.library = library;
    this.background = background;
    this.render = render;
    this.onDenied = onDenied;
    this.onComplete = onComplete;
    this.controller = new AbortController();
    this.signal = AbortSignal.any([signal, this.controller.signal]);
    this.signal.addEventListener("abort", () => clearTimeout(this.timer), {once: true});
    document.addEventListener("visibilitychange", () => this.watch(0), {signal: this.signal});
    this.rows = [];
    this.receipt = null;
    this.proposal = null;
    this.next = "";
    this.error = "";
    this.ready = false;
    this.busy = false;
    this.epoch = 0;
    this.interval = 1000;
  }

  close() { this.controller.abort(); }

  async request(path, body, cursor) {
    const lib = this.library;
    const params = new URLSearchParams({bu: lib.bu});
    if (cursor) params.set("page_token", cursor);
    const url = "/api/admin/materials/" + encodeURIComponent(lib.id) + "/mutations" + path + "?" + params;
    const options = {signal: AbortSignal.any([this.signal, AbortSignal.timeout(120000)]),
      credentials: "same-origin", cache: "no-store", headers: {Accept: "application/json"}};
    if (body) Object.assign(options, {method: "POST", headers: {...options.headers, "Content-Type": "application/json"}, body: JSON.stringify(body)});
    let response;
    try { response = await fetch(url, options); }
    catch { this.signal.throwIfAborted(); throw new Error("通信が途切れました。受付状況を再確認してください。"); }
    if ([401, 403].includes(response.status)) { this.onDenied(); throw new Error("資料管理の権限を確認してください。"); }
    const data = await response.json().catch(() => null);
    this.signal.throwIfAborted();
    if (!response.ok || !data) throw new Error(typeof data?.detail === "string" ? data.detail : statusError);
    return data;
  }

  useReceipt(receipt, id, plan) {
    validate(this.library, receipt, id, plan);
    const previous = this.receipt;
    this.receipt = receipt;
    const summary = { ...receipt, fileCount: receipt.files.length };
    this.rows = [summary, ...this.rows.filter(r => r.operationId !== id)];
    if (receipt.state === "completed" && previous?.operationId === id && previous.state !== "completed")
      this.onComplete(receipt);
  }

  async work(task) {
    if (this.busy || this.signal.aborted) return;
    this.epoch++;
    clearTimeout(this.timer);
    this.busy = true; this.error = ""; this.render();
    try { await task(); }
    catch (err) { if (!this.signal.aborted) this.error = err.message; }
    finally {
      this.busy = false;
      if (!this.signal.aborted) { this.render(); this.watch(); }
    }
  }

  history(more = false) {
    if (more && !this.next || this.proposal) return;
    return this.work(async () => {
      this.ready = false;
      const page = await this.request("", undefined, more ? this.next : "");
      if (!Array.isArray(page.operations) || page.operations.some(r => !validId(r.operationId)
          || !Object.hasOwn(operationNames, r.action) || !states.has(r.state)
          || (r.library && r.library !== this.library.id) || (r.bu && r.bu !== this.library.bu))) throw new Error(statusError);
      this.rows = [...new Map([...(more ? this.rows : []), ...page.operations].map(row => [row.operationId, row])).values()];
      this.next = page.nextPageToken || "";
      const id = this.receipt?.operationId || this.rows[0]?.operationId;
      if (id) this.useReceipt(await this.request("/" + id), id);
      this.ready = true;
    });
  }

  select(id) {
    if (this.proposal || !this.rows.some(r => r.operationId === id)) return;
    return this.work(async () => {
      if (this.receipt?.operationId !== id) { this.receipt = null; this.render(); }
      this.useReceipt(await this.request("/" + id), id);
    });
  }

  review(action, items, batchId, newPaths = []) {
    if (this.busy || !this.ready || this.proposal || !items.length) return;
    if (action === "replace" && this.rows.some(r => r.operationId === batchId)) return this.select(batchId);
    this.proposal = {action, operationId: batchId || crypto.randomUUID(), items, newPaths, batchId};
    this.error = "";
    clearTimeout(this.timer);
    this.render();
  }

  cancel() {
    if (this.busy) return;
    this.proposal = null; this.error = ""; this.render(); this.watch();
  }

  async advanceLoop() {
    if (this.background) return;
    while (this.receipt?.state === "running") {
      const id = this.receipt.operationId;
      const before = JSON.stringify(this.receipt.files.map(f => [f.status, f.stage]));
      this.useReceipt(await this.request("/" + id + "/advance", {retry: false}), id);
      this.render();
      if (this.receipt.state !== "running") return;
      if (JSON.stringify(this.receipt.files.map(f => [f.status, f.stage])) === before) {
        await new Promise(resolve => {
          const end = () => { clearTimeout(timer); this.signal.removeEventListener("abort", end); resolve(); };
          const timer = setTimeout(end, 1500); this.signal.addEventListener("abort", end, {once: true});
        });
        this.signal.throwIfAborted();
      }
    }
  }

  confirm() {
    const plan = this.proposal;
    if (!plan) return;
    return this.work(async () => {
      const {action, operationId, items, batchId} = plan;
      const body = {action, operationId, items, confirmed: true};
      if (batchId) body.batchId = batchId;
      try {
        this.useReceipt(await this.request("", body), operationId, plan);
      } catch (error) {
        this.signal.throwIfAborted();
        // If the acceptance reply was lost, read the same operation before offering a retry.
        try { this.useReceipt(await this.request("/" + operationId), operationId, plan); }
        catch { throw error; }
      }
      this.proposal = null; this.render();
      await this.advanceLoop();
    });
  }

  resume(retry) {
    const r = this.receipt;
    if (!r || this.proposal || (retry ? !r.retryable : r.state !== "running")) return;
    return this.work(async () => {
      if (retry || this.background) {
        this.useReceipt(await this.request("/" + r.operationId + "/advance", {retry}), r.operationId);
        this.render();
      }
      await this.advanceLoop();
    });
  }

  watch(delay = this.interval) {
    clearTimeout(this.timer);
    if (!this.background || this.busy || this.proposal || this.signal.aborted || document.hidden
        || this.error || this.receipt?.state !== "running") return;
    const epoch = this.epoch, current = this.receipt;
    this.timer = setTimeout(async () => {
      try {
        const value = await this.request("/" + current.operationId);
        if (epoch !== this.epoch || this.proposal || this.signal.aborted) return;
        this.useReceipt(value, current.operationId);
        const changed = value.state !== current.state || JSON.stringify(value.files) !== JSON.stringify(current.files);
        this.interval = changed ? 1000 : Math.min(this.interval * 2, 10000);
        if (changed) this.render();
        this.watch();
      } catch (e) {
        if (epoch === this.epoch && !this.signal.aborted && !this.proposal) { this.error = e.message; this.render(); }
      }
    }, delay);
  }

  confirmation() {
    const p = this.proposal, replace = p.action === "replace";
    return `<section class="materialMutationConfirm" data-material-mutation-review aria-label="${operationNames[p.action]}の確認">
      <h4>${p.items.length}件の${operationNames[p.action]}を確認</h4>
      <ul>${p.items.map((item, i) => `<li><strong>${h(item.old.path)}</strong><span>文書ID　<code>${h(item.old.docId)}</code></span>${replace ? `<span>新版　${h(p.newPaths[i])}</span>` : ""}</li>`).join("")}</ul>
      <p>${replace ? "新版をRAG検索に登録し、検索できることを確認してから旧版の検索登録を削除します。" : "選択した資料の原本とRAG検索の登録を削除します。"} この操作は画面から取り消せません。</p>
      <div class="materialActions">${control("data-material-mutation-cancel", "戻る", false, this.busy)}
      ${control("data-material-mutation-confirm", replace ? "確認して差し替える" : "確認して削除する", true, this.busy)}</div></section>`;
  }

  markup() {
    const r = this.receipt, locked = this.busy || Boolean(this.proposal);
    const history = this.rows.map(row => `<option value="${h(row.operationId)}" ${row.operationId === r?.operationId ? "selected" : ""}>${h(operationNames[row.action])} ${h(row.fileCount)}件 · ${h(stateLabel[row.state])}${h(displayTime(row.updatedAt))}</option>`).join("");
    return `<section class="materialMutations" aria-label="差し替え・削除の状況">
      ${this.proposal ? this.confirmation() : ""}
      ${this.error ? `<p class="materialBrowserError" role="alert">${h(this.error)}</p>` : ""}
      <div class="materialUploadHeader"><h4>差し替え・削除の履歴</h4>${control("data-material-mutation-refresh", "状況を再読み込み", false, locked)}</div>
      ${this.rows.length > 1 ? `<label>受付を選択 <select data-material-mutation-select ${locked ? "disabled" : ""}>${history}</select></label>` : ""}
      ${this.next ? control("data-material-mutation-older","以前の受付を表示", false, locked) : ""}
      ${r ? this.statusMarkup(r, locked) : `<p class="materialHelp">${this.ready ? "このライブラリには、あなたの差し替え・削除の履歴がありません。" : "受付状況を確認しています…"}</p>`}</section>`;
  }

  statusMarkup(r, locked) {
    const done = r.files.filter(f => f.status === "completed").length;
    const failed = r.files.filter(f => f.status === "failed").length;
    const name = operationNames[r.action];
    const title = r.state === "completed" ? r.files.length + "件の" + name + "が完了しました" : name + "の状況";
    return `<article data-material-operation-state="${h(r.state)}"><h5 role="status">${h(title)}</h5>
      <p>${done} / ${r.files.length} 件完了${failed ? " · 要確認 " + failed + " 件" : ""}</p>
      <ul class="materialMutationRows">${r.files.map(f => `<li data-material-mutation-file="${h(f.fileId)}" data-material-mutation-stage="${h(f.stage)}"><strong>${h(f.path)}</strong>
        <span>${f.status === "failed" ? "要確認 · " : ""}${h(stageLabels[f.stage])}</span>${f.error ? `<span class="materialBrowserError">${h(f.error)}</span>` : ""}</li>`).join("")}</ul>
      ${r.retryable ? control("data-material-mutation-retry", "未完了の処理を再試行", false, locked) : ""}
      ${r.state === "running" ? `<details><summary>処理が進まないとき</summary>${control("data-material-mutation-resume","同じ受付から再開",false,locked)}</details>` : ""}</article>`;
  }
}
