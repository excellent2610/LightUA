from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Router, F
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, TelegramObject

from bot.config import ADMINS
from autopost.database import AutopostDatabase
from autopost.manifest import (
    MANIFEST_VERSION,
    REGION_NAME,
    SOURCE_PAGE_URL,
    VALID_FROM,
    VALID_UNTIL,
    manifest_groups,
)
from autopost.models import CoverageResult
from autopost.reader import ReaderDiagnostics
from autopost.regions import REGIONS, REGIONS_BY_SLUG, normalize_region_slugs
from autopost.service import AutopostService

logger = logging.getLogger(__name__)


def _authorized(user_id: int | None) -> bool:
    return user_id is not None and user_id in ADMINS


def _owner_authorized(user_id: int | None) -> bool:
    return user_id is not None and bool(ADMINS) and user_id == ADMINS[0]


def _coverage_diagnostic(
    result: CoverageResult | None,
    diagnostics: ReaderDiagnostics | None = None,
) -> str:
    if diagnostics is not None and not diagnostics.ready:
        result_ok = False
    else:
        result_ok = result is not None and result.ok

    snapshots_by_id: dict[str, int] = {}
    if result is not None:
        for snapshot in result.snapshots:
            group_id = f"{snapshot.region_slug}:{snapshot.queue}.{snapshot.subqueue}"
            snapshots_by_id[group_id] = snapshots_by_id.get(group_id, 0) + 1
    issues_by_group: dict[str, set[str]] = {}
    global_issues = []
    if result is not None:
        for issue in result.issues:
            if issue.group_id == "*":
                global_issues.append(issue)
            else:
                issues_by_group.setdefault(issue.group_id, set()).add(issue.code)
    reported_ids = {group.stable_id for group in manifest_groups()}

    lines = [
        f"Coverage — {REGION_NAME}",
        f"Manifest: {MANIFEST_VERSION}",
        f"Офіційне джерело: {SOURCE_PAGE_URL}",
        f"Період документів: {VALID_FROM:%d.%m.%Y}–{VALID_UNTIL:%d.%m.%Y}",
        f"Результат: {'PASS' if result_ok else 'BLOCKED'}",
    ]
    if diagnostics is not None:
        lines.extend([
            "DB-конфігурація: "
            + ("доступна" if diagnostics.configuration_available else "відсутня"),
            "З'єднання: " + ("встановлено" if diagnostics.connected else "недоступне"),
            "schedule_snapshots: "
            + ("доступна" if diagnostics.snapshot_schema_available else "недоступна"),
            "READ ONLY транзакція: "
            + ("працює" if diagnostics.read_only_enforced else "не підтверджена"),
        ])
        if diagnostics.error_code:
            lines.append(f"Код діагностики БД: {diagnostics.error_code}")
    if result is None:
        lines.extend([
            "Snapshot Coverage не виконано через недоступність Reader.",
            "Preview/Test через Coverage: заблоковано.",
        ])
        return "\n".join(lines)
    lines.extend([
        f"Snapshot-записів: {len(result.snapshots)}",
        f"Унікальних snapshot-груп: {len(snapshots_by_id)}",
        f"Очікуваних Manifest-груп: {len(reported_ids)}",
        "Групи (snapshot / офіційні підрозділи):",
    ])
    for group in manifest_groups():
        group_id = group.stable_id
        count = snapshots_by_id.get(group_id, 0)
        group_codes = issues_by_group.get(group_id, set())
        if count == 0:
            status = "відсутній"
        elif count > 1:
            status = f"дубль ×{count}"
        elif group_codes:
            status = "помилка: " + ", ".join(sorted(group_codes))
        else:
            status = "OK"
        lines.append(
            f"• {group.queue}.{group.subqueue}: {status}; "
            f"{len(group.official_subunits)} підрозділів у PDF"
        )

    for group_id, count in sorted(snapshots_by_id.items()):
        if group_id not in reported_ids:
            lines.append(f"• Невідома група {group_id}: snapshot ×{count}")
    for issue in (*global_issues, *(issue for issue in result.issues if issue.group_id != "*")):
        lines.append(f"• [{issue.code}] {issue.group_id}: {issue.message}")
    lines.append(
        "Preview/Test через Coverage: "
        + ("дозволено" if result_ok else "заблоковано")
        + ". Test додатково підпорядковується чинним delivery-запобіжникам."
    )
    return "\n".join(lines)


