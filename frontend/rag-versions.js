const api = "/api/admin/rag-versions";
const form = document.querySelector("#replacement");
const byId = id => document.getElementById(id);
let preview = null;
let job = null;
let busy = false;

const descriptions = {
  prepared: "登録済み。本番の資料目録との互換性を照合します。",
  deleting: "削除準備完了。次の操作で旧 ID を索引から削除します。",
  deleted: "旧版を削除済み。新版の単独 manifest を増分インポートします。",
  importing: "新版のインポート処理を確認します。",
  import_failed: "インポートが失敗しました。旧版の復旧が必要です。",
  verify_new: "新版が検索結果に現れるまで確認します。",
  await_citation: "本番回答の引用を照合します。",
  restore_start: "旧版の復旧インポートを開始します。",
  restoring: "旧版のインポート処理を確認します。",
  verify_old: "復旧した旧版の検索結果を確認します。",
  remove_new: "旧版の復旧後、新版の索引を取り除きます。",
  await_old_citation: "復旧した旧版の本番引用を照合します。",
  completed: "換版完了", restored: "旧版への復旧完了", cancelled: "取消済み",
};
// Keep only opaque command receipts in this tab. The server checks the active
// administrator before returning any command or form contents.
const prefix = "monitor.ragVersion.";
const library = () => form.elements.library.value;
const storageKey = (part) => prefix + part + "." + library();
const validKey = (key) => typeof key === "string" && /^[A-Za-z0-9_-]{16,64}$/.test(key);
const validCommandId = (id) => typeof id === "string" && /^[a-f0-9]{32}$/.test(id);

function receipt(part) {
  try {
    const item = JSON.parse(sessionStorage.getItem(storageKey(part)));
    if (!item || (!validKey(item.key) && !validCommandId(item.id))) return null;
    if (!validCommandId(item.id)) delete item.id;
    return item;
  } catch { return null; }
}

function remember(part, value) {
  if (value) sessionStorage.setItem(storageKey(part), JSON.stringify(value));
  else sessionStorage.removeItem(storageKey(part));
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
    const message = typeof data?.detail === "string" ? data.detail : "接続状態と管理者権限を確認してください。";
    throw Object.assign(new Error(message), {status: response.status});
  }
  return data;
}

const terminal = new Set(["completed", "restored", "cancelled"]);
function render() {
  const stage = job?.stage;
  const pending = Boolean(receipt("pending"));
  const locked = busy || pending || !library();
  byId("details").textContent = job ? [descriptions[stage], job.request.old_id + " → " + job.request.new_id, job.operation].filter(Boolean).join("\n") : "このライブラリの登録済み処理はありません。";
  byId("previewReceipt").hidden = !preview;
  byId("previewDigest").value = preview?.id || "";
  byId("jobReceipt").hidden = !job;
  byId("currentDigest").value = job?.id || "";
  byId("currentRunId").value = job?.runId || "";
  byId("preview").disabled = locked;
  byId("register").disabled = locked || !preview || (stage && !terminal.has(stage));
  byId("next").disabled = locked || !job?.runId || terminal.has(stage) || stage === "import_failed";
  byId("restore").disabled = locked || !job?.runId || !["deleting","deleted","import_failed","verify_new","await_citation"].includes(stage);
  byId("cancel").disabled = locked || !job?.runId || stage !== "prepared";
  byId("reload").disabled = busy;
  form.elements.library.disabled = busy;
  form.querySelectorAll("fieldset").forEach(fieldset => { fieldset.disabled = locked; });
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
    if (preview) byId("notice").textContent = "索引・原文・manifest の一致を確認しました。";
  } else {
    preview = null;
    job = result;
  }
}

async function finish(pending, {restoreForm = false, resume = false} = {}) {
  let path = "/commands/" + encodeURIComponent(pending.id);
  if (!pending.id) {
    const found = await http("/commands/by-key/" + encodeURIComponent(pending.key));
    if (!validCommandId(found?.commandId)) throw new Error("操作番号を確認できません。");
    pending.id = found.commandId;
    remember("pending", pending);
    path = "/commands/" + encodeURIComponent(pending.id);
  }
  for (let attempt = 0; attempt < 30; attempt++) {
    const status = await http(path);
    if (status?.state === "done" || status?.state === "error") {
      remember("pending", null);
      remember("retry", null);
      if (status.state === "error") throw new Error(status.detail || "処理に失敗しました。現在の段階を確認してください。");
      accept(status.result, pending.kind, restoreForm);
      return;
    }
    if (!["queued","running"].includes(status?.state)) throw new Error("操作の状態を確認できません。");
    if (attempt === 0 && resume) await http(path + "/resume", {});
    byId("notice").textContent = "資料管理 Job の結果を待っています。";
    await new Promise(resolve => setTimeout(resolve, 1500));
  }
  throw new Error("処理中です。「再読込」で同じ操作の結果を確認できます。");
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
  remember("pending", pending);
  try {
    const result = await http(path, body, key);
    if (!validCommandId(result?.commandId)) throw new Error("操作番号を確認できません。「再読込」で確認してください。");
    pending.id = result.commandId;
    remember("pending", pending);
    if (result.wakePending) throw new Error("Job の起動待ちです。「再読込」で同じ操作を再開してください。");
  } catch (error) {
    if (error.status >= 400 && error.status < 500) remember("pending", null);
    throw error;
  }
  await finish(pending);
}

async function reload(resume = false) {
  job = null;
  const pending = receipt("pending");
  let error;
  if (pending) {
    try { await finish(pending, {restoreForm: true, resume}); }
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
  job = await http("/" + encodeURIComponent(library()));
  if (error) throw error;
}

form.oninput = () => {preview = null; render();};
form.elements.library.onchange = () => run(async () => {
  sessionStorage.setItem(prefix + "library", library());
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
  await submit("/register", {request: preview.request, digest: preview.id}, "register");
});
byId("reload").onclick = () => run(() => reload(true));
for (const action of ["next", "restore", "cancel"]) byId(action).onclick = () => run(async () => {
  if (!job?.runId) return;
  if (["deleting","remove_new"].includes(job.stage) && action === "next" && !window.confirm(descriptions[job.stage] + "\n実行しますか？")) return;
  if (action === "restore" && !window.confirm("旧版を復旧しますか？")) return;
  await submit("/" + encodeURIComponent(job.request.library), {action, digest: job.id, stage: job.stage, runId: job.runId}, "advance");
});

run(async () => {
  const libraries = await http("");
  for (const lib of libraries) form.elements.library.add(new Option(lib.bu.toUpperCase() + " / " + lib.folder, lib.id));
  const last = sessionStorage.getItem(prefix + "library");
  if (libraries.some(lib => lib.id === last)) form.elements.library.value = last;
  const legacy = sessionStorage.getItem("monitor.ragVersionCommand");
  if (validCommandId(legacy) && !receipt("pending")) remember("pending", {id: legacy});
  sessionStorage.removeItem("monitor.ragVersionCommand");
  await reload();
});
window.addEventListener("pageshow", event => { if (event.persisted) window.location.reload(); });
