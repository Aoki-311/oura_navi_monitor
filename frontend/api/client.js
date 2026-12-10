import { requestDateRange } from "../components/dateRangeControl.js";

const DEFAULT_TIMEOUT_MS = 18000;
const LONG_REPORT_TIMEOUT_MS = 120000;

function reportTimeout(path, params) {
  // These reports reconcile the complete peer roster or its Firestore history.
  // A cold, valid read can outlast the ordinary interaction deadline.
  if (path === "/api/analytics/users" || path.startsWith("/api/analytics/users/")
    || path.startsWith("/api/news-usage/users/")) return LONG_REPORT_TIMEOUT_MS;
  const report = path.startsWith("/api/analytics/") || path.startsWith("/api/news-usage/");
  return report && params?.preset === "all" ? LONG_REPORT_TIMEOUT_MS : DEFAULT_TIMEOUT_MS;
}

export class ApiError extends Error {
  constructor(message, { status = 0, code = "request_failed" } = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

function detailParts(detail) {
  if (typeof detail === "string") return { code: "", message: detail };
  if (detail && typeof detail === "object" && !Array.isArray(detail)) {
    return {
      code: typeof detail.code === "string" ? detail.code : "",
      message: typeof detail.message === "string" ? detail.message : "",
    };
  }
  return { code: "", message: "" };
}

function localizedError(status, detail) {
  const parsed = detailParts(detail);
  const byCode = {
    iap_job_unavailable: "アクセス権限の連携設定を確認できないため、今回は変更していません。設定を確認してからもう一度お試しください。",
    user_not_found: "対象ユーザーが見つかりません。",
    user_deleted: "対象ユーザーは既に削除されています。最新の一覧を確認します。",
    update_conflict: "別の管理者が先に更新しました。最新の内容を読み直してください。",
    duplicate_email: "同じメールアドレスのユーザーが既に登録されています。",
    bound_email: "LCSと連携済みのメールアドレスは通常編集できません。",
    invalid_roster_value: "名簿項目の選択内容を確認してください。",
    scope_policy_conflict: "分析対象ポリシーが更新されました。画面を再読込してから、もう一度確認してください。",
    readback_conflict: "変更は受付済みですが、保存結果を確認できません。",
  };
  if (parsed.code && byCode[parsed.code]) return new ApiError(byCode[parsed.code], { status, code: parsed.code });
  if (status === 401 || status === 403) return new ApiError("アクセス権限を確認できませんでした。", { status, code: "unauthorized" });
  if (status === 404) return new ApiError("対象データが見つかりません。", { status, code: "not_found" });
  if (status === 409) return new ApiError(parsed.message || "他の更新と競合しました。再読込してください。", { status, code: parsed.code || "conflict" });
  if (status === 413) return new ApiError(parsed.message || "ファイルサイズが上限を超えています。", { status, code: parsed.code || "file_too_large" });
  if (status === 422) return new ApiError(parsed.message || "入力内容を確認してください。", { status, code: parsed.code || "invalid_input" });
  if (["content_snapshot_incomplete", "snapshot_unavailable", "publication_snapshot_conflict",
    "export_receipt_unavailable", "export_receipt_configuration"].includes(parsed.code) && parsed.message) {
    return new ApiError(parsed.message, { status, code: parsed.code });
  }
  if (status >= 500) return new ApiError("データを読み込めませんでした。時間をおいて再度お試しください。", { status, code: "server_error" });
  return new ApiError("通信に失敗しました。", { status, code: parsed.code || "request_failed" });
}

function requestSignal(externalSignal, timeoutMs) {
  const controller = new AbortController();
  let timedOut = false;
  const abortFromExternal = () => controller.abort(externalSignal?.reason);
  if (externalSignal?.aborted) abortFromExternal();
  else externalSignal?.addEventListener("abort", abortFromExternal, { once: true });
  const timer = window.setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);
  return {
    signal: controller.signal,
    timedOut: () => timedOut,
    cleanup: () => {
      window.clearTimeout(timer);
      externalSignal?.removeEventListener("abort", abortFromExternal);
    },
  };
}

async function responseDetail(response) {
  const contentType = response.headers.get("content-type") || "";
  if (!contentType.includes("application/json")) return null;
  try {
    return (await response.json())?.detail ?? null;
  } catch (_error) {
    return null;
  }
}

async function requestJson(method, path, { params = {}, body, signal, timeoutMs } = {}) {
  const url = new URL(path, window.location.origin);
  Object.entries(params || {}).forEach(([key, value]) => {
    if (value !== undefined && value !== null && String(value) !== "") url.searchParams.set(key, String(value));
  });
  const request = requestSignal(signal, timeoutMs ?? reportTimeout(path, params));
  try {
    const response = await fetch(url.toString(), {
      method,
      cache: "no-store",
      credentials: "same-origin",
      signal: request.signal,
      headers: {
        Accept: "application/json",
        ...(body === undefined ? {} : { "Content-Type": "application/json" }),
      },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
    if (!response.ok) throw localizedError(response.status, await responseDetail(response));
    if (response.status === 204) return null;
    return await response.json();
  } catch (error) {
    if (error?.name === "AbortError" && request.timedOut()) {
      throw new ApiError("通信がタイムアウトしました。", { status: 408, code: "timeout" });
    }
    throw error;
  } finally {
    request.cleanup();
  }
}

async function requestBlob(path, { params = {}, signal, timeoutMs } = {}) {
  const url = new URL(path, window.location.origin);
  Object.entries(params || {}).forEach(([key, value]) => {
    if (value !== undefined && value !== null && String(value) !== "") url.searchParams.set(key, String(value));
  });
  const allowedPath = url.pathname === "/api/news-usage/report.csv" || /^\/api\/export\/jobs\/[^/]+\/download$/.test(url.pathname);
  if (url.origin !== window.location.origin || !allowedPath) {
    throw new ApiError("CSVのダウンロード先が不正です。", { code: "invalid_download_url" });
  }
  const request = requestSignal(signal, timeoutMs ?? reportTimeout(path, params));
  try {
    const response = await fetch(url.toString(), {
      method: "GET",
      cache: "no-store",
      credentials: "same-origin",
      signal: request.signal,
      headers: { Accept: "text/csv" },
    });
    if (!response.ok) throw localizedError(response.status, await responseDetail(response));
    const contentType = response.headers.get("content-type") || "";
    if (!contentType.toLowerCase().includes("text/csv")) {
      throw new ApiError("CSVではない応答を受信しました。", { code: "invalid_csv_response" });
    }
    const blob = await response.blob();
    if (blob.size < 3) throw new ApiError("CSVが空でした。", { code: "empty_csv" });
    return blob;
  } catch (error) {
    if (error?.name === "AbortError" && request.timedOut()) {
      throw new ApiError("通信がタイムアウトしました。", { status: 408, code: "timeout" });
    }
    throw error;
  } finally {
    request.cleanup();
  }
}

export function isCancellation(error) {
  return error?.name === "AbortError";
}

export function timeRangeQuery(preset, asOf) {
  if (preset && typeof preset === "object") return requestDateRange(preset, asOf);
  return {
    preset: preset || "last_7d",
    ...(asOf ? { as_of: asOf } : {}),
  };
}

export const getOverview = (params = {}, options = {}) => requestJson("GET", "/api/analytics/overview", { params, ...options });
export const getActivity = (params = {}, options = {}) => requestJson("GET", "/api/analytics/activity", { params, ...options });
export const getProducts = (params = {}, options = {}) => requestJson("GET", "/api/analytics/products", { params, ...options });
export const getEnvironment = (params = {}, options = {}) => requestJson("GET", "/api/analytics/environment", { params, ...options });
export const getUsageTrend = (params = {}, options = {}) => requestJson("GET", "/api/analytics/trend", { params, ...options });
export const downloadNewsReport = (params, options = {}) => requestBlob("/api/news-usage/report.csv", {
  params, timeoutMs: LONG_REPORT_TIMEOUT_MS, ...options,
});
export const getNewsUsageOverview = (params = {}, options = {}) => requestJson("GET", "/api/news-usage/overview", { params, ...options });
export const getNewsUsageUser = (rosterId, params = {}, options = {}) => requestJson("GET", `/api/news-usage/users/${encodeURIComponent(rosterId)}`, { params, ...options });
export const getOverviewUsers = (params = {}, options = {}) => requestJson("GET", "/api/analytics/overview/users", { params, ...options });
export const getUsers = (params = {}, options = {}) => requestJson("GET", "/api/analytics/users", { params, ...options });
export const getRegions = (params = {}, options = {}) => requestJson("GET", "/api/analytics/regions", { params, ...options });
export const getUserDetail = (rosterId, params = {}, options = {}) => requestJson("GET", `/api/analytics/users/${encodeURIComponent(rosterId)}`, { params, ...options });
export const getUserComparisons = (rosterId, params = {}, options = {}) => requestJson("GET", `/api/analytics/users/${encodeURIComponent(rosterId)}/comparisons`, { params, timeoutMs: LONG_REPORT_TIMEOUT_MS, ...options });
export const getUserConversations = (params = {}, options = {}) => requestJson("GET", "/api/trace/conversations", { params, ...options });
export const getTraceMessages = (params = {}, options = {}) => requestJson("GET", "/api/trace/messages", { params, ...options });
export const createExportJob = (body = {}, options = {}) => requestJson("POST", "/api/export/jobs", { body, timeoutMs: 150000, ...options });
export const getUserLogColumns = (options = {}) => requestJson("GET", "/api/export/user-log-columns", options);
export const getReportColumns = (kind, options = {}) => requestJson("GET", "/api/export/report-columns", { params: { kind }, ...options });
export const deleteExportJob = (jobId, options = {}) => requestJson("DELETE", `/api/export/jobs/${encodeURIComponent(jobId)}`, options);
export const getIapOperations = (options = {}) => requestJson("GET", "/api/admin/iap-sync", { params: { open_only: false }, ...options });
export const getIapOperation = (id, options = {}) => requestJson("GET", `/api/admin/iap-sync/${encodeURIComponent(id)}`, options);
export const retryIapOperation = (id, options = {}) => requestJson("POST", `/api/admin/iap-sync/${encodeURIComponent(id)}/retry`, options);
export const getManagedUsers = (params = {}, options = {}) => requestJson("GET", "/api/admin/users", { params, ...options });
export const getPersonDataStatus = (options = {}) => requestJson("GET", "/api/admin/person-data-status", options);
export const getManagementMetadata = (options = {}) => requestJson("GET", "/api/admin/metadata", options);
export const previewManagedUserScope = (body, options = {}) => requestJson("POST", "/api/admin/scope-preview", { body, ...options });
export const createManagedUser = (body, options = {}) => requestJson("POST", "/api/admin/users", { body, ...options });
export const updateManagedUser = (managementRef, body, options = {}) => requestJson("PATCH", `/api/admin/users/${encodeURIComponent(managementRef)}`, { body, ...options });
export const resolveManagedIdentity = (managementRef, body, options = {}) => requestJson("POST", `/api/admin/users/${encodeURIComponent(managementRef)}/resolve-identity`, { body, ...options });
export const deleteManagedUser = (managementRef, body, options = {}) => requestJson("DELETE", `/api/admin/users/${encodeURIComponent(managementRef)}`, { body, ...options });
export const applyBulkImportUsers = (body, options = {}) => requestJson("POST", "/api/admin/users/import-apply", {
  body, timeoutMs: LONG_REPORT_TIMEOUT_MS, ...options,
});
export async function previewBulkImportUsers(file, { updateExisting = false, signal } = {}) {
  const url = new URL("/api/admin/users/import-preview", window.location.origin);
  url.searchParams.set("filename", file?.name || "import.xlsx");
  url.searchParams.set("update_existing", updateExisting ? "true" : "false");
  const request = requestSignal(signal, LONG_REPORT_TIMEOUT_MS);
  try {
    const response = await fetch(url.toString(), {
      method: "POST",
      cache: "no-store",
      credentials: "same-origin",
      signal: request.signal,
      headers: {
        Accept: "application/json",
        "Content-Type": "application/octet-stream",
      },
      body: file,
    });
    if (!response.ok) throw localizedError(response.status, await responseDetail(response));
    return await response.json();
  } catch (error) {
    if (error?.name === "AbortError" && request.timedOut()) {
      throw new ApiError("通信がタイムアウトしました。", { status: 408, code: "timeout" });
    }
    throw error;
  } finally {
    request.cleanup();
  }
}
