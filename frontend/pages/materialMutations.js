import { escapeHtml as h } from "../components/dom.js";
import { metadataReviewMarkup, validMetadataReview } from "./materialMetadataReview.js";
import { dispatchDisplay, validDispatch } from "./materialDispatch.js";

export const restorationLabels = {
  awaiting_restore: "旧版の復元待ち", restoring_source: "旧版の原本を復旧中",
  removing_candidate: "新版の検索登録を取り消し中", verifying_restoration: "旧版の原本と検索結果を照合中"
};
const stageLabels = {
  queued: "開始待ち", freezing: "旧版と復旧用の原本を確認中", promoting: "新版の原本を保存中",
  submitting: "新版の登録状況を確認中", awaiting_import: "新版を検索に登録中", verifying_new: "検索への反映待ち",
  removing_old_document: "旧版の検索登録を削除中", removing_old_source: "旧版の原本を整理中",
  deleting_source: "GCSバージョンと保護設定を確認して削除中", deleting_document: "文書IDを照合して検索登録を削除中",
  verifying_absence: "旧版が検索結果から消えたことを確認中", completed: "確認完了",
  reviewing_metadata: "登録内容の確認待ち", ...restorationLabels,
  restored: "旧版の原本と検索登録を確認しました", verifying_retained_original: "更新された原本と検索結果を確認中"
};
const operationNames = {replace: "差し替え", delete: "削除"};
const states = new Set(["running", "failed", "completed", "reviewing_metadata", "restored"]);
const itemStates = new Set(["pending", ...states]);
class MutationConnectionError extends Error {}
const validId = id => typeof id === "string" && /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i.test(id);
const statusError = "受付の内容を確認できません。状況を再読み込みしてください。";
const control = (attr, text, primary = false, disabled = false) =>
  `<button type="button" class="${primary ? "primaryButton" : "ghostButton"}" ${attr} ${disabled ? "disabled" : ""}>${h(text)}</button>`;
const jst = new Intl.DateTimeFormat("ja-JP", {timeZone:"Asia/Tokyo", month:"numeric", day:"numeric", hour:"2-digit", minute:"2-digit"});
function displayTime(value) {
  const time = Date.parse(value);
  return Number.isFinite(time) ? " · " + jst.format(time) : "";
}
const stateLabel = { running: "未完了", completed: "完了", failed: "要確認", reviewing_metadata: "登録内容の確認待ち", restored: "処理済み（旧版を保持）" };
const finished = state => state === "completed" || state === "restored";
export function deleteStageLabel(receipt) {
  if (!receipt) return "";
  if (receipt.state === "completed") return "削除完了を確認しました。一覧を更新しています…";
  const files = Array.isArray(receipt.files) ? receipt.files : [];
  const active = files.find(f => f.status === "running") || files.find(f => f.status === "pending");
  if (!active) return "";
  if (active.stage === "queued" && receipt.dispatch?.state === "accepted") {
    return "削除ワーカーを起動しています…";
  }
  const labels = {
    queued: "削除処理を開始しています…",
    freezing: "対象ファイルの版と保護設定を確認しています…",
    deleting_source: "原本ファイル（GCS）を削除しています…",
    removing_old_source: "原本ファイル（GCS）を削除しています…",
    deleting_document: "RAG検索の文書登録を削除しています…",
    removing_old_document: "RAG検索の文書登録を削除しています…",
    verifying_absence: "RAG検索から完全に消えたことを確認しています…",
  };
  return labels[active.stage] || stageLabels[active.stage] || "";
}

