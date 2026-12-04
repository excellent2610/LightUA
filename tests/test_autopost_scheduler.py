from __future__ import annotations

import asyncio
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from autopost.database import AutopostDatabase
from autopost.models import CoverageIssue, PostGenerationResult
from autopost.scheduler_main import main as scheduler_main, run_once


class _AcquireContext:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, exc_type, exc_value, traceback):
        return False


class _LeaseConnection:
    def __init__(self, results):
        self.results = iter(results)
        self.queries = []
        self.arguments = []

    async def fetchval(self, query, *args):
        self.queries.append(query)
        self.arguments.append(args)
        return next(self.results)


class _LeasePool:
    def __init__(self, connection):
        self.connection = connection

    def acquire(self):
        return _AcquireContext(self.connection)


class _SchedulerConnection:
    def __init__(self):
        self.state = {
            "enabled": False,
            "paused": False,
            "cron_hint": "every 5 minutes",
            "live_enabled": False,
        }
        self.writes = []

    async def fetchrow(self, _query):
        return dict(self.state)

    async def execute(self, query, *args):
        self.writes.append((query, args))
        for assignment, value in zip(query.split(" SET ", 1)[1].split(", ")[:-1], args):
            column = assignment.split("=", 1)[0].strip()
            self.state[column] = value
        return "UPDATE 1"


class _SchedulerPool:
    def __init__(self, connection):
        self.connection = connection

    def acquire(self):
        return _AcquireContext(self.connection)


class _RecordingTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        return False


class _ValidationConnection:
    def __init__(self):
        self.statements = []

    def transaction(self):
        return _RecordingTransaction()

    async def fetchval(self, query, *args):
        self.statements.append((query, args))
        return 77

    async def execute(self, query, *args):
        self.statements.append((query, args))
        return "INSERT 0 1"


