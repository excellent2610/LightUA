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
from autopost.manifest import COVERAGE_MANIFEST_VERIFIED
from autopost.reader import ReadOnlySnapshotReader


async def run_once(bot: Bot, database: AutopostDatabase, reader: ReadOnlySnapshotReader) -> None:
    scheduler = await database.get_scheduler()
    if not scheduler["enabled"] or scheduler["paused"]:
        return
    if not scheduler["live_enabled"]:
        return
    channel = await database.get_channel()
    if not channel:
        await database.add_error("CHANNEL_NOT_CONFIGURED", "Live scheduler blocked: no target channel")
        return
    region_slugs = await database.get_regions()
    snapshots = await reader.read_snapshots(region_slugs=region_slugs)
    result = generate_post(
        snapshots,
        checked_at=datetime.now(ZoneInfo("Europe/Kyiv")),
        manifest_verified=COVERAGE_MANIFEST_VERIFIED,
        region_slugs=region_slugs,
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
    if not token:
        raise RuntimeError("BOT_TOKEN is required")
    from autopost.config import load_autopost_config
    config = load_autopost_config()

    database = AutopostDatabase(config.database_url)
    reader: ReadOnlySnapshotReader | None = None
    bot = Bot(token)
    owner = f"{socket.gethostname()}:{uuid.uuid4().hex}"
    interval = config.scheduler_interval_seconds
    try:
        while True:
            lease_acquired = False
            try:
                await database.open()
                if reader is None:
                    reader = ReadOnlySnapshotReader(pool=database.pool)
                await reader.open()
                lease_acquired = await database.acquire_scheduler_lease(
                    owner,
                    lease_seconds=max(240, interval * 2),
                )
                if lease_acquired:
                    await run_once(bot, database, reader)
            except Exception as exc:
                logging.getLogger(__name__).error(
                    "Autopost scheduler cycle failed; retrying after %s seconds "
                    "(error_type=%s)",
                    interval,
                    type(exc).__name__,
                )
            finally:
                if lease_acquired:
                    try:
                        await database.release_scheduler_lease(owner)
                    except Exception as exc:
                        logging.getLogger(__name__).error(
                            "Could not release Autopost scheduler lease "
                            "(error_type=%s)",
                            type(exc).__name__,
                        )
            await asyncio.sleep(max(30, interval))
    finally:
        try:
            if reader is not None:
                await reader.close()
        finally:
            try:
                await database.close()
            finally:
                await bot.session.close()


if __name__ == "__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    asyncio.run(main())
