from __future__ import annotations

import unittest
from datetime import date, datetime, time, timedelta
from unittest.mock import AsyncMock, patch

from bot.message_signature import MAX_MESSAGE_LENGTH, SIGNATURE_HANDLE, SIGNATURE_MARKER
from db.database import Database
from db.models import AUTOPOST_REGION_PROFILES
from parsing.alerts_parser import DaySchedule, ScheduleInterval
from services.autopost import (
    AUTOPOST_SPLIT_LIMIT,
    AutopostError,
    CoverageUnavailableError,
    IncompleteScheduleError,
    _verify_schedule,
    _canonical_fingerprint,
    is_region_eligible,
    parse_post_time,
    prepare_signed_parts,
    utf16_length,
    validate_expected_profiles,
)
from utils.time_utils import KYIV_TZ

TODAY = date(2026, 6, 2)
NOW = datetime(2026, 6, 2, 7, 0, tzinfo=KYIV_TZ)


def make_schedule(
    *,
    intervals: list[ScheduleInterval] | None = None,
    confirmed_empty: bool = False,
    stale: bool = False,
    has_conflict: bool = False,
    consensus_verified: bool = True,
) -> DaySchedule:
    return DaySchedule(
        region_slug="cherkaska-oblast",
        region_name="Черкаська область",
        queue=1,
        subqueue=1,
        intervals=intervals if intervals is not None else [
            ScheduleInterval(time(0), time(12), "on"),
            ScheduleInterval(time(12), time(0), "on", ends_at_midnight=True),
        ],
        schedule_date=TODAY,
        fetched_at=NOW,
        source_url="https://example.test/schedule",
        confirmed_empty=confirmed_empty,
        stale=stale,
        consensus_verified=consensus_verified,
        consensus_count=2,
        has_conflict=has_conflict,
    )


