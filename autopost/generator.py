from __future__ import annotations

import hashlib
import html
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from autopost.coverage import validate_coverage
from autopost.models import CoverageIssue, PostGenerationResult, ScheduleSnapshot

KYIV = ZoneInfo("Europe/Kyiv")
TELEGRAM_UTF16_LIMIT = 4096
FORMAT_VERSION = "autopost-v1"


def utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def canonical_content_key(schedule_date: date, snapshots: tuple[ScheduleSnapshot, ...]) -> str:
    payload = []
    for item in sorted(snapshots, key=lambda x: (x.region_slug, x.queue, x.subqueue)):
        raw_payload = json.loads(item.schedule_json)
        raw = raw_payload.get("intervals", raw_payload) if isinstance(raw_payload, dict) else raw_payload
        canonical_intervals = []
        if isinstance(raw, list):
            for interval in raw:
                if isinstance(interval, dict):
                    start, end, state = interval["start"], interval["end"], interval["state"]
                else:
                    start, end, state = interval[:3]
                canonical_intervals.append([start, end, state])
        payload.append({
            "group": f"{item.region_slug}:{item.queue}.{item.subqueue}",
            "intervals": canonical_intervals,
        })
    canonical = json.dumps(
        {"format": FORMAT_VERSION, "schedule_date": schedule_date.isoformat(), "groups": payload},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def generate_post(
    snapshots: tuple[ScheduleSnapshot, ...],
    *,
    checked_at: datetime,
    manifest_verified: bool = False,
    snapshot_max_age: timedelta = timedelta(hours=24),
) -> PostGenerationResult:
    if checked_at.tzinfo is None or checked_at.utcoffset() is None:
        raise ValueError("checked_at must be timezone-aware")
    coverage = validate_coverage(
        snapshots,
        checked_at=checked_at,
        manifest_verified=manifest_verified,
        snapshot_max_age=snapshot_max_age,
    )
    if not coverage.ok:
        length = 0
        return PostGenerationResult(False, None, length, coverage.issues, checked_at)

    checked = checked_at.astimezone(KYIV)
    lines = ["⚡ Загальний графік відключень · Україна", f"Перевірено LightUA о {checked.strftime('%H:%M')}."]
    for snapshot in sorted(snapshots, key=lambda x: (x.region_name, x.queue, x.subqueue)):
        region = html.escape(snapshot.region_name)
        queue = html.escape(f"{snapshot.queue}.{snapshot.subqueue}")
        lines.append(f"\n<b>{region}</b> · Група {queue}")
        minute = checked.hour * 60 + checked.minute
        current = next(
            (
                interval for interval in snapshot.intervals
                if interval.start_minute <= minute < interval.end_minute
            ),
            None,
        )
        future = sorted(
            (interval for interval in snapshot.intervals if interval.start_minute > minute),
            key=lambda interval: interval.start_minute,
        )
        if current is not None:
            lines.append(
                "Зараз: " + ("світло є" if current.state == "on" else "можливе відключення")
                + f" до {current.end_minute // 60:02d}:{current.end_minute % 60:02d}."
            )
        if future:
            next_interval = future[0]
            lines.append(
                "Наступна зміна о "
                f"{next_interval.start_minute // 60:02d}:{next_interval.start_minute % 60:02d}: "
                + ("світло є" if next_interval.state == "on" else "можливе відключення")
                + "."
            )

    text = "\n".join(lines)
    length = utf16_length(text)
    if length > TELEGRAM_UTF16_LIMIT:
        return PostGenerationResult(
            False,
            None,
            length,
            (CoverageIssue("POST_TOO_LONG", "*", f"Пост має {length} UTF-16 одиниць; ліміт {TELEGRAM_UTF16_LIMIT}."),),
            checked_at,
        )

    schedule_date = checked.date()
    for snapshot in snapshots:
        if snapshot.source_schedule_date:
            schedule_date = snapshot.source_schedule_date
            break
    return PostGenerationResult(
        True,
        text,
        length,
        (),
        checked_at,
        canonical_content_key(schedule_date, snapshots),
    )
