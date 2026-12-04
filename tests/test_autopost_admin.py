from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import (
    BotCommandScopeChat,
    BotCommandScopeDefault,
    CallbackQuery,
    Chat,
    Message,
    MessageEntity,
    Update,
    User,
)

from autopost.admin import _coverage_diagnostic, get_router
from autopost.config import load_autopost_config
from autopost.models import CoverageIssue, CoverageResult
from autopost.reader import ReaderDiagnostics
from bot.config import ADMINS
from bot.dispatcher import create_dispatcher
from bot.main import configure_bot_commands, initialize_autopost, register_autopost_router
from handlers.admin import get_router as get_admin_router


AUTOPOST_COMMAND_HANDLERS = {
    "autopost": "autopost_menu",
    "autopost_status": "status",
    "autopost_settings": "settings",
    "autopost_regions": "regions_command",
    "autopost_coverage": "coverage",
    "autopost_channel": "channel_command",
    "autopost_preview": "preview",
    "autopost_test": "test_post",
    "autopost_test_history": "test_history",
    "autopost_delivery_test": "delivery_test",
    "autopost_uncertain": "uncertain",
    "autopost_close_uncertain": "close_uncertain",
    "autopost_schedule": "schedule_status",
    "autopost_history": "history",
    "autopost_disable_live": "disable_live",
    "autopost_pause": "pause",
    "autopost_resume": "resume",
    "autopost_enable": "enable_autopost",
    "autopost_disable": "disable_autopost",
    "autopost_enable_live": "enable_live",
}


def _admin_services():
    database = AsyncMock()
    database.get_scheduler.return_value = {
        "enabled": False,
        "paused": False,
        "cron_hint": "every 5 minutes",
        "live_enabled": False,
    }
    database.get_channel.return_value = None
    database.history.return_value = []
    database.test_history.return_value = []
    database.uncertain_attempts.return_value = []
    database.get_regions.return_value = ()
    service = AsyncMock()
    service.preview.return_value = SimpleNamespace(
        ok=False,
        issues=[SimpleNamespace(code="COVERAGE_MANIFEST_NOT_VERIFIED")],
    )
    service.coverage.return_value = CoverageResult(
        ok=False,
        verified_manifest=True,
        checked_at=datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc),
        snapshots=(),
        issues=(
            CoverageIssue(
                "COVERAGE_MISSING_GROUPS",
                "cherkaska-oblast:1.1",
                "Відсутній snapshot обов'язкової групи.",
            ),
        ),
    )
    service.coverage_diagnostic.return_value = (
        ReaderDiagnostics(True, True, True, True),
        service.coverage.return_value,
    )
    service.test_publish.return_value = (False, "blocked", None)
    service.delivery_smoke_test.return_value = (False, "blocked", None)
    return service, database


def _command_map(router):
    registered = {}
    for handler in router.message.handlers:
        for filter_object in handler.filters:
            command_filter = filter_object.callback
            if isinstance(command_filter, Command):
                for command in command_filter.commands:
                    registered[command] = handler.callback
    return registered


def _make_update(bot: Bot, update_id: int, user_id: int, text: str) -> Update:
    command = text.split(maxsplit=1)[0]
    message = Message(
        message_id=update_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=user_id, type="private"),
        from_user=User(id=user_id, is_bot=False, first_name="Test"),
        text=text,
        entities=[
            MessageEntity(
                type="bot_command",
                offset=0,
                length=len(command),
            )
        ],
    ).as_(bot)
    return Update(update_id=update_id, message=message).as_(bot)


def _make_callback_update(bot: Bot, update_id: int, user_id: int, data: str) -> Update:
    message = Message(
        message_id=update_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=user_id, type="private"),
        from_user=User(id=user_id, is_bot=False, first_name="Test"),
        text="Autopost regions",
    ).as_(bot)
    callback = CallbackQuery(
        id=str(update_id),
        from_user=User(id=user_id, is_bot=False, first_name="Test"),
        chat_instance="test-chat",
        message=message,
        data=data,
    ).as_(bot)
    return Update(update_id=update_id, callback_query=callback).as_(bot)


