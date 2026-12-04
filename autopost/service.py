from __future__ import annotations

import hashlib
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import Chat

from autopost.database import AutopostDatabase, DELIVERY_SMOKE_CONTENT_KEY
from autopost.generator import generate_post
from autopost.manifest import COVERAGE_MANIFEST_VERIFIED
from autopost.reader import ReadOnlySnapshotReader

DELIVERY_TEST_MESSAGE = (
    "🧪 LIGHTUA AUTOPOST — DELIVERY TEST\n\n"
    "Це технічне тестове повідомлення.\n\n"
    "Перевірка Telegram delivery успішна.\n"
    "Бойову публікацію не виконано."
)
TEST_CHANNEL_USERNAME = "@teesstt123"


class AutopostService:
    def __init__(
        self,
        *,
        bot: Bot,
        reader: ReadOnlySnapshotReader,
        database: AutopostDatabase,
    ) -> None:
        self.bot = bot
        self.reader = reader
        self.database = database

    async def preview(self) -> object:
        region_slugs = await self.database.get_regions()
        snapshots = await self.reader.read_snapshots(region_slugs=region_slugs)
        return generate_post(
            snapshots,
            checked_at=datetime.now(ZoneInfo("Europe/Kyiv")),
            manifest_verified=COVERAGE_MANIFEST_VERIFIED,
            region_slugs=region_slugs,
        )

    async def validate_channel(self, channel_id: int) -> tuple[bool, str | None, str | None]:
        try:
            chat: Chat = await self.bot.get_chat(channel_id)
            me = await self.bot.get_me()
            member = await self.bot.get_chat_member(chat.id, me.id)
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            return False, "CHANNEL_NOT_ACCESSIBLE", str(exc)
        except Exception as exc:
            return False, "CHANNEL_NOT_ACCESSIBLE", str(exc)

        if chat.type not in {"channel", "supergroup"}:
            return False, "CHANNEL_NOT_ACCESSIBLE", "Ціль має бути каналом або супергрупою."
        if getattr(member, "status", None) not in {"creator", "administrator"}:
            return False, "BOT_NOT_ADMIN", "Бот не є адміністратором каналу."
        if getattr(member, "status", None) == "administrator" and not getattr(member, "can_post_messages", True):
            return False, "BOT_CANNOT_POST", "Бот не має права публікувати повідомлення."
        return True, chat.title, getattr(chat, "username", None)

    async def set_channel(self, channel_id: int) -> tuple[bool, str, dict | None]:
        valid, title_or_code, username = await self.validate_channel(channel_id)
        if not valid:
            return False, title_or_code or "CHANNEL_NOT_ACCESSIBLE", None
        await self.database.set_channel(channel_id, title_or_code, username)
        channel = await self.database.get_channel()
        return True, "CHANNEL_UPDATED", channel

    async def _test_channel_guard(self, channel_id: int) -> tuple[bool, str]:
        try:
            target = await self.bot.get_chat(TEST_CHANNEL_USERNAME)
        except Exception as exc:
            return False, f"TEST_CHANNEL_GUARD_FAILED:{type(exc).__name__}"
        if target.type != "channel" or target.id != channel_id:
            return False, "TEST_CHANNEL_NOT_ALLOWED"
        return True, "TEST_CHANNEL_ALLOWED"

    async def _record_test_failure(
        self,
        *,
        channel_id: int,
        content_key: str | None,
        content_hash: str,
        schedule_date: datetime | None,
        error_code: str,
        detail: str,
        status: str = "FAILED",
    ) -> None:
        attempt_id = await self.database.create_attempt(
            mode="TEST",
            channel_id=channel_id,
            content_key=content_key,
            content_hash=content_hash,
            schedule_date=schedule_date,
        )
        await self.database.record_test_prepared(
            attempt_id=attempt_id,
            channel_id=channel_id,
            content_key=content_key,
        )
        await self.database.mark_attempt_failed(
            attempt_id,
            status=status,
            error_code=error_code,
            detail=detail,
        )

    async def test_publish(self) -> tuple[bool, str, dict | None]:
        result = await self.preview()
        channel = await self.database.get_channel()
        channel_id = int(channel["channel_id"]) if channel else 0
        text = getattr(result, "text", "") or ""
        content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        content_key = getattr(result, "content_key", None)
        checked_at = getattr(result, "checked_at", None)

        if not getattr(result, "ok", False):
            codes = ",".join(issue.code for issue in getattr(result, "issues", ()))
            await self.database.add_error(codes, "Autopost Test blocked by coverage", None)
            await self._record_test_failure(
                channel_id=channel_id,
                content_key=None,
                content_hash=hashlib.sha256(b"").hexdigest(),
                schedule_date=None,
                error_code=codes or "AUTPOST_TEST_BLOCKED",
                detail="Test blocked before Telegram delivery",
            )
            return False, codes or "AUTPOST_TEST_BLOCKED", None

        if not channel:
            await self._record_test_failure(
                channel_id=0,
                content_key=content_key,
                content_hash=content_hash,
                schedule_date=checked_at,
                error_code="CHANNEL_NOT_CONFIGURED",
                detail="Test target channel is not configured",
            )
            return False, "CHANNEL_NOT_CONFIGURED", None

        if not isinstance(content_key, str) or not content_key:
            await self._record_test_failure(
                channel_id=channel_id,
                content_key=None,
                content_hash=content_hash,
                schedule_date=checked_at,
                error_code="TEST_CONTENT_KEY_MISSING",
                detail="Test content has no stable deduplication key",
            )
            return False, "TEST_CONTENT_KEY_MISSING", None

        channel_id = int(channel["channel_id"])
        valid, channel_code, _ = await self.validate_channel(channel_id)
        if not valid:
            code = channel_code or "CHANNEL_NOT_ACCESSIBLE"
            await self._record_test_failure(
                channel_id=channel_id,
                content_key=content_key,
                content_hash=content_hash,
                schedule_date=checked_at,
                error_code=code,
                detail="Telegram channel validation failed before delivery",
            )
            return False, code, None

        attempt_id = await self.database.reserve_test_attempt(
            channel_id=channel_id,
            content_key=content_key,
            content_hash=content_hash,
            schedule_date=checked_at,
        )
        if attempt_id is None:
            return False, "TEST_DUPLICATE_BLOCKED", None

        allowed, guard_code = await self._test_channel_guard(channel_id)
        if not allowed:
            await self.database.mark_attempt_failed(
                attempt_id,
                status="FAILED",
                error_code=guard_code,
                detail="Test target channel did not match the fixed allowlist",
            )
            return False, guard_code, None

        try:
            message = await self.bot.send_message(
                chat_id=channel_id,
                text=text,
                parse_mode="HTML",
            )
        except Exception as exc:
            await self.database.mark_attempt_failed(
                attempt_id,
                status="UNCERTAIN",
                error_code="PUBLICATION_UNCERTAIN",
                detail=type(exc).__name__,
            )
            return False, "PUBLICATION_UNCERTAIN", None

        await self.database.mark_attempt_sent(
            attempt_id=attempt_id,
            mode="TEST",
            channel_id=channel_id,
            message_id=message.message_id,
            content_key=content_key,
            content_hash=content_hash,
            schedule_date=checked_at,
        )
        return True, "TEST_SENT", {"channel_id": channel_id, "message_id": message.message_id}

    async def delivery_smoke_test(self) -> tuple[bool, str, dict | None]:
        """Send a fixed technical message without reading schedules or touching Live state."""
        channel = await self.database.get_channel()
        channel_id = int(channel["channel_id"]) if channel else 0
        content_hash = hashlib.sha256(DELIVERY_TEST_MESSAGE.encode("utf-8")).hexdigest()
        attempt_id = await self.database.reserve_test_attempt(
            channel_id=channel_id,
            content_key=DELIVERY_SMOKE_CONTENT_KEY,
            content_hash=content_hash,
            schedule_date=None,
        )
        if attempt_id is None:
            return False, "DELIVERY_TEST_DUPLICATE_BLOCKED", None

        if channel is None:
            await self.database.mark_attempt_failed(
                attempt_id,
                status="FAILED",
                error_code="CHANNEL_NOT_CONFIGURED",
                detail="Delivery smoke test has no target channel",
            )
            return False, "CHANNEL_NOT_CONFIGURED", None

        # Capture the target once; later settings changes cannot redirect this attempt.
        valid, error_code, _ = await self.validate_channel(channel_id)
        if not valid:
            code = error_code or "CHANNEL_NOT_ACCESSIBLE"
            await self.database.mark_attempt_failed(
                attempt_id,
                status="FAILED",
                error_code=code,
                detail="Delivery smoke test channel validation failed",
            )
            return False, code, None

        allowed, guard_code = await self._test_channel_guard(channel_id)
        if not allowed:
            await self.database.mark_attempt_failed(
                attempt_id,
                status="FAILED",
                error_code=guard_code,
                detail="Delivery smoke test target did not match the fixed allowlist",
            )
            return False, guard_code, None

        try:
            message = await self.bot.send_message(
                chat_id=channel_id,
                text=DELIVERY_TEST_MESSAGE,
            )
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            await self.database.mark_attempt_failed(
                attempt_id,
                status="FAILED",
                error_code="TELEGRAM_SEND_FAILED",
                detail=type(exc).__name__,
            )
            return False, "TELEGRAM_SEND_FAILED", None
        except Exception as exc:
            await self.database.mark_attempt_failed(
                attempt_id,
                status="UNCERTAIN",
                error_code="PUBLICATION_UNCERTAIN",
                detail=type(exc).__name__,
            )
            return False, "PUBLICATION_UNCERTAIN", None

        await self.database.mark_attempt_sent(
            attempt_id=attempt_id,
            mode="TEST",
            channel_id=channel_id,
            message_id=message.message_id,
            content_key=DELIVERY_SMOKE_CONTENT_KEY,
            content_hash=content_hash,
            schedule_date=None,
        )
        return True, "DELIVERY_TEST_SENT", {
            "channel_id": channel_id,
            "message_id": message.message_id,
        }
