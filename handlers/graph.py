from __future__ import annotations

import asyncio
import logging
import re

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup

from db.database import Database
from db.models import User
from parsing.alerts_parser import (
    AlertsParser,
    DaySchedule,
    EmergencyOutageError,
    RegionUnavailableError,
    ScheduleNotFoundError,
)
from utils.ads import (
    TELEGRAM_MESSAGE_LIMIT,
    AdManager,
    get_ad_manager,
    telegram_text_length,
)
from utils.formatting import format_graph_message, normalize_region_label
from utils.time_utils import now_kyiv

logger = logging.getLogger(__name__)

_HEADER_RE = re.compile(r"^📊\s+Графік на сьогодні\s+\((.+)\)$")
_STATUS_RE = re.compile(r"^Поточний стан:\s*([🟢🔴])")
_STATUS_FULL_RE = re.compile(r"^Поточний стан:\s*(.+)$")
_RANGE_RE = re.compile(r"^([🟢🔴])\s+(\d{2}:\d{2})\s*[-–]\s*(\d{2}:\d{2})")
AREA_BUTTON_TEXT = "Область"
QUEUE_BUTTON_TEXT = "Черга"


def build_profile_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[
            KeyboardButton(text=AREA_BUTTON_TEXT),
            KeyboardButton(text=QUEUE_BUTTON_TEXT),
        ]],
        resize_keyboard=True,
        is_persistent=True,
    )


UKRAINIAN_MONTHS = (
    "січня", "лютого", "березня", "квітня", "травня", "червня",
    "липня", "серпня", "вересня", "жовтня", "листопада", "грудня",
)


def format_region_outage_summary(
    region_name: str,
    schedules: list[tuple[int, int, DaySchedule]],
) -> str:
    if not schedules:
        return "ℹ️ Для вибраної області немає доступних актуальних графіків."

    dates = {
        schedule.schedule_date
        for _, _, schedule in schedules
        if schedule.schedule_date is not None
    }
    schedule_date = min(dates) if len(dates) == 1 else now_kyiv().date()
    date_label = f"{schedule_date.day} {UKRAINIAN_MONTHS[schedule_date.month - 1]}"

    lines = [
        f"⚡ Графік відключень — {normalize_region_label(region_name)}",
        "",
        f"📅 {date_label}",
        "",
    ]
    for queue, subqueue, schedule in schedules:
        ranges: list[str] = []
        for interval in schedule.intervals:
            if interval.state != "off":
                continue
            end_time = (
                "24:00"
                if interval.ends_at_midnight
                else interval.end.strftime("%H:%M")
            )
            ranges.append(f"{interval.start.strftime('%H:%M')}–{end_time}")

        line = f"{queue}.{subqueue} "
        if ranges:
            line += "🔴 " + " · ".join(ranges)
        else:
            line += "🟢 відключень не заплановано"
        lines.append(line)
    return "\n".join(lines)


def split_region_outage_summary(
    text: str,
    limit: int = TELEGRAM_MESSAGE_LIMIT,
) -> list[str]:
    if limit < 1:
        raise ValueError("Telegram message limit must be positive")
    if not text:
        return []
    if telegram_text_length(text) <= limit:
        return [text]

    lines = text.splitlines()
    if len(lines) < 5:
        raise ValueError("Oversized area summary has no queue lines to split")
    header = "\n".join(lines[:4]) + "\n"
    if telegram_text_length(header) >= limit:
        raise ValueError("Area summary header exceeds Telegram message limit")

    max_line_length = limit - telegram_text_length(header)
    chunks: list[str] = []
    current_lines: list[str] = []

    def finish_chunk() -> None:
        if current_lines:
            chunks.append(header + "\n".join(current_lines))
            current_lines.clear()

    for line in lines[4:]:
        fragments = [line]
        if telegram_text_length(line) > max_line_length:
            label, separator, content = line.partition(" 🔴 ")
            if not separator:
                raise ValueError("An area-summary row cannot be safely split")
            range_parts = content.split(" · ")
            fragments = []
            prefix = f"{label} 🔴 "
            continuation_prefix = f"{label} 🔴 (продовження) "
            current_fragment = prefix
            for interval in range_parts:
                delimiter = "" if current_fragment in {prefix, continuation_prefix} else " · "
                candidate = f"{current_fragment}{delimiter}{interval}"
                if telegram_text_length(candidate) > max_line_length:
                    if current_fragment in {prefix, continuation_prefix}:
                        raise ValueError("An outage interval cannot fit in a Telegram message")
                    fragments.append(current_fragment)
                    current_fragment = continuation_prefix + interval
                else:
                    current_fragment = candidate
            if current_fragment not in {prefix, continuation_prefix}:
                fragments.append(current_fragment)

        for fragment in fragments:
            candidate_lines = [*current_lines, fragment]
            candidate = header + "\n".join(candidate_lines)
            if telegram_text_length(candidate) <= limit:
                current_lines.append(fragment)
            else:
                finish_chunk()
                candidate = header + fragment
                if telegram_text_length(candidate) > limit:
                    raise ValueError("An area-summary row exceeds Telegram message limit")
                current_lines.append(fragment)

    finish_chunk()
    return chunks


