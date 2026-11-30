"""User-initiated News events shared by the two published analytics readers."""

ACTIVE_EVENT_NAMES = frozenset(
    {
        "tab_view",
        "filter_change",
        "detail_view",
        "outbound_click",
        "export_started",
    }
)
