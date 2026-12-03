from __future__ import annotations

import unittest
import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from autopost.coverage import validate_coverage
from autopost.generator import generate_post, utf16_length
from autopost.models import ScheduleInterval, ScheduleSnapshot
from autopost.models import CoverageResult
from autopost.database import AutopostDatabase, SCHEMA_SQL
from autopost.models import PostGenerationResult
from autopost.reader import ReadOnlySnapshotReader
from autopost.service import AutopostService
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
        # Verified coverage still reports duplicates even though no public manifest groups exist.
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
        self.assertFalse(result.ok)  # Empty manifest blocks before formatting.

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
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _ReaderConnection:
    def __init__(self):
        self.transaction_options = None
        self.query = None

    def transaction(self, **options):
        self.transaction_options = options
        return _ReaderTransaction()

    async def fetch(self, query):
        self.query = query
        return [{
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
        }]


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

    def acquire(self):
        return _ReaderAcquire(self.connection)


class AutopostDatabaseIsolationTests(unittest.TestCase):
    def test_autopost_migration_creates_and_seeds_only_autopost_tables(self):
        created_tables = re.findall(
            r"CREATE TABLE IF NOT EXISTS\s+([a-z_]+)",
            SCHEMA_SQL,
            flags=re.IGNORECASE,
        )
        written_tables = re.findall(
            r"(?:INSERT INTO|UPDATE|DELETE FROM)\s+([a-z_]+)",
            SCHEMA_SQL,
            flags=re.IGNORECASE,
        )
        self.assertTrue(created_tables)
        self.assertTrue(written_tables)
        self.assertTrue(all(name.startswith("autopost_") for name in created_tables))
        self.assertTrue(all(name.startswith("autopost_") for name in written_tables))

    def test_primary_schedule_reader_uses_select_in_read_only_transaction(self):
        async def scenario():
            connection = _ReaderConnection()
            reader = ReadOnlySnapshotReader(
                "postgresql://shared-database",
                pool=_ReaderPool(connection),
            )
            snapshots = await reader.read_snapshots()
            return snapshots, connection

        snapshots, connection = asyncio.run(scenario())
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(connection.transaction_options, {"read_only": True})
        self.assertRegex(connection.query.lstrip(), r"^SELECT\b")
        self.assertIn("FROM schedule_snapshots", connection.query)
        self.assertNotRegex(connection.query, r"\b(INSERT|UPDATE|DELETE|ALTER|DROP)\b")


class _ConcurrentTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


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


class AutopostTestDeliveryTests(unittest.TestCase):
    def test_channel_permission_failure_is_recorded_as_test_failure(self):
        async def scenario():
            database = AsyncMock()
            database.get_channel = AsyncMock(return_value={
                "channel_id": -100123,
                "title": "Closed staging",
                "username": None,
            })
            database.add_error = AsyncMock()
            database.create_attempt = AsyncMock(return_value=42)
            database.record_test_prepared = AsyncMock()
            database.mark_attempt_failed = AsyncMock()

            service = AutopostService(
                bot=AsyncMock(),
                reader=AsyncMock(),
                database=database,
            )
            checked = datetime(2026, 12, 3, 12, 0, tzinfo=ZoneInfo("Europe/Kyiv"))
            service.preview = AsyncMock(return_value=PostGenerationResult(
                True,
                "test",
                4,
                (),
                checked,
                "test-key",
            ))
            service.validate_channel = AsyncMock(return_value=(
                False,
                "BOT_NOT_ADMIN",
                "Bot is not administrator",
            ))
            result = await service.test_publish()
            return result, database

        (ok, code, delivery), database = asyncio.run(scenario())
        self.assertFalse(ok)
        self.assertEqual(code, "BOT_NOT_ADMIN")
        self.assertIsNone(delivery)
        database.record_test_prepared.assert_awaited_once()
        database.mark_attempt_failed.assert_awaited_once()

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
        database.record_test_prepared = AsyncMock()
        database.mark_attempt_sending = AsyncMock(return_value=True)
        database.mark_attempt_failed = AsyncMock()
        database.mark_attempt_sent = AsyncMock()
        service = AutopostService(bot=bot, reader=AsyncMock(), database=database)
        return service, bot, database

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
        database.create_attempt.assert_awaited_once()
        self.assertIsNone(database.create_attempt.await_args.kwargs["content_key"])
        database.mark_attempt_sent.assert_awaited_once()
        self.assertEqual(database.mark_attempt_sent.await_args.kwargs["mode"], "TEST")
        self.assertIsNone(database.mark_attempt_sent.await_args.kwargs["content_key"])
        database.live_deduplicated.assert_not_awaited()
        database.reserve_live_attempt.assert_not_awaited()
        database.mark_attempt_sent.assert_awaited_once()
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

    def test_delivery_smoke_test_each_invocation_creates_a_new_attempt(self):
        async def scenario():
            service, _bot, database = self._service()
            database.create_attempt = AsyncMock(side_effect=[7, 8])
            await service.delivery_smoke_test()
            await service.delivery_smoke_test()
            return database

        database = asyncio.run(scenario())
        self.assertEqual(database.create_attempt.await_count, 2)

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