def _build_compact_graph_messages(full_graph_text: str, current_state: object) -> list[str]:
    lines = [line.strip() for line in full_graph_text.splitlines()]
    profile_label: str | None = None
    current_emoji: str | None = None
    current_status_line: str | None = None
    green_ranges: list[str] = []
    red_ranges: list[str] = []
    provenance = [
        line
        for line in lines
        if line.startswith(
            ("📊 Джерело:", "✅ Підтверджено", "ℹ️ Дані з", "ℹ️ Джерело не надало")
        )
    ]

    for line in lines:
        if not line:
            continue

        header_match = _HEADER_RE.match(line)
        if header_match:
            profile_label = header_match.group(1)
            continue

        status_match = _STATUS_RE.match(line)
        if status_match:
            current_emoji = status_match.group(1)
            continue

        status_full_match = _STATUS_FULL_RE.match(line)
        if status_full_match:
            current_status_line = status_full_match.group(1).strip()
            continue

        range_match = _RANGE_RE.match(line)
        if range_match:
            emoji, start, end = range_match.groups()
            slot = f"{start} – {end}"
            if emoji == "🟢":
                green_ranges.append(slot)
            else:
                red_ranges.append(slot)

    if not profile_label:
        return []

    if current_emoji not in {"🟢", "🔴"}:
        state_text = str(current_state).lower()
        current_emoji = "🔴" if "off" in state_text or "без" in state_text else "🟢"

    def build_message(is_green: bool, ranges: list[str]) -> str | None:
        if not ranges:
            return None
        title = "🟢 СВІТЛО Є" if is_green else "🔴 ВІДКЛЮЧЕННЯ СВІТЛА"
        return f"{title} ({profile_label})\n\n" + "\n".join(ranges)

    result = []
    green_message = build_message(True, green_ranges)
    red_message = build_message(False, red_ranges)
    if green_message is not None:
        result.append(green_message)
    if red_message is not None:
        result.append(red_message)

    if current_status_line is None:
        state_label = "СВІТЛО Є" if current_emoji == "🟢" else "ВІДКЛЮЧЕННЯ СВІТЛА"
        current_status_line = f"{current_emoji} {state_label} ({profile_label})"
    result.append(f"Поточний стан: {current_status_line}")
    if provenance:
        suffix = "\n\n" + "\n".join(provenance)
        result = [text + suffix for text in result]

    return result


async def send_graph_for_user(
    *,
    message: Message,
    db: Database,
    parser: AlertsParser,
    telegram_id: int,
    ad_manager: AdManager | None = None,
    compact: bool = False,
    reply_markup: ReplyKeyboardMarkup | None = None,
) -> None:
    if ad_manager is None:
        ad_manager = get_ad_manager(db=db)

    pending_reply_markup = reply_markup

    async def send_text(text: str) -> None:
        nonlocal pending_reply_markup
        kwargs = (
            {"reply_markup": pending_reply_markup}
            if pending_reply_markup is not None
            else {}
        )
        pending_reply_markup = None
        await ad_manager.send_with_ad(
            message.bot,
            message.chat.id,
            text,
            telegram_id=telegram_id,
            **kwargs,
        )

    user = await db.get_user(telegram_id)
    if user is None:
        await send_text("Ви ще не зареєстровані. Використайте /start для початку.")
        return

    try:
        schedule = await asyncio.to_thread(
            parser.get_schedule,
            user.region_slug,
            user.queue,
            user.subqueue,
        )
        schedule.region_name = user.region_name
        current_state = schedule.state_at(now_kyiv())
        full_graph_text = format_graph_message(schedule=schedule, current_state=current_state, now=now_kyiv())
        if compact and not schedule.stale:
            compact_messages = _build_compact_graph_messages(full_graph_text=full_graph_text, current_state=current_state)
            if compact_messages:
                for text in compact_messages:
                    await send_text(text)
                return
        await send_text(full_graph_text)
    except EmergencyOutageError:
        await send_text(
            "⚠️ Зафіксовано аварійні відключення. "
            "Плановий графік тимчасово може не відповідати фактичному стану."
        )
    except ScheduleNotFoundError:
        fallback = await asyncio.to_thread(
            parser.get_cached_schedule,
            user.region_slug,
            user.queue,
            user.subqueue,
        )
        if fallback is not None:
            fallback.region_name = user.region_name
            current_state = fallback.state_at(now_kyiv())
            text = format_graph_message(schedule=fallback, current_state=current_state, now=now_kyiv())
            await send_text(text)
        else:
            await send_text(
                "ℹ️ На сьогодні графік для вибраної області/черги не знайдено.\n"
                "Ймовірно, планові відключення не застосовуються або дані ще не опубліковані."
            )
    except RegionUnavailableError:
        fallback = await asyncio.to_thread(
            parser.get_cached_schedule,
            user.region_slug,
            user.queue,
            user.subqueue,
        )
        if fallback is not None:
            if fallback.stale:
                logger.warning(
                    "Using cached graph after source outage for profile=(%s, %s.%s)",
                    user.region_slug,
                    user.queue,
                    user.subqueue,
                )
            fallback.region_name = user.region_name
            current_state = fallback.state_at(now_kyiv())
            text = format_graph_message(schedule=fallback, current_state=current_state, now=now_kyiv())
            await send_text(text)
        else:
            await send_text(
                "⚠️ Сторінка області тимчасово недоступна. Спробуйте пізніше."
            )
    except Exception:
        logger.exception("Unexpected parser failure in /graph")
        await send_text("Сталася помилка під час отримання графіка. Спробуйте пізніше.")


