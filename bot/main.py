from __future__ import annotations

import asyncio
import logging
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Sequence

from aiohttp import web
from aiogram import Bot, Dispatcher, Router
from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault

if TYPE_CHECKING:
    from autopost.database import AutopostDatabase
    from autopost.reader import ReadOnlySnapshotReader
    from autopost.service import AutopostService
    from bot.shadow_scheduler import ShadowScheduleScheduler

try:
    from bot.config import ADMINS, load_settings
    from bot.dispatcher import create_dispatcher
    from bot.message_signature import SignedBot
    from bot.scheduler import LightStateScheduler
    from db.database import Database
    from parsing.alerts_parser import AlertsParser
except ModuleNotFoundError:
    project_root = Path(__file__).resolve().parents[1]
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    from bot.config import ADMINS, load_settings
    from bot.dispatcher import create_dispatcher
    from bot.message_signature import SignedBot
    from bot.scheduler import LightStateScheduler
    from db.database import Database
    from parsing.alerts_parser import AlertsParser

DATABASE_APP_KEY = web.AppKey("database", Database)


# ---------------- LOGGING ----------------
def configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )


# ---------------- SINGLE INSTANCE LOCK ----------------
def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


@contextmanager
def single_instance_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    current_pid = os.getpid()

    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                existing_pid = int(lock_path.read_text().strip())
            except Exception:
                existing_pid = -1

            if _is_pid_running(existing_pid):
                raise RuntimeError(f"Another instance is running (pid={existing_pid})")

            lock_path.unlink(missing_ok=True)

    try:
        os.write(fd, f"{current_pid}\n".encode())
        os.close(fd)
        yield
    finally:
        lock_path.unlink(missing_ok=True)


# ---------------- PING SERVER ----------------
async def handle_ping(request):
    return web.Response(text="OK")


async def handle_ad_click(request: web.Request) -> web.StreamResponse:
    campaign_id = request.match_info.get("campaign_id", "")
    raw_user_id = request.query.get("user_id", "")
    signature = request.query.get("signature", "")
    if (
        not campaign_id
        or len(campaign_id) > 128
        or not raw_user_id.isdecimal()
        or len(raw_user_id) > 19
        or len(signature) != 64
    ):
        raise web.HTTPNotFound()

    try:
        user_id = int(raw_user_id)
        if user_id <= 0:
            raise ValueError("Invalid user ID")
        destination = await request.app[DATABASE_APP_KEY].record_ad_click(
            campaign_id,
            user_id,
            signature,
        )
    except ValueError:
        raise web.HTTPNotFound() from None
    except Exception:
        logging.getLogger(__name__).exception("Could not record an advertising click")
        raise web.HTTPServiceUnavailable(text="Click tracking is temporarily unavailable")

    if destination is None:
        raise web.HTTPNotFound()
    raise web.HTTPFound(location=destination)


async def start_web_server(db: Database):
    app = web.Application()
    app[DATABASE_APP_KEY] = db
    app.router.add_get("/ping", handle_ping)
    app.router.add_get("/ads/click/{campaign_id}", handle_ad_click)

    runner = web.AppRunner(app)
    await runner.setup()

    port = int(os.environ.get("PORT", 10000))  # ВАЖЛИВО ДЛЯ RENDER
    site = web.TCPSite(runner, "0.0.0.0", port)

    await site.start()


# ---------------- BOT COMMANDS ----------------
def register_autopost_router(
    dispatcher: Dispatcher,
    *,
    service: AutopostService,
    database: AutopostDatabase,
) -> Router:
    from autopost.admin import get_router

    router = get_router(service=service, database=database)
    dispatcher.include_router(router)
    logging.getLogger(__name__).info("Autopost admin router registered")
    return router


def _safe_autopost_error_detail(error: BaseException, *secrets: str) -> str:
    detail = str(error).replace("\n", " ").replace("\r", " ")
    for secret in secrets:
        if secret:
            detail = detail.replace(secret, "<redacted>")
    return detail or type(error).__name__


