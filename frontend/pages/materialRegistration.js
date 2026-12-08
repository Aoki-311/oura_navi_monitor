import { escapeHtml as h } from "../components/dom.js";
import { dispatchDisplay, validDispatch } from "./materialDispatch.js";

const active = new Set(["preparing", "importing", "verifying"]);
const states = new Set(["not_started", ...active, "completed", "failed"]);
const uploadFileLabels = {
  pending: "登録準備待ち", queued: "取り込み待ち", prepared: "メタデータ準備済み", importing: "取り込み中",
  verifying: "検索への反映待ち", verified: "RAG検索で確認済み", failed: "登録失敗", blocked: "今回の登録対象外",
};
const fileStates = new Set(Object.keys(uploadFileLabels));
const originalFileStates = new Set(["queued", "importing", "verifying", "verified", "failed"]);
const uploadedFileStates = new Set([...originalFileStates, "blocked"]);
const statusError = "この受付の登録状況を確認できません。状況を再読み込みしてください。";
const stages = {
  preparing: "原本を照合し、登録用のメタデータを準備しています",
  importing: "メタデータを使って資料を検索用に取り込んでいます",
  verifying: "各資料がRAG検索の結果に表示されるか確認しています",
};

export function checkingFile(file, receipt) {
  return file.status !== "verified" && (Boolean(file.recoveryNote) || receipt.recoveryAction === "verify" && file.retryable);
}

export function registrationFileLabel(file, receipt, labels) {
  if (file.supersededBy) return "後続の受付で差し替え・削除済み";
  if (file.reasonCode === "manual_confirmation_required" || file.reasonCode === "identity_conflict") return "要確認";
  if (file.status === "failed" && checkingFile(file,receipt)) return "登録状況の確認待ち";
  return labels[file.status];
}

export function failureHeading(receipt) {
  if (receipt.files.some(file => file.reasonCode === "manual_confirmation_required")) return "登録結果の確認が必要です";
  if (receipt.files.some(file => file.reasonCode === "identity_conflict")) return "要確認";
  if (receipt.recoveryAction === "verify" && receipt.files.every(file => file.status !== "failed" || checkingFile(file,receipt)))
    return "登録状況の確認待ち";
  return "登録失敗";
}

export function recoveryDetail(file) {
  const note = file.recoveryNote ? `<small>${h(file.recoveryNote)}</small>` : "";
  const reference = file.recoveryReference ? `<small>照会番号　${h(file.recoveryReference)}</small>` : "";
  return note + reference;
}

function waitForNextCheck(ms, signal) {
  signal.throwIfAborted();
  return new Promise((resolve, reject) => {
    const stopped = () => { clearTimeout(timer); reject(signal.reason); };
    const timer = setTimeout(() => { signal.removeEventListener("abort", stopped); resolve(); }, ms);
    signal.addEventListener("abort", stopped, { once: true });
  });
}

export class MaterialRegistration {
  constructor(batch, background, parentSignal, request, render, onSettled = () => {}) {
    this.batch = batch;
    this.background = background;
    this.request = request;
    this.render = render;
    this.onSettled = onSettled;
    this.controller = new AbortController();
    this.signal = AbortSignal.any([parentSignal, this.controller.signal]);
    this.path = "/" + encodeURIComponent(batch.batchId) + "/registration";
    this.files = batch.mode === "existing" ? batch.files : batch.files.filter(file => file.status === "uploaded");
    this.items = new Map();
    this.receipt = null;
    this.error = "";
    this.busy = false;
    this.sending = "";
    this.recheck = "";
    this.epoch = 0;
    this.pollDelay = 1000;
    this.signal.addEventListener("abort", () => clearTimeout(this.timer), {once: true});
    document.addEventListener("visibilitychange", () => this.watch(0), {signal: this.signal});
  }

  close() { this.controller.abort(); }

