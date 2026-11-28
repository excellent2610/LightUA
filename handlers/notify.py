from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta

from aiogram import Router
from aiogram.filters import Command, StateFilter
from aiogram.types import Message

from db.database import Database
from parsing.alerts_parser import (
    AlertsParser,
    EmergencyOutageError,
    RegionUnavailableError,
    ScheduleNotFoundError,
)
from utils.ads import get_ad_manager
from utils.formatting import format_graph_message
from utils.notification_schedule import find_next_transition
from utils.time_utils import KYIV_TZ, now_kyiv

logger = logging.getLogger(__name__)

_RANGE_RE = re.compile(r"^([🟢🔴])\s+(\d{2}:\d{2})\s*[-–]\s*(\d{2}:\d{2})")


def _time_on_day(base: datetime, hhmm: str) -> datetime:
    hour, minute = hhmm.split(":")
    return base.replace(hour=int(hour), minute=int(minute), second=0, microsecond=0)


def _next_warning_from_graph(full_graph_text: str, now_dt: datetime) -> tuple[str, str, str] | None:
    ranges: list[tuple[str, str, str]] = []
    for raw_line in full_graph_text.splitlines():
        match = _RANGE_RE.match(raw_line.strip())
        if match:
            ranges.append(match.groups())

    candidates: list[tuple[datetime, str, str]] = []
    local_now = now_dt.astimezone(KYIV_TZ)
    for emoji, start, end in ranges:
        start_dt = local_now.replace(
            hour=int(start[:2]),
            minute=int(start[3:]),
            second=0,
            microsecond=0,
        )
        if start_dt <= local_now:
            continue
        warning_dt = start_dt - timedelta(minutes=5)
        if warning_dt <= local_now:
            continue
        event_type = "ВІДКЛЮЧЕННЯ" if emoji == "🔴" else "СВІТЛО Є"
        candidates.append((warning_dt, event_type, f"{start} – {end}"))
    if not candidates:
        return None
    warning_dt, event_type, interval = min(candidates, key=lambda item: item[0])
    return warning_dt.strftime("%H:%M"), event_type, interval


def _build_notify_on_text(
    *,
    region_name: str,
    queue: int,
    subqueue: int,
    full_graph_text: str,
    schedule=None,
) -> str:
    now_dt = now_kyiv()
    show_interval = True
    if schedule is not None:
        transition = find_next_transition(schedule=schedule, now=now_dt)
        if transition is None:
            next_warning = None
        else:
            start_dt, event_type, interval = transition
            show_interval = (
                start_dt.astimezone(KYIV_TZ).date()
                == now_dt.astimezone(KYIV_TZ).date()
            )
            warning_dt = start_dt - timedelta(minutes=5)
            if warning_dt <= now_dt:
                next_warning = None
            else:
                next_warning = (
                    warning_dt.strftime("%H:%M"),
                    "ВІДКЛЮЧЕННЯ" if event_type == "outage" else "СВІТЛО Є",
                    interval,
                )
    else:
        next_warning = _next_warning_from_graph(full_graph_text=full_graph_text, now_dt=now_dt)
    header = (
        "🔔 Сповіщення увімкнено!\n\n"
        f"{region_name} · Черга {queue}.{subqueue}\n"
        "Попередження за 5 хв."
    )

    if next_warning is None:
        return (
            f"{header}\n\n"
            "Найближче попередження:\n"
            "На сьогодні змін стану більше немає"
        )

    warning_time, event_type, interval = next_warning
    interval_suffix = f"\nІнтервал: {interval}" if show_interval else ""
    return (
        f"{header}\n\n"
        "Найближче попередження:\n"
        f"{warning_time} · {event_type}"
        f"{interval_suffix}"
    )


