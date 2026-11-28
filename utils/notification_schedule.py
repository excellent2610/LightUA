from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Literal

from parsing.alerts_parser import DaySchedule, ScheduleInterval, _canonical_day_intervals
from utils.time_utils import KYIV_TZ


def _at(
    schedule_date: date,
    hour: int,
    minute: int,
) -> datetime:
    return datetime.combine(
        schedule_date,
        datetime.min.time().replace(hour=hour, minute=minute),
        tzinfo=KYIV_TZ,
    )


def _state_at_minute(
    runs: list[tuple[int, int, str]],
    minute: int,
    default_state: str,
) -> str:
    if minute >= 24 * 60:
        minute = 0
    for start, end, state in runs:
        if start <= minute < end:
            return state
    return default_state


def find_next_transition(
    schedule: DaySchedule,
    now: datetime,
) -> tuple[datetime, Literal["outage", "restoration"], str] | None:
    """Return the next explicit transition for the structured daily schedule."""
    if schedule.schedule_date is None or now.tzinfo is None:
        return None

    local_now = now.astimezone(KYIV_TZ)
    schedule_date = schedule.schedule_date
    if schedule_date < local_now.date() - timedelta(days=1):
        return None
    if schedule_date > local_now.date() + timedelta(days=1):
        return None

    try:
        runs = _canonical_day_intervals(
            schedule.intervals,
            default_state=schedule.default_state,
        )
    except (TypeError, ValueError):
        return None

    candidates: list[tuple[datetime, Literal["outage", "restoration"], str]] = []
    seen: set[tuple[datetime, str]] = set()

    def add(
        transition: datetime,
        state: str,
        interval: ScheduleInterval,
        label: str | None = None,
    ) -> None:
        if transition <= local_now:
            return
        event_type: Literal["outage", "restoration"] = (
            "outage" if state == "off" else "restoration"
        )
        key = (transition, event_type)
        if key in seen:
            return
        seen.add(key)
        if label is None:
            end = (
                "24:00"
                if interval.ends_at_midnight
                else interval.end.strftime("%H:%M")
            )
            label = f"{interval.start.strftime('%H:%M')} – {end}"
        candidates.append((
            transition,
            event_type,
            label,
        ))

    for interval in schedule.intervals:
        if schedule_date >= local_now.date():
            start_minute = interval.start.hour * 60 + interval.start.minute
            add(
                _at(schedule_date, interval.start.hour, interval.start.minute),
                interval.state,
                interval,
            )

            if interval.end < interval.start:
                end_date = schedule_date + timedelta(days=1)
                end_minute = interval.end.hour * 60 + interval.end.minute
            elif interval.ends_at_midnight:
                end_date = schedule_date + timedelta(days=1)
                end_minute = 0
            else:
                end_date = schedule_date
                end_minute = interval.end.hour * 60 + interval.end.minute

            end_state = _state_at_minute(
                runs,
                end_minute,
                schedule.default_state,
            )
            if end_state != interval.state:
                matching_label = None
                matching_minute = 0 if interval.ends_at_midnight else (
                    interval.end.hour * 60 + interval.end.minute
                )
                for next_interval in schedule.intervals:
                    next_start = (
                        next_interval.start.hour * 60 + next_interval.start.minute
                    )
                    if next_start == matching_minute and next_interval.state == end_state:
                        next_end = (
                            "24:00"
                            if next_interval.ends_at_midnight
                            else next_interval.end.strftime("%H:%M")
                        )
                        matching_label = (
                            f"{next_interval.start.strftime('%H:%M')} – {next_end}"
                        )
                        break
                if matching_label is None and not (
                    interval.end < interval.start or interval.ends_at_midnight
                ):
                    continue
                add(
                    datetime.combine(
                        end_date,
                        datetime.min.time().replace(
                            hour=0 if interval.ends_at_midnight else interval.end.hour,
                            minute=0 if interval.ends_at_midnight else interval.end.minute,
                        ),
                        tzinfo=KYIV_TZ,
                    ),
                    end_state,
                    interval,
                    matching_label,
                )
        elif schedule_date == local_now.date() - timedelta(days=1):
            # The only carry-over is a wrapped interval or explicit midnight end.
            if interval.end < interval.start or interval.ends_at_midnight:
                end_minute = (
                    interval.end.hour * 60 + interval.end.minute
                    if interval.end < interval.start
                    else 0
                )
                end_state = _state_at_minute(
                    runs,
                    end_minute,
                    schedule.default_state,
                )
                end_date = schedule_date + timedelta(days=1)
                add(
                    datetime.combine(
                        end_date,
                        datetime.min.time().replace(
                            hour=0 if interval.ends_at_midnight else interval.end.hour,
                            minute=0 if interval.ends_at_midnight else interval.end.minute,
                        ),
                        tzinfo=KYIV_TZ,
                    ),
                    end_state,
                    interval,
                    (
                        f"{interval.end.strftime('%H:%M')} – "
                        f"{interval.start.strftime('%H:%M')}"
                    )
                    if interval.end < interval.start
                    else None,
                )

    if not candidates:
        return None
    return min(candidates, key=lambda item: item[0])
