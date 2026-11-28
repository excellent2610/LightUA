from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import re
import uuid
from contextlib import suppress
from datetime import date, datetime, timedelta

from aiogram import Bot

from db.database import Database
from db.models import User
from parsing.alerts_parser import AlertsParser, DaySchedule, ParserError, _canonical_day_intervals
from utils.time_utils import KYIV_TZ, is_in_quiet_hours, now_kyiv, parse_hhmm
from utils.notification_schedule import find_next_transition

logger = logging.getLogger(__name__)
_RANGE_RE = re.compile(r"^([🟢🔴])\s+(\d{2}:\d{2})\s*[-–]\s*(\d{2}:\d{2})")
END_OF_DAY_RETRY_SECONDS = 300
MAX_SOURCE_SCHEDULE_AGE = timedelta(hours=36)


class LightStateScheduler:
    def __init__(
        self,
        bot: Bot,
        db: Database,
        parser: AlertsParser,
        interval_seconds: int = 5,
        max_parallel_checks: int = 5,
    ) -> None:
        self._bot = bot
        self._db = db
        self._parser = parser
        self._interval_seconds = interval_seconds
        self._max_parallel_checks = max_parallel_checks
        self._task: asyncio.Task | None = None
        self._last_warning_event_key_by_user: dict[int, str] = {}

    @staticmethod
    def _time_on_day(base: datetime, hhmm: str) -> datetime:
        hour_str, minute_str = hhmm.split(":")
        return base.replace(hour=int(hour_str), minute=int(minute_str), second=0, microsecond=0)

    @staticmethod
    def _cycle_sleep_seconds(started: float, finished: float, interval: int) -> float:
        """Keep a fixed start-to-start cadence without carrying over overruns."""
        return max(0.0, interval - (finished - started))

    def _next_change_from_graph(
        self,
        *,
        full_graph_text: str,
        now: datetime,
        schedule_date: date | None,
    ) -> tuple[datetime, str, str] | None:
        if schedule_date is None or now.tzinfo is None:
            return None
        intervals: list[ScheduleInterval] = []
        for raw_line in full_graph_text.splitlines():
            match = _RANGE_RE.match(raw_line.strip())
            if not match:
                continue
            emoji, start, end = match.groups()
            try:
                start_time = datetime.strptime(start, "%H:%M").time()
                end_time = datetime.strptime(end, "%H:%M").time()
            except ValueError:
                continue
            intervals.append(ScheduleInterval(
                start_time,
                end_time,
                "off" if emoji == "🔴" else "on",
                ends_at_midnight=end == "24:00",
            ))
        schedule = DaySchedule(
            "", "", 0, 0, intervals, schedule_date=schedule_date
        )
        return find_next_transition(schedule, now)

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(self._run(), name="light-state-scheduler")
        logger.info("Scheduler started with interval=%ss", self._interval_seconds)

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task
        logger.info("Scheduler stopped")

    async def _run(self) -> None:
        while True:
            started = asyncio.get_running_loop().time()
            try:
                await self._check_once()
            except Exception:
                logger.exception("Unexpected scheduler failure")

            finished = asyncio.get_running_loop().time()
            sleep_for = self._cycle_sleep_seconds(started, finished, self._interval_seconds)
            await asyncio.sleep(sleep_for)

    async def _check_once(self) -> None:
        users = await self._db.get_users_with_notifications()
        if not users:
            await self._drain_schedule_change_outbox()
            await self._drain_notify_test_outbox()
            return

        profiles: dict[tuple[str, int, int], list[User]] = {}
        for user in users:
            key = (user.region_slug, user.queue, user.subqueue)
            profiles.setdefault(key, []).append(user)
        semaphore = asyncio.Semaphore(self._max_parallel_checks)
        tasks = [
            self._check_profile(key, profile_users, semaphore)
            for key, profile_users in profiles.items()
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                logger.error("Schedule profile check failed", exc_info=(type(result), result, result.__traceback__))
        await self._drain_schedule_change_outbox()
        await self._drain_notify_test_outbox()

    async def _check_profile(
        self,
        profile: tuple[str, int, int],
        users: list[User],
        semaphore: asyncio.Semaphore,
    ) -> None:
        async with semaphore:
            region_slug, queue, subqueue = profile
            now = now_kyiv()
            try:
                schedule = await asyncio.to_thread(
                    self._parser.get_schedule, region_slug, queue, subqueue
                )
                if schedule.stale:
                    logger.info(
                        "Skipping notifications for cached schedule %s %s.%s",
                        region_slug, queue, subqueue,
                    )
                    return
                schedule.region_name = users[0].region_name
                # Use the time of the successful response, not the time before the
                # network request, for state and date-bound decisions.
                now = now_kyiv()
                state = schedule.state_at(now)
            except ParserError:
                logger.warning(
                    "Parser error for profile=(%s, %s.%s)", region_slug, queue, subqueue
                )
                return
            except Exception:
                logger.exception("Unexpected check failure for profile=(%s, %s.%s)", region_slug, queue, subqueue)
                return

            try:
                schedule_json = self._schedule_fingerprint(schedule)
            except (TypeError, ValueError):
                invalid_intervals = [
                    {
                        "start": interval.start.isoformat(),
                        "end": interval.end.isoformat(),
                        "state": interval.state,
                        "ends_at_midnight": interval.ends_at_midnight,
                    }
                    for interval in schedule.intervals
                ]
                logger.exception(
                    "Invalid schedule intervals for profile=(%s, %s.%s): %s",
                    region_slug,
                    queue,
                    subqueue,
                    invalid_intervals,
                )
                return
            snapshot_json = self._schedule_snapshot(schedule, schedule_json)
            source_date = schedule.schedule_date
            observed_date = now.astimezone(KYIV_TZ).date()
            logical_date = source_date or observed_date
            previous_schedule, confirmed, candidate_pending = await self._db.observe_schedule(
                region_slug, queue, subqueue, snapshot_json=snapshot_json,
                fingerprint=schedule_json, logical_date=logical_date,
                source_schedule_date=source_date, observed_date=observed_date,
                recipients=[u.telegram_id for u in users if not is_in_quiet_hours(
                    now, u.quiet_start, u.quiet_end)],
            )
            if previous_schedule is None:
                logger.info("Schedule baseline/candidate stored for %s %s.%s", region_slug, queue, subqueue)
            elif confirmed:
                logger.info("Schedule change confirmed for %s %s.%s", region_slug, queue, subqueue)

            if candidate_pending:
                logger.info(
                    "Skipping user notifications for unconfirmed schedule candidate %s %s.%s",
                    region_slug, queue, subqueue,
                )
                return

            await asyncio.gather(
                *(self._check_user(user=user, schedule=schedule, state=state, now=now) for user in users),
                return_exceptions=True,
            )

    @staticmethod
    def _schedule_fingerprint(schedule: DaySchedule, *, include_midnight_marker: bool = False) -> str:
        # Fingerprint the complete source graph, independently of wall clock or
        # current state. Normalize ordering and duplicate source rows because
        # neither changes the schedule's meaning.
        runs = _canonical_day_intervals(schedule.intervals, default_state=schedule.default_state)
        end_of_day = "24:00" if include_midnight_marker else "00:00"
        data = [(f"{start // 60:02d}:{start % 60:02d}",
                 end_of_day if end == 1440 else f"{end // 60:02d}:{end % 60:02d}", state)
                for start, end, state in runs]
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _schedule_snapshot(schedule: DaySchedule, fingerprint: str) -> str:
        """Persist the full canonical graph together with its source date."""
        return json.dumps(
            {"schedule_date": schedule.schedule_date.isoformat() if schedule.schedule_date else None,
             "intervals": json.loads(fingerprint)},
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @staticmethod
    def _snapshot_parts(snapshot_json: str) -> tuple[date | None, str]:
        """Read current snapshots and legacy interval-list snapshots."""
        try:
            value = json.loads(snapshot_json)
        except (TypeError, json.JSONDecodeError):
            return None, snapshot_json

        if isinstance(value, dict) and "intervals" in value:
            raw_date = value.get("schedule_date")
            try:
                schedule_date = date.fromisoformat(raw_date) if raw_date else None
            except (TypeError, ValueError):
                schedule_date = None
            intervals = value["intervals"]
        else:
            # Snapshots created before schedule dates were included were lists.
            schedule_date = None
            intervals = value
        return schedule_date, json.dumps(intervals, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _format_schedule_update(queue: int, subqueue: int, intervals: list) -> str:
        lines = ["🔄 Графік оновлено!", "", f"⚡ Черга {queue}.{subqueue}"]
        ordered = sorted(intervals, key=lambda item: item[0])
        for start, end, state in ordered:
            if end == "00:00" and start != "00:00":
                end = "24:00"
            label = "світло є" if state == "on" else "без світла"
            emoji = "🟢" if state == "on" else "🔴"
            lines.append(f"{emoji} {start}–{end} ({label})")
        if not ordered:
            lines.append("ℹ️ Інтервали графіка відсутні.")
        lines.extend(["", "📲 Перевірте актуальний графік у боті."])
        return "\n".join(lines)

    async def _notify_schedule_change(
        self, users: list[User], schedule: DaySchedule, now: datetime
    ) -> None:
        eligible = [
            user for user in users
            if not is_in_quiet_hours(now, user.quiet_start, user.quiet_end)
        ]
        if not eligible:
            logger.info(
                "Schedule changed for %s %s.%s; 0 users outside quiet hours",
                schedule.region_slug, schedule.queue, schedule.subqueue,
            )
            return
        current = json.loads(self._schedule_fingerprint(schedule))
        text = self._format_schedule_update(schedule.queue, schedule.subqueue, current)
        errors = 0
        for user in eligible:
            try:
                await self._bot.send_message(chat_id=user.telegram_id, text=text)
            except Exception:
                errors += 1
                logger.exception("Failed to send schedule update to user=%s", user.telegram_id)
        logger.info(
            "Schedule update delivered for %s %s.%s: target=%s sent=%s errors=%s",
            schedule.region_slug, schedule.queue, schedule.subqueue,
            len(eligible), len(eligible) - errors, errors,
        )

    async def _drain_schedule_change_outbox(self) -> None:
        claim = getattr(self._db, "claim_schedule_change_delivery", None)
        if claim is None:
            return
        # Bounded work per scheduler tick; expired leases recover interrupted sends.
        # Keep low-priority schedule-change deliveries from delaying event checks.
        for _ in range(5):
            delivery = await claim()
            if delivery is None:
                break
            try:
                current = json.loads(delivery.current_json)
                curr_intervals = current.get("intervals", current) if isinstance(current, dict) else current
                text = self._format_schedule_update(delivery.queue, delivery.subqueue, curr_intervals)
                await self._bot.send_message(chat_id=delivery.recipient_id, text=text)
            except Exception as exc:
                status = _notification_failure_status(exc)
                delay = _telegram_retry_seconds(exc, delivery.attempt_count)
                if status == "unknown":
                    storage_error = f"unknown:{type(exc).__name__}"
                else:
                    storage_error = f"{_telegram_error_storage(exc)}: {exc}"
                try:
                    await self._db.finish_schedule_change_delivery(
                            delivery.event_id,
                            error=storage_error,
                            retry_seconds=delay,
                            lease_owner=delivery.lease_owner,
                    )
                except Exception:
                    logger.exception("Could not persist schedule outbox retry id=%s", delivery.event_id)
                logger.exception("Schedule outbox delivery failed id=%s", delivery.event_id)
            else:
                await self._db.finish_schedule_change_delivery(
                    delivery.event_id, lease_owner=delivery.lease_owner
                )

    async def _drain_notify_test_outbox(self) -> None:
        claim = getattr(self._db, "claim_notify_test_delivery", None)
        if claim is None:
            return
        for _ in range(5):
            delivery = await claim()
            if delivery is None:
                break
            text = (
                "🧪 ТЕСТ СПОВІЩЕННЯ\n"
                "Це перевірка доставки push-повідомлень.\n\n"
                f"{delivery.region_name} · Черга {delivery.queue}.{delivery.subqueue}\n"
                "Затримка: 5 хв"
            )
            try:
                await self._bot.send_message(chat_id=delivery.telegram_id, text=text)
            except Exception as exc:
                status = _notification_failure_status(exc)
                retry_seconds = _telegram_retry_seconds(exc, delivery.attempt_count)
                if status == "unknown":
                    storage_error = f"unknown:{type(exc).__name__}"
                elif type(exc).__name__ in {
                    "TelegramForbiddenError",
                    "TelegramNotFound",
                    "TelegramUnauthorizedError",
                }:
                    storage_error = f"permanent:{type(exc).__name__}: {exc}"
                else:
                    storage_error = f"{_telegram_error_storage(exc)}: {exc}"
                if storage_error.startswith("permanent:") or storage_error.startswith("confirmed:"):
                    final_status = "dead"
                elif delivery.attempt_count >= 8:
                    final_status = "dead"
                else:
                    final_status = status
                try:
                    await self._db.finish_notify_test_delivery(
                        delivery.event_key,
                        lease_owner=delivery.lease_owner,
                        status=final_status,
                        error=storage_error,
                        retry_seconds=retry_seconds,
                    )
                except Exception:
                    logger.exception("Could not persist notify-test outcome event=%s", delivery.event_key)
            else:
                await self._db.finish_notify_test_delivery(
                    delivery.event_key,
                    lease_owner=delivery.lease_owner,
                    status="sent",
                )

    async def _check_user(self, user: User, schedule: DaySchedule, state: str, now: datetime) -> None:
        await self._send_morning_schedule_if_due(user, schedule, state, now)
        # Send pre-warning 5 minutes before the next scheduled state change.
        try:
            from utils.formatting import format_graph_message

            full_graph_text = format_graph_message(schedule=schedule, current_state=state, now=now)
            local_date = now.astimezone(KYIV_TZ).date()
            source_updated_at = schedule.source_updated_at
            source_is_stale = False
            if source_updated_at is not None:
                if source_updated_at.tzinfo is None:
                    source_is_stale = True
                else:
                    source_age = now.astimezone(KYIV_TZ) - source_updated_at.astimezone(KYIV_TZ)
                    source_is_stale = source_age < timedelta(0) or source_age > MAX_SOURCE_SCHEDULE_AGE
            date_is_usable = schedule.schedule_date is not None and (
                local_date - timedelta(days=1) <= schedule.schedule_date <= local_date + timedelta(days=1)
            )
            next_change = None
            if date_is_usable and not source_is_stale:
                next_change = find_next_transition(schedule, now)
            if next_change is not None and not is_in_quiet_hours(now, user.quiet_start, user.quiet_end):
                start_dt, event_type, interval_text = next_change
                warning_dt = start_dt - timedelta(minutes=5)
                warning_lag_seconds = (now - warning_dt).total_seconds()
                # Catch up only inside the scheduler's fetch/poll latency window.
                # Once warning_dt has passed by more than that window, it is stale.
                if 0 <= warning_lag_seconds <= max(20, self._interval_seconds):
                    start_text = interval_text.split(" – ", 1)[0]
                    end_text = interval_text.split(" – ", 1)[1] if " – " in interval_text else ""
                    payload = (
                        f"warning|{user.telegram_id}|{schedule.region_slug}|"
                        f"{schedule.queue}.{schedule.subqueue}|"
                        f"{start_dt.date().isoformat()}|{start_dt.isoformat()}|{event_type}"
                    )
                    event_key = hashlib.sha256(payload.encode("utf-8")).hexdigest()
                    claimed = False
                    lease_owner = uuid.uuid4().hex
                    try:
                        claimed = await self._db.claim_no_more_outages_notification(
                            event_key=event_key,
                            telegram_id=user.telegram_id,
                            region_slug=schedule.region_slug,
                            queue=schedule.queue,
                            subqueue=schedule.subqueue,
                            schedule_date=start_dt.date(),
                            schedule_fingerprint=self._schedule_fingerprint(schedule),
                            retry_after_seconds=END_OF_DAY_RETRY_SECONDS,
                            event_type="warning",
                            lease_owner=lease_owner,
                        )
                    except Exception:
                        logger.exception("Could not reserve transition warning user=%s", user.telegram_id)
                    if claimed:
                        if event_type == "outage":
                            warning_text = (
                                "⚠️ За 5 хвилин вимкнуть світло\n\n"
                                f"📍 {user.region_name} · Черга {user.queue}.{user.subqueue}\n\n"
                                f"🕒 Очікуваний час: {start_text}\n"
                                f"🕓 Світла не буде з {start_text} до {end_text}\n\n"
                                "За графіком alerts.org.ua."
                            )
                        else:
                            warning_text = (
                                "💡 За 5 хвилин має з'явитися світло\n\n"
                                f"📍 {user.region_name} · Черга {user.queue}.{user.subqueue}\n\n"
                                f"🕒 Очікуваний час: {start_text}\n"
                                f"🕓 Світло буде з {start_text} до {end_text}\n\n"
                                "За графіком alerts.org.ua."
                            )
                        try:
                            await self._bot.send_message(chat_id=user.telegram_id, text=warning_text)
                        except Exception as exc:
                            status = _notification_failure_status(exc)
                            retry_seconds = _telegram_retry_seconds(exc, 1)
                            try:
                                await self._db.finish_no_more_outages_notification(
                                    event_key,
                                    status,
                                    f"{_telegram_error_storage(exc)}: {exc}",
                                    lease_owner=lease_owner,
                                    retry_seconds=retry_seconds,
                                )
                            except Exception:
                                logger.exception("Could not record warning outcome user=%s", user.telegram_id)
                            logger.warning(
                                "Transition warning send failed user=%s status=%s retry_seconds=%s",
                                user.telegram_id, status, retry_seconds,
                            )
                        else:
                            await self._db.finish_no_more_outages_notification(
                                event_key, "sent", lease_owner=lease_owner
                            )
                            self._last_warning_event_key_by_user[user.telegram_id] = (
                                f"{event_type}|{start_dt.isoformat()}"
                            )
        except Exception:
            logger.exception("Failed to process pre-warning for user=%s", user.telegram_id)

        previous = await self._db.get_last_state(user.telegram_id)
        await self._db.upsert_last_state(
            telegram_id=user.telegram_id,
            state=state,
            checked_at_iso=now.isoformat(),
        )

        if previous is None:
            return
        # Retry a previously confirmed Telegram failure on a later cycle. The
        # event store suppresses sent, in-flight, and ambiguous outcomes.
        if state == "on" and not is_in_quiet_hours(now, user.quiet_start, user.quiet_end):
            await self._notify_no_more_outages(user, schedule, previous, now)

    @staticmethod
    def _quiet_end_after(moment: datetime, user: User) -> datetime | None:
        quiet_start = parse_hhmm(user.quiet_start or "")
        quiet_end = parse_hhmm(user.quiet_end or "")
        if quiet_start is None or quiet_end is None or quiet_start == quiet_end:
            return None
        local = moment.astimezone(KYIV_TZ)
        if not is_in_quiet_hours(local, user.quiet_start, user.quiet_end):
            return None
        end_day = local.date()
        if quiet_start > quiet_end and local.time() >= quiet_start:
            end_day += timedelta(days=1)
        return datetime.combine(end_day, quiet_end).replace(tzinfo=KYIV_TZ)

    def _morning_schedule_send_at(self, user: User, schedule_day: date, now: datetime) -> datetime | None:
        target = datetime.combine(schedule_day, datetime.min.time()).replace(
            hour=7, tzinfo=KYIV_TZ
        )
        quiet_start = parse_hhmm(user.quiet_start or "")
        quiet_end = parse_hhmm(user.quiet_end or "")
        if quiet_start is not None and quiet_end is not None:
            if quiet_start == quiet_end:
                return None  # Existing quiet-hours semantics: quiet all day.
            target_end = self._quiet_end_after(target, user)
            if target_end is not None:
                target = target_end

        local_now = now.astimezone(KYIV_TZ)
        if local_now >= target and is_in_quiet_hours(local_now, user.quiet_start, user.quiet_end):
            current_quiet_end = self._quiet_end_after(local_now, user)
            if current_quiet_end is None:
                return None
            target = max(target, current_quiet_end)
        return target

    async def _send_morning_schedule_if_due(
        self, user: User, schedule: DaySchedule, state: str, now: datetime
    ) -> None:
        if not user.notifications_enabled:
            return
        today = now.astimezone(KYIV_TZ).date()
        if schedule.schedule_date != today:
            logger.warning(
                "Morning schedule skipped: date mismatch for user=%s schedule_date=%s today=%s",
                user.telegram_id, schedule.schedule_date, today,
            )
            return
        send_at = self._morning_schedule_send_at(user, today, now)
        if send_at is None or now.astimezone(KYIV_TZ) < send_at:
            return
        if is_in_quiet_hours(now, user.quiet_start, user.quiet_end):
            return

        fetched_at = schedule.fetched_at
        if fetched_at is None or fetched_at.tzinfo is None:
            logger.warning("Morning schedule skipped: missing fetch timestamp for user=%s", user.telegram_id)
            return
        fetched_age = now.astimezone(KYIV_TZ) - fetched_at.astimezone(KYIV_TZ)
        if fetched_age < timedelta(0) or fetched_age > max(timedelta(minutes=2), timedelta(seconds=2 * self._interval_seconds)):
            logger.warning("Morning schedule skipped: stale fetch for user=%s age=%s", user.telegram_id, fetched_age)
            return
        if schedule.source_updated_at is not None:
            if schedule.source_updated_at.tzinfo is None:
                logger.warning("Morning schedule skipped: naive source update time for user=%s", user.telegram_id)
                return
            source_age = now.astimezone(KYIV_TZ) - schedule.source_updated_at.astimezone(KYIV_TZ)
            if source_age < timedelta(0) or source_age > MAX_SOURCE_SCHEDULE_AGE:
                logger.warning("Morning schedule skipped: stale source schedule for user=%s age=%s", user.telegram_id, source_age)
                return
        if not schedule.intervals and not schedule.confirmed_empty:
            logger.warning("Morning schedule skipped: empty unconfirmed graph for user=%s", user.telegram_id)
            return

        from utils.formatting import format_graph_message

        if schedule.confirmed_empty:
            graph_text = "📊 На сьогодні відключень не заплановано."
        else:
            graph_text = format_graph_message(schedule=schedule, current_state=state, now=now)
        message = (
            "☀️ Графік відключень на сьогодні\n\n"
            f"📍 Область: {user.region_name}\n"
            f"🔌 Черга: {user.queue}, підчерга {user.subqueue}\n\n"
            f"{graph_text}\n\n💡 Гарного дня!"
        )
        fingerprint = self._schedule_fingerprint(schedule, include_midnight_marker=True)
        event_key = hashlib.sha256(
            f"morning_schedule|{user.telegram_id}|{today.isoformat()}".encode("utf-8")
        ).hexdigest()
        lease_owner = uuid.uuid4().hex
        try:
            claimed = await self._db.claim_no_more_outages_notification(
                event_key=event_key,
                telegram_id=user.telegram_id,
                region_slug=schedule.region_slug,
                queue=schedule.queue,
                subqueue=schedule.subqueue,
                schedule_date=today,
                schedule_fingerprint=fingerprint,
                event_type="morning_schedule",
                retry_after_seconds=END_OF_DAY_RETRY_SECONDS,
                lease_owner=lease_owner,
            )
        except Exception:
            logger.exception("Could not reserve morning schedule for user=%s", user.telegram_id)
            return
        if not claimed:
            return
        try:
            await self._bot.send_message(chat_id=user.telegram_id, text=message)
        except Exception as exc:
            status = _notification_failure_status(exc)
            try:
                await self._db.finish_no_more_outages_notification(
                    event_key,
                    status,
                    f"{_telegram_error_storage(exc)}: {exc}",
                    lease_owner=lease_owner,
                    retry_seconds=_telegram_retry_seconds(exc, 1),
                )
            except Exception:
                logger.exception("Could not record morning schedule result for user=%s", user.telegram_id)
            logger.exception("Morning schedule send failed for user=%s outcome=%s", user.telegram_id, status)
            return
        await self._db.finish_no_more_outages_notification(
            event_key, "sent", lease_owner=lease_owner
        )
        logger.info("Morning schedule sent to user=%s date=%s", user.telegram_id, today)

    def _has_confirmed_no_more_outages(self, schedule: DaySchedule, now: datetime) -> bool:
        """Require today's graph and an explicit source update timestamp."""
        if schedule.schedule_date != now.astimezone(KYIV_TZ).date():
            return False
        source_updated_at = schedule.source_updated_at
        if source_updated_at is None or source_updated_at.tzinfo is None:
            return False
        source_updated_at = source_updated_at.astimezone(KYIV_TZ)
        update_age = now.astimezone(KYIV_TZ) - source_updated_at
        if update_age < timedelta(0) or update_age > MAX_SOURCE_SCHEDULE_AGE:
            return False

        current = now.astimezone(KYIV_TZ)
        has_completed_outage = False
        for interval in schedule.intervals:
            if interval.state != "off":
                continue
            # A time-only interval crossing midnight cannot be assigned safely to
            # this calendar date, so fail closed for this summary.
            if interval.start >= interval.end and not interval.ends_at_midnight:
                return False
            start = current.replace(
                hour=interval.start.hour,
                minute=interval.start.minute,
                second=0,
                microsecond=0,
            )
            end = current.replace(hour=interval.end.hour, minute=interval.end.minute,
                                  second=0, microsecond=0)
            if interval.ends_at_midnight:
                end = end + timedelta(days=1)
            if start <= current < end:
                return False
            if start > current:
                return False
            if end <= current:
                has_completed_outage = True
        return has_completed_outage

    async def _notify_no_more_outages(
        self, user: User, schedule: DaySchedule, previous, now: datetime
    ) -> None:
        previous_checked = previous.last_checked_at
        if isinstance(previous_checked, str):
            try:
                previous_checked = datetime.fromisoformat(previous_checked)
            except ValueError:
                return
        if not isinstance(previous_checked, datetime):
            return
        if previous_checked.date() != now.astimezone(KYIV_TZ).date():
            return
        if not self._has_confirmed_no_more_outages(schedule, now):
            return

        fingerprint = self._schedule_fingerprint(schedule, include_midnight_marker=True)
        event_payload = (
            f"{user.telegram_id}|{now.astimezone(KYIV_TZ).date().isoformat()}|{schedule.region_slug}|"
            f"{schedule.queue}.{schedule.subqueue}|{fingerprint}"
        )
        event_key = hashlib.sha256(event_payload.encode("utf-8")).hexdigest()
        lease_owner = uuid.uuid4().hex
        try:
            claimed = await self._db.claim_no_more_outages_notification(
                event_key=event_key,
                telegram_id=user.telegram_id,
                region_slug=schedule.region_slug,
                queue=schedule.queue,
                subqueue=schedule.subqueue,
                schedule_date=now.astimezone(KYIV_TZ).date(),
                schedule_fingerprint=fingerprint,
                retry_after_seconds=END_OF_DAY_RETRY_SECONDS,
                lease_owner=lease_owner,
            )
        except Exception:
            logger.exception(
                "Failed to claim end-of-day notice for user=%s", user.telegram_id
            )
            return
        if not claimed:
            return
        try:
            await self._bot.send_message(
                chat_id=user.telegram_id,
                text="✅ На сьогодні за графіком більше запланованих відключень світла немає! Гарного вечора 💡",
            )
        except Exception as exc:
            # A timeout/network failure has an ambiguous outcome; do not retry it
            # automatically. A Telegram API rejection is confirmed and retryable.
            status = _notification_failure_status(exc)
            try:
                await self._db.finish_no_more_outages_notification(
                    event_key,
                    status,
                    f"{_telegram_error_storage(exc)}: {exc}",
                    lease_owner=lease_owner,
                    retry_seconds=_telegram_retry_seconds(exc, 1),
                )
            except Exception:
                logger.exception("Failed to record end-of-day outcome for event=%s", event_key)
            logger.exception(
                "End-of-day Telegram send failed for user=%s with outcome=%s",
                user.telegram_id, status,
            )
            return
        await self._db.finish_no_more_outages_notification(
            event_key, "sent", lease_owner=lease_owner
        )


def _notification_failure_status(exc: Exception) -> str:
    name = type(exc).__name__
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or name in {
        "ClientTimeout", "ConnectionError",
    }:
        return "unknown"
    if name in {
        "TelegramRetryAfter", "TelegramConflictError",
    }:
        return "failed"
    if name in {"TelegramNetworkError", "TelegramServerError"}:
        return "unknown"
    if name in {
        "TelegramBadRequest", "TelegramForbiddenError", "TelegramNotFound",
        "TelegramUnauthorizedError",
    }:
        return "failed"
    return "unknown"


def _telegram_retry_seconds(exc: Exception, attempt: int) -> int:
    retry_after = getattr(exc, "retry_after", None)
    if isinstance(retry_after, (int, float)) and retry_after >= 0:
        return min(3600, int(retry_after))
    name = type(exc).__name__
    if name == "TelegramRetryAfter":
        return min(3600, 30 * (2 ** min(max(attempt - 1, 0), 7)))
    if name in {"TelegramServerError", "TelegramNetworkError", "ConnectionError"} or isinstance(
        exc, (TimeoutError, asyncio.TimeoutError)
    ):
        base = min(3600, 30 * (2 ** min(max(attempt - 1, 0), 7)))
        return max(1, int(base * random.uniform(0.8, 1.2)))
    return 0


def _telegram_error_storage(exc: Exception) -> str:
    status = _notification_failure_status(exc)
    if status == "unknown":
        return f"{type(exc).__name__}:"
    permanent_names = {
        "TelegramForbiddenError", "TelegramNotFound", "TelegramUnauthorizedError",
    }
    confirmed_names = {"TelegramBadRequest", "TelegramConflictError"}
    prefix = (
        "permanent:"
        if type(exc).__name__ in permanent_names
        else "confirmed:"
        if type(exc).__name__ in confirmed_names
        else ""
    )
    return f"{prefix}{type(exc).__name__}"