export function fileStatus(file, action) {
  if (file.supersededBy) return "この版は後続の受付で処理済みです。";
  if (file.archivedOriginal) return "当時の受付記録です。現在の原本は更新または移動されています。";
  if (file.status === "failed")
    return ["parse_failure", "import_rejected"].includes(file.errorKind) ? "登録失敗" : "要確認";
  if (file.stage === "restored" && file.keptCurrentOriginal) return "更新後の原本を保持しました";
  if (action === "replace" && file.stage === "deleting_source") {
    return file.newPath && materialPathKey(file.newPath) === materialPathKey(file.path)
      ? "同じ場所に保存した新版を確認中" : "旧版の原本と保護設定を確認して削除中";
  }
  if (action === "replace" && file.stage === "deleting_document") return "旧版の文書IDを照合して検索登録を削除中";
  if (action === "replace" && file.stage === "restored" && file.restoredReplacement) return "旧版に復元済み";
  return stageLabels[file.stage];
}
const allowedRepairs = new Set(["reselect", "restore", "correct", "retain"]);
const recoveryNames = {reselect: "現在の原本を再確認", restore: "旧版に戻す", correct: "修正版をアップロード",
  retain: "更新された原本を残して終了"};
export const materialPathKey = path => path.normalize("NFC").toLowerCase().replaceAll("ß", "ss").replaceAll("ς", "σ");

function validate(lib, receipt, expectedId, plan) {
  const {files, state, operationId, action} = receipt;
  if (!validId(operationId) || operationId !== expectedId || receipt.library !== lib.id || receipt.bu !== lib.bu
      || !Object.hasOwn(operationNames, action) || !states.has(state) || !validDispatch(receipt.dispatch) || !Array.isArray(files) || !files.length
      || new Set(files.map(f => f.fileId)).size !== files.length) throw new Error(statusError);
  const inside = path => typeof path === "string" && path.startsWith(lib.folder + "/")
    && path.slice(lib.folder.length + 1).split("/").every(p => p && p !== "." && p !== "..");
  if (files.some(f => !validId(f.fileId) || !inside(f.path) || f.newPath && !inside(f.newPath)
      || !Object.hasOwn(stageLabels, f.stage) || !itemStates.has(f.status)
      || (finished(f.status) && f.status !== f.stage)
      || (finished(f.stage) && f.status !== f.stage)
      || (f.status === "reviewing_metadata" && (f.stage !== f.status || !validMetadataReview(f.metadataReview)))
      || (f.recoveryActions?.length && (!Array.isArray(f.recoveryActions) || !f.recoveryToken
        || f.recoveryActions.some(action => !allowedRepairs.has(action))))
      || (f.recoveryActions?.includes("correct") &&
        (!f.newPath || f.currentOld?.path !== f.path || !f.currentOld.docId || !/^[1-9]\d*$/.test(f.currentOld.generation))))) throw new Error(statusError);
  if (state === "completed" && files.some(f => f.status !== "completed")) throw new Error(statusError);
  if (state === "reviewing_metadata" && !files.some(f => f.status === "reviewing_metadata")) throw new Error(statusError);
  if (state === "restored" && (!files.every(f => finished(f.status)) || !files.some(f => f.status === "restored"))) throw new Error(statusError);
  if (plan) {
    const actual = new Map(files.map(f => [f.fileId, f]));
    if (plan.action !== action || files.length !== plan.items.length || plan.items.some((item, i) => {
      const row = actual.get(item.fileId);
      return row?.path !== item.old.path || (action === "replace" && row.newPath !== plan.newPaths[i]);
    }))
      throw new Error(statusError);
  }
}

export class MaterialMutations {
  constructor(library, background, signal, render, onDenied, onComplete, stageCorrection, onFilesChanged) {
    this.library = library;
    this.background = background;
    this.render = render;
    this.onDenied = onDenied;
    this.onComplete = onComplete;
    this.onFilesChanged = onFilesChanged;
    this.stageCorrection = stageCorrection;
    this.controller = new AbortController();
    this.signal = AbortSignal.any([signal, this.controller.signal]);
    this.signal.addEventListener("abort", () => clearTimeout(this.timer), {once: true});
    document.addEventListener("visibilitychange", () => this.watch(0), {signal: this.signal});
    window.addEventListener("online", () => this.watch(0), {signal: this.signal});
    this.rows = [];
    this.receipt = null;
    this.proposal = null;
    this.restorePrompt = null;
    this.correction = null;
    this.progress = "";
    this.reconnecting = false;
    this.next = "";
    this.error = "";
    this.ready = false;
    this.busy = false;
    this.epoch = 0;
    this.interval = 1000;
    this.sessionOperations = new Set();
    this.dismissedOperationId = "";
    this.modalManaged = false;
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
    catch {
      this.signal.throwIfAborted();
      throw new MutationConnectionError("通信が途切れました。受付状況を再確認してください。");
    }
    if ([401, 403].includes(response.status)) { this.onDenied(); throw new Error("資料管理の権限を確認してください。"); }
    if (!body && [408, 429, 502, 503, 504].includes(response.status))
      throw new MutationConnectionError("受付状況を取得できません。少し時間をおいて再確認してください。");
    const data = await response.json().catch(() => null);
    this.signal.throwIfAborted();
    if (!response.ok || !data) throw new Error(typeof data?.detail === "string" ? data.detail : statusError);
    return data;
  }

