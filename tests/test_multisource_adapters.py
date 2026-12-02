from __future__ import annotations

import json
import threading
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

import requests
from bs4 import BeautifulSoup
from parsing.adapters.bezsvitla import BezSvitlaParser
from parsing.adapters.egrafik import EGrafikParser
from parsing.adapters.mapasvitla import MapaSvitlaParser
from parsing.config import load_parser_config
from parsing.consensus import build_consensus
from parsing.manager import ParserManager
from parsing.models import FetchStatus, ScheduleInterval, SourceScheduleObservation, SourceTarget
from parsing.normalization import covers_full_day, local_date


FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 11, 28, 8, 0, tzinfo=timezone.utc)
TARGET = SourceTarget(
    "https://e-grafik.pp.ua/grafik/cherkaska-oblast/",
    "cherkaska-oblast",
    4,
    2,
)
MAPA_TARGET = SourceTarget(
    "https://mapasvitla.com.ua/cherkaska-oblast/cherkasyoblenergo/4.2",
    "cherkaska-oblast",
    4,
    2,
    operator_id="cherkasyoblenergo",
    source_region_slug="cherkaska-oblast",
)
BEZ_TARGET = SourceTarget(
    "https://bezsvitla.com.ua/cherkaska-oblast",
    "cherkaska-oblast",
    4,
    2,
    operator_id="cherkasyoblenergo",
    source_region_slug="cherkaska-oblast",
)


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def observation(
    source_id: str,
    intervals: tuple[ScheduleInterval, ...],
    *,
    region: str = "cherkaska-oblast",
    queue: int = 4,
    subqueue: int = 2,
    schedule_day: date = date(2026, 11, 28),
    fetched_at: datetime = NOW,
    source_updated_at: datetime | None = None,
) -> SourceScheduleObservation:
    return SourceScheduleObservation(
        source_id=source_id,
        region_slug=region,
        operator_id="cherkasyoblenergo",
        queue=queue,
        subqueue=subqueue,
        schedule_date=schedule_day,
        observed_at=fetched_at,
        source_updated_at=source_updated_at,
        fetch_status=FetchStatus.SUCCESS,
        intervals=intervals,
        poll_id=uuid4(),
        is_cached=False,
        poll_completed_at=fetched_at + timedelta(milliseconds=1),
    )


