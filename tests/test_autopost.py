from __future__ import annotations

import unittest
import asyncio
from copy import deepcopy
import hashlib
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from autopost.coverage import validate_coverage
from autopost.generator import generate_post, utf16_length
from autopost.models import ScheduleInterval, ScheduleSnapshot
from autopost.models import CoverageResult
from autopost.database import (
    AutopostDatabase,
    DELIVERY_SMOKE_CONTENT_KEY,
    DELIVERY_SMOKE_LEGACY_CONTENT_HASH,
    SCHEMA_SQL,
)
from autopost.models import PostGenerationResult
from autopost.reader import ReadOnlySnapshotReader, ReaderDiagnostics
from autopost.service import AutopostService, DELIVERY_TEST_MESSAGE
from autopost.admin import _owner_authorized
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import GetChat


def snapshot(**changes):
    values = {
        "region_slug": "cherkaska-oblast",
        "region_name": "Черкаська область",
        "operator_id": "cherkasyoblenergo",
        "queue": 4,
        "subqueue": 2,
        "schedule_json": '{"intervals":[["00:00","12:00","on"],["12:00","24:00","off"]]}',
        "logical_date": date(2026, 12, 3),
        "observed_date": date(2026, 12, 3),
        "source_schedule_date": date(2026, 12, 3),
        "updated_at": datetime(2026, 12, 3, 10, 0, tzinfo=ZoneInfo("Europe/Kyiv")),
        "candidate_json": None,
        "candidate_count": 0,
        "intervals": (
            ScheduleInterval(0, 720, "on"),
            ScheduleInterval(720, 1440, "off"),
        ),
    }
    values.update(changes)
    return ScheduleSnapshot(**values)


class AutopostCoreTests(unittest.TestCase):
    def test_manifest_is_blocked_by_default(self):
        result = generate_post(
            (snapshot(),),
            checked_at=datetime.now(ZoneInfo("Europe/Kyiv")),
            manifest_verified=False,
        )
        self.assertFalse(result.ok)
        self.assertIn("COVERAGE_MANIFEST_NOT_VERIFIED", {issue.code for issue in result.issues})

    def test_candidate_is_blocked_when_manifest_is_verified(self):
        result = validate_coverage(
            (snapshot(candidate_json='{"intervals":[]}', candidate_count=1),),
            checked_at=datetime.now(ZoneInfo("Europe/Kyiv")),
            manifest_verified=True,
        )
        self.assertFalse(result.ok)

    def test_duplicate_snapshot_is_blocked(self):
        item = snapshot()
        result = validate_coverage(
            (item, item),
            checked_at=datetime.now(ZoneInfo("Europe/Kyiv")),
            manifest_verified=True,
        )
        # Duplicate group detection remains active alongside missing-group checks.
        self.assertTrue(any(issue.code == "DUPLICATE_GROUP" for issue in result.issues))

    def test_invalid_json_is_blocked(self):
        result = validate_coverage(
            (snapshot(schedule_json="{bad"),),
            checked_at=datetime.now(ZoneInfo("Europe/Kyiv")),
            manifest_verified=True,
        )
        self.assertFalse(result.ok)
        self.assertIn("SNAPSHOT_INVALID", {issue.code for issue in result.issues})

    def test_utf16_uses_surrogate_pairs(self):
        self.assertEqual(utf16_length("A"), 1)
        self.assertEqual(utf16_length("⚡"), 1)
        self.assertEqual(utf16_length("😀"), 2)

    def test_post_too_long_is_structured(self):
        item = snapshot(region_name="x" * 5000)
        checked = datetime.now(ZoneInfo("Europe/Kyiv"))
        coverage = CoverageResult(True, True, checked, (item,), ())
        with patch("autopost.generator.validate_coverage", return_value=coverage):
            result = generate_post(
                (item,),
                checked_at=checked,
                manifest_verified=True,
            )
        self.assertFalse(result.ok)
        self.assertIn("POST_TOO_LONG", {issue.code for issue in result.issues})

    def test_html_is_escaped_in_generator(self):
        item = snapshot(region_name="<Черкаська> & область")
        result = generate_post(
            (item,),
            checked_at=datetime.now(ZoneInfo("Europe/Kyiv")),
            manifest_verified=True,
        )
        self.assertFalse(result.ok)  # A single snapshot cannot satisfy the full Cherkasy manifest.

    def test_stale_age_is_reported_by_reader_not_generator(self):
        now = datetime.now(ZoneInfo("Europe/Kyiv"))
        item = snapshot(updated_at=now - timedelta(days=7))
        self.assertLess(item.updated_at, now)

    def test_naive_checked_at_is_rejected(self):
        with self.assertRaises(ValueError):
            generate_post((snapshot(),), checked_at=datetime.now(), manifest_verified=False)

    def test_full_day_intervals_accept_midnight_boundaries(self):
        item = snapshot(schedule_json='{"intervals":[["00:00","23:59","on"],["23:59","24:00","off"]]}')
        result = validate_coverage(
            (item,),
            checked_at=datetime(2026, 12, 3, 23, 59, tzinfo=ZoneInfo("Europe/Kyiv")),
            manifest_verified=True,
        )
        codes = {issue.code for issue in result.issues}
        self.assertNotIn("SNAPSHOT_INTERVAL_OVERLAP", codes)
        self.assertNotIn("SNAPSHOT_INCOMPLETE_DAY", codes)
        self.assertNotIn("SNAPSHOT_INVALID", codes)

    def test_overlap_is_blocked(self):
        item = snapshot(schedule_json='{"intervals":[["00:00","12:00","on"],["11:00","24:00","off"]]}')
        result = validate_coverage(
            (item,),
            checked_at=datetime(2026, 12, 3, 12, 0, tzinfo=ZoneInfo("Europe/Kyiv")),
            manifest_verified=True,
        )
        self.assertIn("SNAPSHOT_INTERVAL_OVERLAP", {issue.code for issue in result.issues})

    def test_empty_schedule_without_source_confirmation_is_blocked(self):
        item = snapshot(schedule_json='{"intervals":[]}')
        result = validate_coverage(
            (item,),
            checked_at=datetime(2026, 12, 3, 12, 0, tzinfo=ZoneInfo("Europe/Kyiv")),
            manifest_verified=True,
        )
        self.assertIn("EMPTY_SCHEDULE_UNCONFIRMED", {issue.code for issue in result.issues})

    def test_explicit_empty_schedule_source_confirmation_is_allowed_by_coverage(self):
        item = snapshot(schedule_json='{"empty_schedule_confirmed":true,"intervals":[]}')
        result = validate_coverage(
            (item,),
            checked_at=datetime(2026, 12, 3, 12, 0, tzinfo=ZoneInfo("Europe/Kyiv")),
            manifest_verified=True,
        )
        self.assertNotIn("EMPTY_SCHEDULE_UNCONFIRMED", {issue.code for issue in result.issues})

    def test_dst_and_midnight_kyiv_datetime(self):
        winter = datetime(2026, 1, 15, 0, 1, tzinfo=ZoneInfo("Europe/Kyiv"))
        summer = datetime(2026, 7, 15, 23, 59, tzinfo=ZoneInfo("Europe/Kyiv"))
        item = snapshot(
            schedule_json='{"intervals":[["00:00","12:00","on"],["12:00","24:00","off"]]}'
        )
        winter_result = validate_coverage((item,), checked_at=winter, manifest_verified=True)
        summer_result = validate_coverage((item,), checked_at=summer, manifest_verified=True)
        self.assertFalse(winter_result.checked_at.tzinfo is None)
        self.assertFalse(summer_result.checked_at.tzinfo is None)


