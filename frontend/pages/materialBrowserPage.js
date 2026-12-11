import { escapeHtml as h } from "../components/dom.js";
import { bindDateRangeControl, renderDateRangeControl } from "../components/dateRangeControl.js";
import { MaterialMutations, deleteStageLabel, materialPathKey as targetKey } from "./materialMutations.js";
import { MaterialDirectoryStatus } from "./materialDirectoryStatus.js";
import { MaterialOriginals, fileTypeBadge, isRegisteredDisplay } from "./materialOriginals.js";
import { MaterialUploads } from "./materialUploads.js";

const API = "/api/admin/materials";
// Keep local file selections while navigating Monitor in the same document.
// Reloading the dashboard drops file handles, and no filenames are written to browser storage.
const draftsByDashboard = new WeakMap();
const extension = /\.(pdf|docx|pptx|xlsx|txt)$/i;
const utf8 = new TextEncoder();
const parentPath = path => path.slice(0, path.lastIndexOf("/"));
const PAGE_SIZE = 20;
const DELETE_PAGE_SIZE = 10;
const UPDATES_PAGE_SIZE = 8;
const newLibrary = () => ({
  prefix: "",
  filterQuery: "",
  filterStatus: "all",
  searchScope: "folder",
  librarySearch: { query: "", loading: false, error: "", files: [], total: 0, truncated: false, complete: true, seq: 0 },
  page: 1,
  editMode: false,
  editFiles: new Map(),
  editFolders: new Set(),
  drafts: new Map(),
  uploads: { sources: new Map(), proposal: null },
});
const baseName = path => path.split("/").pop();
const formatSize = size => size >= 1048576 ? (size / 1048576).toLocaleString("ja-JP", { maximumFractionDigits: 1 }) + " MB"
  : size >= 1024 ? Math.ceil(size / 1024) + " KB" : size + " B";
const byteLabel = size => Number.isSafeInteger(size) && size >= 0 ? formatSize(size) : "—";
const button = (attrs, text, cls = "ghostButton", disabled = false) =>
  `<button type="button" class="${cls}" ${attrs} ${disabled ? "disabled" : ""}>${h(text)}</button>`;
