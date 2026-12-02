from __future__ import annotations

import asyncio
import threading
import unittest
from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from db.models import AUTOPOST_REGION_PROFILES, AutopostConfig
from parsing.alerts_parser import DaySchedule, ScheduleInterval
from parsing.models import PollProvenance
from services.autopost import (
    AUTOPOST_INTERVAL_SECONDS,
    AutopostService,
    IncompleteScheduleError,
)
from utils.time_utils import KYIV_TZ

TODAY = date(2026, 6, 2)
NOW = datetime(2026, 6, 2, 7, 30, tzinfo=KYIV_TZ)


class FakeParser:
    def __init__(
        self,
        *,
        fetched_at_values: list[datetime] | None = None,
        stale: bool = False,
        complete: bool = True,
        reuse_schedule: bool = False,
        include_provenance: bool = True,
        provenance_cached: bool | None = False,
        profiles: tuple[tuple[int, int], ...] = ((1, 1),),
        poll_id_batches: list[tuple[UUID, ...]] | None = None,
    ) -> None:
        self.fetched_at_values = iter(
            fetched_at_values or [NOW + timedelta(seconds=1)]
        )
        self.stale = stale
        self.complete = complete
        self.reuse_schedule = reuse_schedule
        self.include_provenance = include_provenance
        self.provenance_cached = provenance_cached
        self.profiles = profiles
        self.poll_id_batches = iter(poll_id_batches or [])
        self.source_name = "test-source"
        self.source_url = "https://example.test/schedule"
        self._cached_schedule: DaySchedule | None = None
        self._lock = threading.Lock()

    def supported_profiles(self, region_slug: str):
        return self.profiles

    def get_schedule(self, region_slug: str, queue: int, subqueue: int):
        with self._lock:
            if self.reuse_schedule and self._cached_schedule is not None:
                return self._cached_schedule
            fetched_at = next(self.fetched_at_values)
            poll_ids = next(self.poll_id_batches, None)
        intervals = (
            [
                ScheduleInterval(time(0), time(12), "on"),
                ScheduleInterval(time(12), time(0), "on", ends_at_midnight=True),
            ]
            if self.complete
            else [ScheduleInterval(time(1), time(12), "on")]
        )
        provenance = None
        if self.include_provenance:
            source_ids = (self.source_name, f"{self.source_name}-peer")
            ids = poll_ids or tuple(
                uuid5(NAMESPACE_URL, f"{source_id}:{fetched_at.isoformat()}")
                for source_id in source_ids
            )
            provenance = tuple(
                PollProvenance(
                    source_id=source_id,
                    poll_id=poll_id,
                    is_cached=True if self.stale else self.provenance_cached,
                    completed_at=fetched_at + timedelta(milliseconds=1),
                )
                for source_id, poll_id in zip(source_ids, ids, strict=True)
            )
        schedule = DaySchedule(
            region_slug=region_slug,
            region_name="Черкаська область",
            queue=queue,
            subqueue=subqueue,
            intervals=intervals,
            schedule_date=TODAY,
            fetched_at=fetched_at,
            source_url=self.source_url,
            source_name=self.source_name,
            consensus_count=2,
            consensus_verified=True,
            stale=self.stale,
            poll_provenance=provenance,
        )
        if self.reuse_schedule:
            self._cached_schedule = schedule
        return schedule


