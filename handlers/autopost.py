from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

from aiogram import Bot, F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from db.database import Database
from db.models import AUTOPOST_REGION_PROFILES, AutopostConfig
from parsing.regions import CITY_REGIONS, STATIC_REGIONS
from services.autopost import is_owner, is_region_eligible, parse_post_time

logger = logging.getLogger(__name__)
_CHANNEL_USERNAME_RE = re.compile(r"^@[A-Za-z][A-Za-z0-9_]{4,31}$")

if TYPE_CHECKING:
    from bot.autopost_scheduler import AutopostScheduler


class AutopostStates(StatesGroup):
    waiting_channel = State()
    waiting_region = State()
    waiting_time = State()
    waiting_confirmation = State()
    waiting_live_confirmation = State()


def _region_names() -> dict[str, str]:
    return {
        region.slug: region.name
        for region in (*STATIC_REGIONS, *CITY_REGIONS)
    }


def _owner_allowed(user_id: int | None, owner_id: int | None) -> bool:
    return is_owner(user_id, owner_id)


async def _verify_channel(bot: Bot, username: str) -> tuple[int | None, str | None]:
    try:
        chat = await bot.get_chat(username)
    except Exception:
        logger.exception("Could not retrieve autopost channel %s", username)
        return None, "Не вдалося перевірити канал. Переконайтеся, що username правильний і бот має до нього доступ."

    chat_type = getattr(chat.type, "value", chat.type)
    if chat_type != "channel":
        return None, "Цей username не належить Telegram-каналу."

    try:
        bot_user = await bot.get_me()
        member = await bot.get_chat_member(chat.id, bot_user.id)
    except Exception:
        logger.exception("Could not inspect bot permissions in channel %s", username)
        return None, (
            "Бот не має доступу до каналу. Додайте його до каналу адміністратором "
            "із правом публікації повідомлень."
        )

    status = getattr(member.status, "value", member.status)
    if status != "administrator":
        return None, "Додайте бота до каналу адміністратором із правом публікації повідомлень."
    if getattr(member, "can_post_messages", False) is not True:
        return None, "Надайте боту право адміністратора «Публікувати повідомлення»."
    return chat.id, None


def _panel_keyboard(
    configs: list[AutopostConfig],
    *,
    has_regions: bool,
    scheduler: AutopostScheduler | None,
):
    builder = InlineKeyboardBuilder()
    builder.button(text="Додати канал", callback_data="autopost:add")
    if scheduler is not None:
        builder.button(text="Запустити Dry-run", callback_data="autopost:dryrun")
    for config in configs:
        if config.enabled:
            builder.button(
                text=f"Вимкнути {config.channel_username}",
                callback_data=f"autopost:disable:{config.id}",
            )
        builder.button(
            text=f"Preview {config.channel_username}",
            callback_data=f"autopost:preview:{config.id}",
        )
    if scheduler is not None and scheduler.mode == "live":
        builder.button(text="Вимкнути Live", callback_data="autopost:live:disable")
    elif (
        scheduler is not None
        and has_regions
        and any(config.enabled for config in configs)
        and all(
            is_region_eligible(config.region_slug)
            for config in configs
            if config.enabled
        )
    ):
        builder.button(
            text="Увімкнути Live…",
            callback_data="autopost:live:request",
        )
    builder.adjust(1)
    if not has_regions:
        builder.row(
            InlineKeyboardButton(
                text="Немає регіонів із підтвердженим coverage",
                callback_data="autopost:coverage",
            )
        )
    return builder.as_markup()


def _format_configs(configs: list[AutopostConfig]) -> str:
    enabled = [config for config in configs if config.enabled]
    if not enabled:
        return "Активних конфігурацій автопостингу немає."
    names = _region_names()
    lines = ["Налаштовані канали:"]
    for config in enabled:
        lines.append(
            f"• {config.channel_username} — {names.get(config.region_slug, config.region_slug)}, "
            f"щодня о {config.post_time} (Europe/Kyiv)"
        )
    return "\n".join(lines)


