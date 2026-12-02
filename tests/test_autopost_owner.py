from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot.config import _parse_owner_id, _read_owner_id
from db.models import AUTOPOST_REGION_PROFILES, AutopostConfig
from handlers.autopost import (
    AutopostStates,
    _panel_keyboard,
    _verify_channel,
    get_router,
)
from services.autopost import is_owner


class AutopostOwnerTests(unittest.TestCase):
    def test_owner_id_requires_positive_ascii_integer_within_bigint_range(self):
        self.assertEqual(_parse_owner_id("42"), 42)
        for value in (None, "", "0", "-1", "+1", "1.0", "１２３", "9223372036854775808"):
            with self.subTest(value=value):
                self.assertIsNone(_parse_owner_id(value))

    def test_missing_or_invalid_configured_owner_denies_access(self):
        for value in (None, "", "not-an-id", "0"):
            with self.subTest(value=value):
                if value is None:
                    patcher = patch("os.getenv", return_value="")
                else:
                    patcher = patch("os.getenv", return_value=value)
                with patcher:
                    self.assertIsNone(_read_owner_id())
                self.assertFalse(is_owner(42, None))

    def test_only_exact_owner_id_is_authorized(self):
        self.assertTrue(is_owner(42, 42))
        self.assertFalse(is_owner(41, 42))
        self.assertFalse(is_owner(None, 42))
        self.assertFalse(is_owner(42, None))


class AutopostChannelPermissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_unapproved_coverage_still_allows_owner_to_configure_for_preview(self):
        database = SimpleNamespace()
        router = get_router(
            db=database,  # type: ignore[arg-type]
            owner_id=42,
        )
        handler = next(
            item.callback
            for item in router.message.handlers
            if item.callback.__name__ == "channel_username"
        )
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=42),
            text="@examplechannel",
            bot=object(),
            answer=AsyncMock(),
        )
        state = SimpleNamespace(
            update_data=AsyncMock(),
            set_state=AsyncMock(),
            clear=AsyncMock(),
        )

        with (
            patch.dict(AUTOPOST_REGION_PROFILES, {}, clear=True),
            patch(
                "handlers.autopost._verify_channel",
                new=AsyncMock(return_value=(-1001, None)),
            ),
        ):
            await handler(message, state)

        self.assertEqual(state.set_state.await_args.args[0], AutopostStates.waiting_region)
        markup = message.answer.await_args.kwargs["reply_markup"]
        callbacks = {
            button.callback_data
            for row in markup.inline_keyboard
            for button in row
        }
        self.assertIn("autopost:region:cherkaska-oblast", callbacks)
        self.assertIn("expected coverage", message.answer.await_args.args[0])

    async def test_panel_keeps_preview_and_dry_run_available_without_live_coverage(self):
        config = AutopostConfig(
            id=3,
            chat_id=-1001,
            channel_username="@examplechannel",
            region_slug="cherkaska-oblast",
            post_time="07:30",
            enabled=True,
            last_published_fingerprint=None,
            last_published_schedule_date=None,
        )
        scheduler = SimpleNamespace(mode="dry-run")

        with patch.dict(AUTOPOST_REGION_PROFILES, {}, clear=True):
            markup = _panel_keyboard(
                [config],
                has_regions=False,
                scheduler=scheduler,  # type: ignore[arg-type]
            )

        callbacks = {
            button.callback_data
            for row in markup.inline_keyboard
            for button in row
        }
        self.assertIn("autopost:preview:3", callbacks)
        self.assertIn("autopost:dryrun", callbacks)
        self.assertNotIn("autopost:live:request", callbacks)
        self.assertIn("autopost:coverage", callbacks)

    async def test_preview_callback_runs_read_only_preview_for_owner(self):
        config = AutopostConfig(
            id=3,
            chat_id=-1001,
            channel_username="@examplechannel",
            region_slug="cherkaska-oblast",
            post_time="07:30",
            enabled=True,
            last_published_fingerprint=None,
            last_published_schedule_date=None,
        )
        database = SimpleNamespace(
            get_autopost_config=AsyncMock(return_value=config),
        )
        router = get_router(
            db=database,  # type: ignore[arg-type]
            owner_id=42,
        )
        handler = next(
            item.callback
            for item in router.callback_query.handlers
            if item.callback.__name__ == "preview_config"
        )
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=42),
            data="autopost:preview:3",
            message=SimpleNamespace(answer=AsyncMock()),
            answer=AsyncMock(),
        )
        preview_result = SimpleNamespace(
            status="BLOCKED",
            region_slug="cherkaska-oblast",
            coverage_ok=False,
            completeness_ok=None,
            freshness_ok=None,
            provenance_ok=None,
            daily_eligible=None,
            change_eligible=None,
            blockers=(SimpleNamespace(code="no_approved_profiles"),),
            parts=(),
        )

        with patch(
            "services.autopost_preview.AutopostPreviewService"
        ) as preview_factory:
            preview_factory.return_value.preview_config = AsyncMock(
                return_value=preview_result
            )
            await handler(callback)

        database.get_autopost_config.assert_awaited_once_with(3)
        preview_factory.return_value.preview_config.assert_awaited_once_with(
            "cherkaska-oblast",
            config_id=3,
        )
        callback.message.answer.assert_awaited_once()
        self.assertIn(
            "no_approved_profiles",
            callback.message.answer.await_args.args[0],
        )
        callback.answer.assert_awaited_once()

    async def test_non_owner_cannot_request_live_or_read_configurations(self):
        database = SimpleNamespace(list_autopost_configs=AsyncMock())
        scheduler = SimpleNamespace(authorize_live=AsyncMock())
        router = get_router(
            db=database,  # type: ignore[arg-type]
            owner_id=42,
            scheduler=scheduler,  # type: ignore[arg-type]
        )
        handler = next(
            item.callback
            for item in router.callback_query.handlers
            if item.callback.__name__ == "request_live"
        )
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=1),
            message=None,
            answer=AsyncMock(),
        )
        state = SimpleNamespace(set_state=AsyncMock())

        await handler(callback, state)

        callback.answer.assert_awaited_once_with("Недостатньо прав.", show_alert=True)
        database.list_autopost_configs.assert_not_awaited()
        scheduler.authorize_live.assert_not_awaited()

    async def test_bot_must_be_channel_admin_with_post_permission(self):
        class FakeBot:
            async def get_chat(self, username):
                return SimpleNamespace(id=-1001, type="channel")

            async def get_me(self):
                return SimpleNamespace(id=777)

            async def get_chat_member(self, chat_id, user_id):
                return SimpleNamespace(status="administrator", can_post_messages=True)

        chat_id, error = await _verify_channel(FakeBot(), "@examplechannel")
        self.assertEqual(chat_id, -1001)
        self.assertIsNone(error)

    async def test_non_admin_and_no_post_permission_are_rejected(self):
        class FakeBot:
            status = "member"
            can_post = False

            async def get_chat(self, username):
                return SimpleNamespace(id=-1001, type="channel")

            async def get_me(self):
                return SimpleNamespace(id=777)

            async def get_chat_member(self, chat_id, user_id):
                return SimpleNamespace(
                    status=self.status,
                    can_post_messages=self.can_post,
                )

        bot = FakeBot()
        chat_id, error = await _verify_channel(bot, "@examplechannel")
        self.assertIsNone(chat_id)
        self.assertIn("адміністратором", error)

        bot.status = "administrator"
        chat_id, error = await _verify_channel(bot, "@examplechannel")
        self.assertIsNone(chat_id)
        self.assertIn("Публікувати повідомлення", error)


if __name__ == "__main__":
    unittest.main()
