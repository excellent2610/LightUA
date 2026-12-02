from __future__ import annotations

import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import date, datetime, time, timedelta
from io import StringIO
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from bot.message_signature import SIGNATURE_HANDLE, SIGNATURE_MARKER
from db.database import Database
from db.models import (
    AUTOPOST_REGION_PROFILES,
    AutopostPreviewState,
)
from parsing.alerts_parser import DaySchedule, ScheduleInterval
from parsing.alerts_parser import AlertsParser
from parsing.models import PollProvenance
from services.autopost import (
    _canonical_fingerprint,
    _canonical_collection_id,
    format_region_outage_summary,
    prepare_signed_parts,
)
from services.autopost_preview import (
    AutopostPreviewService,
    _create_isolated_parser,
    _run_cli,
)
from utils.time_utils import KYIV_TZ

REGION = "cherkaska-oblast"
TODAY = date(2026, 6, 2)
NOW = datetime(2026, 6, 2, 8, 0, tzinfo=KYIV_TZ)


def make_schedule(
    *,
    schedule_date: date = TODAY,
    fetched_at: datetime = NOW,
    has_conflict: bool = False,
    complete: bool = True,
    provenance: tuple[PollProvenance, ...] | None = None,
) -> DaySchedule:
    if provenance is None:
        provenance = (
            PollProvenance(
                source_id="source-a",
                poll_id=uuid4(),
                is_cached=False,
                completed_at=NOW,
            ),
            PollProvenance(
                source_id="source-b",
                poll_id=uuid4(),
                is_cached=False,
                completed_at=NOW + timedelta(seconds=1),
            ),
        )
    intervals = (
        [
            ScheduleInterval(time(0), time(12), "on"),
            ScheduleInterval(time(12), time(0), "off", ends_at_midnight=True),
        ]
        if complete
        else [ScheduleInterval(time(1), time(12), "on")]
    )
    return DaySchedule(
        region_slug=REGION,
        region_name="Черкаська область",
        queue=1,
        subqueue=1,
        intervals=intervals,
        default_state="on",
        source_url="https://example.test/schedule",
        schedule_date=schedule_date,
        fetched_at=fetched_at,
        source_name="source-a",
        consensus_count=len(provenance) if provenance else 2,
        consensus_verified=True,
        has_conflict=has_conflict,
        poll_provenance=provenance,
    )


class FakeParser:
    def __init__(self, schedule: DaySchedule | None = None) -> None:
        self.schedule = schedule or make_schedule()
        self.calls = 0
        self.closed = False

    def supported_profiles(self, region_slug: str) -> tuple[tuple[int, int], ...]:
        return ((1, 1),)

    def get_schedule(self, region_slug: str, queue: int, subqueue: int) -> DaySchedule:
        self.calls += 1
        return self.schedule

    def close(self) -> None:
        self.closed = True


class FakeStateReader:
    def __init__(
        self,
        *,
        daily_run_exists: bool = False,
        daily_run_status: str | None = None,
        fingerprint_publication_exists: bool = False,
        fingerprint_publication_statuses: tuple[str, ...] = (),
        observation_exists: bool = False,
        candidate_matches: bool = False,
        candidate_observations: int = 0,
        enabled: bool = True,
        post_time: str = "07:00",
        last_published_fingerprint: str | None = "previous",
    ) -> None:
        self.daily_run_exists = daily_run_exists
        self.daily_run_status = daily_run_status or (
            "queued" if daily_run_exists else None
        )
        self.fingerprint_publication_exists = fingerprint_publication_exists
        self.fingerprint_publication_statuses = fingerprint_publication_statuses or (
            ("sent",) if fingerprint_publication_exists else ()
        )
        self.observation_exists = observation_exists
        self.candidate_matches = candidate_matches
        self.candidate_observations = candidate_observations
        self.enabled = enabled
        self.post_time = post_time
        self.last_published_fingerprint = last_published_fingerprint
        self.calls = 0

    async def read_autopost_preview_state(
        self,
        *,
        config_id: int,
        schedule_date: date,
        fingerprint: str,
        observation_id: str | None,
    ) -> AutopostPreviewState:
        self.calls += 1
        return AutopostPreviewState(
            config_id=config_id,
            region_slug=REGION,
            post_time=self.post_time,
            enabled=self.enabled,
            last_published_fingerprint=self.last_published_fingerprint,
            last_published_schedule_date=TODAY - timedelta(days=1),
            daily_run_exists=self.daily_run_exists,
            daily_run_status=self.daily_run_status,
            fingerprint_publication_exists=self.fingerprint_publication_exists,
            fingerprint_publication_statuses=self.fingerprint_publication_statuses,
            observation_exists=self.observation_exists,
            candidate_fingerprint=fingerprint if self.candidate_matches else None,
            candidate_observations=self.candidate_observations,
        )


