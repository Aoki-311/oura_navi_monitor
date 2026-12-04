const api = "/api/admin/rag-versions";
const libraryLabels = {
  product_base: "製品基本資料", product_knowledge: "製品ナレッジ",
  lcs_common_knowledge: "共通知識", lcs_competitor: "競合製品資料",
};
const descriptions = {
  prepared: "旧資料と新版を照合し、復旧用の原文を保管します。",
  deleting: "旧資料を検索対象から取り除いています。",
  deleted: "旧版を削除済み。登録した新版だけを増分インポートします。",
  importing: "旧版を削除済み。新版のインポート処理中です。",
  import_failed: "旧版を削除済み。新版のインポートに失敗しました。同じ換版のまま新版を再試行できます。",
  verify_new: "新版が検索結果に現れるまで確認します。",
  await_citation: "新版の索引と引用先を最終確認します。",
  restore_start: "旧版の復旧インポートを開始します。",
  restoring: "旧版のインポート処理を確認します。",
  restore_failed: "旧版の復旧インポートに失敗しました。保管した同じ旧版で再試行できます。",
  parked: "旧版の復旧を保留しました。この資料の復旧用原文は保管されています。同じライブラリの別資料を処理できます。",
  verify_old: "復旧した旧版の検索結果を確認します。",
  remove_new: "旧版の復旧後、新版の索引を取り除きます。",
  await_old_citation: "復旧した旧版の索引と引用先を最終確認します。",
  completed: "換版完了。新版の索引と検索結果を確認しました。", restored: "旧版への復旧完了", cancelled: "取消済み",
};
const nextLabels = {
  prepared: "削除前の照合と復旧準備", deleting: "旧版の削除を実行・確認",
  deleted: "新版をインポート", import_failed: "新版のインポートを再試行",
  importing: "インポート結果を確認", verify_new: "新版の検索結果を確認",
  restore_start: "旧版をインポート", restoring: "復旧状況を確認",
  restore_failed: "旧版の復旧を再試行",
  verify_old: "旧版の検索結果を確認", remove_new: "新版の削除を実行・確認",
  await_citation: "新版を最終確認", await_old_citation: "復旧を最終確認",
};
// Browser receipts speed up reconnects after an ambiguous POST. Registered runs
// and outstanding commands are always recovered from the server as well.
const prefix = "monitor.ragVersion.";
const validKey = (key) => typeof key === "string" && /^[A-Za-z0-9_-]{16,64}$/.test(key);
const validCommandId = (id) => typeof id === "string" && /^[a-f0-9]{32}$/.test(id);
const versioned = record => Number.isSafeInteger(record?.revision) && record.revision >= 0;
const reloadVersion = "操作対象の版番号を確認できません。画面を再読み込みしてから操作してください。";
const tabMemory = new Map();
function tabGet(key) {
  try { return sessionStorage.getItem(key) ?? tabMemory.get(key); } catch { return tabMemory.get(key); }
}
function tabSet(key, value) {
  if (value == null) tabMemory.delete(key); else tabMemory.set(key, value);
  try {
    if (value == null) sessionStorage.removeItem(key); else sessionStorage.setItem(key, value);
  } catch { /* Server-side records remain available when browser storage is disabled. */ }
}

const terminal = new Set(["completed", "restored", "cancelled"]);
const forwardStages = new Set(["prepared","deleting","deleted","importing","import_failed","verify_new","await_citation"]);
const parkable = new Set(["restore_failed","verify_old","remove_new","await_old_citation","restore_start"]);
function diagnosticText(info) {
  if (!info) return "";
  const labels = {
    waiting: "索引の反映または進行中の処理を待っています。",
    permission: "実行アカウントの権限を確認してから、同じ処理を再開してください。",
    temporary: "一時的なサービス障害です。時間をおいて同じ処理を再試行してください。",
    material: "原文の保存先、引用リンク、資料の登録内容を確認してください。",
    source_missing: "旧版の原文がありません。復旧用の保管コピーから再試行してください。",
    index_timeout: "旧版の索引を確認できません。新版の削除を保留しています。旧版の復旧を再試行してください。",
    review: "クラウドの処理結果を確認できません。再読込後も続く場合は運用担当に確認してください。",
  };
  return [labels[info.category], info.httpStatus && "HTTP " + info.httpStatus,
    info.codes?.length && "RPC " + info.codes.join(", "),
    Number.isInteger(info.failureCount) && "失敗件数（報告値） " + info.failureCount,
    Number.isInteger(info.sampleCount) && "エラー例 " + info.sampleCount + " 件"].filter(Boolean).join(" ／ ");
}

