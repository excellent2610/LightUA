from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from autopost.manifest import COVERAGE_MANIFEST_VERIFIED, manifest_groups
from autopost.models import CoverageIssue, CoverageResult, ScheduleSnapshot
from autopost.regions import normalize_region_slugs


def _parse_strict_intervals(payload: object) -> tuple[list[tuple[int, int, str]], str | None]:
    if not isinstance(payload, (dict, list)):
        return [], "SNAPSHOT_INVALID"
    raw = payload.get("intervals", payload) if isinstance(payload, dict) else payload
    if not isinstance(raw, list):
        return [], "SNAPSHOT_INVALID"
    if not raw:
        confirmed = (
            isinstance(payload, dict)
            and payload.get("empty_schedule_confirmed") is True
        )
        if confirmed:
            return [], None
        return [], "EMPTY_SCHEDULE_UNCONFIRMED"

    parsed: list[tuple[int, int, str]] = []
    for item in raw:
        if isinstance(item, dict):
            start = item.get("start")
            end = item.get("end")
            state = item.get("state")
        elif isinstance(item, (list, tuple)) and len(item) >= 3:
            start, end, state = item[:3]
        else:
            return [], "SNAPSHOT_INVALID"

        def minute(value: object) -> int:
            if isinstance(value, int):
                return value
            if isinstance(value, str):
                text = value.strip()
                if text == "24:00":
                    return 1440
                parts = text.split(":")
                if len(parts) != 2:
                    raise ValueError
                hour, minute_of_hour = int(parts[0]), int(parts[1])
                if not 0 <= hour <= 24 or not 0 <= minute_of_hour <= 59:
                    raise ValueError
                if hour == 24 and minute_of_hour != 0:
                    raise ValueError
                return hour * 60 + minute_of_hour
            raise ValueError

        try:
            start_minute = minute(start)
            end_minute = minute(end)
        except (TypeError, ValueError):
            return [], "SNAPSHOT_INVALID"
        if not 0 <= start_minute < end_minute <= 1440:
            return [], "SNAPSHOT_INVALID"
        if state not in {"on", "off"}:
            return [], "SNAPSHOT_INVALID"
        parsed.append((start_minute, end_minute, state))

    parsed.sort(key=lambda value: (value[0], value[1]))
    covered_until = 0
    for start, end, _state in parsed:
        if start != covered_until:
            if start < covered_until:
                return [], "SNAPSHOT_INTERVAL_OVERLAP"
            return [], "SNAPSHOT_INCOMPLETE_DAY"
        covered_until = end
    if covered_until != 1440:
        return [], "SNAPSHOT_INCOMPLETE_DAY"
    return parsed, None


