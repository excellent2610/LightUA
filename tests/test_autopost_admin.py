from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.filters import Command
from aiogram.types import (
    BotCommandScopeChat,
    BotCommandScopeDefault,
    Chat,
    Message,
    MessageEntity,
    Update,
    User,
)

from autopost.admin import get_router
from bot.dispatcher import create_dispatcher
from bot.main import configure_bot_commands, register_autopost_router
from handlers.admin import get_router as get_admin_router


AUTOPOST_COMMAND_HANDLERS = {
    "autopost_status": "status",
    "autopost_settings": "settings",
    "autopost_coverage": "coverage",
    "autopost_channel": "channel_command",
    "autopost_preview": "preview",
    "autopost_test": "test_post",
    "autopost_test_history": "test_history",
    "autopost_delivery_test": "delivery_test",
    "autopost_uncertain": "uncertain",
    "autopost_schedule": "schedule_status",
    "autopost_history": "history",
    "autopost_disable_live": "disable_live",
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
    service = AsyncMock()
    service.preview.return_value = SimpleNamespace(
        ok=False,
        issues=[SimpleNamespace(code="COVERAGE_MANIFEST_NOT_VERIFIED")],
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
        self.assertNotIn("autopost_delivery_test", other_admin_commands)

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
                    _make_update(bot, update_id, 101, f"/{command}"),
                )
            await bot.session.close()
            return bot, dispatcher

        with (
            patch("autopost.admin.ADMINS", [101, 202]),
            patch.object(Bot, "__call__", new_callable=AsyncMock) as telegram_api,
        ):
            bot, dispatcher = asyncio.run(scenario())
        autopost_router = dispatcher.sub_routers[-1]
        self.assertEqual(autopost_router.name, "autopost")
        self.assertEqual(telegram_api.await_count, len(AUTOPOST_COMMAND_HANDLERS))
        self.service.preview.assert_awaited_once()
        self.service.test_publish.assert_awaited_once()
        self.service.delivery_smoke_test.assert_awaited_once()
        self.database.set_scheduler.assert_awaited_once_with(live_enabled=False)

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
            patch("autopost.admin.ADMINS", [101, 202]),
            patch.object(Bot, "__call__", new_callable=AsyncMock) as telegram_api,
        ):
            asyncio.run(scenario())
        telegram_api.assert_not_awaited()
        self.service.preview.assert_not_awaited()
        self.service.test_publish.assert_not_awaited()
        self.service.delivery_smoke_test.assert_not_awaited()
        self.database.set_scheduler.assert_not_awaited()
        self.database.set_channel.assert_not_awaited()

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

