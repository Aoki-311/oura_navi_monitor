import { escapeHtml as h } from "../components/dom.js";
import { MaterialRegistration } from "./materialRegistration.js";

async function fingerprint(file) {
  try {
    const bytes = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
    return [...new Uint8Array(bytes)].map(b => b.toString(16).padStart(2, "0")).join("");
  } catch {
    throw new Error("ファイルを読み取れませんでした。端末にある元のファイルを選び直してください。");
  }
}

// Both keys stay the same if a file is selected again after a lost upload receipt.
function correctionUuid(hex) {
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-8${hex.slice(13, 16)}-${((parseInt(hex[16], 16) & 3) | 8).toString(16)}${hex.slice(17, 20)}-${hex.slice(20, 32)}`;
}

const stageLabel = { uploading: "アップロード待ち", partial: "一部未完了", awaiting_confirmation: "RAG検索への登録確認待ち", closed: "受付終了" };
const terminal = row => row.status === "uploaded" || row.status === "excluded";
const networkMessage = "通信が途切れました。アップロード状況を確認してから再開してください。";
const japaneseTime = new Intl.DateTimeFormat("ja-JP", {timeZone:"Asia/Tokyo", month:"numeric", day:"numeric", hour:"2-digit", minute:"2-digit"});
function historyTime(item) {
  const t = Date.parse(item.updatedAt);
  return Number.isFinite(t) ? japaneseTime.format(t) : stageLabel[item.state];
}

function uploadUrl(v, path, params = {}) {
  return "/api/admin/materials/" + encodeURIComponent(v.library.id) + "/uploads" + path
    + "?" + new URLSearchParams({bu:v.library.bu, ...params});
}

export class MaterialUploads {
  constructor(signal, { render, onAccessDenied, onStored, onSettled, onTransfer, replacementAction }) {
    this.pageSignal = signal;
    this.render = render;
    this.onAccessDenied = onAccessDenied;
    this.onStored = onStored;
    this.onSettled = onSettled;
    this.onTransfer = onTransfer;
    this.replacementAction = replacementAction;
    this.view = null;
  }

  close() {
    this.view?.controller.abort();
    this.view = null;
  }

  open(library, limits, memory) {
    this.close();
    if (!limits) return;
    if (!memory.seenActive) memory.seenActive = new Set();
    const controller = new AbortController();
    const view = { library, limits, controller, signal: AbortSignal.any([controller.signal, this.pageSignal]),
      history: [], batch: null, sources: memory.sources, errors: new Map(), error: "", busy: false, initializing: true,
      historyReady: false, nextPageToken: "", activeFile: "", preparing: "", memory, storedIn: "", confirming: "" };
    this.view = view;
    void this.history(view, "", { silent: true });
  }

  async request(v, path = "", options = {}, params = {}, unavailable = networkMessage) {
    let response;
    try {
      response = await fetch(uploadUrl(v,path,params), { credentials: "same-origin", cache: "no-store", ...options,
        headers: { Accept: "application/json", ...options.headers },
        signal: AbortSignal.any([v.signal, ...(options.signal ? [options.signal] : []), AbortSignal.timeout(120000)]) });
    } catch {
      v.signal.throwIfAborted();
      throw new Error(unavailable);
    }
    const data = await response.json().catch(() => null);
    return this.response(v, response.status, data);
  }

  response(v, status, data) {
    v.signal.throwIfAborted();
    if (status < 200 || status >= 300 || !data) {
      if ([401,403].includes(status)) {
        this.onAccessDenied();
        throw new Error("ログイン状態と資料管理の権限を確認してください。");
      }
      throw new Error(typeof data?.detail === "string" ? data.detail : "処理結果を確認できませんでした。もう一度お試しください。");
    }
    return data;
  }

  acceptBatch(v, batch, expectedId, refreshRegistration = false) {
    v.signal.throwIfAborted();
    if (batch.bu !== v.library.bu || batch.library !== v.library.id || batch.batchId !== expectedId || !Array.isArray(batch.files)
        || batch.files.some(f => typeof f.targetPath !== "string" || !f.targetPath.startsWith(v.library.folder + "/")
          || f.targetPath.split("/").some(part => !part || part === "." || part === "..")))
      throw new Error("選択中のライブラリと受付内容が一致しません。状況を再読み込みしてください。");
    if (v.batch?.batchId !== expectedId) v.dismissedBatchId = "";
    if (v.batch?.batchId !== expectedId || !batch.files.some(f => f.fileId === v.confirming && f.status === "failed" && f.canExclude))
      v.confirming = "";
    v.batch = batch;
    if (batch.state !== "closed" && (batch.state !== "awaiting_confirmation" || batch.files.some(f => f.status !== "uploaded" && f.status !== "excluded")))
      v.memory.seenActive.add(batch.batchId);
    const uploadedCount = batch.files.filter(f => f.status === "uploaded").length;
    const proposal = v.memory.proposal;
    if (proposal?.batchId === batch.batchId) {
      v.memory.seenActive.add(batch.batchId);
      for (const row of proposal.rows) v.sources.set(row.fileId, row.file);
      proposal.onAccepted();
      v.memory.proposal = null;
    }
    for (const f of batch.files) {
      if (terminal(f)) { v.sources.delete(f.fileId); v.errors.delete(f.fileId); }
    }
    const summary = { ...batch, fileCount: batch.files.length, uploadedCount };
    v.history = [summary, ...v.history.filter(b => b.batchId !== batch.batchId)];
    const canRegister = v.limits.registrationEnabled && (batch.mode === "add" || v.limits.mutationEnabled) && batch.state === "awaiting_confirmation"
      && uploadedCount > 0 && batch.files.every(terminal);
    let registrationRefresh = null;
    if (!canRegister || v.registration?.batch.batchId !== expectedId) {
      v.registration?.close();
      v.registration = null;
      if (canRegister) {
        v.registration = new MaterialRegistration(batch, v.limits.registrationBackground, v.signal, (path, options) =>
          this.request(v, path, options, batch.mode === "replace" && v.limits.mutationEnabled && !options.method ? {existing_only:"true"} : {}, "通信が途切れました。登録状況を確認してください。"), () => {
            const st = v.registration?.receipt?.state;
            if (st && st !== "completed") v.memory.seenActive.add(batch.batchId);
            if (!v.initializing) this.render();
          }, receipt => {
            if (batch.mode === "add" && this.view === v && v.batch?.batchId === receipt.batchId) this.onSettled(v.library, receipt.files);
          });
        registrationRefresh = v.registration.refresh();
      }
    } else if (refreshRegistration) registrationRefresh = v.registration.refresh();
    return registrationRefresh;
  }

  async readBatch(v, id, refreshRegistration = false, { awaitRegistration = false } = {}) {
    const refresh = this.acceptBatch(v, await this.request(v, "/" + encodeURIComponent(id)), id, refreshRegistration);
    if (awaitRegistration && refresh) await refresh;
  }

  async withStatus(v, fn) {
    if (!v || v.busy || v.signal.aborted) return;
    v.busy = true;
    v.error = "";
    this.render();
    try { await fn(); }
    catch (e) { if (!v.signal.aborted) v.error = e.message; }
    finally {
      v.busy = false; v.activeFile = ""; v.preparing = "";
      if (!v.signal.aborted) {
        this.render();
        if (v.storedIn) { this.onStored(v.library, v.storedIn); v.storedIn = ""; }
      }
    }
  }

  async history(v = this.view, selectedId = "", { silent = false } = {}) {
    if (!v || v.signal.aborted) return;
    const run = async () => {
      v.historyReady = false;
      if (selectedId && selectedId !== v.batch?.batchId) {
        v.dismissedBatchId = "";
        v.registration?.close(); v.registration = null; v.batch = null;
        if (!silent) this.render();
      }
      if (!selectedId) {
        const page = await this.request(v);
        v.history = page.batches.filter(b => b.bu === v.library.bu && b.library === v.library.id);
        v.nextPageToken = page.nextPageToken || "";
      }
      const id = selectedId || v.batch?.batchId || v.history[0]?.batchId;
      if (id) await this.readBatch(v, id, true, { awaitRegistration: silent });
      else { v.registration?.close(); v.registration = null; v.batch = null; }
      v.historyReady = true;
    };
    if (!silent) {
      await this.withStatus(v, run);
      return;
    }
    v.initializing = true;
    v.error = "";
    try { await run(); }
    catch (e) { if (!v.signal.aborted) v.error = e.message; }
    finally {
      v.initializing = false;
      if (!v.signal.aborted) this.render();
    }
  }

  async older() {
    const v = this.view;
    if (!v?.nextPageToken) return;
    await this.withStatus(v, async () => {
      const page = await this.request(v, "", {}, {page_token:v.nextPageToken});
      const known = new Set(v.history.map(item => item.batchId));
      v.history.push(...page.batches.filter(item => item.bu === v.library.bu && item.library === v.library.id && !known.has(item.batchId)));
      v.nextPageToken = page.nextPageToken || "";
    });
  }

  async start(mode, prefix, selections, onAccepted) {
    const v = this.view;
    if (!v?.historyReady || !selections.length) return;
    await this.withStatus(v, async () => {
      if (selections.length > v.limits.maxFiles) throw new Error("一度に選べるのは " + v.limits.maxFiles + " 件までです。");
      const tooLarge = selections.find(s => s.file.size > v.limits.maxFileBytes);
      if (tooLarge) throw new Error(tooLarge.file.name + " はファイルサイズの上限を超えています。");
      // Reuse the same idempotency keys if the receipt was lost during creation.
      const old = v.memory.proposal;
      const same = old && old.mode === mode && old.prefix === prefix && old.rows.length === selections.length &&
        old.rows.every((s, i) => s.file === selections[i].file && s.relativePath === selections[i].relativePath &&
          JSON.stringify(s.old) === JSON.stringify(selections[i].old));
      if (!same) {
        const rows = [];
        for (const s of selections) {
          v.preparing = s.relativePath; this.render();
          const sha256 = await fingerprint(s.file);
          v.signal.throwIfAborted();
          rows.push({ ...s, fileId: crypto.randomUUID(), sha256 });
        }
        v.memory.proposal = { batchId: crypto.randomUUID(), prefix, mode, rows, onAccepted };
      }
      const { batchId, rows } = v.memory.proposal;
      const files = rows.map(({ fileId, relativePath, sha256, old, file }) => ({
        fileId, relativePath, sha256, size: file.size, ...(old ? {old} : {}) }));
      v.preparing = "アップロードを受け付けています…"; this.render();
      const batch = await this.request(v, "", { method: "POST", headers: {"Content-Type":"application/json"},
        body: JSON.stringify({ batchId, prefix, mode, files }) });
      this.acceptBatch(v, batch, batchId);
      v.preparing = "";
      this.render();
      for (const f of batch.files) {
        v.signal.throwIfAborted();
        if (!terminal(f)) await this.sendFile(v, f);
      }
    });
  }

  async sendFile(v, f) {
    const id = v.batch.batchId;
    const file = v.sources.get(f.fileId);
    const current = v.batch.files.find(item => item.fileId === f.fileId);
    if (!file || !current || terminal(current)) return;
    v.activeFile = f.fileId;
    v.errors.delete(f.fileId);
    this.render();
    try {
      const path = "/" + encodeURIComponent(id) + "/files/" + encodeURIComponent(f.fileId);
      this.acceptBatch(v, await this.transfer(v, path, f, file), id);
    } catch (e) {
      v.signal.throwIfAborted();
      v.errors.set(f.fileId, e.message);
      // The server might already have saved the bytes despite a lost response.
      await this.readBatch(v, id);
    } finally {
      v.activeFile = "";
      if (v.batch.mode === "add" && v.batch.files.some(row => row.fileId === f.fileId && row.status === "uploaded"))
        v.storedIn = v.batch.prefix;
      if (!v.signal.aborted) this.render();
    }
  }

  async transfer(v, path, f, file) {
    v.signal.throwIfAborted();
    const xhr = new XMLHttpRequest();
    const abort = () => xhr.abort();
    const idleTimeout = 120_000;
    const receiptTimeout = 120_000;
    let timer, lastLoaded = 0;
    const armTimer = delay => {
      clearTimeout(timer);
      timer = setTimeout(abort, delay);
    };
    xhr.open("PUT", uploadUrl(v, path));
    xhr.responseType = "json";
    xhr.setRequestHeader("Accept", "application/json");
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.upload.onprogress = event => {
      if (event.loaded > lastLoaded) {
        lastLoaded = event.loaded;
        armTimer(idleTimeout);
      }
      if (!v.signal.aborted && event.lengthComputable && event.total > 0 && v.activeFile === f.fileId) {
        this.onTransfer(f.fileId, event.loaded, event.total);
      }
    };
    // Storage validation and the receipt write can continue after the browser sends the last byte.
    xhr.upload.onload = () => armTimer(receiptTimeout);
    v.signal.addEventListener("abort", abort, {once:true});
    try {
      await new Promise((resolve, reject) => {
        xhr.onload = resolve;
        xhr.onabort = xhr.onerror = xhr.ontimeout = () => reject(new Error(networkMessage));
        armTimer(idleTimeout);
        xhr.send(file);
      });
      return this.response(v, xhr.status, xhr.response);
    } finally {
      clearTimeout(timer);
      xhr.upload.onload = xhr.upload.onprogress = null;
      v.signal.removeEventListener("abort", abort);
    }
  }

  async stageCorrection(operationId, row, file) {
    const v = this.view;
    if (!v || v.signal.aborted || !row.currentOld) throw new Error("受付を開き直して修正版を選んでください。");
    const old = row.currentOld, sha256 = await fingerprint(file);
    const key = await fingerprint(new Blob([JSON.stringify([operationId, row.fileId, row.recoveryToken, file.name, sha256])]));
    const batchId = correctionUuid(key.slice(0, 32)), uploadFileId = correctionUuid(key.slice(32));
    const prefix = old.path.slice(0, old.path.lastIndexOf("/"));
    const targetPath = row.newPath;
    const item = {fileId: uploadFileId, relativePath: targetPath.slice(targetPath.lastIndexOf("/") + 1), size: file.size, sha256, old};
    const validate = batch => {
      const registered = batch.files?.[0];
      if (batch.batchId !== batchId || batch.library !== v.library.id || batch.bu !== v.library.bu
          || batch.mode !== "replace" || batch.prefix !== prefix || batch.files?.length !== 1
          || registered.fileId !== uploadFileId || registered.relativePath !== item.relativePath || registered.targetPath !== targetPath
          || registered.sha256 !== sha256 || registered.size !== file.size || registered.old?.path !== old.path
          || registered.old.docId !== old.docId || registered.old.generation !== old.generation)
        throw new Error("この受付と修正版の登録内容が一致しません。状況を再読み込みしてください。");
      return registered;
    };
    const batch = await this.request(v, "", {method: "POST", headers: {"Content-Type":"application/json"},
      body: JSON.stringify({batchId, mode: "replace", prefix, files: [item]})});
    let stored = validate(batch);
    if (stored.status !== "uploaded") {
      stored = validate(await this.transfer(v, `/${batchId}/files/${uploadFileId}`, item, file));
      if (stored.status !== "uploaded") throw new Error("修正版を保存できませんでした。同じファイルでもう一度お試しください。");
    }
    return {batchId, uploadFileId};
  }

  async resume(fileId, replacement) {
    const v = this.view, id = v?.batch?.batchId;
    if (!id || !v.historyReady) return;
    await this.withStatus(v, async () => {
      await this.readBatch(v, id);
      const f = v.batch.files.find(row => row.fileId === fileId);
      if (!f || terminal(f)) return;
      if (replacement) {
        if (replacement.size !== f.size || await fingerprint(replacement) !== f.sha256) {
          v.errors.set(fileId, "最初に選んだファイルと内容が異なります。同じファイルを選んでください。");
          return;
        }
        v.signal.throwIfAborted();
        v.sources.set(fileId, replacement);
      }
      await this.sendFile(v, f);
    });
  }

  confirmExclusion(fileId) {
    const v = this.view;
    if (!v?.historyReady || v.busy) return;
    if (fileId && !v.batch?.files.some(f => f.fileId === fileId && f.status === "failed" && f.canExclude === true)) return;
    v.confirming = fileId;
    this.render();
  }

  async exclude(fileId) {
    const v = this.view, id = v?.batch?.batchId;
    if (!id || !v.historyReady || v.confirming !== fileId) return;
    await this.withStatus(v, async () => {
      await this.readBatch(v, id);
      if (!v.batch.files.some(f => f.fileId === fileId && f.status === "failed" && f.canExclude === true)) return;
      const path = "/" + encodeURIComponent(id) + "/files/" + encodeURIComponent(fileId) + "/exclude";
      try {
        this.acceptBatch(v, await this.request(v, path, {method:"POST"}), id);
      } catch (err) {
        v.signal.throwIfAborted();
        await this.readBatch(v, id);
        if (!v.batch.files.some(f => f.fileId === fileId && f.status === "excluded")) throw err;
      }
    });
  }

  dismissCompleted() {
    const v = this.view;
    if (!v?.batch) return;
    v.dismissedBatchId = v.batch.batchId;
    v.memory.seenActive.delete(v.batch.batchId);
    this.render();
  }

  markup() {
    const v = this.view;
    if (!v || v.initializing) return "";
    const b = v.batch, disabled = v.busy ? "disabled" : "";
    const regState = v.registration?.receipt?.state;
    const isCompleted = Boolean(b && regState === "completed");
    const isClosed = Boolean(b && b.state === "closed");
    if ((isCompleted || isClosed) && !v.error && !v.preparing && !v.busy && (v.dismissedBatchId === b.batchId || !v.memory.seenActive.has(b.batchId))) return "";
    if (!b && !v.error && !v.preparing && !v.busy) return "";
    const hasContent = Boolean(b || v.error || v.preparing || v.busy);
    if (!hasContent) return "";
    const status = v.preparing === "アップロードを受け付けています…" ? v.preparing :
      v.preparing ? "ファイルの内容を確認しています　" + v.preparing : "";
    const canDismiss = Boolean(b && b.mode === "add" && regState === "completed" && !v.busy);
    return `<section class="materialUploads${regState === "completed" ? " is-completed" : ""}" aria-label="アップロード・RAG登録状況">
      <div class="materialUploadHeader">
        ${b ? this.stepperMarkup(b, b.state === "awaiting_confirmation" && b.files.some(f => f.status === "uploaded"), regState) : `<h4>アップロード・RAG登録状況</h4>`}
        <div class="materialUploadHeaderTools">
          <button type="button" class="linkButton" data-material-upload-refresh ${disabled}>更新</button>
          ${canDismiss ? `<button type="button" class="materialDetailClose" data-material-upload-dismiss aria-label="完了通知を閉じる">✕</button>` : ""}
        </div>
      </div>
      ${v.error ? `<p class="materialBrowserError" role="alert">${h(v.error)}</p>` : ""}
      ${status ? `<p class="materialBrowserFeedback" role="status"><i class="loadingSpinner" aria-hidden="true"></i>${h(status)}</p>` : ""}
      ${b ? this.receiptMarkup(v, b) : `<p class="materialHelp">${v.busy ? "状況を確認しています…" : "状況を再読み込みしてください。"}</p>`}</section>`;
  }

  stepperMarkup(b, waiting, regState) {
    if (b.mode === "replace") return `<h4>差し替え状況</h4>`;
    const step1Done = waiting;
    const step2Failed = waiting && regState === "failed";
    const step2Active = waiting && regState && regState !== "completed" && !step2Failed;
    const step2Done = regState === "completed";
    const step3Done = regState === "completed";
    const cls = (done, active, err = false) => done ? "done" : err ? "error" : active ? "active" : "pending";
    return `<ol class="materialStepper" aria-label="登録ステップ">
      <li class="materialStep ${cls(step1Done, !step1Done)}"><span class="materialStepNum">${step1Done ? "✓" : "1"}</span><span>Cloud Storage保存</span></li>
      <li class="materialStepArrow" aria-hidden="true">›</li>
      <li class="materialStep ${cls(step2Done, step2Active, step2Failed)}"><span class="materialStepNum">${step2Done ? "✓" : step2Failed ? "!" : "2"}</span><span>確認・RAG登録</span></li>
      <li class="materialStepArrow" aria-hidden="true">›</li>
      <li class="materialStep ${cls(step3Done, false)}"><span class="materialStepNum">${step3Done ? "✓" : "3"}</span><span>完了</span></li>
    </ol>`;
  }

  receiptMarkup(v, b) {
    if (b.mode === "replace" && !v.limits.mutationEnabled) {
      return `<article data-material-batch="${h(b.batchId)}"><strong>差し替え用の新版　${h(b.prefix)}/</strong><p>現在、差し替え機能は休止しています。</p></article>`;
    }
    const count = b.files.filter(f => f.status === "uploaded").length;
    const excluded = b.files.filter(f => f.status === "excluded").length;
    const included = b.files.length - excluded;
    const waiting = b.state === "awaiting_confirmation" && count > 0 && count === included;
    const registered = v.registration;
    const cutover = waiting && b.mode === "replace" && v.limits.mutationEnabled;
    const legacy = registered && !(cutover && registered.receipt?.state === "not_started");
    const regActive = legacy && registered.receipt?.state && registered.receipt.state !== "not_started";
    return `<article class="materialReceiptCard" data-material-batch="${h(b.batchId)}">
      ${!waiting ? `<div class="materialReceiptHead"><p class="materialCount" role="status">${included ? `${count} / ${included} 件をCloud Storageへ保存中` : "対象 0 件"}${excluded ? `（除外 ${excluded} 件）` : ""}</p>${included ? `<progress value="${count}" max="${included}" aria-label="アップロード済みのファイル数"></progress>` : ""}</div>` : ""}
      <ul class="materialUploadList">${b.files.map(f => this.itemMarkup(v, f, regActive)).join("")}</ul>
      ${waiting ? legacy ? registered.markup(v.busy || !v.historyReady) : cutover ? this.replacementAction(b, v.busy || !v.historyReady) : `<div data-material-await-rag role="status"><strong>${count}件のアップロードが完了しました</strong><p>この環境では現在、RAG検索への登録を受け付けていません。</p></div>` : ""}
      ${b.state === "closed" && !included ? '<p data-material-closed role="status">すべてのファイルを除外したため、この受付を終了しました。</p>' : ""}</article>`;
  }

  itemMarkup(v, f, regActive = false) {
    const sent = f.status === "uploaded", sending = v.activeFile === f.fileId, held = v.sources.has(f.fileId);
    const error = v.errors.get(f.fileId) || f.error;
    const text = sent ? "Cloud Storage保存済み" : f.status === "excluded" ? "今回の対象から除外" : sending ? "アップロード中…" : error || f.status === "failed" ? "未完了" : "待機中";
    const disabled = v.busy || !v.historyReady ? "disabled" : "";
    let action = "";
    if (!terminal(f) && !sending) {
      action = held ? `<button type="button" class="ghostButton" data-material-upload-retry="${h(f.fileId)}" ${disabled}>再送する</button>` :
        `<label class="materialPickerButton">同じファイルを選んで再開<input type="file" class="srOnly" data-material-reselect="${h(f.fileId)}" ${disabled}></label>`;
    }
    if (f.status === "failed" && f.canExclude === true) {
      if (v.confirming === f.fileId) {
        action = `<div class="materialExcludeConfirm" role="group" aria-label="除外の確認"><p>このファイルを今回の登録から外しますか？ ファイル自体はそのまま残ります。</p>
          <button type="button" class="ghostButton" data-material-exclude-cancel ${disabled}>キャンセル</button>
          <button type="button" class="primaryButton" data-material-exclude-confirm="${h(f.fileId)}" ${disabled}>対象から外す</button></div>`;
      } else {
        action += `<button type="button" class="linkButton" data-material-exclude="${h(f.fileId)}" ${disabled}>対象から外す</button>`;
      }
    }
    const regHtml = v.registration?.fileMarkup(f) || "";
    const showUploadText = !(sent && regActive && regHtml);
    return `<li data-material-batch-item="${h(f.fileId)}" data-upload-status="${h(sent ? "uploaded" : sending ? "sending" : f.status)}">
      <div class="materialUploadFileMain"><strong>${h(f.relativePath)}</strong><small data-material-target-path>${h(f.targetPath)}</small>${f.old && f.old.path !== f.targetPath ? `<small>旧資料　${h(f.old.path)}</small>` : ""}${error && !sent ? `<small class="materialBrowserError">${h(error)}</small>` : ""}</div>
      <div class="materialUploadFileState">${showUploadText ? `<span ${sending ? "data-material-transfer-text" : ""}>${text}</span>` : ""}${regHtml}${action}</div></li>`;
  }
}