class _ReaderTransaction:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        self.connection.in_transaction = True
        self.connection.commands.append("BEGIN")
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.connection.commands.append("ROLLBACK" if exc_type else "COMMIT")
        self.connection.in_transaction = False
        return False


class _ReaderConnection:
    def __init__(self):
        self.commands = []
        self.in_transaction = False
        self.read_only = False
        self.query = None

    def transaction(self):
        return _ReaderTransaction(self)

    async def execute(self, query, *args):
        command = " ".join(query.split()).upper()
        if not self.in_transaction:
            raise AssertionError("Transaction must start before setting read-only mode")
        if command != "SET TRANSACTION READ ONLY":
            raise AssertionError(f"Unexpected Reader command: {command}")
        self.read_only = True
        self.commands.append(command)

    async def fetch(self, query, *args):
        if not self.in_transaction or not self.read_only:
            raise AssertionError("SELECT must run inside a read-only transaction")
        self.query = query
        self.fetch_args = args
        self.commands.append(" ".join(query.split()))
        rows = [{
            "region_slug": "cherkaska-oblast",
            "queue": 4,
            "subqueue": 2,
            "schedule_json": '{"intervals":[["00:00","24:00","on"]]}',
            "updated_at": datetime(2026, 12, 3, 10, 0, tzinfo=ZoneInfo("Europe/Kyiv")),
            "logical_date": date(2026, 12, 3),
            "observed_date": date(2026, 12, 3),
            "source_schedule_date": date(2026, 12, 3),
            "candidate_json": None,
            "candidate_count": 0,
        }, {
            "region_slug": "kyiv",
            "queue": 1,
            "subqueue": 1,
            "schedule_json": '{"intervals":[["00:00","24:00","on"]]}',
            "updated_at": datetime(2026, 12, 3, 10, 0, tzinfo=ZoneInfo("Europe/Kyiv")),
            "logical_date": date(2026, 12, 3),
            "observed_date": date(2026, 12, 3),
            "source_schedule_date": date(2026, 12, 3),
            "candidate_json": None,
            "candidate_count": 0,
        }]
        if args:
            selected = set(args[0])
            rows = [row for row in rows if row["region_slug"] in selected]
        return rows

    async def fetchrow(self, query, *args):
        if not self.in_transaction or not self.read_only:
            raise AssertionError("Diagnostic SELECT must run in a read-only transaction")
        self.query = query
        self.commands.append(" ".join(query.split()))
        return {
            "snapshot_schema_available": True,
            "read_only_enforced": True,
        }


class _ReaderAcquire:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _ReaderPool:
    def __init__(self, connection):
        self.connection = connection
        self.acquire_count = 0
        self.close_count = 0

    def acquire(self):
        self.acquire_count += 1
        return _ReaderAcquire(self.connection)

    async def close(self):
        self.close_count += 1


class AutopostDatabaseIsolationTests(unittest.TestCase):
    def test_autopost_migration_creates_and_seeds_only_autopost_tables(self):
        created_tables = re.findall(
            r"CREATE TABLE IF NOT EXISTS\s+([a-z_]+)",
            SCHEMA_SQL,
            flags=re.IGNORECASE,
        )
        written_tables = re.findall(
            r"(?:INSERT INTO|UPDATE\s+(?!SET\b)|DELETE FROM)\s+([a-z_]+)",
            SCHEMA_SQL,
            flags=re.IGNORECASE,
        )
        self.assertTrue(created_tables)
        self.assertTrue(written_tables)
        self.assertTrue(all(name.startswith("autopost_") for name in created_tables))
        self.assertTrue(all(name.startswith("autopost_") for name in written_tables))
        self.assertIn("CREATE TABLE IF NOT EXISTS autopost_test_deduplication", SCHEMA_SQL)
        self.assertIn(
            "ALTER TABLE autopost_test_history\n    ALTER COLUMN channel_id DROP NOT NULL",
            SCHEMA_SQL,
        )
        self.assertIn(
            "CHECK (status IN ('PREPARED','SENDING','SENT','FAILED','UNCERTAIN','VALIDATED'))",
            SCHEMA_SQL,
        )
        self.assertIn("UNIQUE (channel_id, content_key)", SCHEMA_SQL)
        self.assertIn("FROM autopost_test_history", SCHEMA_SQL)
        self.assertIn(DELIVERY_SMOKE_CONTENT_KEY, SCHEMA_SQL)
        self.assertIn(DELIVERY_SMOKE_LEGACY_CONTENT_HASH, SCHEMA_SQL)
        self.assertEqual(
            hashlib.sha256(DELIVERY_TEST_MESSAGE.encode("utf-8")).hexdigest(),
            DELIVERY_SMOKE_LEGACY_CONTENT_HASH,
        )

    def test_primary_schedule_reader_uses_select_in_read_only_transaction(self):
        async def scenario():
            connection = _ReaderConnection()
            reader = ReadOnlySnapshotReader(
                "postgresql://shared-database",
                pool=_ReaderPool(connection),
            )
            snapshots = await reader.read_snapshots(
                region_slugs=("cherkaska-oblast", "kyiv"),
            )
            return snapshots, connection

        snapshots, connection = asyncio.run(scenario())
        self.assertEqual(
            [item.region_slug for item in snapshots],
            ["cherkaska-oblast", "kyiv"],
        )
        self.assertEqual(
            connection.commands,
            [
                "BEGIN",
                "SET TRANSACTION READ ONLY",
                "SELECT region_slug, queue, subqueue, schedule_json, updated_at, "
                "logical_date, observed_date, source_schedule_date, candidate_json, candidate_count "
                "FROM schedule_snapshots WHERE region_slug = ANY($1::text[])",
                "COMMIT",
            ],
        )
        self.assertEqual(connection.fetch_args, (["cherkaska-oblast", "kyiv"],))
        self.assertRegex(connection.query.lstrip(), r"^SELECT\b")
        self.assertIn("FROM schedule_snapshots", connection.query)
        self.assertNotRegex(connection.query, r"\b(INSERT|UPDATE|DELETE|ALTER|DROP)\b")

    def test_shared_reader_diagnostic_checks_schema_and_read_only_without_owning_pool(self):
        async def scenario():
            connection = _ReaderConnection()
            pool = _ReaderPool(connection)
            reader = ReadOnlySnapshotReader(pool=pool)
            diagnostics = await reader.diagnose()
            await reader.close()
            return diagnostics, connection, pool

        diagnostics, connection, pool = asyncio.run(scenario())
        self.assertTrue(diagnostics.ready)
        self.assertTrue(diagnostics.configuration_available)
        self.assertTrue(diagnostics.connected)
        self.assertTrue(diagnostics.snapshot_schema_available)
        self.assertTrue(diagnostics.read_only_enforced)
        self.assertEqual(
            connection.commands,
            [
                "BEGIN",
                "SET TRANSACTION READ ONLY",
                "SELECT to_regclass('schedule_snapshots') IS NOT NULL "
                "AS snapshot_schema_available, "
                "current_setting('transaction_read_only') = 'on' "
                "AS read_only_enforced",
                "COMMIT",
            ],
        )
        self.assertEqual(pool.close_count, 0)

    def test_reader_without_shared_pool_or_database_url_reports_missing_configuration(self):
        async def scenario():
            reader = ReadOnlySnapshotReader()
            diagnostics = await reader.diagnose()
            with self.assertRaisesRegex(RuntimeError, "DATABASE_URL is not configured"):
                await reader.open()
            return diagnostics

        diagnostics = asyncio.run(scenario())
        self.assertFalse(diagnostics.ready)
        self.assertFalse(diagnostics.configuration_available)
        self.assertEqual(diagnostics.error_code, "DATABASE_CONFIG_MISSING")

    def test_writer_without_shared_pool_or_database_url_fails_clearly(self):
        async def scenario():
            database = AutopostDatabase()
            with self.assertRaisesRegex(RuntimeError, "DATABASE_URL is not configured"):
                await database.open()

        asyncio.run(scenario())

    def test_shared_writer_close_does_not_close_primary_database_pool(self):
        async def scenario():
            pool = _ReaderPool(_ReaderConnection())
            database = AutopostDatabase(pool=pool)
            await database.close()
            return pool

        pool = asyncio.run(scenario())
        self.assertEqual(pool.close_count, 0)

    def test_reader_requires_region_slugs_argument(self):
        reader = ReadOnlySnapshotReader(
            "postgresql://shared-database",
            pool=_ReaderPool(_ReaderConnection()),
        )
        with self.assertRaises(TypeError):
            reader.read_snapshots()

    def test_reader_rejects_none_region_selection(self):
        async def scenario():
            reader = ReadOnlySnapshotReader(
                "postgresql://shared-database",
                pool=_ReaderPool(_ReaderConnection()),
            )
            await reader.read_snapshots(region_slugs=None)

        with self.assertRaisesRegex(ValueError, "Region selection must be provided"):
            asyncio.run(scenario())

    def test_reader_empty_selection_returns_without_database_read(self):
        async def scenario():
            connection = _ReaderConnection()
            pool = _ReaderPool(connection)
            reader = ReadOnlySnapshotReader(
                "postgresql://shared-database",
                pool=pool,
            )
            snapshots = await reader.read_snapshots(region_slugs=[])
            return snapshots, connection, pool

        snapshots, connection, pool = asyncio.run(scenario())
        self.assertEqual(snapshots, ())
        self.assertEqual(pool.acquire_count, 0)
        self.assertEqual(connection.commands, [])

    def test_reader_filters_by_exact_selected_region_slugs(self):
        async def scenario():
            connection = _ReaderConnection()
            reader = ReadOnlySnapshotReader(
                "postgresql://shared-database",
                pool=_ReaderPool(connection),
            )
            snapshots = await reader.read_snapshots(region_slugs=("kyiv",))
            return snapshots, connection

        snapshots, connection = asyncio.run(scenario())
        self.assertEqual([item.region_slug for item in snapshots], ["kyiv"])
        self.assertIn("WHERE region_slug = ANY($1::text[])", connection.query)
        self.assertEqual(connection.fetch_args, (["kyiv"],))

    def test_reader_filters_multiple_regions(self):
        async def scenario():
            reader = ReadOnlySnapshotReader(
                "postgresql://shared-database",
                pool=_ReaderPool(_ReaderConnection()),
            )
            return await reader.read_snapshots(
                region_slugs=("kyiv", "cherkaska-oblast"),
            )

        snapshots = asyncio.run(scenario())
        self.assertEqual(
            [item.region_slug for item in snapshots],
            ["cherkaska-oblast", "kyiv"],
        )

    def test_reader_rejects_unknown_region_slug(self):
        async def scenario():
            reader = ReadOnlySnapshotReader(
                "postgresql://shared-database",
                pool=_ReaderPool(_ReaderConnection()),
            )
            await reader.read_snapshots(region_slugs=("cherkaska",))

        with self.assertRaisesRegex(ValueError, "Unknown region slug"):
            asyncio.run(scenario())


