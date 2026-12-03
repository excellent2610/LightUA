from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime


@dataclass(frozen=True, slots=True)
class ScheduleInterval:
    start_minute: int
    end_minute: int
    state: str


@dataclass(frozen=True, slots=True)
class Region:
    slug: str
    name: str


@dataclass(frozen=True, slots=True)
class Operator:
    id: str
    name: str


@dataclass(frozen=True, slots=True)
class Queue:
    queue: int
    subqueue: int

    @property
    def id(self) -> str:
        return f"{self.queue}.{self.subqueue}"


@dataclass(frozen=True, slots=True)
class Subqueue:
    id: str
    queue: int
    subqueue: int


@dataclass(frozen=True, slots=True)
class ScheduleSnapshot:
    region_slug: str
    region_name: str
    operator_id: str | None
    queue: int
    subqueue: int
    schedule_json: str
    logical_date: date | None
    observed_date: date | None
    source_schedule_date: date | None
    updated_at: datetime
    candidate_json: str | None
    candidate_count: int
    intervals: tuple[ScheduleInterval, ...]


@dataclass(frozen=True, slots=True)
class CoverageIssue:
    code: str
    group_id: str
    message: str


@dataclass(frozen=True, slots=True)
class CoverageResult:
    ok: bool
    verified_manifest: bool
    checked_at: datetime
    snapshots: tuple[ScheduleSnapshot, ...]
    issues: tuple[CoverageIssue, ...]


@dataclass(frozen=True, slots=True)
class PostGenerationResult:
    ok: bool
    text: str | None
    length_utf16: int
    issues: tuple[CoverageIssue, ...]
    checked_at: datetime
    content_key: str | None = None