class AdapterFixtureTests(unittest.TestCase):
    def test_egrafik_live_fixture(self) -> None:
        result = EGrafikParser().parse(fixture("egrafik.html"), TARGET, NOW)
        self.assertEqual(result.fetch_status, FetchStatus.SUCCESS)
        self.assertEqual(result.schedule_date, date(2026, 11, 28))
        self.assertIsNone(result.operator_id)
        self.assertTrue(result.is_valid)
        self.assertIn(ScheduleInterval(600, 780, "off"), result.intervals)

    def test_mapasvitla_live_fixture(self) -> None:
        result = MapaSvitlaParser().parse(fixture("mapasvitla.html"), MAPA_TARGET, NOW)
        self.assertEqual(result.fetch_status, FetchStatus.SUCCESS)
        self.assertEqual(result.schedule_date, date(2026, 11, 28))
        self.assertEqual(result.operator_id, "cherkasyoblenergo")
        self.assertIn(ScheduleInterval(600, 780, "off"), result.intervals)

    def test_mapasvitla_explicit_no_data_is_not_treated_as_power_on(self) -> None:
        target = SourceTarget(
            "https://mapasvitla.com.ua/chernivetska-oblast/chernivtsioblenergo/1.1",
            "chernivetcka-oblast",
            1,
            1,
            operator_id="chernivtsioblenergo",
            source_region_slug="chernivetska-oblast",
        )
        result = MapaSvitlaParser().parse(
            fixture("mapasvitla_no_schedule.html"), target, NOW
        )
        self.assertEqual(result.fetch_status, FetchStatus.INCOMPLETE)
        self.assertEqual(result.error_code, "schedule_intervals_missing")
        self.assertEqual(result.intervals, ())

    def test_mapasvitla_explicit_no_outages_is_a_complete_all_day_schedule(self) -> None:
        target = SourceTarget(
            "https://mapasvitla.com.ua/lvivska-oblast/lvivoblenergo/1.1",
            "lvivska-oblast",
            1,
            1,
            operator_id="lvivoblenergo",
            source_region_slug="lvivska-oblast",
        )
        result = MapaSvitlaParser().parse(
            fixture("mapasvitla_no_outages.html"), target, NOW
        )
        self.assertEqual(result.fetch_status, FetchStatus.SUCCESS)
        self.assertEqual(result.schedule_date, date(2026, 11, 28))
        self.assertEqual(result.operator_id, "lvivoblenergo")
        self.assertEqual(result.intervals, (ScheduleInterval(0, 1440, "on"),))

    def test_mapasvitla_rejects_page_for_another_region_or_queue(self) -> None:
        wrong_region = SourceTarget(
            "https://mapasvitla.com.ua/chernivetska-oblast/chernivtsioblenergo/4.2",
            "chernivetcka-oblast",
            4,
            2,
            operator_id="chernivtsioblenergo",
            source_region_slug="chernivetska-oblast",
        )
        result = MapaSvitlaParser().parse(
            fixture("mapasvitla.html"), wrong_region, NOW
        )
        self.assertEqual(result.fetch_status, FetchStatus.INCOMPLETE)
        self.assertEqual(result.error_code, "page_context_mismatch")

    def test_bezsvitla_live_fixture(self) -> None:
        result = BezSvitlaParser().parse(fixture("bezsvitla.html"), BEZ_TARGET, NOW)
        self.assertEqual(result.fetch_status, FetchStatus.SUCCESS)
        self.assertEqual(result.schedule_date, date(2026, 11, 28))
        self.assertEqual(result.operator_id, "cherkasyoblenergo")
        self.assertEqual(
            result.source_updated_at,
            datetime.fromisoformat("2026-11-27T20:45:02+02:00"),
        )
        self.assertIn(ScheduleInterval(600, 780, "off"), result.intervals)

    def test_bezsvitla_rejects_html_for_another_region(self) -> None:
        target = SourceTarget(
            "https://bezsvitla.com.ua/vinnytska-oblast",
            "vinnytcka-oblast",
            4,
            2,
            operator_id="voe",
            source_region_slug="vinnytska-oblast",
        )
        result = BezSvitlaParser().parse(fixture("bezsvitla.html"), target, NOW)
        self.assertEqual(result.fetch_status, FetchStatus.INCOMPLETE)
        self.assertEqual(result.error_code, "page_context_mismatch")

    def test_bezsvitla_rejects_an_unmatched_operator(self) -> None:
        target = replace(BEZ_TARGET, operator_id="voe")
        result = BezSvitlaParser().parse(fixture("bezsvitla.html"), target, NOW)
        self.assertEqual(result.fetch_status, FetchStatus.INCOMPLETE)
        self.assertEqual(result.error_code, "operator_context_mismatch")

    def test_bezsvitla_rejects_a_slot_without_an_explicit_state(self) -> None:
        soup = BeautifulSoup(fixture("bezsvitla.html"), "html.parser")
        save_button = soup.select_one('[data-queue-code="4.2"]')
        card = save_button.find_parent("article") if save_button else None
        slot = card.select_one(".bz-schedule-slot") if card else None
        self.assertIsNotNone(slot)
        slot["class"] = ["bz-schedule-slot", "bz-schedule-slot--unknown"]
        result = BezSvitlaParser().parse(str(soup), BEZ_TARGET, NOW)
        self.assertEqual(result.fetch_status, FetchStatus.INCOMPLETE)
        self.assertEqual(result.error_code, "invalid_schedule_state")

    def test_adapters_reject_html_without_schedule(self) -> None:
        for parser in (EGrafikParser(), MapaSvitlaParser(), BezSvitlaParser()):
            target = BEZ_TARGET if parser.source_id == "bezsvitla" else TARGET
            result = parser.parse("<html><body>Just a moment</body></html>", target, NOW)
            self.assertNotEqual(result.fetch_status, FetchStatus.SUCCESS)

    def test_queue_41_and_42_are_not_mixed(self) -> None:
        for parser, name in (
            (EGrafikParser(), "egrafik.html"),
            (BezSvitlaParser(), "bezsvitla.html"),
        ):
            with self.subTest(source=parser.source_id):
                html = fixture(name)
                source_target = BEZ_TARGET if parser.source_id == "bezsvitla" else TARGET
                queue_41 = parser.parse(
                    html,
                    replace(source_target, queue=4, subqueue=1),
                    NOW,
                )
                queue_42 = parser.parse(html, source_target, NOW)
                self.assertTrue(queue_41.is_valid)
                self.assertTrue(queue_42.is_valid)
                self.assertNotEqual(queue_41.intervals, queue_42.intervals)

        mapa_41 = MapaSvitlaParser().parse(
            fixture("mapasvitla.html"),
            SourceTarget(
                "https://mapasvitla.com.ua/cherkaska-oblast/cherkasyoblenergo/4.1",
                TARGET.region_slug,
                4,
                1,
            ),
            NOW,
        )
        self.assertFalse(mapa_41.is_valid)

    def test_all_twelve_queue_cards_are_complete_on_multi_queue_pages(self) -> None:
        for parser, name in (
            (EGrafikParser(), "egrafik.html"),
            (BezSvitlaParser(), "bezsvitla.html"),
        ):
            with self.subTest(source=parser.source_id):
                html = fixture(name)
                source_url = (
                    "https://e-grafik.pp.ua/grafik/cherkaska-oblast/"
                    if parser.source_id == "egrafik"
                    else BEZ_TARGET.source_url
                )
                observations = {}
                for queue in range(1, 7):
                    for subqueue in (1, 2):
                        target = (
                            SourceTarget(
                                source_url,
                                TARGET.region_slug,
                                queue,
                                subqueue,
                            )
                            if parser.source_id == "egrafik"
                            else replace(BEZ_TARGET, queue=queue, subqueue=subqueue)
                        )
                        result = parser.parse(html, target, NOW)
                        self.assertTrue(result.is_valid, result.error_code)
                        self.assertTrue(covers_full_day(result.intervals))
                        observations[result.queue_name] = result.content_hash
                self.assertEqual(len(observations), 12)
                self.assertNotEqual(observations["4.1"], observations["4.2"])

    def test_adapters_reject_queue_not_present_on_requested_page(self) -> None:
        for parser, name in (
            (EGrafikParser(), "egrafik.html"),
            (MapaSvitlaParser(), "mapasvitla.html"),
            (BezSvitlaParser(), "bezsvitla.html"),
        ):
            with self.subTest(source=parser.source_id):
                url = (
                    BEZ_TARGET.source_url
                    if parser.source_id == "bezsvitla"
                    else TARGET.source_url
                )
                if parser.source_id == "mapasvitla":
                    url = "https://mapasvitla.com.ua/cherkaska-oblast/cherkasyoblenergo/7.1"
                target = (
                    replace(BEZ_TARGET, queue=7, subqueue=1)
                    if parser.source_id == "bezsvitla"
                    else SourceTarget(url, TARGET.region_slug, 7, 1)
                )
                result = parser.parse(fixture(name), target, NOW)
                self.assertFalse(result.is_valid)

    def test_mapasvitla_does_not_invent_missing_schedule_date(self) -> None:
        html = fixture("mapasvitla.html").replace("сб<!-- -->, <!-- -->28.11", "сб<!-- -->, <!-- -->99.99")
        result = MapaSvitlaParser().parse(html, MAPA_TARGET, NOW)
        self.assertNotEqual(result.fetch_status, FetchStatus.SUCCESS)
        self.assertIsNone(result.schedule_date)

    def test_mapasvitla_accepts_spaced_dash_and_operator_name_variant(self) -> None:
        html = """
        <link rel="canonical" href="https://mapasvitla.com.ua/cherkaska-oblast/cherkasyoblenergo/2.1">
        <a href="/cherkaska-oblast">Черкаська область</a>
        <a href="/cherkaska-oblast#op-cherkasyoblenergo">Черкасиобленерго</a>
        <h1>Черга 2.1, Черкасиобленерго — графік відключень</h1>
        <p>Сьогодні сб, 28.11</p>
        <div data-day="today">
          <h2>План на сьогодні, сб 28.11</h2>
          <p>06:00 – 08:00 · 2 год</p>
          <p>13:00 – 16:00 · 3 год</p>
          <p>19:00 – 22:00 · 3 год</p>
        </div>
        """
        target = SourceTarget(
            "https://mapasvitla.com.ua/cherkaska-oblast/cherkasyoblenergo/2.1",
            "cherkaska-oblast",
            2,
            1,
            operator_id="cherkasyoblenergo",
            source_region_slug="cherkaska-oblast",
        )
        result = MapaSvitlaParser().parse(html, target, NOW)
        self.assertTrue(result.is_valid)
        self.assertEqual(result.schedule_date, date(2026, 11, 28))
        self.assertEqual(
            result.periods_without_power,
            (
                ScheduleInterval(360, 480, "off"),
                ScheduleInterval(780, 960, "off"),
                ScheduleInterval(1140, 1320, "off"),
            ),
        )

    def test_live_e_grafik_fixture_is_rejected_for_a_different_region(self) -> None:
        target = SourceTarget(
            "https://e-grafik.pp.ua/grafik/kharkivska-oblast/",
            "harkivska-oblast",
            1,
            1,
            source_region_slug="kharkivska-oblast",
            region_marker="Харківській області",
        )
        result = EGrafikParser().parse(fixture("egrafik.html"), target, NOW)
        self.assertEqual(result.fetch_status, FetchStatus.INCOMPLETE)
        self.assertEqual(result.error_code, "target_region_missing")

    def test_egrafik_requires_a_parseable_source_update_time(self) -> None:
        html = fixture("egrafik.html").replace(
            'data-updated="2026-11-27T18:50:01.988Z"',
            'data-updated="not-a-timestamp"',
        )
        result = EGrafikParser().parse(html, TARGET, NOW)
        self.assertEqual(result.fetch_status, FetchStatus.INCOMPLETE)
        self.assertEqual(result.error_code, "source_update_time_missing_or_invalid")

    def test_response_decoder_uses_html_encoding_detection(self) -> None:
        response = Mock(
            content="<title>Сумській області</title>".encode("utf-8"),
            headers={"Content-Type": "text/html"},
            apparent_encoding="utf-8",
            encoding="ISO-8859-1",
            text="<title>broken</title>",
        )
        self.assertEqual(
            ParserManager._response_text(response),
            "<title>Сумській області</title>",
        )


