from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from parsing.alerts_parser import AlertsParser, ScheduleInterval as ClockScheduleInterval
from parsing.consensus import ConsensusResult
from parsing.manager import ParserManager
from parsing.models import FetchStatus, ScheduleInterval, SourceScheduleObservation
from parsing.normalization import KYIV_TZ
from parsing.source_independence import SOURCE_INDEPENDENCE_GROUPS_BY_REGION
from services.autopost import _inspect_schedule


NOW = datetime(2026, 11, 28, 8, 0, tzinfo=timezone.utc)
INTERVALS = (
    ScheduleInterval(0, 360, "on"),
    ScheduleInterval(360, 480, "off"),
    ScheduleInterval(480, 1440, "on"),
)
SOURCES = ("mapasvitla", "bezsvitla")
PRIORITIES = {
    source: priority
    for priority, source in enumerate(
        ("bezsvitla", "mapasvitla", "egrafik", "alerts_energy", "alerts_org"),
        start=1,
    )
}


def observation(
    source_id: str,
    *,
    now: datetime = NOW,
    poll_id: UUID | None = None,
    is_cached: bool | None = False,
) -> SourceScheduleObservation:
    return SourceScheduleObservation(
        source_id=source_id,
        region_slug="cherkaska-oblast",
        operator_id="cherkasyoblenergo",
        queue=4,
        subqueue=2,
        schedule_date=now.astimezone(KYIV_TZ).date(),
        observed_at=now,
        source_updated_at=None,
        fetch_status=FetchStatus.SUCCESS,
        intervals=INTERVALS,
        source_url=f"https://{source_id}.example/schedule",
        poll_id=poll_id or uuid4(),
        is_cached=is_cached,
        poll_completed_at=now + timedelta(milliseconds=1),
    )


def make_manager(
    directory: str,
    *,
    enabled: tuple[str, ...] = ("mapasvitla",),
    source_independence_groups: dict[str, str] | None = None,
) -> ParserManager:
    config_path = Path(directory) / "parsers.json"
    config_path.write_text(
        json.dumps(
            {
                "enabled": True,
                "default_source": enabled[0],
                "consensus_enabled": len(enabled) > 1,
                "consensus_min_sources": 2,
                "fallback_enabled": True,
                "timeout_seconds": 2,
                "max_retries": 1,
                "parallelism": 2,
                "failback_success_threshold": 3,
                "recovery_cooldown_seconds": 5,
                "failure_backoff_base_seconds": 5,
                "failure_backoff_max_seconds": 60,
                "parsers": {
                    source: {
                        "enabled": source in enabled,
                        "priority": PRIORITIES[source],
                        "check_interval_seconds": 60,
                    }
                    for source in ("egrafik", *SOURCES, "alerts_energy", "alerts_org")
                },
            }
        ),
        encoding="utf-8",
    )
    return ParserManager(
        config_path=config_path,
        source_independence_groups=source_independence_groups,
    )


