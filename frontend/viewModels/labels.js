export const PRESET_LABELS = Object.freeze({
  today: "今日",
  last_3d: "過去3日",
  last_7d: "過去7日",
  last_14d: "過去14日",
  last_30d: "過去30日",
  last_60d: "過去60日",
  all: "全期間",
});

export const ACTIVITY_LABELS = Object.freeze({
  high: "ヘビーユーザー",
  middle: "コアユーザー",
  low: "ライトユーザー",
  dormant: "休眠ユーザー",
  unused: "未利用ユーザー",
});

export const NO_ACTIVITY_RECORD = "記録なし";
export const ACTIVITY_DATA_GAP = "集計データ不足";
export const MIXED_ACTIVITY_DATA = NO_ACTIVITY_RECORD + "・" + ACTIVITY_DATA_GAP;

export const ACTIVITY_DEFINITIONS = Object.freeze({
  high: "営業日の50%以上で質問",
  middle: "営業日の25%以上、50%未満で質問",
  low: "営業日のうち1日以上、25%未満で質問",
  dormant: "期間内の営業日に質問がなく、利用履歴がある",
  unused: "確認できる全履歴に利用記録がない",
});

export const MODE_LABELS = Object.freeze({
  internal: "社内モード", websearch: "社外モード", standard: "旧・標準", unknown: "モード判定不可",
});

export function currentModeRows(rows) {
  return ["internal", "websearch"].map((key) => ({
    key, label: MODE_LABELS[key], count: rows.find((row) => row.key === key)?.count ?? 0,
  }));
}
export const DEVICE_LABELS = Object.freeze({ desktop: "PC", mobile: "モバイル", unknown: "不明" });