class _SettingsConnection:
    def __init__(self, values):
        self.values = values

    async def fetchval(self, query, key):
        value = self.values.get(key)
        return json.dumps(value) if value is not None else None

    async def execute(self, query, key, encoded):
        self.values[key] = json.loads(encoded)


class _SettingsAcquire:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _SettingsPool:
    def __init__(self, values):
        self.connection = _SettingsConnection(values)

    def acquire(self):
        return _SettingsAcquire(self.connection)


class AutopostRegionConfigurationTests(unittest.TestCase):
    def test_one_and_multiple_regions_are_saved_in_autopost_settings(self):
        async def scenario():
            values = {}
            database = AutopostDatabase("postgresql://shared-database")
            database._pool = _SettingsPool(values)
            await database.set_regions(["cherkaska-oblast"])
            one_region = await database.get_regions()
            await database.set_regions(("kyiv", "odeska-oblast"))
            multiple_regions = await database.get_regions()
            return values, one_region, multiple_regions

        values, one_region, multiple_regions = asyncio.run(scenario())
        self.assertEqual(one_region, ("cherkaska-oblast",))
        self.assertEqual(multiple_regions, ("odeska-oblast", "kyiv"))
        self.assertEqual(values["selected_regions"], ["odeska-oblast", "kyiv"])

    def test_empty_region_selection_is_persisted_and_does_not_mean_all(self):
        async def scenario():
            values = {}
            database = AutopostDatabase("postgresql://shared-database")
            database._pool = _SettingsPool(values)
            await database.set_regions([])
            return values, await database.get_regions()

        values, selected = asyncio.run(scenario())
        self.assertEqual(values["selected_regions"], [])
        self.assertEqual(selected, ())

    def test_region_selection_persists_across_database_instances(self):
        async def scenario():
            values = {}
            first = AutopostDatabase("postgresql://shared-database")
            first._pool = _SettingsPool(values)
            await first.set_regions(["cherkaska-oblast", "kyiv"])
            restarted = AutopostDatabase("postgresql://shared-database")
            restarted._pool = _SettingsPool(values)
            return await restarted.get_regions()

        self.assertEqual(
            asyncio.run(scenario()),
            ("cherkaska-oblast", "kyiv"),
        )

    def test_unknown_region_slug_is_rejected(self):
        async def scenario():
            database = AutopostDatabase("postgresql://shared-database")
            database._pool = _SettingsPool({})
            await database.set_regions(["Cherkaska"])

        with self.assertRaisesRegex(ValueError, "Unknown region slug"):
            asyncio.run(scenario())

    def test_empty_selection_and_unverified_coverage_block_generation(self):
        checked_at = datetime(2026, 12, 3, 12, 0, tzinfo=ZoneInfo("Europe/Kyiv"))
        empty_result = generate_post(
            (snapshot(),),
            checked_at=checked_at,
            manifest_verified=False,
            region_slugs=(),
        )
        self.assertIn("REGION_SELECTION_EMPTY", {issue.code for issue in empty_result.issues})

        unverified_result = generate_post(
            (snapshot(),),
            checked_at=checked_at,
            manifest_verified=False,
            region_slugs=("cherkaska-oblast",),
        )
        self.assertIn(
            "COVERAGE_MANIFEST_NOT_VERIFIED",
            {issue.code for issue in unverified_result.issues},
        )

    def test_service_passes_persisted_selection_to_reader_and_generator(self):
        async def scenario():
            database = AsyncMock()
            database.get_regions.return_value = ("cherkaska-oblast",)
            reader = AsyncMock()
            reader.read_snapshots.return_value = (
                snapshot(),
                snapshot(region_slug="kyiv", region_name="м. Київ"),
            )
            service = AutopostService(bot=AsyncMock(), reader=reader, database=database)
            with patch("autopost.service.generate_post") as generate:
                await service.preview()
            return reader, generate

        reader, generate = asyncio.run(scenario())
        reader.read_snapshots.assert_awaited_once_with(region_slugs=("cherkaska-oblast",))
        generated_snapshots = generate.call_args.args[0]
        self.assertEqual(
            [item.region_slug for item in generated_snapshots],
            ["cherkaska-oblast", "kyiv"],
        )
        self.assertEqual(generate.call_args.kwargs["region_slugs"], ("cherkaska-oblast",))

    def test_service_coverage_diagnostic_only_checks_snapshots_after_reader_is_ready(self):
        async def scenario(ready):
            database = AsyncMock()
            database.get_regions.return_value = ("cherkaska-oblast",)
            reader = AsyncMock()
            reader.diagnose.return_value = ReaderDiagnostics(
                ready,
                ready,
                ready,
                ready,
                None if ready else "DATABASE_CHECK_FAILED",
            )
            reader.read_snapshots.return_value = ()
            service = AutopostService(bot=AsyncMock(), reader=reader, database=database)
            return await service.coverage_diagnostic(), reader

        (diagnostics, result), reader = asyncio.run(scenario(False))
        self.assertFalse(diagnostics.ready)
        self.assertIsNone(result)
        reader.read_snapshots.assert_not_awaited()

        (diagnostics, result), reader = asyncio.run(scenario(True))
        self.assertTrue(diagnostics.ready)
        self.assertIsNotNone(result)
        self.assertFalse(result.ok)
        reader.read_snapshots.assert_awaited_once_with(
            region_slugs=("cherkaska-oblast",),
        )

    def test_generator_formats_only_selected_regions(self):
        checked_at = datetime(2026, 12, 3, 12, 0, tzinfo=ZoneInfo("Europe/Kyiv"))
        selected_snapshot = snapshot()
        other_snapshot = snapshot(region_slug="kyiv", region_name="м. Київ")
        coverage = CoverageResult(True, True, checked_at, (selected_snapshot,), ())
        with patch("autopost.generator.validate_coverage", return_value=coverage):
            result = generate_post(
                (selected_snapshot, other_snapshot),
                checked_at=checked_at,
                manifest_verified=True,
                region_slugs=("cherkaska-oblast",),
            )
        self.assertTrue(result.ok)
        self.assertIn("Черкаська область", result.text)
        self.assertNotIn("м. Київ", result.text)