def get_router(db: Database, parser: AlertsParser) -> Router:
    router = Router(name="graph")
    ad_manager = get_ad_manager(db=db)

    async def send_region_summary(message: Message, user: User) -> None:
        profiles = parser.supported_profiles(user.region_slug)
        if not profiles:
            await ad_manager.send_with_ad(
                message.bot,
                message.chat.id,
                "Для вибраної області зараз немає доступних актуальних графіків.",
                telegram_id=user.telegram_id,
                reply_markup=build_profile_keyboard(),
            )
            return

        schedules: list[tuple[int, int, DaySchedule]] = []
        unavailable: list[tuple[int, int]] = []
        today = now_kyiv().date()
        for queue, subqueue in profiles:
            try:
                schedule = await asyncio.to_thread(
                    parser.get_schedule,
                    user.region_slug,
                    queue,
                    subqueue,
                )
                if (
                    schedule.stale
                    or schedule.schedule_date != today
                    or (
                        not schedule.intervals
                        and not schedule.confirmed_empty
                    )
                ):
                    unavailable.append((queue, subqueue))
                    continue
                schedule.region_name = user.region_name
                schedules.append((queue, subqueue, schedule))
            except (EmergencyOutageError, ScheduleNotFoundError, RegionUnavailableError):
                unavailable.append((queue, subqueue))
            except Exception:
                logger.exception(
                    "Unexpected parser failure while building area summary region=%s queue=%s.%s",
                    user.region_slug,
                    queue,
                    subqueue,
                )
                unavailable.append((queue, subqueue))

        if schedules:
            text = format_region_outage_summary(user.region_name, schedules)
        else:
            text = "ℹ️ Для вибраної області немає доступних актуальних графіків."

        if unavailable:
            text += "\n\nℹ️ Для окремих черг дані тимчасово недоступні."

        keyboard = build_profile_keyboard()
        for index, part in enumerate(split_region_outage_summary(text)):
            markup_kwargs = {"reply_markup": keyboard} if index == 0 else {}
            await ad_manager.send_with_ad(
                message.bot,
                message.chat.id,
                part,
                telegram_id=user.telegram_id,
                **markup_kwargs,
            )

    @router.message(Command("graph"), StateFilter("*"))
    async def graph_command(message: Message) -> None:
        if message.from_user is None:
            return

        await send_graph_for_user(
            message=message,
            db=db,
            parser=parser,
            telegram_id=message.from_user.id,
            ad_manager=ad_manager,
            compact=True,
            reply_markup=build_profile_keyboard(),
        )

    @router.message(StateFilter("*"), F.text == AREA_BUTTON_TEXT)
    async def area_command(message: Message) -> None:
        if message.from_user is None:
            return

        user = await db.get_user(message.from_user.id)
        if user is None or not user.region_slug:
            await ad_manager.send_with_ad(
                message.bot,
                message.chat.id,
                "Спочатку оберіть область і чергу командою /start.",
                telegram_id=message.from_user.id,
                reply_markup=build_profile_keyboard(),
            )
            return

        await send_region_summary(message, user)

    @router.message(StateFilter("*"), F.text == QUEUE_BUTTON_TEXT)
    async def queue_command(message: Message) -> None:
        if message.from_user is None:
            return

        user = await db.get_user(message.from_user.id)
        if user is None or not user.region_slug or not user.queue or not user.subqueue:
            await ad_manager.send_with_ad(
                message.bot,
                message.chat.id,
                "Спочатку оберіть область і чергу командою /start.",
                telegram_id=message.from_user.id,
                reply_markup=build_profile_keyboard(),
            )
            return

        await send_graph_for_user(
            message=message,
            db=db,
            parser=parser,
            telegram_id=message.from_user.id,
            ad_manager=ad_manager,
            reply_markup=build_profile_keyboard(),
        )

    return router