def _region_selection_text(region_slugs: tuple[str, ...]) -> str:
    if not region_slugs:
        return "Не вибрано жодної області. Preview і публікація будуть заблоковані."
    names = "\n".join(f"• {REGIONS_BY_SLUG[slug].name}" for slug in region_slugs)
    return f"Вибрані області:\n{names}"


def _region_selection_keyboard(
    selected_regions: set[str],
    *,
    confirmation: bool = False,
) -> InlineKeyboardMarkup:
    if confirmation:
        return InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="Підтвердити збереження", callback_data="autopost:regions_save"),
                InlineKeyboardButton(text="Скасувати", callback_data="autopost:regions_cancel"),
            ],
        ])

    rows = []
    for index in range(0, len(REGIONS), 2):
        row = []
        for region in REGIONS[index:index + 2]:
            marker = "✅" if region.slug in selected_regions else "▫️"
            row.append(InlineKeyboardButton(
                text=f"{marker} {region.name}",
                callback_data=f"autopost:regions_toggle:{region.slug}",
            ))
        rows.append(row)
    rows.extend([
        [InlineKeyboardButton(text="Очистити вибір", callback_data="autopost:regions_clear")],
        [InlineKeyboardButton(text="Перевірити та зберегти", callback_data="autopost:regions_review")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


class AutopostCommandErrorMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        try:
            return await handler(event, data)
        except Exception as exc:
            if not isinstance(event, Message):
                raise
            text = (event.text or "").strip()
            command = (
                text.split(maxsplit=1)[0].split("@", maxsplit=1)[0]
                if text
                else "<non-text>"
            )
            user_id = event.from_user.id if event.from_user else None
            logger.error(
                "Autopost message handler failed: command=%s user_id=%s error_type=%s",
                command,
                user_id,
                type(exc).__name__,
            )
            try:
                await event.answer(
                    "Autopost: команда не виконана через внутрішню помилку. "
                    "Перевірте налаштування та логи."
                )
            except Exception as response_exc:
                logger.error(
                    "Could not send Autopost command error response: "
                    "command=%s user_id=%s error_type=%s",
                    command,
                    user_id,
                    type(response_exc).__name__,
                )
            return None


def get_router(*, service: AutopostService, database: AutopostDatabase) -> Router:
    router = Router(name="autopost")
    router.message.middleware(AutopostCommandErrorMiddleware())
    pending_channel: set[int] = set()
    region_drafts: dict[tuple[int, int], set[str]] = {}

    def menu() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="Статус", callback_data="autopost:status"),
                InlineKeyboardButton(text="Preview", callback_data="autopost:preview"),
            ],
            [
                InlineKeyboardButton(text="Змінити канал", callback_data="autopost:channel"),
                InlineKeyboardButton(text="Test", callback_data="autopost:test"),
            ],
            [InlineKeyboardButton(text="Області публікації", callback_data="autopost:regions")],
            [
                InlineKeyboardButton(text="Пауза", callback_data="autopost:pause"),
                InlineKeyboardButton(text="Відновити", callback_data="autopost:resume"),
            ],
            [
                InlineKeyboardButton(text="Autopost увімкнути", callback_data="autopost:enable"),
                InlineKeyboardButton(text="Autopost вимкнути", callback_data="autopost:disable"),
            ],
            [
                InlineKeyboardButton(text="Live увімкнути", callback_data="autopost:enable_live"),
                InlineKeyboardButton(text="Live вимкнути", callback_data="autopost:disable_live"),
            ],
        ])

    @router.message(Command("autopost"))
    async def autopost_menu(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        scheduler = await database.get_scheduler()
        channel = await database.get_channel()
        mode = "LIVE" if scheduler["live_enabled"] else "PREVIEW/TEST"
        target = "не налаштовано" if not channel else str(channel["channel_id"])
        await message.answer(
            f"Autopost: {'увімкнено' if scheduler['enabled'] else 'вимкнено'}\n"
            f"Режим: {mode}\nКанал: {target}\n"
            f"Live: {'увімкнено' if scheduler['live_enabled'] else 'вимкнено'}",
            reply_markup=menu(),
        )

    @router.message(Command("autopost_status"))
    async def status(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        scheduler = await database.get_scheduler()
        channel = await database.get_channel()
        history = await database.history(5)
        await message.answer(
            "Autopost status\n"
            f"Enabled: {'yes' if scheduler['enabled'] else 'no'}\n"
            f"Live: {'enabled' if scheduler['live_enabled'] else 'disabled'}\n"
            f"Paused: {'yes' if scheduler['paused'] else 'no'}\n"
            f"Channel: {channel['channel_id'] if channel else 'not configured'}\n"
            f"Recent attempts: {len(history)}",
            reply_markup=menu(),
        )

    @router.message(Command("autopost_preview"))
    async def preview(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        result = await service.preview()
        if not result.ok:
            codes = ", ".join(issue.code for issue in result.issues)
            await message.answer(f"Preview заблоковано: {codes}")
        else:
            await message.answer(result.text or "", parse_mode="HTML")

    @router.message(Command("autopost_regions"))
    async def regions_command(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if not _authorized(user_id):
            return
        selected = await database.get_regions()
        region_drafts[(message.chat.id, user_id)] = set(selected)
        await message.answer(
            _region_selection_text(selected) + "\n\nОберіть області, потім перегляньте й підтвердьте зміни.",
            reply_markup=_region_selection_keyboard(set(selected)),
        )

    @router.message(Command("autopost_test"))
    async def test_post(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        ok, code, delivery = await service.test_publish()
        if ok and code == "TEST_VALIDATED_NO_SEND":
            await message.answer(
                "Test пройшов: реальний графік і Coverage перевірено. "
                "Telegram-повідомлення не надсилалося."
            )
        elif ok and delivery is not None:
            await message.answer(
                f"Test успішно надіслано у канал {delivery['channel_id']} "
                f"(message_id={delivery['message_id']}).",
            )
        else:
            await message.answer(f"Test заблоковано або не надіслано: {code}")

    @router.message(Command("autopost_delivery_test"))
    async def delivery_test(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else None
        if not _owner_authorized(user_id):
            return
        try:
            ok, code, delivery = await service.delivery_smoke_test()
        except Exception:
            logger.exception("Autopost delivery smoke test failed before a delivery result was recorded")
            await message.answer(
                "Delivery test не виконано через внутрішню помилку. "
                "Перевірте Autopost PostgreSQL та логи."
            )
            return
        if ok:
            await message.answer(
                f"Технічну перевірку надіслано в канал {delivery['channel_id']} "
                f"(message_id={delivery['message_id']}). Бойову публікацію не виконано."
            )
        else:
            await message.answer(f"Delivery test не надіслано: {code}.")

    @router.message(Command("autopost_channel"))
    async def channel_command(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) == 2:
            await _set_channel_value(message, parts[1].strip())
            return
        pending_channel.add(message.chat.id)
        await message.answer(
            "Надішліть @username, numeric chat_id або перешліть повідомлення з каналу.",
        )

    async def _set_channel_value(message: Message, value: str) -> None:
        try:
            if value.startswith("@"):
                channel_id: str | int = value
            else:
                channel_id = int(value)
        except ValueError:
            await message.answer("CHANNEL_NOT_CONFIGURED: очікується @username або numeric chat_id.")
            return
        try:
            chat = await service.bot.get_chat(channel_id)
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            pending_channel.discard(message.chat.id)
            logger.warning("Autopost channel validation failed: %s", type(exc).__name__)
            await message.answer(
                f"Новий канал не збережено: CHANNEL_NOT_ACCESSIBLE "
                f"({type(exc).__name__}). Старий канал залишився активним."
            )
            return
        except Exception as exc:
            pending_channel.discard(message.chat.id)
            logger.exception("Unexpected Autopost channel validation failure")
            await message.answer(
                "Новий канал не збережено: CHANNEL_NOT_ACCESSIBLE. "
                "Старий канал залишився активним."
            )
            return
        ok, code, channel = await service.set_channel(chat.id)
        pending_channel.discard(message.chat.id)
        if ok:
            await message.answer(
                f"Канал перевірено і збережено: {channel['title']} ({channel['channel_id']})."
            )
        else:
            await message.answer(f"Новий канал не збережено: {code}")

    @router.message(Command("autopost_schedule"))
    async def schedule_status(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        scheduler = await database.get_scheduler()
        await message.answer(
            f"Scheduler: {'увімкнено' if scheduler['enabled'] else 'вимкнено'}\n"
            f"Live: {'увімкнено' if scheduler['live_enabled'] else 'вимкнено'}\n"
            f"Polling: {scheduler['cron_hint']}\n"
            f"{'Призупинено' if scheduler['paused'] else 'Не призупинено'}"
        )

    @router.message(Command("autopost_enable"))
    async def enable_autopost(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        await database.set_scheduler(enabled=True, live_enabled=False)
        await message.answer(
            "Autopost увімкнено. Live лишається окремо вимкненим, доки власник його не підтвердить."
        )

    @router.message(Command("autopost_disable"))
    async def disable_autopost(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        await database.set_scheduler(enabled=False, live_enabled=False)
        await message.answer("Autopost і Live вимкнено.")

    @router.message(Command("autopost_pause"))
    async def pause(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        await database.set_scheduler(paused=True)
        await message.answer("Автоматична публікація призупинена.")

    @router.message(Command("autopost_resume"))
    async def resume(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        await database.set_scheduler(paused=False)
        await message.answer("Автоматичну публікацію відновлено для дозволених режимів.")

    @router.message(Command("autopost_history"))
    async def history(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        rows = await database.history()
        if not rows:
            await message.answer("Історія Autopost порожня.")
            return
        lines = ["Історія Autopost:"]
        for row in rows[:10]:
            channel = row["channel_id"]
            channel_label = "не застосовується" if channel is None else channel
            lines.append(
                f"{row['created_at']:%Y-%m-%d %H:%M} · {row['mode']} · "
                f"{row['status']} · channel={channel_label} "
                f"· {row['error_code'] or '-'}"
            )
        await message.answer("\n".join(lines))

    @router.message(Command("autopost_test_history"))
    async def test_history(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        rows = await database.test_history()
        if not rows:
            await message.answer("Історія Test Autopost порожня.")
            return
        lines = ["Історія Test:"]
        for row in rows[:20]:
            channel = row["channel_id"]
            channel_label = "не застосовується" if channel is None else channel
            lines.append(
                f"{row['tested_at']:%Y-%m-%d %H:%M} · channel={channel_label} "
                f"· {row['status']} · {row['error_code'] or '-'}"
            )
        await message.answer("\n".join(lines))

    @router.message(Command("autopost_uncertain"))
    async def uncertain(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        rows = await database.uncertain_attempts()
        if not rows:
            await message.answer("UNCERTAIN attempts відсутні.")
            return
        lines = ["UNCERTAIN attempts:"]
        for row in rows:
            lines.append(
                f"#{row['id']} · {row['created_at']:%Y-%m-%d %H:%M} "
                f"· channel={row['channel_id']} · key={row['content_key'] or '-'} "
                f"· {row['error_code'] or '-'}"
            )
        lines.append(
            "Закриття: /autopost_close_uncertain <id> CLOSE_WITHOUT_RESEND "
            "або MARK_SENT_AFTER_CHECK"
        )
        await message.answer("\n".join(lines))

    @router.message(Command("autopost_close_uncertain"))
    async def close_uncertain(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        parts = (message.text or "").split()
        if len(parts) < 3:
            await message.answer(
                "Використання: /autopost_close_uncertain <id> "
                "CLOSE_WITHOUT_RESEND|MARK_SENT_AFTER_CHECK"
            )
            return
        try:
            attempt_id = int(parts[1])
        except ValueError:
            await message.answer("Некоректний attempt ID.")
            return
        decision = parts[2].upper()
        if decision not in {"CLOSE_WITHOUT_RESEND", "MARK_SENT_AFTER_CHECK"}:
            await message.answer("Некоректне рішення UNCERTAIN.")
            return
        if decision == "MARK_SENT_AFTER_CHECK":
            await message.answer(
                "MARK_SENT_AFTER_CHECK дозволений лише для LIVE після ручної перевірки "
                "Telegram-повідомлення. Для TEST ця дія заборонена."
            )
        closed = await database.close_uncertain(
            attempt_id=attempt_id,
            admin_user_id=message.from_user.id,
            decision=decision,
            note="Admin decision from /autopost_close_uncertain",
        )
        await message.answer(
            f"UNCERTAIN #{attempt_id} закрито рішенням {decision}."
            if closed
            else (
                f"UNCERTAIN #{attempt_id} не знайдено, уже вирішено "
                "або рішення заборонене для цього режиму."
            )
        )

    @router.message(Command("autopost_coverage"))
    async def coverage(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        diagnostics, result = await service.coverage_diagnostic()
        await message.answer(_coverage_diagnostic(result, diagnostics))

    @router.message(Command("autopost_enable_live"))
    async def enable_live(message: Message) -> None:
        if not _owner_authorized(message.from_user.id if message.from_user else None):
            return
        nonce = await database.create_live_confirmation(
            admin_user_id=message.from_user.id,
            ttl_seconds=300,
        )
        confirmation = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="Підтвердити увімкнення Live",
                callback_data=f"autopost:confirm_enable_live:{nonce}",
            )
        ]])
        await message.answer(
            "УВАГА: увімкнення Live потребує окремого підтвердження власника.",
            reply_markup=confirmation,
        )

    @router.message(Command("autopost_disable_live"))
    async def disable_live(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        await database.set_scheduler(live_enabled=False)
        await message.answer("Live вимкнено.")

    @router.message(Command("autopost_settings"))
    async def settings(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        await message.answer(
            "Налаштування доступні через /autopost_regions, /autopost_channel та /autopost_schedule."
        )

    @router.message(F.forward_from_chat)
    async def forwarded_channel(message: Message) -> None:
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        if message.chat.id not in pending_channel:
            return
        chat = message.forward_from_chat
        if chat is None:
            await message.answer("Не вдалося визначити канал із пересланого повідомлення.")
            return
        try:
            ok, code, channel = await service.set_channel(chat.id)
        except Exception as exc:
            logger.exception("Forwarded Autopost channel validation failed")
            pending_channel.discard(message.chat.id)
            await message.answer(
                "Новий канал не збережено: CHANNEL_NOT_ACCESSIBLE. "
                "Старий канал залишився активним."
            )
            return
        pending_channel.discard(message.chat.id)
        if ok:
            await message.answer(f"Канал перевірено і збережено: {channel['title']} ({channel['channel_id']}).")
        else:
            await message.answer(f"Новий канал не збережено: {code}")

    @router.message(F.text)
    async def pending_channel_text(message: Message) -> None:
        if message.chat.id not in pending_channel:
            return
        if not _authorized(message.from_user.id if message.from_user else None):
            return
        await _set_channel_value(message, (message.text or "").strip())

    @router.callback_query(F.data.startswith("autopost:"))
    async def callbacks(callback: CallbackQuery) -> None:
        if not _authorized(callback.from_user.id):
            await callback.answer("Доступ заборонено.", show_alert=True)
            return
        action = (callback.data or "").split(":", 1)[1]
        if (
            (action == "regions" or action.startswith("regions_"))
            and not isinstance(callback.message, Message)
        ):
            await callback.answer("Відкрийте /autopost_regions у приватному чаті.", show_alert=True)
            return
        if action == "status":
            scheduler = await database.get_scheduler()
            channel = await database.get_channel()
            history = await database.history(5)
            await callback.message.answer(
                "Autopost status\n"
                f"Enabled: {'yes' if scheduler['enabled'] else 'no'}\n"
                f"Live: {'enabled' if scheduler['live_enabled'] else 'disabled'}\n"
                f"Paused: {'yes' if scheduler['paused'] else 'no'}\n"
                f"Channel: {channel['channel_id'] if channel else 'not configured'}\n"
                f"Recent attempts: {len(history)}",
                reply_markup=menu(),
            )
        elif action == "regions":
            selected = await database.get_regions()
            region_drafts[(callback.message.chat.id, callback.from_user.id)] = set(selected)
            await callback.message.edit_text(
                _region_selection_text(selected)
                + "\n\nОберіть області, потім перегляньте й підтвердьте зміни.",
                reply_markup=_region_selection_keyboard(set(selected)),
            )
        elif action.startswith("regions_toggle:"):
            key = (callback.message.chat.id, callback.from_user.id)
            draft = region_drafts.get(key)
            slug = action.split(":", 1)[1]
            if draft is None:
                await callback.answer("Вибір застарів. Відкрийте /autopost_regions повторно.", show_alert=True)
                return
            if slug not in REGIONS_BY_SLUG:
                await callback.answer("Невідомий slug області.", show_alert=True)
                return
            if slug in draft:
                draft.remove(slug)
            else:
                draft.add(slug)
            selected = normalize_region_slugs(draft)
            await callback.message.edit_text(
                _region_selection_text(selected)
                + "\n\nОберіть області, потім перегляньте й підтвердьте зміни.",
                reply_markup=_region_selection_keyboard(draft),
            )
        elif action == "regions_clear":
            key = (callback.message.chat.id, callback.from_user.id)
            draft = region_drafts.get(key)
            if draft is None:
                await callback.answer("Вибір застарів. Відкрийте /autopost_regions повторно.", show_alert=True)
                return
            draft.clear()
            await callback.message.edit_text(
                _region_selection_text(())
                + "\n\nОберіть області, потім перегляньте й підтвердьте зміни.",
                reply_markup=_region_selection_keyboard(draft),
            )
        elif action == "regions_review":
            key = (callback.message.chat.id, callback.from_user.id)
            draft = region_drafts.get(key)
            if draft is None:
                await callback.answer("Вибір застарів. Відкрийте /autopost_regions повторно.", show_alert=True)
                return
            selected = normalize_region_slugs(draft)
            await callback.message.edit_text(
                "Підтвердьте збереження вибору:\n" + _region_selection_text(selected),
                reply_markup=_region_selection_keyboard(draft, confirmation=True),
            )
        elif action == "regions_save":
            key = (callback.message.chat.id, callback.from_user.id)
            draft = region_drafts.get(key)
            if draft is None:
                await callback.answer("Вибір застарів. Відкрийте /autopost_regions повторно.", show_alert=True)
                return
            selected = normalize_region_slugs(draft)
            try:
                await database.set_regions(selected)
            except Exception as exc:
                logger.exception(
                    "Could not save Autopost region selection (error_type=%s)",
                    type(exc).__name__,
                )
                await callback.message.edit_text(
                    "Не вдалося зберегти області через помилку Autopost PostgreSQL. "
                    "Зміни залишилися незбереженими; спробуйте ще раз."
                )
                await callback.answer("Налаштування не збережено.", show_alert=True)
                return
            region_drafts.pop(key, None)
            await callback.message.edit_text(
                "Налаштування областей збережено.\n" + _region_selection_text(selected)
            )
        elif action == "regions_cancel":
            key = (callback.message.chat.id, callback.from_user.id)
            if region_drafts.pop(key, None) is None:
                await callback.answer("Вибір застарів. Відкрийте /autopost_regions повторно.", show_alert=True)
                return
            selected = await database.get_regions()
            await callback.message.edit_text("Зміни скасовано.\n" + _region_selection_text(selected))
        elif action == "preview":
            result = await service.preview()
            await callback.message.answer(
                result.text if result.ok else "Preview заблоковано: " + ", ".join(i.code for i in result.issues)
            )
        elif action == "test":
            ok, code, delivery = await service.test_publish()
            if ok and code == "TEST_VALIDATED_NO_SEND":
                await callback.message.answer(
                    "Test пройшов: реальний графік і Coverage перевірено. "
                    "Telegram-повідомлення не надсилалося."
                )
            else:
                await callback.message.answer(
                    f"Test не надіслано: {code}"
                )
        elif action == "channel":
            pending_channel.add(callback.message.chat.id)
            await callback.message.answer("Надішліть @username або numeric chat_id. Також можна переслати повідомлення.")
        elif action == "pause":
            await database.set_scheduler(paused=True)
            await callback.message.answer("Автоматична публікація призупинена.")
        elif action == "resume":
            await database.set_scheduler(paused=False)
            await callback.message.answer("Автоматичну публікацію відновлено.")
        elif action == "enable":
            await database.set_scheduler(enabled=True, live_enabled=False)
            await callback.message.answer(
                "Autopost увімкнено. Live лишається окремо вимкненим, "
                "доки власник його не підтвердить."
            )
        elif action == "disable":
            await database.set_scheduler(enabled=False, live_enabled=False)
            await callback.message.answer("Autopost і Live вимкнено.")
        elif action == "enable_live":
            if not _owner_authorized(callback.from_user.id):
                await callback.answer("Доступ лише власнику.", show_alert=True)
                return
            nonce = await database.create_live_confirmation(
                admin_user_id=callback.from_user.id,
                ttl_seconds=300,
            )
            confirmation = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="Підтвердити увімкнення Live",
                    callback_data=f"autopost:confirm_enable_live:{nonce}",
                )
            ]])
            await callback.message.answer(
                "УВАГА: підтвердьте окремо увімкнення бойового Live.",
                reply_markup=confirmation,
            )
        elif action.startswith("confirm_enable_live"):
            if not _owner_authorized(callback.from_user.id):
                await callback.answer("Доступ лише власнику.", show_alert=True)
                return
            parts = (callback.data or "").split(":")
            nonce = parts[2] if len(parts) >= 3 else ""
            consumed = await database.consume_live_confirmation(
                nonce=nonce,
                admin_user_id=callback.from_user.id,
            )
            if not consumed:
                await callback.message.answer(
                    "Live-підтвердження недійсне, прострочене або вже використане."
                )
                await callback.answer()
                return
            await callback.message.answer(
                "Live увімкнено явним підтвердженням власника. "
                "Загальна публікація все одно буде Strict-блокуватися до підтвердження Manifest."
            )
        elif action == "disable_live":
            await database.set_scheduler(live_enabled=False)
            await callback.message.answer("Live вимкнено.")
        else:
            await callback.answer("Unknown Autopost action.")
        await callback.answer()

    return router
