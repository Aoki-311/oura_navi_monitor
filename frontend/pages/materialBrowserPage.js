import { escapeHtml as h } from "../components/dom.js";
import { MaterialMutations, materialPathKey as targetKey } from "./materialMutations.js";
import { MaterialDirectoryStatus } from "./materialDirectoryStatus.js";
import { MaterialOriginals, isRegisteredDisplay } from "./materialOriginals.js";
import { MaterialUploads } from "./materialUploads.js";

const API = "/api/admin/materials";
// Keep local file selections while navigating Monitor in the same document.
// Reloading the dashboard drops file handles, and no filenames are written to browser storage.
const draftsByDashboard = new WeakMap();
const modes = { add: "新規追加", replace: "差し替え", delete: "削除" };
const extension = /\.(pdf|docx|pptx|xlsx|txt)$/i;
const utf8 = new TextEncoder();
const parentPath = path => path.slice(0, path.lastIndexOf("/"));
const PAGE_SIZE = 20;
const draftRow = () => ({ query: "", term: "", result: null, target: null, file: null, loading: false, error: "", requestId: 0 });
const newLibrary = () => ({ mode: "add", prefix: "", filterQuery: "", filterStatus: "all", page: 1, drafts: new Map(), replace: [draftRow()], delete: [draftRow()],
  uploads: {sources: new Map(), proposal: null} });
const baseName = path => path.split("/").pop();
const sameObject = (a,b) => a && b && a.path === b.path && a.generation === b.generation && a.deleteSelection === b.deleteSelection
  && JSON.stringify(a.docIds) === JSON.stringify(b.docIds) && a.sourceStatus === b.sourceStatus && a.indexStatus === b.indexStatus;
const formatSize = size => size >= 1048576 ? (size / 1048576).toLocaleString("ja-JP", {maximumFractionDigits: 1}) + " MB"
  : size >= 1024 ? Math.ceil(size / 1024) + " KB" : size + " B";
const byteLabel = size => Number.isSafeInteger(size) && size >= 0 ? formatSize(size) : "—";
const button = (attrs, text, cls = "ghostButton", disabled = false) =>
  `<button type="button" class="${cls}" ${attrs} ${disabled ? "disabled" : ""}>${h(text)}</button>`;
const busy = text => `<span class="materialBrowserFeedback" role="status"><i class="loadingSpinner" aria-hidden="true"></i>${h(text)}</span>`;
const warning = text => `<p class="materialBrowserError" role="alert">${h(text)}</p>`;
const selectMode = (row, mode) => {
  if (mode === "replace") return row.selectable && row.sourceStatus === "present" && row.indexStatus === "present" && row.docIds.length === 1;
  return [row.sourceStatus, row.indexStatus].every(s => s === "present" || s === "absent")
    && (row.sourceStatus === "present" || row.indexStatus === "present") && row.docIds.length <= 1;
};
const statusTags = row => [["原本", row.sourceStatus],["検索登録", row.indexStatus]].map(([label,state]) =>
  `<span class="materialBrowserTag" data-status="${h(state)}">${label} ${({present:"あり", absent:"なし", unknown:"未確認"})[state] || "未確認"}</span>`).join("");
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
function duplicateReplacement(rows) {
  const destinations = new Set();
  return rows.find(row => {
    if (!row.file || !row.target) return false;
    const path = targetKey(parentPath(row.target.path) + "/" + row.file.name);
    if (destinations.has(path)) return true;
    destinations.add(path);
    return false;
  });
}

export class MaterialsPage {
  constructor(root, { signal }) {
    this.root = root;
    this.signal = signal;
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
    this.uploadLimits = null;
    this.originalLimits = null;
    this.registrationReadOnlyReason = "";
    this.uploads = new MaterialUploads(this.signal, {
      render: () => this.render(), onAccessDenied: () => this.clearAccess(),
      replacementAction: (batch, busy) => this.replacementAction(batch, busy),
      onTransfer: (fileId, loaded, total) => {
        const label = this.host.querySelector(`[data-material-batch-item="${CSS.escape(fileId)}"] [data-material-transfer-text]`);
        if (label) label.textContent = loaded < total
          ? "アップロード中　" + Math.floor(loaded / total * 100) + "%"
          : "転送済み・保存を確認しています…";
      },
      onSettled: (library, files) => this.refreshRegisteredFiles(library, files),
      onStored: (library, prefix) => {
        if (this.library === library && this.state()?.prefix === prefix) void this.openFolder(prefix, false, this.folderPages || 1);
      }
    });
  }

  load() {
    this.host = document.createElement("section");
    this.host.className = "materialBrowser";
    this.root.replaceChildren(this.host);
    this.host.addEventListener("click", e => this.click(e), {signal:this.signal});
    this.host.addEventListener("input", e => this.input(e), {signal:this.signal});
    this.host.addEventListener("compositionend", e => this.input(e), {signal:this.signal});
    this.host.addEventListener("change", e => this.change(e), {signal:this.signal});
    this.dragDepth = 0;
    this.host.addEventListener("dragenter", e => this.onDragEnter(e), {signal:this.signal});
    this.host.addEventListener("dragover", e => this.onDragOver(e), {signal:this.signal});
    this.host.addEventListener("dragleave", e => this.onDragLeave(e), {signal:this.signal});
    this.host.addEventListener("drop", e => void this.onDrop(e), {signal:this.signal});
    this.signal.addEventListener("abort", () => clearTimeout(this.listingTimer), {once:true});
    document.addEventListener("visibilitychange", () => this.scheduleListingRetry(), {signal:this.signal});
    document.addEventListener("keydown", e => {
      if (e.key === "Escape" && this.detailPath) {
        e.preventDefault();
        this.closeDetailModal();
      }
    }, {signal:this.signal});
    this.host.addEventListener("keydown", e => {
      if (e.key === "Enter" && !e.isComposing && e.target.matches("[data-material-query]")) {
        e.preventDefault(); void this.lookup(this.rowIndex(e.target));
      }
    }, {signal:this.signal});
    this.render();
  }

