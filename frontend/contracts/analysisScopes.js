export const SUMMARY_ROLES = Object.freeze(["社員MR", "本社MR", "コントラクトMR"]);

export function canonicalDepartment(value) {
  const normalized = String(value || "").normalize("NFKC").trim();
  const hq = /^本社\((DM|HCS|MisW|ヘルスケア|セールスマーケ)\)$/.exec(normalized);
  if (hq) return `${hq[1]}本社`;
  return normalized === "DM専任" ? "MR(DM)" : normalized;
}

export function displayDepartment(value) {
  const key = canonicalDepartment(value);
  return key?.endsWith("本社") ? `本社（${key.slice(0, -2)}）` : key.replaceAll("(", "（").replaceAll(")", "）");
}

export function isSummaryRole(value) {
  return SUMMARY_ROLES.includes(value);
}

export function isFieldDepartment(department) {
  return ["MR(DM)", "MR(HCS)", "MR(ブロック)"].includes(canonicalDepartment(department));
}

export function isSummaryUser(row) {
  return isSummaryRole(row?.role) && isFieldDepartment(row?.department);
}

export function isExactSummaryRoleSet(values) {
  return Array.isArray(values)
    && values.length === SUMMARY_ROLES.length
    && SUMMARY_ROLES.every((role) => values.includes(role));
}
