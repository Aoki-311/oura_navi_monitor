from datetime import datetime, timezone

import pytest

from app.repositories.analytics_repository import AnalyticsRepository
from app.settings import Settings
from app.time_window import MetricsTimeWindow


class _Job:
    def result(self):
        return []


class _Client:
    def __init__(self) -> None:
        self.calls = []

    def query(self, sql, *, job_config, location):
        self.calls.append((sql, job_config, location))
        return _Job()


def _window() -> MetricsTimeWindow:
    return MetricsTimeWindow(
        start_utc=datetime(2026, 8, 22, 15, 0, tzinfo=timezone.utc),
        end_utc=datetime(2026, 8, 24, 1, 0, tzinfo=timezone.utc),
        timezone="Asia/Tokyo",
        source="custom",
        preset="",
        requested_days=2,
        bucket_minutes=1440,
    )


def test_partitioned_dashboard_queries_always_bind_partition_dates() -> None:
    client = _Client()
    repository = AnalyticsRepository(
        Settings(monitor_analytics_start_at="2026-03-16T00:00:00Z"),
        client=client,
    )

    repository.overview_events(window=_window(), published_run_id="run-1")
    repository.user_detail_events(
        roster_id="roster_1",
        window=_window(),
        published_run_id="run-1",
    )

    assert len(client.calls) == 2
    for sql, config, location in client.calls:
        assert "question_date BETWEEN @start_date AND @end_date" in sql
        assert "valid_question = TRUE" in sql
        assert "dashboard_events_v2" in sql
        assert "facts.question_ts < (" in sql and "SELECT data_through FROM" in sql
        assert "AND published_run_id = @published_run_id" in sql
        parameters = {item.name: item.value for item in config.query_parameters}
        assert str(parameters["start_date"]) == "2026-08-23"
        assert str(parameters["end_date"]) == "2026-08-24"
        assert parameters["published_run_id"] == "run-1"
        assert location == "US"


def test_user_metrics_binds_history_and_exact_as_of_to_the_transaction_window() -> None:
    client = _Client()
    repository = AnalyticsRepository(
        Settings(monitor_analytics_start_at="2026-03-16T00:00:00Z"),
        client=client,
    )

    repository.user_metrics(window=_window(), published_run_id="run-1")

    sql, config, _location = client.calls[0]
    assert "dashboard_user_list_v2`(@history_start_date, @as_of, @published_run_id)" in sql
    parameters = {item.name: item for item in config.query_parameters}
    assert str(parameters["history_start_date"].value) == "2026-03-16"
    assert parameters["as_of"].type_ == "TIMESTAMP"
    assert parameters["as_of"].value == _window().end_utc
    assert parameters["published_run_id"].value == "run-1"
    assert "today" not in parameters


def test_partial_day_user_metrics_stop_at_the_publication_cutoff():
    client = _Client()
    repository = AnalyticsRepository(Settings(monitor_analytics_start_at="2026-03-16T00:00:00Z"), client=client)
    cutoff = _window().start_utc
    repository.user_metrics(window=_window(), published_run_id="run-1", data_through=cutoff)
    assert next(p.value for p in client.calls[0][1].query_parameters if p.name == "as_of") == cutoff


def test_published_roster_snapshot_is_read_only_from_the_captured_run() -> None:
    client = _Client()
    repository = AnalyticsRepository(Settings(), client=client)

    repository.published_roster_snapshot(published_run_id="run-42")

    sql, config, _location = client.calls[0]
    assert "FROM `" in sql and ".user_scope`" in sql
    assert "WHERE snapshot_run_id = @published_run_id" in sql
    assert "label_ids_json" in sql
    assert "labels_json" in sql
    parameters = {item.name: item.value for item in config.query_parameters}
    assert parameters == {"published_run_id": "run-42"}


def test_missing_published_run_id_never_falls_back_to_another_reader() -> None:
    client = _Client()
    repository = AnalyticsRepository(
        Settings(monitor_analytics_start_at="2026-03-16T00:00:00Z"),
        client=client,
    )

    operations = (
        lambda: repository.overview_events(
            window=_window(), published_run_id=None
        ),
        lambda: repository.activity_history(
            window=_window(), roster_ids=[], data_through=None, published_run_id=None
        ),
        lambda: repository.user_detail_events(
            roster_id="roster_1",
            window=_window(),
            published_run_id=None,
        ),
        lambda: repository.user_metrics(
            window=_window(), published_run_id=None
        ),
    )

    for operation in operations:
        with pytest.raises(ValueError, match="published_run_id is required"):
            operation()

    assert client.calls == []