export class MaterialsPage {
  constructor(root, { signal }) {
    this.root = root;
    this.signal = signal;
  }

  load() {
    const host = document.createElement("div");
    host.className = "materialsPage";
    host.innerHTML = `
<div class="pageHeading"><div><h2>LCS 資料の差し替え（旧画面）</h2><a href="/dashboard?page=materials">資料管理に戻る</a></div>
<button type="button" id="reload" class="ghostButton">再読込</button></div>
<div class="materialsGrid">
<form id="replacement" class="panel"><div class="panelHead"><h3>資料の換版</h3></div>
<label>ライブラリ<select name="library" required></select></label><p id="libraryTarget" class="materialHint"></p>
<fieldset id="intake">
<label>資料名で検索<input type="search" name="documentSearch" autocomplete="off"></label>
<label>差し替える旧資料<select name="oldDocument" required><option value="">資料を選択</option></select></label>
<p id="listStatus" class="materialHint" role="status"></p><button id="moreDocuments" type="button" class="linkButton" hidden>続きを読み込む</button>
<label>新版ファイル<input type="file" name="newFile" accept=".pdf,.docx,.pptx,.xlsx,.txt" required></label>
<small>PDF・Word・PowerPoint・Excel は 30 MiB まで。テキストは 2.5 MB まで。</small>
<div class="materialActions"><button id="preview" type="submit" class="primaryButton" disabled>換版内容を確認</button></div>
</fieldset></form>
<section class="panel"><section id="previewReceipt" hidden><div class="panelHead"><h3>換版内容の確認</h3></div><p id="comparison"></p><p>旧資料と同じ SharePoint フォルダーに、上記の新版ファイル名で原文を配置してください。<a id="citationTarget" target="_blank" rel="noopener noreferrer" hidden>新版の引用リンクを開く</a></p><p>開始すると、この旧資料が新版に置き換わります。</p>
<button id="register" type="button" class="primaryButton" disabled>換版を開始</button></section>
<div class="panelHead" id="progressHeading"><h3>処理状況</h3></div>
<ol class="progressTrack" aria-label="換版の進捗" hidden><li>照合</li><li>旧版削除</li><li>新版取込</li><li>検索確認</li></ol>
<p id="details" aria-live="polite"></p><p id="notice" role="status"></p>
<div class="materialActions"><button type="button" id="resumeCommand" class="primaryButton" hidden>登録済みの処理を再開</button>
<button type="button" id="next" class="primaryButton" hidden>処理を続ける</button>
<button type="button" id="restore" class="ghostButton" hidden>旧版を復旧</button>
<button type="button" id="park" class="ghostButton" hidden>復旧を保留して他の資料を処理</button>
<button type="button" id="cancel" class="dangerButton" hidden>登録を取り消す</button></div>
<section id="parkedSection" hidden><h4>保留中の旧版復旧</h4><ul id="parkedRuns"></ul></section></section></div>`;
    this.root.replaceChildren(host);
    return mount(host, this.signal);
  }
}