class DedupDatabase:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.observations: dict[tuple[int, str], str] = {}
        self.candidates: dict[int, tuple[str, int, date]] = {}
        self.publications: dict[tuple[int, date, str], int] = {}
        self.daily_runs: dict[tuple[int, date], int] = {}
        self.next_id = 1
        self.daily_create_calls = 0
        self.change_create_calls = 0

    async def create_daily_autopost_publication(
        self, *, config_id, schedule_date, fingerprint, payload_json, parts
    ):
        async with self.lock:
            self.daily_create_calls += 1
            daily_key = (config_id, schedule_date)
            if daily_key in self.daily_runs:
                return self.daily_runs[daily_key], "sent", False
            key = (config_id, schedule_date, fingerprint)
            publication_id = self.publications.get(key)
            if publication_id is None:
                publication_id = self.next_id
                self.next_id += 1
                self.publications[key] = publication_id
            self.daily_runs[daily_key] = publication_id
            return publication_id, "queued", True

    async def observe_autopost_candidate(
        self, *, config_id, schedule_date, fingerprint, observation_id
    ):
        async with self.lock:
            observation_key = (config_id, observation_id)
            prior_fingerprint = self.observations.get(observation_key)
            if prior_fingerprint is not None:
                if prior_fingerprint != fingerprint:
                    raise AssertionError("observation ID reused for another fingerprint")
                candidate = self.candidates.get(config_id)
                if candidate is not None and candidate[0] != fingerprint:
                    self.candidates.pop(config_id)
                    return 0
                return candidate[1] if candidate is not None else 0

            self.observations[observation_key] = fingerprint
            candidate = self.candidates.get(config_id)
            if candidate is not None and candidate[0] == fingerprint:
                count = min(2, candidate[1] + 1)
            else:
                count = 1
            self.candidates[config_id] = (fingerprint, count, schedule_date)
            return count

    async def create_change_autopost_publication(
        self, *, config_id, schedule_date, fingerprint, payload_json, parts
    ):
        async with self.lock:
            self.change_create_calls += 1
            key = (config_id, schedule_date, fingerprint)
            publication_id = self.publications.get(key)
            if publication_id is None:
                publication_id = self.next_id
                self.next_id += 1
                self.publications[key] = publication_id
            return publication_id

    async def reset_autopost_candidate(self, config_id):
        async with self.lock:
            self.candidates.pop(config_id, None)


def make_config(*, post_time: str = "23:59") -> AutopostConfig:
    return AutopostConfig(
        id=9,
        chat_id=-1001,
        channel_username="@examplechannel",
        region_slug="cherkaska-oblast",
        post_time=post_time,
        enabled=True,
        last_published_fingerprint="fingerprint-A",
        last_published_schedule_date=date(2026, 6, 1),
    )


class AutopostDeduplicationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.coverage_patch = patch.dict(
            AUTOPOST_REGION_PROFILES,
            {"cherkaska-oblast": frozenset({(1, 1)})},
            clear=True,
        )
        self.coverage_patch.start()
        self.addCleanup(self.coverage_patch.stop)

    def make_service(self, db: DedupDatabase, parser: FakeParser) -> AutopostService:
        service = AutopostService(bot=object(), db=db, parser=parser)  # type: ignore[arg-type]
        service.authorize_live()
        return service

    async def test_same_observation_id_is_counted_once(self):
        db = DedupDatabase()
        parser = FakeParser(
            fetched_at_values=[NOW + timedelta(seconds=1)] * 3
        )
        service = self.make_service(db, parser)

        await service.run_config(make_config(), now=NOW)
        await service.run_config(make_config(), now=NOW)

        self.assertEqual(len(db.observations), 1)
        self.assertEqual(db.candidates[9][1], 1)
        self.assertEqual(db.change_create_calls, 0)

    async def test_two_distinct_observations_with_same_fingerprint_trigger_change(self):
        db = DedupDatabase()
        parser = FakeParser(
            fetched_at_values=[
                NOW + timedelta(seconds=1),
                NOW + timedelta(seconds=2),
            ]
        )
        service = self.make_service(db, parser)

        await service.run_config(make_config(), now=NOW)
        await service.run_config(make_config(), now=NOW)

        self.assertEqual(len(db.observations), 2)
        self.assertEqual(db.candidates[9][1], 2)
        self.assertEqual(db.change_create_calls, 1)
        self.assertEqual(len(db.publications), 1)

    async def test_two_workers_with_the_same_snapshot_do_not_count_twice(self):
        db = DedupDatabase()
        parser = FakeParser(
            fetched_at_values=[NOW + timedelta(seconds=1)] * 2
        )
        first = self.make_service(db, parser)
        second = self.make_service(db, parser)

        await asyncio.gather(
            first.run_config(make_config(), now=NOW),
            second.run_config(make_config(), now=NOW),
        )

        self.assertEqual(len(db.observations), 1)
        self.assertEqual(db.candidates[9][1], 1)
        self.assertEqual(db.change_create_calls, 0)

    async def test_distinct_observations_within_same_30_second_window_keep_distinct_ids(self):
        parser = FakeParser(
            fetched_at_values=[
                NOW + timedelta(seconds=4),
                NOW + timedelta(seconds=24),
            ]
        )
        service = self.make_service(DedupDatabase(), parser)

        first = await service.get_complete_schedule("cherkaska-oblast", now=NOW)
        second = await service.get_complete_schedule("cherkaska-oblast", now=NOW)

        self.assertEqual(first[1], second[1])
        self.assertNotEqual(first[2], second[2])

    async def test_distinct_observations_across_old_slot_boundary_keep_distinct_ids(self):
        parser = FakeParser(
            fetched_at_values=[
                NOW + timedelta(seconds=29),
                NOW + timedelta(seconds=31),
            ]
        )
        service = self.make_service(DedupDatabase(), parser)

        first = await service.get_complete_schedule("cherkaska-oblast", now=NOW)
        second = await service.get_complete_schedule("cherkaska-oblast", now=NOW)

        self.assertEqual(first[1], second[1])
        self.assertNotEqual(first[2], second[2])

    async def test_observation_identity_includes_provenance_not_only_timestamp(self):
        parser = FakeParser(
            fetched_at_values=[NOW + timedelta(seconds=1)] * 2
        )
        service = self.make_service(DedupDatabase(), parser)

        first = await service.get_complete_schedule(
            "cherkaska-oblast",
            now=NOW,
        )
        parser.source_name = "another-source"
        second = await service.get_complete_schedule(
            "cherkaska-oblast",
            now=NOW,
        )

        self.assertEqual(first[1], second[1])
        self.assertNotEqual(first[2], second[2])

    async def test_reusing_same_cached_object_does_not_count_as_new_observation(self):
        db = DedupDatabase()
        parser = FakeParser(reuse_schedule=True)
        service = self.make_service(db, parser)

        await service.run_config(make_config(), now=NOW)
        await service.run_config(
            make_config(),
            now=NOW + timedelta(seconds=2),
        )

        self.assertEqual(len(db.observations), 1)
        self.assertEqual(db.candidates[9][1], 1)
        self.assertEqual(db.change_create_calls, 0)

    async def test_missing_poll_provenance_blocks_change_but_not_daily(self):
        db = DedupDatabase()
        parser = FakeParser(include_provenance=False)
        service = self.make_service(db, parser)

        await service.run_config(make_config(post_time="07:30"), now=NOW)

        self.assertEqual(db.daily_create_calls, 1)
        self.assertEqual(len(db.observations), 0)
        self.assertNotIn(9, db.candidates)
        self.assertEqual(db.change_create_calls, 0)

    async def test_ambiguous_poll_provenance_blocks_change(self):
        db = DedupDatabase()
        parser = FakeParser(provenance_cached=None)
        service = self.make_service(db, parser)

        await service.run_config(make_config(), now=NOW)

        self.assertEqual(len(db.observations), 0)
        self.assertNotIn(9, db.candidates)
        self.assertEqual(db.change_create_calls, 0)

    async def test_same_poll_ids_produce_same_collection_id(self):
        poll_ids = (uuid4(), uuid4())
        parser = FakeParser(
            fetched_at_values=[
                NOW + timedelta(seconds=1),
                NOW + timedelta(seconds=2),
            ],
            poll_id_batches=[poll_ids, poll_ids],
        )
        service = self.make_service(DedupDatabase(), parser)

        first = await service.get_complete_schedule("cherkaska-oblast", now=NOW)
        second = await service.get_complete_schedule("cherkaska-oblast", now=NOW)

        self.assertEqual(first[1], second[1])
        self.assertEqual(first[2], second[2])

    async def test_new_poll_ids_change_collection_id_at_same_timestamp(self):
        parser = FakeParser(
            fetched_at_values=[
                NOW + timedelta(seconds=1),
                NOW + timedelta(seconds=1),
            ],
            poll_id_batches=[
                (uuid4(), uuid4()),
                (uuid4(), uuid4()),
            ],
        )
        service = self.make_service(DedupDatabase(), parser)

        first = await service.get_complete_schedule("cherkaska-oblast", now=NOW)
        second = await service.get_complete_schedule("cherkaska-oblast", now=NOW)

        self.assertEqual(first[1], second[1])
        self.assertNotEqual(first[2], second[2])

    async def test_profiles_from_inconsistent_poll_cycles_do_not_form_collection(self):
        coverage = {"cherkaska-oblast": frozenset({(1, 1), (1, 2)})}
        with patch.dict(AUTOPOST_REGION_PROFILES, coverage, clear=True):
            parser = FakeParser(
                profiles=((1, 1), (1, 2)),
                fetched_at_values=[
                    NOW + timedelta(seconds=1),
                    NOW + timedelta(seconds=122),
                ],
            )
            service = self.make_service(DedupDatabase(), parser)

            with self.assertRaises(IncompleteScheduleError):
                await service.get_complete_schedule("cherkaska-oblast", now=NOW)

    async def test_cached_observation_resets_candidate_without_incrementing(self):
        db = DedupDatabase()
        parser = FakeParser(
            fetched_at_values=[
                NOW + timedelta(seconds=1),
                NOW + timedelta(minutes=1),
            ]
        )
        service = self.make_service(db, parser)

        await service.run_config(make_config(), now=NOW)
        parser.stale = True
        await service.run_config(
            make_config(),
            now=NOW + timedelta(minutes=1),
        )

        self.assertEqual(len(db.observations), 1)
        self.assertNotIn(9, db.candidates)
        self.assertEqual(db.change_create_calls, 0)

    async def test_stale_observation_resets_candidate(self):
        db = DedupDatabase()
        parser = FakeParser(stale=True)
        service = self.make_service(db, parser)
        db.candidates[9] = ("old-fingerprint", 1, TODAY)

        await service.run_config(make_config(), now=NOW)

        self.assertNotIn(9, db.candidates)
        self.assertEqual(len(db.observations), 0)
        self.assertEqual(db.change_create_calls, 0)

    async def test_incomplete_observation_resets_candidate(self):
        db = DedupDatabase()
        parser = FakeParser(complete=False)
        service = self.make_service(db, parser)
        db.candidates[9] = ("old-fingerprint", 1, TODAY)

        await service.run_config(make_config(), now=NOW)

        self.assertNotIn(9, db.candidates)
        self.assertEqual(len(db.observations), 0)
        self.assertEqual(db.change_create_calls, 0)

    async def test_candidate_survives_restart_between_distinct_observations(self):
        db = DedupDatabase()
        first_service = self.make_service(
            db,
            FakeParser(fetched_at_values=[NOW + timedelta(seconds=1)]),
        )
        second_service = self.make_service(
            db,
            FakeParser(fetched_at_values=[NOW + timedelta(seconds=31)]),
        )

        await first_service.run_config(make_config(), now=NOW)
        self.assertEqual(db.candidates[9][1], 1)
        await second_service.run_config(make_config(), now=NOW)

        self.assertEqual(db.candidates[9][1], 2)
        self.assertEqual(db.change_create_calls, 1)

    async def test_concurrent_distinct_observations_count_once_each(self):
        db = DedupDatabase()
        parser = FakeParser(
            fetched_at_values=[
                NOW + timedelta(seconds=1),
                NOW + timedelta(seconds=2),
            ]
        )
        first = self.make_service(db, parser)
        second = self.make_service(db, parser)

        await asyncio.gather(
            first.run_config(make_config(), now=NOW),
            second.run_config(make_config(), now=NOW),
        )

        self.assertEqual(len(db.observations), 2)
        self.assertEqual(db.candidates[9][1], 2)
        self.assertEqual(db.change_create_calls, 1)

    async def test_daily_run_joins_existing_change_publication(self):
        db = DedupDatabase()
        parser = FakeParser(
            fetched_at_values=[NOW + timedelta(seconds=1)] * 3
        )
        service = self.make_service(db, parser)
        schedule_date, fingerprint, _, payload_json, parts, _ = (
            await service.get_complete_schedule("cherkaska-oblast", now=NOW)
        )
        change_id = await db.create_change_autopost_publication(
            config_id=9,
            schedule_date=schedule_date,
            fingerprint=fingerprint,
            payload_json=payload_json,
            parts=parts,
        )

        await asyncio.gather(
            service.run_config(make_config(post_time="07:30"), now=NOW),
            service.run_config(make_config(post_time="07:30"), now=NOW),
        )

        self.assertEqual(len(db.publications), 1)
        self.assertEqual(len(db.daily_runs), 1)
        self.assertEqual(next(iter(db.daily_runs.values())), change_id)
        self.assertEqual(db.change_create_calls, 1)


if __name__ == "__main__":
    unittest.main()
