import { escapeHtml as h } from "../components/dom.js";
import { MaterialRegistration, checkingFile, failureHeading, recoveryDetail, registrationFileLabel } from "./materialRegistration.js";
import { dispatchDisplay } from "./materialDispatch.js";
import { fileStatus, restorationLabels } from "./materialMutations.js";

const statuses = { registered: "登録済み", waiting: "RAG反映中…", eligible: "未登録", failed: "未登録", review: "未登録" };
const historyStates = {preparing:"RAG登録準備中", importing:"RAGへ登録中…", verifying:"RAG反映を確認中…", completed:"登録完了", failed:"要確認"};
const progressLabels = { queued: "準備中", importing: "RAGへ登録中…", verifying: "RAG反映を確認中…", verified: "登録完了", failed: "登録エラー" };

export function fileTypeBadge(name = "") {
  const ext = (String(name).split(".").pop() || "").toLowerCase();
  const map = {
    pdf: { cls: "is-pdf", label: "PDF" },
    xlsx: { cls: "is-xlsx", label: "XLSX" },
    xls: { cls: "is-xlsx", label: "XLS" },
    pptx: { cls: "is-pptx", label: "PPTX" },
    ppt: { cls: "is-pptx", label: "PPT" },
    docx: { cls: "is-docx", label: "DOCX" },
    doc: { cls: "is-docx", label: "DOC" },
    txt: { cls: "is-txt", label: "TXT" },
  };
  const info = map[ext] || { cls: "is-other", label: "FILE" };
  return `<span class="materialFileType ${info.cls}" aria-hidden="true">${info.label}</span>`;
}

export function isLegacyRegistered(file) {
  const ids = Array.isArray(file.docIds) ? file.docIds : file.documentId ? [file.documentId] : [];
  return file.registrationStatus === "review" && file.reasonCode === "unknown_generation" &&
    Boolean(file.documentId) && ids.length === 1 && ids[0] === file.documentId;
}

export function isRegisteredDisplay(file) {
  return !file.statusOutdated && !file.mutationAction &&
    (file.registrationStatus === "registered" || isLegacyRegistered(file));
}

export function isAttentionFile(file) {
  return !file.statusOutdated && !file.mutationAction && !isLegacyRegistered(file) &&
    (file.registrationStatus === "failed" || file.registrationStatus === "review");
}

function button(attr, text, disabled, primary = false) {
  return `<button type="button" class="${primary ? "primaryButton" : "ghostButton"}" ${attr} ${disabled ? "disabled" : ""}>${h(text)}</button>`;
}

export class MaterialOriginals {
  constructor(library, limits, signal, render, clearAccess, reloadFolder) {
    this.library = library;
    this.limits = limits;
    this.render = render;
    this.clearAccess = clearAccess;
    this.reloadFolder = reloadFolder;
    this.controller = new AbortController();
    this.signal = AbortSignal.any([signal, this.controller.signal]);
    this.selected = new Map();
    this.history = [];
    this.proposal = null;
    this.progress = null;
    this.prefix = "";
    this.error = "";
    this.busy = false;
    this.reading = false;
    this.historyEpoch = 0;
    this.nextPageToken = "";
    this.sessionBatches = new Set();
    this.dismissedReceiptId = "";
  }

  close() { this.controller.abort(); this.progress?.close(); }

  async request(path, options = {}, params = {}) {
    const url = "/api/admin/materials/" + encodeURIComponent(this.library.id) + path + "?" +
      new URLSearchParams({ ...params, bu: this.library.bu });
    const response = await fetch(url, { ...options, credentials: "same-origin", cache: "no-store",
      headers: { Accept: "application/json", ...options.headers },
      signal: AbortSignal.any([this.signal, ...(options.signal ? [options.signal] : []), AbortSignal.timeout(120000)]) });
    const data = await response.json().catch(() => null);
    this.signal.throwIfAborted();
    if ([401, 403].includes(response.status)) { this.clearAccess(); throw new Error("資料管理の権限を確認してください。"); }
    if (!response.ok || !data) {
      const error = new Error(typeof data?.detail === "string" ? data.detail : "受付を確認できませんでした。もう一度お試しください。");
      error.status = response.status;
      throw error;
    }
    return data;
  }

