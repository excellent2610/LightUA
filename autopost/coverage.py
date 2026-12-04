from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from autopost.manifest import (
    COVERAGE_MANIFEST_VERIFIED,
    MANIFEST_VERSION,
    OPERATOR_ID,
    REGION_SLUG,
    SOURCE_PAGE_URL,
    VALID_FROM,
    VALID_UNTIL,
    manifest_groups,
)
from autopost.models import CoverageIssue, CoverageResult, ScheduleSnapshot
from autopost.regions import normalize_region_slugs
from parsing.coverage import SOURCE_REGION_TARGETS


_EXPECTED_GROUPS = frozenset(
    (REGION_SLUG, queue, subqueue)
    for queue in range(1, 7)
    for subqueue in (1, 2)
)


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


def manifest_integrity_issues(checked_at: datetime) -> tuple[CoverageIssue, ...]:
    groups = manifest_groups()
    issues: list[CoverageIssue] = []
    actual_group_ids = {
        (group.region_slug, group.queue, group.subqueue)
        for group in groups
    }
    if len(groups) != len(_EXPECTED_GROUPS) or actual_group_ids != _EXPECTED_GROUPS:
        issues.append(CoverageIssue(
            "COVERAGE_MANIFEST_INCOMPLETE",
            "*",
            "Manifest має містити рівно 12 груп: черги 1–6, підчерги 1–2.",
        ))

    stable_ids = [group.stable_id for group in groups]
    document_ids = [group.document_id for group in groups]
    if len(stable_ids) != len(set(stable_ids)):
        issues.append(CoverageIssue("COVERAGE_MANIFEST_DUPLICATE_GROUP", "*", "У Manifest є дубльовані stable_id."))
    if len(document_ids) != len(set(document_ids)):
        issues.append(CoverageIssue("COVERAGE_MANIFEST_DUPLICATE_DOCUMENT", "*", "PDF прив'язано до кількох груп."))

    for group in groups:
        group_id = group.stable_id
        expected_document_url = (
            "https://www.cherkasyoblenergo.com/cherkasyoblenergo/"
            f"uploads/pages/files/{group.document_id}.pdf"
        )
        if (
            group.stable_id != f"{REGION_SLUG}:{group.queue}.{group.subqueue}"
            or group.region_slug != REGION_SLUG
            or group.operator_id != OPERATOR_ID
            or group.catalog_version != MANIFEST_VERSION
            or group.confirmation_source != SOURCE_PAGE_URL
            or group.document_url != expected_document_url
            or not group.document_title
            or not group.enabled
        ):
            issues.append(CoverageIssue(
                "COVERAGE_MANIFEST_MAPPING_INVALID",
                group_id,
                "Slug, оператор, джерело або метадані документа не відповідають каталогу.",
            ))
        if group.valid_from != VALID_FROM or group.valid_until != VALID_UNTIL:
            issues.append(CoverageIssue(
                "COVERAGE_DOCUMENT_PERIOD_MISMATCH",
                group_id,
                "Період дії документа не збігається з підтвердженим періодом 01.10.2026–01.04.2027.",
            ))
        if (
            not group.official_subunits
            or any(not item.strip() for item in group.official_subunits)
            or len(group.official_subunits) != len(set(group.official_subunits))
        ):
            issues.append(CoverageIssue(
                "COVERAGE_MANIFEST_SUBUNITS_INVALID",
                group_id,
                "Перелік підрозділів документа порожній або містить дублікати.",
            ))

    if not VALID_FROM <= checked_at.date() <= VALID_UNTIL:
        issues.append(CoverageIssue(
            "COVERAGE_DOCUMENT_PERIOD_EXPIRED",
            "*",
            f"Офіційний каталог діє {VALID_FROM:%d.%m.%Y}–{VALID_UNTIL:%d.%m.%Y}; "
            f"перевірку виконано {checked_at:%d.%m.%Y}.",
        ))

    parser_targets = SOURCE_REGION_TARGETS.get(REGION_SLUG, {})
    expected_queue_slugs = {f"{queue}.{subqueue}" for _, queue, subqueue in _EXPECTED_GROUPS}
    for source_id in ("egrafik", "mapasvitla", "bezsvitla"):
        target = parser_targets.get(source_id)
        expected_operator = None if source_id == "egrafik" else OPERATOR_ID
        if (
            target is None
            or set(target.get("queues", ())) != expected_queue_slugs
            or target.get("source_region_slug") != REGION_SLUG
            or target.get("operator_id") != expected_operator
        ):
            issues.append(CoverageIssue(
                "COVERAGE_PARSER_GROUP_MISMATCH",
                source_id,
                "Parser route не збігається з Manifest за slug, оператором або повним набором 12 груп.",
            ))
    alerts_target = parser_targets.get("alerts_energy")
    if (
        alerts_target is None
        or alerts_target.get("source_region_slug") != REGION_SLUG
        or alerts_target.get("operator_id") != OPERATOR_ID
        or not set(alerts_target.get("queues", ())) <= expected_queue_slugs
    ):
        issues.append(CoverageIssue(
            "COVERAGE_PARSER_GROUP_MISMATCH",
            "alerts_energy",
            "Частковий маршрут alerts.energy має невідомий slug, оператор або групу.",
        ))

    return tuple(issues)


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
            "COVERAGE_MANIFEST_NOT_VERIFIED",
            "*",
            "Повний Manifest для вибраної області ще не підтверджено.",
        ))
        return CoverageResult(False, False, checked_at, snapshots, tuple(issues))

    issues.extend(manifest_integrity_issues(checked_at))
    if selected_regions is None:
        issues.append(CoverageIssue(
            "COVERAGE_REGION_SELECTION_REQUIRED",
            "*",
            "Manifest підтверджено лише для окремих областей; виберіть область явно.",
        ))

    selected_region_set = set(selected_regions or ())
    groups = tuple(
        group for group in manifest_groups()
        if selected_regions is None or group.region_slug in selected_region_set
    )
    manifest_ids = {
        f"{group.region_slug}:{group.queue}.{group.subqueue}"
        for group in groups
    }
    snapshots_by_id: dict[str, list[ScheduleSnapshot]] = {}
    now_utc = checked_at.astimezone(timezone.utc)

    for snapshot in snapshots:
        group_id = f"{snapshot.region_slug}:{snapshot.queue}.{snapshot.subqueue}"
        snapshots_by_id.setdefault(group_id, []).append(snapshot)
        if selected_regions is not None and snapshot.region_slug not in selected_region_set:
            issues.append(CoverageIssue(
                "SNAPSHOT_REGION_NOT_SELECTED",
                group_id,
                "Snapshot належить до області, якої немає у виборі.",
            ))
        if group_id not in manifest_ids:
            issues.append(CoverageIssue(
                "COVERAGE_UNKNOWN_GROUP",
                group_id,
                "Snapshot не відповідає жодній підтвердженій групі Manifest.",
            ))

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

    for group_id, matching_snapshots in snapshots_by_id.items():
        if len(matching_snapshots) > 1:
            issues.append(CoverageIssue(
                "DUPLICATE_GROUP",
                group_id,
                f"Знайдено {len(matching_snapshots)} snapshot для однієї групи.",
            ))

    manifest_regions = {group.region_slug for group in groups}
    for region_slug in selected_regions or ():
        if region_slug not in manifest_regions:
            issues.append(CoverageIssue(
                "COVERAGE_MANIFEST_MISSING_REGION",
                region_slug,
                "Manifest не містить підтверджених груп для вибраної області.",
            ))

    for group_id in sorted(manifest_ids):
        if group_id not in snapshots_by_id:
            issues.append(CoverageIssue(
                "COVERAGE_MISSING_GROUPS",
                group_id,
                "Відсутній snapshot обов'язкової групи.",
            ))

    return CoverageResult(not issues, True, checked_at, snapshots, tuple(issues))