  async read(path = "", body, epoch = this.epoch) {
    const options = { signal: this.signal };
    if (body) Object.assign(options, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const receipt = await this.request(this.path + path, options);
    this.signal.throwIfAborted();
    if (epoch !== this.epoch) return false;
    return this.accept(receipt);
  }

  accept(receipt) {
    const existing = this.batch.mode === "existing";
    const uploadedFiles = !existing && receipt?.kind === "uploaded_files";
    const acceptedStates = existing ? originalFileStates : uploadedFiles ? uploadedFileStates : fileStates;
    if (!receipt || (existing ? receipt.kind !== "existing_originals" : receipt.kind && !uploadedFiles) || receipt.batchId !== this.batch.batchId || receipt.library !== this.batch.library || receipt.bu !== this.batch.bu
        || !states.has(receipt.state) || !Array.isArray(receipt.files) || !validDispatch(receipt.dispatch)) throw new Error(statusError);
    const items = new Map(receipt.files.map(row => [row.fileId, row]));
    if (items.size !== this.files.length || receipt.files.length !== items.size
        || this.files.some(file => {
          const result = items.get(file.fileId);
          if (!acceptedStates.has(result?.status) || result.path !== file.targetPath) return true;
          if (!(existing || uploadedFiles) || result.status === "blocked") return false;
          return typeof result.generation !== "string" || !/^\d+$/.test(result.generation)
            || result.generation !== file.generation || result.status === "verified" && !result.documentId;
        })) throw new Error(statusError);
    const ids = receipt.files.map(row => row.documentId).filter(Boolean);
    if (ids.some(id => typeof id !== "string") || new Set(ids).size !== ids.length ||
        receipt.files.some(row => this.items.get(row.fileId)?.documentId && this.items.get(row.fileId).documentId !== row.documentId))
      throw new Error(statusError);
    const eligible = receipt.files.filter(row => row.status !== "blocked");
    if (receipt.state === "completed" && (!eligible.length || eligible.some(row => row.status !== "verified"))) throw new Error(statusError);
    const previousState = this.receipt?.state;
    const fileTransitions = receipt.files.filter(row => {
      const previous = this.items.get(row.fileId);
      return previous?.reasonCode !== row.reasonCode ||
        (previous?.status !== row.status && (row.status === "failed" || row.status === "verified" || previous?.status === "failed"));
    });
    const changed = Boolean(this.error) || JSON.stringify(this.receipt?.dispatch) !== JSON.stringify(receipt.dispatch)
      || this.receipt?.state !== receipt.state || this.receipt?.error !== receipt.error
      || this.receipt?.recoveryAction !== receipt.recoveryAction || this.receipt?.observationOnly !== receipt.observationOnly || this.receipt?.retryable !== receipt.retryable || receipt.files.some(row => {
        const previous = this.items.get(row.fileId);
        return previous?.status !== row.status || previous?.stage !== row.stage || previous?.error !== row.error
            || previous?.recoveryNote !== row.recoveryNote || previous?.recoveryReference !== row.recoveryReference
            || previous?.reasonCode !== row.reasonCode;
      });
    this.error = "";
    this.receipt = receipt;
    this.items = items;
    if (changed) { this.recheck = ""; this.render(); }
    const started = active.has(receipt.state) && !active.has(previousState);
    if (started || (previousState !== receipt.state && ["completed", "failed"].includes(receipt.state))) this.onSettled(receipt);
    else if (active.has(receipt.state) && fileTransitions.length) this.onSettled({ ...receipt, files: fileTransitions });
    return changed;
  }

  watch(wait = this.pollDelay) {
    clearTimeout(this.timer);
    if ((!this.background && !this.receipt?.observationOnly) || this.signal.aborted || document.hidden || this.busy || !active.has(this.receipt?.state)) return;
    this.timer = setTimeout(async () => {
      const epoch = ++this.epoch;
      try {
        const changed = await this.read("", undefined, epoch);
        if (epoch !== this.epoch || this.signal.aborted) return;
        this.pollDelay = changed ? 1000 : Math.min(this.pollDelay * 2, 10000);
        this.watch();
      } catch (e) {
        if (epoch !== this.epoch || this.signal.aborted) return;
        this.error = e.message;
        this.pollDelay = Math.min(this.pollDelay * 2, 10000);
        this.render();
        this.watch();
      }
    }, wait);
  }

  async refresh() {
    if (this.busy || this.signal.aborted) return;
    clearTimeout(this.timer); this.epoch++;
    this.busy = true;
    this.error = "";
    try { await this.read(); }
    catch (e) { if (!this.signal.aborted) this.error = e.message; }
    finally { this.busy = false; if (!this.signal.aborted) { this.render(); this.watch(); } }
  }

  eligible() { return this.files.filter(file => this.items.has(file.fileId) && this.items.get(file.fileId).status !== "blocked"); }

  async run(action, dispatchToken) {
    const state = this.receipt?.state;
    if (this.busy || this.signal.aborted || !this.receipt || this.receipt.observationOnly || this.error) return;
    const fileIds = this.eligible().map(file => file.fileId);
    if (!fileIds.length) return;
    if (action === "confirm" && state !== "not_started") return;
    if (action === "resume" && !active.has(state)) return;
    if (action === "resume" && this.background && (!this.receipt.dispatch?.canResume || this.receipt.dispatch.token !== dispatchToken)) return;
    if (action === "retry" && !(state === "failed" && this.receipt.retryable)) return;
    clearTimeout(this.timer); this.epoch++;
    this.busy = true; this.sending = action; this.recheck = "";
    this.render();
    try {
      if (action === "confirm") await this.read("", { confirm: true, fileIds });
      if (action === "retry") await this.read("/advance", { retry: true });
      if (this.background) {
        if (action === "resume") await this.read("/advance", { retry: false, dispatchToken });
        return;
      }
      let delay = 1000;
      while (active.has(this.receipt.state)) {
        const changed = await this.read("/advance", { retry: false });
        if (!active.has(this.receipt.state)) break;
        // Small batches can prepare quickly; allow the cloud index time to publish.
        delay = changed ? 1000 : Math.min(delay * 2, 10000);
        await waitForNextCheck(delay, this.signal);
      }
    } catch (e) {
      if (this.signal.aborted) return;
      // A reply can disappear after the server saved consent or submitted an import.
      // Recover by reading the receipt. Never repeat the write automatically.
      try {
        await this.read();
        if (active.has(this.receipt.state) && !this.background) this.recheck = "受付を確認しました。この受付から登録を続けられます。";
        else if (["not_started", "failed"].includes(this.receipt.state)) this.error = e.message;
      } catch {
        if (!this.signal.aborted) { this.receipt = null; this.items.clear(); this.error = statusError; }
      }
    } finally {
      this.busy = false; this.sending = "";
      if (!this.signal.aborted) { this.render(); this.watch(); }
    }
  }

  fileMarkup(file) {
    const item = this.items.get(file.fileId);
    if (!item || (this.receipt.state === "not_started" && item.status === "pending")) return "";
    const recovering = checkingFile(item, this.receipt);
    const label = registrationFileLabel(item, this.receipt, uploadFileLabels);
    const showInlineError = Boolean(item.error) && (!item.recoveryNote || item.reasonCode === "identity_conflict")
      && !(this.receipt.state === "failed" && this.files.length === 1 && item.error === this.receipt.error);
    return `<small class="materialRegFileStatus" data-material-registration-file="${h(file.fileId)}" data-rag-status="${h(item.status)}" ${recovering ? "data-checking" : ""}>${label}${showInlineError ? " · " + h(item.error) : ""}</small>${recoveryDetail(item)}`;
  }

  markup(uploadBusy) {
    const r = this.receipt;
    const state = r?.state || "loading";
    const eligible = this.eligible().length, total = this.files.length, excluded = total - eligible;
    const launch = this.background && !r?.observationOnly && active.has(state) ? dispatchDisplay(r.dispatch) : null;
    const disabled = this.busy || uploadBusy ? "disabled" : "";
    const button = (attr, text, primary = false) =>
      `<button type="button" class="${primary ? "primaryButton" : "ghostButton"}" ${attr} ${disabled}>${text}</button>`;
    let heading, detail = "", control = "", progress = "";
    if (this.error) {
      heading = "登録状況を確認してください";
      detail = h(this.error);
      control = button("data-material-register-refresh", "登録状況を再読み込み");
    } else if (!r) {
      heading = "RAG検索の登録状況を確認しています…";
    } else if (r.observationOnly && active.has(state)) {
      heading = "現在の検索結果を確認しています";
      control = button("data-material-register-refresh", "状況を再確認");
    } else if (state === "not_started") {
      if (!eligible) {
        heading = "この受付に登録できる資料はありません";
        detail = "各ファイルの理由を確認してください。";
      } else {
        heading = excluded ? `アップロードした${total}件のうち、${eligible}件をRAG検索用に登録しますか？`
          : `アップロードした${total}件をRAG検索用に登録しますか？`;
        if (excluded) detail = `対象外の${excluded}件は、ファイルごとに理由を表示しています。`;
        control = button("data-material-register", this.sending === "confirm" ? "登録を受け付けています…" : "RAG検索に登録する", true);
      }
    } else if (state === "completed") {
      heading = `${eligible}件の登録が完了しました`;
      const superseded = this.receipt.files.filter(file => file.supersededBy).length;
      detail = superseded ? `このうち${superseded}件は、登録完了後に別の受付で差し替えまたは削除されました。`
        : `登録した${eligible}件はRAG検索で確認でき、一時JSONLファイルも自動削除されました。`;
      if (excluded) detail += `対象外の${excluded}件は含まれていません。`;
    } else if (state === "failed") {
      heading = failureHeading(r);
      detail = heading === "登録状況の確認待ち" ? "この受付から現在の登録状況を確認できます。" : h(r.error || "登録状況を再読み込みしてください。");
      const changed = r.files.find(file => file.reasonCode === "identity_conflict");
      if (heading === "要確認" && changed) detail = h(changed.error);
      if (r.files.some(file => file.reasonCode === "manual_confirmation_required")) detail = "";
      const verified = r.files.filter(row => row.status === "verified").length;
      if (verified) progress = `<p>${eligible}件中${verified}件を検索結果で確認済み</p>`;
      if (r.retryable && !r.observationOnly) control = button("data-material-register-retry", r.recoveryAction === "verify" ? "登録状況を再確認" : "登録を再試行", true);
    } else if (launch && (launch.state !== "running" || launch.resume)) {
      heading = launch.title;
      detail = h(launch.reason || "");
    } else {
      heading = stages[state];
      if (state === "preparing") {
        const prepared = r.files.filter(row => row.stage === "prepared" || ["prepared","importing","verifying","verified"].includes(row.status)).length;
        progress = `<p>${eligible}件中${prepared}件のメタデータを準備済み</p>`;
      } else if (state === "verifying") {
        const verified = r.files.filter(row => row.status === "verified").length;
        progress = `<p>${eligible}件中${verified}件を検索結果で確認済み</p>`;
      }
      if (!this.background) {
        detail = this.recheck || (this.busy ? "画面を閉じた場合は、同じ受付から続きを確認できます。" : "この受付の続きから登録状況を確認できます。");
        if (!this.busy) control = button("data-material-register-resume", "登録を続ける", true);
      }
    }
    if (launch && !this.error) {
      if (launch.resume) control = button(`data-material-register-resume data-dispatch-token="${h(r.dispatch.token)}"`, launch.resume, true);
      else if (launch.refresh) control = button("data-material-register-refresh", "最新の状況を確認");
    }
    if (this.batch.mode === "replace" && eligible && !["loading","failed"].includes(state) && !this.error)
      detail += " 旧版はそのまま保持されます。";
    const spinner = !this.error && (!r || active.has(state) && (this.busy || !launch?.resume && (launch?.waiting || launch?.state === "running")))
      ? '<i class="loadingSpinner" aria-hidden="true"></i>' : '';
    return `<section class="materialRegistration" data-material-registration-state="${h(state)}" ${heading === "登録状況の確認待ち" ? "data-checking" : ""} ${launch ? `data-material-dispatch-state="${h(launch.state)}"` : ""} ${state === "not_started" && eligible ? "data-material-await-rag" : ""} aria-label="RAG検索への登録">
      <strong role="status">${spinner}${heading}</strong>${detail ? `<p>${detail}</p>` : ""}${progress}${control}</section>`;
  }
}