async def initialize_autopost(
    dispatcher: Dispatcher,
    bot: Bot,
    *,
    database_url: str,
    read_database_url: str,
) -> tuple[AutopostDatabase | None, ReadOnlySnapshotReader | None, Router | None]:
    logger = logging.getLogger(__name__)
    if not database_url:
        logger.error(
            "Autopost router not registered: AUTOPOST_DATABASE_URL is not configured"
        )
        return None, None, None
    if not read_database_url:
        logger.error(
            "Autopost router not registered: AUTOPOST_READ_DATABASE_URL is not configured"
        )
        return None, None, None

    from autopost.database import AutopostDatabase
    from autopost.reader import ReadOnlySnapshotReader
    from autopost.service import AutopostService

    database: AutopostDatabase | None = None
    reader: ReadOnlySnapshotReader | None = None
    stage = "Autopost database initialization"
    try:
        database = AutopostDatabase(database_url)
        reader = ReadOnlySnapshotReader(read_database_url)
        await database.open()
        stage = "read-only snapshot database initialization"
        await reader.open()
        service = AutopostService(bot=bot, reader=reader, database=database)
        stage = "Autopost router registration"
        router = register_autopost_router(
            dispatcher,
            service=service,
            database=database,
        )
    except BaseException as exc:
        for resource_name, resource in (
            ("read-only snapshot reader", reader),
            ("Autopost database", database),
        ):
            if resource is None:
                continue
            try:
                await resource.close()
            except Exception as cleanup_exc:
                logger.error(
                    "Could not close %s after failed initialization "
                    "(error_type=%s; reason=%s)",
                    resource_name,
                    type(cleanup_exc).__name__,
                    _safe_autopost_error_detail(
                        cleanup_exc,
                        database_url,
                        read_database_url,
                    ),
                )
        if not isinstance(exc, Exception):
            raise
        logger.error(
            "Autopost initialization failed during %s; router not registered "
            "(error_type=%s; reason=%s)",
            stage,
            type(exc).__name__,
            _safe_autopost_error_detail(exc, database_url, read_database_url),
        )
        return None, None, None
    return database, reader, router


async def configure_bot_commands(
    bot: Bot,
    admin_ids: Sequence[int] | None = None,
    *,
    autopost_available: bool = True,
) -> None:
    logger = logging.getLogger(__name__)
    user_commands = [
        BotCommand(command="start", description="Почати / змінити профіль"),
        BotCommand(command="graph", description="Графік на сьогодні"),
        BotCommand(command="notify_on", description="Увімкнути сповіщення"),
        BotCommand(command="notify_off", description="Вимкнути сповіщення"),
        BotCommand(command="notify_test", description="Тест сповіщення"),
        BotCommand(command="quiet", description="Тиха година"),
        BotCommand(command="status", description="Профіль"),
        BotCommand(command="help", description="Довідка"),
    ]
    admin_commands = [
        BotCommand(command="autopost", description="Меню Autopost"),
        BotCommand(command="autopost_status", description="Статус Autopost"),
        BotCommand(command="autopost_settings", description="Налаштування Autopost"),
        BotCommand(command="autopost_coverage", description="Coverage Autopost"),
        BotCommand(command="autopost_channel", description="Змінити канал Autopost"),
        BotCommand(command="autopost_preview", description="Preview Autopost"),
        BotCommand(command="autopost_test", description="Тестове повідомлення"),
        BotCommand(command="autopost_test_history", description="Історія тестів Autopost"),
        BotCommand(command="autopost_uncertain", description="UNCERTAIN Autopost"),
        BotCommand(command="autopost_schedule", description="Розклад Autopost"),
        BotCommand(command="autopost_history", description="Історія Autopost"),
        BotCommand(command="autopost_disable_live", description="Вимкнути Live Autopost"),
        BotCommand(command="autopost_pause", description="Призупинити Autopost"),
        BotCommand(command="autopost_resume", description="Відновити Autopost"),
        BotCommand(command="autopost_close_uncertain", description="Закрити UNCERTAIN attempt"),
    ]
    owner_commands = [
        BotCommand(command="autopost_delivery_test", description="Технічний тест доставки"),
        BotCommand(command="autopost_enable_live", description="Запросити підтвердження Live"),
    ]

    try:
        await bot.set_my_commands(user_commands, scope=BotCommandScopeDefault())
    except Exception:
        logger.exception("Could not configure default bot command menu")

    configured_admins = ADMINS if admin_ids is None else admin_ids
    for admin_id in dict.fromkeys(configured_admins):
        commands = [*user_commands]
        if autopost_available:
            commands.extend(admin_commands)
        if autopost_available and configured_admins and admin_id == configured_admins[0]:
            commands.extend(owner_commands)
        try:
            await bot.set_my_commands(
                commands,
                scope=BotCommandScopeChat(chat_id=admin_id),
            )
        except Exception:
            logger.exception(
                "Could not configure bot command menu for admin_id=%s",
                admin_id,
            )


