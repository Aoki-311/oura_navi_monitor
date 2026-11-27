const api = "/api/admin/rag-versions";
const form = document.querySelector("#replacement");
const byId = id => document.getElementById(id);
let preview = null;
let job = null;
let busy = false;
let currentKnown = false;
let activeRuns = new Set();
let canResume = false;
let pollTimer;
const catalog = new Map();

const descriptions = {
  prepared: "登録済み。旧版は索引に残っています。資料と復旧用原文を確認します。",
  deleting: "削除準備完了。次の操作で指定した旧 ID の索引状態を確認し、旧版が残っていれば削除します。",
  deleted: "旧版を削除済み。登録した新版だけを増分インポートします。",
  importing: "旧版を削除済み。新版のインポート処理中です。",
  import_failed: "旧版を削除済み。新版のインポートに失敗しました。同じ換版のまま新版を再試行できます。",
  verify_new: "新版が検索結果に現れるまで確認します。",
  await_citation: "新版の索引と引用先を最終確認します。",
  restore_start: "旧版の復旧インポートを開始します。",
  restoring: "旧版のインポート処理を確認します。",
  restore_failed: "旧版の復旧インポートに失敗しました。保管した同じ旧版で再試行できます。",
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
const library = () => form.elements.library.value;
const storageKey = (part) => prefix + part + "." + library();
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
  const response = await fetch(api + path, {
    method: body === undefined ? "GET" : "POST", credentials: "same-origin", cache: "no-store",
    signal: AbortSignal.timeout(20000),
    headers: { Accept: "application/json", ...(body === undefined ? {} : {"Content-Type": "application/json"}),
      ...(key ? {"X-Command-Key": key} : {}) },
    ...(body === undefined ? {} : {body: JSON.stringify(body)}),
  });
  let data;
  try { data = await response.json(); } catch { /* IAP may return HTML after session expiry. */ }
  if (!response.ok || data === undefined) {
    const message = typeof data?.detail === "string" ? data.detail : response.status === 422
      ? "入力を確認してください。旧版と新版には異なる文書 ID と、対象バケット内の別々の 1 行 .jsonl が必要です。"
      : "接続状態と管理者権限を確認してください。";
    throw Object.assign(new Error(message), {status: response.status});
  }
  return data;
}

const terminal = new Set(["completed", "restored", "cancelled"]);
function render() {
  const stage = job?.stage;
  const pending = receipt("pending");
  const locked = busy || pending || !currentKnown || !library();
  const active = job && !terminal.has(stage);
  for (const option of form.elements.library.options) {
    option.textContent = catalog.get(option.value) + (activeRuns.has(option.value) ? "（処理中）" : "");
  }
  byId("libraryTarget").textContent = library() ? "データストア ID：" + library() : "";
  byId("details").dataset.stage = stage || "";
  byId("details").textContent = job ? [
    descriptions[stage] || "処理段階を確認できません。再読込してください。",
    "旧 ID " + job.request.old_id + " → 新 ID " + job.request.new_id,
    ownershipInfo(job), job.operation, !versioned(job) && reloadVersion,
  ].filter(Boolean).join("\n") : !library() ? "対象ライブラリを確認してください。" :
    !currentKnown ? "登録状況を確認中です。接続できない場合は再読込してください。" : "このライブラリの登録済み処理はありません。";
  byId("previewReceipt").hidden = !preview;
  byId("previewDigest").value = preview?.id || "";
  byId("previewOwnership").textContent = ownershipInfo(preview);
  byId("jobReceipt").hidden = !job;
  byId("currentOldManifest").value = job?.request.old_manifest || "";
  byId("currentNewManifest").value = job?.request.new_manifest || "";
  byId("currentDigest").value = job?.id || "";
  byId("currentRunId").value = job?.runId || "";
  byId("preview").disabled = locked || active;
  byId("register").disabled = locked || !versioned(preview) || active;
  byId("next").textContent = nextLabels[stage] || "次の段階へ";
  const actionLocked = locked || !job?.runId || !versioned(job);
  byId("next").disabled = actionLocked || !nextLabels[stage];
  byId("restore").disabled = actionLocked || !["deleting","deleted","import_failed","verify_new","await_citation"].includes(stage);
  byId("cancel").disabled = actionLocked || stage !== "prepared";
  byId("reload").disabled = busy;
  byId("resumeCommand").hidden = !pending || !canResume;
  byId("resumeCommand").disabled = busy;
  form.elements.library.disabled = busy;
  form.querySelectorAll("fieldset").forEach(fieldset => { fieldset.disabled = locked || active; });
  window.clearTimeout(pollTimer);
  if (!busy && pending?.id && !document.hidden) {
    pollTimer = window.setTimeout(() => { if (!document.hidden) run(() => reload()); }, 8000);
  }
}

function ownershipInfo(record) {
  const labels = { legacy_missing: "旧資料・記録なし", legacy_registry: "旧台帳で確認済み（同じ旧版の復旧用）", resolved: "製品を特定", ambiguous: "候補が複数", unresolved: "製品未特定" };
  if (!record?.ownership) return "";
  return `製品との対応（source_ownership）　旧版：${labels[record.ownership.old] || "確認できません"} ／ 新版：${labels[record.ownership.new] || "確認できません"}`;
}

