from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from parsing.models import FetchStatus, SourceScheduleObservation
from parsing.normalization import covers_full_day, local_date


@dataclass(frozen=True, slots=True)
class ConsensusResult:
    selected: SourceScheduleObservation | None = None
    confirmed_sources: tuple[str, ...] = ()
    has_conflict: bool = False
    is_unverified_consensus: bool = False
    reason: str = ""


def build_consensus(
    observations: tuple[SourceScheduleObservation, ...],
    *,
    now: datetime,
    min_sources: int = 2,
    priorities: dict[str, int] | None = None,
) -> ConsensusResult:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    current_date = local_date(now)
    latest_by_source: dict[str, SourceScheduleObservation] = {}
    for item in observations:
        if (
            item.fetch_status is not FetchStatus.SUCCESS
            or not item.is_valid
            or item.operator_id is None
            or item.schedule_date != current_date
        ):
            continue
        try:
            if not covers_full_day(item.intervals):
                continue
        except ValueError:
            continue
        previous = latest_by_source.get(item.source_id)
        if previous is None or item.observed_at > previous.observed_at:
            latest_by_source[item.source_id] = item
    valid = list(latest_by_source.values())
    if not valid:
        return ConsensusResult(reason="no_valid_source_results")

    groups: dict[
        tuple[str, str | None, int, int, object, tuple],
        list[SourceScheduleObservation],
    ] = defaultdict(list)
    for item in valid:
        normalized = tuple(sorted(item.intervals, key=lambda interval: (
            interval.start_minute, interval.end_minute, interval.state
        )))
        key = (item.region_slug, item.operator_id, item.queue, item.subqueue, item.schedule_date, normalized)
        groups[key].append(item)

    priority_map = priorities or {}
    contenders: list[tuple[list[SourceScheduleObservation], int]] = []
    for members in groups.values():
        unique_sources = {item.source_id for item in members}
        if len(unique_sources) >= min_sources:
            best_priority = min(priority_map.get(source_id, 100) for source_id in unique_sources)
            contenders.append((members, best_priority))

    if contenders:
        contenders.sort(key=lambda pair: (
            pair[1],
            -len({item.source_id for item in pair[0]}),
            tuple(sorted({item.source_id for item in pair[0]})),
        ))
        members = contenders[0][0]
        selected = min(members, key=lambda item: (priority_map.get(item.source_id, 100), item.source_id))
        confirmed = tuple(sorted({item.source_id for item in members}))
        selected_context = (
            selected.region_slug,
            selected.operator_id,
            selected.queue,
            selected.subqueue,
            selected.schedule_date,
        )
        competing_groups = sum(
            1
            for key in groups
            if key[:5] == selected_context
        ) > 1
        return ConsensusResult(selected=selected, confirmed_sources=confirmed,
                               has_conflict=competing_groups,
                               is_unverified_consensus=True,
                               reason=(
                                   "competing_schedule_groups"
                                   if competing_groups
                                   else "matching_sources_independence_not_verified"
                               ))

    if len(valid) == 1:
        item = min(valid, key=lambda observation: (priority_map.get(observation.source_id, 100),
                                                   observation.source_id))
        return ConsensusResult(selected=item, reason="single_valid_source")

    contexts = {
        (
            item.region_slug,
            item.operator_id,
            item.queue,
            item.subqueue,
            item.schedule_date,
        )
        for item in valid
    }
    competing_schedules = any(
        sum(1 for key in groups if key[:5] == context) > 1
        for context in contexts
    )
    return ConsensusResult(
        has_conflict=competing_schedules,
        reason="sources_conflict" if competing_schedules else "no_comparable_source_group",
    )
