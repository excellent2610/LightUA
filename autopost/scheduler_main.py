from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from autopost.database import AutopostDatabase
from autopost.generator import generate_post
from autopost.reader import ReadOnlySnapshotReader


async def run_once(bot: Bot, database: AutopostDatabase, reader: ReadOnlySnapshotReader) -> None:
    scheduler = await database.get_scheduler()
    if scheduler["paused"]:
        return
    if not scheduler["live_enabled"]:
        return
    channel = await database.get_channel()
    if not channel:
        await database.add_error("CHANNEL_NOT_CONFIGURED", "Live scheduler blocked: no target channel")
        return
    snapshots = await reader.read_snapshots()
    result = generate_post(
        snapshots,
        checked_at=datetime.now(ZoneInfo("Europe/Kyiv")),
        manifest_verified=False,
    )
    if not result.ok:
        await database.add_error(
            ",".join(issue.code for issue in result.issues),
            "Live scheduler blocked by STRICT coverage",
        )
        return
    content_key = result.content_key
    if content_key and await database.live_deduplicated(content_key):
        return

    channel_id = int(channel["channel_id"])
    try:
        chat = await bot.get_chat(channel_id)
        me = await bot.get_me()
        member = await bot.get_chat_member(chat.id, me.id)
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        await database.add_error("CHANNEL_NOT_ACCESSIBLE", f"Live blocked: {type(exc).__name__}")
        return
    except Exception as exc:
        await database.add_error("CHANNEL_NOT_ACCESSIBLE", f"Live blocked: {type(exc).__name__}")
        return
    if chat.type not in {"channel", "supergroup"}:
        await database.add_error("CHANNEL_NOT_ACCESSIBLE", "Live target is not channel/supergroup")
        return
    if getattr(member, "status", None) not in {"creator", "administrator"}:
        await database.add_error("BOT_NOT_ADMIN", "Live blocked: bot is not administrator")
        return
    if getattr(member, "status", None) == "administrator" and not getattr(
        member, "can_post_messages", True
    ):
        await database.add_error("BOT_CANNOT_POST", "Live blocked: bot cannot post")
        return

    content_hash = __import__("hashlib").sha256((result.text or "").encode("utf-8")).hexdigest()
    attempt_id = await database.reserve_live_attempt(
        channel_id=channel_id,
        content_key=content_key,
        content_hash=content_hash,
        schedule_date=result.checked_at,
    )
    if attempt_id is None:
        return
    if not await database.mark_attempt_sending(attempt_id):
        return
    try:
        message = await bot.send_message(channel_id, result.text or "", parse_mode="HTML")
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        await database.mark_attempt_failed(
            attempt_id,
            status="FAILED",
            error_code="TELEGRAM_SEND_FAILED",
            detail=f"{type(exc).__name__}",
        )
        return
    except Exception as exc:
        await database.mark_attempt_failed(
            attempt_id,
            status="UNCERTAIN",
            error_code="PUBLICATION_UNCERTAIN",
            detail=str(exc),
        )
        return
    await database.mark_attempt_sent(
        attempt_id=attempt_id,
        mode="LIVE",
        channel_id=channel_id,
        message_id=message.message_id,
        content_key=content_key or "",
        content_hash=content_hash,
        schedule_date=result.checked_at,
    )


async def main() -> None:
    from dotenv import load_dotenv
    load_dotenv()
    token = os.getenv("BOT_TOKEN", "").strip()
    own_url = os.getenv("AUTOPOST_DATABASE_URL", "").strip()
    read_url = os.getenv("AUTOPOST_READ_DATABASE_URL", "").strip()
    if not token or not own_url or not read_url:
        raise RuntimeError("BOT_TOKEN, AUTOPOST_DATABASE_URL and read DB URL are required")

    database = AutopostDatabase(own_url)
    reader = ReadOnlySnapshotReader(read_url)
    bot = Bot(token)
    owner = f"{socket.gethostname()}:{uuid.uuid4().hex}"
    await database.open()
    await reader.open()
    interval = int(os.getenv("AUTOPOST_SCHEDULER_INTERVAL_SECONDS", "300"))
    try:
        while True:
            if await database.acquire_scheduler_lease(owner, lease_seconds=max(240, interval * 2)):
                await run_once(bot, database, reader)
            await asyncio.sleep(max(30, interval))
    finally:
        await database.release_scheduler_lease(owner)
        await reader.close()
        await database.close()
        await bot.session.close()


if __name__ == "__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    asyncio.run(main())