  validPath(path) {
    return typeof path === "string" && path.startsWith(this.library.folder + "/") &&
      path.split("/").every(part => part && part !== "." && part !== "..");
  }

  eligible(file, { anyFolder = false } = {}) {
    return this.limits.canRegister !== false && !file.statusOutdated && !file.mutationAction && file.registrationStatus === "eligible" && this.validPath(file.path) &&
      (anyFolder || file.path.slice(0, file.path.lastIndexOf("/")) === this.prefix) && typeof file.generation === "string" && /^\d+$/.test(file.generation);
  }

  folder(prefix) {
    if (prefix !== this.prefix) { this.prefix = prefix; this.selected.clear(); this.proposal = null; }
  }

  reconcile(files, { anyFolder = false } = {}) {
    const current = new Map(files.map(f => [f.path, f]));
    for (const [path, generation] of this.selected) {
      const file = current.get(path);
      if (!file || !this.eligible(file, { anyFolder }) || generation !== file.generation) {
        this.selected.delete(path);
        this.proposal = null;
      }
    }
  }

  toggle(file, checked, { anyFolder = false } = {}) {
    if (this.busy || this.proposal || !file || !this.eligible(file, { anyFolder })) return;
    if (checked && this.selected.size < this.limits.maxFiles) this.selected.set(file.path, file.generation);
    else this.selected.delete(file.path);
    this.render();
  }

  review() {
    if (this.busy || !this.selected.size || this.proposal) return;
    this.error = "";
    this.proposal = { batchId: crypto.randomUUID(), files: [...this.selected].map(([path, generation]) => ({path, generation})) };
    this.render();
  }

  async submit() {
    const proposal = this.proposal;
    if (this.busy || !proposal) return;
    // A slow read of older receipts must not delay a new, independently scoped instruction.
    this.historyEpoch++; this.reading = false;
    this.busy = true; this.error = ""; this.render();
    try {
      let record;
      try {
        record = await this.request("/original-registrations", {method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({confirmed: true, ...proposal})});
      } catch (error) {
        this.signal.throwIfAborted();
        if (error.status === 409) {
          this.selected.clear(); this.proposal = null;
          this.reloadFolder(proposal.files);
          throw error;
        }
        // Consent may already be durable. Read the same receipt before offering another submit.
        try { record = await this.readReceipt(proposal.batchId); }
        catch { throw error; }
      }
      this.signal.throwIfAborted();
      this.sessionBatches.add(proposal.batchId);
      this.dismissedReceiptId = "";
      this.attach(record, proposal.batchId, proposal.files);
      this.selected.clear(); this.proposal = null;
      this.render();
      if (!this.limits.registrationBackground) void this.progress.run("resume");
    } catch (e) { if (!this.signal.aborted) this.error = e.message; }
    finally { this.busy = false; if (!this.signal.aborted) this.render(); }
  }

  readReceipt(id) { return this.request("/uploads/" + encodeURIComponent(id) + "/registration"); }

  attach(receipt, id, expected) {
    if (!receipt || receipt.kind !== "existing_originals" || receipt.batchId !== id || receipt.library !== this.library.id || receipt.bu !== this.library.bu ||
        !Array.isArray(receipt.files) || !receipt.files.length || receipt.state === "not_started" ||
        receipt.files.some(f => !this.validPath(f.path) || typeof f.generation !== "string" || !/^\d+$/.test(f.generation) || !f.fileId) ||
        new Set(receipt.files.map(f => f.path)).size !== receipt.files.length)
      throw new Error("登録先または原本を特定できません。受付を開き直してください。");
    const byPath = new Map(receipt.files.map(file => [file.path, file.generation]));
    if (expected && (expected.length !== byPath.size || expected.some(f => byPath.get(f.path) !== f.generation)))
      throw new Error("確認した原本と受付内容が一致しません。受付履歴を確認してください。");

    const batch = {...receipt, mode: "existing", files:receipt.files.map(f => ({...f, targetPath:f.path}))};
    const progress = new MaterialRegistration(batch, this.limits.registrationBackground, this.signal,
      (path, options) => this.request("/uploads" + path, options), () => this.render(), settled => this.reloadFolder(settled.files));
    try { progress.accept(receipt); }
    catch (e) { progress.close(); throw e; }
    this.progress?.close();
    this.progress = progress;
    if (receipt.state !== "completed") this.sessionBatches.add(id);
    if (!this.history.some(row => row.batchId === id)) this.history.unshift({batchId:id, state:receipt.state,
      fileCount:receipt.files.length, firstFilename:receipt.files[0].path.split("/").pop()});
    progress.watch();
  }

