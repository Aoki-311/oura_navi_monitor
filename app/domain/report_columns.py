"""Column order and public choices shared by Monitor's report writers and picker."""

from app.domain.message_modes import MODE_LABELS, UNKNOWN_MODE_LABEL


ISOLATED_COUNT_COLUMN = "公開名簿の隔離件数（適格者のみ集計）"

SUMMARY_COLUMNS = (
    "雇用区分", "部門", "エリア", "勤務地", "最終利用", "期間内利用日数", "期間内質問数",
    "回答成功率", "measurement_state", "計測状態", "measurement_reason", "計測理由",
    "計測済み件数", "対象件数", "活性度", "データ反映時点", "公開Run", "対象ポリシー",
    "分析開始時刻", "分析終了時刻", "分析タイムゾーン", "対象MR", "回答試行数",
    "質問との対応未確認", "P95応答時間（ミリ秒）", "応答時間の計測件数",
    *(f"{section}・{label}" for section in ("初回質問", "回答試行")
      for label in (*MODE_LABELS.values(), UNKNOWN_MODE_LABEL)),
    "更新状態", "途中集計日", ISOLATED_COUNT_COLUMN,
)
DETAIL_COLUMNS = (
    "セクション", "項目", "値", "measurement_state", "計測状態",
    "measurement_reason", "計測理由", "計測済み件数", "対象件数", "補足",
)
NEWS_COLUMN_LABELS = {
    "record_type": "レコード種別", "key": "集計キー", "label": "項目名", "channel": "チャネル",
    "content_event_version": "記事の版", "business_unit": "対象BU", "geography": "国内・海外",
    "source_id": "情報源", "category": "カテゴリー", "department": "部門", "region": "エリア",
    "workplace": "勤務地", "role": "役割", "scope_users": "対象者数", "active_users": "利用者数",
    "actions": "操作数", "detail_views": "詳細閲覧数", "outbound_clicks": "外部リンクのクリック数（全種類）",
    "active_days": "利用日数", "last_active_at": "最終利用", "freshness": "更新状態",
    "data_through": "データ反映時点", "partial_dates": "途中集計日",
    "date": "日付", "tab_views": "タブ訪問数", "content_clicks": "記事クリック数（詳細閲覧・原文リンク）",
    "domestic_clicks": "国内記事クリック数", "overseas_clicks": "海外記事クリック数",
    "unknown_geography_clicks": "地域未分類の記事クリック数",
}
REPORT_COLUMNS = {
    "overview_users": SUMMARY_COLUMNS,
    "user_detail": DETAIL_COLUMNS,
    "news": tuple(NEWS_COLUMN_LABELS),
}


def column_choices(kind: str) -> list[dict[str, str]]:
    labels = NEWS_COLUMN_LABELS if kind == "news" else {
        "measurement_state": "計測状態（コード）", "measurement_reason": "計測理由（コード）",
    }
    return [{"key": key, "label": labels.get(key, key)} for key in REPORT_COLUMNS[kind]]


def validate_columns(kind: str, columns: list[str]) -> None:
    if (not isinstance(columns, list) or not columns or len(columns) > len(REPORT_COLUMNS[kind])
            or any(not isinstance(key, str) or key not in REPORT_COLUMNS[kind] for key in columns)
            or len(set(columns)) != len(columns)):
        raise ValueError("一覧から異なる出力項目を1つ以上選択してください。")