def get_router(db: Database, parser: AlertsParser) -> Router:
    router = Router(name="notify")
    ad_manager = get_ad_manager(db=db)

    @router.message(Command("help"), StateFilter("*"))
    async def help_command(message: Message) -> None:
        await ad_manager.send_with_ad(
            message.bot,
            message.chat.id,
            "Доступні команди:\n"
            "/start — налаштувати або змінити профіль\n"
            "/graph - графік на сьогодні\n"
            "/notify_on - увімкнути сповіщення\n"
            "/notify_off - вимкнути сповіщення\n"
            "/notify_test - тест сповіщення через 5 хв\n"
            "/quiet - налаштувати тиху годину\n"
            "/status - переглянути профіль\n"
            "/help - показати цю довідку",
            telegram_id=(
                message.from_user.id if message.from_user is not None else message.chat.id
            ),
        )

    @router.message(Command("notify_on"), StateFilter("*"))
    async def notify_on(message: Message) -> None:
        if message.from_user is None:
            return

        user = await db.get_user(message.from_user.id)
        if user is None:
            await ad_manager.send_with_ad(
                message.bot,
                message.chat.id,
                "Спочатку завершіть реєстрацію: /start",
                telegram_id=message.from_user.id,
            )
            return

        updated = await db.set_notifications(message.from_user.id, True)
        if not updated:
            await ad_manager.send_with_ad(
                message.bot, message.chat.id,
                "Не вдалося оновити налаштування. Спробуй ще раз: /notify_on",
                telegram_id=message.from_user.id,
            )
            return

        try:
            schedule = await asyncio.to_thread(
                parser.get_schedule,
                user.region_slug,
                user.queue,
                user.subqueue,
            )
            if schedule.stale:
                await ad_manager.send_with_ad(
                    message.bot,
                    message.chat.id,
                    "🔔 Сповіщення увімкнено.\n"
                    f"{user.region_name} · Черга {user.queue}.{user.subqueue}\n"
                    "Актуальний графік тимчасово недоступний; найближче попередження "
                    "неможливо підтвердити. Перевірте /graph пізніше.",
                    telegram_id=user.telegram_id,
                )
                return
            schedule.region_name = user.region_name
            current_state = schedule.state_at(now_kyiv())
            full_graph_text = format_graph_message(schedule=schedule, current_state=current_state, now=now_kyiv())
            await ad_manager.send_with_ad(
                message.bot,
                message.chat.id,
                _build_notify_on_text(
                    region_name=user.region_name,
                    queue=user.queue,
                    subqueue=user.subqueue,
                    full_graph_text=full_graph_text,
                    schedule=schedule,
                ),
                telegram_id=user.telegram_id,
            )
        except EmergencyOutageError:
            await ad_manager.send_with_ad(
                message.bot,
                message.chat.id,
                "🔔 Сповіщення увімкнено.\n"
                f"{user.region_name} · Черга {user.queue}.{user.subqueue}\n"
                "Попередження за 5 хв.\n\n"
                "Найближче попередження:\n"
                "Недоступно через аварійні відключення",
                telegram_id=user.telegram_id,
            )
        except (ScheduleNotFoundError, RegionUnavailableError) as exc:
            logger.warning(
                "Cannot confirm next warning for profile=(%s, %s.%s): %s",
                user.region_slug,
                user.queue,
                user.subqueue,
                exc,
            )
            await ad_manager.send_with_ad(
                message.bot,
                message.chat.id,
                "🔔 Сповіщення увімкнено.\n"
                f"{user.region_name} · Черга {user.queue}.{user.subqueue}\n"
                "Попередження за 5 хв.\n\n"
                "Найближче попередження:\n"
                "Недоступно, спробуйте /graph пізніше",
                telegram_id=user.telegram_id,
            )
        except Exception:
            logger.exception("Failed to build next warning in /notify_on")
            await ad_manager.send_with_ad(
                message.bot,
                message.chat.id,
                "🔔 Сповіщення увімкнено.\n"
                f"{user.region_name} · Черга {user.queue}.{user.subqueue}\n"
                "Попередження за 5 хв.",
                telegram_id=user.telegram_id,
            )

    @router.message(Command("notify_test"), StateFilter("*"))
    async def notify_test(message: Message) -> None:
        if message.from_user is None:
            return

        user = await db.get_user(message.from_user.id)
        if user is None:
            await ad_manager.send_with_ad(
                message.bot,
                message.chat.id,
                "Спочатку завершіть реєстрацію: /start",
                telegram_id=message.from_user.id,
            )
            return

        await ad_manager.send_with_ad(
            message.bot,
            message.chat.id,
            "🧪 Тест заплановано. Тестове повідомлення прийде через 5 хвилин.",
            telegram_id=user.telegram_id,
        )
        try:
            await db.create_notify_test_event(
                telegram_id=user.telegram_id,
                region_slug=user.region_slug,
                region_name=user.region_name,
                queue=user.queue,
                subqueue=user.subqueue,
                send_at=now_kyiv() + timedelta(minutes=5),
            )
        except Exception:
            logger.exception("Could not persist /notify_test event user=%s", user.telegram_id)

    @router.message(Command("notify_off"), StateFilter("*"))
    async def notify_off(message: Message) -> None:
        if message.from_user is None:
            return

        user = await db.get_user(message.from_user.id)
        if user is None:
            await ad_manager.send_with_ad(
                message.bot,
                message.chat.id,
                "Спочатку завершіть реєстрацію: /start",
                telegram_id=message.from_user.id,
            )
            return

        updated = await db.set_notifications(message.from_user.id, False)
        if not updated:
            await ad_manager.send_with_ad(
                message.bot, message.chat.id,
                "Не вдалося оновити налаштування. Спробуй ще раз: /notify_off",
                telegram_id=message.from_user.id,
            )
            return
        await ad_manager.send_with_ad(
            message.bot,
            message.chat.id,
            "🔕 Сповіщення вимкнено\n\nГрафік і стан можна переглянути: /graph · /status",
            telegram_id=message.from_user.id,
        )

    return router