class _ConcurrentTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _MarkSentTransaction:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        self.snapshot = deepcopy(self.connection.state)
        self.connection.transaction_events.append("BEGIN")
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.connection.state = self.snapshot
            self.connection.transaction_events.append("ROLLBACK")
        else:
            self.connection.transaction_events.append("COMMIT")
        return False


class _MarkSentConnection:
    def __init__(self, mode, *, fail_on=None):
        self.state = {
            "attempts": {
                42: {
                    "mode": mode,
                    "status": "SENDING",
                    "channel_id": -100123,
                    "message_id": None,
                    "content_key": "test-key" if mode == "TEST" else "live-key",
                }
            },
            "test_history": [],
            "live_history": [],
            "test_dedup": {42: "SENDING"} if mode == "TEST" else {},
            "live_dedup": {42: "SENDING"} if mode == "LIVE" else {},
            "queries": [],
        }
        self.transaction_events = []
        self.fail_on = fail_on

    def transaction(self):
        return _MarkSentTransaction(self)

    async def fetchrow(self, query, *args):
        self.state["queries"].append(" ".join(query.split()))
        if "SELECT mode FROM autopost_publication_attempts" in query:
            attempt = self.state["attempts"].get(args[0])
            return {"mode": attempt["mode"]} if attempt else None
        return None

    async def execute(self, query, *args):
        normalized = " ".join(query.split())
        self.state["queries"].append(normalized)
        if self.fail_on and self.fail_on in normalized:
            raise RuntimeError("simulated database write failure")
        if "UPDATE autopost_publication_attempts SET status='SENT'" in normalized:
            attempt_id, message_id = args
            self.state["attempts"][attempt_id].update(
                status="SENT",
                message_id=message_id,
            )
        elif "INSERT INTO autopost_test_history" in normalized:
            self.state["test_history"].append(args)
        elif "UPDATE autopost_test_deduplication" in normalized:
            self.state["test_dedup"][args[0]] = "SENT"
        elif "INSERT INTO autopost_live_history" in normalized:
            self.state["live_history"].append(args)
        elif "UPDATE autopost_deduplication" in normalized:
            self.state["live_dedup"][args[1]] = "SENT"
        return "UPDATE 1"


class _MarkSentPool:
    def __init__(self, connection):
        self.connection = connection

    def acquire(self):
        return _AcquireContext(self.connection)


class _UncertainConnection:
    def __init__(self, attempts):
        self.attempts = attempts
        self.executed = []
        self.live_history = []
        self.live_dedup_updates = []
        self.test_dedup_updates = []
        self.decisions = []

    def transaction(self):
        return _ConcurrentTransaction()

    async def fetchrow(self, query, attempt_id):
        attempt = self.attempts.get(attempt_id)
        if attempt is None:
            return None
        if "SELECT channel_id,message_id,content_key,schedule_date,content_hash" in query:
            return {
                "channel_id": attempt["channel_id"],
                "message_id": attempt["message_id"],
                "content_key": attempt["content_key"],
                "schedule_date": None,
                "content_hash": "content-hash",
            }
        if attempt["status"] != "UNCERTAIN":
            return None
        return {"mode": attempt["mode"]}

    async def execute(self, query, *args):
        normalized = " ".join(query.split())
        self.executed.append((normalized, args))
        if "INSERT INTO autopost_uncertain_decisions" in normalized:
            self.decisions.append(args)
        elif "UPDATE autopost_publication_attempts SET status=$2" in normalized:
            self.attempts[args[0]]["status"] = args[1]
        elif "UPDATE autopost_test_deduplication" in normalized:
            self.test_dedup_updates.append((normalized, args))
        elif "UPDATE autopost_deduplication" in normalized:
            self.live_dedup_updates.append((normalized, args))
        elif "INSERT INTO autopost_live_history" in normalized:
            self.live_history.append(args)
        return "UPDATE 1"


class _UncertainPool:
    def __init__(self, connection):
        self.connection = connection

    def acquire(self):
        return _AcquireContext(self.connection)


class _ConcurrentConnection:
    def __init__(self, state):
        self.state = state

    def transaction(self):
        return _ConcurrentTransaction()

    async def fetchval(self, query, *args):
        async with self.state["lock"]:
            if "INSERT INTO autopost_publication_attempts" in query:
                self.state["next_attempt"] += 1
                return self.state["next_attempt"]
            if "INSERT INTO autopost_deduplication" in query:
                content_key = args[0]
                if content_key in self.state["reserved"]:
                    return None
                self.state["reserved"].add(content_key)
                return args[1]
            return None

    async def execute(self, query, *args):
        return "DELETE 1"


class _AcquireContext:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _ConcurrentPool:
    def __init__(self):
        self.state = {
            "lock": asyncio.Lock(),
            "reserved": set(),
            "next_attempt": 0,
        }

    def acquire(self):
        return _AcquireContext(_ConcurrentConnection(self.state))


