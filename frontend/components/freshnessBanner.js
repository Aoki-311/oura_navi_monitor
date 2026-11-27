import { escapeHtml } from "./dom.js";

export function renderFreshnessBanner(target, freshness, quality = null, metadataIssues = []) {
  if (!target) return;
  const source = quality?.sourcePipeline;
  const messages = [];
  if (!freshness || freshness.state === "unknown") messages.push("更新情報を確認できません。表示中の集計値は保持しています。");
  else if (freshness.state === "stale") messages.push("更新が遅れています。直近の利用はまだ含まれていない場合があります。");
  if (source?.state === "blocked") messages.push("更新できませんでした。前回の集計を表示しています。");
  if (Array.isArray(metadataIssues) && metadataIssues.length) messages.push("一部の情報を確認できません。表示できる集計は保持しています。");
  target.dataset.state = freshness?.state || "unknown";
  target.dataset.qualityState = source?.state || "not_applicable";
  const anchorError = target.querySelector("[data-user-anchor-error]");
  target.hidden = messages.length === 0 && !anchorError;
  target.innerHTML = messages.map((message) => `<span>${escapeHtml(message)}</span>`).join("");
  if (anchorError) target.append(anchorError);
}

/** Age each committed source independently, even if its page stays open. */
export class PublicationWarnings {
  constructor(signal) {
    this.timers = new Map();
    signal.addEventListener("abort", () => {
      this.timers.forEach((timer) => window.clearTimeout(timer));
      this.timers.clear();
    }, { once: true });
  }

  clear(key) {
    window.clearTimeout(this.timers.get(key));
    this.timers.delete(key);
  }

  show(key, target, freshness, quality = null, issues = []) {
    this.clear(key);
    if (!target) return;
    const deadline = Date.parse(freshness?.freshUntil);
    const delay = deadline - Date.now();
    const expires = freshness?.state === "fresh" && Number.isFinite(delay);
    const stale = { ...freshness, state: "stale" };
    renderFreshnessBanner(target, expires && delay < 0 ? stale : freshness, quality, issues);
    if (expires && delay >= 0) {
      this.timers.set(key, window.setTimeout(() => {
        this.timers.delete(key);
        renderFreshnessBanner(target, stale, quality, issues);
      }, delay + 1));
    }
  }

  showNews(panel, state) {
    const target = document.createElement("div");
    target.className = "freshnessBanner";
    target.dataset.newsFreshness = "";
    target.setAttribute("role", "status");
    panel.prepend(target);
    this.show("news", target, { state: state.freshness || "unknown", freshUntil: state.freshUntil });
  }
}
