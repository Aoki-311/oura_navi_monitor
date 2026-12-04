import { escapeHtml as h } from "../components/dom.js";

const sections = {classification: "資料の分類", products: "製品の帰属", links: "SharePoint リンク"};

export function validMetadataReview(review) {
  return typeof review?.digest === "string" && /^[0-9a-f]{64}$/.test(review.digest)
    && Array.isArray(review.groups) && review.groups.length === Object.keys(sections).length
    && Object.keys(sections).every(key => review.groups.some(group => group?.key === key
      && Array.isArray(group.fields) && group.fields.every(field => typeof field?.key === "string"
        && typeof field.label === "string" && typeof field.changed === "boolean"
        && Object.hasOwn(field, "before") && Object.hasOwn(field, "after"))));
}

function displayValue(value, link) {
  if (value == null || value === "" || (Array.isArray(value) && !value.length))
    return '<span class="materialUnset">未設定</span>';
  if (Array.isArray(value)) return value.map(item => displayValue(item, link)).join("<br>");
  if (typeof value === "object") return Object.entries(value)
    .map(([key, item]) => `<span>${h(key)}　${displayValue(item, false)}</span>`).join("<br>");
  if (link && typeof value === "string") {
    try {
      const url = new URL(value);
      if (url.protocol === "https:" && url.hostname === "365terumo.sharepoint.com" && !url.username && !url.password)
        return `<a href="${h(url.href)}" target="_blank" rel="noopener noreferrer">${h(decodeURI(value))}</a>`;
    } catch {
      // Preserve unrecognized stored links as plain text.
    }
  }
  return h(value);
}

export function metadataReviewMarkup(review) {
  return `<div class="materialMetadataReview" data-material-metadata-review>
    <h6>差し替え前後の登録内容</h6>
    ${Object.entries(sections).map(([key, title]) => {
      const {fields} = review.groups.find(group => group.key === key);
      const changed = fields.filter(field => field.changed).length;
      const rows = [...fields].sort((a, b) => Number(b.changed) - Number(a.changed));
      return `<section data-material-review-group="${key}"><div class="materialReviewHeading"><strong>${title}</strong>
        <span class="materialReviewBadge" data-changed="${changed > 0}">${changed ? changed + " 項目変更" : "変更なし"}</span></div>
        ${!rows.length ? '<p class="materialUnset">旧版・新版ともに未設定</p>' : `<table aria-label="${title}の比較">
        <colgroup><col class="materialFieldLabel"><col><col></colgroup>
        <thead><tr><th scope="col">項目</th><th scope="col">旧版</th><th scope="col">新版</th></tr></thead>
        <tbody>${rows.map(f => {
          const link = key === "links" && ["url", "source_url"].includes(f.key);
          return `<tr data-changed="${f.changed}"><th scope="row">${h(f.label)}${f.changed ? ' <small>変更</small>' : ''}</th>
          <td data-edition="旧版">${displayValue(f.before, link)}</td><td data-edition="新版">${displayValue(f.after, link)}</td></tr>`;
        }).join("")}</tbody></table>`}</section>`;
    }).join("")}</div>`;
}