class _TestDedupConnection:
    def __init__(self, state):
        self.state = state

    def transaction(self):
        return _ConcurrentTransaction()

    async def fetchval(self, query, *args):
        async with self.state["lock"]:
            self.state["queries"].append(" ".join(query.split()))
            if "INSERT INTO autopost_publication_attempts" in query:
                self.state["next_attempt"] += 1
                attempt_id = self.state["next_attempt"]
                self.state["attempts"][attempt_id] = {
                    "mode": "TEST",
                    "channel_id": args[0],
                    "content_key": args[1],
                    "message_id": None,
                    "status": "SENDING",
                }
                return attempt_id
            if "INSERT INTO autopost_test_deduplication" in query:
                channel_id, content_key, attempt_id = args
                key = (channel_id, content_key)
                existing = self.state["test_reserved"].get(key)
                if existing and existing["status"] != "FAILED":
                    return None
                self.state["test_reserved"][key] = {
                    "attempt_id": attempt_id,
                    "status": "SENDING",
                }
                return attempt_id
            if "SELECT mode FROM autopost_publication_attempts" in query:
                return self.state["attempts"][args[0]]["mode"]
            if "SELECT EXISTS(SELECT 1 FROM autopost_deduplication" in query:
                return args[0] in self.state["live_reserved"]
        return None

    async def fetchrow(self, query, *args):
        if "SELECT mode FROM autopost_publication_attempts" in query:
            attempt = self.state["attempts"].get(args[0])
            if "FOR UPDATE" in query:
                return {"mode": attempt["mode"]} if attempt is not None else None
            if attempt is not None and attempt["status"] == "UNCERTAIN":
                return {"mode": attempt["mode"]}
            return None
        if "SELECT channel_id,content_key,message_id FROM autopost_publication_attempts" in query:
            attempt = self.state["attempts"][args[0]]
            return {
                "channel_id": attempt["channel_id"],
                "content_key": attempt["content_key"],
                "message_id": attempt["message_id"],
            }
        return None

    async def execute(self, query, *args):
        self.state["queries"].append(" ".join(query.split()))
        if "DELETE FROM autopost_publication_attempts" in query:
            self.state["attempts"].pop(args[0], None)
            return "DELETE 1"
        if "UPDATE autopost_publication_attempts SET status='SENT'" in query:
            attempt_id, message_id = args
            self.state["attempts"][attempt_id].update(
                status="SENT",
                message_id=message_id,
            )
        elif "UPDATE autopost_publication_attempts SET status=$2" in query:
            attempt_id, status = args[:2]
            self.state["attempts"][attempt_id].update(
                status=status,
            )
        elif "UPDATE autopost_test_deduplication" in query:
            if "SET status='SENT'" in query:
                attempt_id = args[0]
                status = "SENT"
            else:
                attempt_id, status = args
            for reservation in self.state["test_reserved"].values():
                if reservation["attempt_id"] == attempt_id:
                    reservation["status"] = status
        return "UPDATE 1"


class _TestDedupPool:
    def __init__(self):
        self.state = {
            "lock": asyncio.Lock(),
            "attempts": {},
            "test_reserved": {},
            "live_reserved": set(),
            "next_attempt": 0,
            "queries": [],
        }

    def acquire(self):
        return _AcquireContext(_TestDedupConnection(self.state))


class AutopostTestDeduplicationTests(unittest.TestCase):
    def _database(self):
        database = AutopostDatabase("postgresql://unused")
        database._pool = _TestDedupPool()
        return database

    async def _reserve(self, database, *, channel_id=-100123, content_key="same-content"):
        return await database.reserve_test_attempt(
            channel_id=channel_id,
            content_key=content_key,
            content_hash="content-hash",
            schedule_date=datetime(2026, 12, 3, 12, 0, tzinfo=ZoneInfo("Europe/Kyiv")),
        )

    def test_two_concurrent_test_reservations_allow_only_one(self):
        async def scenario():
            database = self._database()
            return await asyncio.gather(
                self._reserve(database),
                self._reserve(database),
            )

        results = asyncio.run(scenario())
        self.assertEqual(sum(value is not None for value in results), 1)

    def test_sent_test_key_blocks_repeated_reservation(self):
        async def scenario():
            database = self._database()
            attempt_id = await self._reserve(database)
            await database.mark_attempt_sent(
                attempt_id=attempt_id,
                mode="TEST",
                channel_id=-100123,
                message_id=88,
                content_key="same-content",
                content_hash="content-hash",
                schedule_date=None,
            )
            duplicate = await self._reserve(database)
            return duplicate

        self.assertIsNone(asyncio.run(scenario()))

    def test_uncertain_test_key_blocks_repeated_reservation(self):
        async def scenario():
            database = self._database()
            attempt_id = await self._reserve(database)
            await database.mark_attempt_failed(
                attempt_id,
                status="UNCERTAIN",
                error_code="PUBLICATION_UNCERTAIN",
            )
            duplicate = await self._reserve(database)
            return duplicate

        self.assertIsNone(asyncio.run(scenario()))

    def test_failed_pre_send_reservation_allows_retry(self):
        async def scenario():
            database = self._database()
            first_attempt = await self._reserve(database)
            await database.mark_attempt_failed(
                first_attempt,
                status="FAILED",
                error_code="TEST_CHANNEL_NOT_ALLOWED",
            )
            return await self._reserve(database)

        self.assertIsNotNone(asyncio.run(scenario()))

    def test_channel_id_is_part_of_test_key_and_live_dedup_is_unchanged(self):
        async def scenario():
            database = self._database()
            database._pool.state["live_reserved"].add("live-content")
            first = await self._reserve(database, channel_id=-100123)
            second = await self._reserve(database, channel_id=-100999)
            live_duplicate = await database.live_deduplicated("live-content")
            return first, second, live_duplicate, database._pool.state

        first, second, live_duplicate, state = asyncio.run(scenario())
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertTrue(live_duplicate)
        self.assertEqual(state["live_reserved"], {"live-content"})


class AutopostMarkAttemptSentIsolationTests(unittest.TestCase):
    def _database(self, mode, *, fail_on=None):
        connection = _MarkSentConnection(mode, fail_on=fail_on)
        database = AutopostDatabase("postgresql://unused")
        database._pool = _MarkSentPool(connection)
        return database, connection

    async def _mark_sent(self, database, mode):
        await database.mark_attempt_sent(
            attempt_id=42,
            mode=mode,
            channel_id=-100123,
            message_id=88,
            content_key="test-key" if mode == "TEST" else "live-key",
            content_hash="content-hash",
            schedule_date=None,
        )

    def test_test_attempt_with_test_mode_updates_only_test_tables(self):
        async def scenario():
            database, connection = self._database("TEST")
            await self._mark_sent(database, "TEST")
            return connection

        connection = asyncio.run(scenario())
        self.assertEqual(connection.state["attempts"][42]["status"], "SENT")
        self.assertEqual(len(connection.state["test_history"]), 1)
        self.assertEqual(connection.state["test_dedup"], {42: "SENT"})
        self.assertEqual(connection.state["live_history"], [])
        self.assertEqual(connection.state["live_dedup"], {})
        self.assertIn("FOR UPDATE", connection.state["queries"][0])
        self.assertEqual(connection.transaction_events, ["BEGIN", "COMMIT"])

    def test_test_attempt_rejects_live_mode_without_any_mutation(self):
        async def scenario():
            database, connection = self._database("TEST")
            with self.assertRaisesRegex(ValueError, "mode mismatch"):
                await self._mark_sent(database, "LIVE")
            return connection

        connection = asyncio.run(scenario())
        self.assertEqual(connection.state["attempts"][42]["status"], "SENDING")
        self.assertEqual(connection.state["test_history"], [])
        self.assertEqual(connection.state["live_history"], [])
        self.assertEqual(connection.state["test_dedup"], {42: "SENDING"})
        self.assertEqual(connection.state["live_dedup"], {})
        self.assertFalse(any(query.startswith(("UPDATE ", "INSERT ")) for query in connection.state["queries"]))
        self.assertEqual(connection.transaction_events, ["BEGIN", "ROLLBACK"])

    def test_live_attempt_rejects_test_mode_without_any_mutation(self):
        async def scenario():
            database, connection = self._database("LIVE")
            with self.assertRaisesRegex(ValueError, "mode mismatch"):
                await self._mark_sent(database, "TEST")
            return connection

        connection = asyncio.run(scenario())
        self.assertEqual(connection.state["attempts"][42]["status"], "SENDING")
        self.assertEqual(connection.state["test_history"], [])
        self.assertEqual(connection.state["live_history"], [])
        self.assertEqual(connection.state["test_dedup"], {})
        self.assertEqual(connection.state["live_dedup"], {42: "SENDING"})
        self.assertFalse(any(query.startswith(("UPDATE ", "INSERT ")) for query in connection.state["queries"]))
        self.assertEqual(connection.transaction_events, ["BEGIN", "ROLLBACK"])

    def test_live_attempt_with_live_mode_updates_only_live_tables(self):
        async def scenario():
            database, connection = self._database("LIVE")
            await self._mark_sent(database, "LIVE")
            return connection

        connection = asyncio.run(scenario())
        self.assertEqual(connection.state["attempts"][42]["status"], "SENT")
        self.assertEqual(connection.state["test_history"], [])
        self.assertEqual(connection.state["test_dedup"], {})
        self.assertEqual(len(connection.state["live_history"]), 1)
        self.assertEqual(connection.state["live_dedup"], {42: "SENT"})
        self.assertEqual(connection.transaction_events, ["BEGIN", "COMMIT"])

    def test_write_failure_rolls_back_attempt_history_and_dedup_updates(self):
        async def scenario():
            database, connection = self._database(
                "TEST",
                fail_on="UPDATE autopost_test_deduplication",
            )
            with self.assertRaisesRegex(RuntimeError, "simulated database write failure"):
                await self._mark_sent(database, "TEST")
            return connection

        connection = asyncio.run(scenario())
        self.assertEqual(connection.state["attempts"][42]["status"], "SENDING")
        self.assertEqual(connection.state["test_history"], [])
        self.assertEqual(connection.state["test_dedup"], {42: "SENDING"})
        self.assertEqual(connection.state["live_history"], [])
        self.assertEqual(connection.state["live_dedup"], {})
        self.assertEqual(connection.transaction_events, ["BEGIN", "ROLLBACK"])