def test_chart_can_restrict_events_to_published_people_without_requiring_their_historical_area():
    client = _Client()
    repository = AnalyticsRepository(Settings(monitor_analytics_start_at="2026-03-16T00:00:00Z"), client=client)
    repository.overview_events(window=_window(), published_run_id="run-1", roster_ids=["moved", "local"])
    sql, config, _ = client.calls[0]
    parameters = {item.name: item for item in config.query_parameters}
    assert "roster_id IN UNNEST(@roster_ids)" in sql
    assert parameters["roster_ids"].values == ["moved", "local"]
    assert parameters["area_key"].value == ""


def test_user_log_query_scopes_facts_before_optional_message_reference_join():
    client = _Client()
    repository = AnalyticsRepository(Settings(monitor_analytics_start_at="2026-03-16T00:00:00Z"), client=client)
    for with_text in (False, True):
        repository.user_log_events(window=_window(), roster_ids=["person"], published_run_id="published",
                                   include_message_ids=with_text)
        sql, config, _ = client.calls[-1]
        assert ("monitor_question_read_facts" in sql) is with_text
        assert "facts.roster_id IN UNNEST(@roster_ids)" in sql and "facts.question_ts < @end_ts" in sql
        assert next(p for p in config.query_parameters if p.name == "roster_ids").values == ["person"]
        if with_text:
            assert "COUNT(DISTINCT NULLIF(user_message_id" in sql
            assert "facts.user_id = keys.user_id" in sql and "facts.space_id = keys.space_id" in sql
            assert "facts.conversation_id IS NOT DISTINCT FROM keys.conversation_id" in sql
    assert repository.user_log_events(window=_window(), roster_ids=[], published_run_id="published",
                                      include_message_ids=True) == []
    assert len(client.calls) == 2


def test_activity_query_scopes_request_days_and_actual_news_operations_to_each_publication():
    from app.domain.news_activity import ACTIVE_EVENT_NAMES

    client = _Client()
    repository = AnalyticsRepository(Settings(
        monitor_analytics_start_at="2026-03-16T00:00:00+09:00",
        monitor_news_usage_source_service="lcs-rag-app",
        monitor_news_usage_start_at="2026-03-16T00:00:00+09:00",
    ), client=client)
    repository.activity_history(window=_window(), roster_ids=["b", "a", "a"],
                                published_run_id="published", data_through=_window().end_utc,
                                news_published_run_id="news-run")
    sql, config, _ = client.calls[0]
    params = {item.name: item for item in config.query_parameters}
    assert params["people"].values == ["a", "b"]
    assert set(params["news_actions"].values) == ACTIVE_EVENT_NAMES
    assert params["news_run"].value == "news-run"
    assert "publication_run_id = @news_run" in sql and "n.published_run_id = @news_run" in sql
    assert "question_date BETWEEN @history_start_date" in sql
    assert "snapshot_run_id = @published_run_id" in sql
    assert "QUALIFY ROW_NUMBER()" in sql and "history_identity_pending" in sql
    assert "event_name = 'summary_view' AND trigger = 'manual'" in sql
    assert "occurred_at < LEAST(publication_data_through, @through)" in sql and "source_ts < @through" in sql
    assert "r.snapshot_run_id = n.roster_snapshot_run_id" in sql
    assert "HAVING COUNT(*) = 1" in sql
    assert "user_message_count" in sql and "assistant_message_count" in sql
    assert "business_question_days" in sql and "weekend_question_count" in sql
    assert "COALESCE(space_id, 'unattributed')" in sql


def test_activity_query_does_not_assume_nonuse_when_the_news_publication_cannot_be_read():
    from google.api_core.exceptions import Forbidden

    repository = AnalyticsRepository(Settings(
        monitor_analytics_start_at="2026-03-16T00:00:00+09:00",
        monitor_news_usage_source_service="lcs-rag-app",
        monitor_news_usage_start_at="2026-03-16T00:00:00+09:00",
    ), client=_Client())
    def run(sql, params):
        if "news_usage_published_events" in sql:
            raise Forbidden("News read unavailable")
        assert "FALSE AS news_covered" in sql
        return [{"roster_id": "a", "news_covered": False}]
    repository._run = run
    assert repository.activity_history(window=_window(), roster_ids=["a"], published_run_id="published",
                                       data_through=_window().end_utc) == [{"roster_id": "a", "news_covered": False}]
