from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import date, datetime, time, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

from parsing.alerts_parser import (
    AlertsParser,
    RegionUnavailableError,
    ScheduleNotFoundError,
    _collect_target_blocks,
    _covers_full_day,
    _canonical_day_intervals,
    _extract_group_intervals,
    _extract_schedule_date,
    _extract_source_updated_at,
    DaySchedule,
    ScheduleInterval,
)
from parsing.coverage import SOURCE_REGION_TARGETS
from parsing.consensus import ConsensusResult
from parsing.models import (
    FetchStatus,
    ScheduleInterval as MinuteScheduleInterval,
    SourceScheduleObservation,
)


FIXTURES = Path(__file__).parent / "fixtures"


def verified_legacy_route(region: str, *queues: str):
    return patch.dict(
        SOURCE_REGION_TARGETS,
        {
            region: {
                "alerts_org": {
                    "live_status": "valid",
                    "operator_id": "test-operator",
                    "queues": queues,
                    "live_verified_queues": queues,
                }
            }
        },
    )


class AlertsParserFixtureTests(unittest.TestCase):
    def _read(self, name: str) -> tuple[BeautifulSoup, str]:
        soup = BeautifulSoup((FIXTURES / name).read_text(encoding="utf-8"), "html.parser")
        return soup, soup.get_text("\n", strip=True)

    def test_temporary_timeout_is_retried(self) -> None:
        parser = AlertsParser()
        response = Mock()
        response.text = "page"
        parser._session.get = Mock(side_effect=[requests.Timeout(), response])

        with patch("parsing.alerts_parser.sleep") as sleep:
            self.assertEqual(parser._fetch_url("https://alerts.org.ua/kyiv/"), "page")

        self.assertEqual(parser._session.get.call_count, 2)
        sleep.assert_called_once_with(0.5)

    def test_http_429_is_not_retried(self) -> None:
        parser = AlertsParser()
        response = Mock()
        response.status_code = 429
        response.raise_for_status.side_effect = requests.HTTPError(
            "rate limited", response=response
        )
        parser._session.get = Mock(return_value=response)

        try:
            with patch("parsing.alerts_parser.sleep") as sleep:
                with self.assertRaises(RegionUnavailableError):
                    parser._fetch_url("https://alerts.org.ua/kyiv/")

            parser._session.get.assert_called_once_with(
                "https://alerts.org.ua/kyiv/", timeout=15
            )
            sleep.assert_not_called()
        finally:
            parser.close()

    def test_successful_page_is_cached_for_repeat_requests(self) -> None:
        parser = AlertsParser()
        response = Mock()
        response.text = "page"
        parser._session.get = Mock(return_value=response)

        url = "https://alerts.org.ua/cherkaska-oblast/"
        self.assertEqual(parser._fetch_url(url), "page")
        self.assertEqual(parser._fetch_url(url), "page")

        parser._session.get.assert_called_once_with(url, timeout=15)

    def test_same_day_schedule_is_available_as_stale_fallback(self) -> None:
        parser = AlertsParser()
        today = datetime.now(ZoneInfo("Europe/Kyiv")).strftime("%d.%m.%Y")
        parser._get_multi_source_schedule = lambda *_args: None
        parser._fetch_url = lambda _url: (
            f"<title>Черкаська область графік {today}</title>"
            "<b>Група 1</b><div>00:00 - 24:00 ON</div>"
        )

        with verified_legacy_route("cherkaska-oblast", "1.1"):
            schedule = parser.get_schedule("cherkaska-oblast", 1, 1)
        cached = parser.get_cached_schedule("cherkaska-oblast", 1, 1)

        self.assertIsNotNone(cached)
        self.assertFalse(schedule.stale)
        self.assertTrue(cached.stale)
        self.assertEqual(cached.schedule_date, schedule.schedule_date)

    def test_empty_region_is_rejected_before_any_source_request(self) -> None:
        parser = AlertsParser()
        try:
            with patch.object(parser, "_fetch_url") as fetch:
                with self.assertRaises(RegionUnavailableError):
                    parser.get_schedule("", 4, 2)
            fetch.assert_not_called()
        finally:
            parser.close()

    def test_unknown_region_does_not_bypass_configured_manager(self) -> None:
        parser = AlertsParser()
        try:
            with patch.object(parser, "_fetch_url") as fetch:
                with self.assertRaises(RegionUnavailableError):
                    parser.get_schedule("made-up-region", 4, 2)
            fetch.assert_not_called()
        finally:
            parser.close()

    def test_legacy_fallback_requires_a_verified_operator_and_queue(self) -> None:
        parser = AlertsParser()
        try:
            parser._get_multi_source_schedule = lambda *_args: None
            with patch.object(parser, "_fetch_url") as fetch:
                with self.assertRaises(RegionUnavailableError):
                    parser.get_schedule("kyiv", 1, 1)
            fetch.assert_not_called()
        finally:
            parser.close()

    def test_disabling_all_configured_sources_skips_legacy_network_fallback(self) -> None:
        parser = AlertsParser()
        manager = parser._multi_source_manager
        manager.config = replace(
            manager.config,
            parsers={
                source: {**item, "enabled": False}
                for source, item in manager.config.parsers.items()
            },
        )
        try:
            with (
                patch.object(manager, "fetch_schedule", return_value=(None, Mock(), False)),
                patch.object(parser, "_fetch_url") as fetch,
            ):
                with self.assertRaises(RegionUnavailableError):
                    parser.get_schedule("cherkaska-oblast", 4, 2)
            fetch.assert_not_called()
        finally:
            parser.close()

    def test_disabling_parser_system_skips_legacy_network_fallback(self) -> None:
        parser = AlertsParser()
        parser._multi_source_manager.config = replace(
            parser._multi_source_manager.config,
            enabled=False,
        )
        try:
            with (
                patch.object(parser._multi_source_manager, "fetch_schedule",
                             return_value=(None, Mock(), False)),
                patch.object(parser, "_fetch_url") as fetch,
            ):
                with self.assertRaises(RegionUnavailableError):
                    parser.get_schedule("cherkaska-oblast", 4, 2)
            fetch.assert_not_called()
        finally:
            parser.close()

    def test_current_real_page_parses_flat_group_1_and_group_2(self) -> None:
        soup, text = self._read("kyiv-current.html")
        group1 = _extract_group_intervals(text, 1, 1)
        group2 = _extract_group_intervals(text, 2, 1)
        self.assertTrue(group1)
        self.assertTrue(group2)
        self.assertEqual(group1[0].start, time(0))
        self.assertEqual(group2[0].start, time(0))
        self.assertEqual(len(_collect_target_blocks(text.splitlines(), 1, 1)), 1)
        self.assertEqual(len(_collect_target_blocks(text.splitlines(), 2, 1)), 1)
        self.assertEqual(
            _extract_schedule_date(soup, "https://alerts.org.ua/kyiv/").isoformat(), "2026-10-17"
        )
        # The currently published page fixture has no explicit source update time.
        self.assertIsNone(_extract_source_updated_at(soup))

    def test_all_60_flat_groups_in_real_fixture_cover_the_full_day(self) -> None:
        _soup, text = self._read("kyiv-current.html")
        for queue in range(1, 61):
            with self.subTest(queue=queue):
                intervals = _extract_group_intervals(text, queue, 1)
                self.assertTrue(intervals)
                self.assertTrue(_covers_full_day(intervals))

    def test_dated_archive_fixture_and_update_timestamp(self) -> None:
        soup, text = self._read("kyiv-2026-10-14.html")
        self.assertTrue(_extract_group_intervals(text, 1, 1))
        self.assertEqual(
            _extract_schedule_date(soup, "https://alerts.org.ua/kyiv/2026-10-14.html").isoformat(),
            "2026-10-14",
        )
        self.assertEqual(_extract_source_updated_at(soup).isoformat(), "2026-10-13T21:48:00+03:00")

    def test_split_subqueues_and_flat_headers_are_supported(self) -> None:
        text = "Група 1.1\n07:00 - 08:00 OFF\nГрупа 1.2\n09:00 - 10:00 OFF\nГрупа 2\n11:00 - 12:00 OFF"
        self.assertEqual(len(_extract_group_intervals(text, 1, 1)), 1)
        self.assertEqual(_extract_group_intervals(text, 1, 1)[0].start, time(7))
        self.assertEqual(_extract_group_intervals(text, 1, 2)[0].start, time(9))
        self.assertEqual(_extract_group_intervals(text, 2, 1)[0].start, time(11))

    def test_supported_queue_and_subqueue_header_forms_parse_complete_days(self) -> None:
        day = "00:00 - 06:00 ON\n06:00 - 08:00 OFF\n08:00 - 24:00 ON"
        cases = (
            ("Група 1.1", "Група 1.2", 1, 1),
            ("Черга 1/2", "Черга 1/3", 1, 2),
            ("Група 1-3", "Група 1-4", 1, 3),
        )
        for first_header, second_header, queue, subqueue in cases:
            with self.subTest(header=first_header):
                text = f"{first_header}\n{day}\n{second_header}\n{day}"
                intervals = _extract_group_intervals(text, queue, subqueue)
                self.assertEqual(len(intervals), 3)
                self.assertTrue(_covers_full_day(intervals))

    def test_24_hour_end_is_retained_as_midnight_boundary(self) -> None:
        interval = _extract_group_intervals("Група 1\n22:00 - 24:00 OFF", 1, 1)[0]
        self.assertEqual(interval.start, time(22))
        self.assertEqual(interval.end, time(0))
        self.assertTrue(interval.ends_at_midnight)
        self.assertEqual(
            _canonical_day_intervals([interval]),
            [(0, 1320, "on"), (1320, 1440, "off")],
        )

    def test_multi_source_1440_end_converts_to_midnight_not_2359(self) -> None:
        parser = AlertsParser()
        observation = SourceScheduleObservation(
            source_id="alerts_energy",
            region_slug="cherkaska-oblast",
            operator_id="operator-a",
            queue=4,
            subqueue=2,
            schedule_date=date(2026, 10, 17),
            observed_at=datetime(2026, 10, 17, 18, tzinfo=timezone.utc),
            source_updated_at=None,
            fetch_status=FetchStatus.SUCCESS,
            intervals=(
                MinuteScheduleInterval(0, 1320, "on"),
                MinuteScheduleInterval(1320, 1440, "off"),
            ),
        )
        parser._multi_source_manager.fetch_schedule = lambda *_args: (
            observation,
            ConsensusResult(confirmed_sources=("alerts_energy",)),
            False,
        )

        schedule = parser._get_multi_source_schedule("cherkaska-oblast", 4, 2)

        self.assertIsNotNone(schedule)
        assert schedule is not None
        last_interval = schedule.intervals[-1]
        self.assertEqual(last_interval.start, time(22))
        self.assertEqual(last_interval.end, time(0))
        self.assertTrue(last_interval.ends_at_midnight)
        self.assertEqual(
            _canonical_day_intervals(schedule.intervals),
            [(0, 1320, "on"), (1320, 1440, "off")],
        )

    def test_midnight_marker_with_non_midnight_end_remains_invalid(self) -> None:
        malformed = ScheduleInterval(time(22), time(23, 59), "off", ends_at_midnight=True)
        with self.assertRaisesRegex(ValueError, "Midnight marker requires an end time of 00:00"):
            _canonical_day_intervals([malformed])

    def test_wrapped_interval_is_split_for_full_day_validation_and_state_lookup(self) -> None:
        intervals = _extract_group_intervals(
            "Група 1\n22:00 - 02:00 OFF\n02:00 - 22:00 ON", 1, 1
        )

        self.assertEqual(len(intervals), 2)
        self.assertEqual(intervals[0].start, time(2))
        self.assertEqual(intervals[1].start, time(22))
        self.assertTrue(_covers_full_day(intervals))
        self.assertEqual(
            _canonical_day_intervals(intervals),
            [(0, 120, "off"), (120, 1320, "on"), (1320, 1440, "off")],
        )
        schedule = DaySchedule("kyiv", "Київ", 1, 1, intervals)
        self.assertEqual(schedule.state_at(datetime(2026, 10, 17, 23, 0, tzinfo=ZoneInfo("Europe/Kyiv"))), "off")
        self.assertEqual(schedule.state_at(datetime(2026, 10, 18, 1, 0, tzinfo=ZoneInfo("Europe/Kyiv"))), "off")
        self.assertEqual(schedule.state_at(datetime(2026, 10, 18, 2, 0, tzinfo=ZoneInfo("Europe/Kyiv"))), "on")

        parser = AlertsParser()
        today = datetime.now(ZoneInfo("Europe/Kyiv")).strftime("%d.%m.%Y")
        parser._get_multi_source_schedule = lambda *_args: None
        parser._fetch_url = lambda _url: (
            f"<title>Графік {today}</title><b>Група 1</b>"
            "<div>22:00 - 02:00 OFF</div><div>02:00 - 22:00 ON</div>"
        )
        with verified_legacy_route("kyiv", "1.1"):
            parsed_schedule = parser.get_schedule("kyiv", 1, 1)
        self.assertTrue(_covers_full_day(parsed_schedule.intervals))

    def test_wrapped_intervals_do_not_make_incomplete_or_ambiguous_days_valid(self) -> None:
        incomplete = [ScheduleInterval(time(22), time(2), "off")]
        overlapping = [
            ScheduleInterval(time(22), time(2), "off"),
            ScheduleInterval(time(0), time(3), "on"),
            ScheduleInterval(time(2), time(22), "on"),
        ]
        ambiguous = [
            ScheduleInterval(time(0), time(6), "on"),
            ScheduleInterval(time(6), time(6), "off"),
            ScheduleInterval(time(6), time(0), "on", ends_at_midnight=True),
        ]

        self.assertFalse(_covers_full_day(incomplete))
        self.assertFalse(_covers_full_day(overlapping))
        self.assertFalse(_covers_full_day(ambiguous))
        self.assertFalse(_covers_full_day([]))

        invalid_start = _extract_group_intervals(
            "Група 1\n24:00 - 02:00 OFF\n02:00 - 24:00 ON", 1, 1
        )
        self.assertFalse(_covers_full_day(invalid_start))

    def test_incomplete_source_day_is_rejected_before_it_can_be_snapshotted(self) -> None:
        full_day = [
            ScheduleInterval(time(0), time(6), "on"),
            ScheduleInterval(time(6), time(8), "off"),
            ScheduleInterval(time(8), time(16), "on"),
            ScheduleInterval(time(16), time(20), "off"),
            ScheduleInterval(time(20), time(0), "on", ends_at_midnight=True),
        ]
        missing_passed_interval = [item for item in full_day if item.start != time(6)]
        self.assertTrue(_covers_full_day(full_day))
        self.assertFalse(_covers_full_day(missing_passed_interval))

        parser = AlertsParser()
        today = datetime.now(ZoneInfo("Europe/Kyiv")).strftime("%d.%m.%Y")
        parser._get_multi_source_schedule = lambda *_args: None
        parser._fetch_url = lambda _url: (
            f"<title>Графік {today}</title>"
            "<b>Група 4.2</b>"
            "<div>00:00 - 06:00 ON</div>"
            "<div>08:00 - 16:00 ON</div>"
            "<div>16:00 - 20:00 OFF</div>"
            "<div>20:00 - 24:00 ON</div>"
        )
        with verified_legacy_route("cherkaska-oblast", "4.2"):
            with self.assertRaises(ScheduleNotFoundError):
                parser.get_schedule("cherkaska-oblast", 4, 2)

    def test_invalid_or_missing_dates_are_not_invented(self) -> None:
        soup = BeautifulSoup("<title>Графік</title><h1>Графік, 31.02.2026</h1>", "html.parser")
        self.assertIsNone(_extract_schedule_date(soup, "https://alerts.org.ua/kyiv/"))

    def test_only_explicit_source_text_confirms_an_empty_schedule(self) -> None:
        parser = AlertsParser()
        today = datetime.now(ZoneInfo("Europe/Kyiv")).strftime("%d.%m.%Y")
        parser._get_multi_source_schedule = lambda *_args: None
        parser._fetch_url = lambda _url: (
            f"<title>Графік {today}</title><h1>Графік на {today}</h1>"
            "<p>Сьогодні відключень не буде</p>"
        )
        with verified_legacy_route("kyiv", "1.1"):
            schedule = parser.get_schedule("kyiv", 1, 1)
        self.assertEqual(schedule.intervals, [])
        self.assertTrue(schedule.confirmed_empty)

        parser._fetch_url = lambda _url: f"<title>Графік {today}</title><h1>Графік</h1>"
        with verified_legacy_route("kyiv", "1.1"):
            with self.assertRaises(ScheduleNotFoundError):
                parser.get_schedule("kyiv", 1, 1)


if __name__ == "__main__":
    unittest.main()