class ConfigAndConsensusTests(unittest.TestCase):
    SCHEDULE = (
        ScheduleInterval(0, 600, "on"),
        ScheduleInterval(600, 780, "off"),
        ScheduleInterval(780, 1440, "on"),
    )
    ALTERNATE = (
        ScheduleInterval(0, 600, "on"),
        ScheduleInterval(600, 720, "off"),
        ScheduleInterval(720, 1440, "on"),
    )

    def test_two_matching_sources_build_consensus(self) -> None:
        consensus = build_consensus(
            (observation("egrafik", self.SCHEDULE), observation("mapasvitla", self.SCHEDULE)),
            now=NOW,
            min_sources=2,
            priorities={"egrafik": 1, "mapasvitla": 2},
        )
        self.assertEqual(consensus.selected.source_id, "egrafik")
        self.assertEqual(consensus.confirmed_sources, ())
        self.assertTrue(consensus.is_unverified_consensus)

    def test_two_independent_sources_build_verified_consensus(self) -> None:
        consensus = build_consensus(
            (observation("egrafik", self.SCHEDULE), observation("mapasvitla", self.SCHEDULE)),
            now=NOW,
            min_sources=2,
            source_independence_groups={
                "egrafik": "upstream-egrafik",
                "mapasvitla": "upstream-mapasvitla",
            },
        )
        self.assertEqual(consensus.confirmed_sources, ("egrafik", "mapasvitla"))
        self.assertFalse(consensus.is_unverified_consensus)
        self.assertEqual(consensus.reason, "verified_independent_sources")

    def test_three_and_four_identical_sources_are_counted_once_each(self) -> None:
        for source_ids, expected_count in (
            (("egrafik", "mapasvitla", "alerts_energy"), 3),
            (("egrafik", "mapasvitla", "alerts_energy", "bezsvitla"), 4),
        ):
            result = build_consensus(
                tuple(observation(source, self.SCHEDULE) for source in source_ids),
                now=NOW,
                min_sources=2,
                source_independence_groups={
                    source_id: f"upstream-{source_id}" for source_id in source_ids
                },
            )
            self.assertEqual(len(result.confirmed_sources), expected_count)

    def test_duplicate_observation_from_one_source_does_not_vote_twice(self) -> None:
        result = build_consensus(
            (observation("egrafik", self.SCHEDULE), observation("egrafik", self.SCHEDULE)),
            now=NOW,
            min_sources=2,
        )
        self.assertEqual(result.selected.source_id, "egrafik")
        self.assertEqual(result.confirmed_sources, ())

    def test_reused_poll_id_cannot_confirm_two_sources(self) -> None:
        poll_id = uuid4()
        result = build_consensus(
            (
                replace(observation("egrafik", self.SCHEDULE), poll_id=poll_id),
                replace(observation("mapasvitla", self.SCHEDULE), poll_id=poll_id),
            ),
            now=NOW,
            min_sources=2,
            source_independence_groups={
                "egrafik": "upstream-egrafik",
                "mapasvitla": "upstream-mapasvitla",
            },
        )
        self.assertEqual(result.confirmed_sources, ())
        self.assertTrue(result.is_unverified_consensus)

    def test_two_against_two_is_conflicting_and_priority_deterministic(self) -> None:
        result = build_consensus(
            (
                observation("egrafik", self.SCHEDULE),
                observation("mapasvitla", self.SCHEDULE),
                observation("alerts_energy", self.ALTERNATE),
                observation("bezsvitla", self.ALTERNATE),
            ),
            now=NOW,
            min_sources=2,
            source_independence_groups={
                source_id: f"upstream-{source_id}"
                for source_id in ("egrafik", "mapasvitla", "alerts_energy", "bezsvitla")
            },
            priorities={"egrafik": 1, "mapasvitla": 2, "alerts_energy": 3, "bezsvitla": 4},
        )
        self.assertEqual(result.selected.source_id, "egrafik")
        self.assertTrue(result.has_conflict)
        self.assertEqual(result.confirmed_sources, ())

    def test_three_against_one_has_majority_but_surfaces_conflict(self) -> None:
        result = build_consensus(
            (
                observation("egrafik", self.SCHEDULE),
                observation("mapasvitla", self.SCHEDULE),
                observation("alerts_energy", self.SCHEDULE),
                observation("bezsvitla", self.ALTERNATE),
            ),
            now=NOW,
            min_sources=2,
            source_independence_groups={
                source_id: f"upstream-{source_id}"
                for source_id in ("egrafik", "mapasvitla", "alerts_energy", "bezsvitla")
            },
        )
        self.assertEqual(result.confirmed_sources, ())
        self.assertTrue(result.has_conflict)

    def test_all_different_schedules_are_not_confirmed(self) -> None:
        variants = (
            self.SCHEDULE,
            self.ALTERNATE,
            (ScheduleInterval(0, 300, "on"), ScheduleInterval(300, 1440, "off")),
            (ScheduleInterval(0, 900, "off"), ScheduleInterval(900, 1440, "on")),
        )
        result = build_consensus(
            tuple(observation(source, value) for source, value in zip(
                ("egrafik", "mapasvitla", "alerts_energy", "bezsvitla"), variants
            )),
            now=NOW,
            min_sources=2,
        )
        self.assertTrue(result.has_conflict)
        self.assertEqual(result.confirmed_sources, ())

    def test_invalid_result_is_not_counted_as_a_vote(self) -> None:
        invalid = SourceScheduleObservation(
            source_id="bezsvitla",
            region_slug="cherkaska-oblast",
            operator_id="cherkasyoblenergo",
            queue=4,
            subqueue=2,
            schedule_date=date(2026, 11, 28),
            observed_at=NOW,
            source_updated_at=None,
            fetch_status=FetchStatus.INCOMPLETE,
            error_code="invalid_fixture",
        )
        result = build_consensus(
            (observation("egrafik", self.SCHEDULE), invalid),
            now=NOW,
            min_sources=2,
        )
        self.assertEqual(result.selected.source_id, "egrafik")
        self.assertEqual(result.confirmed_sources, ())

    def test_operatorless_result_is_not_selected_or_counted_as_a_vote(self) -> None:
        operatorless = replace(
            observation("egrafik", self.SCHEDULE),
            operator_id=None,
        )
        result = build_consensus(
            (operatorless, observation("mapasvitla", self.SCHEDULE)),
            now=NOW,
            min_sources=2,
        )
        self.assertEqual(result.selected.source_id, "mapasvitla")
        self.assertEqual(result.confirmed_sources, ())

    def test_different_dates_queues_and_regions_are_not_compared_as_votes(self) -> None:
        variants = (
            observation("egrafik", self.SCHEDULE),
            observation("mapasvitla", self.SCHEDULE, schedule_day=date(2026, 11, 27)),
            observation("alerts_energy", self.SCHEDULE, queue=4, subqueue=1),
            observation("bezsvitla", self.SCHEDULE, region="kyivska-oblast"),
        )
        result = build_consensus(variants, now=NOW, min_sources=2)
        self.assertIsNone(result.selected)
        self.assertFalse(result.has_conflict)

    def test_multiple_stale_sources_cannot_form_current_day_consensus(self) -> None:
        stale = (
            observation("egrafik", self.SCHEDULE, schedule_day=date(2026, 11, 27)),
            observation("mapasvitla", self.SCHEDULE, schedule_day=date(2026, 11, 27)),
        )
        result = build_consensus(stale, now=NOW, min_sources=2)
        self.assertIsNone(result.selected)
        self.assertEqual(result.reason, "no_valid_source_results")

    def test_schedule_day_rollover_uses_europe_kyiv(self) -> None:
        before_kyiv_midnight = datetime(2026, 11, 27, 21, 59, tzinfo=timezone.utc)
        at_kyiv_midnight = datetime(2026, 11, 27, 22, 0, tzinfo=timezone.utc)
        self.assertEqual(local_date(before_kyiv_midnight), date(2026, 11, 27))
        self.assertEqual(local_date(at_kyiv_midnight), date(2026, 11, 28))

    def test_one_upstream_shared_by_multiple_publishers_remains_unverified(self) -> None:
        result = build_consensus(
            (observation("egrafik", self.SCHEDULE), observation("mapasvitla", self.SCHEDULE)),
            now=NOW,
            min_sources=2,
            source_independence_groups={
                "egrafik": "shared-upstream",
                "mapasvitla": "shared-upstream",
            },
        )
        self.assertTrue(result.is_unverified_consensus)
        self.assertEqual(result.confirmed_sources, ())
        self.assertEqual(result.reason, "matching_sources_independence_not_verified")

    def test_conflicting_sources_do_not_confirm(self) -> None:
        left = (
            ScheduleInterval(0, 600, "on"),
            ScheduleInterval(600, 780, "off"),
            ScheduleInterval(780, 1440, "on"),
        )
        right = (
            ScheduleInterval(0, 600, "on"),
            ScheduleInterval(600, 720, "off"),
            ScheduleInterval(720, 1440, "on"),
        )
        consensus = build_consensus(
            (observation("egrafik", left), observation("mapasvitla", right)),
            now=NOW,
            min_sources=2,
        )
        self.assertTrue(consensus.has_conflict)
        self.assertIsNone(consensus.selected)

    def test_broken_config_uses_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "parsers.json"
            path.write_text("{broken", encoding="utf-8")
            config = load_parser_config(path)
        self.assertTrue(config.enabled)
        self.assertEqual(config.default_source, "egrafik")

    def test_missing_config_uses_safe_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = load_parser_config(Path(directory) / "missing.json")
        self.assertTrue(config.enabled)
        self.assertEqual(config.default_source, "egrafik")

    def test_invalid_integer_flags_fall_back_safely(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "parsers.json"
            path.write_text(json.dumps({
                "enabled": True,
                "default_source": "egrafik",
                "consensus_min_sources": True,
            }), encoding="utf-8")
            config = load_parser_config(path)
        self.assertEqual(config.consensus_min_sources, 2)

    def test_disabled_default_is_still_represented_in_config(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "parsers.json"
            path.write_text(json.dumps({
                "enabled": True,
                "default_source": "egrafik",
                "parsers": {
                    "egrafik": {"enabled": False, "priority": 1},
                    "mapasvitla": {"enabled": True, "priority": 2},
                },
            }), encoding="utf-8")
            config = load_parser_config(path)
        self.assertFalse(config.parsers["egrafik"]["enabled"])
        self.assertTrue(config.parsers["mapasvitla"]["enabled"])


class ParserManagerFallbackTests(unittest.TestCase):
    SOURCES = ("egrafik", "mapasvitla", "alerts_energy", "bezsvitla")

    def _manager(self, directory: str, enabled: dict[str, bool] | None = None) -> ParserManager:
        path = Path(directory) / "parsers.json"
        path.write_text(json.dumps({
            "enabled": True,
            "default_source": "egrafik",
            "consensus_enabled": True,
            "consensus_min_sources": 2,
            "fallback_enabled": True,
            "timeout_seconds": 2,
            "max_retries": 0,
            "parallelism": 4,
            "parsers": {
                source: {"enabled": (enabled or {}).get(source, True), "priority": index + 1}
                for index, source in enumerate(self.SOURCES)
            },
        }), encoding="utf-8")
        return ParserManager(config_path=path)

    def test_each_source_failure_falls_back_to_highest_priority_available(self) -> None:
        for failed_source in self.SOURCES:
            with self.subTest(failed_source=failed_source), tempfile.TemporaryDirectory() as directory:
                manager = self._manager(directory)
                validated_sources = ("mapasvitla", "bezsvitla")
                expected = next(
                    source for source in validated_sources if source != failed_source
                )

                def fetch(source_id, target, now):
                    if source_id == failed_source:
                        return manager._failed(source_id, target, now, "offline", FetchStatus.UNAVAILABLE)
                    return observation(source_id, ConfigAndConsensusTests.SCHEDULE)

                with patch.object(manager, "_fetch", side_effect=fetch):
                    selected, _, cached = manager.fetch_schedule(
                        "cherkaska-oblast", 4, 2, now=NOW
                    )
                self.assertEqual(selected.source_id, expected)
                self.assertFalse(cached)
                manager.close()

    def test_empty_region_is_not_rewritten_to_cherkasy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = self._manager(directory)
            with patch.object(manager, "_fetch") as fetch:
                selected, _, _ = manager.fetch_schedule("", 4, 2, now=NOW)
                unsupported, _, _ = manager.fetch_schedule(
                    "dnipropetrovska-oblast", 4, 2, now=NOW
                )
            self.assertIsNone(selected)
            self.assertIsNone(unsupported)
            fetch.assert_not_called()
            manager.close()

    def test_manager_rejects_valid_schedule_with_unverified_operator_mapping(self) -> None:
        manager = ParserManager()
        target = manager._target("cherkaska-oblast", 4, 2, "egrafik")
        response = Mock(
            status_code=200,
            headers={"Content-Type": "text/html"},
            text=fixture("egrafik.html"),
        )
        parsed = observation("egrafik", ConfigAndConsensusTests.SCHEDULE)
        with (
            patch.object(manager, "_get_session", return_value=Mock(get=Mock(return_value=response))),
            patch.object(manager.adapters["egrafik"], "parse", return_value=parsed),
        ):
            result = manager._fetch("egrafik", target, NOW)

        self.assertEqual(result.fetch_status, FetchStatus.INCOMPLETE)
        self.assertEqual(result.error_code, "source_context_mismatch")
        manager.close()

    def test_manager_rejects_observation_from_a_different_source(self) -> None:
        manager = ParserManager()
        target = manager._target("cherkaska-oblast", 4, 2, "mapasvitla")
        response = Mock(
            status_code=200,
            headers={"Content-Type": "text/html"},
            text=fixture("mapasvitla.html"),
        )
        parsed = observation("bezsvitla", ConfigAndConsensusTests.SCHEDULE)
        with (
            patch.object(manager, "_get_session", return_value=Mock(get=Mock(return_value=response))),
            patch.object(manager.adapters["mapasvitla"], "parse", return_value=parsed),
        ):
            result = manager._fetch("mapasvitla", target, NOW)

        self.assertEqual(result.fetch_status, FetchStatus.INCOMPLETE)
        self.assertEqual(result.error_code, "source_context_mismatch")
        manager.close()

    def test_executor_resizes_when_parallelism_config_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = self._manager(directory)
            config_path = Path(directory) / "parsers.json"
            updated = json.loads(config_path.read_text(encoding="utf-8"))
            updated["parallelism"] = 2
            config_path.write_text(json.dumps(updated), encoding="utf-8")
            manager.reload_config()
            self.assertEqual(manager._executor_parallelism, 2)
            self.assertEqual(manager._executor._max_workers, 2)
            manager.close()

    def test_disabled_default_falls_back_and_all_disabled_returns_no_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = self._manager(directory, {"egrafik": False})
            with patch.object(
                manager, "_fetch",
                side_effect=lambda source, _target, _now: observation(
                    source, ConfigAndConsensusTests.SCHEDULE
                ),
            ):
                selected, _, _ = manager.fetch_schedule("cherkaska-oblast", 4, 2, now=NOW)
            self.assertEqual(selected.source_id, "mapasvitla")
            manager.close()

        with tempfile.TemporaryDirectory() as directory:
            manager = self._manager(directory, {source: False for source in self.SOURCES})
            manager.cache.put(observation("egrafik", ConfigAndConsensusTests.SCHEDULE))
            selected, _, cached = manager.fetch_schedule("cherkaska-oblast", 4, 2, now=NOW)
            self.assertIsNone(selected)
            self.assertFalse(cached)
            manager.close()

    def test_cache_is_used_only_after_no_current_valid_results(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = self._manager(directory)
            cached_observation = observation("mapasvitla", ConfigAndConsensusTests.SCHEDULE)
            manager.cache.put(cached_observation)
            with patch.object(
                manager, "_fetch",
                side_effect=lambda source, target, now: manager._failed(
                    source, target, now, "offline", FetchStatus.UNAVAILABLE
                ),
            ):
                selected, result, cached = manager.fetch_schedule("cherkaska-oblast", 4, 2, now=NOW)
            self.assertTrue(cached)
            self.assertEqual(result.reason, "cached")
            self.assertEqual(selected.source_id, "mapasvitla")
            manager.close()

    def test_health_cooldown_reuses_fresh_observation_as_cached(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = self._manager(directory, {
                "egrafik": False,
                "mapasvitla": True,
                "alerts_energy": False,
                "bezsvitla": False,
            })
            valid = observation(
                "mapasvitla",
                ConfigAndConsensusTests.SCHEDULE,
                fetched_at=NOW,
                source_updated_at=NOW,
            )
            with patch.object(
                manager,
                "_fetch",
                return_value=valid,
            ):
                first, _, first_cached = manager.fetch_schedule(
                    "cherkaska-oblast", 4, 2, now=NOW
                )
                second, _, second_cached = manager.fetch_schedule(
                    "cherkaska-oblast",
                    4,
                    2,
                    now=NOW + timedelta(seconds=30),
                )

            self.assertEqual(first.source_id, "mapasvitla")
            self.assertEqual(second.source_id, "mapasvitla")
            self.assertFalse(first_cached)
            self.assertTrue(second_cached)
            manager.close()

    def test_cache_rejects_invalid_and_old_results(self) -> None:
        manager = ParserManager()
        invalid = SourceScheduleObservation(
            source_id="egrafik", region_slug="cherkaska-oblast", operator_id=None,
            queue=4, subqueue=2, schedule_date=None, observed_at=NOW,
            source_updated_at=None, fetch_status=FetchStatus.INCOMPLETE,
        )
        self.assertFalse(manager.cache.put(invalid))
        operatorless = replace(
            observation(
                "egrafik",
                ConfigAndConsensusTests.SCHEDULE,
                region="sumska-oblast",
                queue=1,
                subqueue=1,
            ),
            operator_id=None,
        )
        self.assertFalse(manager.cache.put(operatorless))
        self.assertIsNone(manager.cache.get("sumska-oblast", 1, 1))
        overlapping = observation(
            "egrafik",
            (ScheduleInterval(0, 900, "on"), ScheduleInterval(600, 1440, "off")),
        )
        self.assertFalse(manager.cache.put(overlapping))
        old = observation(
            "egrafik", ConfigAndConsensusTests.SCHEDULE,
            schedule_day=date(2026, 11, 27),
        )
        manager.cache.put(old)
        with patch.object(
            manager, "_fetch",
            side_effect=lambda source, target, now: manager._failed(
                source, target, now, "offline", FetchStatus.UNAVAILABLE
            ),
        ):
            selected, _, cached = manager.fetch_schedule(
                "cherkaska-oblast", 4, 2, now=NOW
            )
        self.assertIsNone(selected)
        self.assertFalse(cached)
        manager.close()

    def test_kyiv_midnight_accepts_the_new_local_schedule_day(self) -> None:
        manager = ParserManager()
        target = manager._target("cherkaska-oblast", 4, 2, "mapasvitla")
        response = Mock(
            status_code=200,
            headers={"Content-Type": "text/html"},
            text=fixture("mapasvitla.html"),
        )
        at_kyiv_midnight = datetime(2026, 11, 27, 22, 0, tzinfo=timezone.utc)
        parsed = observation(
            "mapasvitla",
            ConfigAndConsensusTests.SCHEDULE,
            fetched_at=at_kyiv_midnight,
        )
        with (
            patch.object(manager, "_get_session", return_value=Mock(get=Mock(return_value=response))),
            patch.object(manager.adapters["mapasvitla"], "parse", return_value=parsed),
        ):
            current = manager._fetch("mapasvitla", target, at_kyiv_midnight)
        self.assertEqual(current.fetch_status, FetchStatus.SUCCESS)
        self.assertEqual(current.schedule_date, date(2026, 11, 28))
        manager.close()

    def test_expired_source_update_is_not_served_from_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = self._manager(directory)
            manager.cache.put(observation(
                "mapasvitla",
                ConfigAndConsensusTests.SCHEDULE,
                source_updated_at=NOW - timedelta(hours=37),
            ))
            failed = manager._failed(
                "mapasvitla",
                manager._target("cherkaska-oblast", 4, 2, "mapasvitla"),
                NOW,
                "offline",
                FetchStatus.UNAVAILABLE,
            )
            with patch.object(manager, "_fetch", return_value=failed):
                selected, _, is_cached = manager.fetch_schedule(
                    "cherkaska-oblast", 4, 2, now=NOW
                )
            self.assertIsNone(selected)
            self.assertFalse(is_cached)
            manager.close()

    def test_stale_live_schedule_is_rejected(self) -> None:
        manager = ParserManager()
        target = manager._target("cherkaska-oblast", 4, 2, "mapasvitla")
        response = Mock(
            status_code=200,
            headers={"Content-Type": "text/html"},
            text=fixture("mapasvitla.html"),
        )
        observed_at = datetime(2026, 11, 29, 8, 0, tzinfo=timezone.utc)
        parsed = observation(
            "mapasvitla",
            ConfigAndConsensusTests.SCHEDULE,
            schedule_day=date(2026, 11, 28),
            fetched_at=observed_at,
        )
        with (
            patch.object(manager, "_get_session", return_value=Mock(get=Mock(return_value=response))),
            patch.object(manager.adapters["mapasvitla"], "parse", return_value=parsed),
        ):
            stale = manager._fetch(
                "mapasvitla",
                target,
                observed_at,
            )
        self.assertEqual(stale.fetch_status, FetchStatus.INCOMPLETE)
        self.assertEqual(stale.error_code, "stale_schedule_date")
        self.assertEqual(manager.health["mapasvitla"].status(), "degraded")
        self.assertEqual(manager.health["mapasvitla"].last_error, "stale_schedule_date")
        manager.close()

    def test_schedule_without_date_is_rejected_by_manager_and_consensus(self) -> None:
        manager = ParserManager()
        target = manager._target("cherkaska-oblast", 4, 2, "mapasvitla")
        response = Mock(
            status_code=200,
            headers={"Content-Type": "text/html"},
            text=fixture("mapasvitla.html"),
        )
        missing_date = observation(
            "mapasvitla",
            ConfigAndConsensusTests.SCHEDULE,
        )
        missing_date = replace(missing_date, schedule_date=None)
        with (
            patch.object(manager, "_get_session", return_value=Mock(get=Mock(return_value=response))),
            patch.object(manager.adapters["mapasvitla"], "parse", return_value=missing_date),
        ):
            rejected = manager._fetch("mapasvitla", target, NOW)
        self.assertEqual(rejected.error_code, "schedule_date_missing")
        manager.close()

        with tempfile.TemporaryDirectory() as directory:
            manager = self._manager(directory)
            missing_date = replace(
                observation("egrafik", ConfigAndConsensusTests.SCHEDULE),
                schedule_date=None,
            )
            with patch.object(manager, "_fetch", return_value=missing_date):
                selected, _, _ = manager.fetch_schedule(
                    "cherkaska-oblast", 4, 2, now=NOW
                )
            self.assertIsNone(selected)
            manager.close()

    def test_temporary_source_failure_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = self._manager(directory)
            fail_once = {"active": True}

            def fetch(source, target, now):
                health = manager._health_for(source, target.region_slug, target.queue, target.subqueue)
                if source == "mapasvitla" and fail_once["active"]:
                    health.record_error("timeout")
                    return manager._failed(source, target, now, "timeout", FetchStatus.UNAVAILABLE)
                if source == "mapasvitla":
                    health.record_success(1, now, manager.config.failback_success_threshold)
                return observation(source, ConfigAndConsensusTests.SCHEDULE)

            with patch.object(manager, "_fetch", side_effect=fetch):
                first, _, _ = manager.fetch_schedule("cherkaska-oblast", 4, 2, now=NOW)
                fail_once["active"] = False
                recoveries = []
                for minute in (5, 10, 15):
                    recoveries.append(manager.fetch_schedule(
                        "cherkaska-oblast", 4, 2, now=NOW + timedelta(minutes=minute)
                    )[0])
            self.assertEqual(first.source_id, "bezsvitla")
            self.assertEqual(recoveries[0].source_id, "bezsvitla")
            self.assertEqual(recoveries[1].source_id, "bezsvitla")
            self.assertEqual(recoveries[2].source_id, "mapasvitla")
            manager.close()

    def test_conflicting_schedules_are_not_written_to_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = self._manager(directory)
            source_ids = self.SOURCES

            def fetch(source, _target, _now):
                intervals = (
                    ConfigAndConsensusTests.SCHEDULE
                    if source in {"egrafik", "mapasvitla"}
                    else ConfigAndConsensusTests.ALTERNATE
                )
                return observation(source, intervals)

            with patch.object(manager, "_fetch", side_effect=fetch):
                selected, consensus, _ = manager.fetch_schedule(
                    "cherkaska-oblast", 4, 2, now=NOW
                )
            self.assertTrue(consensus.has_conflict)
            self.assertIsNotNone(selected)
            self.assertIsNone(manager.cache.get("cherkaska-oblast", 4, 2))
            manager.close()

    def test_executor_threads_and_sessions_are_closed_with_manager(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = self._manager(directory)
            with patch.object(
                manager,
                "_fetch",
                side_effect=lambda source, _target, _now: observation(
                    source, ConfigAndConsensusTests.SCHEDULE
                ),
            ):
                manager.fetch_schedule("cherkaska-oblast", 4, 2, now=NOW)
            worker_names = {
                thread.name for thread in threading.enumerate()
                if thread.name.startswith("lightua-parser")
            }
            self.assertTrue(worker_names)
            self.assertLessEqual(len(worker_names), manager.config.parallelism)
            manager.close()
            self.assertFalse(any(
                thread.name.startswith("lightua-parser")
                for thread in threading.enumerate()
            ))

    def test_http_session_is_reused_per_thread_and_closed(self) -> None:
        manager = ParserManager()
        session = Mock()
        with patch("parsing.manager.requests.Session", return_value=session):
            first = manager._get_session()
            second = manager._get_session()
            self.assertIs(first, second)
            manager.close()
        session.close.assert_called_once()

    def test_schedule_cache_does_not_survive_manager_restart(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = self._manager(directory)
            cached = observation("egrafik", ConfigAndConsensusTests.SCHEDULE)
            self.assertTrue(manager.cache.put(cached))
            manager.close()
            restarted = self._manager(directory)
            self.assertIsNone(restarted.cache.get("cherkaska-oblast", 4, 2))
            restarted.close()

    def test_http_status_timeout_and_retry_handling(self) -> None:
        manager = ParserManager()
        target = manager._target("cherkaska-oblast", 4, 2, "mapasvitla")
        response = Mock(status_code=200, headers={"Content-Type": "text/html"}, text=fixture("egrafik.html"))
        session = Mock()
        session.get.side_effect = [requests.Timeout(), response]
        parsed = observation("mapasvitla", ConfigAndConsensusTests.SCHEDULE)
        with (
            patch.object(manager, "_get_session", return_value=session),
            patch.object(manager.adapters["mapasvitla"], "parse", return_value=parsed),
            patch("parsing.manager.time.sleep"),
        ):
            result = manager._fetch("mapasvitla", target, NOW)
        self.assertTrue(result.is_valid)
        self.assertEqual(session.get.call_count, 2)

        for status in (403, 404, 500):
            with self.subTest(status=status):
                failing = Mock(status_code=status, headers={}, text="<html>unavailable</html>")
                session.get.side_effect = [failing] * (3 if status == 500 else 1)
                with patch.object(manager, "_get_session", return_value=session), patch("parsing.manager.time.sleep"):
                    result = manager._fetch("mapasvitla", target, NOW)
                self.assertEqual(result.fetch_status, FetchStatus.UNAVAILABLE)

        rate_limited = Mock(
            status_code=429,
            headers={"Retry-After": "0"},
            text="<html>rate limited</html>",
        )
        session.get.side_effect = [
            rate_limited,
            Mock(status_code=200, headers={"Content-Type": "text/html"}, text=fixture("egrafik.html")),
        ]
        session.get.reset_mock()
        with patch.object(manager, "_get_session", return_value=session), patch("parsing.manager.time.sleep"):
            result = manager._fetch("mapasvitla", target, NOW)
        self.assertEqual(result.fetch_status, FetchStatus.UNAVAILABLE)
        self.assertEqual(session.get.call_count, 1)

        session.get.side_effect = [
            requests.exceptions.SSLError("certificate failure"),
            response,
        ]
        with (
            patch.object(manager, "_get_session", return_value=session),
            patch.object(manager.adapters["mapasvitla"], "parse", return_value=parsed),
            patch("parsing.manager.time.sleep"),
        ):
            result = manager._fetch("mapasvitla", target, NOW)
        self.assertTrue(result.is_valid)

        malformed = Mock(status_code=200, headers={"Content-Type": "text/html"}, text="<html>challenge</html>")
        session.get.side_effect = [malformed]
        with patch.object(manager, "_get_session", return_value=session):
            result = manager._fetch("mapasvitla", target, NOW)
        self.assertNotEqual(result.fetch_status, FetchStatus.SUCCESS)

        for body in ("", "<html><body>new unknown markup</body></html>"):
            with self.subTest(body=body):
                session.get.side_effect = [
                    Mock(status_code=200, headers={"Content-Type": "text/html"}, text=body)
                ]
                with patch.object(manager, "_get_session", return_value=session):
                    result = manager._fetch("egrafik", target, NOW)
                self.assertNotEqual(result.fetch_status, FetchStatus.SUCCESS)

        long_retry = Mock(status_code=429, headers={"Retry-After": "30"}, text="rate limited")
        session.get.reset_mock()
        session.get.side_effect = [long_retry]
        with patch.object(manager, "_get_session", return_value=session), patch(
            "parsing.manager.time.sleep"
        ) as sleep:
            result = manager._fetch("mapasvitla", target, NOW)
        self.assertEqual(result.fetch_status, FetchStatus.UNAVAILABLE)
        self.assertEqual(session.get.call_count, 1)
        sleep.assert_not_called()
        manager.close()


if __name__ == "__main__":
    unittest.main()