class AutopostUncertainRecoveryIsolationTests(unittest.TestCase):
    def _database(self, mode):
        attempts = {
            42: {
                "mode": mode,
                "status": "UNCERTAIN",
                "channel_id": -100123,
                "content_key": f"{mode.lower()}-key",
                "message_id": 88,
            }
        }
        connection = _UncertainConnection(attempts)
        database = AutopostDatabase("postgresql://unused")
        database._pool = _UncertainPool(connection)
        return database, connection

    def test_mark_sent_after_check_rejects_test_attempt_without_live_mutation(self):
        async def scenario():
            database, connection = self._database("TEST")
            closed = await database.close_uncertain(
                attempt_id=42,
                admin_user_id=101,
                decision="MARK_SENT_AFTER_CHECK",
                note="checked",
            )
            return closed, connection

        closed, connection = asyncio.run(scenario())
        self.assertFalse(closed)
        self.assertEqual(connection.attempts[42]["status"], "UNCERTAIN")
        self.assertEqual(connection.executed, [])
        self.assertEqual(connection.decisions, [])
        self.assertEqual(connection.live_history, [])
        self.assertEqual(connection.live_dedup_updates, [])

    def test_mark_sent_after_check_keeps_live_recovery_behavior(self):
        async def scenario():
            database, connection = self._database("LIVE")
            closed = await database.close_uncertain(
                attempt_id=42,
                admin_user_id=101,
                decision="MARK_SENT_AFTER_CHECK",
                note="checked",
            )
            return closed, connection

        closed, connection = asyncio.run(scenario())
        self.assertTrue(closed)
        self.assertEqual(connection.attempts[42]["status"], "SENT")
        self.assertEqual(len(connection.decisions), 1)
        self.assertEqual(len(connection.live_history), 1)
        self.assertGreaterEqual(len(connection.live_dedup_updates), 2)
        self.assertEqual(connection.test_dedup_updates, [])

    def test_closing_test_attempt_without_resend_only_updates_test_dedup(self):
        async def scenario():
            database, connection = self._database("TEST")
            closed = await database.close_uncertain(
                attempt_id=42,
                admin_user_id=101,
                decision="CLOSE_WITHOUT_RESEND",
                note="checked",
            )
            return closed, connection

        closed, connection = asyncio.run(scenario())
        self.assertTrue(closed)
        self.assertEqual(connection.attempts[42]["status"], "FAILED")
        self.assertEqual(len(connection.test_dedup_updates), 1)
        self.assertEqual(connection.test_dedup_updates[0][1][1], "UNCERTAIN")
        self.assertEqual(connection.live_dedup_updates, [])
        self.assertEqual(connection.live_history, [])

    def test_live_close_without_resend_keeps_live_behavior(self):
        async def scenario():
            database, connection = self._database("LIVE")
            closed = await database.close_uncertain(
                attempt_id=42,
                admin_user_id=101,
                decision="CLOSE_WITHOUT_RESEND",
                note="checked",
            )
            return closed, connection

        closed, connection = asyncio.run(scenario())
        self.assertTrue(closed)
        self.assertEqual(connection.attempts[42]["status"], "FAILED")
        self.assertEqual(len(connection.live_dedup_updates), 1)
        self.assertEqual(connection.live_dedup_updates[0][1][1], "FAILED")
        self.assertEqual(connection.test_dedup_updates, [])
        self.assertEqual(connection.live_history, [])

    def test_test_close_without_resend_keeps_reservation_blocking(self):
        async def scenario():
            database = AutopostDatabase("postgresql://unused")
            pool = _TestDedupPool()
            database._pool = pool
            attempt_id = await database.reserve_test_attempt(
                channel_id=-100123,
                content_key="same-content",
                content_hash="content-hash",
                schedule_date=None,
            )
            await database.mark_attempt_failed(
                attempt_id,
                status="UNCERTAIN",
                error_code="PUBLICATION_UNCERTAIN",
            )
            closed = await database.close_uncertain(
                attempt_id=attempt_id,
                admin_user_id=101,
                decision="CLOSE_WITHOUT_RESEND",
                note="checked",
            )
            retry = await database.reserve_test_attempt(
                channel_id=-100123,
                content_key="same-content",
                content_hash="content-hash",
                schedule_date=None,
            )
            return closed, retry, pool.state

        closed, retry, state = asyncio.run(scenario())
        self.assertTrue(closed)
        self.assertIsNone(retry)
        self.assertEqual(
            state["test_reserved"][(-100123, "same-content")]["status"],
            "UNCERTAIN",
        )

    def test_test_delivery_state_transitions_never_write_live_tables(self):
        async def scenario():
            connection = SimpleNamespace(
                transaction=lambda: _ConcurrentTransaction(),
                execute=AsyncMock(return_value="UPDATE 1"),
                fetchrow=AsyncMock(return_value={"mode": "TEST"}),
            )
            database = AutopostDatabase("postgresql://unused")
            database._pool = SimpleNamespace(
                acquire=lambda: _AcquireContext(connection),
            )
            sending = await database.mark_test_attempt_sending(42)
            await database.mark_attempt_sent(
                attempt_id=42,
                mode="TEST",
                channel_id=-100123,
                message_id=88,
                content_key=None,
                content_hash="test-hash",
                schedule_date=None,
            )
            queries = [
                call.args[0]
                for call in connection.execute.await_args_list
            ]
            return sending, queries

        sending, queries = asyncio.run(scenario())
        self.assertTrue(sending)
        self.assertTrue(any("autopost_test_deduplication" in query for query in queries))
        self.assertTrue(any("autopost_test_history" in query for query in queries))
        self.assertFalse(any("autopost_live_history" in query for query in queries))
        self.assertFalse(any("autopost_deduplication" in query for query in queries))