  async loadHistory(id = "", more = false) {
    if (this.busy || this.reading || this.progress?.busy || this.signal.aborted || (more && !this.nextPageToken)) return;
    const epoch = ++this.historyEpoch;
    this.reading = true; this.error = "";
    if (id && this.progress?.batch.batchId !== id) { this.progress?.close(); this.progress = null; }
    this.render();
    try {
      if (!id) {
        const page = await this.request("/original-registrations", {}, more ? {page_token:this.nextPageToken} : {});
        if (this.historyEpoch !== epoch) return;
        if (!Array.isArray(page.receipts)) throw new Error("受付履歴を取得できませんでした。");
        const selected = this.history.filter(row => row.batchId === this.progress?.batch.batchId);
        const list = more ? [...this.history, ...page.receipts] : [...page.receipts, ...selected.filter(row => !page.receipts.some(r => r.batchId === row.batchId))];
        this.history = [...new Map(list.filter(r => typeof r.batchId === "string" &&
          (!r.library || r.library === this.library.id) && (!r.bu || r.bu === this.library.bu)).map(r => [r.batchId, r])).values()];
        this.nextPageToken = page.nextPageToken || "";
      }
      const next = id || this.progress?.batch.batchId || this.history[0]?.batchId;
      if (next && (!more || !this.progress)) {
        if (this.progress?.batch.batchId === next) await this.progress.refresh();
        else {
          const record = await this.readReceipt(next);
          if (this.historyEpoch === epoch) this.attach(record, next);
        }
      }
    } catch (e) { if (!this.signal.aborted && this.historyEpoch === epoch) this.error = e.message; }
    finally { if (!this.signal.aborted && this.historyEpoch === epoch) { this.reading = false; this.render(); } }
  }

  row(file, sizeLabel, editMode = false, editChecked = false, canMutate = false, folderChipHtml = "", { anyFolder = false } = {}) {
    const status = Object.hasOwn(statuses, file.registrationStatus) ? file.registrationStatus : "review";
    const deleting = file.mutationAction === "delete";
    const progress = deleting && fileStatus({stage:file.mutationStage, status:file.mutationStatus});
    const restoreLabel = status === "registered" && file.reasonCode === "restoration_verified" ? "旧版に復元済み"
      : status === "waiting" && Object.hasOwn(restorationLabels, file.reasonCode) ? restorationLabels[file.reasonCode] : "";
    const legacy = !file.statusOutdated && !deleting && isLegacyRegistered(file);
    const attention = isAttentionFile(file);
    const eligible = this.eligible(file, { anyFolder });
    const checked = editMode ? (canMutate ? editChecked : this.selected.has(file.path)) : false;
    const disabled = !editMode || this.busy || this.proposal || (!canMutate && (!eligible || (!checked && this.selected.size >= this.limits.maxFiles))) || (canMutate && Boolean(deleting));
    let badgeHtml;
    if (file.statusOutdated) {
      badgeHtml = `<span class="materialBrowserTag" data-status="waiting">状態を再確認中</span>`;
    } else if (progress || restoreLabel) {
      badgeHtml = `<span class="materialBrowserTag" data-status="${status}">${h(progress || restoreLabel)}</span>`;
    } else if (status === "registered" || legacy) {
      badgeHtml = `<span class="materialBrowserTag" data-status="registered">登録済み</span>`;
    } else if (status === "waiting") {
      badgeHtml = `<span class="materialBrowserTag" data-status="waiting">RAG反映中…</span>`;
    } else if (attention) {
      badgeHtml = `<span class="materialBrowserTag" data-status="eligible">未登録</span><span class="materialBrowserTag" data-status="attention">要確認</span>`;
    } else {
      badgeHtml = `<span class="materialBrowserTag" data-status="eligible">未登録</span>`;
    }
    const rowAttr = file.statusOutdated ? "review" : legacy ? "registered" : status;
    const checkboxAttr = canMutate ? `data-material-edit-file="${h(file.path)}"` : `data-material-original="${h(file.path)}"`;
    const nameContent = editMode
      ? `<label class="originalFile${disabled ? " is-disabled" : ""}" title="${h(file.name)}"><input type="checkbox" ${checkboxAttr} ${checked ? "checked" : ""} ${disabled ? "disabled" : ""}>${fileTypeBadge(file.name)}<span class="originalFileName">${h(file.name)}</span></label>`
      : `<div class="materialFileLabel" title="${h(file.name)}">${fileTypeBadge(file.name)}<span class="originalFileName">${h(file.name)}</span></div>`;
    return `<tr class="${attention ? "is-attention" : ""}${checked ? " is-selected" : ""}" ${attention ? 'data-attention="true"' : ""} data-material-path="${h(file.path)}" data-material-original-status="${rowAttr}"><td class="materialNameCell">${nameContent}${folderChipHtml}</td>
      <td class="materialStatusCell"><div class="materialStatusRow">${badgeHtml}</div></td><td class="materialSizeCell">${sizeLabel}</td><td class="materialActionCell"><button type="button" class="materialDetailBtn" data-material-detail-open="${h(file.path)}">詳細</button></td></tr>`;
  }