const busy = text => `<span class="materialBrowserFeedback" role="status"><i class="loadingSpinner" aria-hidden="true"></i>${h(text)}</span>`;
const warning = text => `<p class="materialBrowserError" role="alert">${h(text)}</p>`;
const jstDateTime = new Intl.DateTimeFormat("ja-JP", {
  timeZone: "Asia/Tokyo", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
});
function formatJstTime(iso) {
  const t = Date.parse(iso || "");
  return Number.isFinite(t) ? jstDateTime.format(t) : "—";
}
function formatElapsed(sec) {
  const total = Math.max(0, Math.floor(sec || 0));
  const m = String(Math.floor(total / 60)).padStart(2, "0");
  const s = String(total % 60).padStart(2, "0");
  return `経過 ${m}:${s}`;
}
function fileProblem(file, prefix, maxBytes, relPath = "") {
  const path = relPath || file.webkitRelativePath || file.name;
  if (!path || path.split("/").some(p => !p || p !== p.trim() || p.startsWith(".") || utf8.encode(p).length > 255
    || /[\\:*?"<>|\u0000-\u001f\u007f]/u.test(p))) return "フォルダ名とファイル名を確認してください。";
  if (utf8.encode(prefix + "/" + path).length > 1024) return "保存先のパスが長すぎます。フォルダ名やファイル名を短くしてください。";
  if (!file.size) return "空のファイルです。";
  if (!extension.test(file.name)) return "対象外のファイル形式です。";
  if (/\.txt$/i.test(file.name) && file.size > 2500000) return "TXT ファイルは 2.5 MB までです。";
  if (maxBytes && file.size > maxBytes) return "ファイルサイズの上限は " + formatSize(maxBytes) + " です。";
  return "";
}
const hasDraggedFiles = event =>
  Array.from(event.dataTransfer?.types || []).includes("Files") || Boolean(event.dataTransfer?.files?.length);
async function readEntryFiles(entry, prefix = "") {
  if (!entry) return [];
  if (entry.isFile) {
    return await new Promise(resolve => {
      entry.file(file => resolve([{ file, rel: prefix ? prefix + "/" + file.name : file.name }]), () => resolve([]));
    });
  }
  if (entry.isDirectory) {
    const reader = entry.createReader();
    const children = [];
    while (true) {
      const batch = await new Promise(resolve => reader.readEntries(resolve, () => resolve([])));
      if (!batch.length) break;
      children.push(...batch);
    }
    const nextPrefix = prefix ? prefix + "/" + entry.name : entry.name;
    const nested = [];
    for (const child of children) {
      nested.push(...await readEntryFiles(child, nextPrefix));
    }
    return nested;
  }
  return [];
}
async function extractDroppedFiles(dataTransfer) {
  const items = Array.from(dataTransfer?.items || []);
  const entries = items.map(item => typeof item.webkitGetAsEntry === "function" ? item.webkitGetAsEntry() : null).filter(Boolean);
  if (entries.length) {
    const results = [];
    for (const entry of entries) results.push(...await readEntryFiles(entry));
    if (results.length) return results;
  }
  return Array.from(dataTransfer?.files || []).map(file => ({ file, rel: file.webkitRelativePath || file.name }));
}
function pageRangeNumbers(currentPage, totalPages) {
  if (totalPages <= 7) return Array.from({ length: totalPages }, (_, i) => i + 1);
  const set = new Set([1, totalPages, currentPage - 1, currentPage, currentPage + 1].filter(p => p >= 1 && p <= totalPages));
  const sorted = [...set].sort((a, b) => a - b);
  const out = [];
  for (const p of sorted) {
    if (out.length && p - out[out.length - 1] > 1) out.push("…");
    out.push(p);
  }
  return out;
}
function pagerButtons(currentPage, totalPages, attrName) {
  if (totalPages <= 1) return "";
  return `<div class="materialPageBtns">
    <button type="button" class="materialPageBtn" ${attrName}="${currentPage - 1}" ${currentPage <= 1 ? "disabled" : ""}>‹ 前へ</button>
    ${pageRangeNumbers(currentPage, totalPages).map(p => p === "…"
      ? `<span class="materialPageEllipsis" aria-hidden="true">…</span>`
      : `<button type="button" class="materialPageBtn${p === currentPage ? " active" : ""}" ${attrName}="${p}" aria-current="${p === currentPage ? "page" : "false"}">${p}</button>`).join("")}
    <button type="button" class="materialPageBtn" ${attrName}="${currentPage + 1}" ${currentPage >= totalPages ? "disabled" : ""}>次へ ›</button></div>`;
}
const UPDATE_ACTION_LABEL = { add: "新規追加", register: "既存登録", delete: "削除", replace: "差し替え" };
const UPDATE_STATE_LABEL = { completed: "完了", running: "処理中", waiting: "RAG登録待ち", closed: "終了", failed: "要確認" };
const UPDATE_FILE_STATUS = {
  verified: "RAG登録済み", uploaded: "保存済み", deleted: "削除済み",
  completed: "完了", excluded: "除外", failed: "エラー", blocked: "対象外",
  pending: "待機中", running: "処理中", queued: "待機中", importing: "登録中", verifying: "確認中",
};

export class MaterialsPage {
  constructor(root, { signal, setLeaveGuard } = {}) {
    this.root = root;
    this.signal = signal;
    this.setLeaveGuard = setLeaveGuard;
    this.bu = "";
    this.library = null;
    this.libraries = [];
    this.states = draftsByDashboard.get(root) || new Map();
    draftsByDashboard.set(root, this.states);
    this.navigation = 0;
    this.navigationBusy = false;
    this.navigationError = "";
    this.listing = null;
    this.detailPath = "";
    this.deleteModal = null;
    this.deleteTimer = null;
    this.updatesModal = null;
    this.updatesDateControl = null;
    this.updatesRequestSeq = 0;
    this.updatesPopoverOpenOnPointerDown = false;
    this.deferredRenderPending = false;
    this.newFolderModal = null;
    this.searchTimer = null;
    this.searchController = null;
    this.flashNotice = "";
    this.uploadLimits = null;
    this.originalLimits = null;
    this.registrationReadOnlyReason = "";
    this.uploads = new MaterialUploads(this.signal, {
      render: () => this.render(), onAccessDenied: () => this.clearAccess(),
      // Legacy replacement creation is removed from the UI; keep hook empty for historical batch rendering.
      replacementAction: () => "",
      onTransfer: (fileId, loaded, total) => {
        const label = this.host.querySelector(`[data-material-batch-item="${CSS.escape(fileId)}"] [data-material-transfer-text]`);
        if (label) label.textContent = loaded < total
          ? "アップロード中　" + Math.floor(loaded / total * 100) + "%"
          : "転送済み・保存を確認しています…";
      },
      onSettled: (library, files) => this.refreshRegisteredFiles(library, files),
      onStored: (library, prefix) => {
        if (this.library === library && this.state()?.prefix === prefix) void this.openFolder(prefix, false, this.folderPages || 1);
      },
    });
  }

  load() {
    this.host = document.createElement("section");
    this.host.className = "materialBrowser";
    this.root.replaceChildren(this.host);
    this.host.addEventListener("click", e => this.click(e), { signal: this.signal });
    this.host.addEventListener("input", e => this.input(e), { signal: this.signal });
    this.host.addEventListener("compositionend", e => this.input(e), { signal: this.signal });
    this.host.addEventListener("change", e => this.change(e), { signal: this.signal });
    this.host.addEventListener("submit", e => this.submit(e), { signal: this.signal });
    this.dragDepth = 0;
    this.host.addEventListener("dragenter", e => this.onDragEnter(e), { signal: this.signal });
    this.host.addEventListener("dragover", e => this.onDragOver(e), { signal: this.signal });
    this.host.addEventListener("dragleave", e => this.onDragLeave(e), { signal: this.signal });
    this.host.addEventListener("drop", e => void this.onDrop(e), { signal: this.signal });
    this.signal.addEventListener("abort", () => {
      clearTimeout(this.listingTimer);
      clearTimeout(this.searchTimer);
      clearInterval(this.deleteTimer);
      this.deleteTimer = null;
      this.searchController?.abort();
      this.updatesDateControl?.destroy();
      this.updatesDateControl = null;
    }, { once: true });
    this.setLeaveGuard?.(() => {
      if (this.deleteModal?.executing) {
        return {
          dirty: true,
          phase: "deleting",
          message: "資料の削除を実行・確認中です。完了するまでこの画面を離れられません。",
        };
      }
      if (this.uploads.view?.busy) {
        return {
          dirty: true,
          phase: "saving",
          message: "資料をアップロード中です。完了するまでこの画面を離れられません。",
        };
      }
      return { dirty: false, phase: "idle" };
    });
    document.addEventListener("pointerdown", () => {
      this.updatesPopoverOpenOnPointerDown = Boolean(this.host?.querySelector("[data-range-popup]:popover-open"));
    }, { signal: this.signal, capture: true });
    document.addEventListener("visibilitychange", () => this.scheduleListingRetry(), { signal: this.signal });
    document.addEventListener("keydown", e => {
      if (e.key !== "Escape") return;
      if (this.deleteModal && !this.deleteModal.executing) {
        e.preventDefault(); this.closeDeleteModal();
      } else if (this.newFolderModal && !this.newFolderModal.busy) {
        e.preventDefault(); this.closeNewFolderModal();
      } else if (this.updatesModal) {
        if (this.host?.querySelector("[data-range-popup]:popover-open")) return;
        e.preventDefault(); this.closeUpdatesModal();
      } else if (this.detailPath) {
        e.preventDefault(); this.closeDetailModal();
      }
    }, { signal: this.signal });
    this.render();
  }

  clearAccess() {
    this.folderChecks?.close();
    clearTimeout(this.listingTimer);
    clearTimeout(this.searchTimer);
    this.searchController?.abort();
    this.listingRetry = null;
    this.navigationController?.abort();
    this.navigation++;
    this.uploads.close(); this.originals?.close(); this.originals = null; this.mutations?.close(); this.mutations = null;
    this.updatesDateControl?.destroy(); this.updatesDateControl = null;
    this.uploadLimits = null; this.originalLimits = null; this.states.clear();
    this.libraries = []; this.library = null; this.listing = null; this.detailPath = "";
    this.updatesDateControl?.destroy(); this.updatesDateControl = null;
    this.deleteModal = null; this.updatesModal = null; this.newFolderModal = null; this.flashNotice = "";
    this.navigationBusy = false;
    this.navigationError = "ログイン状態と資料管理の権限を確認してください。";
    this.render();
  }

  async get(endpoint, params, { body, signal = this.signal, preferDetail = false } = {}) {
    const response = await fetch(API + endpoint + "?" + new URLSearchParams(params), {
      credentials: "same-origin", cache: "no-store", signal: AbortSignal.any([this.signal, signal, AbortSignal.timeout(90000)]),
      headers: { Accept: "application/json", ...(body ? { "Content-Type": "application/json" } : {}) },
      ...(body ? { method: "POST", body: JSON.stringify(body) } : {}),
    });
    signal.throwIfAborted();
    if (!response.ok) {
      if ([401, 403].includes(response.status)) {
        this.clearAccess();
        throw new Error(this.navigationError);
      }
      let message = "フォルダの内容を取得できませんでした。";
      if (preferDetail) {
        const errData = await response.json().catch(() => null);
        if (typeof errData?.detail === "string" && errData.detail) message = errData.detail;
      }
      const error = new Error(message);
      error.status = response.status;
      throw error;
    }
    try { return await response.json(); }
    catch { throw new Error("ログイン状態を確認して、再読み込みしてください。"); }
  }

  navigationRequest() {
    this.navigationController?.abort();
    this.navigationController = new AbortController();
    return this.navigationController.signal;
  }

  state() { return this.states.get(this.library?.id); }
  currentDraft() {
    const state = this.state();
    if (!state.drafts.has(state.prefix)) state.drafts.set(state.prefix, []);
    return state.drafts.get(state.prefix);
  }
  canEditMode() {
    return !this.registrationReadOnlyReason && Boolean(this.uploadLimits?.mutationEnabled || this.originalLimits?.canRegister);
  }
  isNavigationLocked() {
    return Boolean(this.deleteModal?.executing || this.uploads.view?.busy);
  }

  async selectBu(bu) {
    if (this.isNavigationLocked()) return;
    this.folderChecks?.close();
    clearTimeout(this.listingTimer);
    clearTimeout(this.searchTimer);
    this.searchController?.abort();
    this.listingRetry = null;
    const signal = this.navigationRequest();
    const seq = ++this.navigation;
    this.uploads.close(); this.originals?.close(); this.originals = null; this.mutations?.close(); this.mutations = null;
    this.updatesDateControl?.destroy(); this.updatesDateControl = null;
    this.uploadLimits = null; this.originalLimits = null;
    Object.assign(this, {
      bu, library: null, libraries: [], listing: null, detailPath: "", deleteModal: null, updatesModal: null,
      newFolderModal: null, flashNotice: "", navigationBusy: true, navigationError: "", registrationReadOnlyReason: "",
    });
    this.render();
    try {
      const result = await this.get("/libraries", { bu }, { signal });
      if (seq === this.navigation) {
        this.libraries = result.libraries.filter(row => row.bu === bu);
        this.registrationReadOnlyReason = result.registrationReadOnlyReason || "";
        const validFileLimit = Number.isSafeInteger(result.maxFiles) && result.maxFiles > 0;
        if ((result.existingRegistrationEnabled === true || result.directoryStatusEnabled === true) && validFileLimit)
          this.originalLimits = {
            maxFiles: result.maxFiles, canRegister: result.existingRegistrationEnabled === true,
            registrationBackground: result.registrationBackground === true,
          };
        if (result.uploadEnabled === true && validFileLimit && Number.isSafeInteger(result.maxFileBytes) && result.maxFileBytes > 0)
          this.uploadLimits = {
            maxFileBytes: result.maxFileBytes, maxFiles: result.maxFiles, registrationEnabled: result.registrationEnabled === true,
            registrationBackground: result.registrationBackground === true, mutationEnabled: result.mutationEnabled === true,
            mutationBackground: result.mutationBackground === true,
          };
      }
    } catch (e) {
      if (seq === this.navigation) this.navigationError = e.message;
    } finally {
      if (seq === this.navigation) {
        this.navigationBusy = false;
        if (!this.navigationError && this.libraries.length) {
          this.selectLibrary(this.libraries[0].id);
        } else {
          this.render();
        }
      }
    }
  }

  selectLibrary(id) {
    if (this.isNavigationLocked()) return;
    const lib = this.libraries.find(row => row.id === id && row.bu === this.bu);
    if (!lib) return;
    if (this.library?.id === lib.id && this.library?.bu === this.bu) return;
    this.detailPath = "";
    this.deleteModal = null;
    this.newFolderModal = null;
    clearTimeout(this.searchTimer);
    this.searchController?.abort();
    this.flashNotice = "";
    this.mutations?.close(); this.mutations = null;
    this.library = lib;
    if (!this.states.has(id)) this.states.set(id, newLibrary());
    this.originals?.close();
    this.originals = this.originalLimits ? new MaterialOriginals(lib, this.originalLimits, this.signal,
      () => this.render(), () => this.clearAccess(), files => this.refreshRegisteredFiles(lib, files)) : null;
    const listing = this.openFolder(this.state().prefix || lib.folder);
    if (this.originalLimits?.canRegister) void this.originals.loadHistory();
    this.uploads.open(lib, this.uploadLimits, this.state().uploads);
    if (this.uploadLimits?.mutationEnabled) {
      this.mutations = new MaterialMutations(lib, this.uploadLimits.mutationBackground, this.signal,
        () => this.render(), () => this.clearAccess(), receipt => {
          const prefix = this.state()?.prefix;
          if (prefix && receipt.files.some(f => parentPath(f.path) === prefix || (f.newPath && parentPath(f.newPath) === prefix)))
            void this.openFolder(prefix, false, this.folderPages || 1);
        }, (operationId, row, file) => this.uploads.stageCorrection(operationId, row, file),
        changed => {
          this.refreshRegisteredFiles(lib, changed.flatMap(f => f.newPath && f.newPath !== f.path ? [f, { path: f.newPath }] : [f]));
        });
      void this.mutations.history();
    }
    return listing;
  }

  refreshRegisteredFiles(library, files) {
    const prefix = this.state()?.prefix;
    if (this.signal.aborted || this.library !== library || !prefix) return;
    this.folderChecks?.invalidate(files.filter(file => parentPath(file.path) === prefix));
  }

  reconcileEditSelection() {
    const state = this.state();
    if (!state) return;
    if (state.searchScope === "library") {
      const fileMap = new Map((state.librarySearch?.files || []).map(f => [f.path, f]));
      for (const path of [...state.editFiles.keys()]) {
        const current = fileMap.get(path);
        if (!current || current.mutationAction === "delete") state.editFiles.delete(path);
        else state.editFiles.set(path, current);
      }
      state.editFolders.clear();
      return;
    }
    if (!this.listing) return;
    const fileMap = new Map(this.listing.files.map(f => [f.path, f]));
    const folderSet = new Set(this.listing.folders.map(f => f.path));
    for (const path of [...state.editFiles.keys()]) {
      const current = fileMap.get(path);
      if (!current || current.mutationAction === "delete") state.editFiles.delete(path);
      else state.editFiles.set(path, current);
    }
    for (const path of [...state.editFolders]) {
      if (!folderSet.has(path)) state.editFolders.delete(path);
    }
  }

  mergeFolderStatus(changes) {
    if (!this.listing || !this.originals) return;
    const previous = this.listing.files;
    const checked = this.originals.selected.size;
    const hasEligible = rows => !this.uploadLimits && rows.some(row => this.originals.eligible(row));
    const current = new Map(previous.map(row => [row.path, row]));
    for (const [path, file] of changes) {
      if (!file) current.delete(path);
      else if (current.has(path) || file.mutationAction === "delete") current.set(path, file);
    }
    this.listing.files = [...current.values()];
    const st = this.state();
    if (st?.searchScope === "library") {
      this.originals.reconcile(st.librarySearch?.files || [], { anyFolder: true });
    } else {
      this.originals.reconcile(this.listing.files);
    }
    this.reconcileEditSelection();
    if (this.updatesModal) return;
    const countsChanged = previous.some(file => {
      const next = changes.get(file.path);
      return Boolean(next) && isRegisteredDisplay(file) !== isRegisteredDisplay(next);
    });
    if (checked !== this.originals.selected.size || previous.length !== this.listing.files.length || previous.some(file => !current.has(file.path))
        || hasEligible(previous) !== hasEligible(this.listing.files) || countsChanged || this.detailPath || this.deleteModal
        || st?.editMode || st?.filterQuery || (st?.filterStatus && st.filterStatus !== "all") || (st?.page && st.page > 1)) {
      this.render();
      return;
    }
    for (const file of previous) {
      const next = changes.get(file.path);
      if (!next) continue;
      const markup = row => this.originals.row(row, byteLabel(row.size), false, false, false);
      const replacement = markup(next);
      if (replacement === markup(file)) continue;
      const row = this.host.querySelector(`tr[data-material-path="${CSS.escape(file.path)}"]`);
      if (!row) continue;
      const focused = row.contains(document.activeElement) ? document.activeElement.tagName : "";
      row.insertAdjacentHTML("beforebegin", replacement);
      const updated = row.previousElementSibling;
      row.remove();
      if (focused === "INPUT" || focused === "BUTTON") updated.querySelector(focused)?.focus({ preventScroll: true });
    }
  }

  scheduleListingRetry() {
    clearTimeout(this.listingTimer);
    if (!this.listingRetry || document.hidden || this.signal.aborted || this.navigationBusy) return;
    const { path, more, pages } = this.listingRetry;
    this.listingTimer = setTimeout(() => void this.openFolder(path, more, pages, true), this.listingDelay);
  }

  async openFolder(path, more = false, pages = 1, retry = false) {
    const l = this.library;
    if (!l || !(path === l.folder || path.startsWith(l.folder + "/"))) return;
    const token = more ? this.listing?.nextPageToken : "";
    if (more && !token) return;
    clearTimeout(this.listingTimer);
    this.listingRetry = null;
    this.listingDelay = retry ? Math.min(this.listingDelay * 2, 60000) : 15000;
    if (!more) {
      this.folderChecks?.close();
      this.folderChecks = this.originals ? new MaterialDirectoryStatus(this.signal, {
        rows: () => this.listing?.files || [],
        ready: () => Boolean(this.listing) && !this.navigationBusy,
        read: (files, signal) => this.get("/" + encodeURIComponent(l.id) + "/originals/status", { bu: l.bu }, { body: { prefix: path, files }, signal }),
        merge: changes => this.mergeFolderStatus(changes),
      }) : null;
    }
    const signal = this.navigationRequest();
    const seq = ++this.navigation;
    this.folderPages = more ? (this.listing?.pageCount || 0) + 1 : pages;
    if (!more) {
      this.state().filterQuery = "";
      this.state().filterStatus = "all";
      this.state().page = 1;
      this.state().editFiles.clear();
      this.state().editFolders.clear();
      this.detailPath = "";
    }
    this.state().prefix = path;
    this.originals?.folder(path);
    const previous = more ? this.listing : null;
    if (!more) this.listing = null;
    this.navigationBusy = true; this.navigationError = "";
    this.render();
    try {
      let nextPageToken = token || "", pageCount = previous?.pageCount || 0;
      const folders = new Map((previous?.folders || []).map(row => [row.path, row]));
      const files = new Map();
      for (let i = 0; i < pages; i++) {
        const args = { bu: l.bu, prefix: path };
        if (nextPageToken) args.page_token = nextPageToken;
        const page = await this.get("/" + encodeURIComponent(l.id) + (this.originals ? "/originals" : "/folders"), args, { signal });
        if (seq !== this.navigation || this.signal.aborted) return;
        for (const row of page.folders) folders.set(row.path, row);
        for (const row of page.files) files.set(row.path, row);
        pageCount++;
        nextPageToken = page.nextPageToken;
        if (!nextPageToken) break;
      }
      this.folderPages = pageCount;
      const combined = new Map((previous?.files || []).map(row => [row.path, row]));
      for (const [key, row] of files) combined.set(key, row);
      this.listing = { folders: [...folders.values()], files: [...combined.values()], nextPageToken, pageCount };
      this.originals?.reconcile(this.listing.files);
      this.reconcileEditSelection();
    } catch (e) {
      if (seq === this.navigation) {
        if (!e.status || e.status === 429 || e.status >= 500) {
          this.navigationError = "フォルダの内容を取得できませんでした。自動で再確認します。";
          this.listingRetry = { path, more, pages };
        } else {
          this.navigationError = e.message;
        }
      }
    } finally {
      if (seq === this.navigation && !this.signal.aborted) {
        this.navigationBusy = false; this.render(); this.folderChecks?.schedule(); this.scheduleListingRetry();
      }
    }
  }

  render() {
    if (this.signal.aborted || !this.host?.isConnected) return;
    const openCalendarPopup = this.updatesModal && this.host.querySelector("[data-range-popup]:popover-open");
    if (openCalendarPopup) {
      // Defer background renders while the user is actively picking dates so the calendar popover stays open.
      if (!this.deferredRenderPending) {
        this.deferredRenderPending = true;
        openCalendarPopup.addEventListener("toggle", () => {
          if (this.deferredRenderPending && !openCalendarPopup.matches(":popover-open")) {
            this.deferredRenderPending = false;
            this.render();
          }
        }, { once: true, signal: this.signal });
      }
      return;
    }
    this.deferredRenderPending = false;
    const l = this.library;
    const navLocked = this.isNavigationLocked();
    const focused = this.host.contains(document.activeElement) && document.activeElement.matches("[data-material-filter-query], [data-material-new-folder-input]") ? document.activeElement : null;
    const active = this.host.contains(document.activeElement) && document.activeElement;
    const attr = active && active.getAttributeNames().find(name => name.startsWith("data-material-original") || name.startsWith("data-original-") || name.startsWith("data-material-edit-"));
    const originalFocus = attr ? `[${attr}="${CSS.escape(active.getAttribute(attr))}"]` : null;
    const openDetails = [...this.host.querySelectorAll("details[data-material-detail][open]")].map(el => el.dataset.materialDetail);
    const focusedDetail = active?.tagName === "SUMMARY" ? active.parentElement.dataset.materialDetail : null;
    const cursor = focused && { id: focused.id, start: focused.selectionStart, end: focused.selectionEnd };
    const nav = this.bu && this.libraries.length
      ? `<div class="materialLibTabs" role="group" aria-label="ライブラリ">${this.libraries.map(row =>
          button('data-material-library="' + h(row.id) + '" aria-pressed="' + (l?.id === row.id) + '"', row.folder, "materialLibTab", navLocked && l?.id !== row.id)).join("")}</div>`
      : "";
    const activeState = this.state();
    const detailFile = this.detailPath && this.originals
      ? (this.listing?.files.find(f => f.path === this.detailPath)
        || activeState?.librarySearch?.files.find(f => f.path === this.detailPath))
      : null;
    if (this.detailPath && this.listing && !detailFile) this.detailPath = "";
    const updatesBtn = this.bu && this.libraries.length
      ? `<button type="button" class="ghostButton materialUpdatesOpenBtn" data-material-updates-open>更新履歴</button>`
      : "";
    this.updatesDateControl?.destroy();
    this.updatesDateControl = null;
    this.host.innerHTML = `<div class="pageHeading"><h2>資料管理</h2></div>
      <section class="panel materialNavCard">
        <div class="materialBuRow">
          <div class="materialBuLeft">
            <span class="materialBuLabel">BU</span>
            <div class="materialBuSeg" role="group" aria-label="BU選択">${["lcs", "misw"].map(id => button('data-material-bu="' + id + '" aria-pressed="' + (id === this.bu) + '"', id === "lcs" ? "LCS" : "MisW", "materialBuBtn", navLocked && id !== this.bu)).join("")}</div>
          </div>
          ${updatesBtn}
        </div>
        ${nav}
      </section>
      ${this.bu ? this.libraryLayout(l) : '<section class="panel materialBrowserBlank">資料を確認するBU（LCS または MisW）を選択してください。</section>'}
      ${detailFile ? this.originals.detailModalMarkup(detailFile, parentPath(detailFile.path), byteLabel(detailFile.size)) : ""}
      ${this.deleteModal ? this.deleteModalMarkup() : ""}
      ${this.newFolderModal ? this.newFolderModalMarkup() : ""}
      ${this.updatesModal ? this.updatesModalMarkup() : ""}`;
    this.dragDepth = 0;
    this.bindFilePickers();
    if (this.updatesModal) {
      const dateHost = this.host.querySelector("#materialUpdatesDateRange");
      if (dateHost) {
        this.updatesDateControl = bindDateRangeControl(dateHost, {
          range: this.updatesModal.dateRange,
          signal: this.signal,
          onApply: range => { void this.openUpdatesModal(range); },
        });
      }
    }
    for (const path of openDetails) {
      const detail = this.host.querySelector(`details[data-material-detail="${CSS.escape(path)}"]`);
      if (detail) detail.open = true;
    }
    if (focusedDetail) this.host.querySelector(`details[data-material-detail="${CSS.escape(focusedDetail)}"] summary`)?.focus({ preventScroll: true });
    if (originalFocus) this.host.querySelector(originalFocus)?.focus({ preventScroll: true });
    if (cursor) {
      const field = this.host.querySelector("#" + cursor.id);
      if (field) { field.focus({ preventScroll: true }); field.setSelectionRange(cursor.start, cursor.end); }
    }
  }

  canDropUpload() {
    return Boolean(this.library && this.listing && !this.registrationReadOnlyReason
      && !(this.originals && !this.uploadLimits) && !this.uploads.view?.busy && !this.mutations?.proposal);
  }
  setDragHighlight(active) {
    for (const zone of this.host.querySelectorAll("[data-material-dropzone]")) {
      zone.classList.toggle("is-dragover", active);
    }
  }
  onDragEnter(event) {
    if (!this.canDropUpload() || !hasDraggedFiles(event) || !event.target.closest("[data-material-dropzone]")) return;
    event.preventDefault();
    this.dragDepth++;
    this.setDragHighlight(true);
  }
  onDragOver(event) {
    if (!this.canDropUpload() || !hasDraggedFiles(event) || !event.target.closest("[data-material-dropzone]")) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
    this.setDragHighlight(true);
  }
  onDragLeave(event) {
    if (event.relatedTarget === null) {
      this.dragDepth = 0;
      this.setDragHighlight(false);
      return;
    }
    if (!event.target.closest("[data-material-dropzone]")) return;
    this.dragDepth = Math.max(0, this.dragDepth - 1);
    if (this.dragDepth === 0) this.setDragHighlight(false);
  }
  async onDrop(event) {
    if (!event.target.closest("[data-material-dropzone]")) return;
    if (!hasDraggedFiles(event)) return;
    event.preventDefault();
    this.dragDepth = 0;
    this.setDragHighlight(false);
    if (!this.canDropUpload()) return;
    const library = this.library, state = this.state(), prefix = state.prefix, draft = this.currentDraft();
    const stillAuthorized = () => !this.signal.aborted && this.library === library && this.states.get(library.id) === state;
    const dropped = await extractDroppedFiles(event.dataTransfer);
    if (!stillAuthorized() || !dropped.length) return;
    for (const item of dropped) draft.push({ file: item.file, rel: item.rel, issue: "" });
    this.checkDraft(draft, prefix);
    this.render();
  }

  bindFilePickers() {
    const library = this.library;
    if (!library) return;
    const state = this.state();
    const stillAuthorized = () => !this.signal.aborted && this.library === library && this.states.get(library.id) === state;

    const inputs = this.host.querySelectorAll("[data-material-files], [data-material-directory]");
    if (inputs.length) {
      const draft = this.currentDraft();
      const prefix = state.prefix;
      for (const input of inputs) {
        input.onchange = () => {
          if (!stillAuthorized() || !input.files.length) return;
          for (const file of input.files) draft.push({ file, rel: file.webkitRelativePath || file.name, issue: "" });
          this.checkDraft(draft, prefix);
          this.render();
        };
      }
    }

    const view = this.uploads.view, receipt = view?.batch?.batchId;
    for (const input of this.host.querySelectorAll("[data-material-reselect]")) {
      input.onchange = () => {
        if (input.files[0] && stillAuthorized() && this.uploads.view === view && view.batch?.batchId === receipt)
          void this.uploads.resume(input.dataset.materialReselect, input.files[0]);
      };
    }

    const mutations = this.mutations;
    for (const input of this.host.querySelectorAll("[data-material-correction-file]")) {
      const id = input.dataset.materialCorrectionFile, token = input.dataset.recoveryToken;
      const row = mutations?.file(id);
      input.onchange = () => {
        const file = input.files[0];
        if (!file || !row || !stillAuthorized() || this.mutations !== mutations) return;
        const destination = row.newPath || row.path;
        const issue = fileProblem(file, parentPath(destination), this.uploadLimits?.maxFileBytes)
          || (targetKey(file.name) !== targetKey(baseName(destination)) ? `修正版は「${baseName(destination)}」と同じファイル名で選んでください。` : "");
        mutations.chooseCorrection(id, token, file, issue);
      };
    }
  }

  libraryLayout(l) {
    let body = "";
    if (!l) {
      body = this.navigationBusy ? busy("ライブラリを読み込んでいます…") : this.navigationError
        ? warning(this.navigationError) + button("data-material-retry", "再読み込み")
        : '<p class="materialHelp">利用できるライブラリはありません。</p>';
    } else {
      const state = this.state(), prefix = state.prefix, parts = prefix.split("/");
      const crumb = parts.map((v, i) => i === parts.length - 1
        ? `<h3 class="materialCrumbCurrent">${h(v)}</h3>`
        : button('data-material-folder="' + h(parts.slice(0, i + 1).join("/")) + '"', v, "materialCrumbBtn")).join('<span class="materialCrumbSep" aria-hidden="true">／</span>');
      const newFolderBtn = this.uploadLimits && !this.registrationReadOnlyReason && this.listing
        ? `<button type="button" class="ghostButton materialNewFolderBtn" data-material-new-folder-open>＋ 新規フォルダ</button>`
        : "";
      const editToggle = this.canEditMode() && this.listing
        ? `<button type="button" class="ghostButton materialEditToggle${state.editMode ? " is-active" : ""}" data-material-edit-toggle aria-pressed="${state.editMode}">${state.editMode ? "編集を終了" : "編集"}</button>`
        : "";
      const headerActions = newFolderBtn || editToggle ? `<div class="materialHeaderActions">${newFolderBtn}${editToggle}</div>` : "";
      const flash = this.flashNotice
        ? `<div class="materialFlashNotice" role="status"><span>${h(this.flashNotice)}</span><button type="button" class="materialDetailClose" data-material-flash-dismiss aria-label="通知を閉じる">✕</button></div>`
        : "";
      body = `<header class="materialFolderHeader"><nav class="materialCrumb" aria-label="現在のフォルダ">${crumb}</nav>${headerActions}</header>
        ${flash}
        ${this.registrationReadOnlyReason
          ? `<p class="materialHelp" role="status" data-material-read-only>${h(this.registrationReadOnlyReason)}</p>`
          : this.originals && !this.uploadLimits
            ? '<section class="materialDraft"><h4>保存済みのファイルをRAG検索に登録</h4><p class="materialHelp">パソコンからのアップロードは現在ご利用いただけません。「編集」から未登録ファイルを選択してRAG検索に登録できます。</p></section>'
            : `<fieldset class="materialDraftFields" ${this.uploads.view?.busy || this.mutations?.proposal ? "disabled" : ""}>${this.uploadSection()}</fieldset>`}
        ${this.uploads.markup()}
        ${this.mutations ? this.mutations.markup() : ""}
        ${this.originals && this.listing ? this.folderTable() : ""}
        ${this.originalLimits?.canRegister ? this.originals.historyMarkup() : ""}
        ${this.navigationError ? warning(this.navigationError) + button("data-material-retry", "一覧を再読み込み") : ""}
        ${this.navigationBusy ? busy("フォルダを読み込んでいます…") : ""}
        ${this.listing && !this.originals ? this.folderTable() : ""}`;
    }
    return `<div class="materialBrowserLayout"><section class="panel materialBrowserBody">${body}</section></div>`;
  }

  filteredEntries() {
    const state = this.state();
    const originals = this.originals;
    const statusFilter = originals ? (state.filterStatus || "all") : "all";
    const matchesStatus = file => {
      if (statusFilter === "all") return true;
      if (statusFilter === "registered") return isRegisteredDisplay(file);
      return !isRegisteredDisplay(file);
    };
    if (state.searchScope === "library") {
      const files = state.librarySearch?.files || [];
      const visibleFiles = files.filter(matchesStatus);
      return {
        statusFilter,
        combined: visibleFiles.map(f => ({ kind: "file", item: f })),
      };
    }
    const { folders, files } = this.listing;
    const query = (state.filterQuery || "").trim().toLowerCase();
    const visibleFolders = statusFilter === "all"
      ? (query ? folders.filter(f => f.name.toLowerCase().includes(query)) : folders)
      : [];
    const visibleFiles = files.filter(f => (!query || f.name.toLowerCase().includes(query)) && matchesStatus(f));
    return {
      statusFilter,
      combined: [
        ...visibleFolders.map(f => ({ kind: "folder", item: f })),
        ...visibleFiles.map(f => ({ kind: "file", item: f })),
      ],
    };
  }

  folderTable() {
    const { folders, files, nextPageToken } = this.listing;
    const state = this.state();
    const originals = this.originals;
    const isLibrarySearch = state.searchScope === "library";
    const libSearch = state.librarySearch || { query: "", loading: false, error: "", files: [], total: 0, truncated: false, complete: true };
    const activeFiles = isLibrarySearch ? libSearch.files : files;
    const editMode = Boolean(state.editMode && this.canEditMode());
    const canMutate = Boolean(this.uploadLimits?.mutationEnabled);
    const canRegister = Boolean(this.originalLimits?.canRegister);
    const { statusFilter, combined } = this.filteredEntries();
    const totalPages = Math.max(1, Math.ceil(combined.length / PAGE_SIZE));
    const currentPage = Math.min(Math.max(1, state.page || 1), totalPages);
    state.page = currentPage;
    const start = (currentPage - 1) * PAGE_SIZE;
    const pageItems = combined.slice(start, start + PAGE_SIZE);
    const libRootPrefix = this.library ? this.library.folder + "/" : "";

    const selectableOnPage = editMode
      ? pageItems.filter(entry => {
          if (entry.kind === "folder") return canMutate;
          if (canMutate) return entry.item.mutationAction !== "delete";
          return Boolean(originals?.eligible(entry.item, { anyFolder: isLibrarySearch }));
        })
      : [];
    const allPageSelected = selectableOnPage.length > 0 && selectableOnPage.every(entry => {
      if (entry.kind === "folder") return state.editFolders.has(entry.item.path);
      return canMutate ? state.editFiles.has(entry.item.path) : Boolean(originals?.selected.has(entry.item.path));
    });

    const rows = pageItems.map(entry => {
      if (entry.kind === "folder") {
        const f = entry.item;
        const folderChecked = editMode && canMutate && state.editFolders.has(f.path);
        const nameCell = editMode && canMutate
          ? `<div class="materialFolderEditRow"><input type="checkbox" data-material-edit-folder="${h(f.path)}" aria-label="${h(f.name)}フォルダを選択" ${folderChecked ? "checked" : ""}><button type="button" class="materialFolderRow" data-material-folder="${h(f.path)}"><span class="materialFolderIcon" aria-hidden="true">📁</span><span class="materialFolderName">${h(f.name)}</span><span class="materialFolderChev" aria-hidden="true">›</span></button></div>`
          : `<button type="button" class="materialFolderRow" data-material-folder="${h(f.path)}"><span class="materialFolderIcon" aria-hidden="true">📁</span><span class="materialFolderName">${h(f.name)}</span><span class="materialFolderChev" aria-hidden="true">›</span></button>`;
        return `<tr class="${folderChecked ? "is-selected" : ""}" data-material-folder-row="${h(f.path)}"><td class="materialNameCell">${nameCell}</td><td class="materialStatusCell"><span class="materialFolderBadge">フォルダ</span></td><td class="materialSizeCell">—</td>${originals ? '<td class="materialActionCell"></td>' : ""}</tr>`;
      }
      const f = entry.item;
      const folderOfFile = f.folder || parentPath(f.path);
      const relFolder = folderOfFile === this.library?.folder
        ? this.library.folder
        : (libRootPrefix && folderOfFile.startsWith(libRootPrefix) ? folderOfFile.slice(libRootPrefix.length) : folderOfFile);
      const folderChipHtml = isLibrarySearch
        ? `<button type="button" class="materialSearchFolderLink" data-material-jump-folder="${h(folderOfFile)}" title="このフォルダを開く">📁 ${h(relFolder)}</button>`
        : "";
      if (originals) {
        return originals.row(f, byteLabel(f.size), editMode, state.editFiles.has(f.path), canMutate, folderChipHtml, { anyFolder: isLibrarySearch });
      }
      const fileChecked = editMode && canMutate && state.editFiles.has(f.path);
      const nameHtml = editMode && canMutate
        ? `<label class="originalFile" title="${h(f.name)}"><input type="checkbox" data-material-edit-file="${h(f.path)}" ${fileChecked ? "checked" : ""}>${fileTypeBadge(f.name)}<span class="originalFileName">${h(f.name)}</span></label>`
        : `<div class="materialFileLabel" title="${h(f.name)}">${fileTypeBadge(f.name)}<span class="originalFileName">${h(f.name)}</span></div>`;
      return `<tr class="${fileChecked ? "is-selected" : ""}" data-material-path="${h(f.path)}"><td class="materialNameCell">${nameHtml}${folderChipHtml}</td><td class="materialStatusCell">ファイル</td><td class="materialSizeCell">${byteLabel(f.size)}</td></tr>`;
    });

    let guidance = "";
    if (editMode) {
      if (canMutate) {
        guidance = "削除またはRAG登録するファイル・フォルダにチェックを入れて操作してください。";
      } else if (canRegister && originals) {
        if (activeFiles.some(file => originals.eligible(file, { anyFolder: isLibrarySearch }))) guidance = "「未登録」のファイルにチェックを入れて登録できます。";
        else if (activeFiles.length) guidance = "表示中のファイルに新しく登録できるものはありません。";
        else if (folders.length) guidance = "フォルダを開いて、登録するファイルを選んでください。";
      }
    }

    const registeredCount = originals ? activeFiles.filter(f => isRegisteredDisplay(f)).length : 0;
    const unregisteredCount = originals ? activeFiles.length - registeredCount : 0;
    const filters = originals && activeFiles.length ? `<div class="materialFilterTabs" role="group" aria-label="状態で絞り込み">
      ${[["all", "すべて", activeFiles.length], ["unregistered", "未登録", unregisteredCount], ["registered", "登録済み", registeredCount]].map(([k, label, cnt]) =>
        `<button type="button" class="materialFilterTab" data-material-filter-status="${k}" aria-pressed="${statusFilter === k}">${label}<span>${cnt}</span></button>`).join("")}</div>` : "";
    const scopeToggle = `<div class="materialSearchScopeSeg" role="group" aria-label="検索範囲">
      <button type="button" class="materialSearchScopeBtn" data-material-search-scope="folder" aria-pressed="${!isLibrarySearch}">このフォルダ</button>
      <button type="button" class="materialSearchScopeBtn" data-material-search-scope="library" aria-pressed="${isLibrarySearch}">ライブラリ全体</button>
    </div>`;
    const headingTitle = isLibrarySearch ? "ライブラリ全体から検索" : "フォルダ内の資料";
    const countText = isLibrarySearch
      ? (state.filterQuery.trim() ? (libSearch.truncated ? `${libSearch.total}件中 ${libSearch.files.length}件表示` : `${libSearch.files.length}件一致`) : "全サブフォルダ横断")
      : `${folders.length ? folders.length + "フォルダ・" : ""}${files.length}ファイル`;
    const moreInline = !isLibrarySearch && nextPageToken
      ? `<button type="button" class="linkButton materialMoreInlineBtn" data-material-more-inline ${this.navigationBusy ? "disabled" : ""}>さらに読み込む…</button>`
      : "";
    const toolbar = `<div class="materialDirToolbar"><div class="materialDirHeading"><h4>${headingTitle}</h4><span class="materialDirCount">${h(countText)}</span>${moreInline}</div>
      <div class="materialDirControls"><div class="materialSearchInputWrap">${scopeToggle}<input id="material-dir-search" class="materialDirSearch" type="search" data-material-filter-query value="${h(state.filterQuery || "")}" placeholder="${isLibrarySearch ? "ライブラリ全体からファイル名・パスを検索…" : "このフォルダ内を検索…"}" autocomplete="off"></div>${filters}</div></div>`;
    const dropAttr = !isLibrarySearch && this.canDropUpload() ? "data-material-dropzone" : "";
    let bodyContent = "";
    if (isLibrarySearch && !state.filterQuery.trim()) {
      bodyContent = '<p class="materialHelp">キーワードを入力すると、サブフォルダを含むライブラリ全体から資料を検索します。</p>';
    } else if (isLibrarySearch && libSearch.loading) {
      bodyContent = `<div class="materialSearchLoading">${busy("ライブラリ全体を検索しています…")}</div>`;
    } else if (isLibrarySearch && libSearch.error) {
      bodyContent = warning(libSearch.error);
    } else if (rows.length) {
      const nameHeader = editMode && selectableOnPage.length > 0
        ? `<label class="materialSelectAllLabel"><input type="checkbox" data-material-edit-select-all aria-label="このページをすべて選択" ${allPageSelected ? "checked" : ""}><span>名前</span></label>`
        : "名前";
      bodyContent = `${isLibrarySearch && libSearch.truncated ? `<p class="materialHelp">一致した ${libSearch.total} 件のうち上位 ${libSearch.files.length} 件を表示しています。キーワードを絞り込んでください。</p>` : ""}<table><thead><tr><th>${nameHeader}</th><th>${originals ? "RAG状態" : "種類"}</th><th>サイズ</th>${originals ? '<th class="materialActionCol"></th>' : ""}</tr></thead><tbody>${rows.join("")}</tbody></table>`;
    } else {
      bodyContent = isLibrarySearch
        ? '<p class="materialHelp">一致する資料が見つかりませんでした。</p>'
        : (files.length || folders.length
            ? '<p class="materialHelp">条件に一致する資料はありません。</p>'
            : '<p class="materialHelp">このフォルダは空です。上のエリアまたは一覧にファイル・フォルダをドロップして追加できます。</p>');
    }
    const end = Math.min(start + PAGE_SIZE, combined.length);
    const pager = combined.length && !(isLibrarySearch && libSearch.loading)
      ? `<div class="materialPager" data-material-pager><span>全 ${combined.length} 件中 ${start + 1}〜${end} 件を表示（1ページ ${PAGE_SIZE} 件）</span>${pagerButtons(currentPage, totalPages, "data-material-page")}</div>`
      : "";

    let selectionBar = "";
    if (originals?.proposal) {
      selectionBar = originals.selectionMarkup();
    } else if (editMode && canMutate) {
      selectionBar = this.editSelectionBarMarkup();
    } else if (editMode && canRegister && originals && activeFiles.length) {
      selectionBar = originals.selectionMarkup();
    }

    return `<section class="materialDirectory${originals ? " materialDirectoryOriginals" : ""}${editMode ? " is-edit-mode" : ""}" ${dropAttr}>${toolbar}${guidance ? `<p class="materialHelp">${h(guidance)}</p>` : ""}${bodyContent}
      ${pager}
      ${!isLibrarySearch && nextPageToken && currentPage === totalPages ? button("data-material-more", "続きを読み込む", "ghostButton", this.navigationBusy) : ""}
      ${selectionBar}</section>`;
  }

  editSelectionBarMarkup() {
    const state = this.state();
    const folderCount = state.editFolders.size;
    const fileCount = state.editFiles.size;
    if (!folderCount && !fileCount) return "";
    const parts = [];
    if (folderCount) parts.push(`フォルダ ${folderCount}件`);
    if (fileCount) parts.push(`ファイル ${fileCount}件`);
    const summary = parts.join("・") + "を選択中";
    const anyFolder = state.searchScope === "library";
    const eligibleFiles = this.originalLimits?.canRegister && this.originals && folderCount === 0
      ? [...state.editFiles.values()].filter(f => this.originals.eligible(f, { anyFolder }))
      : [];
    const registerBtn = eligibleFiles.length > 0
      ? button("data-material-edit-register",
          eligibleFiles.length === fileCount ? "RAG検索に登録する" : `未登録 ${eligibleFiles.length}件をRAG登録`,
          "primaryButton", Boolean(this.originals?.busy || this.mutations?.busy))
      : "";
    const deleteBtn = button("data-material-edit-delete", "削除する", "dangerButton",
      Boolean(this.mutations?.busy || this.uploads.view?.busy || this.originals?.busy));
    return `<div class="materialActions materialSelectionBar active" data-material-edit-bar>
      <strong>${h(summary)}</strong>
      <div class="materialSelectionBtns">
        ${button("data-material-edit-clear", "選択を解除")}
        ${registerBtn}
        ${deleteBtn}
      </div></div>`;
  }

  uploadSection() {
    const rows = this.currentDraft(), ready = rows.filter(row => !row.issue).length;
    const canDrop = Boolean(this.listing);
    return `<div class="materialDraft">
      <div class="materialDropBar${canDrop ? "" : " is-disabled"}" ${canDrop ? "data-material-dropzone" : ""}>
        <div class="materialDropInfo">
          <span class="materialDropIcon" aria-hidden="true">⬆</span>
          <div class="materialDropText"><strong>ファイル・フォルダをドラッグ＆ドロップ</strong><small>${this.uploadLimits ? "PDF・DOCX・PPTX・XLSX・TXT 対応（フォルダ構成もそのまま保持）" : "この端末でファイルを選択できます。アップロードの実行はまだ利用できません。"}</small></div>
        </div>
        <div class="materialActions">
          ${button("data-select-files", rows.length ? "＋ ファイルを追加" : "ファイルを選ぶ", "primaryButton", !this.listing)}
          ${button("data-select-dir", rows.length ? "＋ フォルダを追加" : "フォルダを選ぶ", "ghostButton", !this.listing)}
          ${this.listing ? '<input hidden type="file" multiple data-material-files><input hidden type="file" multiple webkitdirectory data-material-directory>' : ""}
        </div>
      </div>
      ${rows.length ? `<div class="materialDraftTray"><div class="materialDraftTrayHead"><p class="materialCount">追加予定：${rows.length} 件（対象 ${ready} 件）</p><div class="materialActions">${rows.length > 1 ? button("data-material-clear-draft", "すべてクリア") : ""}${this.uploadButton(rows.length, ready === rows.length)}</div></div><ul class="materialDraftList">${rows.map((row, i) => `<li data-material-draft-file><div><strong>${h(row.rel)}</strong><small class="${row.issue ? "materialBrowserError" : ""}">${h(row.issue || byteLabel(row.file.size))}</small></div>${button('data-material-remove-file="' + i + '"', "外す")}</li>`).join("")}</ul></div>` : ""}
    </div>`;
  }

  uploadButton(count, valid) {
    if (!this.uploadLimits || !count) return "";
    return button("data-material-upload-start", count + "件をアップロード", "primaryButton",
      !valid || !this.listing || !this.uploads.view?.historyReady || this.uploads.view?.library !== this.library || this.uploads.view.busy);
  }

  startUpload() {
    const library = this.library, state = this.state();
    if (!this.listing || !this.uploadLimits || this.uploads.view?.library !== library) return;
    const draft = this.currentDraft(), selected = draft.slice();
    if (selected.some(row => row.issue)) return;
    return this.uploads.start("add", state.prefix, selected.map(r => ({ file: r.file, relativePath: r.rel })), () => {
      for (const row of selected) {
        const index = draft.indexOf(row);
        if (index >= 0) draft.splice(index, 1);
      }
    });
  }

  async runLibrarySearch(rawQuery) {
    const lib = this.library, state = this.state();
    if (!lib || !state) return;
    const query = String(rawQuery || "").trim();
    clearTimeout(this.searchTimer);
    this.searchController?.abort();
    const seq = ++state.librarySearch.seq;
    if (!query) {
      state.librarySearch = { query: "", loading: false, error: "", files: [], total: 0, truncated: false, complete: true, seq };
      this.render();
      return;
    }
    this.searchController = new AbortController();
    const signal = this.searchController.signal;
    state.librarySearch = { ...state.librarySearch, query, loading: true, error: "", seq };
    state.page = 1;
    this.render();
    try {
      const data = await this.get("/" + encodeURIComponent(lib.id) + "/search", { bu: lib.bu, q: query }, { signal, preferDetail: true });
      if (this.signal.aborted || this.library !== lib || state.librarySearch.seq !== seq) return;
      state.librarySearch = {
        query, loading: false, error: "",
        files: Array.isArray(data.files) ? data.files : [],
        total: Number(data.total || 0),
        truncated: Boolean(data.truncated),
        complete: data.complete !== false,
        seq,
      };
      this.originals?.reconcile(state.librarySearch.files, { anyFolder: true });
      this.reconcileEditSelection();
      this.render();
    } catch (e) {
      if (signal.aborted || this.signal.aborted || this.library !== lib || state.librarySearch.seq !== seq) return;
      state.librarySearch = { ...state.librarySearch, loading: false, error: e.message || "ライブラリ検索に失敗しました。", files: [], total: 0, truncated: false };
      this.render();
    }
  }

  openNewFolderModal() {
    const lib = this.library, state = this.state();
    if (!lib || !state || !this.uploadLimits || this.registrationReadOnlyReason) return;
    this.newFolderModal = { libraryId: lib.id, bu: lib.bu, parent: state.prefix, name: "", busy: false, error: "" };
    this.render();
    this.host.querySelector("#material-new-folder-name")?.focus({ preventScroll: true });
  }

  closeNewFolderModal() {
    if (!this.newFolderModal || this.newFolderModal.busy) return;
    this.newFolderModal = null;
    this.render();
    this.host.querySelector("[data-material-new-folder-open]")?.focus({ preventScroll: true });
  }

  async submitNewFolder() {
    const modal = this.newFolderModal, lib = this.library;
    if (!modal || modal.busy || !lib || modal.libraryId !== lib.id) return;
    const name = modal.name.trim();
    if (!name) {
      modal.error = "フォルダ名を入力してください。";
      this.render();
      this.host.querySelector("#material-new-folder-name")?.focus({ preventScroll: true });
      return;
    }
    modal.busy = true;
    modal.error = "";
    this.render();
    try {
      const created = await this.get("/" + encodeURIComponent(lib.id) + "/folders", { bu: lib.bu }, {
        body: { parent: modal.parent, name }, preferDetail: true,
      });
      if (this.signal.aborted || this.library !== lib) return;
      if (!created?.path || !created?.name) throw new Error("フォルダの作成結果を確認できませんでした。");
      this.newFolderModal = null;
      this.flashNotice = `フォルダ「${created.name}」を作成しました。`;
      await this.openFolder(created.path);
    } catch (e) {
      if (!this.newFolderModal || this.signal.aborted) return;
      modal.busy = false;
      modal.error = e.message || "フォルダを作成できませんでした。";
      this.render();
      this.host.querySelector("#material-new-folder-name")?.focus({ preventScroll: true });
    }
  }

  newFolderModalMarkup() {
    const m = this.newFolderModal;
    return `<div class="materialDetailBackdrop" data-material-new-folder-backdrop>
      <form class="materialDetailModal materialNewFolderModal" role="dialog" aria-modal="true" aria-label="新規フォルダを作成" data-material-new-folder-modal>
        <div class="materialDetailHead">
          <h4>新規フォルダを作成</h4>
          <button type="button" class="materialDetailClose" data-material-new-folder-close aria-label="閉じる" ${m.busy ? "disabled" : ""}>✕</button>
        </div>
        <div class="materialModalPad">
          <div class="materialNewFolderParent"><span>作成先</span><code>${h(m.parent)}/</code></div>
          <label class="materialNewFolderField" for="material-new-folder-name">
            <span>フォルダ名</span>
            <input id="material-new-folder-name" type="text" data-material-new-folder-input value="${h(m.name)}" placeholder="例：05_新製品資料" autocomplete="off" ${m.busy ? "disabled" : ""}>
          </label>
          ${m.error ? warning(m.error) : ""}
        </div>
        <div class="materialModalFooter">
          ${button("data-material-new-folder-close", "キャンセル", "ghostButton", m.busy)}
          <button type="submit" class="primaryButton" data-material-new-folder-submit ${m.busy ? "disabled" : ""}>${m.busy ? "作成しています…" : "作成する"}</button>
        </div>
      </form>
    </div>`;
  }

  async openDeletePreview() {
    const lib = this.library, state = this.state();
    if (!lib || !state || !this.uploadLimits?.mutationEnabled) return;
    const paths = [...state.editFiles.keys()];
    const folders = [...state.editFolders];
    if (!paths.length && !folders.length) return;
    this.deleteModal = {
      libraryId: lib.id, bu: lib.bu, loading: true, error: "",
      files: [], emptyFolders: [], selectedFolders: folders, page: 1,
      executing: false, phase: "confirm", statusText: "", failedItems: [], completedCount: 0,
    };
    this.render();
    try {
      const data = await this.get("/" + encodeURIComponent(lib.id) + "/delete-preview", { bu: lib.bu }, {
        body: { paths, folders }, preferDetail: true,
      });
      if (!this.deleteModal || this.deleteModal.libraryId !== lib.id) return;
      this.deleteModal.loading = false;
      this.deleteModal.files = Array.isArray(data.files) ? data.files : [];
      this.deleteModal.emptyFolders = Array.isArray(data.emptyFolders) ? data.emptyFolders : [];
      this.deleteModal.selectedFolders = Array.isArray(data.selectedFolders) ? data.selectedFolders : folders;
      this.deleteModal.page = 1;
      this.render();
      this.host.querySelector("[data-material-delete-cancel]")?.focus({ preventScroll: true });
    } catch (e) {
      if (!this.deleteModal || this.signal.aborted) return;
      this.deleteModal.loading = false;
      this.deleteModal.error = e.message || "削除対象の確認に失敗しました。";
      this.render();
    }
  }

  closeDeleteModal() {
    if (!this.deleteModal || this.deleteModal.executing) return;
    this.deleteModal = null;
    this.render();
    this.host.querySelector("[data-material-edit-delete]")?.focus({ preventScroll: true });
  }

  async executeDelete() {
    const modal = this.deleteModal, lib = this.library, state = this.state();
    if (!modal || modal.loading || modal.executing || !lib || modal.libraryId !== lib.id) return;
    const gcsOnly = modal.files.filter(f => f.kind === "gcs_only" && f.deletable);
    const registered = modal.files.filter(f => f.kind === "registered" && f.deletable);
    const emptyFolders = Array.isArray(modal.emptyFolders) ? modal.emptyFolders : [];
    const selectedFolders = Array.isArray(modal.selectedFolders) ? modal.selectedFolders : [];
    if (!gcsOnly.length && !registered.length && !emptyFolders.length) return;

    modal.executing = true;
    modal.phase = "deleting";
    modal.error = "";
    modal.failedItems = [];
    modal.completedCount = 0;
    modal.elapsedSec = 0;
    modal.ragDone = 0;
    modal.ragTotal = registered.length;
    modal.stageText = registered.length
      ? (gcsOnly.length ? "未登録の原本を削除しています…" : "削除処理を受け付けています…")
      : gcsOnly.length
        ? "原本ファイル（GCS）を削除しています…"
        : "空フォルダを整理しています…";
    const totalFiles = gcsOnly.length + registered.length;
    modal.statusText = registered.length
      ? `${totalFiles}件の原本とRAG検索登録を削除・確認しています…`
      : totalFiles
        ? `${totalFiles}件の原本を削除しています…`
        : `${emptyFolders.length}件の空フォルダを削除しています…`;
    const startedAt = Date.now();
    clearInterval(this.deleteTimer);
    this.deleteTimer = setInterval(() => {
      if (!this.deleteModal || this.deleteModal.phase !== "deleting" || this.signal.aborted) {
        clearInterval(this.deleteTimer);
        this.deleteTimer = null;
        return;
      }
      this.deleteModal.elapsedSec = Math.floor((Date.now() - startedAt) / 1000);
      const el = this.host?.querySelector("[data-delete-elapsed]");
      if (el) el.textContent = formatElapsed(this.deleteModal.elapsedSec);
    }, 1000);
    this.render();

    let totalDeleted = 0;
    let deletedFolders = 0;
    const allFailed = [];
    try {
      if (gcsOnly.length || (emptyFolders.length && !registered.length)) {
        const folderCleanup = registered.length ? [] : [...new Set([...emptyFolders, ...selectedFolders])];
        if (gcsOnly.length) {
          for (let i = 0; i < gcsOnly.length; i += 500) {
            const chunk = gcsOnly.slice(i, i + 500).map(f => ({ path: f.path, generation: f.generation }));
            const isLast = i + 500 >= gcsOnly.length;
            const res = await this.get("/" + encodeURIComponent(lib.id) + "/delete-unregistered", { bu: lib.bu }, {
              body: { confirmed: true, files: chunk, ...(isLast && folderCleanup.length ? { emptyFolders: folderCleanup } : {}) },
              preferDetail: true,
            });
            totalDeleted += Array.isArray(res.deleted) ? res.deleted.length : 0;
            deletedFolders += Array.isArray(res.deletedFolders) ? res.deletedFolders.length : 0;
            if (Array.isArray(res.failed)) allFailed.push(...res.failed);
          }
        } else if (folderCleanup.length) {
          const res = await this.get("/" + encodeURIComponent(lib.id) + "/delete-unregistered", { bu: lib.bu }, {
            body: { confirmed: true, files: [], emptyFolders: folderCleanup },
            preferDetail: true,
          });
          deletedFolders += Array.isArray(res.deletedFolders) ? res.deletedFolders.length : 0;
        }
      }

      if (registered.length) {
        const items = registered.map(f => ({
          fileId: crypto.randomUUID(),
          deleteSelection: f.deleteSelection,
          old: { path: f.path, docId: f.docId, generation: f.generation },
        }));
        const ragRes = await this.mutations.submitDeletesAndWait(items, this.uploadLimits?.maxFiles || 100, {
          onProgress: ({ done, total, receipt }) => {
            if (!this.deleteModal || this.deleteModal !== modal || this.signal.aborted) return;
            const nextStage = deleteStageLabel(receipt) || modal.stageText;
            const changed = nextStage !== modal.stageText || done !== modal.ragDone || total !== modal.ragTotal;
            modal.stageText = nextStage;
            modal.ragDone = done;
            modal.ragTotal = total;
            modal.elapsedSec = Math.floor((Date.now() - startedAt) / 1000);
            if (changed) this.render();
          },
        });
        if (this.signal.aborted || this.library !== lib) return;
        if (ragRes.dispatchInterrupted) {
          // Hand off cleanly to the main-screen dispatch recovery panel; refresh if GCS-only items already deleted.
          const savedQuery = state.searchScope === "library" ? state.filterQuery.trim() : "";
          this.deleteModal = null;
          state.editMode = false;
          state.editFiles.clear();
          state.editFolders.clear();
          this.render();
          if (totalDeleted > 0 || deletedFolders > 0) {
            await this.openFolder(state.prefix, false, this.folderPages || 1);
            if (!this.signal.aborted && this.library === lib && savedQuery) {
              state.filterQuery = savedQuery;
              void this.runLibrarySearch(savedQuery);
            }
          }
          return;
        }
        totalDeleted += ragRes.completed.length;
        allFailed.push(...ragRes.failed);
        if (ragRes.timedOut) {
          allFailed.push({ path: "", error: "削除完了の確認に時間がかかっています。数分後に「更新履歴」または画面の再読み込みで結果を確認してください。" });
        } else if (selectedFolders.length && ragRes.failed.length === 0) {
          try {
            const mop = await this.get("/" + encodeURIComponent(lib.id) + "/delete-unregistered", { bu: lib.bu }, {
              body: { confirmed: true, files: [], emptyFolders: selectedFolders }, preferDetail: true,
            });
            deletedFolders += Array.isArray(mop.deletedFolders) ? mop.deletedFolders.length : 0;
          } catch {
            // Non-fatal: business files are already deleted.
          }
        }
      }

      if (this.signal.aborted || this.library !== lib) return;
      const savedLibraryQuery = state.searchScope === "library" ? state.filterQuery.trim() : "";
      // Single unified refresh at the very end once all deletions are completely settled.
      await this.openFolder(state.prefix, false, this.folderPages || 1);
      if (this.signal.aborted || this.library !== lib) return;
      if (savedLibraryQuery) {
        state.filterQuery = savedLibraryQuery;
        await this.runLibrarySearch(savedLibraryQuery);
        if (this.signal.aborted || this.library !== lib) return;
      }

      if (allFailed.length) {
        modal.executing = false;
        modal.phase = "error";
        modal.completedCount = totalDeleted;
        modal.failedItems = allFailed;
        state.editFiles.clear();
        state.editFolders.clear();
        this.render();
        return;
      }

      this.deleteModal = null;
      state.editMode = false;
      state.editFiles.clear();
      state.editFolders.clear();
      if (totalDeleted > 0) {
        this.flashNotice = `${totalDeleted}件の削除が完了しました。同名の新しいファイルもそのままアップロードできます。`;
      } else if (deletedFolders > 0 || emptyFolders.length > 0) {
        this.flashNotice = `${deletedFolders || emptyFolders.length}件の空フォルダを削除しました。`;
      }
      this.render();
    } catch (e) {
      if (!this.deleteModal || this.signal.aborted) return;
      if ((totalDeleted > 0 || deletedFolders > 0) && this.library === lib) {
        const savedQuery = state.searchScope === "library" ? state.filterQuery.trim() : "";
        try {
          await this.openFolder(state.prefix, false, this.folderPages || 1);
          if (!this.signal.aborted && this.library === lib && savedQuery) {
            state.filterQuery = savedQuery;
            void this.runLibrarySearch(savedQuery);
          }
        } catch {
          // Keep showing the delete error below even if refresh fails.
        }
      }
      if (!this.deleteModal || this.signal.aborted) return;
      modal.executing = false;
      modal.phase = "error";
      modal.completedCount = totalDeleted;
      modal.failedItems = [{ path: "", error: e.message || "削除の実行に失敗しました。" }];
      this.render();
    } finally {
      clearInterval(this.deleteTimer);
      this.deleteTimer = null;
    }
  }

  deleteModalMarkup() {
    const m = this.deleteModal;
    const files = m.files || [];
    const emptyFolders = m.emptyFolders || [];
    const registeredCount = files.filter(f => f.kind === "registered" && f.deletable).length;
    const gcsOnlyCount = files.filter(f => f.kind === "gcs_only" && f.deletable).length;
    const blockedCount = files.filter(f => !f.deletable).length;
    const deletableCount = registeredCount + gcsOnlyCount;
    const canDeleteFoldersOnly = deletableCount === 0 && emptyFolders.length > 0;
    const totalPages = Math.max(1, Math.ceil(files.length / DELETE_PAGE_SIZE));
    const currentPage = Math.min(Math.max(1, m.page || 1), totalPages);
    m.page = currentPage;
    const start = (currentPage - 1) * DELETE_PAGE_SIZE;
    const pageRows = files.slice(start, start + DELETE_PAGE_SIZE);
    const end = Math.min(start + DELETE_PAGE_SIZE, files.length);
    const libFolderPrefix = this.library ? this.library.folder + "/" : "";

    let body = "";
    let footer = "";
    let pagerBar = "";

    if (m.phase === "deleting") {
      const waitNote = registeredCount > 0
        ? "原本とRAG検索の完全な削除確認まで、通常 1〜3 分ほどかかります（初回起動時や複数件の場合はさらに時間がかかる場合があります）。完了するまで画面を閉じずにお待ちください。"
        : "まもなく完了します。画面を閉じずにお待ちください。";
      const progressMeta = m.ragTotal > 1 ? `<span>完了 ${m.ragDone || 0} / ${m.ragTotal} 件</span>` : "";
      body = `<div class="materialDeleteBlocking" data-material-delete-waiting>
        <div class="materialDeleteSpinnerRow"><i class="loadingSpinner" aria-hidden="true"></i><strong>${h(m.statusText || "削除を実行しています…")}</strong></div>
        <div class="materialDeleteStageRow" role="status">
          <span class="materialDeleteStageLabel" data-delete-stage>${h(m.stageText || "処理状況を確認しています…")}</span>
          <span class="materialDeleteStageMeta">${progressMeta}<span data-delete-elapsed>${formatElapsed(m.elapsedSec)}</span></span>
        </div>
        <p class="materialHelp">${h(waitNote)}</p>
        <div class="materialDeleteSummary">
          ${registeredCount ? `<span class="materialDeletePill is-registered">原本＋RAG削除 ${registeredCount}件</span>` : ""}
          ${gcsOnlyCount ? `<span class="materialDeletePill is-gcs">原本のみ削除 ${gcsOnlyCount}件</span>` : ""}
          ${canDeleteFoldersOnly ? `<span class="materialDeletePill is-gcs">空フォルダ削除 ${emptyFolders.length}件</span>` : ""}
        </div>
      </div>`;
      footer = `<div class="materialModalFooter"><span class="materialDeleteWaitHint">すべての削除が完了した後に一覧を一括更新します</span></div>`;
    } else if (m.phase === "error") {
      const failedList = (m.failedItems || []).map(item => `<li class="materialDeleteItem is-blocked">
        <div class="materialDeleteItemMain">
          ${item.path ? `<div class="materialDeleteItemTitle">${fileTypeBadge(item.path.split("/").pop())}<strong>${h(item.path.split("/").pop())}</strong></div><small class="materialDeleteItemPath">${h(item.path)}</small>` : ""}
          <small class="materialBrowserError">${h(item.error || "削除できませんでした。")}</small>
        </div>
      </li>`).join("");
      body = `<div class="materialModalPad" data-material-delete-error>
        <div class="materialDeleteSummary">
          ${m.completedCount ? `<span class="materialDeletePill is-gcs">削除完了 ${m.completedCount}件</span>` : ""}
          <span class="materialDeletePill is-blocked">未完了・エラー ${m.failedItems.length}件</span>
        </div>
        <p class="materialDeleteWarn">一部のファイルは削除を完了できませんでした。詳細を確認してください。</p>
        <ul class="materialDeleteList">${failedList}</ul>
      </div>`;
      footer = `<div class="materialModalFooter">${button("data-material-delete-cancel", "閉じる", "primaryButton")}</div>`;
    } else if (m.loading) {
      body = `<div class="materialModalCenter">${busy("削除対象のファイルを確認しています…")}</div>`;
      footer = `<div class="materialModalFooter">${button("data-material-delete-cancel", "キャンセル", "ghostButton")}${button("data-material-delete-confirm", "削除する", "dangerButton", true)}</div>`;
    } else if (m.error && !files.length && !emptyFolders.length) {
      body = `<div class="materialModalPad">${warning(m.error)}</div>`;
      footer = `<div class="materialModalFooter">${button("data-material-delete-cancel", "閉じる", "ghostButton")}</div>`;
    } else {
      const counts = `<div class="materialDeleteSummary">
        <span class="materialDeleteStat">削除対象 <strong>${deletableCount || emptyFolders.length}件</strong></span>
        ${registeredCount ? `<span class="materialDeletePill is-registered">原本＋RAG削除 ${registeredCount}件</span>` : ""}
        ${gcsOnlyCount ? `<span class="materialDeletePill is-gcs">原本のみ削除 ${gcsOnlyCount}件</span>` : ""}
        ${canDeleteFoldersOnly ? `<span class="materialDeletePill is-gcs">空フォルダ削除 ${emptyFolders.length}件</span>` : ""}
        ${blockedCount ? `<span class="materialDeletePill is-blocked">削除不可 ${blockedCount}件</span>` : ""}
      </div>`;
      const listHtml = pageRows.length
        ? `<ul class="materialDeleteList">${pageRows.map(item => {
            const rel = libFolderPrefix && item.path.startsWith(libFolderPrefix) ? item.path.slice(libFolderPrefix.length) : item.path;
            const badge = item.kind === "registered"
              ? `<span class="materialDeletePill is-registered">原本＋RAG削除</span>`
              : item.kind === "gcs_only"
                ? `<span class="materialDeletePill is-gcs">原本のみ削除</span>`
                : `<span class="materialDeletePill is-blocked">削除不可</span>`;
            return `<li class="materialDeleteItem${item.deletable ? "" : " is-blocked"}" data-delete-item="${h(item.path)}">
              <div class="materialDeleteItemMain">
                <div class="materialDeleteItemTitle">${fileTypeBadge(item.name)}<strong title="${h(item.name)}">${h(item.name)}</strong><span class="materialDeleteItemSize">${byteLabel(item.size)}</span></div>
                ${rel !== item.name ? `<small class="materialDeleteItemPath" title="${h(rel)}">${h(rel)}</small>` : ""}
                ${item.reason ? `<small class="materialBrowserError">${h(item.reason)}</small>` : ""}
              </div>
              <div class="materialDeleteItemBadge">${badge}</div>
            </li>`;
          }).join("")}</ul>`
        : canDeleteFoldersOnly
          ? `<ul class="materialDeleteList">${emptyFolders.map(folder => {
              const rel = libFolderPrefix && folder.startsWith(libFolderPrefix) ? folder.slice(libFolderPrefix.length) : folder;
              return `<li class="materialDeleteItem" data-delete-item="${h(folder)}"><div class="materialDeleteItemMain"><div class="materialDeleteItemTitle"><span aria-hidden="true">📁</span><strong>${h(rel)}</strong></div></div><div class="materialDeleteItemBadge"><span class="materialDeletePill is-gcs">空フォルダ</span></div></li>`;
            }).join("")}</ul>`
          : `<p class="materialHelp">削除できるファイルが見つかりませんでした。</p>`;
      const emptyNote = !canDeleteFoldersOnly && emptyFolders.length
        ? `<p class="materialHelp">選択したフォルダのうち ${emptyFolders.length}件は空フォルダのため、あわせて整理されます。</p>`
        : "";
      body = `<div class="materialModalPad">
        ${m.error ? warning(m.error) : ""}
        ${counts}
        ${deletableCount || canDeleteFoldersOnly ? `<p class="materialDeleteWarn">削除した原本とRAG検索の登録は元に戻せません。対象を確認してから実行してください。</p>` : ""}
        ${emptyNote}
        ${listHtml}
      </div>`;
      pagerBar = files.length
        ? `<div class="materialPager materialModalPagerBar" data-delete-modal-pager><span>全 ${files.length} 件中 ${start + 1}〜${end} 件を表示（1ページ ${DELETE_PAGE_SIZE} 件）</span>${pagerButtons(currentPage, totalPages, "data-delete-modal-page")}</div>`
        : "";
      const confirmLabel = canDeleteFoldersOnly ? `空フォルダ ${emptyFolders.length}件を削除する` : `${deletableCount}件を削除する`;
      footer = `<div class="materialModalFooter">
        ${button("data-material-delete-cancel", "キャンセル", "ghostButton")}
        ${button("data-material-delete-confirm", confirmLabel, "dangerButton", deletableCount === 0 && !canDeleteFoldersOnly)}
      </div>`;
    }

    return `<div class="materialDetailBackdrop" data-material-delete-backdrop>
      <div class="materialDetailModal materialDeleteModal" role="dialog" aria-modal="true" aria-label="削除の確認" data-material-delete-modal>
        <div class="materialDetailHead">
          <h4>${m.phase === "deleting" ? "削除を実行中" : m.phase === "error" ? "削除の結果" : "削除の確認"}</h4>
          <button type="button" class="materialDetailClose" data-material-delete-cancel aria-label="閉じる" ${m.executing ? "disabled" : ""}>✕</button>
        </div>
        <div class="materialModalScroll">${body}</div>
        ${pagerBar}
        ${footer}
      </div>
    </div>`;
  }

  async openUpdatesModal(nextDateRange = null) {
    if (!this.bu) return;
    const bu = this.bu;
    const prev = this.updatesModal;
    const dateRange = nextDateRange
      || (prev?.bu === bu && prev.dateRange ? prev.dateRange : { preset: "all", start: "", end: "" });
    const seq = ++this.updatesRequestSeq;
    const sameQuery = prev?.bu === bu
      && prev.dateRange?.start === dateRange.start
      && prev.dateRange?.end === dateRange.end;
    this.updatesModal = {
      bu, loading: true, error: "",
      entries: sameQuery ? prev.entries : [],
      actionFilter: prev?.bu === bu ? prev.actionFilter : "all",
      libraryFilter: prev?.bu === bu ? prev.libraryFilter : "all",
      dateRange,
      page: 1,
      expandedIds: new Set(),
    };
    this.render();
    if (!nextDateRange) this.host.querySelector("[data-material-updates-close]")?.focus({ preventScroll: true });
    try {
      const params = { bu };
      if (dateRange.start && dateRange.end) {
        params.start_date = dateRange.start;
        params.end_date = dateRange.end;
      }
      const data = await this.get("/recent-updates", params, { preferDetail: true });
      if (!this.updatesModal || this.updatesModal.bu !== bu || this.updatesRequestSeq !== seq) return;
      this.updatesModal.loading = false;
      this.updatesModal.entries = Array.isArray(data.entries) ? data.entries : [];
      this.render();
    } catch (e) {
      if (!this.updatesModal || this.signal.aborted || this.updatesRequestSeq !== seq) return;
      this.updatesModal.loading = false;
      this.updatesModal.error = e.message || "更新履歴を取得できませんでした。";
      this.render();
    }
  }

  closeUpdatesModal() {
    if (!this.updatesModal) return;
    this.updatesDateControl?.destroy();
    this.updatesDateControl = null;
    this.updatesModal = null;
    this.render();
    this.host.querySelector("[data-material-updates-open]")?.focus({ preventScroll: true });
  }

  updatesModalMarkup() {
    const m = this.updatesModal;
    const buLabel = m.bu === "lcs" ? "LCS" : "MisW";
    const filtered = (m.entries || []).filter(entry => {
      if (m.libraryFilter !== "all" && entry.libraryId !== m.libraryFilter) return false;
      if (m.actionFilter === "add") return entry.action === "add" || entry.action === "register";
      if (m.actionFilter === "delete") return entry.action === "delete";
      return true;
    });
    const totalPages = Math.max(1, Math.ceil(filtered.length / UPDATES_PAGE_SIZE));
    const currentPage = Math.min(Math.max(1, m.page || 1), totalPages);
    m.page = currentPage;
    const start = (currentPage - 1) * UPDATES_PAGE_SIZE;
    const pageRows = filtered.slice(start, start + UPDATES_PAGE_SIZE);
    const end = Math.min(start + UPDATES_PAGE_SIZE, filtered.length);

    const libraryOptions = [
      `<option value="all" ${m.libraryFilter === "all" ? "selected" : ""}>すべてのライブラリ</option>`,
      ...this.libraries.map(lib => `<option value="${h(lib.id)}" ${m.libraryFilter === lib.id ? "selected" : ""}>${h(lib.folder)}</option>`),
    ].join("");
    const dateControl = renderDateRangeControl("materialUpdatesDateRange", m.dateRange, {
      inline: true, allowAll: true, refresh: false, label: "更新日",
    });

    const toolbar = `<div class="materialUpdatesToolbar">
      <div class="materialFilterTabs" role="group" aria-label="操作で絞り込み">
        ${[["all", "すべて"], ["add", "追加・登録"], ["delete", "削除"]].map(([k, label]) =>
          `<button type="button" class="materialFilterTab" data-updates-action="${k}" aria-pressed="${m.actionFilter === k}">${label}</button>`).join("")}
      </div>
      <div class="materialUpdatesToolbarRight">
        ${dateControl}
        <select class="materialUpdatesLibSelect" data-updates-library aria-label="ライブラリで絞り込み">${libraryOptions}</select>
      </div>
    </div>`;

    let body = "";
    if (m.loading && !m.entries.length) {
      body = `<div class="materialModalCenter">${busy("更新履歴を読み込んでいます…")}</div>`;
    } else if (m.error) {
      body = `<div class="materialModalPad">${warning(m.error)}${button("data-material-updates-refresh", "再読み込み")}</div>`;
    } else if (!pageRows.length) {
      const hasDate = Boolean(m.dateRange?.start && m.dateRange?.end);
      body = `<div class="materialModalPad"><p class="materialHelp">${hasDate ? "指定した日付・条件に一致する更新履歴はありません。" : "該当する更新履歴はまだありません。"}</p></div>`;
    } else {
      const listHtml = `<ul class="materialUpdatesList">${pageRows.map(entry => {
        const files = Array.isArray(entry.files) ? entry.files : [];
        const expanded = m.expandedIds.has(entry.id);
        const shownFiles = expanded ? files : files.slice(0, 4);
        const hiddenCount = files.length - shownFiles.length;
        const actionCls = entry.action === "delete" ? "is-delete" : entry.action === "replace" ? "is-replace" : "is-add";
        const stateCls = entry.state === "completed" ? "is-completed"
          : entry.state === "failed" ? "is-failed"
          : entry.state === "waiting" ? "is-waiting"
          : entry.state === "closed" ? "is-closed" : "is-running";
        const actorDisplay = entry.actorName && entry.actorEmail
          ? `${entry.actorName}（${entry.actorEmail}）`
          : entry.actorName || entry.actorEmail || "";
        return `<li class="materialUpdateCard" data-update-entry="${h(entry.id)}">
          <div class="materialUpdateCardHead">
            <div class="materialUpdateBadges">
              <span class="materialUpdateAction ${actionCls}">${h(UPDATE_ACTION_LABEL[entry.action] || entry.action)}</span>
              <span class="materialUpdateLib">${h(entry.libraryFolder || entry.libraryId)}</span>
              <span class="materialUpdateCount">${h(entry.fileCount ?? files.length)}件</span>
              <span class="materialUpdateState ${stateCls}">${h(UPDATE_STATE_LABEL[entry.state] || entry.state)}</span>
            </div>
            <div class="materialUpdateMeta">
              ${actorDisplay ? `<span class="materialUpdateActor" data-update-actor>操作者：${h(actorDisplay)}</span>` : ""}
              <time class="materialUpdateTime">${h(formatJstTime(entry.updatedAt))}</time>
            </div>
          </div>
          ${shownFiles.length ? `<ul class="materialUpdateFiles">${shownFiles.map(f => {
            const stText = UPDATE_FILE_STATUS[f.status] || f.status || "";
            const stCls = ["verified", "deleted", "completed"].includes(f.status) ? "is-ok" : ["failed", "blocked"].includes(f.status) ? "is-err" : "";
            return `<li><div class="materialUpdateFileMain">${fileTypeBadge(f.name || f.path)}<span class="materialUpdateFilePath" title="${h(f.path)}">${h(f.path || f.name)}</span></div><span class="materialUpdateFileState ${stCls}">${h(stText)}</span>${f.error ? `<small class="materialBrowserError">${h(f.error)}</small>` : ""}</li>`;
          }).join("")}</ul>` : ""}
          ${files.length > 4 ? `<button type="button" class="linkButton materialUpdateExpandBtn" data-updates-expand="${h(entry.id)}">${expanded ? "折りたたむ" : `ほか ${hiddenCount}件を表示`}</button>` : ""}
        </li>`;
      }).join("")}</ul>`;
      body = `<div class="materialModalPad">${listHtml}</div>`;
    }
    const pagerBar = !m.loading && !m.error && filtered.length
      ? `<div class="materialPager materialModalPagerBar" data-updates-modal-pager><span>全 ${filtered.length} 件中 ${start + 1}〜${end} 件を表示（1ページ ${UPDATES_PAGE_SIZE} 件）</span>${pagerButtons(currentPage, totalPages, "data-updates-page")}</div>`
      : "";

    return `<div class="materialDetailBackdrop" data-material-updates-backdrop>
      <div class="materialDetailModal materialUpdatesModal" role="dialog" aria-modal="true" aria-label="最近の資料更新履歴" data-material-updates-modal>
        <div class="materialDetailHead">
          <h4>最近の資料更新履歴（${h(buLabel)}）</h4>
          <div class="materialUploadHeaderTools">
            <button type="button" class="linkButton" data-material-updates-refresh ${m.loading ? "disabled" : ""}>${m.loading ? "更新中…" : "更新"}</button>
            <button type="button" class="materialDetailClose" data-material-updates-close aria-label="閉じる">✕</button>
          </div>
        </div>
        ${toolbar}
        <div class="materialModalScroll">${body}</div>
        ${pagerBar}
      </div>
    </div>`;
  }

  closeDetailModal() {
    const prev = this.detailPath;
    if (!prev) return;
    this.detailPath = "";
    this.render();
    this.host.querySelector(`[data-material-detail-open="${CSS.escape(prev)}"]`)?.focus({ preventScroll: true });
  }

  async click(event) {
    if (event.target.matches("[data-material-detail-backdrop]")) { this.closeDetailModal(); return; }
    if (event.target.matches("[data-material-delete-backdrop]")) { this.closeDeleteModal(); return; }
    if (event.target.matches("[data-material-new-folder-backdrop]")) { this.closeNewFolderModal(); return; }
    if (event.target.matches("[data-material-updates-backdrop]")) {
      if (this.updatesPopoverOpenOnPointerDown) {
        this.updatesPopoverOpenOnPointerDown = false;
        return;
      }
      this.closeUpdatesModal();
      return;
    }
    const b = event.target.closest("button");
    if (!b || !this.host.contains(b)) return;
    const d = b.dataset;
    if ("materialNewFolderOpen" in d) { this.openNewFolderModal(); return; }
    if ("materialNewFolderClose" in d) { this.closeNewFolderModal(); return; }
    if ("materialUpdatesOpen" in d || "materialUpdatesRefresh" in d) { void this.openUpdatesModal(); return; }
    if ("materialUpdatesClose" in d) { this.closeUpdatesModal(); return; }
    if (d.updatesAction && this.updatesModal) {
      this.updatesModal.actionFilter = d.updatesAction;
      this.updatesModal.page = 1;
      this.render();
      return;
    }
    if (d.updatesPage && this.updatesModal) {
      this.updatesModal.page = Number(d.updatesPage);
      this.render();
      return;
    }
    if (d.updatesExpand && this.updatesModal) {
      if (this.updatesModal.expandedIds.has(d.updatesExpand)) this.updatesModal.expandedIds.delete(d.updatesExpand);
      else this.updatesModal.expandedIds.add(d.updatesExpand);
      this.render();
      return;
    }
    if ("materialDeleteCancel" in d) { this.closeDeleteModal(); return; }
    if ("materialDeleteConfirm" in d) { void this.executeDelete(); return; }
    if (d.deleteModalPage && this.deleteModal) {
      this.deleteModal.page = Number(d.deleteModalPage);
      this.render();
      return;
    }
    if ("materialFlashDismiss" in d) { this.flashNotice = ""; this.render(); return; }
    if (d.materialDetailOpen) {
      this.detailPath = d.materialDetailOpen;
      this.render();
      this.host.querySelector("[data-material-detail-close]")?.focus({ preventScroll: true });
      return;
    }
    if ("materialDetailClose" in d) { this.closeDetailModal(); return; }
    if ("materialUploadDismiss" in d) { this.uploads.dismissCompleted(); return; }
    if ("materialMutationDismiss" in d) { this.mutations?.dismissCompleted(); return; }
    if ("originalDismiss" in d) { this.originals?.dismissCompleted(); return; }
    if (d.materialBu) return this.selectBu(d.materialBu);
    if ("materialRetry" in d) return this.library ? this.openFolder(this.state().prefix, this.listingRetry?.more || false, this.listingRetry?.pages || 1) : this.selectBu(this.bu);
    if (d.materialLibrary || d.materialOpen) return this.selectLibrary(d.materialLibrary || d.materialOpen);
    if (!this.library) return;
    const state = this.state();
    if ("materialEditToggle" in d && this.canEditMode()) {
      state.editMode = !state.editMode;
      if (!state.editMode) {
        state.editFiles.clear();
        state.editFolders.clear();
        this.originals?.clearSelection();
      }
      this.render();
      return;
    }
    if ("materialEditClear" in d) {
      state.editFiles.clear();
      state.editFolders.clear();
      this.render();
      return;
    }
    if ("materialEditDelete" in d) { void this.openDeletePreview(); return; }
    if ("materialEditRegister" in d && this.originals && this.originalLimits?.canRegister) {
      const anyFolder = state.searchScope === "library";
      const eligible = [...state.editFiles.values()].filter(f => this.originals.eligible(f, { anyFolder })).slice(0, this.originalLimits.maxFiles);
      if (!eligible.length) return;
      this.originals.selected.clear();
      for (const f of eligible) this.originals.selected.set(f.path, f.generation);
      this.originals.review();
      this.host.querySelector("[data-material-original-confirm]")?.focus();
      return;
    }
    if ("materialOriginalReview" in d) { this.originals?.review(); this.host.querySelector("[data-material-original-confirm]")?.focus(); return; }
    if ("materialOriginalClear" in d) { this.originals?.clearSelection(); return; }
    if (d.materialSearchScope) {
      const next = d.materialSearchScope === "library" ? "library" : "folder";
      if (state.searchScope !== next) {
        state.searchScope = next;
        state.page = 1;
        state.editFolders.clear();
        state.editFiles.clear();
        if (next === "library" && state.filterQuery.trim()) {
          void this.runLibrarySearch(state.filterQuery);
        } else {
          this.render();
        }
      }
      return;
    }
    if (d.materialJumpFolder) {
      state.searchScope = "folder";
      state.filterQuery = "";
      return this.openFolder(d.materialJumpFolder);
    }
    if (d.materialFilterStatus) { state.filterStatus = d.materialFilterStatus; state.page = 1; this.render(); return; }
    if (d.materialPage) { state.page = Number(d.materialPage); this.render(); return; }
    if ("materialOriginalCancel" in d && this.originals && !this.originals.busy) { this.originals.proposal = null; this.render(); return; }
    if ("materialOriginalConfirm" in d) {
      const originals = this.originals;
      await originals?.submit();
      if (originals && originals === this.originals) {
        if (!originals.error) {
          state.editFiles.clear();
          state.editFolders.clear();
          state.editMode = false;
          if (state.searchScope === "library" && state.filterQuery.trim()) {
            void this.runLibrarySearch(state.filterQuery);
          } else {
            this.render();
          }
        }
        this.host.querySelector(originals.error ? "[data-original-error]" : "[data-original-receipt]")?.focus();
      }
      return;
    }
    if ("originalRefresh" in d) return this.originals?.loadHistory();
    if ("originalOlder" in d) return this.originals?.loadHistory("", true);
    if ("originalRetry" in d) return this.originals?.progress?.run("retry");
    if ("originalResume" in d) return this.originals?.progress?.run("resume", d.dispatchToken);
    if ("materialMutationConfirm" in d) return this.mutations?.confirm();
    if ("materialMutationCancel" in d) return this.mutations?.cancel();
    if ("materialMutationRetry" in d) return this.mutations?.resume(true);
    if ("materialMutationResume" in d) return this.mutations?.resume(false, d.dispatchToken);
    if ("materialMutationRefresh" in d) return this.mutations?.history();
    if ("materialMutationOlder" in d) return this.mutations?.history(true);
    if ("materialMetadataConfirm" in d) return this.mutations?.approveMetadata(d.materialMetadataConfirm, d.reviewDigest);
    if ("materialRecoveryAction" in d) {
      if (d.materialRecoveryAction === "restore") return this.mutations?.askRestore(d.rowId);
      return this.mutations?.recover(d.rowId, d.materialRecoveryAction, d.recoveryToken);
    }
    if ("materialRecoveryConfirm" in d) return this.mutations?.recover(d.materialRecoveryConfirm, "restore", d.recoveryToken);
    if ("materialRecoveryCancel" in d) return this.mutations?.cancelRestore();
    const uploadView = this.uploads.view;
    const registration = uploadView?.historyReady && !uploadView.busy ? uploadView.registration : null;
    if ("materialRegister" in d) return registration?.run("confirm");
    if ("materialRegisterResume" in d) return registration?.run("resume", d.dispatchToken);
    if ("materialRegisterRetry" in d) return registration?.run("retry");
    if ("materialRegisterRefresh" in d) return registration?.refresh();
    if ("materialUploadStart" in d) return this.startUpload();
    if ("materialUploadRefresh" in d) return this.uploads.history();
    if ("materialOlderReceipts" in d) return this.uploads.older();
    if ("materialExcludeCancel" in d) return this.uploads.confirmExclusion("");
    if (d.materialExclude) return this.uploads.confirmExclusion(d.materialExclude);
    if (d.materialExcludeConfirm) return this.uploads.exclude(d.materialExcludeConfirm);
    if (d.materialUploadRetry) return this.uploads.resume(d.materialUploadRetry);
    if (d.materialFolder) { state.searchScope = "folder"; return this.openFolder(d.materialFolder); }
    if ("materialMore" in d || "materialMoreInline" in d) return this.openFolder(state.prefix, true);
    if ("selectFiles" in d || "selectDir" in d) {
      this.host.querySelector("selectDir" in d ? "[data-material-directory]" : "[data-material-files]").click();
      return;
    }
    if ("materialRemoveFile" in d) {
      this.currentDraft().splice(Number(d.materialRemoveFile), 1); this.checkDraft(); this.render(); return;
    }
    if ("materialClearDraft" in d) {
      this.currentDraft().length = 0; this.render(); return;
    }
  }

  submit(event) {
    if (event.target.matches("[data-material-new-folder-modal]")) {
      event.preventDefault();
      void this.submitNewFolder();
    }
  }

  input(event) {
    if (event.isComposing) return;
    const el = event.target;
    if (el.matches("[data-material-new-folder-input]") && this.newFolderModal) {
      this.newFolderModal.name = el.value;
      if (this.newFolderModal.error) {
        this.newFolderModal.error = "";
        this.render();
      }
      return;
    }
    if (el.matches("[data-material-filter-query]")) {
      const state = this.state();
      if (!state) return;
      state.filterQuery = el.value;
      state.page = 1;
      if (state.searchScope === "library") {
        clearTimeout(this.searchTimer);
        const q = el.value.trim();
        if (!q) {
          void this.runLibrarySearch("");
        } else {
          this.searchTimer = setTimeout(() => void this.runLibrarySearch(q), 260);
        }
        return;
      }
      this.render();
    }
  }

  checkDraft(draft = this.currentDraft(), prefix = this.state().prefix) {
    const known = new Set();
    for (const row of draft) {
      const key = targetKey(row.rel);
      row.issue = fileProblem(row.file, prefix, this.uploadLimits?.maxFileBytes, row.rel) || (known.has(key) ? "同じ保存先が既に選ばれています。" : "");
      if (!row.issue) known.add(key);
    }
  }

  change(event) {
    const el = event.target;
    if (el.matches("[data-updates-library]") && this.updatesModal) {
      this.updatesModal.libraryFilter = el.value;
      this.updatesModal.page = 1;
      this.render();
      return;
    }
    const state = this.state();
    if (!state) return;
    if (el.matches("[data-material-edit-select-all]") && this.listing) {
      const canMutate = Boolean(this.uploadLimits?.mutationEnabled);
      const anyFolder = state.searchScope === "library";
      const { combined } = this.filteredEntries();
      const start = ((state.page || 1) - 1) * PAGE_SIZE;
      const pageItems = combined.slice(start, start + PAGE_SIZE);
      for (const entry of pageItems) {
        if (entry.kind === "folder") {
          if (!canMutate) continue;
          if (el.checked) state.editFolders.add(entry.item.path);
          else state.editFolders.delete(entry.item.path);
        } else {
          if (canMutate) {
            if (entry.item.mutationAction === "delete") continue;
            if (el.checked) state.editFiles.set(entry.item.path, entry.item);
            else state.editFiles.delete(entry.item.path);
          } else if (this.originals?.eligible(entry.item, { anyFolder })) {
            if (el.checked && this.originals.selected.size < this.originalLimits.maxFiles)
              this.originals.selected.set(entry.item.path, entry.item.generation);
            else if (!el.checked)
              this.originals.selected.delete(entry.item.path);
          }
        }
      }
      this.render();
      return;
    }
    if (el.matches("[data-material-edit-folder]")) {
      const path = el.dataset.materialEditFolder;
      if (el.checked) state.editFolders.add(path);
      else state.editFolders.delete(path);
      this.render();
      return;
    }
    if (el.matches("[data-material-edit-file]")) {
      const pool = state.searchScope === "library" ? (state.librarySearch?.files || []) : (this.listing?.files || []);
      const file = pool.find(f => f.path === el.dataset.materialEditFile);
      if (el.checked && file && file.mutationAction !== "delete") state.editFiles.set(file.path, file);
      else state.editFiles.delete(el.dataset.materialEditFile);
      this.render();
      return;
    }
    if (el.matches("[data-material-original]")) {
      const anyFolder = state.searchScope === "library";
      const pool = anyFolder ? (state.librarySearch?.files || []) : (this.listing?.files || []);
      this.originals?.toggle(pool.find(f => f.path === el.dataset.materialOriginal), el.checked, { anyFolder });
      return;
    }
    if (el.matches("[data-original-history]")) { void this.originals?.loadHistory(el.value); return; }
    if (el.matches("[data-material-mutation-select]")) { void this.mutations?.select(el.value); return; }
    if (el.matches("[data-material-receipt-choice]")) { if (this.mutations?.proposal) this.mutations.cancel(); void this.uploads.history(this.uploads.view, el.value); return; }
  }
}