async function run(fn) {
  if (busy) return;
  busy = true; render(); byId("notice").textContent = "";
  try { await fn(); }
  catch (err) {
    byId("notice").textContent = err.name === "TimeoutError" || err instanceof TypeError
      ? "通信結果を確認できません。「再読込」で処理状況を確認してください。" : err.message;
  } finally { busy = false; render(); }
}

const payload = () => Object.fromEntries([...form.querySelectorAll("[name]")].map(el => [el.name, el.value.trim()]));
const matchesInputs = (record) => Object.entries(payload()).every(([key, value]) => record?.[key] === value);
function accept(result, kind, restoreForm) {
  if (result?.request?.library !== library()) return;
  if (kind === "preview" || (!result.runId && result.stage === "prepared")) {
    if (restoreForm) {
      for (const input of form.querySelectorAll("input[name]")) input.value = result.request[input.name] || "";
    }
    preview = matchesInputs(result.request) ? result : null;
    if (preview) byId("notice").textContent = versioned(preview) ? "索引・原文・manifest の一致を確認しました。" : reloadVersion;
  } else {
    preview = null;
    job = result;
    if (job.monitoringPaused) {
      byId("notice").textContent = "自動確認の時間に達しました。現在の段階は保存されています。下の操作ボタンで同じ換版の確認を続けてください。";
    }
    if (terminal.has(job.stage)) activeRuns.delete(library());
    else activeRuns.add(library());
  }
}

async function finish(pending, {restoreForm = false, resume = false, observeOnly = false} = {}) {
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
        throw new Error(status.detail || "処理に失敗しました。現在の段階を確認してください。");
      }
      accept(status.result, pending.kind, restoreForm);
      return;
    }
    if (!["queued","running"].includes(status?.state)) throw new Error("操作の状態を確認できません。");
    canResume = status.canResume ?? status.state === "queued";
    if (attempt === 0 && resume && canResume) {
      await http(path + "/resume", {});
      continue;
    }
    byId("notice").textContent = canResume
      ? "登録済みの処理は実行待ちです。「再読込」で状況を確認するか、同じ処理を再開してください。"
      : "資料管理 Job が処理中です。ページを閉じても処理は続きます。";
    if (observeOnly || attempt === 5) return;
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
      throw new Error("Job の起動を確認できません。「登録済みの処理を再開」で同じ操作を続けてください。");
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
  if (job && !terminal.has(job.stage)) activeRuns.add(library());
  else activeRuns.delete(library());
}

async function reload(resume = false, chooseActive = false) {
  currentKnown = false;
  job = null;
  const activity = await http("/activity");
  activeRuns = new Set(activity.runs.map(item => item.library));
  for (const item of activity.commands) activeRuns.add(item.library);
  if (chooseActive && !activeRuns.has(library())) {
    const active = [...catalog.keys()].find(key => activeRuns.has(key));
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
    try { await finish(pending, {restoreForm: true, resume, observeOnly: true}); }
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
}

form.oninput = () => {preview = null; render();};
form.elements.library.onchange = () => run(async () => {
  tabSet(prefix + "library", library());
  form.querySelectorAll("input").forEach(input => { input.value = ""; });
  preview = null;
  await reload();
});
form.onsubmit = event => { event.preventDefault(); run(async () => {
  preview = null;
  await submit("/preview", payload(), "preview");
}); };
byId("register").onclick = () => run(async () => {
  if (!preview || !matchesInputs(preview.request)) throw new Error("入力内容を再確認してください。");
  if (!versioned(preview)) throw new Error(reloadVersion);
  await submit("/register", {request: preview.request, digest: preview.id}, "register");
});
byId("reload").onclick = () => run(() => library() ? reload() : initialize());
byId("resumeCommand").onclick = () => run(() => reload(true));
for (const action of ["next", "restore", "cancel"]) byId(action).onclick = () => run(async () => {
  if (!job?.runId) return;
  if (!versioned(job)) throw new Error(reloadVersion);
  if (["deleting","remove_new"].includes(job.stage) && action === "next") {
    const target = job.stage === "deleting" ? job.request.old_id : job.request.new_id;
    if (!window.confirm(`${descriptions[job.stage]}\n対象：${job.request.library}\n文書 ID：${target}\n実行しますか？`)) return;
  }
  if (action === "restore" && !window.confirm("旧版を復旧しますか？")) return;
  const body = {action, digest: job.id, stage: job.stage, runId: job.runId, revision: job.revision};
  await submit("/" + encodeURIComponent(job.request.library), body, "advance");
});

async function initialize() {
  const libraries = await http("");
  form.elements.library.replaceChildren();
  catalog.clear();
  for (const lib of libraries) {
    const name = lib.bu.toUpperCase() + " / " + lib.folder;
    catalog.set(lib.id, name);
    form.elements.library.add(new Option(name, lib.id));
  }
  if (!libraries.length) throw new Error("本番で操作できるライブラリがありません。");
  const last = tabGet(prefix + "library");
  if (libraries.some(lib => lib.id === last)) form.elements.library.value = last;
  const legacy = tabGet("monitor.ragVersionCommand");
  if (validCommandId(legacy) && !receipt("pending")) remember("pending", {id: legacy});
  tabSet("monitor.ragVersionCommand", null);
  await reload(false, true);
}
run(initialize);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && receipt("pending")) run(() => reload());
});
window.addEventListener("pageshow", event => { if (event.persisted) window.location.reload(); });