function mount(host, signal) {
  const form = host.querySelector("#replacement");
  const byId = id => host.querySelector("#" + id);
  const library = () => form.elements.library.value;
  const storageKey = part => prefix + part + "." + library();
  const catalog = new Map();
  const documents = new Map();
  let docsLibrary = "", nextToken = "", preparedUpload = null;
  let documentsKnown = false;
  let oldName = "", newName = "";
  let preview = null, job = null, busy = false, currentKnown = false;
  let activeRuns = new Set(), openLibraries = new Set(), parkedRuns = [];
  let canResume = false, workerReady = false, workerMessage = "", pollTimer;
  function receipt(part) {
    try {
      const item = JSON.parse(tabGet(storageKey(part)));
      if (!item || (!validKey(item.key) && !validCommandId(item.id))) return null;
      if (!validCommandId(item.id)) delete item.id;
      return item;
    } catch { return null; }
  }

  function remember(part, value) {
    tabSet(storageKey(part), value ? JSON.stringify(value) : null);
  }

  async function http(path, body, key = "") {
    const file = body instanceof File;
    const response = await fetch(api + path, {
      method: body === undefined ? "GET" : "POST", credentials: "same-origin", cache: "no-store",
      signal: AbortSignal.any([signal, AbortSignal.timeout(file ? 120000 : 20000)]),
      headers: { Accept: "application/json", ...(body === undefined ? {} : {"Content-Type": file ? "application/octet-stream" : "application/json"}),
        ...(key ? {"X-Command-Key": key} : {}) },
      ...(body === undefined ? {} : {body: file ? body : JSON.stringify(body)}),
    });
    let data;
    try { data = await response.json(); } catch { /* IAP may return HTML after session expiry. */ }
    if (!response.ok || data === undefined) {
      const message = typeof data?.detail === "string" ? data.detail : response.status === 422
        ? "選択した資料と新版ファイルの形式・名前を確認してください。"
        : "接続状態と管理者権限を確認してください。";
      throw Object.assign(new Error(message), {status: response.status});
    }
    return data;
  }

  function render() {
    const stage = job?.stage;
    const pending = receipt("pending");
    const locked = busy || pending || !currentKnown || !library();
    const active = job && !terminal.has(stage) && stage !== "parked";
    for (const option of form.elements.library.options) {
      const hasParked = parkedRuns.some(item => item.library === option.value);
      option.textContent = catalog.get(option.value) + (activeRuns.has(option.value) ? "（処理中）" : hasParked ? "（保留あり）" : "");
    }
    const intakeClosed = !workerReady || !openLibraries.has(library());
    byId("libraryTarget").textContent = library() && intakeClosed ? workerMessage || "新しい換版の受付は停止中です。" : "";
    byId("intake").hidden = intakeClosed || !!active;
    byId("details").dataset.stage = stage || "";
    const progress = host.querySelector(".progressTrack");
    const step = [["prepared"], ["deleting"], ["deleted","importing","import_failed"], ["verify_new","await_citation","completed"]].findIndex(stages => stages.includes(stage));
    progress.hidden = step < 0;
    [...progress.children].forEach((li, index) => {
      li.classList.toggle("done", index < step || stage === "completed");
      if (index === step && stage !== "completed") li.setAttribute("aria-current", "step");
      else li.removeAttribute("aria-current");
    });
    byId("details").textContent = job ? [
      descriptions[stage] || "処理段階を確認できません。再読込してください。",
      describeFiles(job), ownershipSummary(job), job.failureReason, diagnosticText(job.diagnostic), !versioned(job) && reloadVersion,
    ].filter(Boolean).join("\n") : !currentKnown ? "登録状況を確認しています。" : "進行中の換版はありません。";
    byId("previewReceipt").hidden = !preview || !!active || intakeClosed;
    byId("progressHeading").hidden = !byId("previewReceipt").hidden;
    byId("details").hidden = !byId("previewReceipt").hidden;
    byId("comparison").textContent = preview ? [describeFiles(preview), ownershipSummary(preview)].filter(Boolean).join("\n") : "";
    const citation = preview?.sourceUrl || preparedUpload?.source_url;
    const citationLink = byId("citationTarget");
    citationLink.hidden = !preview || !/^https:\/\//i.test(citation || "");
    if (!citationLink.hidden) citationLink.href = citation;
    else citationLink.removeAttribute("href");
    byId("preview").disabled = !!(locked || intakeClosed || active || !selectedDoc()?.version || !form.elements.newFile.files.length || preview);
    byId("register").disabled = !!(locked || intakeClosed || !versioned(preview) || active);
    const actionLocked = locked || !workerReady || !job?.runId || !versioned(job);
    byId("next").textContent = forwardStages.has(stage) && stage !== "import_failed" ? "換版を続ける" : nextLabels[stage] || "処理を続ける";
    byId("next").hidden = !workerReady || !nextLabels[stage];
    byId("next").disabled = !!(actionLocked || !nextLabels[stage]);
    byId("restore").hidden = !workerReady || !["deleting","deleted","import_failed","verify_new","await_citation"].includes(stage);
    byId("restore").disabled = !!(actionLocked || byId("restore").hidden);
    byId("cancel").hidden = !workerReady || stage !== "prepared";
    byId("cancel").disabled = !!(actionLocked || byId("cancel").hidden);
    byId("park").hidden = !workerReady || !parkable.has(stage);
    byId("park").disabled = !!(actionLocked || !parkable.has(stage));
    const held = parkedRuns.filter(item => item.library === library());
    byId("parkedSection").hidden = !held.length;
    byId("parkedRuns").replaceChildren(...held.map(item => {
      const li = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = "保留中の復旧を再開";
      button.disabled = Boolean(locked || !workerReady || active || !versioned(item));
      button.onclick = () => run(() => submit("/" + encodeURIComponent(item.library), {
        action:"recall", digest:item.id, runId:item.runId, stage:"parked", revision:item.revision,
      }, "advance"));
      button.className = "ghostButton";
      const info = [item.oldFilename || item.oldId, diagnosticText(item.diagnostic)];
      li.append(info.filter(Boolean).join(" ／ ") + "　", button);
      return li;
    }));
    byId("reload").disabled = busy;
    byId("resumeCommand").hidden = !workerReady || !pending || !canResume;
    byId("resumeCommand").disabled = busy;
    form.elements.library.disabled = busy;
    form.querySelectorAll("fieldset").forEach(fieldset => { fieldset.disabled = locked || active; });
    window.clearTimeout(pollTimer);
    const watching = pending || (active && !job.diagnostic && !stage.endsWith("_failed"));
    if (!signal.aborted && !busy && watching && !document.hidden) {
      pollTimer = window.setTimeout(() => { if (!document.hidden) run(() => reload()); }, 8000);
    }
  }

  function selectedDoc() {
    return documents.get(form.elements.oldDocument.value);
  }
  function ownershipSummary(record) {
    if (!record.ownership) return "";
    const labels = {legacy_missing: "登録なし", legacy_registry: "旧台帳で確認済み", resolved: "製品を特定", ambiguous: "候補が複数", unresolved: "製品未特定"};
    return "製品との対応　旧資料：" + (labels[record.ownership.old] || "未確認") + " ／ 新版：" + (labels[record.ownership.new] || "未確認");
  }
  function describeFiles(record) {
    const previewing = !record.runId;
    const from = record.filenames?.old || (previewing && oldName) || documents.get(record.request?.old_id)?.filename;
    const to = record.filenames?.new || (previewing && newName);
    return [from && "旧資料　" + from, to && "新版　" + to].filter(Boolean).join("\n");
  }
  async function run(fn) {
    if (busy) return;
    busy = true; render(); byId("notice").textContent = ""; byId("notice").dataset.error = "false";
    try { await fn(); }
    catch (err) {
      if (signal.aborted) return;
      byId("notice").dataset.error = "true";
      byId("notice").textContent = err.name === "TimeoutError" || err instanceof TypeError
        ? "通信結果を確認できません。「再読込」で処理状況を確認してください。" : err.message;
    } finally { busy = false; render(); }
  }

  function accept(result, kind) {
    if (result?.request?.library !== library()) return;
    if (kind === "preview" || (!result.runId && result.stage === "prepared")) {
      preview = result;
      byId("notice").textContent = versioned(preview) ? "旧資料と新版を確認しました。" : reloadVersion;
    } else {
      preview = null;
      job = result;
      clearSelection();
      documentsKnown = false;
      if (job.monitoringPaused) {
        byId("notice").textContent = "自動確認の時間に達しました。現在の段階は保存されています。下の操作ボタンで同じ換版の確認を続けてください。";
      }
      if (terminal.has(job.stage) || job.stage === "parked") activeRuns.delete(library());
      else activeRuns.add(library());
    }
  }

  async function finish(pending, {resume = false, observeOnly = false} = {}) {
    let path = "/commands/" + encodeURIComponent(pending.id);
    if (!pending.id) {
      const found = await http("/commands/by-key/" + encodeURIComponent(pending.key));
      if (!validCommandId(found?.commandId)) throw new Error("操作番号を確認できません。");
      pending.id = found.commandId;
      remember("pending", pending);
      path = "/commands/" + encodeURIComponent(pending.id);
    }
    for (let attempt = 0; attempt < 6; attempt++) {
      const status = await http(path);
      if (status?.state === "done" || status?.state === "error") {
        remember("pending", null);
        remember("retry", null);
        canResume = false;
        if (status.state === "error") {
          await readCurrent();
          throw new Error([diagnosticText(status.diagnostic), status.detail].filter(Boolean).join(" ") ||
            "処理に失敗しました。現在の段階を確認してください。");
        }
        accept(status.result, pending.kind);
        return;
      }
      if (!["queued","running"].includes(status?.state)) throw new Error("操作の状態を確認できません。");
      canResume = status.canResume ?? status.state === "queued";
      if (attempt === 0 && resume && canResume) {
        await http(path + "/resume", {});
        continue;
      }
      byId("notice").textContent = diagnosticText(status.wakeDiagnostic) || (canResume
        ? "登録済みの処理は実行待ちです。「再読込」で状況を確認するか、同じ処理を再開してください。"
        : "資料管理 Job が処理中です。ページを閉じても処理は続きます。");
      if (pending.kind !== "preview") {
        await readCurrent();
        render();
      }
      if (observeOnly || attempt === 5 || signal.aborted) return;
      await new Promise(resolve => setTimeout(resolve, 1500));
    }
  }

  async function submit(path, body, kind) {
    if (receipt("pending")) throw new Error("先に実行中の操作を「再読込」で確認してください。");
    const canonical = JSON.stringify([path, body], (_key, value) => {
      if (!value || typeof value !== "object" || Array.isArray(value)) return value;
      return Object.fromEntries(Object.keys(value).sort().map(key => [key, value[key]]));
    });
    const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(canonical));
    signal.throwIfAborted();
    const fingerprint = [...new Uint8Array(hash)].map(byte => byte.toString(16).padStart(2, "0")).join("");
    const retry = receipt("retry");
    const key = retry?.fingerprint === fingerprint ? retry.key : crypto.randomUUID();
    const pending = {kind, key, fingerprint};
    canResume = false;
    remember("pending", pending);
    try {
      const result = await http(path, body, key);
      if (!validCommandId(result?.commandId)) throw new Error("操作番号を確認できません。「再読込」で確認してください。");
      pending.id = result.commandId;
      remember("pending", pending);
      if (result.wakePending) {
        canResume = true;
        throw new Error([diagnosticText(result.wakeDiagnostic), "Job の起動を確認できません。「登録済みの処理を再開」で同じ操作を続けてください。"].filter(Boolean).join(" "));
      }
    } catch (error) {
      if (error.status >= 400 && error.status < 500) remember("pending", null);
      throw error;
    }
    try { await finish(pending); }
    finally {
      if (receipt("pending")) await readCurrent();
      else await reload();
    }
  }

  async function readCurrent() {
    currentKnown = false;
    job = null;
    job = await http("/" + encodeURIComponent(library()));
    currentKnown = true;
    if (job && !terminal.has(job.stage) && job.stage !== "parked") activeRuns.add(library());
    else activeRuns.delete(library());
  }

  async function reload(resume = false, chooseActive = false) {
    currentKnown = false;
    job = null;
    const activity = await http("/activity");
    workerReady = activity.workerReady === true;
    workerMessage = activity.workerMessage || "";
    parkedRuns = activity.parked || [];
    openLibraries = new Set(Array.isArray(activity.openLibraries) ? activity.openLibraries : []);
    activeRuns = new Set(activity.runs.map(item => item.library));
    for (const item of activity.commands) activeRuns.add(item.library);
    if (chooseActive && !activeRuns.has(library())) {
      const active = [...catalog.keys()].find(key => activeRuns.has(key)) || parkedRuns[0]?.library;
      if (active) form.elements.library.value = active;
    }
    let pending = receipt("pending");
    canResume = false;
    if (!pending) {
      const command = activity.commands.find(item => item.library === library() && validCommandId(item.commandId));
      if (command) {
        pending = {id: command.commandId, kind: command.kind};
        remember("pending", pending);
      }
    }
    let error;
    if (pending) {
      try { await finish(pending, {resume, observeOnly: true}); }
      catch (err) {
        if (err.status === 404) {
          // An unacknowledged POST may still arrive. Reuse its key if the same
          // request is submitted again. Scoped keys cannot refer to another actor.
          if (!pending.id && pending.key) remember("retry", {key: pending.key, fingerprint: pending.fingerprint});
          remember("pending", null);
          preview = null;
          byId("notice").textContent = "現在のアカウントで確認できる操作を表示します。";
        } else error = err;
      }
    }
    if (!receipt("pending")) {
      const another = activity.commands.find(item => item.library === library() && item.commandId !== pending?.id && validCommandId(item.commandId));
      if (another) {
        remember("pending", {id: another.commandId, kind: another.kind});
        byId("notice").textContent = "このライブラリには別の登録済み操作があります。順番に状態を確認します。";
      }
    }
    await readCurrent();
    if (receipt("pending")) activeRuns.add(library());
    if (error) throw error;
    await loadDocuments();
  }

  function clearSelection() {
    preview = null;
    preparedUpload = null;
    oldName = newName = "";
    form.elements.newFile.value = "";
    form.elements.oldDocument.value = "";
  }

  function showDocuments() {
    const select = form.elements.oldDocument;
    const previous = select.value;
    const query = form.elements.documentSearch.value.trim().normalize("NFKC").toLocaleLowerCase("ja");
    const options = [new Option("資料を選択", "")];
    for (const doc of documents.values()) {
      const title = doc.title && doc.title !== doc.filename ? doc.title + " ／ " + doc.filename : doc.filename || doc.title;
      if (title?.normalize("NFKC").toLocaleLowerCase("ja").includes(query)) {
        const option = new Option(doc.unavailable_reason ? title + "（" + doc.unavailable_reason + "）" : title, doc.id);
        option.disabled = !doc.version;
        options.push(option);
      }
    }
    select.replaceChildren(...options);
    select.value = options.some(opt => opt.value === previous) ? previous : "";
    if (previous && select.value !== previous) clearSelection();
    byId("moreDocuments").hidden = !nextToken;
    byId("moreDocuments").textContent = query ? "未読込の資料も検索" : "続きを読み込む";
    byId("listStatus").textContent = (options.length - 1) + " 件を表示" + (nextToken ? "（続きがあります）" : "");
  }

  async function loadDocuments(more = false) {
    if (!library() || !workerReady || !openLibraries.has(library()) || (job && !terminal.has(job.stage) && job.stage !== "parked") || receipt("pending")) return;
    if (more && !nextToken) return;
    if (!more && documentsKnown && docsLibrary === library()) return;
    const token = more ? nextToken : "";
    const result = await http("/" + encodeURIComponent(library()) + "/documents" + (token ? "?page_token=" + encodeURIComponent(token) : ""));
    const previousDoc = selectedDoc();
    if (!more) documents.clear();
    for (const doc of result.items) documents.set(doc.id, doc);
    if (previousDoc && documents.get(previousDoc.id)?.version !== previousDoc.version) {
      clearSelection();
      byId("notice").textContent = "旧資料の登録内容が更新されました。対象を選び直してください。";
    }
    docsLibrary = library();
    documentsKnown = true;
    nextToken = result.next_page_token || "";
    showDocuments();
  }

  function edited() {
    preparedUpload = null;
    preview = null;
    oldName = newName = "";
    byId("notice").textContent = "";
    render();
  }

  form.elements.oldDocument.onchange = edited;
  form.elements.newFile.onchange = edited;
  form.elements.documentSearch.oninput = () => { showDocuments(); render(); };
  async function readMore() {
    const previousCount = form.elements.oldDocument.options.length;
    const query = form.elements.documentSearch.value.trim();
    const seen = new Set();
    while (nextToken) {
      if (seen.has(nextToken)) throw new Error("資料一覧の続きが取得できません。再読込してください。");
      seen.add(nextToken);
      byId("listStatus").textContent = "ライブラリから資料を読み込んでいます…";
      await loadDocuments(true);
      if (!query || form.elements.oldDocument.options.length > previousCount) break;
    }
  }
  byId("moreDocuments").onclick = () => run(readMore);
  form.elements.documentSearch.onkeydown = event => {
    if (event.key !== "Enter" || event.isComposing) return;
    event.preventDefault();
    if (nextToken) run(readMore);
  };
  form.elements.library.onchange = () => run(async () => {
    tabSet(prefix + "library", library());
    clearSelection();
    form.elements.documentSearch.value = "";
    documents.clear();
    documentsKnown = false;
    nextToken = "";
    showDocuments();
    await reload();
  });
  form.onsubmit = event => { event.preventDefault(); run(async () => {
    const file = form.elements.newFile.files[0];
    const doc = selectedDoc();
    if (!file || !doc?.version) throw new Error("旧資料と新版ファイルを選択してください。");
    if (file.name.toLowerCase().endsWith(".txt") && file.size > 2_500_000) throw new Error("テキストは 2.5 MB 以下のファイルを選択してください。");
    if (!file.size || file.size > 30 * 1024 * 1024) throw new Error("空でない 30 MiB 以下のファイルを選択してください。");
    oldName = doc.filename || doc.title;
    if (!preparedUpload) {
      byId("notice").textContent = "新版をアップロードしています…";
      const params = new URLSearchParams({filename: file.name, version: doc.version});
      preparedUpload = await http("/" + encodeURIComponent(library()) + "/documents/" + encodeURIComponent(doc.id) + "/upload?" + params, file);
    }
    newName = preparedUpload.filename;
    byId("notice").textContent = "資料の内容を確認しています…";
    await submit("/preview", preparedUpload.request, "preview");
  }).then(() => {
    if (!signal.aborted && preview && !byId("register").disabled) byId("register").focus();
  }); };
  byId("register").onclick = () => run(async () => {
    if (!versioned(preview)) throw new Error(reloadVersion);
    await submit("/start", {request: preview.request, digest: preview.id}, "replace");
  });
  byId("reload").onclick = () => run(async () => {
    documentsKnown = false;
    await (library() ? reload() : initialize());
  });
  byId("resumeCommand").onclick = () => run(() => reload(true));
  for (const action of ["next", "restore", "cancel", "park"]) byId(action).onclick = () => run(async () => {
    if (!job?.runId) return;
    if (!versioned(job)) throw new Error(reloadVersion);
    if (["prepared","deleting","remove_new"].includes(job.stage) && action === "next") {
      const target = job.stage === "remove_new" ? job.filenames?.new : job.filenames?.old;
      if (!window.confirm(`${descriptions[job.stage]}\nライブラリ：${catalog.get(library())}\n資料：${target || "登録済み資料"}\n実行しますか？`)) return;
    }
    if (action === "restore" && !window.confirm("旧版を復旧しますか？")) return;
    if (action === "park" && !window.confirm("この復旧の文書 ID と原文を予約し、他の資料を処理できるようにしますか？")) return;
    const verb = action === "next" && forwardStages.has(job.stage) ? "continue" : action;
    const body = {action: verb, digest: job.id, stage: job.stage, runId: job.runId, revision: job.revision};
    await submit("/" + encodeURIComponent(job.request.library), body, "advance");
  });

  async function initialize() {
    const libraries = await http("");
    form.elements.library.replaceChildren();
    catalog.clear();
    for (const lib of libraries.filter(item => item.bu === "lcs")) {
      const name = libraryLabels[lib.folder] || lib.folder;
      catalog.set(lib.id, name);
      form.elements.library.add(new Option(name, lib.id));
    }
    if (!catalog.size) throw new Error("本番で操作できるライブラリがありません。");
    const last = tabGet(prefix + "library");
    if (catalog.has(last)) form.elements.library.value = last;
    const legacy = tabGet("monitor.ragVersionCommand");
    if (validCommandId(legacy) && !receipt("pending")) remember("pending", {id: legacy});
    tabSet("monitor.ragVersionCommand", null);
    await reload(false, true);
  }
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && receipt("pending")) run(() => reload());
  }, {signal});
  window.addEventListener("pageshow", event => { if (event.persisted) window.location.reload(); }, {signal});
  signal.addEventListener("abort", () => window.clearTimeout(pollTimer), {once: true});
  return run(initialize);
}