  useReceipt(receipt, id, plan) {
    try { validate(this.library, receipt, id, plan); }
    catch (e) {
      this.receipt = this.correction = this.restorePrompt = null;
      throw e;
    }
    const previous = this.receipt;
    this.receipt = receipt;
    if (plan || !finished(receipt.state)) {
      this.sessionOperations.add(id);
      if (plan) this.dismissedOperationId = "";
    }
    const belongs = draft => draft?.operationId === id && receipt.files.some(f =>
      f.fileId === draft.fileId && f.recoveryToken === draft.token && f.recoveryActions?.includes(draft.action));
    if (!belongs(this.restorePrompt)) this.restorePrompt = null;
    if (!belongs(this.correction)) this.correction = null;
    const summary = { ...receipt, fileCount: receipt.files.length };
    this.rows = [summary, ...this.rows.filter(r => r.operationId !== id)];
    const prior = new Map((previous?.operationId === id ? previous.files : []).map(f => [f.fileId, f]));
    const changedFiles = receipt.files.filter(f => {
      const old = prior.get(f.fileId);
      return !old || old.stage !== f.stage || old.status !== f.status || old.error !== f.error;
    });
    if (!this.modalManaged && changedFiles.length) this.onFilesChanged?.(changedFiles);
    if (!this.modalManaged && finished(receipt.state) && previous?.operationId === id && previous.state !== receipt.state)
      this.onComplete(receipt);
  }