  detailModalMarkup(file, folderPath, sizeLabel) {
    if (!file) return "";
    const status = Object.hasOwn(statuses, file.registrationStatus) ? file.registrationStatus : "review";
    const deleting = file.mutationAction === "delete";
    const progress = deleting && fileStatus({stage:file.mutationStage, status:file.mutationStatus});
    const restoreLabel = status === "registered" && file.reasonCode === "restoration_verified" ? "旧版に復元済み"
      : status === "waiting" && Object.hasOwn(restorationLabels, file.reasonCode) ? restorationLabels[file.reasonCode] : "";
    const legacy = !file.statusOutdated && !deleting && isLegacyRegistered(file);
    const attention = isAttentionFile(file);
    const ids = Array.isArray(file.docIds) ? file.docIds : file.documentId ? [file.documentId] : [];
    const reason = file.statusOutdated ? "最新の状態を自動で確認しています。"
      : file.reason || (status === "failed" ? "RAG登録時にエラーが発生しました。ファイルの内容を確認してください。" : status === "review" && !legacy ? "GCSバージョンとRAG検索登録の対応を確認できません。" : "");
    let badgeHtml;
    if (file.statusOutdated) badgeHtml = `<span class="materialBrowserTag" data-status="waiting">状態を再確認中</span>`;
    else if (progress || restoreLabel) badgeHtml = `<span class="materialBrowserTag" data-status="${status}">${h(progress || restoreLabel)}</span>`;
    else if (status === "registered" || legacy) badgeHtml = `<span class="materialBrowserTag" data-status="registered">登録済み</span>`;
    else if (status === "waiting") badgeHtml = `<span class="materialBrowserTag" data-status="waiting">RAG反映中…</span>`;
    else if (attention) badgeHtml = `<span class="materialBrowserTag" data-status="eligible">未登録</span><span class="materialBrowserTag" data-status="attention">要確認</span>`;
    else badgeHtml = `<span class="materialBrowserTag" data-status="eligible">未登録</span>`;

    const canOpenContent = file.sourceStatus !== "missing" && this.validPath(file.path);
    const canPreviewInline = /\.(pdf|txt)$/i.test(file.name || "");
    const contentBase = canOpenContent
      ? "/api/admin/materials/" + encodeURIComponent(this.library.id) + "/content?" + new URLSearchParams({ bu: this.library.bu, path: file.path }).toString()
      : "";
    const contentActions = canOpenContent
      ? `<div class="materialContentActions">
          ${canPreviewInline ? `<a class="primaryButton materialContentLink" href="${h(contentBase + "&download=false")}" target="_blank" rel="noopener noreferrer" data-material-preview-link>プレビュー</a>` : ""}
          <a class="${canPreviewInline ? "ghostButton" : "primaryButton"} materialContentLink" href="${h(contentBase + "&download=true")}" data-material-download-link>ダウンロード</a>
        </div>`
      : "";

    return `<div class="materialDetailBackdrop" data-material-detail-backdrop>
      <div class="materialDetailModal" role="dialog" aria-modal="true" aria-label="資料の詳細" data-material-detail-modal="${h(file.path)}">
        <div class="materialDetailHead">
          <h4>資料の詳細</h4>
          <button type="button" class="materialDetailClose" data-material-detail-close aria-label="閉じる">✕</button>
        </div>
        <div class="materialDetailBody">
          <dl class="materialDetailKv">
            <div class="materialDetailRow"><dt>RAG状態</dt><dd><div class="materialStatusRow">${badgeHtml}</div></dd></div>
            <div class="materialDetailRow"><dt>ファイル名</dt><dd>${h(file.name)}</dd></div>
            <div class="materialDetailRow"><dt>保存先</dt><dd>${h(folderPath)}/</dd></div>
            <div class="materialDetailRow"><dt>サイズ</dt><dd>${h(sizeLabel)}</dd></div>
            ${reason && !legacy ? `<div class="materialDetailRow"><dt>${status === "failed" ? "エラー詳細" : "確認内容"}</dt><dd><div class="materialDetailAlert">${h(reason)}</div></dd></div>` : ""}
            ${legacy ? `<div class="materialDetailRow"><dt>備考</dt><dd class="materialDetailNote">システム導入前に取り込まれた資料です（RAG検索は正常に利用できます）</dd></div>` : ""}
          </dl>
          ${contentActions}
          <details class="materialTechFold" data-material-detail="${h(file.path)}">
            <summary>管理情報（開発者向け）</summary>
            <div class="materialTechFoldBox">
              <div><strong>GCSバージョン：</strong><code>${file.sourceStatus === "missing" ? "現在このフォルダにありません" : h(file.generation || "未確認")}</code></div>
              ${deleting && file.approvedGeneration && (file.sourceStatus === "missing" || file.generation !== file.approvedGeneration) ? `<div><strong>削除対象のGCSバージョン：</strong><code>${h(file.approvedGeneration)}</code></div>` : ""}
              ${deleting && file.approvedDocumentId ? `<div><strong>削除対象のRAG文書ID：</strong><code>${h(file.approvedDocumentId)}</code></div>` : ""}
              ${file.restoreOldDocumentId ? `<div><strong>復元する旧版の文書ID：</strong><code>${h(file.restoreOldDocumentId)}</code></div>` : ""}
              ${file.restoreNewDocumentId ? `<div><strong>取り消す新版の文書ID：</strong><code>${h(file.restoreNewDocumentId)}</code></div>` : ""}
              ${file.previousDocumentId ? `<div><strong>旧版の文書ID：</strong><code>${h(file.previousDocumentId)}</code></div>` : ""}
              <div><strong>RAG文書ID：</strong>${ids.length ? ids.map(id => `<code>${h(id)}</code>`).join(" ") : "<code>未登録</code>"}</div>
            </div>
          </details>
        </div>
      </div>
    </div>`;
  }