class AutopostSchedulerTests(unittest.TestCase):
    def test_scheduler_retries_database_startup_failure_and_reuses_one_pool(self):
        async def scenario():
            database = AsyncMock()
            database.pool = object()
            database.open.side_effect = [ConnectionError("offline"), None]
            database.acquire_scheduler_lease.return_value = False
            reader = AsyncMock()
            bot = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))
            sleep_calls = 0

            async def sleep(_seconds):
                nonlocal sleep_calls
                sleep_calls += 1
                if sleep_calls == 2:
                    raise asyncio.CancelledError

            with (
                patch.dict("os.environ", {"BOT_TOKEN": "test-token"}, clear=True),
                patch("dotenv.load_dotenv"),
                patch(
                    "autopost.config.load_autopost_config",
                    return_value=SimpleNamespace(
                        database_url="unused",
                        scheduler_interval_seconds=30,
                    ),
                ),
                patch("autopost.scheduler_main.Bot", return_value=bot),
                patch("autopost.scheduler_main.AutopostDatabase", return_value=database),
                patch("autopost.scheduler_main.ReadOnlySnapshotReader", return_value=reader) as reader_class,
                patch("autopost.scheduler_main.asyncio.sleep", side_effect=sleep),
            ):
                with self.assertRaises(asyncio.CancelledError):
                    await scheduler_main()
            return database, reader, reader_class, bot, sleep_calls

        database, reader, reader_class, bot, sleep_calls = asyncio.run(scenario())
        self.assertEqual(database.open.await_count, 2)
        reader_class.assert_called_once_with(pool=database.pool)
        reader.open.assert_awaited_once()
        reader.close.assert_awaited_once()
        database.close.assert_awaited_once()
        bot.session.close.assert_awaited_once()
        self.assertEqual(sleep_calls, 2)

    def test_scheduler_lease_uses_atomic_conditional_upsert(self):
        async def scenario():
            connection = _LeaseConnection((1, None))
            database = AutopostDatabase(pool=_LeasePool(connection))
            acquired = await database.acquire_scheduler_lease("owner-a")
            rejected = await database.acquire_scheduler_lease("owner-b")
            return acquired, rejected, connection

        acquired, rejected, connection = asyncio.run(scenario())
        self.assertTrue(acquired)
        self.assertFalse(rejected)
        self.assertEqual(len(connection.queries), 2)
        for query in connection.queries:
            normalized = " ".join(query.split()).upper()
            self.assertIn("ON CONFLICT (ID) DO UPDATE", normalized)
            self.assertIn("WHERE AUTOPOST_SCHEDULER_LEASES.LEASE_UNTIL IS NULL", normalized)
            self.assertIn("RETURNING ID", normalized)
            self.assertNotIn("SELECT OWNER", normalized)
        self.assertEqual(connection.arguments, [("owner-a", 240), ("owner-b", 240)])

    def test_scheduler_settings_are_saved_only_to_autopost_scheduler(self):
        async def scenario():
            connection = _SchedulerConnection()
            database = AutopostDatabase(pool=_SchedulerPool(connection))
            state = await database.set_scheduler(enabled=True, live_enabled=True)
            return state, connection

        state, connection = asyncio.run(scenario())
        self.assertTrue(state["enabled"])
        self.assertTrue(state["live_enabled"])
        self.assertEqual(len(connection.writes), 1)
        query, args = connection.writes[0]
        self.assertIn("UPDATE autopost_scheduler", query)
        self.assertEqual(args, (True, True))
        self.assertNotRegex(query, r"\b(UPDATE|INSERT|DELETE)\s+(users|last_state|schedule_snapshots)\b")

    def test_validation_only_test_history_writes_only_autopost_tables(self):
        async def scenario():
            connection = _ValidationConnection()
            database = AutopostDatabase(pool=_SchedulerPool(connection))
            attempt_id = await database.record_test_validated(
                content_key="cherkaska-oblast:test-key",
                content_hash="test-hash",
                schedule_date=datetime(2026, 12, 4, tzinfo=ZoneInfo("Europe/Kyiv")),
            )
            return attempt_id, connection

        attempt_id, connection = asyncio.run(scenario())
        self.assertEqual(attempt_id, 77)
        self.assertEqual(len(connection.statements), 2)
        joined_sql = "\n".join(query for query, _args in connection.statements)
        self.assertIn("INSERT INTO autopost_publication_attempts", joined_sql)
        self.assertIn("INSERT INTO autopost_test_history", joined_sql)
        self.assertIn("'VALIDATED'", joined_sql)
        self.assertNotRegex(
            joined_sql,
            r"\b(INSERT|UPDATE|DELETE)\s+(users|last_state|schedule_snapshots)\b",
        )

    def test_master_disable_and_pause_prevent_live_pipeline(self):
        async def check_gate(*, enabled, paused, live_enabled):
            database = AsyncMock()
            database.get_scheduler.return_value = {
                "enabled": enabled,
                "paused": paused,
                "live_enabled": live_enabled,
            }
            reader = AsyncMock()
            bot = AsyncMock()
            await run_once(bot, database, reader)
            return database, reader, bot

        for scheduler_state in (
            {"enabled": False, "paused": False, "live_enabled": True},
            {"enabled": True, "paused": True, "live_enabled": True},
            {"enabled": True, "paused": False, "live_enabled": False},
        ):
            with self.subTest(scheduler_state=scheduler_state):
                database, reader, bot = asyncio.run(check_gate(**scheduler_state))
                reader.read_snapshots.assert_not_awaited()
                database.get_channel.assert_not_awaited()
                bot.send_message.assert_not_awaited()

    def test_live_scheduler_does_not_send_when_coverage_fails(self):
        async def scenario():
            database = AsyncMock()
            database.get_scheduler.return_value = {
                "enabled": True,
                "paused": False,
                "live_enabled": True,
            }
            database.get_channel.return_value = {"channel_id": -100123}
            database.get_regions.return_value = ("cherkaska-oblast",)
            reader = AsyncMock()
            reader.read_snapshots.return_value = ()
            bot = AsyncMock()
            failed = PostGenerationResult(
                False,
                None,
                0,
                (CoverageIssue("COVERAGE_MISSING_GROUPS", "cherkaska-oblast:1.1", "missing"),),
                datetime(2026, 12, 4, 12, 0, tzinfo=ZoneInfo("Europe/Kyiv")),
            )
            with patch("autopost.scheduler_main.generate_post", return_value=failed):
                await run_once(bot, database, reader)
            return database, reader, bot

        database, reader, bot = asyncio.run(scenario())
        reader.read_snapshots.assert_awaited_once_with(region_slugs=("cherkaska-oblast",))
        database.add_error.assert_awaited_once_with(
            "COVERAGE_MISSING_GROUPS",
            "Live scheduler blocked by STRICT coverage",
        )
        bot.get_chat.assert_not_awaited()
        bot.send_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