def make_service(
    parser: FakeParser,
    *,
    state_reader: FakeStateReader | None = None,
) -> AutopostPreviewService:
    return AutopostPreviewService(
        parser_factory=lambda: parser,
        database_reader_factory=lambda: state_reader,  # type: ignore[return-value]
    )


class AutopostPreviewTests(unittest.IsolatedAsyncioTestCase):
    def patch_coverage(self):
        context = patch.dict(
            AUTOPOST_REGION_PROFILES,
            {REGION: frozenset({(1, 1)})},
            clear=True,
        )
        context.start()
        self.addCleanup(context.stop)

    async def test_empty_allowlist_blocks_before_parser_or_database(self):
        with patch.dict(AUTOPOST_REGION_PROFILES, {}, clear=True):
            parser_factory = AsyncMock(side_effect=AssertionError("parser called"))
            database_factory = AsyncMock(
                side_effect=AssertionError("database called")
            )
            result = await AutopostPreviewService(
                parser_factory=parser_factory,
                database_reader_factory=database_factory,
            ).preview_config(REGION, config_id=1, now=NOW)

        self.assertFalse(result.allowed)
        self.assertFalse(result.coverage_ok)
        self.assertEqual(result.blockers[0].code, "no_approved_profiles")
        self.assertIsNone(result.fingerprint)
        self.assertEqual(result.parts, ())
        self.assertIsNone(result.daily_eligible)
        parser_factory.assert_not_called()
        database_factory.assert_not_called()

    async def test_incomplete_stale_wrong_date_and_conflicting_schedules_block(self):
        self.patch_coverage()
        cases = (
            (make_schedule(complete=False), False, True),
            (
                make_schedule(fetched_at=NOW - timedelta(minutes=16)),
                True,
                False,
            ),
            (
                make_schedule(schedule_date=TODAY - timedelta(days=1)),
                False,
                True,
            ),
            (make_schedule(has_conflict=True), False, True),
        )
        for schedule, expected_completeness, expected_freshness in cases:
            with self.subTest(schedule=schedule):
                result = await make_service(FakeParser(schedule)).preview_config(
                    REGION,
                    now=NOW,
                )
                self.assertFalse(result.allowed)
                self.assertIsNone(result.fingerprint)
                self.assertEqual(result.completeness_ok, expected_completeness)
                self.assertEqual(result.freshness_ok, expected_freshness)

    async def test_missing_and_cached_provenance_block_change_but_keep_daily_preview(self):
        self.patch_coverage()
        reader = FakeStateReader()
        missing = make_schedule(provenance=())
        missing_result = await make_service(
            FakeParser(missing),
            state_reader=reader,
        ).preview_config(REGION, config_id=7, now=NOW)
        cached_provenance = (
            PollProvenance("source-a", uuid4(), True, NOW),
            PollProvenance("source-b", uuid4(), False, NOW),
        )
        cached_result = await make_service(
            FakeParser(make_schedule(provenance=cached_provenance)),
            state_reader=FakeStateReader(),
        ).preview_config(REGION, config_id=7, now=NOW)

        self.assertTrue(missing_result.allowed)
        self.assertFalse(missing_result.provenance_ok)
        self.assertFalse(missing_result.change_eligible)
        self.assertTrue(missing_result.daily_eligible)
        self.assertIn("provenance_missing", {item.code for item in missing_result.blockers})
        self.assertFalse(cached_result.provenance_ok)
        self.assertFalse(cached_result.change_eligible)
        self.assertIn("provenance_cached", {item.code for item in cached_result.blockers})

    async def test_preview_uses_the_production_collection_validator(self):
        self.patch_coverage()
        parser = FakeParser()
        result = await make_service(parser).preview_config(REGION, now=NOW)
        expected = _canonical_collection_id(
            REGION,
            TODAY,
            result.fingerprint or "",
            ((1, 1),),
            [(1, 1, parser.schedule)],
            now=NOW,
        )

        self.assertTrue(result.provenance_ok)
        self.assertEqual(result.collection_id, expected)

    async def test_valid_snapshot_uses_production_formatter_and_signature(self):
        self.patch_coverage()
        parser = FakeParser()
        result = await make_service(parser).preview_config(REGION, now=NOW)
        expected_fingerprint, _ = _canonical_fingerprint(
            REGION,
            TODAY,
            [(1, 1, parser.schedule)],
        )
        summary = format_region_outage_summary(
            parser.schedule.region_name,
            [(1, 1, parser.schedule)],
        )
        expected_parts = prepare_signed_parts(summary)

        self.assertTrue(result.allowed)
        self.assertTrue(result.coverage_ok)
        self.assertEqual(result.fingerprint, expected_fingerprint)
        self.assertEqual(result.parts, tuple(text for text, _ in expected_parts))
        self.assertEqual(result.part_count, len(expected_parts))
        self.assertTrue(
            all(
                f"{SIGNATURE_MARKER} {SIGNATURE_HANDLE}" in part
                for part in result.parts
            )
        )
        self.assertTrue(all(result.part_limits_ok))
        self.assertEqual(result.part_lengths, tuple(
            len(text.encode("utf-16-le")) // 2 for text, _ in expected_parts
        ))

    async def test_preview_uses_production_splitter_for_multipart_summary(self):
        self.patch_coverage()
        parser = FakeParser()
        summary = "\n\n".join(
            f"Профіль {index}: графік перевірки з довгим текстом"
            for index in range(250)
        )
        with patch(
            "services.autopost.format_region_outage_summary",
            return_value=summary,
        ):
            result = await make_service(parser).preview_config(REGION, now=NOW)

        expected_parts = prepare_signed_parts(summary)
        self.assertGreater(result.part_count, 1)
        self.assertEqual(result.parts, tuple(text for text, _ in expected_parts))

    async def test_utf16_emoji_length_and_over_limit_are_reported(self):
        self.patch_coverage()
        parser = FakeParser()
        with patch(
            "services.autopost.prepare_signed_parts",
            return_value=[("😀", "[]")],
        ):
            result = await make_service(parser).preview_config(REGION, now=NOW)
        self.assertEqual(result.part_lengths, (2,))
        self.assertEqual(result.part_limits_ok, (True,))

        with patch(
            "services.autopost.prepare_signed_parts",
            return_value=[("x" * 4097, "[]")],
        ):
            oversized = await make_service(parser).preview_config(REGION, now=NOW)
        self.assertFalse(oversized.allowed)
        self.assertEqual(oversized.part_lengths, (4097,))
        self.assertEqual(oversized.part_limits_ok, (False,))
        self.assertIn("part_over_limit", {item.code for item in oversized.blockers})

    async def test_daily_and_change_eligibility_are_read_only_estimates(self):
        self.patch_coverage()
        reader = FakeStateReader(candidate_matches=True, candidate_observations=1)
        initial = (
            reader.daily_run_exists,
            reader.observation_exists,
            reader.candidate_observations,
            reader.calls,
        )
        result = await make_service(FakeParser(), state_reader=reader).preview_config(
            REGION,
            config_id=7,
            now=NOW,
        )

        self.assertTrue(result.daily_eligible)
        self.assertTrue(result.change_eligible)
        self.assertEqual(result.confirmations_after_observation, 2)
        self.assertTrue(result.eligibility_available)
        self.assertEqual(
            initial,
            (
                reader.daily_run_exists,
                reader.observation_exists,
                reader.candidate_observations,
                reader.calls - 1,
            ),
        )

    async def test_existing_daily_and_fingerprint_publication_are_reported(self):
        self.patch_coverage()
        reader = FakeStateReader(
            daily_run_exists=True,
            fingerprint_publication_exists=True,
        )
        result = await make_service(FakeParser(), state_reader=reader).preview_config(
            REGION,
            config_id=7,
            now=NOW,
        )
        self.assertFalse(result.daily_eligible)
        self.assertTrue(result.daily_run_exists)
        self.assertTrue(result.fingerprint_publication_exists)
        self.assertEqual(result.daily_run_status, "queued")
        self.assertEqual(result.fingerprint_publication_statuses, ("sent",))

    async def test_repeated_observation_does_not_increase_candidate_count(self):
        self.patch_coverage()
        reader = FakeStateReader(
            observation_exists=True,
            candidate_matches=True,
            candidate_observations=1,
        )
        result = await make_service(FakeParser(), state_reader=reader).preview_config(
            REGION,
            config_id=7,
            now=NOW,
        )
        self.assertEqual(result.confirmations_after_observation, 1)
        self.assertFalse(result.change_eligible)
        self.assertTrue(result.observation_already_seen)

    async def test_unavailable_read_only_database_never_claims_eligibility(self):
        self.patch_coverage()

        class UnavailableReader:
            async def read_autopost_preview_state(self, **kwargs):
                raise RuntimeError("unavailable")

        result = await AutopostPreviewService(
            parser_factory=lambda: FakeParser(),
            database_reader_factory=UnavailableReader,
        ).preview_config(REGION, config_id=7, now=NOW)
        self.assertFalse(result.eligibility_available)
        self.assertIsNone(result.daily_eligible)
        self.assertIsNone(result.change_eligible)
        self.assertIn("eligibility_unavailable", {item.code for item in result.blockers})

    async def test_preview_uses_a_separate_parser_and_calls_no_production_actions(self):
        self.patch_coverage()
        production_parser = FakeParser()
        preview_parser = FakeParser()
        database_reader = FakeStateReader()
        from services.autopost import AutopostService
        from bot.autopost_scheduler import AutopostScheduler

        forbidden_db_methods = (
            "init",
            "create_daily_autopost_publication",
            "create_change_autopost_publication",
            "observe_autopost_candidate",
            "reset_autopost_candidate",
            "claim_next_autopost_message",
            "finish_autopost_message",
            "recover_expired_autopost_messages",
        )
        from aiogram import Bot

        with ExitStack() as stack:
            db_spies = [
                stack.enter_context(
                    patch.object(Database, name, new_callable=AsyncMock)
                )
                for name in forbidden_db_methods
            ]
            telegram_spies = [
                stack.enter_context(
                    patch.object(Bot, name, new_callable=AsyncMock)
                )
                for name in ("send_message", "edit_message_text", "delete_message")
            ]
            scheduler_start = stack.enter_context(
                patch.object(AutopostScheduler, "start", new_callable=AsyncMock)
            )
            service_spies = [
                stack.enter_context(
                    patch.object(AutopostService, name, new_callable=AsyncMock)
                )
                for name in ("run_config", "run_once", "process_publication")
            ]
            for spy in (*db_spies, *telegram_spies, scheduler_start, *service_spies):
                spy.side_effect = AssertionError("isolated Preview used a forbidden path")

            result = await AutopostPreviewService(
                parser_factory=lambda: preview_parser,
                database_reader_factory=lambda: database_reader,
            ).preview_config(REGION, config_id=7, now=NOW)

            for spy in (*db_spies, *telegram_spies, scheduler_start, *service_spies):
                spy.assert_not_awaited()

        self.assertTrue(result.allowed)
        self.assertEqual(production_parser.calls, 0)
        self.assertEqual(production_parser.closed, False)
        self.assertEqual(preview_parser.calls, 1)
        self.assertTrue(preview_parser.closed)
        self.assertEqual(database_reader.calls, 1)

    def test_isolated_parser_factory_creates_independent_manager_state(self):
        production_parser = AlertsParser(timeout_seconds=15)
        preview_parser = _create_isolated_parser()
        try:
            production_manager = production_parser._multi_source_manager
            preview_manager = preview_parser._multi_source_manager
            self.assertIsNot(production_parser, preview_parser)
            self.assertIsNot(production_manager, preview_manager)
            self.assertIsNot(production_manager.cache, preview_manager.cache)
            self.assertIsNot(
                production_manager._last_observations,
                preview_manager._last_observations,
            )
            self.assertIsNot(production_manager.health, preview_manager.health)
            self.assertEqual(production_manager._last_observations, {})
            self.assertEqual(preview_manager._last_observations, {})
        finally:
            production_parser.close()
            preview_parser.close()

    async def test_cli_prints_human_readable_blocked_report_for_empty_coverage(self):
        output = StringIO()
        with patch.dict(AUTOPOST_REGION_PROFILES, {}, clear=True):
            with redirect_stdout(output):
                status = await _run_cli(REGION, config_id=7)

        self.assertEqual(status, 1)
        self.assertIn("BLOCKED: no approved expected profiles", output.getvalue())
        self.assertIn("Coverage: BLOCKED", output.getvalue())
        self.assertIn("Completeness: N/A", output.getvalue())

    async def test_empty_allowlist_cli_does_not_initialize_database_or_scheduler(self):
        with patch.dict(AUTOPOST_REGION_PROFILES, {}, clear=True):
            with patch.object(Database, "init", new_callable=AsyncMock) as init:
                status = await _run_cli(REGION, config_id=7)
        self.assertEqual(status, 1)
        init.assert_not_awaited()

    async def test_preview_result_is_immutable(self):
        from dataclasses import FrozenInstanceError

        result = await AutopostPreviewService().preview_config(REGION, now=NOW)
        with self.assertRaises(FrozenInstanceError):
            result.allowed = True


class ReadOnlyAutopostPreviewDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_database_reader_uses_readonly_transaction_and_select_only(self):
        class ReadOnlyTransaction:
            def __init__(self, calls, kwargs):
                self.calls = calls
                self.kwargs = kwargs

            async def __aenter__(self):
                self.calls.append(("transaction", self.kwargs))

            async def __aexit__(self, exc_type, exc, traceback):
                self.calls.append(("transaction_exit", None))

        class FakeConnection:
            def __init__(self):
                self.calls = []
                self.closed = False

            def transaction(self, **kwargs):
                return ReadOnlyTransaction(self.calls, kwargs)

            async def fetchrow(self, query, *params):
                self.calls.append(("fetchrow", query, params))
                return {
                    "id": 5,
                    "region_slug": REGION,
                    "post_time": time(7, 0),
                    "enabled": True,
                    "last_published_fingerprint": "old",
                    "last_published_schedule_date": TODAY - timedelta(days=1),
                    "daily_run_exists": False,
                    "daily_run_status": None,
                    "fingerprint_publication_exists": True,
                    "fingerprint_publication_statuses": ["sent"],
                    "observation_exists": False,
                    "candidate_fingerprint": "new",
                    "candidate_observations": 1,
                }

            async def close(self):
                self.closed = True

        connection = FakeConnection()
        with (
            patch.dict("os.environ", {"DATABASE_URL": "postgresql://test"}),
            patch("db.database.asyncpg.connect", new=AsyncMock(return_value=connection)),
        ):
            database = Database("unused")
            state = await database.read_autopost_preview_state(
                config_id=5,
                schedule_date=TODAY,
                fingerprint="new",
                observation_id="collection-id",
            )

        self.assertIsNotNone(state)
        self.assertTrue(state.fingerprint_publication_exists)
        self.assertEqual(state.fingerprint_publication_statuses, ("sent",))
        self.assertEqual(connection.calls[0], ("transaction", {"readonly": True}))
        fetch_call = next(call for call in connection.calls if call[0] == "fetchrow")
        self.assertTrue(fetch_call[1].lstrip().startswith("SELECT"))
        self.assertEqual(
            [call[0] for call in connection.calls],
            ["transaction", "fetchrow", "transaction_exit"],
        )
        self.assertTrue(connection.closed)


if __name__ == "__main__":
    unittest.main()
