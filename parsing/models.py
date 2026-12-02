from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from enum import Enum
import hashlib
import json
from uuid import UUID


class FetchStatus(str, Enum):
    SUCCESS = "success"
    INCOMPLETE = "incomplete"
    UNAVAILABLE = "unavailable"
    ERROR = "error"


class ComparisonStatus(str, Enum):
    MATCH = "match"
    MISMATCH = "mismatch"
    NOT_COMPARABLE = "not_comparable"
    STALE = "stale"
    INCOMPLETE = "incomplete"


@dataclass(frozen=True, slots=True, order=True)
class ScheduleInterval:
    """A local-clock interval in minutes since midnight; 1440 means 24:00."""

    start_minute: int
    end_minute: int
    state: str

    def __post_init__(self) -> None:
        if not 0 <= self.start_minute < 1440:
            raise ValueError("Interval start must be within the schedule day")
        if not 0 < self.end_minute <= 1440:
            raise ValueError("Interval end must be within the schedule day")
        if self.start_minute >= self.end_minute:
            raise ValueError("Intervals must be split at midnight")
        if self.state not in {"on", "off"}:
            raise ValueError("Interval state must be 'on' or 'off'")


@dataclass(frozen=True, slots=True)
class SourceTarget:
    source_url: str
    region_slug: str
    queue: int
    subqueue: int
    operator_id: str | None = None
    source_region_slug: str | None = None
    region_marker: str | None = None

    def __post_init__(self) -> None:
        if not self.source_url.startswith("https://"):
            raise ValueError("Source URLs must use HTTPS")
        if not self.region_slug:
            raise ValueError("Region slug is required")
        if self.queue < 1 or self.subqueue < 1:
            raise ValueError("Queue and subqueue must be positive")


@dataclass(frozen=True, slots=True)
class PollProvenance:
    source_id: str
    poll_id: UUID | None
    is_cached: bool | None
    completed_at: datetime | None

    def __post_init__(self) -> None:
        if self.completed_at is not None:
            if self.completed_at.tzinfo is None or self.completed_at.utcoffset() is None:
                raise ValueError("completed_at must be timezone-aware")
            object.__setattr__(
                self,
                "completed_at",
                self.completed_at.astimezone(timezone.utc),
            )


@dataclass(frozen=True, slots=True)
class SourceScheduleObservation:
    source_id: str
    region_slug: str
    operator_id: str | None
    queue: int
    subqueue: int
    schedule_date: date | None
    observed_at: datetime
    source_updated_at: datetime | None
    fetch_status: FetchStatus
    intervals: tuple[ScheduleInterval, ...] = ()
    source_url: str | None = None
    error_code: str | None = None
    content_hash: str | None = None
    retry_after_at: datetime | None = None
    warnings: tuple[str, ...] = ()
    poll_id: UUID | None = None
    is_cached: bool | None = None
    poll_completed_at: datetime | None = None

    @property
    def region(self) -> str:
        return self.region_slug

    @property
    def source_name(self) -> str:
        return {
            "egrafik": "e-grafik.pp.ua",
            "mapasvitla": "mapasvitla.com.ua",
            "alerts_energy": "alerts.energy",
            "bezsvitla": "bezsvitla.com.ua",
            "alerts_org": "alerts.org.ua",
        }.get(self.source_id, self.source_id)

    @property
    def operator(self) -> str | None:
        return self.operator_id

    @property
    def queue_name(self) -> str:
        return f"{self.queue}.{self.subqueue}"

    @property
    def fetched_at(self) -> datetime:
        return self.observed_at

    @property
    def raw_data_hash(self) -> str | None:
        return self.content_hash

    @property
    def periods_with_power(self) -> tuple["ScheduleInterval", ...]:
        return tuple(interval for interval in self.intervals if interval.state == "on")

    @property
    def periods_without_power(self) -> tuple["ScheduleInterval", ...]:
        return tuple(interval for interval in self.intervals if interval.state == "off")

    @property
    def is_valid(self) -> bool:
        return self.fetch_status is FetchStatus.SUCCESS

    @property
    def validation_errors(self) -> tuple[str, ...]:
        return () if self.is_valid else ((self.error_code,) if self.error_code else ("invalid_result",))

    def __post_init__(self) -> None:
        if not self.source_id or not self.region_slug:
            raise ValueError("Source and region identifiers are required")
        if self.queue < 1 or self.subqueue < 1:
            raise ValueError("Queue and subqueue must be positive")
        if self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("observed_at must be timezone-aware")
        if self.source_updated_at is not None and (
            self.source_updated_at.tzinfo is None
            or self.source_updated_at.utcoffset() is None
        ):
            raise ValueError("source_updated_at must be timezone-aware")
        if self.retry_after_at is not None and (
            self.retry_after_at.tzinfo is None
            or self.retry_after_at.utcoffset() is None
        ):
            raise ValueError("retry_after_at must be timezone-aware")
        if self.poll_completed_at is not None and (
            self.poll_completed_at.tzinfo is None
            or self.poll_completed_at.utcoffset() is None
        ):
            raise ValueError("poll_completed_at must be timezone-aware")
        object.__setattr__(
            self, "observed_at", self.observed_at.astimezone(timezone.utc)
        )
        if self.source_updated_at is not None:
            object.__setattr__(
                self,
                "source_updated_at",
                self.source_updated_at.astimezone(timezone.utc),
            )
        if self.retry_after_at is not None:
            object.__setattr__(
                self,
                "retry_after_at",
                self.retry_after_at.astimezone(timezone.utc),
            )
        if self.poll_completed_at is not None:
            object.__setattr__(
                self,
                "poll_completed_at",
                self.poll_completed_at.astimezone(timezone.utc),
            )
        if self.fetch_status is FetchStatus.SUCCESS and self.retry_after_at is not None:
            raise ValueError("Successful observations cannot have a retry deadline")
        if self.fetch_status is not FetchStatus.SUCCESS and self.intervals:
            raise ValueError("Only successful fetches may contain schedule intervals")
        if self.fetch_status is FetchStatus.SUCCESS:
            canonical_intervals = sorted(
                {
                    (interval.start_minute, interval.end_minute, interval.state)
                    for interval in self.intervals
                }
            )
            canonical_content = json.dumps(
                canonical_intervals,
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("utf-8")
            calculated_hash = hashlib.sha256(canonical_content).hexdigest()
            if self.content_hash is not None and self.content_hash != calculated_hash:
                raise ValueError("content_hash does not match normalized schedule intervals")
            object.__setattr__(self, "content_hash", calculated_hash)
        else:
            object.__setattr__(self, "content_hash", None)


@dataclass(frozen=True, slots=True)
class ComparisonResult:
    comparison_status: ComparisonStatus
    reason: str
    differing_intervals: tuple[ScheduleInterval, ...] = ()