  clearAccess() {
    this.folderChecks?.close();
    clearTimeout(this.listingTimer);
    this.listingRetry = null;
    this.navigationController?.abort();
    this.navigation++;
    this.uploads.close(); this.originals?.close(); this.originals=null; this.mutations?.close(); this.mutations=null; this.uploadLimits=null; this.originalLimits=null; this.states.clear();
    this.libraries=[]; this.library=null; this.listing=null; this.detailPath=""; this.navigationBusy=false;
    this.navigationError="ログイン状態と資料管理の権限を確認してください。";
    this.render();
  }

  async get(endpoint, params, {body, signal = this.signal} = {}) {
    const response = await fetch(API + endpoint + "?" + new URLSearchParams(params), {
      credentials: "same-origin", cache: "no-store", signal: AbortSignal.any([this.signal, signal, AbortSignal.timeout(90000)]),
      headers: {Accept:"application/json", ...(body ? {"Content-Type":"application/json"} : {})},
      ...(body ? {method:"POST", body:JSON.stringify(body)} : {})
    });
    signal.throwIfAborted();
    if (!response.ok) {
      if ([401,403].includes(response.status)) {
        this.clearAccess();
        throw new Error(this.navigationError);
      }
      const error = new Error("フォルダの内容を取得できませんでした。");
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
  async selectBu(bu) {
    this.folderChecks?.close();
    clearTimeout(this.listingTimer);
    this.listingRetry = null;
    const signal = this.navigationRequest();
    const seq = ++this.navigation;
    this.uploads.close(); this.originals?.close(); this.originals=null; this.mutations?.close(); this.mutations=null; this.uploadLimits=null; this.originalLimits=null;
    Object.assign(this,{bu,library:null,libraries:[],listing:null,detailPath:"",navigationBusy:true,navigationError:"",registrationReadOnlyReason:""});
    this.render();
    try {
      const result = await this.get("/libraries",{bu},{signal});
      if (seq === this.navigation) {
        this.libraries = result.libraries.filter(row => row.bu === bu);
        this.registrationReadOnlyReason = result.registrationReadOnlyReason || "";
        const validFileLimit = Number.isSafeInteger(result.maxFiles) && result.maxFiles > 0;
        if ((result.existingRegistrationEnabled === true || result.directoryStatusEnabled === true) && validFileLimit)
          this.originalLimits = {maxFiles:result.maxFiles, canRegister:result.existingRegistrationEnabled === true,
            registrationBackground:result.registrationBackground === true};
        if (result.uploadEnabled === true && validFileLimit && Number.isSafeInteger(result.maxFileBytes) && result.maxFileBytes > 0)
          this.uploadLimits = {maxFileBytes:result.maxFileBytes, maxFiles:result.maxFiles, registrationEnabled:result.registrationEnabled === true,
            registrationBackground:result.registrationBackground === true, mutationEnabled:result.mutationEnabled === true,
            mutationBackground:result.mutationBackground === true};
      }
    } catch(e) {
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
    const lib = this.libraries.find(row => row.id === id && row.bu === this.bu);
    if (!lib) return;
    if (this.library?.id === lib.id && this.library?.bu === this.bu) return;
    this.detailPath = "";
    this.mutations?.close(); this.mutations = null;
    this.library = lib;
    if (!this.states.has(id)) this.states.set(id,newLibrary());
    this.originals?.close();
    if (!this.showModeSwitch()) this.state().mode = "add";
    this.originals = this.originalLimits ? new MaterialOriginals(lib, this.originalLimits, this.signal,
      () => this.render(), () => this.clearAccess(), files => this.refreshRegisteredFiles(lib, files)) : null;
    const listing = this.openFolder(this.state().prefix || lib.folder);
    if (this.originalLimits?.canRegister) void this.originals.loadHistory();
    this.uploads.open(lib, this.uploadLimits, this.state().uploads);
    if (this.uploadLimits?.mutationEnabled) {
      this.mutations = new MaterialMutations(lib, this.uploadLimits.mutationBackground, this.signal,
        () => this.render(), () => this.clearAccess(), receipt => {
          const paths = new Set(receipt.files.map(f => f.path));
          for (const rows of [this.state().replace, this.state().delete])
            for (const row of rows) if (row.result?.matches.some(entry => paths.has(entry.path))) Object.assign(row, draftRow(), {requestId: row.requestId + 1});
          const visible = new Set(this.listing?.files.map(f => f.path));
          if (receipt.files.some(f => f.newPath && parentPath(f.newPath) === this.state().prefix && !visible.has(f.newPath)))
            void this.openFolder(this.state().prefix);
        }, (operationId, row, file) => this.uploads.stageCorrection(operationId, row, file),
        changed => {
          const deletedPaths = new Set(changed.filter(f => f.approvedGeneration).map(f => f.path));
          for (const row of this.state().delete) {
            if (row.result?.matches.some(match => deletedPaths.has(match.path)))
              Object.assign(row, draftRow(), {query:row.query, requestId:row.requestId + 1});
          }
          this.refreshRegisteredFiles(lib, changed.flatMap(f => f.newPath && f.newPath !== f.path ? [f, {path:f.newPath}] : [f]));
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

  mergeFolderStatus(changes) {
    if (!this.listing || !this.originals) return;
    const previous = this.listing.files;
    const checked = this.originals.selected.size;
    const hasEligible = rows => !this.uploadLimits && rows.some(row => this.originals.eligible(row));
    const current = new Map(previous.map(row => [row.path,row]));
    for (const [path,file] of changes) {
      if (!file) current.delete(path);
      else if (current.has(path) || file.mutationAction === "delete") current.set(path,file);
    }
    this.listing.files = [...current.values()];
    this.originals.reconcile(this.listing.files);
    const st = this.state();
    const countsChanged = previous.some(file => {
      const next = changes.get(file.path);
      return Boolean(next) && isRegisteredDisplay(file) !== isRegisteredDisplay(next);
    });
    if (checked !== this.originals.selected.size || previous.length !== this.listing.files.length || previous.some(file => !current.has(file.path))
        || hasEligible(previous) !== hasEligible(this.listing.files) || countsChanged || this.detailPath || st?.filterQuery || (st?.filterStatus && st.filterStatus !== "all") || (st?.page && st.page > 1)) {
      this.render();
      return;
    }
    const select = this.originalLimits.canRegister && this.state()?.mode === "add";
    for (const file of previous) {
      const next = changes.get(file.path);
      if (!next) continue;
      const markup = row => this.originals.row(row, byteLabel(row.size), select);
      const replacement = markup(next);
      if (replacement === markup(file)) continue;
      const row = this.host.querySelector(`tr[data-material-path="${CSS.escape(file.path)}"]`);
      if (!row) continue;
      const focused = row.contains(document.activeElement) ? document.activeElement.tagName : "";
      row.insertAdjacentHTML("beforebegin",replacement);
      const updated = row.previousElementSibling;
      row.remove();
      if (focused === "INPUT" || focused === "BUTTON") updated.querySelector(focused)?.focus({preventScroll:true});
    }
  }

  scheduleListingRetry() {
    clearTimeout(this.listingTimer);
    if (!this.listingRetry || document.hidden || this.signal.aborted || this.navigationBusy) return;
    const {path,more,pages} = this.listingRetry;
    this.listingTimer = setTimeout(() => void this.openFolder(path,more,pages,true), this.listingDelay);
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
        read: (files, signal) => this.get("/"+encodeURIComponent(l.id)+"/originals/status", {bu:l.bu}, {body:{prefix:path, files},signal}),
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
      const folders = new Map((previous?.folders || []).map(row => [row.path,row]));
      const files = new Map();
      for (let i = 0; i < pages; i++) {
        const args = {bu:l.bu,prefix:path};
        if (nextPageToken) args.page_token = nextPageToken;
        const page = await this.get("/"+encodeURIComponent(l.id)+(this.originals ? "/originals" : "/folders"), args, {signal});
        if (seq !== this.navigation || this.signal.aborted) return;
        for (const row of page.folders) folders.set(row.path,row);
        for (const row of page.files) files.set(row.path,row);
        pageCount++;
        nextPageToken = page.nextPageToken;
        if (!nextPageToken) break;
      }
      this.folderPages = pageCount;
      const combined = new Map((previous?.files || []).map(row => [row.path,row]));
      for (const [key,row] of files) combined.set(key,row);
      this.listing = {folders:[...folders.values()], files:[...combined.values()], nextPageToken, pageCount};
      this.originals?.reconcile(this.listing.files);
    } catch(e) {
      if (seq === this.navigation) {
        if (!e.status || e.status === 429 || e.status >= 500) {
          this.navigationError = "フォルダの内容を取得できませんでした。自動で再確認します。";
          this.listingRetry = {path,more,pages};
        } else {
          this.navigationError = e.message;
        }
      }
    } finally {
      if (seq === this.navigation && !this.signal.aborted) {
        this.navigationBusy=false;this.render();this.folderChecks?.schedule();this.scheduleListingRetry();
      }
    }
  }

  async lookup(index) {
    const l=this.library, state=this.state(), mode=state.mode;
    if (mode === "add") return;
    const rows=state[mode], row=rows[index], term=row?.query.trim();
    if (!term) return;
    const id=++row.requestId;
    row.loading=true; row.error=""; this.render();
    try {
      const result=await this.get("/"+encodeURIComponent(l.id)+"/lookup",{bu:l.bu,q:term,action:mode});
      if (row.requestId!==id || !rows.includes(row)) return;
      const old=row.target;
      row.result=result;row.term=term;row.target=null;
      if (result.complete && !result.truncated) {
        const eligible = found => this.eligible(found,mode) && !rows.some(other => other!==row && other.target?.path===found.path);
        const retained=result.matches.find(found => sameObject(old,found) && eligible(found));
        const unique=result.matches.length===1 && eligible(result.matches[0]) ? result.matches[0] : null;
        row.target=retained||unique;
        if (!retained) row.file=null;
      } else row.file=null;
    } catch(e) {
      if (row.requestId===id) {row.result=null;row.target=null;row.file=null;row.error=e.message;}
    } finally {
      if (row.requestId===id) row.loading=false;
      if (l.id===this.library?.id && mode===this.state()?.mode) this.render();
    }
  }

  render() {
    if (this.signal.aborted || !this.host?.isConnected) return;
    const l=this.library;
    const focused=this.host.contains(document.activeElement) && document.activeElement.matches("[data-material-query], [data-material-filter-query]") ? document.activeElement : null;
    const active = this.host.contains(document.activeElement) && document.activeElement;
    const attr = active && active.getAttributeNames().find(name => name.startsWith("data-material-original") || name.startsWith("data-original-"));
    const originalFocus = attr ? `[${attr}="${CSS.escape(active.getAttribute(attr))}"]` : null;
    const openDetails = [...this.host.querySelectorAll("details[data-material-detail][open]")].map(el => el.dataset.materialDetail);
    const focusedDetail = active?.tagName === "SUMMARY" ? active.parentElement.dataset.materialDetail : null;
    const cursor=focused && {id:focused.id,start:focused.selectionStart,end:focused.selectionEnd};
    const nav = this.bu && this.libraries.length
      ? `<div class="materialLibTabs" role="group" aria-label="ライブラリ">${this.libraries.map(row =>
          button('data-material-library="'+h(row.id)+'" aria-pressed="'+(l?.id===row.id)+'"', row.folder, "materialLibTab")).join("")}</div>`
      : "";
    const detailFile = this.detailPath && this.originals ? this.listing?.files.find(f => f.path === this.detailPath) : null;
    if (this.detailPath && this.listing && !detailFile) this.detailPath = "";
    this.host.innerHTML=`<div class="pageHeading"><h2>資料管理</h2></div>
      <section class="panel materialNavCard">
        <div class="materialBuRow"><span class="materialBuLabel">BU</span><div class="materialBuSeg" role="group" aria-label="BU選択">${["lcs","misw"].map(id=>button('data-material-bu="'+id+'" aria-pressed="'+(id===this.bu)+'"',id==="lcs"?"LCS":"MisW","materialBuBtn")).join("")}</div></div>
        ${nav}
      </section>
      ${this.bu ? this.libraryLayout(l) : '<section class="panel materialBrowserBlank">資料を確認するBU（LCS または MisW）を選択してください。</section>'}
      ${detailFile ? this.originals.detailModalMarkup(detailFile, parentPath(detailFile.path), byteLabel(detailFile.size)) : ""}`;
    this.dragDepth = 0;
    this.bindFilePickers();
    for (const path of openDetails) {
      const detail = this.host.querySelector(`details[data-material-detail="${CSS.escape(path)}"]`);
      if (detail) detail.open = true;
    }
    if (focusedDetail) this.host.querySelector(`details[data-material-detail="${CSS.escape(focusedDetail)}"] summary`)?.focus({preventScroll:true});
    if (originalFocus) this.host.querySelector(originalFocus)?.focus({preventScroll:true});
    if (cursor) {
      const field=this.host.querySelector("#"+cursor.id);
      if (field) { field.focus({preventScroll:true}); field.setSelectionRange(cursor.start,cursor.end); }
    }
  }
  canDropUpload() {
    const state = this.state();
    return Boolean(this.library && this.listing && state?.mode === "add" && !this.registrationReadOnlyReason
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

    // A folder or lookup response can redraw the screen while the OS file chooser is open.
    // Bind to the input itself and retain its original destination, even if it is detached.
    const inputs = this.host.querySelectorAll("[data-material-files], [data-material-directory]");
    if (inputs.length) {
      const draft = this.currentDraft();
      const prefix = state.prefix;
      for (const input of inputs) {
        input.onchange = () => {
          if (!stillAuthorized() || !input.files.length) return;
          for (const file of input.files) draft.push({file, rel: file.webkitRelativePath || file.name, issue: ""});
          this.checkDraft(draft, prefix);
          this.render();
        };
      }
    }

    for (const input of this.host.querySelectorAll("[data-material-new-file]")) {
      const row = state.replace[this.rowIndex(input)];
      const old = row.target;
      input.onchange = () => {
        const file = input.files[0];
        if (!file || !stillAuthorized() || !state.replace.includes(row) || !sameObject(old, row.target)) return;
        row.error = fileProblem(file, parentPath(old.path), this.uploadLimits?.maxFileBytes);
        row.file = row.error ? null : file;
        this.render();
      };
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

  showModeSwitch() {
    return !this.registrationReadOnlyReason && (this.uploadLimits ? this.uploadLimits.mutationEnabled : !this.originalLimits);
  }

  libraryLayout(l) {
    let body="";
    if (!l) {
      body=this.navigationBusy?busy("ライブラリを読み込んでいます…"):this.navigationError?
        warning(this.navigationError)+button("data-material-retry","再読み込み"):'<p class="materialHelp">利用できるライブラリはありません。</p>';
    } else {
      const state=this.state(), prefix=state.prefix,parts=prefix.split("/");
      const crumb=parts.map((v,i)=>i === parts.length - 1
        ? `<h3 class="materialCrumbCurrent">${h(v)}</h3>`
        : button('data-material-folder="'+h(parts.slice(0,i+1).join("/"))+'"',v,"materialCrumbBtn")).join('<span class="materialCrumbSep" aria-hidden="true">／</span>');
      body=`<header class="materialFolderHeader"><nav class="materialCrumb" aria-label="現在のフォルダ">${crumb}</nav></header>
        ${this.showModeSwitch() ? `<div class="materialModeBar" role="group" aria-label="資料の操作">${Object.entries(modes).map(([key,name])=>button('data-material-mode="'+key+'" aria-pressed="'+(key===state.mode)+'"',name)).join("")}</div>` : ""}
        ${this.registrationReadOnlyReason ? `<p class="materialHelp" role="status" data-material-read-only>${h(this.registrationReadOnlyReason)}</p>` : this.originals && !this.uploadLimits ? '<section class="materialDraft"><h4>保存済みのファイルをRAG検索に登録</h4><p class="materialHelp">パソコンからのアップロードは現在ご利用いただけません。</p></section>' : `
        <fieldset class="materialDraftFields" ${this.uploads.view?.busy || this.mutations?.proposal ? "disabled" : ""}>
        ${state.mode==="add"?this.uploadSection():this.searchSection()}</fieldset>`}
        ${state.mode==="delete" ? "" : this.uploads.markup()}
        ${this.originals && this.listing ? this.folderTable() : ""}
        ${this.originalLimits?.canRegister && state.mode === "add" ? this.originals.historyMarkup() : ""}
        ${this.mutations && (state.mode !== "add" || this.mutations.proposal || this.mutations.receipt) ? this.mutations.markup() : ""}
        ${this.navigationError?warning(this.navigationError)+button("data-material-retry","一覧を再読み込み"):""}
        ${this.navigationBusy?busy("フォルダを読み込んでいます…"):""}
        ${this.listing && !this.originals?this.folderTable():""}`;
    }
    return `<div class="materialBrowserLayout"><section class="panel materialBrowserBody">${body}</section></div>`;
  }
  folderTable() {
    const {folders,files,nextPageToken}=this.listing;
    const state = this.state();
    const originals = this.originals, select = this.originalLimits?.canRegister && state.mode === "add";
    const query = (state.filterQuery || "").trim().toLowerCase();
    const statusFilter = originals ? (state.filterStatus || "all") : "all";
    const matchesStatus = file => {
      if (statusFilter === "all") return true;
      if (statusFilter === "registered") return isRegisteredDisplay(file);
      return !isRegisteredDisplay(file);
    };
    const visibleFolders = statusFilter === "all"
      ? (query ? folders.filter(f => f.name.toLowerCase().includes(query)) : folders)
      : [];
    const visibleFiles = files.filter(f => (!query || f.name.toLowerCase().includes(query)) && matchesStatus(f));
    const combined = [
      ...visibleFolders.map(f => ({ kind: "folder", item: f })),
      ...visibleFiles.map(f => ({ kind: "file", item: f })),
    ];
    const totalPages = Math.max(1, Math.ceil(combined.length / PAGE_SIZE));
    const currentPage = Math.min(Math.max(1, state.page || 1), totalPages);
    state.page = currentPage;
    const start = (currentPage - 1) * PAGE_SIZE;
    const pageItems = combined.slice(start, start + PAGE_SIZE);
    const rows = pageItems.map(entry => {
      if (entry.kind === "folder") {
        const f = entry.item;
        return `<tr><td class="materialNameCell"><button type="button" class="materialFolderRow" data-material-folder="${h(f.path)}"><span class="materialFolderIcon" aria-hidden="true">📁</span><span class="materialFolderName">${h(f.name)}</span><span class="materialFolderChev" aria-hidden="true">›</span></button></td><td class="materialStatusCell"><span class="materialFolderBadge">フォルダ</span></td><td class="materialSizeCell">—</td>${originals ? '<td class="materialActionCell"></td>' : ""}</tr>`;
      }
      const f = entry.item;
      return originals ? originals.row(f, byteLabel(f.size), select) : `<tr><td class="materialNameCell"><span class="originalFileName" title="${h(f.name)}">${h(f.name)}</span></td><td class="materialStatusCell">ファイル</td><td class="materialSizeCell">${byteLabel(f.size)}</td></tr>`;
    });
    let guidance = "";
    if (select && !this.uploadLimits) {
      if (files.some(file => originals.eligible(file))) guidance = "「未登録」のファイルにチェックを入れて登録できます。";
      else if (files.length) guidance = "表示中のファイルに新しく登録できるものはありません。";
      else if (folders.length) guidance = "フォルダを開いて、登録するファイルを選んでください。";
    }
    const registeredCount = originals ? files.filter(f => isRegisteredDisplay(f)).length : 0;
    const unregisteredCount = originals ? files.length - registeredCount : 0;
    const filters = originals && files.length ? `<div class="materialFilterTabs" role="group" aria-label="状態で絞り込み">
      ${[["all","すべて",files.length],["unregistered","未登録",unregisteredCount],["registered","登録済み",registeredCount]].map(([k,label,cnt]) =>
        `<button type="button" class="materialFilterTab" data-material-filter-status="${k}" aria-pressed="${statusFilter === k}">${label}<span>${cnt}</span></button>`).join("")}</div>` : "";
    const toolbar = `<div class="materialDirToolbar"><div class="materialDirHeading"><h4>フォルダ内の資料</h4><span class="materialDirCount">${folders.length ? folders.length + "フォルダ・" : ""}${files.length}ファイル</span></div>
      ${files.length || folders.length ? `<div class="materialDirControls"><input id="material-dir-search" class="materialDirSearch" type="search" data-material-filter-query value="${h(state.filterQuery || "")}" placeholder="このフォルダ内を検索…" autocomplete="off">${filters}</div>` : ""}</div>`;
    const dropAttr = this.canDropUpload() ? "data-material-dropzone" : "";
    const emptyMsg = files.length || folders.length ? '<p class="materialHelp">条件に一致する資料はありません。</p>' : '<p class="materialHelp">このフォルダは空です。上のエリアまたは一覧にファイル・フォルダをドロップして追加できます。</p>';
    const end = Math.min(start + PAGE_SIZE, combined.length);
    const pageNumbers = (() => {
      if (totalPages <= 7) return Array.from({ length: totalPages }, (_, i) => i + 1);
      const set = new Set([1, totalPages, currentPage - 1, currentPage, currentPage + 1].filter(p => p >= 1 && p <= totalPages));
      const sorted = [...set].sort((a, b) => a - b);
      const out = [];
      for (const p of sorted) {
        if (out.length && p - out[out.length - 1] > 1) out.push("…");
        out.push(p);
      }
      return out;
    })();
    const pageButtons = totalPages > 1 ? `<div class="materialPageBtns">
      <button type="button" class="materialPageBtn" data-material-page="${currentPage - 1}" ${currentPage <= 1 ? "disabled" : ""}>‹ 前へ</button>
      ${pageNumbers.map(p => p === "…"
        ? `<span class="materialPageEllipsis" aria-hidden="true">…</span>`
        : `<button type="button" class="materialPageBtn${p === currentPage ? " active" : ""}" data-material-page="${p}" aria-current="${p === currentPage ? "page" : "false"}">${p}</button>`).join("")}
      <button type="button" class="materialPageBtn" data-material-page="${currentPage + 1}" ${currentPage >= totalPages ? "disabled" : ""}>次へ ›</button></div>` : "";
    const pager = combined.length ? `<div class="materialPager" data-material-pager><span>全 ${combined.length} 件中 ${start + 1}〜${end} 件を表示（1ページ ${PAGE_SIZE} 件）</span>${pageButtons}</div>` : "";
    return `<section class="materialDirectory${originals ? " materialDirectoryOriginals" : ""}" ${dropAttr}>${toolbar}${guidance ? `<p class="materialHelp">${h(guidance)}</p>` : ""}${rows.length?`<table><thead><tr><th>名前</th><th>${originals ? "RAG状態" : "種類"}</th><th>サイズ</th>${originals ? '<th class="materialActionCol"></th>' : ""}</tr></thead><tbody>${rows.join("")}</tbody></table>`:emptyMsg}
      ${pager}
      ${nextPageToken && currentPage === totalPages ? button("data-material-more","続きを読み込む","ghostButton",this.navigationBusy):""}
      ${select && files.length ? originals.selectionMarkup() : ""}</section>`;
  }
  uploadSection() {
    const rows=this.currentDraft(), ready=rows.filter(row=>!row.issue).length;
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
      ${rows.length?`<div class="materialDraftTray"><div class="materialDraftTrayHead"><p class="materialCount">追加予定：${rows.length} 件（対象 ${ready} 件）</p><div class="materialActions">${rows.length > 1 ? button("data-material-clear-draft", "すべてクリア") : ""}${this.uploadButton(rows.length, ready === rows.length)}</div></div><ul class="materialDraftList">${rows.map((row,i)=>`<li data-material-draft-file><div><strong>${h(row.rel)}</strong><small class="${row.issue ? "materialBrowserError" : ""}">${h(row.issue||byteLabel(row.file.size))}</small></div>${button('data-material-remove-file="'+i+'"',"外す")}</li>`).join("")}</ul></div>`:""}
    </div>`;
  }
  uploadButton(count, valid) {
    if (!this.uploadLimits || !count) return "";
    return button("data-material-upload-start", count+"件をアップロード", "primaryButton",
      !valid || !this.listing || !this.uploads.view?.historyReady || this.uploads.view?.library !== this.library || this.uploads.view.busy);
  }
  replacementAction(batch, busy) {
    const existing = this.mutations?.rows.some(row => row.operationId === batch.batchId);
    return button("data-material-replacement-review", existing ? "差し替えの受付を表示" : "差し替え内容を確認",
      existing ? "ghostButton" : "primaryButton", busy || !this.mutations?.ready || this.mutations.busy || Boolean(this.mutations.proposal));
  }
  reviewReplacement() {
    const v = this.uploads.view, b = v?.batch;
    if (!this.mutations || !v?.historyReady || v.busy || !b || b.mode !== "replace" || b.state !== "awaiting_confirmation"
        || v.registration && (v.registration.error || v.registration.receipt?.state !== "not_started")) return;
    const files = b.files.filter(f => f.status === "uploaded");
    if (!files.length || files.some(f => !f.old?.docId || !f.old.generation) || b.files.some(f => !["uploaded","excluded"].includes(f.status))) return;
    this.mutations.review("replace", files.map(f => ({fileId:f.fileId, old:f.old})), b.batchId, files.map(f => f.targetPath));
    this.focusReview();
  }
  deletionRows() {
    const rows = this.state().delete;
    if (rows.some(r => r.loading || r.query.trim() && (!r.target || !r.result?.complete || r.result.truncated))) return [];
    const chosen = rows.filter(r => r.target).map(r => r.target);
    if (chosen.some(t => !this.eligible(t, "delete"))
        || new Set(chosen.map(t => t.docIds[0])).size !== chosen.length) return [];
    return chosen;
  }
  reviewDeletion() {
    const chosen = this.deletionRows();
    if (!this.mutations || !chosen.length || chosen.length > this.uploadLimits.maxFiles) return;
    this.mutations.review("delete", chosen.map(t => ({fileId:crypto.randomUUID(), deleteSelection:t.deleteSelection,
      old:{path:t.path, docId:t.docIds[0], generation:t.generation}})));
    this.focusReview();
  }
  focusReview() {
    this.host.querySelector("[data-material-mutation-cancel]")?.focus({preventScroll:false});
  }
  searchSection() {
    const state=this.state(), mode=state.mode,rows=state[mode];
    const deletions = mode === "delete" && this.mutations ? this.deletionRows() : [];
    const duplicate = mode === "replace" && duplicateReplacement(rows);
    return `<section class="materialDraft"><h4>${mode==="replace"?"資料を差し替える":"削除する資料を探す"}</h4>
      <p class="materialHelp">${mode==="replace"?(this.mutations?"旧資料を探し、各資料の下で新版を選んでください。アップロード後に差し替え内容を確認できます。":this.uploadLimits?"旧資料を探し、その下で新版を選んでください。旧資料はそのまま保管されます。":"このライブラリで旧資料を検索し、その直下に新版を指定します。ここでは照合と選択まで行えます。"):this.mutations?"削除したいファイル名を入力してください。原本と検索登録を照合してから、削除する内容を確認できます。":"このライブラリ全体で原本と検索登録を照合します。ここでは対象の確認まで行えます。"}</p>
      ${rows.map((row,i)=>this.pair(row,i,mode)).join("")}
      ${button("data-material-plus",mode==="replace"?"＋ 差し替える資料を追加":"＋ ファイル名を追加")}
      ${duplicate ? warning(duplicate.file.name + " は別の行と保存先が重複しています。新版のファイル名を変更してください。") : ""}
      ${mode==="delete" && this.mutations ? button("data-material-delete-review",
        deletions.length ? deletions.length+"件の削除内容を確認" : "削除内容を確認", "primaryButton",
        !deletions.length || deletions.length > this.uploadLimits.maxFiles || !this.mutations.ready || this.mutations.busy || this.mutations.proposal) : ""}
      ${mode==="replace" ? this.uploadButton(rows.filter(r=>r.target && r.file).length, !duplicate && rows.every(r=>!r.query.trim() || r.target && r.file)) : ""}</section>`;
  }
  startUpload() {
    const library = this.library, state = this.state(), mode = state.mode;
    if (!this.listing || !this.uploadLimits || this.uploads.view?.library !== library || mode === "delete") return;
    if (mode === "replace") {
      const pairs = state.replace.filter(r => r.target && r.file);
      if (duplicateReplacement(pairs) || state.replace.some(r => r.query.trim() && !(r.target && r.file))) return;
      const selections = pairs.map(r => ({file:r.file, relativePath:r.file.name,
        old:{path:r.target.path, docId:r.target.docIds[0], generation:r.target.generation}}));
      return this.uploads.start(mode, library.folder, selections, () => {
        state.replace = state.replace.filter(row => !pairs.includes(row));
        if (!state.replace.length) state.replace.push(draftRow());
      });
    }
    const draft = this.currentDraft(), selected = draft.slice();
    if (selected.some(row => row.issue)) return;
    return this.uploads.start(mode, state.prefix, selected.map(r => ({file:r.file, relativePath:r.rel})), () => {
      for (const row of selected) {
        const index = draft.indexOf(row);
        if (index >= 0) draft.splice(index, 1);
      }
    });
  }
  pair(row,i,mode) {
    const result=row.result;
    return `<article class="materialPair" data-material-pair="${i}"><div class="materialPairHeading"><label for="material-query-${i}">旧ファイル名</label>
      ${this.state()[mode].length>1?button("data-material-remove-pair","この行を外す","linkButton"):""}</div>
      <div class="materialQuery"><input data-material-query id="material-query-${i}" type="search" value="${h(row.query)}" placeholder="ファイル名またはその一部" autocomplete="off">
      ${button("data-material-find",row.loading?"照合中…":"資料を探す","ghostButton",row.loading)}</div>
      ${row.error?warning(row.error):""}
      ${result?`<div data-material-results>${!result.complete?warning("照合を完了できませんでした。再検索してください。"):result.truncated?warning("候補が多いため、ファイル名を絞ってください。"):""}
         ${result.matches.length>1 && result.complete && !result.truncated?'<p class="materialHelp">保存先を確認して1件選択してください。</p>':""}
         ${result.matches.map((found,k)=>this.candidate(row,found,k,mode)).join("")}
         ${!result.matches.length && result.complete && !result.truncated?'<p>該当する資料はありません。新しい資料は「新規追加」から選択できます。</p>':""}</div>`:""}</article>`;
  }
  eligible(found, mode) {
    if (mode === "delete" && this.mutations)
      return found.selectable && /^[0-9a-f]{64}$/.test(found.deleteSelection || "") &&
        found.sourceStatus === "present" && found.indexStatus === "present" && Boolean(found.generation) && found.docIds.length === 1;
    return selectMode(found,mode);
  }
  candidate(row,found,index,mode) {
    const selected=row.target?.path===found.path;
    const other=this.state()[mode].some(r=>r!==row && r.target?.path===found.path);
    const enabled=row.result.complete && !row.result.truncated && this.eligible(found,mode) && !other;
    return `<div data-material-result class="materialCandidate${selected?" chosen":""}">
      <label><input type="checkbox" data-material-match="${index}" ${selected?"checked":""} ${enabled?"":"disabled"}><strong>${h(found.name)}</strong></label>
      <code class="materialUri">${h(found.uri)}</code><div class="materialTags">${statusTags(found)}</div>
      ${found.docIds.length?`<details><summary>文書IDを確認</summary>${found.docIds.map(id=>`<code class="materialUri">${h(id)}</code>`).join("")}</details>`:""}
      ${other?'<small>ほかの行で選択済みです。</small>':!enabled&&row.result.complete&&!row.result.truncated?`<small>${h(found.deleteReason || "資料を特定できるまで選択できません。")}</small>`:""}
      ${mode==="replace"&&selected?`<div class="materialPairFile"><span>差し替え用の新版</span><label class="materialPickerButton">${row.file?"新版を選び直す":"新版を選ぶ"}<input class="srOnly" type="file" data-material-new-file aria-label="${h(found.name)}の新版を選ぶ" accept=".pdf,.docx,.pptx,.xlsx,.txt"></label>
      ${row.file?`<strong>${h(row.file.name)} <small>${byteLabel(row.file.size)}</small></strong>`:""}</div>`:""}</div>`;
  }

  closeDetailModal() {
    const prev = this.detailPath;
    if (!prev) return;
    this.detailPath = "";
    this.render();
    this.host.querySelector(`[data-material-detail-open="${CSS.escape(prev)}"]`)?.focus({preventScroll:true});
  }
  rowIndex(el) {return Number(el.closest("[data-material-pair]")?.dataset.materialPair);}
  async click(event) {
    if (event.target.matches("[data-material-detail-backdrop]")) {
      this.closeDetailModal(); return;
    }
    const b=event.target.closest("button");
    if (!b || !this.host.contains(b)) return;
    const d=b.dataset;
    if (d.materialDetailOpen) {
      this.detailPath = d.materialDetailOpen;
      this.render();
      this.host.querySelector("[data-material-detail-close]")?.focus({preventScroll:true});
      return;
    }
    if ("materialDetailClose" in d) { this.closeDetailModal(); return; }
    if ("materialUploadDismiss" in d) { this.uploads.dismissCompleted(); return; }
    if (d.materialBu) return this.selectBu(d.materialBu);
    if ("materialRetry" in d) return this.library ? this.openFolder(this.state().prefix, this.listingRetry?.more || false, this.listingRetry?.pages || 1) : this.selectBu(this.bu);
    if (d.materialLibrary||d.materialOpen) return this.selectLibrary(d.materialLibrary||d.materialOpen);
    if (!this.library) return;
    const state=this.state();
    if ("materialOriginalReview" in d) { this.originals?.review(); this.host.querySelector("[data-material-original-confirm]")?.focus(); return; }
    if ("materialOriginalClear" in d) { this.originals?.clearSelection(); return; }
    if (d.materialFilterStatus) { state.filterStatus = d.materialFilterStatus; state.page = 1; this.render(); return; }
    if (d.materialPage) { state.page = Number(d.materialPage); this.render(); return; }
    if ("materialOriginalCancel" in d && this.originals && !this.originals.busy) { this.originals.proposal=null; this.render(); return; }
    if ("materialOriginalConfirm" in d) {
      const originals = this.originals;
      await originals?.submit();
      if (originals && originals === this.originals)
        this.host.querySelector(originals.error ? "[data-original-error]" : "[data-original-receipt]")?.focus();
      return;
    }
    if ("originalRefresh" in d) return this.originals?.loadHistory();
    if ("originalOlder" in d) return this.originals?.loadHistory("", true);
    if ("originalRetry" in d) return this.originals?.progress?.run("retry");
    if ("originalResume" in d) return this.originals?.progress?.run("resume", d.dispatchToken);
    if ("materialDeleteReview" in d) return this.reviewDeletion();
    if ("materialReplacementReview" in d) return this.reviewReplacement();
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
    if (d.materialFolder) return this.openFolder(d.materialFolder);
    if ("materialMore" in d) return this.openFolder(state.prefix,true);
    if (d.materialMode && this.showModeSwitch() && Object.hasOwn(modes, d.materialMode)) {
      if (this.mutations?.proposal && !this.mutations.busy) this.mutations.cancel();
      state.mode=d.materialMode;this.render();return;
    }
    if ("selectFiles" in d || "selectDir" in d) {
      this.host.querySelector("selectDir" in d?"[data-material-directory]":"[data-material-files]").click();return;
    }
    if ("materialRemoveFile" in d) {
      this.currentDraft().splice(Number(d.materialRemoveFile),1);this.checkDraft();this.render();return;
    }
    if ("materialClearDraft" in d) {
      this.currentDraft().length = 0; this.render(); return;
    }
    const rows=state[state.mode];if (!Array.isArray(rows)) return;
    const index=this.rowIndex(b);
    if ("materialPlus" in d) {rows.push(draftRow());this.render();const fields=this.host.querySelectorAll("[data-material-query]");fields[fields.length-1].focus();}
    if ("materialRemovePair" in d) {rows.splice(index,1);this.render();}
    if ("materialFind" in d) return this.lookup(index);
  }
  input(event) {
    if (event.isComposing) return;
    const el=event.target;
    if (el.matches("[data-material-filter-query]")) {
      const state = this.state();
      if (!state) return;
      state.filterQuery = el.value;
      state.page = 1;
      this.render();
      return;
    }
    if (!el.matches("[data-material-query]")) return;
    const row=this.state()[this.state().mode][this.rowIndex(el)];
    row.query=el.value;row.requestId++;row.loading=false;
    if (row.result || row.error || row.target || row.term) {
      row.result=null;row.target=null;row.term="";row.error="";row.file=null;
      const i=this.rowIndex(el),pos=el.selectionStart;
      this.render();
      const next=this.host.querySelector(`[data-material-pair="${i}"] [data-material-query]`);next.focus();next.setSelectionRange(pos,pos);
    } else {
      const find=el.closest("[data-material-pair]").querySelector("[data-material-find]");find.disabled=false;find.textContent="資料を探す";
    }
  }
  checkDraft(draft = this.currentDraft(), prefix = this.state().prefix) {
    const known=new Set();
    // The current directory listing can be paginated. The server performs the authoritative
    // collision check when uploads are introduced; only reject duplicates in this draft here.
    for (const row of draft) {
      const key=targetKey(row.rel);
      row.issue=fileProblem(row.file, prefix, this.uploadLimits?.maxFileBytes, row.rel) || (known.has(key)?"同じ保存先が既に選ばれています。":"");
      if (!row.issue) known.add(key);
    }
  }
  change(event) {
    const el=event.target,state=this.state();
    if (!state) return;
    if (el.matches("[data-material-original]")) {
      this.originals?.toggle(this.listing?.files.find(f => f.path === el.dataset.materialOriginal), el.checked);
      return;
    }
    if (el.matches("[data-original-history]")) { void this.originals?.loadHistory(el.value); return; }
    if (el.matches("[data-material-mutation-select]")) { void this.mutations?.select(el.value); return; }
    if (el.matches("[data-material-receipt-choice]")) { if (this.mutations?.proposal) this.mutations.cancel(); void this.uploads.history(this.uploads.view, el.value); return; }

    const row=state[state.mode]?.[this.rowIndex(el)];
    if (!row) return;
    if (el.matches("[data-material-match]")) {
      const found=row.result?.matches[Number(el.dataset.materialMatch)];
      if (!found || !row.result.complete || row.result.truncated || !this.eligible(found,state.mode)) return;
      const duplicate=state[state.mode].some(r=>r!==row && r.target?.path===found.path);
      if (duplicate) return;
      row.target=el.checked?found:null;row.file=null;row.error="";this.render();
    }
  }
}