class AutopostCommandMenuTests(unittest.TestCase):
    def test_default_menu_has_no_autopost_and_admins_have_scoped_menus(self):
        async def scenario():
            bot = SimpleNamespace(set_my_commands=AsyncMock())
            await configure_bot_commands(bot, admin_ids=[101, 202])
            return bot

        bot = asyncio.run(scenario())
        self.assertEqual(bot.set_my_commands.await_count, 3)
        default_commands, default_scope = (
            bot.set_my_commands.await_args_list[0].args[0],
            bot.set_my_commands.await_args_list[0].kwargs["scope"],
        )
        self.assertIsInstance(default_scope, BotCommandScopeDefault)
        self.assertEqual(
            [command.command for command in default_commands],
            [
                "start",
                "graph",
                "notify_on",
                "notify_off",
                "notify_test",
                "quiet",
                "status",
                "help",
            ],
        )
        for call, admin_id in zip(bot.set_my_commands.await_args_list[1:], [101, 202]):
            commands = call.args[0]
            scope = call.kwargs["scope"]
            command_names = {command.command for command in commands}
            expected_commands = set(AUTOPOST_COMMAND_HANDLERS)
            if admin_id != 101:
                expected_commands.discard("autopost_delivery_test")
                expected_commands.discard("autopost_enable_live")
            self.assertIsInstance(scope, BotCommandScopeChat)
            self.assertEqual(scope.chat_id, admin_id)
            self.assertTrue(expected_commands.issubset(command_names))
            self.assertIn("autopost", command_names)
            self.assertIn("start", command_names)
        owner_commands = {
            command.command for command in bot.set_my_commands.await_args_list[1].args[0]
        }
        other_admin_commands = {
            command.command for command in bot.set_my_commands.await_args_list[2].args[0]
        }
        self.assertIn("autopost_delivery_test", owner_commands)
        self.assertIn("autopost_enable_live", owner_commands)
        self.assertNotIn("autopost_delivery_test", other_admin_commands)
        self.assertNotIn("autopost_enable_live", other_admin_commands)

    def test_menu_api_errors_are_logged_and_do_not_escape_startup(self):
        async def scenario():
            bot = SimpleNamespace(set_my_commands=AsyncMock(side_effect=RuntimeError("offline")))
            with patch("bot.main.logging.getLogger") as get_logger:
                logger = get_logger.return_value
                await configure_bot_commands(bot, admin_ids=[101, 202])
                return bot, logger

        bot, logger = asyncio.run(scenario())
        self.assertEqual(bot.set_my_commands.await_count, 3)
        self.assertEqual(logger.exception.call_count, 3)

    def test_admin_scope_is_cleared_when_router_is_unavailable(self):
        async def scenario():
            bot = SimpleNamespace(set_my_commands=AsyncMock())
            await configure_bot_commands(
                bot,
                admin_ids=[8608243726],
                autopost_available=False,
            )
            return bot

        bot = asyncio.run(scenario())
        admin_commands = {
            command.command
            for command in bot.set_my_commands.await_args_list[1].args[0]
        }
        self.assertFalse(any(command.startswith("autopost") for command in admin_commands))