  clearSelection() {
    if (this.busy || this.proposal || !this.selected.size) return;
    this.selected.clear();
    this.render();
  }

  dismissCompleted() {
    const r = this.progress?.receipt;
    if (!r || r.state !== "completed" || this.busy) return;
    this.dismissedReceiptId = r.batchId;
    this.render();
  }

  selectionMarkup() {
    if (!this.proposal) {
      if (!this.selected.size) return "";
      return `<div class="materialActions materialSelectionBar active">
        <strong>${this.selected.size}件の未登録ファイルを選択中</strong>
        <div class="materialSelectionBtns">${button("data-material-original-clear", "選択を解除", this.busy)}${button("data-material-original-review", "RAG検索に登録する", this.busy, true)}</div></div>`;
    }
    const rows = this.proposal.files;
    return `<section class="materialMutationConfirm" aria-label="保存済みファイルのRAG登録確認" data-original-preview>
      <h4>${rows.length}件をRAG検索に登録しますか？</h4><p>登録先：${h(this.library.bu === "lcs" ? "LCS" : "MisW")} ／ ${h(this.library.folder)}</p>
      <small class="materialDatastore">Datastore　${h(this.library.id)}</small>
      <ul>${rows.map(f => `<li>${h(f.path)}</li>`).join("")}</ul>
      <div class="materialActions">${button("data-material-original-cancel","選び直す",this.busy)}${button("data-material-original-confirm",this.busy ? "受け付けています…" : "登録を確定する",this.busy,true)}</div></section>`;
  }

