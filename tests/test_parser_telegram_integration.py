from __future__ import annotations

import unittest
from datetime import datetime, time
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock, call, patch
from zoneinfo import ZoneInfo

import requests

from handlers.graph import (
    _build_compact_graph_messages,
    build_profile_keyboard,
    send_graph_for_user,
)
from handlers.register import RegisterStates, get_router as get_register_router
from handlers.start import get_router as get_start_router
from handlers.notify import get_router as get_notify_router
from parsing.alerts_parser import (
    AlertsParser,
    DaySchedule,
    RegionUnavailableError,
    ScheduleInterval,
)
from parsing.regions import CITY_REGIONS, STATIC_REGIONS, fetch_regions


class CompactGraphMessageTests(unittest.TestCase):
    def test_compact_graph_drops_removed_warning_provenance(self) -> None:
        full_graph_text = "\n".join(
            (
                "📊 Графік на сьогодні (Черкаська область · 4.2)",
                "Поточний стан: 🟢 СВІТЛО Є",
                "🟢 00:00 – 12:00",
                "⚠️ Показано кешований графік. Дані можуть бути неактуальними.",
                "⚠️ Джерела надають різні графіки. Підтвердженого результату немає.",
                "📊 Джерело: e-grafik.pp.ua",
            )
        )

        messages = _build_compact_graph_messages(full_graph_text, "on")
        text = "\n".join(messages)

        self.assertNotIn("Показано кешований графік", text)
        self.assertNotIn("Джерела надають різні графіки", text)
        self.assertIn("📊 Джерело: e-grafik.pp.ua", text)
        self.assertIn("00:00 – 12:00", text)
        self.assertIn("Поточний стан:", text)

    def test_profile_keyboard_has_two_persistent_reply_buttons(self) -> None:
        keyboard = build_profile_keyboard()
        self.assertTrue(keyboard.is_persistent)
        self.assertTrue(keyboard.resize_keyboard)
        self.assertEqual(
            [[button.text for button in row] for row in keyboard.keyboard],
            [["Область", "Черга"]],
        )


class PermanentProfileKeyboardTests(unittest.IsolatedAsyncioTestCase):
    async def test_area_handler_uses_all_supported_profiles_for_current_region(self) -> None:
        today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
        schedules = {}
        for queue, subqueue in ((1, 1), (2, 1)):
            schedules[(queue, subqueue)] = DaySchedule(
                region_slug="lvivska-oblast",
                region_name="Львівська область",
                queue=queue,
                subqueue=subqueue,
                intervals=[ScheduleInterval(time(0), time(12), "on")],
                schedule_date=today,
            )

        parser = SimpleNamespace(
            supported_profiles=Mock(return_value=((1, 1), (2, 1))),
            get_schedule=Mock(side_effect=lambda region, queue, subqueue: schedules[(queue, subqueue)]),
            get_cached_schedule=Mock(return_value=None),
        )
        user = SimpleNamespace(
            region_slug="lvivska-oblast",
            region_name="Львівська область",
            queue=1,
            subqueue=1,
        )
        db = SimpleNamespace(get_user=AsyncMock(return_value=user))
        ad_manager = SimpleNamespace(send_with_ad=AsyncMock())
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=456),
            bot=object(),
            chat=SimpleNamespace(id=123),
        )

        from handlers.graph import get_router

        with (
            patch("handlers.graph.get_ad_manager", return_value=ad_manager),
            patch("handlers.graph.now_kyiv", return_value=datetime.now(ZoneInfo("Europe/Kyiv"))),
        ):
            router = get_router(db=db, parser=parser)
            handler = router.message.handlers[1].callback
            await handler(message)

        self.assertEqual(parser.get_schedule.call_count, 2)
        self.assertEqual(
            {call.args[1:] for call in parser.get_schedule.call_args_list},
            {(1, 1), (2, 1)},
        )
        ad_manager.send_with_ad.assert_has_awaits([
            call(ANY, 123, ANY, telegram_id=456),
            call(ANY, 123, ANY, telegram_id=456),
        ])

    async def test_queue_handler_uses_selected_profile_and_missing_profile_is_safe(self) -> None:
        user = SimpleNamespace(
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=4,
            subqueue=2,
        )
        db = SimpleNamespace(get_user=AsyncMock(return_value=user))
        today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
        schedule = DaySchedule(
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=4,
            subqueue=2,
            intervals=[ScheduleInterval(time(0), time(12), "on")],
            schedule_date=today,
        )
        parser = SimpleNamespace(
            get_schedule=Mock(return_value=schedule),
            get_cached_schedule=Mock(return_value=None),
        )
        ad_manager = SimpleNamespace(send_with_ad=AsyncMock())
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=456),
            bot=object(),
            chat=SimpleNamespace(id=123),
        )

        from handlers.graph import get_router

        with patch("handlers.graph.get_ad_manager", return_value=ad_manager):
            router = get_router(db=db, parser=parser)
            queue_handler = router.message.handlers[2].callback
            with patch("handlers.graph.now_kyiv", return_value=datetime.now(ZoneInfo("Europe/Kyiv"))):
                await queue_handler(message)

            db.get_user = AsyncMock(return_value=None)
            await queue_handler(message)

        missing_text = ad_manager.send_with_ad.await_args_list[-1].args[2]
        parser.get_schedule.assert_called_once_with("cherkaska-oblast", 4, 2)
        self.assertIn("Спочатку оберіть", missing_text)


class ParserTelegramIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def _send_with_parser(self, parser):
        user = SimpleNamespace(
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=4,
            subqueue=2,
        )
        db = SimpleNamespace(get_user=AsyncMock(return_value=user))
        ad_manager = SimpleNamespace(send_with_ad=AsyncMock())
        message = SimpleNamespace(
            bot=object(),
            chat=SimpleNamespace(id=123),
        )
        await send_graph_for_user(
            message=message,
            db=db,
            parser=parser,
            telegram_id=456,
            ad_manager=ad_manager,
        )
        return ad_manager.send_with_ad.await_args.args[2]

    async def test_graph_uses_multisource_fallback_and_shows_unverified_source(self) -> None:
        today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
        schedule = DaySchedule(
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=4,
            subqueue=2,
            intervals=[ScheduleInterval(time(0), time(12), "on")],
            schedule_date=today,
            source_name="e-grafik.pp.ua",
            consensus_count=2,
            consensus_verified=False,
        )
        parser = SimpleNamespace(
            get_schedule=Mock(return_value=schedule),
            get_cached_schedule=Mock(return_value=None),
        )
        with patch("handlers.graph.now_kyiv", return_value=datetime.now(ZoneInfo("Europe/Kyiv"))):
            text = await self._send_with_parser(parser)
        self.assertIn("e-grafik.pp.ua", text)
        self.assertIn("незалежність не перевірена", text)
        self.assertNotIn("Підтверджено 2 джерелами", text)
        parser.get_cached_schedule.assert_not_called()

    async def test_graph_omits_cached_warning_for_legacy_fallback(self) -> None:
        today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
        cached = DaySchedule(
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=4,
            subqueue=2,
            intervals=[ScheduleInterval(time(0), time(12), "on")],
            schedule_date=today,
            stale=True,
        )
        parser = SimpleNamespace(
            get_schedule=Mock(side_effect=RegionUnavailableError("offline")),
            get_cached_schedule=Mock(return_value=cached),
        )
        with patch("handlers.graph.now_kyiv", return_value=datetime.now(ZoneInfo("Europe/Kyiv"))):
            text = await self._send_with_parser(parser)
        self.assertNotIn("Показано кешований графік", text)
        self.assertIn("📊 Джерело: alerts.org.ua", text)
        parser.get_cached_schedule.assert_called_once()

    async def test_graph_reports_unavailable_without_leaking_technical_error(self) -> None:
        parser = SimpleNamespace(
            get_schedule=Mock(side_effect=RegionUnavailableError("raw HTTP 403")),
            get_cached_schedule=Mock(return_value=None),
        )
        with patch("handlers.graph.now_kyiv", return_value=datetime.now(ZoneInfo("Europe/Kyiv"))):
            text = await self._send_with_parser(parser)
        self.assertIn("тимчасово недоступна", text)
        self.assertNotIn("403", text)


class StartRegionFallbackTests(unittest.TestCase):
    def test_start_region_list_does_not_require_alerts_org(self) -> None:
        from parsing import regions

        old_cache = regions._cache_payload
        regions._cache_payload = None
        try:
            with patch("parsing.regions.requests.get", side_effect=requests.ConnectionError("offline")):
                available = fetch_regions(timeout_seconds=1, force_refresh=True)
            self.assertIn("cherkaska-oblast", {region.slug for region in available})
            self.assertIn("kyiv", {region.slug for region in available})
            self.assertEqual(len(available), len(STATIC_REGIONS) + len(CITY_REGIONS))
        finally:
            regions._cache_payload = old_cache


class NotifyParserIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_notify_on_uses_2200_midnight_ending_interval(self) -> None:
        kyiv = ZoneInfo("Europe/Kyiv")
        now = datetime(2026, 10, 17, 21, 54, 30, tzinfo=kyiv)
        schedule = DaySchedule(
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=4,
            subqueue=2,
            intervals=[
                ScheduleInterval(time(0), time(22), "on"),
                ScheduleInterval(time(22), time(0), "off", ends_at_midnight=True),
            ],
            schedule_date=now.date(),
        )
        parser = SimpleNamespace(get_schedule=Mock(return_value=schedule))
        user = SimpleNamespace(
            telegram_id=123,
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=4,
            subqueue=2,
        )
        db = SimpleNamespace(
            get_user=AsyncMock(return_value=user),
            set_notifications=AsyncMock(return_value=True),
        )
        ad_manager = SimpleNamespace(send_with_ad=AsyncMock())
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=123),
            bot=object(),
            chat=SimpleNamespace(id=123),
        )
        with (
            patch("handlers.notify.get_ad_manager", return_value=ad_manager),
            patch("handlers.notify.now_kyiv", return_value=now),
        ):
            router = get_notify_router(db=db, parser=parser)
            handler = router.message.handlers[1].callback
            await handler(message)

        text = ad_manager.send_with_ad.await_args.args[2]
        self.assertEqual(
            text,
            "🔔 Сповіщення увімкнено!\n\n"
            "Черкаська область · Черга 4.2\n"
            "Попередження за 5 хв.\n\n"
            "Найближче попередження:\n"
            "21:55 · ВІДКЛЮЧЕННЯ\n"
            "Інтервал: 22:00 – 24:00",
        )

    async def test_notify_on_omits_interval_for_midnight_transition(self) -> None:
        kyiv = ZoneInfo("Europe/Kyiv")
        now = datetime(2026, 10, 17, 23, 49, tzinfo=kyiv)
        schedule = DaySchedule(
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=4,
            subqueue=2,
            intervals=[
                ScheduleInterval(time(0), time(10), "on"),
                ScheduleInterval(time(10), time(0), "off", ends_at_midnight=True),
            ],
            schedule_date=now.date(),
        )
        parser = SimpleNamespace(get_schedule=Mock(return_value=schedule))
        user = SimpleNamespace(
            telegram_id=123,
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=4,
            subqueue=2,
        )
        db = SimpleNamespace(
            get_user=AsyncMock(return_value=user),
            set_notifications=AsyncMock(return_value=True),
        )
        ad_manager = SimpleNamespace(send_with_ad=AsyncMock())
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=123),
            bot=object(),
            chat=SimpleNamespace(id=123),
        )
        with (
            patch("handlers.notify.get_ad_manager", return_value=ad_manager),
            patch("handlers.notify.now_kyiv", return_value=now),
        ):
            router = get_notify_router(db=db, parser=parser)
            handler = router.message.handlers[1].callback
            await handler(message)

        text = ad_manager.send_with_ad.await_args.args[2]
        self.assertEqual(
            text,
            "🔔 Сповіщення увімкнено!\n\n"
            "Черкаська область · Черга 4.2\n"
            "Попередження за 5 хв.\n\n"
            "Найближче попередження:\n"
            "23:55 · СВІТЛО Є",
        )

    async def test_notify_on_queue_42_calculates_next_outage(self) -> None:
        today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
        schedule = DaySchedule(
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=4,
            subqueue=2,
            intervals=[
                ScheduleInterval(time(0), time(16), "on"),
                ScheduleInterval(time(16), time(19), "off"),
                ScheduleInterval(time(19), time(22), "on"),
                ScheduleInterval(time(22), time(0), "off", ends_at_midnight=True),
            ],
            schedule_date=today,
        )
        parser = SimpleNamespace(get_schedule=Mock(return_value=schedule))
        user = SimpleNamespace(
            telegram_id=123,
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=4,
            subqueue=2,
        )
        db = SimpleNamespace(
            get_user=AsyncMock(return_value=user),
            set_notifications=AsyncMock(return_value=True),
        )
        ad_manager = SimpleNamespace(send_with_ad=AsyncMock())
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=123),
            bot=object(),
            chat=SimpleNamespace(id=123),
        )
        now = datetime.combine(today, time(14, 0), tzinfo=ZoneInfo("Europe/Kyiv"))
        with (
            patch("handlers.notify.get_ad_manager", return_value=ad_manager),
            patch("handlers.notify.now_kyiv", return_value=now),
        ):
            router = get_notify_router(db=db, parser=parser)
            handler = router.message.handlers[1].callback
            await handler(message)

        text = ad_manager.send_with_ad.await_args.args[2]
        self.assertIn("15:55 · ВІДКЛЮЧЕННЯ", text)
        self.assertIn("Інтервал: 16:00 – 19:00", text)

    async def test_notify_on_uses_shared_parser(self) -> None:
        today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
        schedule = DaySchedule(
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=4,
            subqueue=2,
            intervals=[
                ScheduleInterval(time(0), time(12), "on"),
                ScheduleInterval(time(12), time(18), "off"),
                ScheduleInterval(time(18), time(0), "on", ends_at_midnight=True),
            ],
            schedule_date=today,
        )
        parser = SimpleNamespace(get_schedule=Mock(return_value=schedule))
        user = SimpleNamespace(
            telegram_id=123,
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=4,
            subqueue=2,
        )
        db = SimpleNamespace(
            get_user=AsyncMock(return_value=user),
            set_notifications=AsyncMock(return_value=True),
        )
        ad_manager = SimpleNamespace(send_with_ad=AsyncMock())
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=123),
            bot=object(),
            chat=SimpleNamespace(id=123),
        )
        with patch("handlers.notify.get_ad_manager", return_value=ad_manager):
            router = get_notify_router(db=db, parser=parser)
            handler = router.message.handlers[1].callback
            await handler(message)

        parser.get_schedule.assert_called_once_with("cherkaska-oblast", 4, 2)
        self.assertIn("Сповіщення увімкнено", ad_manager.send_with_ad.await_args.args[2])

    async def test_notify_on_does_not_calculate_warning_from_cached_schedule(self) -> None:
        today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
        schedule = DaySchedule(
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=4,
            subqueue=2,
            intervals=[ScheduleInterval(time(0), time(12), "on")],
            schedule_date=today,
            stale=True,
        )
        parser = SimpleNamespace(get_schedule=Mock(return_value=schedule))
        user = SimpleNamespace(
            telegram_id=123,
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=4,
            subqueue=2,
        )
        db = SimpleNamespace(
            get_user=AsyncMock(return_value=user),
            set_notifications=AsyncMock(return_value=True),
        )
        ad_manager = SimpleNamespace(send_with_ad=AsyncMock())
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=123),
            bot=object(),
            chat=SimpleNamespace(id=123),
        )
        with patch("handlers.notify.get_ad_manager", return_value=ad_manager):
            router = get_notify_router(db=db, parser=parser)
            handler = router.message.handlers[1].callback
            await handler(message)

        db.set_notifications.assert_awaited_once_with(123, True)
        text = ad_manager.send_with_ad.await_args.args[2]
        self.assertIn("Актуальний графік тимчасово недоступний", text)
        self.assertNotIn("Найближче попередження:\n", text)

    async def test_notify_off_disables_notifications_without_fetching_schedule(self) -> None:
        user = SimpleNamespace(telegram_id=123)
        db = SimpleNamespace(
            get_user=AsyncMock(return_value=user),
            set_notifications=AsyncMock(return_value=True),
        )
        parser = SimpleNamespace(get_schedule=Mock())
        ad_manager = SimpleNamespace(send_with_ad=AsyncMock())
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=123),
            bot=object(),
            chat=SimpleNamespace(id=123),
        )
        with patch("handlers.notify.get_ad_manager", return_value=ad_manager):
            router = get_notify_router(db=db, parser=parser)
            handler = next(
                item.callback
                for item in router.message.handlers
                if item.callback.__name__ == "notify_off"
            )
            await handler(message)

        db.set_notifications.assert_awaited_once_with(123, False)
        parser.get_schedule.assert_not_called()
        self.assertIn("Сповіщення вимкнено", ad_manager.send_with_ad.await_args.args[2])


class RegistrationFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_unmapped_region_is_rejected_before_queue_selection(self) -> None:
        parser = AlertsParser()
        try:
            state = Mock()
            state.get_data = AsyncMock(return_value={
                "region_session": "token",
                "region_map": {
                    "dnipropetrovska-oblast": "Дніпропетровська область",
                },
            })
            state.update_data = AsyncMock()
            state.set_state = AsyncMock()
            callback = SimpleNamespace(
                data="region:token:dnipropetrovska-oblast",
                from_user=SimpleNamespace(id=777001),
                message=SimpleNamespace(edit_reply_markup=AsyncMock()),
                answer=AsyncMock(),
            )

            router = get_register_router(SimpleNamespace(), parser=parser)
            await router.callback_query.handlers[0].callback(callback, state)

            state.update_data.assert_not_awaited()
            state.set_state.assert_not_awaited()
            callback.answer.assert_awaited_once()
            self.assertIn("підтвердженого маршруту", callback.answer.await_args.args[0])
        finally:
            parser.close()

    async def test_unmapped_queue_is_not_saved_to_profile(self) -> None:
        parser = AlertsParser()
        try:
            state = Mock()
            state.get_data = AsyncMock(return_value={
                "region_slug": "kyiv",
                "region_name": "м. Київ",
                "queue": 60,
            })
            db = SimpleNamespace(upsert_user_registration=AsyncMock())
            message = SimpleNamespace(
                from_user=SimpleNamespace(id=777002),
                text="2",
                answer=AsyncMock(),
            )

            router = get_register_router(db, parser=parser)
            await router.message.handlers[3].callback(message, state)

            db.upsert_user_registration.assert_not_awaited()
            message.answer.assert_awaited_once()
            self.assertIn("немає підтвердженого маршруту", message.answer.await_args.args[0])
        finally:
            parser.close()

    async def test_start_region_queue_flow_persists_exact_profile(self) -> None:
        telegram_id = 987654321
        state = Mock()
        state.get_data = AsyncMock(return_value={})
        state.clear = AsyncMock()
        state.update_data = AsyncMock()
        state.set_state = AsyncMock()
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=telegram_id),
            chat=SimpleNamespace(id=telegram_id),
            bot=SimpleNamespace(edit_message_reply_markup=AsyncMock()),
            answer=AsyncMock(return_value=SimpleNamespace(message_id=1234)),
        )
        db = SimpleNamespace(
            get_user=AsyncMock(return_value=None),
            upsert_user_registration=AsyncMock(),
            delete_last_state=AsyncMock(),
        )

        with (
            patch("handlers.start.get_ad_manager", return_value=Mock()),
            patch("handlers.register.fetch_regions", return_value=list(STATIC_REGIONS)),
        ):
            start_router = get_start_router(db, parser=Mock())
            await start_router.message.handlers[0].callback(message, state)

        state.get_data.side_effect = [
            state.update_data.await_args.kwargs,
            {
                "region_slug": "cherkaska-oblast",
                "region_name": "Черкаська область",
                "queue": 4,
            },
        ]
        markup = message.answer.await_args.kwargs["reply_markup"]
        selected_button = next(
            button
            for row in markup.inline_keyboard
            for button in row
            if button.callback_data.endswith(":cherkaska-oblast")
        )
        callback_message = SimpleNamespace(
            edit_reply_markup=AsyncMock(),
            answer=AsyncMock(),
        )
        callback = SimpleNamespace(
            data=selected_button.callback_data,
            from_user=SimpleNamespace(id=telegram_id),
            message=callback_message,
            answer=AsyncMock(),
        )
        register_router = get_register_router(db)
        await register_router.callback_query.handlers[0].callback(callback, state)
        self.assertEqual(state.set_state.await_args_list[-1].args[0], RegisterStates.waiting_queue)

        queue_message = SimpleNamespace(
            from_user=SimpleNamespace(id=telegram_id),
            text="4",
            answer=AsyncMock(),
        )
        await register_router.message.handlers[2].callback(queue_message, state)
        self.assertEqual(state.set_state.await_args_list[-1].args[0], RegisterStates.waiting_subqueue)

        subqueue_message = SimpleNamespace(
            from_user=SimpleNamespace(id=telegram_id),
            text="2",
            answer=AsyncMock(),
        )
        await register_router.message.handlers[3].callback(subqueue_message, state)
        db.upsert_user_registration.assert_awaited_once_with(
            telegram_id=telegram_id,
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=4,
            subqueue=2,
        )


if __name__ == "__main__":
    unittest.main()
