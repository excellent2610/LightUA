from __future__ import annotations

import hashlib
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import Chat

from autopost.database import AutopostDatabase
from autopost.generator import generate_post
from autopost.reader import ReadOnlySnapshotReader

DELIVERY_TEST_MESSAGE = (
    "🧪 LIGHTUA AUTOPOST — DELIVERY TEST\n\n"
    "Це технічне тестове повідомлення.\n\n"
    "Перевірка Telegram delivery успішна.\n"
    "Бойову публікацію не виконано."
)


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
        snapshots = await self.reader.read_snapshots()
        return generate_post(
            snapshots,
            checked_at=datetime.now(ZoneInfo("Europe/Kyiv")),
            manifest_verified=False,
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

    async def test_publish(self) -> tuple[bool, str, dict | None]:
        result = await self.preview()
        channel = await self.database.get_channel()
        channel_id = int(channel["channel_id"]) if channel else 0
        if not getattr(result, "ok", False):
            codes = ",".join(issue.code for issue in getattr(result, "issues", ()))
            await self.database.add_error(codes, "Autopost Test blocked by coverage", None)
            import hashlib
            attempt_id = await self.database.create_attempt(
                mode="TEST",
                channel_id=channel_id,
                content_key=None,
                content_hash=hashlib.sha256(b"").hexdigest(),
                schedule_date=None,
            )
            await self.database.record_test_prepared(
                attempt_id=attempt_id,
                channel_id=channel_id,
                content_key=None,
            )
            await self.database.mark_attempt_failed(
                attempt_id,
                status="FAILED",
                error_code=codes or "AUTPOST_TEST_BLOCKED",
                detail="Test blocked before Telegram delivery",
            )
            return False, codes or "AUTPOST_TEST_BLOCKED", None

        if not channel:
            import hashlib
            attempt_id = await self.database.create_attempt(
                mode="TEST",
                channel_id=0,
                content_key=getattr(result, "content_key", None),
                content_hash=hashlib.sha256((getattr(result, "text", "") or "").encode()).hexdigest(),
                schedule_date=getattr(result, "checked_at", None),
            )
            await self.database.record_test_prepared(
                attempt_id=attempt_id,
                channel_id=0,
                content_key=getattr(result, "content_key", None),
            )
            await self.database.mark_attempt_failed(
                attempt_id,
                status="FAILED",
                error_code="CHANNEL_NOT_CONFIGURED",
                detail="Test target channel is not configured",
            )
            return False, "CHANNEL_NOT_CONFIGURED", None
        channel_id = int(channel["channel_id"])
        valid, channel_code, _ = await self.validate_channel(channel_id)
        if not valid:
            import hashlib
            attempt_id = await self.database.create_attempt(
                mode="TEST",
                channel_id=channel_id,
                content_key=getattr(result, "content_key", None),
                content_hash=hashlib.sha256((getattr(result, "text", "") or "").encode("utf-8")).hexdigest(),
                schedule_date=getattr(result, "checked_at", None),
            )
            await self.database.record_test_prepared(
                attempt_id=attempt_id,
                channel_id=channel_id,
                content_key=getattr(result, "content_key", None),
            )
            code = channel_code or "CHANNEL_NOT_ACCESSIBLE"
            await self.database.mark_attempt_failed(
                attempt_id,
                status="FAILED",
                error_code=code,
                detail="Telegram channel validation failed before delivery",
            )
            return False, code, None

        content_key = getattr(result, "content_key", None) or "preview"
        import hashlib
        content_hash = hashlib.sha256((getattr(result, "text", "") or "").encode("utf-8")).hexdigest()
        attempt_id = await self.database.create_attempt(
            mode="TEST",
            channel_id=channel_id,
            content_key=content_key,
            content_hash=content_hash,
            schedule_date=getattr(result, "checked_at", None),
        )
        await self.database.record_test_prepared(
            attempt_id=attempt_id,
            channel_id=channel_id,
            content_key=content_key,
        )
        if not await self.database.mark_attempt_sending(attempt_id):
            return False, "PUBLICATION_ATTEMPT_FAILED", None
        try:
            message = await self.bot.send_message(
                chat_id=channel_id,
                text=getattr(result, "text", ""),
                parse_mode="HTML",
            )
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            await self.database.mark_attempt_failed(
                attempt_id,
                status="FAILED",
                error_code="TELEGRAM_SEND_FAILED",
                detail=str(exc),
            )
            return False, "TELEGRAM_SEND_FAILED", None
        except Exception as exc:
            await self.database.mark_attempt_failed(
                attempt_id,
                status="UNCERTAIN",
                error_code="PUBLICATION_UNCERTAIN",
                detail=str(exc),
            )
            return False, "PUBLICATION_UNCERTAIN", None

        await self.database.mark_attempt_sent(
            attempt_id=attempt_id,
            mode="TEST",
            channel_id=channel_id,
            message_id=message.message_id,
            content_key=content_key,
            content_hash=content_hash,
            schedule_date=getattr(result, "checked_at", None),
        )
        return True, "TEST_SENT", {"channel_id": channel_id, "message_id": message.message_id}

    async def delivery_smoke_test(self) -> tuple[bool, str, dict | None]:
        """Send a fixed technical message without reading schedules or touching Live state."""
        channel = await self.database.get_channel()
        channel_id = int(channel["channel_id"]) if channel else 0
        attempt_id = await self.database.create_attempt(
            mode="TEST",
            channel_id=channel_id,
            content_key=None,
            content_hash=hashlib.sha256(DELIVERY_TEST_MESSAGE.encode("utf-8")).hexdigest(),
            schedule_date=None,
        )
        await self.database.record_test_prepared(
            attempt_id=attempt_id,
            channel_id=channel_id,
            content_key=None,
        )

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

        if not await self.database.mark_attempt_sending(attempt_id):
            return False, "PUBLICATION_ATTEMPT_FAILED", None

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
            content_key=None,
            content_hash=hashlib.sha256(DELIVERY_TEST_MESSAGE.encode("utf-8")).hexdigest(),
            schedule_date=None,
        )
        return True, "DELIVERY_TEST_SENT", {
            "channel_id": channel_id,
            "message_id": message.message_id,
        }