  async work(task, progress = "") {
    if (this.busy || this.signal.aborted) return;
    this.epoch++;
    clearTimeout(this.timer);
    this.busy = true; this.error = ""; this.progress = progress; this.render();
    try { await task(); }
    catch (err) { if (!this.signal.aborted) this.error = err.message; }
    finally {
      this.busy = false; this.progress = "";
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

  dismissCompleted() {
    if (!this.receipt || (!finished(this.receipt.state) && this.receipt.state !== "failed") || this.busy) return;
    this.dismissedOperationId = this.receipt.operationId;
    this.render();
  }

  async waitDelay(ms) {
    await new Promise(resolve => {
      const end = () => { clearTimeout(timer); this.signal.removeEventListener("abort", end); resolve(); };
      const timer = setTimeout(end, ms);
      this.signal.addEventListener("abort", end, { once: true });
    });
    this.signal.throwIfAborted();
  }

  async submitDeletesAndWait(items, maxFiles = 100, { onProgress, pollMs = 2000, timeoutMs } = {}) {
    const completed = [];
    const failed = [];
    const operationIds = [];
    if (!items.length || this.signal.aborted) {
      return { completed, failed, operationIds, dispatchInterrupted: false, timedOut: false };
    }
    const effectiveTimeoutMs = Number.isFinite(timeoutMs) && timeoutMs > 0
      ? timeoutMs
      : Math.min(360000 + Math.max(0, items.length - 1) * 60000, 1800000);
    const limit = Number.isSafeInteger(maxFiles) && maxFiles > 0 ? maxFiles : 100;
    this.epoch++;
    clearTimeout(this.timer);
    this.busy = true;
    this.modalManaged = true;
    this.error = "";
    this.progress = "削除処理を実行しています…";
    let dispatchInterrupted = false;
    let timedOut = false;
    try {
      for (let i = 0; i < items.length; i += limit) {
        const chunk = items.slice(i, i + limit);
        const operationId = crypto.randomUUID();
        const plan = { action: "delete", operationId, items: chunk, newPaths: [] };
        const body = { action: "delete", operationId, items: chunk, confirmed: true };
        try {
          this.useReceipt(await this.request("", body), operationId, plan);
        } catch (error) {
          this.signal.throwIfAborted();
          try { this.useReceipt(await this.request("/" + operationId), operationId, plan); }
          catch { throw error; }
        }
        operationIds.push(operationId);
        this.sessionOperations.add(operationId);
        this.dismissedOperationId = "";
        onProgress?.({
          done: completed.length + (this.receipt?.files || []).filter(f => f.status === "completed").length,
          total: items.length,
          receipt: this.receipt,
        });

        if (!this.background) {
          await this.advanceLoop();
        } else {
          const deadline = Date.now() + effectiveTimeoutMs;
          let transientErrors = 0;
          while (this.receipt?.state === "running" && !this.signal.aborted) {
            const dState = this.receipt.dispatch?.state;
            if (dState === "failed" || dState === "uncertain") {
              dispatchInterrupted = true;
              break;
            }
            if (Date.now() >= deadline) {
              timedOut = true;
              break;
            }
            const chunkDone = this.receipt.files.filter(f => f.status === "completed").length;
            onProgress?.({ done: completed.length + chunkDone, total: items.length, receipt: this.receipt });
            await this.waitDelay(transientErrors ? Math.min(pollMs * 2, 5000) : pollMs);
            try {
              const latest = await this.request("/" + operationId);
              this.useReceipt(latest, operationId);
              transientErrors = 0;
              const latestDone = (this.receipt?.files || []).filter(f => f.status === "completed").length;
              onProgress?.({ done: completed.length + latestDone, total: items.length, receipt: this.receipt });
            } catch (err) {
              this.signal.throwIfAborted();
              if (err instanceof MutationConnectionError && transientErrors < 8) {
                transientErrors++;
                continue;
              }
              throw err;
            }
          }
        }
        if (dispatchInterrupted || timedOut) break;
        for (const f of this.receipt?.files || []) {
          if (f.status === "completed") {
            completed.push({ path: f.path, name: f.path.split("/").pop() });
          } else {
            failed.push({ path: f.path, error: f.error || fileStatus(f, "delete") || "削除が完了しませんでした。" });
          }
        }
        onProgress?.({ done: completed.length, total: items.length, receipt: this.receipt });
      }
      if (!dispatchInterrupted && !timedOut && failed.length === 0 && this.receipt) {
        this.dismissedOperationId = this.receipt.operationId;
      }
      return { completed, failed, operationIds, dispatchInterrupted, timedOut };
    } catch (err) {
      if (!this.signal.aborted) this.error = err.message;
      throw err;
    } finally {
      this.busy = false;
      this.modalManaged = false;
      this.progress = "";
      if (!this.signal.aborted) { this.render(); this.watch(); }
    }
  }

  async submitDeletes(items, maxFiles = 100) {
    return this.submitDeletesAndWait(items, maxFiles);
  }

  async advanceLoop() {
    if (this.background) return;
    while (this.receipt?.state === "running" && !this.receipt.observationOnly) {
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

  resume(retry, dispatchToken) {
    const r = this.receipt;
    if (!r || r.observationOnly || this.proposal || (retry ? !r.retryable : r.state !== "running")) return;
    if (!retry && this.background && (!r.dispatch?.canResume || r.dispatch.token !== dispatchToken)) return;
    return this.work(async () => {
      if (retry || this.background) {
        const body = !retry && this.background ? {retry, dispatchToken} : {retry};
        try {
          this.useReceipt(await this.request("/" + r.operationId + "/advance", body), r.operationId);
        } catch (error) {
          this.signal.throwIfAborted();
          this.useReceipt(await this.request("/" + r.operationId), r.operationId);
          if (JSON.stringify(r.dispatch) === JSON.stringify(this.receipt.dispatch) && r.state === this.receipt.state) throw error;
        }
        this.render();
      }
      await this.advanceLoop();
    });
  }

  file(id) { return this.receipt?.files.find(row => row.fileId === id); }

  chooseCorrection(id, token, file, issue) {
    const row = this.file(id);
    if (this.busy || this.signal.aborted || token !== row?.recoveryToken || !row.recoveryActions?.includes("correct")) return;
    this.error = issue;
    this.correction = issue ? null : {operationId: this.receipt.operationId, fileId: id, token, file, action: "correct"};
    this.render();
  }

  askRestore(id) {
    const row = this.file(id);
    if (this.busy || this.proposal || !row?.recoveryActions?.includes("restore")) return;
    this.restorePrompt = {operationId: this.receipt.operationId, fileId: id, token: row.recoveryToken, action: "restore"};
    this.error = "";
    this.render();
  }

  cancelRestore() { this.restorePrompt = null; this.render(); }

  async applyToFile(row, endpoint, body) {
    const id = this.receipt.operationId;
    try {
      this.useReceipt(await this.request(`/${id}/files/${row.fileId}/${endpoint}`, body), id);
    } catch (error) {
      // The server may have consumed the approval or recovery token before the reply was lost.
      this.signal.throwIfAborted();
      this.useReceipt(await this.request("/" + id), id);
      const current = this.file(row.fileId);
      const stillPending = endpoint === "confirm-metadata" ? current?.status === "reviewing_metadata"
        : current?.recoveryToken === body.token && current.recoveryActions?.includes(body.action);
      if (!current || stillPending) throw error;
    }
    this.progress = "";
    this.render();
    await this.advanceLoop();
  }

  approveMetadata(id, displayedDigest) {
    const row = this.file(id);
    if (this.proposal || row?.status !== "reviewing_metadata" || row.metadataReview.digest !== displayedDigest) return;
    return this.work(() => this.applyToFile(row, "confirm-metadata", {digest: displayedDigest, confirmed: true}),
      "確認した内容で差し替えを開始しています…");
  }

  recover(id, action, token) {
    const row = this.file(id);
    if (this.proposal || !row?.recoveryActions?.includes(action) || row.recoveryToken !== token) return;
    if (action === "restore" && (this.restorePrompt?.fileId !== id || this.restorePrompt.token !== token)) return;
    const correction = this.correction;
    if (action === "correct" && (correction?.fileId !== id || correction.token !== token)) return;
    const progress = {reselect:"現在の原本と文書IDを照合しています…", correct:"修正版をアップロードしています…",
      retain:"更新された原本と検索結果を照合しています…", restore:"元の資料を保持する手続きを進めています…"};
    return this.work(async () => {
      const body = {action, token};
      if (action === "correct") {
        Object.assign(body, await this.stageCorrection(this.receipt.operationId, row, correction.file));
        this.signal.throwIfAborted();
        this.progress = "この受付に修正版を反映しています…";
        this.render();
      }
      await this.applyToFile(row, "recover", body);
    }, progress[action]);
  }

  watch(delay = this.interval) {
    clearTimeout(this.timer);
    const current = this.receipt;
    if (!current || this.busy || this.proposal || this.signal.aborted || document.hidden || this.error) return;
    const isDismissed = Boolean(current && this.dismissedOperationId === current.operationId && (finished(current.state) || current.state === "failed"));
    const isArchivedHistory = Boolean(current && finished(current.state) && current.files.every(f => f.archivedOriginal) && !this.sessionOperations.has(current.operationId));
    const visible = !isDismissed && !isArchivedHistory && (!finished(current.state) || this.sessionOperations.has(current.operationId));
    if (!visible) return;
    const watchingWorker = current.state === "running" && (this.background || current.observationOnly);
    const checkingOld = current.observationOnly && current.files.some(f => f.errorKind === "retired_document_visible");
    const completedReplacement = current.action === "replace" && current.files.some(f => finished(f.stage) && !f.archivedOriginal);
    const reopenedDeletion = delay === 0 && current.action === "delete" &&
      (current.observationOnly || current.files.some(f => finished(f.stage)));
    if (!watchingWorker && !checkingOld && !completedReplacement && !reopenedDeletion) return;
    const epoch = this.epoch;
    this.timer = setTimeout(async () => {
      try {
        const value = await this.request("/" + current.operationId);
        if (this.receipt !== current || epoch !== this.epoch || this.proposal || this.signal.aborted) return;
        this.useReceipt(value, current.operationId);
        const changed = value.state !== current.state || JSON.stringify(value.dispatch) !== JSON.stringify(current.dispatch)
          || JSON.stringify(value.files) !== JSON.stringify(current.files);
        this.interval = changed ? 1000 : Math.min(this.interval * 2, 10000);
        if (changed || this.reconnecting) {
          this.reconnecting = false;
          this.render();
        }
        this.watch();
      } catch (e) {
        if (epoch !== this.epoch || this.signal.aborted || this.proposal) return;
        if (e instanceof MutationConnectionError) {
          this.reconnecting = true;
          this.interval = Math.min(this.interval * 2, 10000);
          this.watch();
        } else {
          this.error = e.message;
        }
        this.render();
      }
    }, completedReplacement && !watchingWorker && !checkingOld && delay !== 0 ? 60000 : delay);
  }

  confirmation() {
    const p = this.proposal, replace = p.action === "replace";
    return `<section class="materialMutationConfirm" data-material-mutation-review aria-label="${operationNames[p.action]}の確認">
      <h4>${p.items.length}件の${operationNames[p.action]}を確認</h4>
      <ul>${p.items.map((item, i) => `<li><strong>${h(item.old.path)}</strong><span>文書ID　<code>${h(item.old.docId)}</code></span>${replace ? `<span>新版　${h(p.newPaths[i])}</span>` : `<span>削除するGCSバージョン　${h(item.old.generation)}</span>`}</li>`).join("")}</ul>
      <p>${replace ? "旧版と新版の登録内容を照合します。分類・製品・リンクを確認してから差し替えに進みます。" : "選択した資料の原本とRAG検索の登録を削除します。この操作は取り消せません。"}</p>
      <div class="materialActions">${control("data-material-mutation-cancel", "戻る", false, this.busy)}
      ${control("data-material-mutation-confirm", this.busy ? "受け付けています…" : replace ? "登録内容を照合する" : "確認して削除する", true, this.busy)}</div></section>`;
  }

  markup() {
    if (this.modalManaged) return "";
    const r = this.receipt, locked = this.busy || Boolean(this.proposal);
    const isDismissed = Boolean(r && this.dismissedOperationId === r.operationId && (finished(r.state) || r.state === "failed"));
    const isArchivedHistory = Boolean(r && finished(r.state) && r.files.every(f => f.archivedOriginal) && !this.sessionOperations.has(r.operationId));
    const showReceipt = Boolean(r && !isDismissed && !isArchivedHistory && (!finished(r.state) || this.sessionOperations.has(r.operationId)));
    if (!showReceipt && !this.proposal && !this.error && !this.reconnecting && !this.progress) return "";
    const canDismiss = Boolean(showReceipt && (finished(r.state) || r.state === "failed") && !locked);
    const dismissLabel = r && finished(r.state) ? "完了通知を閉じる" : "通知を閉じる";
    const heading = r ? `${operationNames[r.action]}の状況` : "削除の状況";
    return `<section class="materialMutations${showReceipt && finished(r.state) ? " is-completed" : ""}" aria-label="削除の状況">
      ${this.reconnecting ? '<p role="status">通信が戻り次第、受付状況を確認します。</p>' : ""}
      ${this.proposal ? this.confirmation() : ""}
      ${this.error ? `<p class="materialBrowserError" role="alert">${h(this.error)}</p>` : ""}
      <div class="materialUploadHeader">
        <h4>${h(heading)}</h4>
        <div class="materialUploadHeaderTools">
          <button type="button" class="linkButton" data-material-mutation-refresh ${locked ? "disabled" : ""}>更新</button>
          ${canDismiss ? `<button type="button" class="materialDetailClose" data-material-mutation-dismiss aria-label="${dismissLabel}">✕</button>` : ""}
        </div>
      </div>
      ${showReceipt ? this.statusMarkup(r, locked || !this.ready) : this.progress ? `<p class="materialBrowserFeedback" role="status"><i class="loadingSpinner" aria-hidden="true"></i>${h(this.progress)}</p>` : ""}</section>`;
  }

  statusMarkup(r, locked) {
    const done = r.files.filter(f => f.status === "completed").length;
    const archived = r.files.filter(f => f.archivedOriginal).length;
    const restored = r.files.filter(f => f.status === "restored" && !f.archivedOriginal).length;
    const restoredVersion = r.files.filter(f => f.status === "restored" && f.restoredReplacement && !f.keptCurrentOriginal && !f.archivedOriginal).length;
    const checkingRestore = r.files.some(f => f.status === "failed" && Object.hasOwn(restorationLabels, f.stage));
    const retryText = r.files.some(f => f.errorKind === "source_delete_unconfirmed") ? "削除記録を再確認"
      : r.files.some(f => f.errorKind === "manual_confirmation_required") ? "取り込み結果を再確認"
      : checkingRestore ? "復元の状況を再確認" : "未完了の処理を再試行";
    const failed = r.files.filter(f => f.status === "failed").length;
    const name = operationNames[r.action];
    const launch = this.background && r.state === "running" && !r.observationOnly ? dispatchDisplay(r.dispatch) : null;
    const title = archived === r.files.length ? "復元の履歴"
      : r.state === "completed" ? r.files.length + "件の" + name + "が完了しました"
      : r.state === "restored" && restoredVersion === r.files.length ? "旧版に復元しました"
      : r.state === "restored" && !done ? "元の資料を保持しました"
      : r.state === "failed" ? name + "の確認が必要です" : "";
    return `<article data-material-operation-state="${h(r.state)}" ${launch ? `data-material-dispatch-state="${h(launch.state)}"` : ""}>${title ? `<h5>${h(title)}</h5>` : ""}
      <p>${restored || archived ? `${name}済み ${done} 件` : `${done} / ${r.files.length} 件完了`}${restoredVersion ? " · 旧版に復元 " + restoredVersion + " 件" : ""}${restored > restoredVersion ? " · 元の資料を保持 " + (restored - restoredVersion) + " 件" : ""}${archived ? " · 過去の受付記録 " + archived + " 件" : ""}${failed ? " · 要確認 " + failed + " 件" : ""}</p>
      ${launch ? `<div class="materialDispatchNotice"><strong role="status">${h(launch.title)}</strong>
        ${launch.reason ? `<p>${h(launch.reason)}</p>` : ""}
        ${launch.resume ? control(`data-material-mutation-resume data-dispatch-token="${h(r.dispatch.token)}"`, launch.resume, true, locked) : ""}
        ${launch.refresh ? control("data-material-mutation-refresh", "最新の状況を確認", false, locked) : ""}</div>` : ""}
      ${this.progress ? `<p class="materialBrowserFeedback" role="status"><i class="loadingSpinner" aria-hidden="true"></i>${h(this.progress)}</p>` : ""}
      <ul class="materialMutationRows">${r.files.map(f => `<li data-material-mutation-file="${h(f.fileId)}" data-material-mutation-stage="${h(f.stage)}"><strong>${h(f.path)}</strong>
        ${f.newPath && f.newPath !== f.path ? `<span data-material-target-path>新版の保存先　${h(f.newPath)}</span>` : ""}
        ${r.action === "delete" || !launch || ["verifying_new", "deleting_source", "deleting_document", "verifying_absence"].includes(f.stage) || Object.hasOwn(restorationLabels, f.stage) || launch.state === "running" && !launch.resume || !["pending","running"].includes(f.status) ? `<span>${h(fileStatus(f, r.action))}</span>` : ""}${f.error ? `<span class="materialBrowserError">${h(f.error)}</span>` : ""}
        ${f.errorKind === "retired_document_visible" && f.oldDocumentId ? `<small>旧版の文書ID　<code>${h(f.oldDocumentId)}</code></small>` : ""}
        ${f.status === "completed" && f.keptConcurrentSource ? "<span>更新された原本は元の場所に残しました。</span>" : ""}
        ${f.status === "reviewing_metadata" ? `${metadataReviewMarkup(f.metadataReview)}
          <p>${materialPathKey(f.newPath || f.path) === materialPathKey(f.path) ? "同名の原本は復旧用に保存してから、新版に入れ替えます。" : ""}新版がRAG検索に表示されたことを確認してから、旧版の検索登録を削除します。</p>
          ${control(`data-material-metadata-confirm="${h(f.fileId)}" data-review-digest="${h(f.metadataReview.digest)}"`, "この内容で差し替える", true, locked)}` : ""}
        ${!r.observationOnly || (f.observationOnly && f.recoveryActions?.includes("restore")) ? this.recoveryMarkup(f, r.action, locked) : ""}</li>`).join("")}</ul>
      ${r.retryable && !r.observationOnly ? control("data-material-mutation-retry", retryText, false, locked) : ""}
      ${r.state === "running" && !this.background && !r.observationOnly ? control("data-material-mutation-resume","この受付から続ける",false,locked) : ""}</article>`;
  }

  recoveryMarkup(row, operation, locked) {
    const actions = row.recoveryActions || [];
    if (!actions.length) return "";
    const id = h(row.fileId), token = h(row.recoveryToken);
    const deleting = operation === "delete";
    if (this.restorePrompt?.fileId === row.fileId) {
      const untouched = row.stage === "reviewing_metadata";
      return `<div class="materialRestorePrompt" role="group" aria-label="元の資料を保持する確認">
        <p>${deleting ? "削除を取りやめ、現在の原本と検索登録を保持しますか？" : untouched ? "差し替えを中止し、旧版の原本と検索登録を保持しますか？" : "新版の登録を取り消し、元の資料を使える状態に戻しますか？"}</p>
        <div class="materialActions">${control("data-material-recovery-cancel", "戻る", false, locked)}
        ${control(`data-material-recovery-confirm="${id}" data-recovery-token="${token}"`, deleting ? "資料を保持する" : untouched ? "旧版のまま終了する" : "旧版に戻す", true, locked)}</div></div>`;
    }
    const selected = this.correction?.fileId === row.fileId && this.correction.token === row.recoveryToken;
    const btn = (action, label, primary, disabled = false) => control(
      `data-material-recovery-action="${action}" data-row-id="${id}" data-recovery-token="${token}"`,
      label, primary, locked || disabled);
    return `<div class="materialRepairActions">
      ${actions.includes("correct") ? `<label class="materialPickerButton">${selected ? "修正版を選び直す" : "修正版のファイルを選ぶ"}<input class="srOnly" type="file" aria-label="修正版のファイルを選ぶ" data-material-correction-file="${id}" data-recovery-token="${token}" accept=".pdf,.docx,.pptx,.xlsx,.txt" ${locked ? "disabled" : ""}></label>
        ${selected ? `<span>${h(this.correction.file.name)}</span>` : ""}` : ""}
      ${!deleting && actions.includes("restore") && row.status === "failed" ? "<p>修正版を使う場合も、先に旧版へ戻してください。この受付でファイルを選び直せます。</p>" : ""}
      ${actions.includes("retain") ? `<p>元の場所にある原本が更新されました。このファイルはそのまま残し、${deleting ? "旧版の文書IDが検索結果から消えたこと" : "新版が検索でき、旧版の文書IDが検索結果から消えたこと"}を確認して終了します。</p>` : ""}
      <div class="materialActions">${actions.map(a => btn(a,
        a === "restore" && deleting ? "削除を取りやめる" : a === "restore" && row.stage === "reviewing_metadata" ? "差し替えずに旧版を保持" : recoveryNames[a],
        a !== "restore", a === "correct" && !selected)).join("")}</div></div>`;
  }
}