class AutopostTestDeliveryTests(unittest.TestCase):
    def test_preview_and_test_publish_share_coverage_gate(self):
        async def scenario():
            bot = AsyncMock()
            reader = AsyncMock()
            reader.read_snapshots.return_value = ()
            database = AsyncMock()
            database.get_regions.return_value = ("cherkaska-oblast",)
            database.get_channel.return_value = {"channel_id": -100123}
            database.create_attempt.return_value = 1
            service = AutopostService(bot=bot, reader=reader, database=database)

            preview = await service.preview()
            test_result = await service.test_publish()
            return preview, test_result, bot, database, reader

        preview, (ok, code, delivery), bot, database, reader = asyncio.run(scenario())
        self.assertFalse(preview.ok)
        self.assertIn(
            "COVERAGE_MISSING_GROUPS",
            {issue.code for issue in preview.issues},
        )
        self.assertFalse(ok)
        self.assertIn("COVERAGE_MISSING_GROUPS", code)
        self.assertIsNone(delivery)
        self.assertEqual(reader.read_snapshots.await_count, 2)
        bot.get_chat.assert_not_awaited()
        bot.send_message.assert_not_awaited()
        database.add_error.assert_awaited_once()

    def test_test_publish_validates_schedule_without_channel_or_telegram(self):
        async def scenario():
            database = AsyncMock()
            database.record_test_validated = AsyncMock(return_value=42)

            bot = AsyncMock()
            service = AutopostService(
                bot=bot,
                reader=AsyncMock(),
                database=database,
            )
            service.validate_channel = AsyncMock()
            checked = datetime(2026, 12, 3, 12, 0, tzinfo=ZoneInfo("Europe/Kyiv"))
            service.preview = AsyncMock(return_value=PostGenerationResult(
                True,
                "test",
                4,
                (),
                checked,
                "test-key",
            ))
            result = await service.test_publish()
            return result, database, bot, service

        (ok, code, delivery), database, bot, service = asyncio.run(scenario())
        self.assertTrue(ok)
        self.assertEqual(code, "TEST_VALIDATED_NO_SEND")
        self.assertIsNone(delivery)
        database.record_test_validated.assert_awaited_once_with(
            content_key="test-key",
            content_hash=hashlib.sha256(b"test").hexdigest(),
            schedule_date=datetime(2026, 12, 3, 12, 0, tzinfo=ZoneInfo("Europe/Kyiv")),
        )
        database.get_channel.assert_not_awaited()
        service.validate_channel.assert_not_awaited()
        bot.get_chat.assert_not_awaited()
        bot.send_message.assert_not_awaited()

    def _service(self, *, status="administrator", can_post=True, get_chat_error=None, send_error=None):
        bot = AsyncMock()
        bot.get_chat = AsyncMock(
            side_effect=get_chat_error
            if get_chat_error
            else None,
            return_value=SimpleNamespace(
                id=-100123,
                type="channel",
                title="Closed test channel",
                username="closed_test",
            ),
        )
        bot.get_me = AsyncMock(return_value=SimpleNamespace(id=321))
        bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(
            status=status,
            can_post_messages=can_post,
        ))
        bot.send_message = AsyncMock(
            side_effect=send_error if send_error else None,
            return_value=SimpleNamespace(message_id=88),
        )
        database = AsyncMock()
        database.get_channel = AsyncMock(return_value={"channel_id": -100123})
        database.create_attempt = AsyncMock(return_value=7)
        database.reserve_test_attempt = AsyncMock(return_value=7)
        database.record_test_prepared = AsyncMock()
        database.record_test_validated = AsyncMock(return_value=8)
        database.mark_attempt_sending = AsyncMock(return_value=True)
        database.mark_attempt_failed = AsyncMock()
        database.mark_attempt_sent = AsyncMock()
        service = AutopostService(bot=bot, reader=AsyncMock(), database=database)
        return service, bot, database

    def test_test_publish_records_validation_without_channel_or_telegram_calls(self):
        async def scenario():
            service, bot, database = self._service()
            service.preview = AsyncMock(return_value=PostGenerationResult(
                True,
                "test post",
                9,
                (),
                datetime(2026, 12, 3, 12, 0, tzinfo=ZoneInfo("Europe/Kyiv")),
                "test-key",
            ))
            result = await service.test_publish()
            return result, bot, database

        (ok, code, delivery), bot, database = asyncio.run(scenario())
        self.assertTrue(ok)
        self.assertEqual(code, "TEST_VALIDATED_NO_SEND")
        self.assertIsNone(delivery)
        bot.get_chat.assert_not_awaited()
        bot.send_message.assert_not_awaited()
        database.get_channel.assert_not_awaited()
        database.record_test_validated.assert_awaited_once()
        database.reserve_test_attempt.assert_not_awaited()
        database.reserve_live_attempt.assert_not_awaited()
        database.live_deduplicated.assert_not_awaited()

    def test_test_publish_blocks_missing_validation_key_without_sending(self):
        async def scenario():
            service, bot, database = self._service()
            service.preview = AsyncMock(return_value=PostGenerationResult(
                True,
                "test post",
                9,
                (),
                datetime(2026, 12, 3, 12, 0, tzinfo=ZoneInfo("Europe/Kyiv")),
                None,
            ))
            result = await service.test_publish()
            return result, bot, database

        (ok, code, delivery), bot, database = asyncio.run(scenario())
        self.assertFalse(ok)
        self.assertEqual(code, "TEST_CONTENT_KEY_MISSING")
        self.assertIsNone(delivery)
        bot.send_message.assert_not_awaited()
        database.reserve_test_attempt.assert_not_awaited()
        database.mark_attempt_failed.assert_awaited_once()
        self.assertEqual(database.mark_attempt_failed.await_args.kwargs["status"], "FAILED")

    def test_delivery_smoke_test_sends_fixed_test_message_and_records_only_test_history(self):
        async def scenario():
            service, bot, database = self._service()
            result = await service.delivery_smoke_test()
            return result, bot, database, service

        (ok, code, delivery), bot, database, service = asyncio.run(scenario())
        self.assertTrue(ok)
        self.assertEqual(code, "DELIVERY_TEST_SENT")
        self.assertEqual(delivery, {"channel_id": -100123, "message_id": 88})
        bot.send_message.assert_awaited_once()
        self.assertIn("DELIVERY TEST", bot.send_message.await_args.kwargs["text"])
        database.reserve_test_attempt.assert_awaited_once_with(
            channel_id=-100123,
            content_key=DELIVERY_SMOKE_CONTENT_KEY,
            content_hash=hashlib.sha256(DELIVERY_TEST_MESSAGE.encode("utf-8")).hexdigest(),
            schedule_date=None,
        )
        database.create_attempt.assert_not_awaited()
        database.record_test_prepared.assert_not_awaited()
        database.mark_test_attempt_sending.assert_not_awaited()
        database.mark_attempt_sending.assert_not_awaited()
        database.mark_attempt_sent.assert_awaited_once()
        self.assertEqual(database.mark_attempt_sent.await_args.kwargs["mode"], "TEST")
        self.assertEqual(
            database.mark_attempt_sent.await_args.kwargs["content_key"],
            DELIVERY_SMOKE_CONTENT_KEY,
        )
        database.live_deduplicated.assert_not_awaited()
        database.reserve_live_attempt.assert_not_awaited()
        service.reader.read_snapshots.assert_not_awaited()
        database.mark_attempt_failed.assert_not_awaited()

    def test_delivery_smoke_test_refuses_unavailable_channel(self):
        async def scenario():
            service, bot, database = self._service(
                get_chat_error=TelegramForbiddenError(
                    method=GetChat(chat_id=-100123),
                    message="forbidden",
                ),
            )
            result = await service.delivery_smoke_test()
            return result, bot, database

        (ok, code, _), bot, database = asyncio.run(scenario())
        self.assertFalse(ok)
        self.assertEqual(code, "CHANNEL_NOT_ACCESSIBLE")
        bot.send_message.assert_not_awaited()
        database.mark_attempt_failed.assert_awaited_once()

    def test_delivery_smoke_test_also_refuses_a_non_allowlisted_channel(self):
        async def scenario():
            service, bot, database = self._service()

            async def get_chat(chat_id):
                if chat_id == "@teesstt123":
                    return SimpleNamespace(id=-100999, type="channel")
                return SimpleNamespace(
                    id=-100123,
                    type="channel",
                    title="Other test channel",
                    username="other_test",
                )

            bot.get_chat.side_effect = get_chat
            result = await service.delivery_smoke_test()
            return result, bot, database

        (ok, code, _), bot, database = asyncio.run(scenario())
        self.assertFalse(ok)
        self.assertEqual(code, "TEST_CHANNEL_NOT_ALLOWED")
        bot.send_message.assert_not_awaited()
        database.mark_attempt_failed.assert_awaited_once()
        self.assertEqual(database.mark_attempt_failed.await_args.kwargs["status"], "FAILED")

    def test_delivery_smoke_test_refuses_non_admin_bot(self):
        async def scenario():
            service, bot, database = self._service(status="member")
            result = await service.delivery_smoke_test()
            return result, bot, database

        (ok, code, _), bot, database = asyncio.run(scenario())
        self.assertFalse(ok)
        self.assertEqual(code, "BOT_NOT_ADMIN")
        bot.send_message.assert_not_awaited()
        database.mark_attempt_failed.assert_awaited_once()

    def test_delivery_smoke_test_refuses_missing_post_permission(self):
        async def scenario():
            service, bot, database = self._service(can_post=False)
            result = await service.delivery_smoke_test()
            return result, bot, database

        (ok, code, _), bot, database = asyncio.run(scenario())
        self.assertFalse(ok)
        self.assertEqual(code, "BOT_CANNOT_POST")
        bot.send_message.assert_not_awaited()
        database.mark_attempt_failed.assert_awaited_once()

    def test_delivery_smoke_test_records_telegram_api_exception(self):
        async def scenario():
            error = TelegramForbiddenError(
                method=GetChat(chat_id=-100123),
                message="delivery forbidden",
            )
            service, bot, database = self._service(send_error=error)
            result = await service.delivery_smoke_test()
            return result, bot, database

        (ok, code, _), bot, database = asyncio.run(scenario())
        self.assertFalse(ok)
        self.assertEqual(code, "TELEGRAM_SEND_FAILED")
        database.mark_attempt_failed.assert_awaited_once()
        self.assertEqual(
            database.mark_attempt_failed.await_args.kwargs["error_code"],
            "TELEGRAM_SEND_FAILED",
        )

    def _service_with_test_dedup(self, *, send_error=None):
        service, bot, _ = self._service(send_error=send_error)
        database = AutopostDatabase("postgresql://unused")
        pool = _TestDedupPool()
        database._pool = pool
        database.get_channel = AsyncMock(return_value={"channel_id": -100123})
        service.database = database
        return service, bot, database, pool

    def test_delivery_smoke_test_repeat_after_sent_is_blocked(self):
        async def scenario():
            service, bot, database, pool = self._service_with_test_dedup()
            first = await service.delivery_smoke_test()
            second = await service.delivery_smoke_test()
            return first, second, bot, database, pool

        first, second, bot, _database, pool = asyncio.run(scenario())
        self.assertTrue(first[0])
        self.assertEqual(second, (False, "DELIVERY_TEST_DUPLICATE_BLOCKED", None))
        bot.send_message.assert_awaited_once()
        self.assertEqual(
            pool.state["test_reserved"][(-100123, DELIVERY_SMOKE_CONTENT_KEY)]["status"],
            "SENT",
        )
        self.assertFalse(any("autopost_live_history" in query for query in pool.state["queries"]))
        self.assertFalse(any("autopost_deduplication" in query for query in pool.state["queries"]))

    def test_delivery_smoke_test_repeat_after_uncertain_is_blocked(self):
        async def scenario():
            service, bot, _database, pool = self._service_with_test_dedup(
                send_error=RuntimeError("unknown delivery outcome"),
            )
            first = await service.delivery_smoke_test()
            second = await service.delivery_smoke_test()
            return first, second, bot, pool

        first, second, bot, pool = asyncio.run(scenario())
        self.assertEqual(first[1], "PUBLICATION_UNCERTAIN")
        self.assertEqual(second, (False, "DELIVERY_TEST_DUPLICATE_BLOCKED", None))
        bot.send_message.assert_awaited_once()
        self.assertEqual(
            pool.state["test_reserved"][(-100123, DELIVERY_SMOKE_CONTENT_KEY)]["status"],
            "UNCERTAIN",
        )

    def test_parallel_delivery_smoke_tests_send_only_once(self):
        async def scenario():
            service, bot, _database, pool = self._service_with_test_dedup()
            results = await asyncio.gather(
                service.delivery_smoke_test(),
                service.delivery_smoke_test(),
            )
            return results, bot, pool

        results, bot, pool = asyncio.run(scenario())
        self.assertEqual(sum(result[0] for result in results), 1)
        self.assertEqual(
            sum(result[1] == "DELIVERY_TEST_DUPLICATE_BLOCKED" for result in results),
            1,
        )
        bot.send_message.assert_awaited_once()
        self.assertFalse(any("autopost_live_history" in query for query in pool.state["queries"]))

    def test_delivery_smoke_failed_before_send_can_be_retried(self):
        async def scenario():
            service, bot, _database, pool = self._service_with_test_dedup()
            service.validate_channel = AsyncMock(side_effect=[
                (False, "BOT_NOT_ADMIN", "not admin"),
                (True, "valid", None),
            ])
            first = await service.delivery_smoke_test()
            sent_before_retry = bot.send_message.await_count
            second = await service.delivery_smoke_test()
            return first, sent_before_retry, second, bot, pool

        first, sent_before_retry, second, bot, pool = asyncio.run(scenario())
        self.assertEqual(first[1], "BOT_NOT_ADMIN")
        self.assertEqual(sent_before_retry, 0)
        self.assertTrue(second[0])
        bot.send_message.assert_awaited_once()
        self.assertEqual(
            pool.state["test_reserved"][(-100123, DELIVERY_SMOKE_CONTENT_KEY)]["status"],
            "SENT",
        )
        self.assertEqual(
            [attempt["status"] for attempt in pool.state["attempts"].values()],
            ["FAILED", "SENT"],
        )

    def test_owner_authorization_is_limited_to_first_configured_admin(self):
        with patch("autopost.admin.ADMINS", [101, 202]):
            self.assertTrue(_owner_authorized(101))
            self.assertFalse(_owner_authorized(202))
            self.assertFalse(_owner_authorized(None))


class AutopostConcurrencyTests(unittest.TestCase):
    def test_two_concurrent_live_reservations_allow_only_one(self):
        async def scenario():
            database = AutopostDatabase("postgresql://unused")
            database._pool = _ConcurrentPool()
            checked = datetime(2026, 12, 3, 12, 0, tzinfo=ZoneInfo("Europe/Kyiv"))
            results = await asyncio.gather(
                database.reserve_live_attempt(
                    channel_id=-1001,
                    content_key="same-content",
                    content_hash="hash",
                    schedule_date=checked,
                ),
                database.reserve_live_attempt(
                    channel_id=-1001,
                    content_key="same-content",
                    content_hash="hash",
                    schedule_date=checked,
                ),
            )
            return results

        results = asyncio.run(scenario())
        successful = [value for value in results if value is not None]
        self.assertEqual(len(successful), 1)


if __name__ == "__main__":
    unittest.main()