def validate_coverage(
    snapshots: tuple[ScheduleSnapshot, ...],
    *,
    checked_at: datetime,
    manifest_verified: bool = COVERAGE_MANIFEST_VERIFIED,
    snapshot_max_age: timedelta = timedelta(hours=24),
    region_slugs: Sequence[str] | None = None,
) -> CoverageResult:
    issues: list[CoverageIssue] = []
    if checked_at.tzinfo is None or checked_at.utcoffset() is None:
        issues.append(CoverageIssue(
            "SNAPSHOT_INVALID",
            "*",
            "checked_at must be timezone-aware Europe/Kyiv.",
        ))
        return CoverageResult(False, False, checked_at, snapshots, tuple(issues))
    if not isinstance(checked_at.tzinfo, ZoneInfo) or checked_at.tzinfo.key != "Europe/Kyiv":
        checked_at = checked_at.astimezone(ZoneInfo("Europe/Kyiv"))
    selected_regions: tuple[str, ...] | None = None
    if region_slugs is not None:
        try:
            selected_regions = normalize_region_slugs(region_slugs)
        except ValueError as exc:
            return CoverageResult(
                False,
                False,
                checked_at,
                snapshots,
                (CoverageIssue("REGION_SELECTION_INVALID", "*", str(exc)),),
            )
        if not selected_regions:
            return CoverageResult(
                False,
                False,
                checked_at,
                snapshots,
                (CoverageIssue(
                    "REGION_SELECTION_EMPTY",
                    "*",
                    "Оберіть щонайменше одну область для публікації.",
                ),),
            )
    if not manifest_verified:
        issues.append(CoverageIssue(
            code="COVERAGE_MANIFEST_NOT_VERIFIED",
            group_id="*",
            message="Повний Manifest національного покриття ще не підтверджено.",
        ))
        return CoverageResult(False, False, checked_at, snapshots, tuple(issues))

    groups = manifest_groups()
    if selected_regions is not None:
        selected_region_set = set(selected_regions)
        groups = tuple(group for group in groups if group.region_slug in selected_region_set)
    by_group = {
        f"{item.region_slug}:{item.queue}.{item.subqueue}": item
        for item in snapshots
    }
    duplicate_ids: set[str] = set()
    for snapshot in snapshots:
        group_id = f"{snapshot.region_slug}:{snapshot.queue}.{snapshot.subqueue}"
        if selected_regions is not None and snapshot.region_slug not in selected_regions:
            issues.append(CoverageIssue(
                "SNAPSHOT_REGION_NOT_SELECTED",
                group_id,
                "Snapshot належить до області, якої немає у виборі.",
            ))
        if group_id in duplicate_ids:
            issues.append(CoverageIssue("DUPLICATE_GROUP", group_id, "Дубльовану групу заблоковано."))
        duplicate_ids.add(group_id)
        now_utc = checked_at.astimezone(timezone.utc)
        updated_utc = snapshot.updated_at.astimezone(timezone.utc)
        if updated_utc > now_utc:
            issues.append(CoverageIssue("SNAPSHOT_FUTURE", group_id, "Snapshot має timestamp у майбутньому."))
        elif now_utc - updated_utc > snapshot_max_age:
            issues.append(CoverageIssue("SNAPSHOT_STALE", group_id, "Snapshot старший за дозволений вік."))
        dates = {
            value
            for value in (
                snapshot.logical_date,
                snapshot.observed_date,
                snapshot.source_schedule_date,
            )
            if value is not None
        }
        if len(dates) > 1:
            issues.append(CoverageIssue(
                "SNAPSHOT_DATE_MISMATCH",
                group_id,
                "logical_date, observed_date або source_schedule_date суперечливі.",
            ))
        if snapshot.candidate_json is not None or snapshot.candidate_count > 0:
            issues.append(CoverageIssue(
                "SNAPSHOT_CANDIDATE_PENDING",
                group_id,
                "Новий candidate ще не підтверджено.",
            ))
        try:
            payload = json.loads(snapshot.schedule_json)
        except (TypeError, json.JSONDecodeError):
            issues.append(CoverageIssue("SNAPSHOT_INVALID", group_id, "Некоректний JSON графіка."))
        else:
            _intervals, interval_error = _parse_strict_intervals(payload)
            if interval_error:
                issues.append(CoverageIssue(
                    interval_error,
                    group_id,
                    "Графік не проходить STRICT перевірку повних інтервалів.",
                ))

    if selected_regions is not None:
        manifest_regions = {group.region_slug for group in groups}
        for region_slug in selected_regions:
            if region_slug not in manifest_regions:
                issues.append(CoverageIssue(
                    "COVERAGE_MANIFEST_MISSING_REGION",
                    region_slug,
                    "Manifest не містить підтверджених груп для вибраної області.",
                ))

    for group in groups:
        group_id = f"{group.region_slug}:{group.queue}.{group.subqueue}"
        snapshot = by_group.get(group_id)
        if not snapshot:
            issues.append(CoverageIssue("COVERAGE_MISSING_GROUPS", group_id, "Відсутній snapshot обов'язкової групи."))
            continue
        if snapshot.candidate_json is not None or snapshot.candidate_count > 0:
            issues.append(CoverageIssue("SNAPSHOT_CANDIDATE_PENDING", group_id, "Новий candidate ще не підтверджено."))
        try:
            payload = json.loads(snapshot.schedule_json)
        except (TypeError, json.JSONDecodeError):
            issues.append(CoverageIssue("SNAPSHOT_INVALID", group_id, "Некоректний JSON графіка."))
            continue
        _intervals, interval_error = _parse_strict_intervals(payload)
        if interval_error:
            issues.append(CoverageIssue(
                interval_error,
                group_id,
                "Графік обов'язкової групи не проходить STRICT перевірку.",
            ))

    if not issues and not groups:
        issues.append(CoverageIssue(
            "COVERAGE_MANIFEST_NOT_VERIFIED",
            "*",
            "Manifest не містить жодної підтвердженої обов'язкової групи.",
        ))
    return CoverageResult(not issues, True, checked_at, snapshots, tuple(issues))