  historyMarkup() {
    const r = this.progress?.receipt, progress = this.progress, busy = this.busy || this.reading || progress?.busy;
    const error = this.error || progress?.error;
    if (!r && !error) return "";
    if (r && r.state === "completed" && !error && (!this.sessionBatches.has(r.batchId) || this.dismissedReceiptId === r.batchId)) return "";
    const options = this.history.map(item => {
      const date = new Date(item.updatedAt);
      const time = Number.isFinite(date.getTime()) ? date.toLocaleString("ja-JP", {timeZone:"Asia/Tokyo"}) : "";
      const isCurrent = item.batchId === r?.batchId;
      const state = isCurrent ? (r.state === "failed" ? failureHeading(r) : historyStates[r.state]) : "";
      const label = [time, item.firstFilename, (item.fileCount ?? item.files?.length ?? "—") + "件", state].filter(Boolean).join(" · ");
      return `<option value="${h(item.batchId)}" ${item.batchId === r?.batchId ? "selected" : ""}>${h(label)}</option>`;
    }).join("");
    const files = r?.files || [], count = files.filter(f => f.status === "verified").length;
    const verify = r?.recoveryAction === "verify";
    const heading = r?.state === "failed" ? failureHeading(r)
      : r?.state === "completed" ? "RAG検索への登録が完了しました" : r?.observationOnly ? "現在の検索結果を確認しています" : "RAG検索への登録";
    const active = r && ["preparing","importing","verifying"].includes(r.state);
    const dispatch = active && !r.observationOnly && this.limits.registrationBackground ? dispatchDisplay(r.dispatch) : null;
    return `<section class="materialOriginalHistory" aria-label="既存原本の登録状況">
      <div class="materialUploadHeader"><h4>既存原本の登録状況</h4><div class="materialUploadHeaderTools">
        ${this.history.length > 1 ? `<label class="materialHistorySelect"><span>受付履歴</span><select data-original-history ${busy ? "disabled" : ""}>${options}</select></label>` : ""}
        ${this.nextPageToken ? button("data-original-older","以前の受付",busy) : ""}
        ${button("data-original-refresh","状況を再読み込み",busy)}
        ${r?.state === "completed" && !busy ? '<button type="button" class="materialDetailClose" data-original-dismiss aria-label="完了通知を閉じる">✕</button>' : ""}</div></div>
      ${error ? `<p class="materialBrowserError" data-original-error role="alert" tabindex="-1">${h(error)}</p>` : ""}
      ${r ? `<article class="materialReceiptCard" tabindex="-1" data-original-receipt="${h(r.batchId)}" data-registration-state="${h(r.state)}">
        <strong role="status">${heading}${count ? `　${count} / ${files.length} 件完了` : ""}</strong>
        ${dispatch && dispatch.state !== "running" ? `<p>${h(dispatch.title)}${dispatch.reason ? "　" + h(dispatch.reason) : ""}</p>` : ""}
        <ul class="materialUploadList">${files.map(f => `<li data-original-file="${h(f.path)}" data-rag-status="${h(f.status)}" ${checkingFile(f,r) ? "data-checking" : ""}><div><strong>${h(f.path)}</strong>
          <span>${h(registrationFileLabel(f, r, progressLabels))}</span>${f.error && (!f.recoveryNote || f.reasonCode === "identity_conflict") ? `<small class="materialBrowserError">${h(f.error)}</small>` : ""}${recoveryDetail(f)}</div></li>`).join("")}</ul>
        ${r.error && heading !== "登録状況の確認待ち" && heading !== "要確認" && !files.some(f => f.reasonCode === "manual_confirmation_required") ? `<p class="materialBrowserError">${h(r.error)}</p>` : ""}
        ${r.state === "failed" && r.retryable && !r.observationOnly ? button("data-original-retry",verify ? "登録状況を再確認" : "失敗したファイルだけ再試行",busy || Boolean(progress.error),true) : ""}
        ${active && !r.observationOnly && (!this.limits.registrationBackground || dispatch?.resume) ? button(`data-original-resume data-dispatch-token="${h(r.dispatch?.token || "")}"`, "この受付から再開",busy || Boolean(progress.error),true) : ""}</article>`
        : !error ? `<p class="materialHelp">${this.reading ? "受付履歴を確認しています…" : ""}</p>` : ""}</section>`;
  }
}