class ParserObservationProvenanceTests(unittest.TestCase):
    INDEPENDENCE_GROUPS = {
        "mapasvitla": "upstream-map",
        "bezsvitla": "upstream-bez",
    }

    def _run_schedule_pipeline(
        self,
        observations: dict[str, SourceScheduleObservation],
        *,
        enabled: tuple[str, ...] = SOURCES,
        independence_groups: dict[str, str] | None = None,
    ):
        with tempfile.TemporaryDirectory() as directory:
            manager = make_manager(
                directory,
                enabled=enabled,
                source_independence_groups=independence_groups,
            )
            parser = object.__new__(AlertsParser)
            parser._multi_source_manager = manager
            result_holder = []
            original_fetch_schedule = manager.fetch_schedule

            def record_fetch_schedule(*args, **kwargs):
                kwargs["now"] = NOW
                result = original_fetch_schedule(*args, **kwargs)
                result_holder.append(result)
                return result

            try:
                with (
                    patch.object(
                        manager,
                        "_fetch",
                        side_effect=lambda source_id, _target, _now: observations[
                            source_id
                        ],
                    ),
                    patch.object(
                        manager,
                        "fetch_schedule",
                        side_effect=record_fetch_schedule,
                    ),
                ):
                    schedule = parser._get_multi_source_schedule(
                        "cherkaska-oblast", 4, 2
                    )
                return schedule, result_holder[0]
            finally:
                manager.close()

    def _inspect(self, schedule):
        return _inspect_schedule(
            schedule,
            region_slug="cherkaska-oblast",
            profile=(4, 2),
            expected_date=NOW.astimezone(KYIV_TZ).date(),
            now=NOW,
        )

    def test_retry_uses_the_successful_http_attempt_id(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = make_manager(directory)
            attempted_ids = (uuid4(), uuid4())
            events: list[str] = []
            id_iter = iter(attempted_ids)
            responses = iter(
                (
                    Mock(status_code=503, headers={}),
                    Mock(
                        status_code=200,
                        headers={"Content-Type": "text/html"},
                        text="schedule",
                    ),
                )
            )

            def next_id():
                events.append("id")
                return next(id_iter)

            def request(*_args, **_kwargs):
                events.append("http")
                return next(responses)

            target = manager._target("cherkaska-oblast", 4, 2, "mapasvitla")
            with (
                patch("parsing.manager.uuid4", side_effect=next_id),
                patch("parsing.manager.time.sleep"),
                patch.object(manager, "_get_session", return_value=Mock(get=Mock(side_effect=request))),
                patch.object(
                    manager.adapters["mapasvitla"],
                    "parse",
                    return_value=observation("mapasvitla"),
                ),
            ):
                result = manager._fetch("mapasvitla", target, NOW)

            self.assertEqual(events, ["id", "http", "id", "http"])
            self.assertEqual(result.poll_id, attempted_ids[1])
            self.assertFalse(result.is_cached)
            self.assertIsNotNone(result.poll_completed_at)
            manager.close()

    def test_last_observation_reuse_is_cached_without_mutating_stored_object(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = make_manager(directory)
            fresh = observation("mapasvitla")
            with patch.object(manager, "_fetch", return_value=fresh):
                first, _, first_cached = manager.fetch_schedule(
                    "cherkaska-oblast", 4, 2, now=NOW
                )
                second, _, second_cached = manager.fetch_schedule(
                    "cherkaska-oblast", 4, 2, now=NOW + timedelta(seconds=1)
                )

            key = ("mapasvitla", "cherkaska-oblast", 4, 2)
            self.assertIs(first, fresh)
            self.assertFalse(first_cached)
            self.assertTrue(second_cached)
            self.assertEqual(second.poll_id, fresh.poll_id)
            self.assertTrue(second.is_cached)
            self.assertFalse(manager._last_observations[key].is_cached)
            manager.close()

    def test_failed_fetch_fallback_marks_reused_observation_cached(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = make_manager(directory)
            fresh = observation("mapasvitla")
            target = manager._target("cherkaska-oblast", 4, 2, "mapasvitla")
            failed = manager._failed(
                "mapasvitla", target, NOW + timedelta(seconds=1), "offline",
                FetchStatus.UNAVAILABLE,
            )
            with patch.object(manager, "_fetch", side_effect=(fresh, failed)):
                manager.fetch_schedule("cherkaska-oblast", 4, 2, now=NOW)
                manager._health_for(
                    "mapasvitla", "cherkaska-oblast", 4, 2
                ).next_check_at = None
                selected, _, cached = manager.fetch_schedule(
                    "cherkaska-oblast", 4, 2, now=NOW + timedelta(seconds=1)
                )

            self.assertTrue(cached)
            self.assertEqual(selected.poll_id, fresh.poll_id)
            self.assertTrue(selected.is_cached)
            self.assertFalse(manager._last_observations[
                ("mapasvitla", "cherkaska-oblast", 4, 2)
            ].is_cached)
            manager.close()

    def test_schedule_cache_fallback_preserves_id_and_marks_cached(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = make_manager(directory)
            fresh = observation("mapasvitla")
            target = manager._target("cherkaska-oblast", 4, 2, "mapasvitla")
            failed = manager._failed(
                "mapasvitla", target, NOW + timedelta(seconds=1), "offline",
                FetchStatus.UNAVAILABLE,
            )
            with patch.object(manager, "_fetch", side_effect=(fresh, failed)):
                manager.fetch_schedule("cherkaska-oblast", 4, 2, now=NOW)
                manager._last_observations.clear()
                manager._health_for(
                    "mapasvitla", "cherkaska-oblast", 4, 2
                ).next_check_at = None
                selected, _, cached = manager.fetch_schedule(
                    "cherkaska-oblast", 4, 2, now=NOW + timedelta(seconds=1)
                )

            self.assertTrue(cached)
            self.assertEqual(selected.poll_id, fresh.poll_id)
            self.assertTrue(selected.is_cached)
            manager.close()

    def test_cached_consensus_contributor_is_not_hidden_by_fresh_selected_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manager = make_manager(directory, enabled=("mapasvitla", "bezsvitla"))
            call_counts = {source: 0 for source in SOURCES}

            def fetch(source, _target, now):
                call_counts[source] += 1
                return observation(
                    source,
                    now=now,
                    poll_id=uuid4(),
                    is_cached=False,
                )

            with patch.object(manager, "_fetch", side_effect=fetch):
                manager.fetch_schedule("cherkaska-oblast", 4, 2, now=NOW)
                manager._health_for(
                    "mapasvitla", "cherkaska-oblast", 4, 2
                ).next_check_at = NOW + timedelta(seconds=60)
                manager._health_for(
                    "bezsvitla", "cherkaska-oblast", 4, 2
                ).next_check_at = None
                selected, consensus, cached = manager.fetch_schedule(
                    "cherkaska-oblast", 4, 2, now=NOW + timedelta(seconds=1)
                )

            self.assertEqual(selected.source_id, "bezsvitla")
            self.assertFalse(selected.is_cached)
            self.assertTrue(cached)
            self.assertEqual(
                {item.source_id: item.is_cached for item in consensus.contributors},
                {"mapasvitla": True, "bezsvitla": False},
            )
            self.assertEqual(call_counts, {"mapasvitla": 1, "bezsvitla": 2})
            manager.close()

    def test_alerts_parser_carries_provenance_for_all_consensus_contributors(self) -> None:
        fresh = observation("bezsvitla")
        cached = observation("mapasvitla", is_cached=True)
        parser = object.__new__(AlertsParser)
        parser._multi_source_manager = Mock()
        parser._multi_source_manager.fetch_schedule.return_value = (
            fresh,
            ConsensusResult(
                selected=fresh,
                confirmed_sources=("bezsvitla", "mapasvitla"),
                contributors=(fresh, cached),
            ),
            True,
        )

        schedule = parser._get_multi_source_schedule("cherkaska-oblast", 4, 2)

        self.assertTrue(schedule.stale)
        self.assertEqual(
            {item.source_id: item.is_cached for item in schedule.poll_provenance},
            {"bezsvitla": False, "mapasvitla": True},
        )

    def test_two_independent_sources_confirm_through_autopost_inspection(self) -> None:
        schedule, (_, consensus, _) = self._run_schedule_pipeline(
            {
                source: observation(source)
                for source in SOURCES
            },
            independence_groups=self.INDEPENDENCE_GROUPS,
        )

        self.assertTrue(schedule.consensus_verified)
        self.assertEqual(schedule.consensus_count, 2)
        self.assertEqual(
            consensus.confirmed_sources,
            ("bezsvitla", "mapasvitla"),
        )
        self.assertTrue(self._inspect(schedule).valid)

    def test_production_parser_factory_keeps_shared_upstream_unverified(self) -> None:
        now = datetime.now(timezone.utc)
        parser = AlertsParser(timeout_seconds=2)
        manager = parser._multi_source_manager
        enabled_sources = {"mapasvitla", "bezsvitla"}
        manager.config = replace(
            manager.config,
            parsers={
                source_id: {
                    **settings,
                    "enabled": source_id in enabled_sources,
                }
                for source_id, settings in manager.config.parsers.items()
            },
        )
        observations = {
            source_id: observation(source_id, now=now)
            for source_id in enabled_sources
        }
        try:
            with (
                patch.object(manager, "reload_config"),
                patch.object(
                    manager,
                    "_fetch",
                    side_effect=lambda source_id, _target, _now: observations[source_id],
                ),
            ):
                schedule = parser._get_multi_source_schedule(
                    "cherkaska-oblast",
                    4,
                    2,
                )
        finally:
            parser.close()

        self.assertEqual(
            SOURCE_INDEPENDENCE_GROUPS_BY_REGION["cherkaska-oblast"],
            {
                "mapasvitla": "cherkasyoblenergo",
                "bezsvitla": "cherkasyoblenergo",
            },
        )
        self.assertIsNotNone(schedule)
        assert schedule is not None
        report = _inspect_schedule(
            schedule,
            region_slug="cherkaska-oblast",
            profile=(4, 2),
            expected_date=now.astimezone(KYIV_TZ).date(),
            now=now,
        )
        self.assertFalse(schedule.consensus_verified)
        self.assertEqual(schedule.consensus_count, 0)
        self.assertIn("consensus_unverified", report.blockers)
        self.assertIn("consensus_missing", report.blockers)

    def test_production_parser_does_not_verify_sources_without_upstream_config(self) -> None:
        now = datetime.now(timezone.utc)
        parser = AlertsParser(timeout_seconds=2)
        manager = parser._multi_source_manager
        enabled_sources = {"mapasvitla", "bezsvitla", "alerts_energy"}
        observations = {
            source_id: observation(source_id, now=now)
            for source_id in enabled_sources
        }
        original_target = manager._target

        def target_for_configured_sources(region_slug, queue, subqueue, source_id):
            if source_id in {"egrafik", "alerts_org"}:
                raise ValueError("No verified target in this test")
            return original_target(region_slug, queue, subqueue, source_id)

        try:
            with (
                patch.object(manager, "_target", side_effect=target_for_configured_sources),
                patch.object(manager, "_has_verified_route", return_value=True),
                patch.object(
                    manager,
                    "_fetch",
                    side_effect=lambda source_id, _target, _now: observations[source_id],
                ),
            ):
                schedule = parser._get_multi_source_schedule(
                    "cherkaska-oblast",
                    4,
                    2,
                )
        finally:
            parser.close()

        self.assertIsNotNone(schedule)
        assert schedule is not None
        self.assertFalse(schedule.consensus_verified)
        self.assertEqual(schedule.consensus_count, 0)

    def test_one_source_never_becomes_verified_consensus(self) -> None:
        schedule, (_, consensus, _) = self._run_schedule_pipeline(
            {"mapasvitla": observation("mapasvitla")},
            enabled=("mapasvitla",),
            independence_groups=self.INDEPENDENCE_GROUPS,
        )

        report = self._inspect(schedule)
        self.assertEqual(consensus.confirmed_sources, ())
        self.assertFalse(schedule.consensus_verified)
        self.assertIn("consensus_unverified", report.blockers)
        self.assertIn("consensus_missing", report.blockers)

    def test_conflicting_source_schedules_fail_autopost_inspection(self) -> None:
        alternate = (
            ScheduleInterval(0, 360, "on"),
            ScheduleInterval(360, 420, "off"),
            ScheduleInterval(420, 1440, "on"),
        )
        schedule, (_, consensus, _) = self._run_schedule_pipeline(
            {
                "mapasvitla": observation("mapasvitla"),
                "bezsvitla": replace(
                    observation("bezsvitla"),
                    intervals=alternate,
                    content_hash=None,
                ),
            },
            independence_groups=self.INDEPENDENCE_GROUPS,
        )

        self.assertTrue(consensus.has_conflict)
        self.assertEqual(consensus.confirmed_sources, ())
        self.assertEqual(
            {item.source_id for item in schedule.poll_provenance},
            {"mapasvitla", "bezsvitla"},
        )
        self.assertIn("schedule_conflict", self._inspect(schedule).blockers)

    def test_cached_observation_cannot_supply_an_independent_confirmation(self) -> None:
        schedule, (_, consensus, _) = self._run_schedule_pipeline(
            {
                "mapasvitla": observation("mapasvitla", is_cached=True),
                "bezsvitla": observation("bezsvitla"),
            },
            independence_groups=self.INDEPENDENCE_GROUPS,
        )

        self.assertTrue(schedule.stale)
        self.assertEqual(consensus.confirmed_sources, ())
        self.assertFalse(schedule.consensus_verified)
        self.assertIn("consensus_unverified", self._inspect(schedule).blockers)

    def test_failed_source_does_not_increase_consensus_count(self) -> None:
        failed = SourceScheduleObservation(
            source_id="bezsvitla",
            region_slug="cherkaska-oblast",
            operator_id=None,
            queue=4,
            subqueue=2,
            schedule_date=None,
            observed_at=NOW,
            source_updated_at=None,
            fetch_status=FetchStatus.UNAVAILABLE,
            error_code="offline",
        )
        schedule, (_, consensus, _) = self._run_schedule_pipeline(
            {
                "mapasvitla": observation("mapasvitla"),
                "bezsvitla": failed,
            },
            independence_groups=self.INDEPENDENCE_GROUPS,
        )

        self.assertEqual(consensus.confirmed_sources, ())
        self.assertFalse(schedule.consensus_verified)
        self.assertIn("consensus_unverified", self._inspect(schedule).blockers)

    def test_stale_observations_are_rejected_before_autopost_mapping(self) -> None:
        stale = {
            source: observation(source, now=NOW - timedelta(minutes=46))
            for source in SOURCES
        }
        schedule, (selected, consensus, _) = self._run_schedule_pipeline(
            stale,
            independence_groups=self.INDEPENDENCE_GROUPS,
        )
        self.assertIsNone(schedule)
        self.assertIsNone(selected)
        self.assertEqual(consensus.reason, "no_valid_source_results")
        self.assertEqual(consensus.confirmed_sources, ())

        fresh_schedule, _ = self._run_schedule_pipeline(
            {source: observation(source) for source in SOURCES},
            independence_groups=self.INDEPENDENCE_GROUPS,
        )
        stale_report = self._inspect(
            replace(
                fresh_schedule,
                fetched_at=NOW - timedelta(minutes=16),
            )
        )
        self.assertIn("schedule_stale", stale_report.blockers)

    def test_incomplete_schedule_is_rejected_before_autopost_mapping(self) -> None:
        incomplete = replace(
            observation("bezsvitla"),
            intervals=(ScheduleInterval(0, 600, "on"),),
            content_hash=None,
        )
        schedule, (selected, consensus, _) = self._run_schedule_pipeline(
            {
                "mapasvitla": observation("mapasvitla"),
                "bezsvitla": incomplete,
            },
            independence_groups=self.INDEPENDENCE_GROUPS,
        )

        self.assertIsNotNone(schedule)
        self.assertEqual(selected.source_id, "mapasvitla")
        self.assertEqual(consensus.confirmed_sources, ())
        self.assertIn("consensus_unverified", self._inspect(schedule).blockers)

    def test_legacy_fallback_remains_unverified_in_autopost(self) -> None:
        parser = AlertsParser()
        parser._multi_source_manager.close()
        manager = Mock()
        manager.config.enabled = True
        manager.config.parsers = {
            "mapasvitla": {"enabled": True},
            "alerts_org": {"enabled": True},
        }
        manager.config.default_source = "mapasvitla"
        manager.config.fallback_enabled = True
        manager.fetch_schedule.return_value = (
            None,
            ConsensusResult(reason="no_valid_source_results"),
            False,
        )
        manager.was_source_considered.return_value = False
        manager._has_verified_route.return_value = True
        parser._multi_source_manager = manager
        full_day = [
            ClockScheduleInterval(time(0), time(6), "on"),
            ClockScheduleInterval(time(6), time(8), "off"),
            ClockScheduleInterval(time(8), time(0), "on", ends_at_midnight=True),
        ]
        today = NOW.astimezone(KYIV_TZ).date()
        try:
            with (
                patch(
                    "parsing.coverage.SOURCE_REGION_TARGETS",
                    {"cherkaska-oblast": {"alerts_org": {}}},
                ),
                patch(
                    "parsing.alerts_parser._extract_group_intervals",
                    return_value=full_day,
                ),
                patch.object(parser, "_fetch_url", return_value="Schedule"),
                patch.object(parser, "_extract_region_name", return_value="Черкаська область"),
                patch("parsing.alerts_parser._extract_schedule_date", return_value=today),
                patch("parsing.alerts_parser._extract_source_updated_at", return_value=None),
                patch(
                    "parsing.alerts_parser.now_kyiv",
                    return_value=NOW.astimezone(KYIV_TZ),
                ),
            ):
                schedule = parser.get_schedule("cherkaska-oblast", 4, 2)
        finally:
            parser.close()

        report = self._inspect(schedule)
        self.assertFalse(schedule.consensus_verified)
        self.assertEqual(schedule.consensus_count, 0)
        self.assertIn("consensus_unverified", report.blockers)
        self.assertIn("consensus_missing", report.blockers)


if __name__ == "__main__":
    unittest.main()
