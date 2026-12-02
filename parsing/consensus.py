from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

from parsing.comparison import SourceFreshnessPolicy, observation_is_stale
from parsing.models import FetchStatus, SourceScheduleObservation
from parsing.normalization import covers_full_day, local_date


MAX_CONFIRMATION_AGE = timedelta(minutes=45)


@dataclass(frozen=True, slots=True)
class ConsensusResult:
    selected: SourceScheduleObservation | None = None
    confirmed_sources: tuple[str, ...] = ()
    has_conflict: bool = False
    is_unverified_consensus: bool = True
    reason: str = ""
    contributors: tuple[SourceScheduleObservation, ...] = ()


def build_consensus(
    observations: tuple[SourceScheduleObservation, ...],
    *,
    now: datetime,
    min_sources: int = 2,
    priorities: dict[str, int] | None = None,
    source_independence_groups: Mapping[str, str] | None = None,
) -> ConsensusResult:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    required_sources = max(2, min_sources)
    current_date = local_date(now)
    freshness_policy = SourceFreshnessPolicy()
    latest_by_source: dict[str, SourceScheduleObservation] = {}
    for item in observations:
        if (
            item.fetch_status is not FetchStatus.SUCCESS
            or not item.is_valid
            or item.operator_id is None
            or item.schedule_date != current_date
            or observation_is_stale(item, now=now, policy=freshness_policy)
        ):
            continue
        if item.poll_completed_at is not None:
            completion_age = now.astimezone(timezone.utc) - item.poll_completed_at
            if (
                completion_age < -timedelta(minutes=5)
                or completion_age > MAX_CONFIRMATION_AGE
            ):
                continue
        try:
            if not covers_full_day(item.intervals):
                continue
        except ValueError:
            continue
        previous = latest_by_source.get(item.source_id)
        item_key = (item.observed_at, item.is_cached is False)
        previous_key = (
            (previous.observed_at, previous.is_cached is False)
            if previous is not None
            else None
        )
        if previous is None or item_key > previous_key:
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
    independence_map = source_independence_groups or {}
    matching_groups: list[list[SourceScheduleObservation]] = []
    verified_contenders: list[
        tuple[list[SourceScheduleObservation], tuple[str, ...], int, int]
    ] = []
    for members in groups.values():
        unique_sources = {item.source_id for item in members}
        if len(unique_sources) < min_sources:
            continue
        matching_groups.append(members)
        # Unknown upstream identity is not evidence that publishers are independent.
        fresh_members_with_ids = [
            item
            for item in members
            if item.is_cached is False
            and isinstance(item.poll_id, UUID)
            and item.poll_completed_at is not None
        ]
        poll_id_counts = Counter(item.poll_id for item in fresh_members_with_ids)
        fresh_members = [
            item
            for item in fresh_members_with_ids
            if poll_id_counts[item.poll_id] == 1
        ]
        upstream_groups = {
            independence_map[item.source_id].strip()
            for item in fresh_members
            if isinstance(independence_map.get(item.source_id), str)
            and independence_map[item.source_id].strip()
        }
        if len(upstream_groups) >= required_sources:
            confirmed = tuple(sorted(
                item.source_id
                for item in fresh_members
                if isinstance(independence_map.get(item.source_id), str)
                and independence_map[item.source_id].strip()
            ))
            best_priority = min(
                priority_map.get(source_id, 100) for source_id in unique_sources
            )
            verified_contenders.append(
                (members, confirmed, len(upstream_groups), best_priority)
            )

    candidates = verified_contenders or [
        (
            members,
            (),
            0,
            min(
                priority_map.get(item.source_id, 100)
                for item in members
            ),
        )
        for members in matching_groups
    ]
    if candidates:
        candidates.sort(key=lambda candidate: (
            candidate[3],
            -candidate[2],
            tuple(sorted({item.source_id for item in candidate[0]})),
        ))
        members, confirmed, independent_group_count, _ = candidates[0]
        selected = min(members, key=lambda item: (priority_map.get(item.source_id, 100), item.source_id))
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
        if competing_groups:
            confirmed = ()
        contributors = (
            tuple(
                item
                for item in valid
                if (
                    item.region_slug,
                    item.operator_id,
                    item.queue,
                    item.subqueue,
                    item.schedule_date,
                )
                == selected_context
            )
            if competing_groups
            else tuple(members)
        )
        is_verified = bool(
            verified_contenders
            and not competing_groups
            and independent_group_count >= required_sources
        )
        return ConsensusResult(
            selected=selected,
            confirmed_sources=confirmed,
            has_conflict=competing_groups,
            is_unverified_consensus=not is_verified,
            reason=(
                "competing_schedule_groups"
                if competing_groups
                else "verified_independent_sources"
                if is_verified
                else "matching_sources_independence_not_verified"
            ),
            contributors=tuple(sorted(
                contributors,
                key=lambda item: item.source_id,
            )),
        )

    if len(valid) == 1:
        item = min(valid, key=lambda observation: (priority_map.get(observation.source_id, 100),
                                                   observation.source_id))
        return ConsensusResult(
            selected=item,
            is_unverified_consensus=True,
            reason="single_valid_source",
            contributors=(item,),
        )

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
        contributors=tuple(sorted(valid, key=lambda item: item.source_id)),
    )