# ---------------- MAIN RUN ----------------
async def run() -> None:
    settings = load_settings()
    configure_logging(settings.log_level)
    logger = logging.getLogger(__name__)

    logger.info("Using DB path: %s", settings.db_path)

    lock_path = Path(settings.db_path).with_suffix(".lock")
    shadow_sources = {
        "alerts_energy": settings.shadow_alerts_energy_enabled,
        "kolysvitlo": settings.shadow_kolysvitlo_enabled,
        "alerts_org": settings.shadow_alerts_org_enabled,
    }
    shadow_enabled = settings.shadow_mode_enabled and any(shadow_sources.values())

    with single_instance_lock(lock_path):
        database = Database(settings.db_path, shadow_enabled=shadow_enabled)
        bot: Bot | None = None
        parser: AlertsParser | None = None
        scheduler: LightStateScheduler | None = None
        shadow_scheduler: ShadowScheduleScheduler | None = None
        autopost_db = None
        autopost_reader = None
        try:
            await database.init()
            parser = AlertsParser(timeout_seconds=settings.request_timeout_seconds)
            bot = SignedBot(token=settings.bot_token)
            dispatcher = create_dispatcher(db=database, parser=parser)
            autopost_db, autopost_reader, autopost_router = await initialize_autopost(
                dispatcher,
                bot,
                database_url=os.getenv("AUTOPOST_DATABASE_URL", "").strip(),
                read_database_url=os.getenv("AUTOPOST_READ_DATABASE_URL", "").strip(),
            )
            scheduler = LightStateScheduler(
                bot=bot,
                db=database,
                parser=parser,
                interval_seconds=settings.poll_interval_seconds,
            )
            if shadow_enabled and database.shadow_schema_ready:
                from bot.shadow_scheduler import ShadowScheduleScheduler
                from parsing.source_manager import SourceScheduleManager

                source_manager = SourceScheduleManager(
                    database,
                    enabled_sources=shadow_sources,
                    timeout_seconds=settings.shadow_request_timeout_seconds,
                )
                shadow_scheduler = ShadowScheduleScheduler(source_manager)
            elif shadow_enabled:
                logger.error(
                    "Shadow monitoring is enabled but its database schema is unavailable; "
                    "continuing without shadow polling"
                )

            # Start the application services only after cleanup is guaranteed.
            await scheduler.start()
            if shadow_scheduler is not None:
                await shadow_scheduler.start()
            await start_web_server(database)

            await bot.delete_webhook(drop_pending_updates=True)
            await configure_bot_commands(
                bot,
                autopost_available=autopost_router is not None,
            )

            await dispatcher.start_polling(
                bot,
                allowed_updates=dispatcher.resolve_used_update_types(),
            )
        finally:
            try:
                if shadow_scheduler is not None:
                    await shadow_scheduler.stop()
            finally:
                try:
                    if scheduler is not None:
                        await scheduler.stop()
                finally:
                    try:
                        if bot is not None:
                            await bot.session.close()
                    finally:
                        try:
                            if parser is not None:
                                parser.close()
                        finally:
                            try:
                                if autopost_reader is not None:
                                    await autopost_reader.close()
                            finally:
                                try:
                                    if autopost_db is not None:
                                        await autopost_db.close()
                                finally:
                                    await database.close()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()