class AutopostCompletenessTests(unittest.TestCase):
    def test_profile_sets_must_match_exactly(self):
        self.assertEqual(
            validate_expected_profiles({(1, 1), (1, 2)}, ((1, 2), (1, 1))),
            ((1, 1), (1, 2)),
        )
        with self.assertRaises(CoverageUnavailableError):
            validate_expected_profiles({(1, 1), (1, 2)}, ((1, 1),))
        with self.assertRaises(CoverageUnavailableError):
            validate_expected_profiles(set(), ((1, 1),))

    def test_allowlist_is_empty_and_region_is_not_eligible_by_default(self):
        self.assertEqual(AUTOPOST_REGION_PROFILES, {})
        self.assertFalse(is_region_eligible("cherkaska-oblast"))

    def test_post_time_requires_strict_hh_mm(self):
        self.assertEqual(parse_post_time("07:30"), time(7, 30))
        for value in ("7:30", "24:00", "07:60", "07-30"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_post_time(value)

    def test_full_day_and_confirmed_empty_are_accepted(self):
        for schedule in (
            make_schedule(),
            make_schedule(intervals=[], confirmed_empty=True),
        ):
            with self.subTest(schedule=schedule):
                _verify_schedule(
                    schedule,
                    region_slug="cherkaska-oblast",
                    profile=(1, 1),
                    expected_date=TODAY,
                    now=NOW,
                )

    def test_schedule_with_only_one_confirmed_consensus_source_is_rejected(self):
        schedule = make_schedule()
        schedule.consensus_count = 1

        with self.assertRaises(IncompleteScheduleError):
            _verify_schedule(
                schedule,
                region_slug="cherkaska-oblast",
                profile=(1, 1),
                expected_date=TODAY,
                now=NOW,
            )

    def test_fingerprint_normalizes_interval_order_and_adjacent_ranges(self):
        first = make_schedule()
        second = make_schedule(
            intervals=[
                ScheduleInterval(time(12), time(0), "on", ends_at_midnight=True),
                ScheduleInterval(time(0), time(12), "on"),
            ],
        )
        first_fingerprint, _ = _canonical_fingerprint(
            "cherkaska-oblast",
            TODAY,
            [(1, 1, first)],
        )
        second_fingerprint, _ = _canonical_fingerprint(
            "cherkaska-oblast",
            TODAY,
            [(1, 1, second)],
        )
        self.assertEqual(first_fingerprint, second_fingerprint)
        next_day_fingerprint, _ = _canonical_fingerprint(
            "cherkaska-oblast",
            date(2026, 6, 3),
            [(1, 1, first)],
        )
        self.assertEqual(first_fingerprint, next_day_fingerprint)

    def test_stale_conflicting_incomplete_and_unconfirmed_empty_are_rejected(self):
        cases = (
            make_schedule(has_conflict=True),
            make_schedule(
                intervals=[ScheduleInterval(time(1), time(12), "on")],
            ),
            make_schedule(
                intervals=[
                    ScheduleInterval(time(0), time(12), "invalid"),
                    ScheduleInterval(time(12), time(0), "on", ends_at_midnight=True),
                ],
            ),
            make_schedule(intervals=[], confirmed_empty=False),
            make_schedule(consensus_verified=False),
            make_schedule(intervals=[ScheduleInterval(time(0), time(12), "on")],
                          confirmed_empty=True),
        )
        for schedule in cases:
            with self.subTest(schedule=schedule):
                with self.assertRaises(IncompleteScheduleError):
                    _verify_schedule(
                        schedule,
                        region_slug="cherkaska-oblast",
                        profile=(1, 1),
                        expected_date=TODAY,
                        now=NOW,
                    )

    def test_stale_flag_does_not_invalidate_an_otherwise_fresh_daily_schedule(self):
        _verify_schedule(
            make_schedule(stale=True),
            region_slug="cherkaska-oblast",
            profile=(1, 1),
            expected_date=TODAY,
            now=NOW,
        )

    def test_old_observation_is_rejected_even_without_stale_flag(self):
        schedule = make_schedule()
        schedule.fetched_at = NOW - timedelta(minutes=16)
        with self.assertRaises(IncompleteScheduleError):
            _verify_schedule(
                schedule,
                region_slug="cherkaska-oblast",
                profile=(1, 1),
                expected_date=TODAY,
                now=NOW,
            )

    def test_signed_parts_obey_utf16_limit_and_preserve_single_signature(self):
        summary = "⚡ Графік\n\n📅 2 червня\n\n" + "\n".join(
            f"{queue}.1 🔴 08:00–09:00" for queue in range(1, 250)
        )
        parts = prepare_signed_parts(summary)
        self.assertGreater(len(parts), 1)
        for text, entities_json in parts:
            self.assertLessEqual(utf16_length(text), MAX_MESSAGE_LENGTH)
            self.assertEqual(text.count(f"{SIGNATURE_MARKER} {SIGNATURE_HANDLE}"), 1)
            self.assertIn('"text_link"', entities_json)
        self.assertEqual(MAX_MESSAGE_LENGTH - AUTOPOST_SPLIT_LIMIT, 39)

    def test_too_many_parts_are_rejected_before_publication(self):
        with patch(
            "services.autopost.split_region_outage_summary",
            return_value=["part"] * 101,
        ):
            with self.assertRaises(AutopostError):
                prepare_signed_parts("summary")


class AutopostCoverageWriteGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_unverified_region_can_be_saved_for_preview_setup(self):
        database = Database("unused")
        with patch.object(
            Database,
            "_fetchone",
            new=AsyncMock(return_value={"id": 17}),
        ) as fetchone:
            config_id = await database.create_autopost_config(
                chat_id=-1001,
                channel_username="@examplechannel",
                region_slug="cherkaska-oblast",
                post_time="07:30",
            )

        self.assertEqual(config_id, 17)
        query = fetchone.await_args.args[0]
        self.assertIn("INSERT INTO autopost_configs", query)


if __name__ == "__main__":
    unittest.main()
