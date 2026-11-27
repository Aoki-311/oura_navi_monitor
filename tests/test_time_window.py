from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import unittest
from zoneinfo import ZoneInfo

from app.time_window import TimeWindowValidationError, partial_local_days, resolve_time_window


@dataclass
class _FakeSettings:
    monitor_timezone: str = "Asia/Tokyo"
    monitor_default_days: int = 7
    monitor_analytics_start_at: str = "2026-03-16T00:00:00Z"


class TimeWindowResolveTest(unittest.TestCase):
    def test_partial_day_boundaries_follow_japan_time_and_exclusive_end(self) -> None:
        def days(start, end):
            return partial_local_days(datetime.fromisoformat(start), datetime.fromisoformat(end), "Asia/Tokyo")

        self.assertEqual(days("2026-11-25T15:00:00+00:00", "2026-11-26T15:00:00+00:00"), [])
        self.assertEqual(days("2026-11-25T15:00:00+00:00", "2026-11-26T05:12:00+00:00"), ["2026-11-26"])
        self.assertEqual(days("2026-11-25T18:00:00+00:00", "2026-11-27T03:00:00+00:00"), ["2026-11-26", "2026-11-27"])
        self.assertEqual(days("2026-11-26T07:00:00+00:00", "2026-11-26T06:00:00+00:00"), [])

    def test_preset_today_resolves(self) -> None:
        settings = _FakeSettings()
        window = resolve_time_window(
            settings=settings,
            days=7,
            preset="today",
            start="",
            end="",
        )
        self.assertEqual(window.source, "preset")
        self.assertEqual(window.preset, "today")
        self.assertGreater(window.end_utc, window.start_utc)

    def test_preset_yesterday_resolves_one_day(self) -> None:
        settings = _FakeSettings()
        window = resolve_time_window(
            settings=settings,
            days=7,
            preset="yesterday",
            start="",
            end="",
        )
        self.assertEqual(window.source, "preset")
        self.assertEqual(window.preset, "yesterday")
        duration_hours = (window.end_utc - window.start_utc).total_seconds() / 3600
        self.assertGreaterEqual(duration_hours, 23.0)
        self.assertLessEqual(duration_hours, 25.0)

    def test_custom_datetime_resolves(self) -> None:
        settings = _FakeSettings()
        now_local = datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Tokyo"))
        start_local = (now_local - timedelta(hours=3)).replace(second=0, microsecond=0)
        end_local = (now_local - timedelta(hours=1)).replace(second=0, microsecond=0)
        window = resolve_time_window(
            settings=settings,
            days=7,
            preset="",
            start=start_local.strftime("%Y-%m-%dT%H:%M"),
            end=end_local.strftime("%Y-%m-%dT%H:%M"),
        )
        self.assertEqual(window.source, "custom")
        self.assertEqual(window.preset, "")
        duration_hours = (window.end_utc - window.start_utc).total_seconds() / 3600
        self.assertGreaterEqual(duration_hours, 1.9)
        self.assertLessEqual(duration_hours, 2.1)

    def test_invalid_preset_raises(self) -> None:
        settings = _FakeSettings()
        with self.assertRaises(TimeWindowValidationError):
            resolve_time_window(
                settings=settings,
                days=7,
                preset="invalid",
                start="",
                end="",
            )

    def test_extended_presets_resolve(self) -> None:
        settings = _FakeSettings()
        for preset in ("last_60d", "all"):
            with self.subTest(preset=preset):
                window = resolve_time_window(
                    settings=settings,
                    days=7,
                    preset=preset,
                    start="",
                    end="",
                )
                self.assertEqual(window.source, "preset")
                self.assertEqual(window.preset, preset)
                self.assertGreater(window.end_utc, window.start_utc)

    def test_end_earlier_than_start_raises(self) -> None:
        settings = _FakeSettings()
        with self.assertRaises(TimeWindowValidationError):
            resolve_time_window(
                settings=settings,
                days=7,
                preset="",
                start="2026-03-16T11:00",
                end="2026-03-16T09:00",
            )

    def test_analytics_start_clamps_old_custom_start_without_rolling_retention(self) -> None:
        settings = _FakeSettings(monitor_analytics_start_at="2026-03-16T00:00:00Z")
        window = resolve_time_window(
            settings=settings,
            days=7,
            preset="",
            start="2000-01-01T00:00",
            end="",
        )
        self.assertEqual(window.start_utc, datetime(2026, 3, 16, tzinfo=timezone.utc))

    def test_last_seven_days_starts_at_local_midnight_six_days_ago(self) -> None:
        settings = _FakeSettings()
        before = datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Tokyo"))
        window = resolve_time_window(
            settings=settings,
            days=7,
            preset="last_7d",
            start="",
            end="",
        )
        local_start = window.start_utc.astimezone(ZoneInfo("Asia/Tokyo"))
        self.assertEqual((local_start.hour, local_start.minute, local_start.second), (0, 0, 0))
        self.assertEqual(local_start.date(), (before - timedelta(days=6)).date())

    def test_shared_as_of_anchor_makes_separate_preset_windows_identical(self) -> None:
        settings = _FakeSettings()
        expected_anchor = datetime.now(timezone.utc).replace(microsecond=123456)
        anchor = expected_anchor.isoformat().replace("+00:00", "Z")

        first = resolve_time_window(
            settings=settings,
            days=7,
            preset="last_7d",
            start="",
            end="",
            as_of=anchor,
        )
        second = resolve_time_window(
            settings=settings,
            days=30,
            preset="last_7d",
            start="",
            end="",
            as_of=anchor,
        )

        self.assertEqual(first.start_utc, second.start_utc)
        self.assertEqual(first.end_utc, second.end_utc)
        self.assertEqual(first.end_utc, expected_anchor)

    def test_invalid_or_stale_or_far_future_as_of_is_rejected(self) -> None:
        settings = _FakeSettings()
        stale = (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat()
        for anchor in ("not-a-date", stale, "2999-01-01T00:00:00Z"):
            with self.subTest(anchor=anchor), self.assertRaises(TimeWindowValidationError):
                resolve_time_window(
                    settings=settings,
                    days=7,
                    preset="last_7d",
                    start="",
                    end="",
                    as_of=anchor,
                )


if __name__ == "__main__":
    unittest.main()
