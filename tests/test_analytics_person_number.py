from datetime import datetime, timedelta, timezone
import json
import re

import pytest
from fastapi import HTTPException
from app.domain.user_identity import analytics_person_number, attach_person_numbers, legacy_person_number, ROSTER_SEARCH_PATTERN
from app.routers.trace import _trace_user
from app.settings import Settings
from test_analytics_service import AnalyticsService, _Analytics, _Directory, _QualityPipeline, _window
from test_news_usage_dashboard import NOW, news_event, repository
from test_news_usage_service import NewsUsageQuery, _roster, _service, _window as news_window


@pytest.mark.parametrize("storage_key", ["old.employee@example.invalid", "社員 甲", "Alice.Smith", "roster_" + "b" * 40])
def test_legacy_identity_keeps_the_same_facts_under_a_public_number(storage_key):
    directory = _Directory()
    employee = directory.users[0]
    employee.update(roster_id=storage_key, name="社員 甲", email="new.employee@example.invalid")
    attach_person_numbers([employee], directory)
    number = analytics_person_number(employee)
    assert re.fullmatch(ROSTER_SEARCH_PATTERN, number) and len(number) == 5
    assert number == analytics_person_number({**employee, "name": "改姓", "email": "updated@example.invalid"})
    now = datetime.now(timezone.utc)
    stamp = now - timedelta(hours=1)
    event = {"roster_id": storage_key, "question_ts": stamp, "question_date": stamp.date().isoformat(),
             "measurement_available": True, "complete_delivery": True, "valid_question": True}
    analytics = AnalyticsService(analytics=_Analytics([event]), pipeline=_QualityPipeline(),
                                 directory=directory, settings=Settings())
    for get_rows in (analytics.overview_users, analytics.users):
        payload = get_rows(window=_window(now), q=number)
        assert [(row["rosterId"], row["userMessageCountInPeriod"]) for row in payload["users"]] == [(number, 1)]
        assert storage_key not in json.dumps(payload, ensure_ascii=False)
        assert get_rows(window=_window(now), q=storage_key)["users"] == []
    detail = analytics.user_detail(number, window=_window(now))
    assert detail["summary"]["questions"] == 1 and detail["profile"]["rosterId"] == number
    assert analytics.user_detail(legacy_person_number(employee), window=_window(now))["profile"]["rosterId"] == number
    with pytest.raises(KeyError):
        analytics.user_detail(storage_key, window=_window(now))
    assert _trace_user(directory, number, "analysis")["roster_id"] == storage_key
    with pytest.raises(HTTPException) as hidden:
        _trace_user(directory, storage_key, "analysis")
    assert hidden.value.status_code == 404

    def reader():
        news_member = {**_roster()[0], "roster_id": storage_key, "name": employee["name"], "email": employee["email"]}
        return _service(repository([news_event("detail_view", 1, roster_id=storage_key)], [news_member]))

    report = reader().report(window=news_window(), now=NOW, query=NewsUsageQuery(query=number))
    assert [row["rosterId"] for row in report["organizations"]["users"]] == [number]
    assert report["kpis"]["totalActions"] == 1
    hidden_report = reader().report(window=news_window(), now=NOW, query=NewsUsageQuery(query=storage_key))
    assert not hidden_report["organizations"]["users"] and hidden_report["kpis"]["totalActions"] == 0
    dashboard = reader().dashboard(window=news_window(), roster_id=number, now=NOW)
    assert dashboard["rosterId"] == number and dashboard["totals"]["contentClicks"] == 1
    with pytest.raises(KeyError):
        reader().dashboard(window=news_window(), roster_id=storage_key, now=NOW)


@pytest.mark.parametrize("key", ["roster_" + "a" * 20, "roster_1", "local-02", "field_1"])
def test_regular_numbers_and_legacy_numeric_keys_keep_their_original_value(key):
    assert legacy_person_number({"roster_id": key, "name": "試験社員"}) == key