def get_router(
    *,
    db: Database,
    owner_id: int | None,
    scheduler: AutopostScheduler | None = None,
) -> Router:
    router = Router(name="autopost")

    @router.message(Command("autopost"), StateFilter("*"))
    async def autopost_command(message: Message, state: FSMContext) -> None:
        if not _owner_allowed(
            message.from_user.id if message.from_user else None,
            owner_id,
        ):
            return
        try:
            configs = await db.list_autopost_configs()
        except Exception:
            logger.exception("Could not load autopost configurations")
            await message.answer("Не вдалося завантажити налаштування автопостингу.")
            return
        await state.clear()
        mode = scheduler.mode.upper() if scheduler is not None else "UNAVAILABLE"
        await message.answer(
            f"Режим Autopost: {mode}\n{_format_configs(configs)}",
            reply_markup=_panel_keyboard(
                configs,
                has_regions=any(AUTOPOST_REGION_PROFILES.values()),
                scheduler=scheduler,
            ),
        )

    @router.callback_query(F.data == "autopost:add")
    async def add_channel(callback: CallbackQuery, state: FSMContext) -> None:
        if not _owner_allowed(
            callback.from_user.id if callback.from_user else None,
            owner_id,
        ):
            await callback.answer("Недостатньо прав.", show_alert=True)
            return
        await state.clear()
        await state.set_state(AutopostStates.waiting_channel)
        if callback.message:
            await callback.message.answer("Введіть username каналу, наприклад @testchannel.")
        await callback.answer()

    @router.callback_query(F.data == "autopost:coverage")
    async def coverage_notice(callback: CallbackQuery) -> None:
        if not _owner_allowed(
            callback.from_user.id if callback.from_user else None,
            owner_id,
        ):
            await callback.answer("Недостатньо прав.", show_alert=True)
            return
        await callback.answer(
            "Поки немає областей із незалежно підтвердженою повнотою графіка.",
            show_alert=True,
        )

    @router.callback_query(F.data == "autopost:dryrun")
    async def run_dry_run(callback: CallbackQuery) -> None:
        if not _owner_allowed(
            callback.from_user.id if callback.from_user else None,
            owner_id,
        ):
            await callback.answer("Недостатньо прав.", show_alert=True)
            return
        if scheduler is None:
            await callback.answer("Dry-run недоступний.", show_alert=True)
            return
        try:
            results = await scheduler.run_dry_run()
        except Exception:
            logger.exception("Autopost dry-run failed")
            await callback.answer("Dry-run завершився помилкою.", show_alert=True)
            return
        lines = [
            "Dry-run завершено. Канали не отримували повідомлень; production state не змінювався."
        ]
        if not results:
            lines.append("Активних конфігурацій немає.")
        for config, result in results:
            blockers = ", ".join(item.code for item in result.blockers) or "немає"
            lines.append(
                f"{config.channel_username}: {result.region_slug}; "
                f"daily={result.daily_eligible}; change={result.change_eligible}; "
                f"blockers={blockers}"
            )
        if callback.message:
            await callback.message.answer("\n".join(lines))
        await callback.answer()

    @router.callback_query(F.data.startswith("autopost:preview:"))
    async def preview_config(callback: CallbackQuery) -> None:
        if not _owner_allowed(
            callback.from_user.id if callback.from_user else None,
            owner_id,
        ):
            await callback.answer("Недостатньо прав.", show_alert=True)
            return
        if callback.data is None:
            await callback.answer()
            return
        try:
            config_id = int(callback.data.rsplit(":", maxsplit=1)[1])
        except ValueError:
            await callback.answer("Некоректний ідентифікатор конфігурації.", show_alert=True)
            return
        try:
            config = await db.get_autopost_config(config_id)
            if config is None:
                await callback.answer("Конфігурацію не знайдено.", show_alert=True)
                return
            from services.autopost_preview import AutopostPreviewService

            result = await AutopostPreviewService().preview_config(
                config.region_slug,
                config_id=config.id,
            )
        except Exception:
            logger.exception("Autopost Preview failed for config_id=%s", config_id)
            await callback.answer("Preview завершився помилкою.", show_alert=True)
            return

        if callback.message:
            lines = [
                f"Preview: {result.status}",
                f"Регіон: {result.region_slug}",
                f"Coverage: {'PASS' if result.coverage_ok else 'BLOCKED'}",
                f"Completeness: {result.completeness_ok}",
                f"Freshness: {result.freshness_ok}",
                f"Provenance: {result.provenance_ok}",
                f"Daily eligible: {result.daily_eligible}",
                f"Change eligible: {result.change_eligible}",
            ]
            if result.blockers:
                lines.append(
                    "Блокери: "
                    + ", ".join(blocker.code for blocker in result.blockers)
                )
            await callback.message.answer("\n".join(lines))
            for part in result.parts:
                await callback.message.answer(part)
        await callback.answer()

    @router.callback_query(F.data == "autopost:live:request")
    async def request_live(callback: CallbackQuery, state: FSMContext) -> None:
        if not _owner_allowed(
            callback.from_user.id if callback.from_user else None,
            owner_id,
        ):
            await callback.answer("Недостатньо прав.", show_alert=True)
            return
        if scheduler is None:
            await callback.answer("Live недоступний.", show_alert=True)
            return
        try:
            configs = await db.list_autopost_configs(enabled_only=True)
        except Exception:
            logger.exception("Could not verify configs before Live authorization")
            await callback.answer("Не вдалося перевірити конфігурації.", show_alert=True)
            return
        if (
            not any(AUTOPOST_REGION_PROFILES.values())
            or not configs
            or any(not is_region_eligible(config.region_slug) for config in configs)
        ):
            await callback.answer(
                "Live заблоковано: потрібні активні конфігурації з approved coverage.",
                show_alert=True,
            )
            return
        await state.set_state(AutopostStates.waiting_live_confirmation)
        builder = InlineKeyboardBuilder()
        builder.button(text="Підтвердити Live", callback_data="autopost:live:confirm")
        builder.button(text="Скасувати", callback_data="autopost:live:cancel")
        builder.adjust(1)
        if callback.message:
            await callback.message.answer(
                "Підтверджуєте реальні публікації для активних Autopost-конфігурацій? "
                "Дозвіл діятиме лише до зупинки процесу або ручного вимкнення.",
                reply_markup=builder.as_markup(),
            )
        await callback.answer()

    @router.callback_query(
        AutopostStates.waiting_live_confirmation,
        F.data == "autopost:live:cancel",
    )
    async def cancel_live(callback: CallbackQuery, state: FSMContext) -> None:
        if not _owner_allowed(
            callback.from_user.id if callback.from_user else None,
            owner_id,
        ):
            await callback.answer("Недостатньо прав.", show_alert=True)
            return
        await state.clear()
        await callback.answer("Live не ввімкнено.")

    @router.callback_query(
        AutopostStates.waiting_live_confirmation,
        F.data == "autopost:live:confirm",
    )
    async def confirm_live(callback: CallbackQuery, state: FSMContext) -> None:
        if not _owner_allowed(
            callback.from_user.id if callback.from_user else None,
            owner_id,
        ):
            await callback.answer("Недостатньо прав.", show_alert=True)
            return
        if scheduler is None:
            await state.clear()
            await callback.answer("Live недоступний.", show_alert=True)
            return
        try:
            configs = await db.list_autopost_configs(enabled_only=True)
            if (
                not any(AUTOPOST_REGION_PROFILES.values())
                or not configs
                or any(not is_region_eligible(config.region_slug) for config in configs)
            ):
                raise ValueError("Approved coverage or eligible configs are unavailable")
            scheduler.authorize_live()
        except Exception:
            logger.exception("Live authorization was blocked")
            await state.clear()
            await callback.answer(
                "Live заблоковано: перевірте approved coverage і конфігурації.",
                show_alert=True,
            )
            return
        await state.clear()
        if callback.message:
            await callback.message.answer(
                "Live увімкнено до зупинки процесу або ручного вимкнення."
            )
        await callback.answer()

    @router.callback_query(F.data == "autopost:live:disable")
    async def disable_live(callback: CallbackQuery) -> None:
        if not _owner_allowed(
            callback.from_user.id if callback.from_user else None,
            owner_id,
        ):
            await callback.answer("Недостатньо прав.", show_alert=True)
            return
        if scheduler is None:
            await callback.answer("Live недоступний.", show_alert=True)
            return
        scheduler.disarm_live()
        await callback.answer("Live вимкнено; режим Dry-run активний.", show_alert=True)

    @router.callback_query(F.data.startswith("autopost:disable:"))
    async def disable_config(callback: CallbackQuery) -> None:
        if not _owner_allowed(
            callback.from_user.id if callback.from_user else None,
            owner_id,
        ):
            await callback.answer("Недостатньо прав.", show_alert=True)
            return
        if callback.data is None:
            await callback.answer()
            return
        try:
            config_id = int(callback.data.rsplit(":", maxsplit=1)[1])
        except ValueError:
            await callback.answer("Некоректний ідентифікатор конфігурації.", show_alert=True)
            return
        try:
            changed = await db.disable_autopost_config(config_id)
        except Exception:
            logger.exception("Could not disable autopost config_id=%s", config_id)
            await callback.answer("Не вдалося вимкнути конфігурацію.", show_alert=True)
            return
        if scheduler is not None:
            scheduler.disarm_live()
        await callback.answer(
            "Автопостинг вимкнено." if changed else "Конфігурацію вже вимкнено або не знайдено.",
            show_alert=True,
        )

    @router.message(
        AutopostStates.waiting_channel,
        F.text & ~F.text.startswith("/"),
    )
    async def channel_username(message: Message, state: FSMContext) -> None:
        if not _owner_allowed(
            message.from_user.id if message.from_user else None,
            owner_id,
        ):
            return
        username = (message.text or "").strip()
        if _CHANNEL_USERNAME_RE.fullmatch(username) is None:
            await message.answer("Введіть коректний username каналу у форматі @username.")
            return
        chat_id, error = await _verify_channel(message.bot, username)
        if error is not None or chat_id is None:
            await message.answer(error or "Не вдалося перевірити канал.")
            return
        await state.update_data(channel_username=username, chat_id=chat_id)
        available_regions = _region_names()
        builder = InlineKeyboardBuilder()
        for slug in sorted(available_regions):
            builder.button(
                text=available_regions[slug],
                callback_data=f"autopost:region:{slug}",
            )
        builder.adjust(1)
        await state.set_state(AutopostStates.waiting_region)
        await message.answer(
            "Оберіть регіон для Preview/Dry-run. Live можливий лише після "
            "затвердження повного expected coverage.",
            reply_markup=builder.as_markup(),
        )

    @router.callback_query(
        AutopostStates.waiting_region,
        F.data.startswith("autopost:region:"),
    )
    async def choose_region(callback: CallbackQuery, state: FSMContext) -> None:
        if not _owner_allowed(
            callback.from_user.id if callback.from_user else None,
            owner_id,
        ):
            await callback.answer("Недостатньо прав.", show_alert=True)
            return
        slug = (callback.data or "").rsplit(":", maxsplit=1)[-1]
        if slug not in _region_names():
            await callback.answer("Невідомий регіон.", show_alert=True)
            return
        await state.update_data(region_slug=slug)
        await state.set_state(AutopostStates.waiting_time)
        if callback.message:
            await callback.message.answer("Введіть щоденний час публікації у форматі ГГ:ХХ.")
        await callback.answer()

    @router.message(
        AutopostStates.waiting_time,
        F.text & ~F.text.startswith("/"),
    )
    async def choose_time(message: Message, state: FSMContext) -> None:
        if not _owner_allowed(
            message.from_user.id if message.from_user else None,
            owner_id,
        ):
            return
        value = (message.text or "").strip()
        try:
            parse_post_time(value)
        except ValueError as error:
            await message.answer(str(error))
            return
        data = await state.get_data()
        slug = data.get("region_slug")
        if not isinstance(slug, str) or slug not in _region_names():
            await state.clear()
            await message.answer("Регіон не знайдено. Почніть з /autopost.")
            return
        await state.update_data(post_time=value)
        await state.set_state(AutopostStates.waiting_confirmation)
        names = _region_names()
        builder = InlineKeyboardBuilder()
        builder.button(text="Підтвердити", callback_data="autopost:confirm")
        builder.button(text="Скасувати", callback_data="autopost:cancel")
        builder.adjust(2)
        await message.answer(
            "Перевірте налаштування:\n"
            f"Канал: {data.get('channel_username')}\n"
            f"Область: {names.get(slug, slug)}\n"
            f"Публікація щодня о {value} (Europe/Kyiv)\n\n"
            "Зберегти конфігурацію?",
            reply_markup=builder.as_markup(),
        )

    @router.callback_query(
        AutopostStates.waiting_confirmation,
        F.data == "autopost:cancel",
    )
    async def cancel_creation(callback: CallbackQuery, state: FSMContext) -> None:
        if not _owner_allowed(
            callback.from_user.id if callback.from_user else None,
            owner_id,
        ):
            await callback.answer("Недостатньо прав.", show_alert=True)
            return
        await state.clear()
        if callback.message:
            await callback.message.answer("Створення конфігурації скасовано.")
        await callback.answer()

    @router.callback_query(
        AutopostStates.waiting_confirmation,
        F.data == "autopost:confirm",
    )
    async def confirm_creation(callback: CallbackQuery, state: FSMContext) -> None:
        if not _owner_allowed(
            callback.from_user.id if callback.from_user else None,
            owner_id,
        ):
            await callback.answer("Недостатньо прав.", show_alert=True)
            return
        data = await state.get_data()
        username = data.get("channel_username")
        slug = data.get("region_slug")
        post_time = data.get("post_time")
        chat_id = data.get("chat_id")
        if (
            not isinstance(username, str)
            or not isinstance(slug, str)
            or slug not in _region_names()
            or not isinstance(post_time, str)
            or not isinstance(chat_id, int)
        ):
            await state.clear()
            await callback.answer("Налаштування застаріли. Почніть з /autopost.", show_alert=True)
            return
        verified_chat_id, error = await _verify_channel(callback.bot, username)
        if error is not None or verified_chat_id != chat_id:
            await state.clear()
            await callback.answer(
                error or "Канал змінився після перевірки. Почніть налаштування заново.",
                show_alert=True,
            )
            return
        try:
            config_id = await db.create_autopost_config(
                chat_id=chat_id,
                channel_username=username,
                region_slug=slug,
                post_time=post_time,
            )
        except ValueError as error:
            await state.clear()
            await callback.answer(str(error), show_alert=True)
            return
        except Exception:
            logger.exception("Could not create autopost configuration")
            await callback.answer("Не вдалося зберегти конфігурацію.", show_alert=True)
            return
        if scheduler is not None:
            scheduler.disarm_live()
        await state.clear()
        if callback.message:
            await callback.message.answer(f"Автопостинг налаштовано (конфігурація {config_id}).")
        await callback.answer()

    return router
