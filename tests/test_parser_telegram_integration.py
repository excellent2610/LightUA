from __future__ import annotations

import unittest
from datetime import datetime, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch
from zoneinfo import ZoneInfo

import requests

from handlers.graph import (
    _build_compact_graph_messages,
    build_profile_keyboard,
    format_region_outage_summary,
    split_region_outage_summary,
    send_graph_for_user,
)
from handlers.register import RegisterStates, get_router as get_register_router
from handlers.notify import get_router as get_notify_router
from parsing.alerts_parser import (
    AlertsParser,
    DaySchedule,
    RegionUnavailableError,
    ScheduleInterval,
)
from parsing.regions import CITY_REGIONS, STATIC_REGIONS, fetch_regions
from utils.ads import TELEGRAM_MESSAGE_LIMIT, telegram_text_length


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

    def test_region_summary_only_lists_outage_ranges_and_all_profiles(self) -> None:
        today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
        schedules = [
            (
                1,
                1,
                DaySchedule(
                    region_slug="cherkaska-oblast",
                    region_name="Черкаська область",
                    queue=1,
                    subqueue=1,
                    intervals=[
                        ScheduleInterval(time(10), time(12), "off"),
                        ScheduleInterval(time(12), time(14), "on"),
                    ],
                    schedule_date=today,
                ),
            ),
            (
                1,
                2,
                DaySchedule(
                    region_slug="cherkaska-oblast",
                    region_name="Черкаська область",
                    queue=1,
                    subqueue=2,
                    intervals=[],
                    confirmed_empty=True,
                    schedule_date=today,
                ),
            ),
        ]

        text = format_region_outage_summary("Черкаська область", schedules)

        self.assertIn("1.1 🔴 10:00–12:00", text)
        self.assertIn("1.2 🟢 відключень не заплановано", text)
        self.assertNotIn("12:00–14:00", text)
        self.assertIn("1.2", text)

    def test_summary_that_fits_remains_one_message(self) -> None:
        today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
        schedule = DaySchedule(
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=1,
            subqueue=1,
            intervals=[ScheduleInterval(time(10), time(12), "off")],
            schedule_date=today,
            consensus_count=2,
            consensus_verified=True,
        )
        text = format_region_outage_summary("Черкаська область", [(1, 1, schedule)])

        parts = split_region_outage_summary(text)

        self.assertEqual(parts, [text])
        self.assertLessEqual(telegram_text_length(parts[0]), TELEGRAM_MESSAGE_LIMIT)

    def test_worst_case_60_profiles_splits_and_preserves_every_outage(self) -> None:
        today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
        schedules = []
        expected_outages = 0
        for queue in range(1, 61):
            intervals = []
            for hour in range(23):
                intervals.extend(
                    (
                        ScheduleInterval(time(hour), time(hour, 30), "off"),
                        ScheduleInterval(time(hour, 30), time(hour + 1), "on"),
                    )
                )
            intervals.extend(
                (
                    ScheduleInterval(time(23), time(23, 30), "on"),
                    ScheduleInterval(
                        time(23, 30),
                        time(0),
                        "off",
                        ends_at_midnight=True,
                    ),
                )
            )
            expected_outages += 24
            schedules.append(
                (
                    queue,
                    1,
                    DaySchedule(
                        region_slug="kyiv",
                        region_name="Київ",
                        queue=queue,
                        subqueue=1,
                        intervals=intervals,
                        schedule_date=today,
                        consensus_count=2,
                        consensus_verified=True,
                    ),
                )
            )

        full_text = format_region_outage_summary("Київ", schedules)
        parts = split_region_outage_summary(full_text)
        joined = "\n".join(parts)

        twelve_profile_text = format_region_outage_summary(
            "Черкаська область", schedules[:12]
        )
        twelve_profile_parts = split_region_outage_summary(twelve_profile_text)
        self.assertGreater(
            telegram_text_length(twelve_profile_text), TELEGRAM_MESSAGE_LIMIT
        )
        self.assertTrue(
            all(
                telegram_text_length(part) <= TELEGRAM_MESSAGE_LIMIT
                for part in twelve_profile_parts
            )
        )
        self.assertEqual(
            {
                line.partition(" ")[0]
                for part in twelve_profile_parts
                for line in part.splitlines()
                if line.partition(" ")[0].count(".") == 1
            },
            {f"{queue}.1" for queue in range(1, 13)},
        )

        self.assertGreater(telegram_text_length(full_text), TELEGRAM_MESSAGE_LIMIT)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(parts))
        self.assertTrue(
            all(telegram_text_length(part) <= TELEGRAM_MESSAGE_LIMIT for part in parts)
        )
        self.assertEqual(
            {
                line.partition(" ")[0]
                for line in joined.splitlines()
                if line.partition(" ")[0].count(".") == 1
            },
            {f"{queue}.1" for queue in range(1, 61)},
        )
        self.assertEqual(joined.count("23:30–24:00"), 60)
        self.assertEqual(sum(part.count("–") for part in parts), expected_outages)

    def test_summary_splits_a_single_long_queue_only_between_intervals(self) -> None:
        today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
        intervals = []
        for minute in range(0, 1440, 2):
            intervals.append(
                ScheduleInterval(
                    time(minute // 60, minute % 60),
                    time((minute + 1) // 60, (minute + 1) % 60),
                    "off",
                )
            )
            end_minute = minute + 2
            intervals.append(
                ScheduleInterval(
                    time((minute + 1) // 60, (minute + 1) % 60),
                    time(0) if end_minute == 1440 else time(end_minute // 60, end_minute % 60),
                    "on",
                    ends_at_midnight=end_minute == 1440,
                )
            )
        schedule = DaySchedule(
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=1,
            subqueue=1,
            intervals=intervals,
            schedule_date=today,
            consensus_count=2,
            consensus_verified=True,
        )

        parts = split_region_outage_summary(
            format_region_outage_summary("Черкаська область", [(1, 1, schedule)])
        )

        self.assertGreater(len(parts), 1)
        self.assertTrue(all(telegram_text_length(part) <= TELEGRAM_MESSAGE_LIMIT for part in parts))
        self.assertEqual(sum(part.count("00:00–00:01") for part in parts), 1)
        self.assertTrue(any("(продовження)" in part for part in parts))

    def test_unconfirmed_schedule_has_no_row_warning_and_keeps_consensus_metadata(self) -> None:
        today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
        schedule = DaySchedule(
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=1,
            subqueue=1,
            intervals=[ScheduleInterval(time(10), time(12), "off")],
            schedule_date=today,
            source_name="e-grafik.pp.ua",
            consensus_count=1,
            consensus_verified=False,
        )

        text = format_region_outage_summary("Черкаська область", [(1, 1, schedule)])

        self.assertNotIn("не підтверджено кількома джерелами", text)
        self.assertEqual(schedule.consensus_count, 1)
        self.assertFalse(schedule.consensus_verified)


class PermanentProfileKeyboardTests(unittest.IsolatedAsyncioTestCase):
    async def test_area_handler_aggregates_current_database_region(self) -> None:
        today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
        current_user = {
            "profile": SimpleNamespace(
                telegram_id=456,
                region_slug="cherkaska-oblast",
                region_name="Черкаська область",
                queue=4,
                subqueue=2,
            )
        }
        profiles_by_region = {
            "cherkaska-oblast": ((1, 1), (4, 2)),
            "kyiv": ((7, 1),),
        }
        schedules = {
            ("cherkaska-oblast", 1, 1): DaySchedule(
                region_slug="cherkaska-oblast",
                region_name="Черкаська область",
                queue=1,
                subqueue=1,
                intervals=[ScheduleInterval(time(0), time(12), "off")],
                schedule_date=today,
            ),
            ("cherkaska-oblast", 4, 2): DaySchedule(
                region_slug="cherkaska-oblast",
                region_name="Черкаська область",
                queue=4,
                subqueue=2,
                intervals=[ScheduleInterval(time(12), time(18), "off")],
                schedule_date=today,
            ),
            ("kyiv", 7, 1): DaySchedule(
                region_slug="kyiv",
                region_name="Київ",
                queue=7,
                subqueue=1,
                intervals=[ScheduleInterval(time(18), time(23), "off")],
                schedule_date=today,
            ),
        }
        parser = SimpleNamespace(
            supported_profiles=Mock(side_effect=lambda region: profiles_by_region[region]),
            get_schedule=Mock(
                side_effect=lambda region, queue, subqueue: schedules[
                    (region, queue, subqueue)
                ]
            ),
        )
        db = SimpleNamespace(
            get_user=AsyncMock(side_effect=lambda _: current_user["profile"])
        )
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
            handler = next(
                item.callback
                for item in router.message.handlers
                if item.callback.__name__ == "area_command"
            )
            await handler(message)
            current_user["profile"] = SimpleNamespace(
                telegram_id=456,
                region_slug="kyiv",
                region_name="Київ",
                queue=7,
                subqueue=1,
            )
            await handler(message)

        self.assertEqual(
            parser.supported_profiles.call_args_list,
            [call("cherkaska-oblast"), call("kyiv")],
        )
        self.assertCountEqual(
            parser.get_schedule.call_args_list,
            [
                call("cherkaska-oblast", 1, 1),
                call("cherkaska-oblast", 4, 2),
                call("kyiv", 7, 1),
            ],
        )
        texts = [send.args[2] for send in ad_manager.send_with_ad.await_args_list]
        self.assertEqual(len(texts), 2)
        self.assertIn("1.1 🔴", texts[0])
        self.assertIn("4.2 🔴", texts[0])
        self.assertNotIn("7.1", texts[0])
        self.assertIn("7.1 🔴", texts[1])
        self.assertNotIn("1.1", texts[1])
        for send in ad_manager.send_with_ad.await_args_list:
            self.assertTrue(send.kwargs["reply_markup"].is_persistent)

    async def test_queue_handler_uses_only_current_database_profile(self) -> None:
        today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
        current_user = {
            "profile": SimpleNamespace(
                region_slug="cherkaska-oblast",
                region_name="Черкаська область",
                queue=4,
                subqueue=2,
            )
        }
        schedules = {
            ("cherkaska-oblast", 4, 2): DaySchedule(
                region_slug="cherkaska-oblast",
                region_name="Черкаська область",
                queue=4,
                subqueue=2,
                intervals=[ScheduleInterval(time(10), time(12), "off")],
                schedule_date=today,
            ),
            ("kyiv", 7, 1): DaySchedule(
                region_slug="kyiv",
                region_name="Київ",
                queue=7,
                subqueue=1,
                intervals=[ScheduleInterval(time(20), time(22), "off")],
                schedule_date=today,
            ),
        }
        parser = SimpleNamespace(
            supported_profiles=Mock(side_effect=AssertionError("aggregate path called")),
            get_schedule=Mock(
                side_effect=lambda region, queue, subqueue: schedules[
                    (region, queue, subqueue)
                ]
            ),
            get_cached_schedule=Mock(return_value=None),
        )
        db = SimpleNamespace(
            get_user=AsyncMock(side_effect=lambda _: current_user["profile"])
        )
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
            queue_handler = next(
                item.callback
                for item in router.message.handlers
                if item.callback.__name__ == "queue_command"
            )
            await queue_handler(message)
            current_user["profile"] = SimpleNamespace(
                region_slug="kyiv",
                region_name="Київ",
                queue=7,
                subqueue=1,
            )
            await queue_handler(message)
            current_user["profile"] = None
            await queue_handler(message)

        self.assertEqual(
            parser.get_schedule.call_args_list,
            [call("cherkaska-oblast", 4, 2), call("kyiv", 7, 1)],
        )
        texts = [send.args[2] for send in ad_manager.send_with_ad.await_args_list]
        self.assertEqual(len(texts), 3)
        self.assertIn("4.2", texts[0])
        self.assertNotIn("1.1 🔴", texts[0])
        self.assertIn("7.1", texts[1])
        self.assertNotIn("Черкаська", texts[1])
        self.assertIn("Спочатку оберіть", texts[2])
        for send in ad_manager.send_with_ad.await_args_list:
            self.assertTrue(send.kwargs["reply_markup"].is_persistent)

    async def test_graph_command_keeps_profile_keyboard_without_restarting(self) -> None:
        today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
        user = SimpleNamespace(
            telegram_id=456,
            region_slug="cherkaska-oblast",
            region_name="Черкаська область",
            queue=4,
            subqueue=2,
        )
        schedule = DaySchedule(
            region_slug=user.region_slug,
            region_name=user.region_name,
            queue=user.queue,
            subqueue=user.subqueue,
            intervals=[ScheduleInterval(time(0), time(12), "off")],
            schedule_date=today,
        )
        db = SimpleNamespace(get_user=AsyncMock(return_value=user))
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

        with (
            patch("handlers.graph.get_ad_manager", return_value=ad_manager),
            patch(
                "handlers.graph.now_kyiv",
                return_value=datetime.now(ZoneInfo("Europe/Kyiv")),
            ),
        ):
            router = get_router(db=db, parser=parser)
            graph_handler = next(
                item.callback
                for item in router.message.handlers
                if item.callback.__name__ == "graph_command"
            )
            await graph_handler(message)

        sends = ad_manager.send_with_ad.await_args_list
        self.assertTrue(sends)
        self.assertTrue(sends[0].kwargs["reply_markup"].is_persistent)
        self.assertTrue(
            all("reply_markup" not in send.kwargs for send in sends[1:])
        )
        self.assertTrue(all("4.2" in send.args[2] for send in sends))

    async def test_area_handler_sends_all_utf16_safe_parts_with_keyboard(self) -> None:
        user = SimpleNamespace(
            telegram_id=456,
            region_slug="kyiv",
            region_name="Київ",
            queue=1,
            subqueue=1,
        )
        db = SimpleNamespace(get_user=AsyncMock(return_value=user))
        today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
        profiles = tuple((queue, 1) for queue in range(1, 61))

        def make_schedule(region, queue, subqueue):
            intervals = []
            for hour in range(23):
                intervals.extend(
                    (
                        ScheduleInterval(time(hour), time(hour, 30), "off"),
                        ScheduleInterval(time(hour, 30), time(hour + 1), "on"),
                    )
                )
            intervals.extend(
                (
                    ScheduleInterval(time(23), time(23, 30), "on"),
                    ScheduleInterval(time(23, 30), time(0), "off", ends_at_midnight=True),
                )
            )
            return DaySchedule(
                region_slug=region,
                region_name="Київ",
                queue=queue,
                subqueue=subqueue,
                intervals=intervals,
                schedule_date=today,
                consensus_count=2,
                consensus_verified=True,
            )

        parser = SimpleNamespace(
            supported_profiles=Mock(return_value=profiles),
            get_schedule=Mock(side_effect=make_schedule),
        )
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
            area_handler = next(
                item.callback
                for item in router.message.handlers
                if item.callback.__name__ == "area_command"
            )
            await area_handler(message)

        sends = ad_manager.send_with_ad.await_args_list
        self.assertGreater(len(sends), 1)
        texts = [send.args[2] for send in sends]
        self.assertTrue(all(texts))
        self.assertTrue(
            all(telegram_text_length(text) <= TELEGRAM_MESSAGE_LIMIT for text in texts)
        )
        joined = "\n".join(texts)
        self.assertTrue(all(f"{queue}.1 🔴" in joined for queue in range(1, 61)))
        self.assertEqual(sum(text.count("–") for text in texts), 60 * 24)
        self.assertTrue(sends[0].kwargs["reply_markup"].is_persistent)
        self.assertEqual(
            [
                [button.text for button in row]
                for row in sends[0].kwargs["reply_markup"].keyboard
            ],
            [["Область", "Черга"]],
        )
        self.assertTrue(
            all("reply_markup" not in send.kwargs for send in sends[1:])
        )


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
            text="/start",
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

        register_router = get_register_router(db)
        with patch("handlers.register.fetch_regions", return_value=list(STATIC_REGIONS)):
            await register_router.message.handlers[0].callback(message, state)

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
        completion_markup = subqueue_message.answer.await_args.kwargs["reply_markup"]
        self.assertTrue(completion_markup.is_persistent)
        self.assertEqual(
            [[button.text for button in row] for row in completion_markup.keyboard],
            [["Область", "Черга"]],
        )


if __name__ == "__main__":
    unittest.main()