class AutopostStartupTests(unittest.TestCase):
    def test_autopost_uses_only_the_primary_database_url(self):
        environment = {
            "DATABASE_URL": "postgresql://shared-database",
            "AUTOPOST_DATABASE_URL": "postgresql://legacy-autopost",
            "AUTOPOST_READ_DATABASE_URL": "postgresql://legacy-reader",
        }
        with (
            patch.dict("os.environ", environment, clear=True),
            patch("autopost.config.load_dotenv"),
        ):
            config = load_autopost_config()
        self.assertEqual(config.database_url, "postgresql://shared-database")

    def test_autopost_requires_database_url_without_legacy_fallback(self):
        environment = {
            "DATABASE_URL": "",
            "AUTOPOST_DATABASE_URL": "postgresql://legacy-autopost",
            "AUTOPOST_READ_DATABASE_URL": "postgresql://legacy-reader",
        }
        with (
            patch.dict("os.environ", environment, clear=True),
            patch("autopost.config.load_dotenv"),
        ):
            with self.assertRaisesRegex(RuntimeError, "DATABASE_URL is required"):
                load_autopost_config()

    def test_procfile_starts_only_one_long_polling_bot_process(self):
        procfile = Path(__file__).resolve().parents[1] / "Procfile"
        process_definitions = [
            line.strip()
            for line in procfile.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(process_definitions, ["web: python bot/main.py"])

    def test_router_initializes_autopost_and_reader_with_the_primary_pool(self):
        async def scenario():
            bot = Bot(token="123456:ABCdefghijklmnopqrstuvwxyz0123456789")
            dispatcher = Dispatcher()
            shared_pool = object()
            primary_database = SimpleNamespace(pool=shared_pool)
            database = AsyncMock()
            reader = AsyncMock()
            service = AsyncMock()
            with (
                patch(
                    "autopost.database.AutopostDatabase",
                    return_value=database,
                ) as database_class,
                patch(
                    "autopost.reader.ReadOnlySnapshotReader",
                    return_value=reader,
                ) as reader_class,
                patch("autopost.service.AutopostService", return_value=service),
            ):
                result = await initialize_autopost(
                    dispatcher,
                    bot,
                    primary_database=primary_database,
                )
            await bot.session.close()
            return (
                result,
                database,
                shared_pool,
                reader,
                dispatcher,
                database_class,
                reader_class,
            )

        (
            (database, reader, router),
            database_mock,
            shared_pool,
            reader_mock,
            dispatcher,
            database_class,
            reader_class,
        ) = asyncio.run(scenario())
        self.assertIs(database, database_mock)
        self.assertIs(reader, reader_mock)
        self.assertIsNotNone(router)
        self.assertIn(router, dispatcher.sub_routers)
        database_class.assert_called_once_with(pool=shared_pool)
        reader_class.assert_called_once_with(pool=shared_pool)
        database_mock.open.assert_awaited_once()
        reader_mock.open.assert_awaited_once()

    def test_missing_shared_pool_reports_clear_configuration_error(self):
        class UninitializedDatabase:
            @property
            def pool(self):
                raise RuntimeError("Database pool is not initialized. Call init() first.")

        async def scenario():
            bot = Bot(token="123456:ABCdefghijklmnopqrstuvwxyz0123456789")
            with (
                patch("autopost.database.AutopostDatabase") as database_class,
                patch("autopost.reader.ReadOnlySnapshotReader") as reader_class,
                patch("bot.main.logging.getLogger") as get_logger,
            ):
                result = await initialize_autopost(
                    Dispatcher(),
                    bot,
                    primary_database=UninitializedDatabase(),
                )
                logger = get_logger.return_value
            await bot.session.close()
            return result, database_class, reader_class, logger

        result, database_class, reader_class, logger = asyncio.run(scenario())
        self.assertEqual(result, (None, None, None))
        database_class.assert_not_called()
        reader_class.assert_not_called()
        self.assertIn("primary PostgreSQL pool is unavailable", logger.error.call_args.args[0])

    def test_database_initialization_failure_is_logged_without_dsn(self):
        async def scenario():
            bot = Bot(token="123456:ABCdefghijklmnopqrstuvwxyz0123456789")
            dispatcher = Dispatcher()
            database = AsyncMock()
            shared_pool = object()
            database.pool = shared_pool
            database.open.side_effect = RuntimeError(
                "connection refused for postgresql://secret"
            )
            reader = AsyncMock()
            with (
                patch("autopost.database.AutopostDatabase", return_value=database),
                patch("autopost.reader.ReadOnlySnapshotReader", return_value=reader),
                patch("bot.main.logging.getLogger") as get_logger,
            ):
                result = await initialize_autopost(
                    dispatcher,
                    bot,
                    primary_database=database,
                )
                logger = get_logger.return_value
            await bot.session.close()
            return result, database, reader, dispatcher, logger

        result, database, reader, dispatcher, logger = asyncio.run(scenario())
        self.assertEqual(result, (None, None, None))
        database.open.assert_awaited_once()
        reader.open.assert_not_awaited()
        reader.close.assert_awaited_once()
        database.close.assert_awaited_once()
        self.assertEqual(dispatcher.sub_routers, [])
        self.assertIn("RuntimeError", logger.error.call_args.args[2])
        self.assertNotIn("postgresql://secret", str(logger.error.call_args.args))
        self.assertNotIn("connection refused", str(logger.error.call_args.args))

    def test_reader_initialization_failure_closes_open_database_and_reader(self):
        async def scenario():
            dispatcher = Dispatcher()
            database = AsyncMock()
            database.pool = object()
            reader = AsyncMock()
            reader.open.side_effect = RuntimeError("read pool refused connection")
            bot = Bot(token="123456:ABCdefghijklmnopqrstuvwxyz0123456789")
            with (
                patch("autopost.database.AutopostDatabase", return_value=database),
                patch("autopost.reader.ReadOnlySnapshotReader", return_value=reader),
                patch("bot.main.logging.getLogger") as get_logger,
            ):
                result = await initialize_autopost(
                    dispatcher,
                    bot,
                    primary_database=database,
                )
                logger = get_logger.return_value
            await bot.session.close()
            return result, database, reader, dispatcher, logger

        result, database, reader, dispatcher, logger = asyncio.run(scenario())
        self.assertEqual(result, (None, None, None))
        database.open.assert_awaited_once()
        reader.open.assert_awaited_once()
        reader.close.assert_awaited_once()
        database.close.assert_awaited_once()
        self.assertEqual(dispatcher.sub_routers, [])
        self.assertIn("RuntimeError", logger.error.call_args.args[2])
        self.assertNotIn("read pool refused connection", str(logger.error.call_args.args))
        self.assertNotIn("postgresql://", str(logger.error.call_args.args))

    def test_failure_after_both_databases_open_closes_both_resources(self):
        async def scenario():
            dispatcher = Dispatcher()
            database = AsyncMock()
            database.pool = object()
            reader = AsyncMock()
            bot = Bot(token="123456:ABCdefghijklmnopqrstuvwxyz0123456789")
            with (
                patch("autopost.database.AutopostDatabase", return_value=database),
                patch("autopost.reader.ReadOnlySnapshotReader", return_value=reader),
                patch("autopost.service.AutopostService", return_value=AsyncMock()),
                patch(
                    "bot.main.register_autopost_router",
                    side_effect=RuntimeError("router wiring failed"),
                ),
                patch("bot.main.logging.getLogger") as get_logger,
            ):
                result = await initialize_autopost(
                    dispatcher,
                    bot,
                    primary_database=database,
                )
                logger = get_logger.return_value
            await bot.session.close()
            return result, database, reader, dispatcher, logger

        result, database, reader, dispatcher, logger = asyncio.run(scenario())
        self.assertEqual(result, (None, None, None))
        database.open.assert_awaited_once()
        reader.open.assert_awaited_once()
        reader.close.assert_awaited_once()
        database.close.assert_awaited_once()
        self.assertEqual(dispatcher.sub_routers, [])
        self.assertIn("RuntimeError", logger.error.call_args.args[2])
        self.assertNotIn("router wiring failed", str(logger.error.call_args.args))


class AutopostCommandRoutingTests(unittest.TestCase):
    def setUp(self):
        self.service, self.database = _admin_services()
        self.router = get_router(service=self.service, database=self.database)

    def test_required_commands_are_mapped_to_registered_handlers(self):
        actual = _command_map(self.router)
        for command, handler_name in AUTOPOST_COMMAND_HANDLERS.items():
            with self.subTest(command=command):
                self.assertIn(command, actual)
                self.assertEqual(actual[command].__name__, handler_name)

    def test_registered_commands_execute_for_admin_without_external_telegram_api(self):
        async def scenario():
            bot = Bot(token="123456:ABCdefghijklmnopqrstuvwxyz0123456789")
            dispatcher = create_dispatcher(db=self.database, parser=AsyncMock())
            register_autopost_router(
                dispatcher,
                service=self.service,
                database=self.database,
            )
            for update_id, command in enumerate(AUTOPOST_COMMAND_HANDLERS, start=1):
                await dispatcher.feed_update(
                    bot,
                    _make_update(bot, update_id, 8608243726, f"/{command}"),
                )
            await bot.session.close()
            return bot, dispatcher

        with patch.object(Bot, "__call__", new_callable=AsyncMock) as telegram_api:
            bot, dispatcher = asyncio.run(scenario())
        autopost_router = dispatcher.sub_routers[-1]
        self.assertEqual(autopost_router.name, "autopost")
        self.assertEqual(telegram_api.await_count, len(AUTOPOST_COMMAND_HANDLERS))
        self.service.coverage_diagnostic.assert_awaited_once()
        self.service.preview.assert_awaited_once()
        self.service.test_publish.assert_awaited_once()
        self.service.delivery_smoke_test.assert_awaited_once()
        self.database.set_scheduler.assert_any_await(live_enabled=False)
        self.database.set_scheduler.assert_any_await(paused=True)
        self.database.set_scheduler.assert_any_await(paused=False)
        self.database.set_scheduler.assert_any_await(enabled=True, live_enabled=False)
        self.database.set_scheduler.assert_any_await(enabled=False, live_enabled=False)
        self.database.create_live_confirmation.assert_awaited_once()

    def test_coverage_command_report_explains_manifest_and_snapshot_gaps(self):
        report = _coverage_diagnostic(
            self.service.coverage.return_value,
            ReaderDiagnostics(True, True, True, True),
        )
        self.assertIn("Coverage — Черкаська область", report)
        self.assertIn("Період документів: 01.10.2026–01.04.2027", report)
        self.assertIn("DB-конфігурація: доступна", report)
        self.assertIn("READ ONLY транзакція: працює", report)
        self.assertIn("Snapshot-записів: 0", report)
        self.assertIn("Унікальних snapshot-груп: 0", report)
        self.assertIn("Очікуваних Manifest-груп: 12", report)
        self.assertIn("1.1: відсутній", report)
        self.assertIn("[COVERAGE_MISSING_GROUPS] cherkaska-oblast:1.1", report)
        self.assertIn("Preview/Test через Coverage: заблоковано", report)

    def test_coverage_report_does_not_claim_snapshot_checks_when_reader_is_unavailable(self):
        report = _coverage_diagnostic(
            None,
            ReaderDiagnostics(False, False, False, False, "DATABASE_CONFIG_MISSING"),
        )
        self.assertIn("DB-конфігурація: відсутня", report)
        self.assertIn("Код діагностики БД: DATABASE_CONFIG_MISSING", report)
        self.assertIn("Snapshot Coverage не виконано", report)
        self.assertIn("Preview/Test через Coverage: заблоковано", report)
        self.assertNotIn("Групи (snapshot", report)

    def test_inline_test_button_uses_the_same_service_test_path(self):
        async def scenario():
            bot = Bot(token="123456:ABCdefghijklmnopqrstuvwxyz0123456789")
            dispatcher = create_dispatcher(db=self.database, parser=AsyncMock())
            register_autopost_router(
                dispatcher,
                service=self.service,
                database=self.database,
            )
            await dispatcher.feed_update(
                bot,
                _make_callback_update(bot, 1, 8608243726, "autopost:test"),
            )
            await bot.session.close()

        with patch.object(Bot, "__call__", new_callable=AsyncMock):
            asyncio.run(scenario())
        self.service.test_publish.assert_awaited_once()

    def test_inline_status_button_reads_current_scheduler_and_channel_state(self):
        async def scenario():
            bot = Bot(token="123456:ABCdefghijklmnopqrstuvwxyz0123456789")
            dispatcher = create_dispatcher(db=self.database, parser=AsyncMock())
            register_autopost_router(
                dispatcher,
                service=self.service,
                database=self.database,
            )
            await dispatcher.feed_update(
                bot,
                _make_callback_update(bot, 1, 8608243726, "autopost:status"),
            )
            await bot.session.close()

        with patch.object(Bot, "__call__", new_callable=AsyncMock):
            asyncio.run(scenario())
        self.database.get_scheduler.assert_awaited_once()
        self.database.get_channel.assert_awaited_once()
        self.database.history.assert_awaited_once_with(5)

    def test_non_admin_cannot_run_commands_by_typing_them(self):
        async def scenario():
            bot = Bot(token="123456:ABCdefghijklmnopqrstuvwxyz0123456789")
            dispatcher = create_dispatcher(db=self.database, parser=AsyncMock())
            register_autopost_router(
                dispatcher,
                service=self.service,
                database=self.database,
            )
            for update_id, command in enumerate(AUTOPOST_COMMAND_HANDLERS, start=1):
                await dispatcher.feed_update(
                    bot,
                    _make_update(bot, update_id, 999, f"/{command}"),
                )
            await bot.session.close()
            return None

        with (
            patch("autopost.admin.ADMINS", [8608243726]),
            patch.object(Bot, "__call__", new_callable=AsyncMock) as telegram_api,
        ):
            asyncio.run(scenario())
        telegram_api.assert_not_awaited()
        self.service.preview.assert_not_awaited()
        self.service.test_publish.assert_not_awaited()
        self.service.delivery_smoke_test.assert_not_awaited()
        self.database.set_scheduler.assert_not_awaited()
        self.database.set_channel.assert_not_awaited()
        self.database.set_regions.assert_not_awaited()

    def test_non_admin_cannot_change_region_selection_with_inline_button(self):
        async def scenario():
            bot = Bot(token="123456:ABCdefghijklmnopqrstuvwxyz0123456789")
            dispatcher = create_dispatcher(db=self.database, parser=AsyncMock())
            register_autopost_router(
                dispatcher,
                service=self.service,
                database=self.database,
            )
            await dispatcher.feed_update(
                bot,
                _make_callback_update(
                    bot,
                    1,
                    999,
                    "autopost:regions_toggle:cherkaska-oblast",
                ),
            )
            await bot.session.close()

        with (
            patch("autopost.admin.ADMINS", [8608243726]),
            patch.object(Bot, "__call__", new_callable=AsyncMock),
        ):
            asyncio.run(scenario())
        self.database.get_regions.assert_not_awaited()
        self.database.set_regions.assert_not_awaited()

    def test_region_selection_requires_confirmation_before_persisting(self):
        async def scenario():
            bot = Bot(token="123456:ABCdefghijklmnopqrstuvwxyz0123456789")
            dispatcher = create_dispatcher(db=self.database, parser=AsyncMock())
            register_autopost_router(
                dispatcher,
                service=self.service,
                database=self.database,
            )
            await dispatcher.feed_update(
                bot,
                _make_update(bot, 1, 8608243726, "/autopost_regions"),
            )
            for update_id, data in enumerate(
                (
                    "autopost:regions_toggle:cherkaska-oblast",
                    "autopost:regions_review",
                    "autopost:regions_save",
                ),
                start=2,
            ):
                await dispatcher.feed_update(
                    bot,
                    _make_callback_update(bot, update_id, 8608243726, data),
                )
            await bot.session.close()

        with patch.object(Bot, "__call__", new_callable=AsyncMock):
            asyncio.run(scenario())
        self.database.set_regions.assert_awaited_once_with(("cherkaska-oblast",))

    def test_handler_database_errors_are_logged_and_return_a_visible_error(self):
        async def scenario():
            self.database.get_scheduler.side_effect = RuntimeError("secret connection detail")
            bot = Bot(token="123456:ABCdefghijklmnopqrstuvwxyz0123456789")
            dispatcher = create_dispatcher(db=self.database, parser=AsyncMock())
            register_autopost_router(
                dispatcher,
                service=self.service,
                database=self.database,
            )
            await dispatcher.feed_update(
                bot,
                _make_update(bot, 1, 8608243726, "/autopost_status"),
            )
            await bot.session.close()

        with (
            patch.object(Bot, "__call__", new_callable=AsyncMock) as telegram_api,
            patch("autopost.admin.logger.error") as log_error,
        ):
            asyncio.run(scenario())
        telegram_api.assert_awaited_once()
        self.assertIn("Autopost: команда не виконана", telegram_api.await_args.args[0].text)
        self.assertIn("RuntimeError", str(log_error.call_args))
        self.assertNotIn("secret connection detail", str(log_error.call_args))

    def test_configured_telegram_admin_id_is_authorized(self):
        self.assertEqual(ADMINS, [8608243726])
        self.assertIn("autopost_status", _command_map(self.router))

    def test_admin_command_and_autopost_routes_do_not_conflict(self):
        async def scenario():
            self.database.get_bot_stats.return_value = {
                "total": 10,
                "new_today": 1,
                "active_24h": 4,
            }
            bot = Bot(token="123456:ABCdefghijklmnopqrstuvwxyz0123456789")
            dispatcher = create_dispatcher(db=self.database, parser=AsyncMock())
            register_autopost_router(
                dispatcher,
                service=self.service,
                database=self.database,
            )
            await dispatcher.feed_update(bot, _make_update(bot, 1, 101, "/admin"))
            await bot.session.close()
            return dispatcher

        with (
            patch("handlers.admin.ADMINS", [101]),
            patch("autopost.admin.ADMINS", [101]),
            patch.object(Bot, "__call__", new_callable=AsyncMock) as telegram_api,
        ):
            asyncio.run(scenario())
        self.database.get_bot_stats.assert_awaited_once()
        telegram_api.assert_awaited_once()
        self.assertIn("Статистика бота", telegram_api.await_args.args[0].text)

    def test_live_activation_entry_points_remain_owner_only(self):
        async def scenario():
            owner_message = SimpleNamespace(
                from_user=SimpleNamespace(id=202),
                answer=AsyncMock(),
            )
            enable_handler = next(
                handler.callback
                for handler in self.router.message.handlers
                if handler.callback.__name__ == "enable_live"
            )
            await enable_handler(owner_message)

            callback = SimpleNamespace(
                from_user=SimpleNamespace(id=202),
                data="autopost:enable_live",
                answer=AsyncMock(),
            )
            callback_handler = self.router.callback_query.handlers[0].callback
            await callback_handler(callback)
            return owner_message, callback

        with patch("autopost.admin.ADMINS", [101, 202]):
            owner_message, callback = asyncio.run(scenario())
        self.database.create_live_confirmation.assert_not_awaited()
        callback.answer.assert_awaited_once_with("Доступ лише власнику.", show_alert=True)
        owner_message.answer.assert_not_awaited()

    def test_delivery_test_remains_owner_only(self):
        async def scenario():
            bot = Bot(token="123456:ABCdefghijklmnopqrstuvwxyz0123456789")
            dispatcher = create_dispatcher(db=self.database, parser=AsyncMock())
            register_autopost_router(dispatcher, service=self.service, database=self.database)
            await dispatcher.feed_update(
                bot,
                _make_update(bot, 1, 202, "/autopost_delivery_test"),
            )
            await bot.session.close()
            return None

        with (
            patch("autopost.admin.ADMINS", [101, 202]),
            patch.object(Bot, "__call__", new_callable=AsyncMock) as telegram_api,
        ):
            asyncio.run(scenario())
        self.service.delivery_smoke_test.assert_not_awaited()
        telegram_api.assert_not_awaited()


class ExistingAdminCommandTests(unittest.TestCase):
    def test_admin_router_keeps_admin_command_handler(self):
        database = AsyncMock()
        router = get_admin_router(database)
        self.assertIn(
            "admin_stats",
            {handler.callback.__name__ for handler in router.message.handlers},
        )

