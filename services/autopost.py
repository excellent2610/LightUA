from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import TYPE_CHECKING, Any
from uuid import UUID

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import MessageEntity

from bot.message_signature import (
    MAX_MESSAGE_LENGTH,
    SIGNATURE_HANDLE,
    SIGNATURE_MARKER,
    append_signature,
)
from db.database import Database
from db.models import AUTOPOST_REGION_PROFILES, AutopostConfig, AutopostPublicationMessage
from handlers.graph import format_region_outage_summary, split_region_outage_summary
from parsing.alerts_parser import AlertsParser, DaySchedule
from parsing.models import PollProvenance, ScheduleInterval as MinuteInterval
from parsing.normalization import covers_full_day, normalize_intervals
from parsing.regions import CITY_REGIONS, STATIC_REGIONS
from utils.time_utils import KYIV_TZ

logger = logging.getLogger(__name__)
AUTOPOST_MESSAGE_PART_LIMIT = 100
AUTOPOST_SPLIT_LIMIT = 4057
AUTOPOST_INTERVAL_SECONDS = 30
MAX_PROFILE_OBSERVATION_SKEW = timedelta(minutes=2)
_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_SAFE_RETRY_ERRORS = (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound, TelegramUnauthorizedError)

if TYPE_CHECKING:
    from services.autopost_preview import PreviewResult


class AutopostError(Exception):
    pass


class CoverageUnavailableError(AutopostError):
    pass


class IncompleteScheduleError(AutopostError):
    pass


@dataclass(frozen=True, slots=True)
class ScheduleValidationReport:
    completeness_ok: bool
    freshness_ok: bool
    blockers: tuple[str, ...]
    intervals: tuple[MinuteInterval, ...]

    @property
    def valid(self) -> bool:
        return self.completeness_ok and self.freshness_ok


@dataclass(frozen=True, slots=True)
class CollectionValidationReport:
    valid: bool
    collection_id: str | None
    blockers: tuple[str, ...]
    observations_summary: tuple[str, ...]


class ScheduleValidationError(IncompleteScheduleError):
    def __init__(self, report: ScheduleValidationReport) -> None:
        self.report = report
        super().__init__("Schedule validation failed: " + ", ".join(report.blockers))


def is_owner(user_id: int | None, owner_id: int | None) -> bool:
    return owner_id is not None and user_id is not None and user_id == owner_id


def is_region_eligible(region_slug: str) -> bool:
    return bool(AUTOPOST_REGION_PROFILES.get(region_slug))


def parse_post_time(value: str) -> time:
    if _TIME_RE.fullmatch(value) is None:
        raise ValueError("Час потрібно ввести у форматі ГГ:ХХ, наприклад 07:30.")
    return time(hour=int(value[:2]), minute=int(value[3:]))


def utf16_length(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def _region_name(region_slug: str) -> str:
    for region in (*STATIC_REGIONS, *CITY_REGIONS):
        if region.slug == region_slug:
            return region.name
    raise CoverageUnavailableError(f"Unknown autopost region: {region_slug}")


def _interval_minute(value: time) -> int:
    return value.hour * 60 + value.minute


def _verify_schedule(
    schedule: DaySchedule,
    *,
    region_slug: str,
    profile: tuple[int, int],
    expected_date: date,
    now: datetime,
) -> tuple[MinuteInterval, ...]:
    report = _inspect_schedule(
        schedule,
        region_slug=region_slug,
        profile=profile,
        expected_date=expected_date,
        now=now,
    )
    if not report.valid:
        raise ScheduleValidationError(report)
    return report.intervals


def _inspect_schedule(
    schedule: DaySchedule,
    *,
    region_slug: str,
    profile: tuple[int, int],
    expected_date: date,
    now: datetime,
) -> ScheduleValidationReport:
    queue, subqueue = profile
    completeness_blockers: list[str] = []
    freshness_blockers: list[str] = []
    if (
        schedule.region_slug != region_slug
        or schedule.queue != queue
        or schedule.subqueue != subqueue
    ):
        completeness_blockers.append("schedule_profile_mismatch")
    if schedule.schedule_date != expected_date:
        completeness_blockers.append("schedule_date_mismatch")
    if (
        not isinstance(schedule.source_name, str)
        or not schedule.source_name.strip()
        or not isinstance(schedule.source_url, str)
        or not schedule.source_url.startswith("https://")
    ):
        completeness_blockers.append("invalid_source_metadata")
    if schedule.has_conflict:
        completeness_blockers.append("schedule_conflict")
    if not schedule.consensus_verified:
        completeness_blockers.append("consensus_unverified")
    if schedule.consensus_count < 2:
        completeness_blockers.append("consensus_missing")
    if schedule.default_state not in {"on", "off"}:
        completeness_blockers.append("invalid_default_state")

    fetched_at = schedule.fetched_at
    if (
        not isinstance(fetched_at, datetime)
        or fetched_at.tzinfo is None
        or fetched_at.utcoffset() is None
    ):
        freshness_blockers.append("missing_or_invalid_fetch_timestamp")
    else:
        local_now = now.astimezone(KYIV_TZ)
        local_fetched_at = fetched_at.astimezone(KYIV_TZ)
        if local_now - local_fetched_at > timedelta(minutes=15):
            freshness_blockers.append("schedule_stale")
        if local_fetched_at > local_now + timedelta(minutes=5):
            freshness_blockers.append("schedule_timestamp_in_future")

    normalized: list[MinuteInterval] = []
    if schedule.confirmed_empty:
        if schedule.intervals or schedule.default_state != "on":
            completeness_blockers.append("invalid_confirmed_empty_schedule")
    elif not schedule.intervals:
        completeness_blockers.append("unconfirmed_empty_schedule")
    else:
        try:
            for interval in schedule.intervals:
                end_minute = (
                    1440
                    if interval.ends_at_midnight
                    else _interval_minute(interval.end)
                )
                normalized.append(
                    MinuteInterval(
                        start_minute=_interval_minute(interval.start),
                        end_minute=end_minute,
                        state=interval.state,
                    )
                )
            if not covers_full_day(normalized):
                completeness_blockers.append("schedule_does_not_cover_full_day")
        except (TypeError, ValueError):
            completeness_blockers.append("invalid_schedule_intervals")

    blockers = tuple(dict.fromkeys((*completeness_blockers, *freshness_blockers)))
    return ScheduleValidationReport(
        completeness_ok=not completeness_blockers,
        freshness_ok=not freshness_blockers,
        blockers=blockers,
        intervals=tuple(normalized),
    )


def validate_expected_profiles(
    expected_profiles: set[tuple[int, int]] | frozenset[tuple[int, int]],
    runtime_profiles: tuple[tuple[int, int], ...],
) -> tuple[tuple[int, int], ...]:
    if not expected_profiles:
        raise CoverageUnavailableError("No independently verified profile coverage is configured")
    runtime_set = set(runtime_profiles)
    if len(runtime_set) != len(runtime_profiles) or runtime_set != set(expected_profiles):
        missing = sorted(set(expected_profiles) - runtime_set)
        unexpected = sorted(runtime_set - set(expected_profiles))
        raise CoverageUnavailableError(
            f"Profile coverage mismatch: missing={missing}, unexpected={unexpected}"
        )
    return tuple(sorted(expected_profiles))


def _canonical_fingerprint(
    region_slug: str,
    schedule_date: date,
    schedules: list[tuple[int, int, DaySchedule]],
) -> tuple[str, str]:
    profiles: list[dict[str, Any]] = []
    for queue, subqueue, schedule in schedules:
        raw_intervals = [
            MinuteInterval(
                start_minute=_interval_minute(item.start),
                end_minute=1440 if item.ends_at_midnight else _interval_minute(item.end),
                state=item.state,
            )
            for item in schedule.intervals
        ]
        intervals = [
            [item.start_minute, item.end_minute, item.state]
            for item in normalize_intervals(raw_intervals)
        ]
        profiles.append(
            {
                "queue": queue,
                "subqueue": subqueue,
                "default_state": schedule.default_state,
                "confirmed_empty": schedule.confirmed_empty,
                "intervals": intervals,
            }
        )
    graph_payload = {
        "region_slug": region_slug,
        "profiles": profiles,
    }
    fingerprint = hashlib.sha256(
        json.dumps(
            graph_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    publication_payload = {
        **graph_payload,
        "schedule_date": schedule_date.isoformat(),
    }
    payload_json = json.dumps(
        publication_payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return fingerprint, payload_json


def _canonical_collection_id(
    region_slug: str,
    schedule_date: date,
    fingerprint: str,
    expected_profiles: tuple[tuple[int, int], ...],
    schedules: list[tuple[int, int, DaySchedule]],
    *,
    now: datetime,
) -> str | None:
    return _validate_collection_provenance(
        region_slug,
        schedule_date,
        fingerprint,
        expected_profiles,
        schedules,
        now=now,
    ).collection_id


def _validate_collection_provenance(
    region_slug: str,
    schedule_date: date,
    fingerprint: str,
    expected_profiles: tuple[tuple[int, int], ...],
    schedules: list[tuple[int, int, DaySchedule]],
    *,
    now: datetime,
) -> CollectionValidationReport:
    schedule_profiles = {(queue, subqueue) for queue, subqueue, _ in schedules}
    if (
        len(schedules) != len(expected_profiles)
        or schedule_profiles != set(expected_profiles)
    ):
        return CollectionValidationReport(
            False, None, ("profile_coverage_mismatch",), ()
        )

    provenance_profiles: list[dict[str, Any]] = []
    seen_poll_ids: set[UUID] = set()
    completion_times: list[datetime] = []
    blockers: list[str] = []
    observations_summary: list[str] = []
    now_utc = now.astimezone(timezone.utc)
    for queue, subqueue, schedule in schedules:
        provenance = schedule.poll_provenance
        if not provenance:
            blockers.append("missing_provenance")
            continue
        if len(provenance) != schedule.consensus_count:
            blockers.append("provenance_count_mismatch")
        contributors: list[dict[str, str]] = []
        seen_source_ids: set[str] = set()
        for item in provenance:
            if not isinstance(item, PollProvenance):
                blockers.append("invalid_contributor")
                continue
            if not isinstance(item.source_id, str) or not item.source_id:
                blockers.append("invalid_source_id")
                continue
            if item.source_id in seen_source_ids:
                blockers.append("duplicate_source_id")
            if not isinstance(item.poll_id, UUID):
                blockers.append("invalid_poll_id")
                continue
            if item.poll_id in seen_poll_ids:
                blockers.append("duplicate_poll_id")
            if item.is_cached is not False:
                blockers.append("cached_or_ambiguous_contributor")
            if (
                not isinstance(item.completed_at, datetime)
                or item.completed_at.tzinfo is None
                or item.completed_at.utcoffset() is None
            ):
                blockers.append("invalid_contributor_timestamp")
                continue

            seen_source_ids.add(item.source_id)
            seen_poll_ids.add(item.poll_id)
            completed_at = item.completed_at.astimezone(timezone.utc)
            if (
                now_utc - completed_at > timedelta(minutes=15)
                or completed_at > now_utc + timedelta(minutes=5)
            ):
                blockers.append("stale_or_future_contributor")
            completion_times.append(completed_at)
            contributors.append(
                {"source_id": item.source_id, "poll_id": str(item.poll_id)}
            )
            observations_summary.append(
                f"{queue}.{subqueue}:{item.source_id}:{item.poll_id}:"
                f"{'cached' if item.is_cached is not False else 'fresh'}"
            )
        provenance_profiles.append(
            {
                "queue": queue,
                "subqueue": subqueue,
                "contributors": sorted(
                    contributors,
                    key=lambda item: (item["source_id"], item["poll_id"]),
                ),
            }
        )

    if (
        completion_times
        and max(completion_times) - min(completion_times)
        > MAX_PROFILE_OBSERVATION_SKEW
    ):
        blockers.append("profile_observation_skew")
    elif not completion_times and not blockers:
        blockers.append("profile_observation_skew")
    blockers = list(dict.fromkeys(blockers))
    if blockers:
        return CollectionValidationReport(
            False,
            None,
            tuple(blockers),
            tuple(observations_summary),
        )

    identity = {
        "region_slug": region_slug,
        "schedule_date": schedule_date.isoformat(),
        "schedule_fingerprint": fingerprint,
        "profiles": sorted(
            provenance_profiles,
            key=lambda item: (item["queue"], item["subqueue"]),
        ),
    }
    collection_id = hashlib.sha256(
        json.dumps(
            identity,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return CollectionValidationReport(
        True,
        collection_id,
        (),
        tuple(observations_summary),
    )


def prepare_signed_parts(summary: str) -> list[tuple[str, str]]:
    signature_suffix = f"\n\n{SIGNATURE_MARKER} {SIGNATURE_HANDLE}"
    if utf16_length(signature_suffix) != MAX_MESSAGE_LENGTH - AUTOPOST_SPLIT_LIMIT:
        raise AutopostError("Unexpected SignedBot signature length")
    unsigned_parts = split_region_outage_summary(summary, limit=AUTOPOST_SPLIT_LIMIT)
    if not unsigned_parts or len(unsigned_parts) > AUTOPOST_MESSAGE_PART_LIMIT:
        raise AutopostError("Autopost message part count is outside the supported range")

    ready_parts: list[tuple[str, str]] = []
    for part in unsigned_parts:
        signed_text, entities = append_signature(
            part,
            parse_mode=None,
            max_length=MAX_MESSAGE_LENGTH,
        )
        if utf16_length(signed_text) > MAX_MESSAGE_LENGTH:
            raise AutopostError("Signed autopost part exceeds Telegram's UTF-16 limit")
        serialized_entities = json.dumps(
            [
                entity.model_dump(mode="json", exclude_none=True)
                if hasattr(entity, "model_dump")
                else entity
                for entity in (entities or [])
            ],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        ready_parts.append((signed_text, serialized_entities))
    return ready_parts


async def _get_complete_schedule(
    parser: AlertsParser,
    region_slug: str,
    *,
    now: datetime | None = None,
) -> tuple[
    date,
    str,
    str | None,
    str,
    list[tuple[str, str]],
    list[tuple[int, int, DaySchedule]],
]:
    if not is_region_eligible(region_slug):
        raise CoverageUnavailableError("Region coverage is not verified for autopost")
    local_now = (now or datetime.now(KYIV_TZ)).astimezone(KYIV_TZ)
    expected_date = local_now.date()
    expected = AUTOPOST_REGION_PROFILES[region_slug]
    profiles = validate_expected_profiles(
        expected,
        parser.supported_profiles(region_slug),
    )

    schedules: list[tuple[int, int, DaySchedule]] = []
    for profile in profiles:
        try:
            schedule = await asyncio.to_thread(
                parser.get_schedule,
                region_slug,
                profile[0],
                profile[1],
            )
        except Exception as error:
            raise IncompleteScheduleError(f"Could not fetch profile {profile}") from error
        _verify_schedule(
            schedule,
            region_slug=region_slug,
            profile=profile,
            expected_date=expected_date,
            now=local_now,
        )
        schedules.append((profile[0], profile[1], schedule))

    observation_times = [
        schedule.fetched_at.astimezone(KYIV_TZ)
        for _, _, schedule in schedules
        if schedule.fetched_at is not None
    ]
    if (
        not observation_times
        or max(observation_times) - min(observation_times)
        > MAX_PROFILE_OBSERVATION_SKEW
    ):
        raise ScheduleValidationError(
            ScheduleValidationReport(
                completeness_ok=True,
                freshness_ok=False,
                blockers=("profile_observation_skew",),
                intervals=(),
            )
        )

    fingerprint, payload_json = _canonical_fingerprint(
        region_slug,
        expected_date,
        schedules,
    )
    collection_id = _canonical_collection_id(
        region_slug,
        expected_date,
        fingerprint,
        profiles,
        schedules,
        now=local_now,
    )
    summary = format_region_outage_summary(_region_name(region_slug), schedules)
    parts = prepare_signed_parts(summary)
    return expected_date, fingerprint, collection_id, payload_json, parts, schedules


class AutopostService:
    def __init__(
        self,
        *,
        bot: Bot,
        db: Database,
        parser: AlertsParser,
        worker_id: str | None = None,
    ) -> None:
        self.bot = bot
        self.db = db
        self.parser = parser
        self.worker_id = worker_id or str(uuid.uuid4())
        self._live_authorized = False

    @property
    def mode(self) -> str:
        return (
            "live"
            if self._live_authorized and any(AUTOPOST_REGION_PROFILES.values())
            else "dry-run"
        )

    def authorize_live(self) -> None:
        if not any(AUTOPOST_REGION_PROFILES.values()):
            raise CoverageUnavailableError(
                "Live Autopost is blocked because no expected profiles are approved"
            )
        self._live_authorized = True

    def disarm_live(self) -> None:
        self._live_authorized = False

    async def get_complete_schedule(
        self,
        region_slug: str,
        *,
        now: datetime | None = None,
    ) -> tuple[
        date,
        str,
        str | None,
        str,
        list[tuple[str, str]],
        list[tuple[int, int, DaySchedule]],
    ]:
        return await _get_complete_schedule(self.parser, region_slug, now=now)

    async def run_config(self, config: AutopostConfig, *, now: datetime | None = None) -> None:
        if self.mode != "live":
            raise AutopostError("Live Autopost has not been explicitly authorized")
        if not config.enabled or not is_region_eligible(config.region_slug):
            return
        local_now = (now or datetime.now(KYIV_TZ)).astimezone(KYIV_TZ)
        try:
            (
                schedule_date,
                fingerprint,
                collection_id,
                payload_json,
                parts,
                _,
            ) = await self.get_complete_schedule(config.region_slug, now=local_now)
        except (CoverageUnavailableError, IncompleteScheduleError) as error:
            await self.db.reset_autopost_candidate(config.id)
            logger.warning(
                "Skipping autopost observation for config_id=%s: %s",
                config.id,
                error,
            )
            return

        if self.mode != "live":
            return
        if local_now.time().replace(tzinfo=None) >= parse_post_time(config.post_time):
            await self.db.create_daily_autopost_publication(
                config_id=config.id,
                schedule_date=schedule_date,
                fingerprint=fingerprint,
                payload_json=payload_json,
                parts=parts,
            )

        if config.last_published_fingerprint is None:
            await self.db.reset_autopost_candidate(config.id)
            return
        if collection_id is None:
            await self.db.reset_autopost_candidate(config.id)
            return
        if self.mode != "live":
            return
        consecutive_count = await self.db.observe_autopost_candidate(
            config_id=config.id,
            schedule_date=schedule_date,
            fingerprint=fingerprint,
            observation_id=collection_id,
        )
        if (
            self.mode == "live"
            and consecutive_count >= 2
            and fingerprint != config.last_published_fingerprint
        ):
            await self.db.create_change_autopost_publication(
                config_id=config.id,
                schedule_date=schedule_date,
                fingerprint=fingerprint,
                payload_json=payload_json,
                parts=parts,
            )

    async def process_publication(self, publication_id: int) -> None:
        if self.mode != "live":
            raise AutopostError("Live Autopost has not been explicitly authorized")
        while True:
            if self.mode != "live":
                return
            claimed = await self.db.claim_next_autopost_message(
                publication_id,
                lease_owner=self.worker_id,
            )
            if claimed is None:
                return
            part, chat_id = claimed
            if self.mode != "live":
                return
            try:
                entities_data = json.loads(part.entities_json)
                entities = [MessageEntity.model_validate(entity) for entity in entities_data]
                result = await self.bot.send_message(
                    chat_id=chat_id,
                    text=part.text,
                    entities=entities or None,
                )
            except TelegramRetryAfter as error:
                await self._finish_delivery(
                    part,
                    status="retry_wait",
                    error=str(error),
                    retry_after_seconds=max(1, int(error.retry_after)),
                )
                return
            except _SAFE_RETRY_ERRORS as error:
                await self._finish_delivery(
                    part,
                    status="failed",
                    error=str(error),
                )
                return
            except Exception as error:
                await self._finish_delivery(
                    part,
                    status="unknown",
                    error=f"{type(error).__name__}: {error}",
                )
                return

            if not await self._finish_delivery(
                part,
                status="sent",
                telegram_message_id=result.message_id,
            ):
                return

    async def _finish_delivery(
        self,
        part: AutopostPublicationMessage,
        *,
        status: str,
        error: str | None = None,
        telegram_message_id: int | None = None,
        retry_after_seconds: int = 0,
    ) -> bool:
        if error is not None:
            logger.warning(
                "Autopost delivery for publication_id=%s part_id=%s ended as %s: %s",
                part.publication_id,
                part.id,
                status,
                error,
            )
        try:
            persisted = await self.db.finish_autopost_message(
                message_id=part.id,
                lease_owner=self.worker_id,
                status=status,
                telegram_message_id=telegram_message_id,
                error=error,
                retry_after_seconds=retry_after_seconds,
            )
            if not persisted:
                logger.warning(
                    "Autopost delivery result for message_id=%s was not persisted; "
                    "the lease is no longer owned by this worker",
                    part.id,
                )
            return persisted
        except Exception:
            logger.exception(
                "Could not persist autopost delivery result for message_id=%s; "
                "the lease will expire to unknown",
                part.id,
            )
            return False

    async def run_dry_run(
        self,
        *,
        now: datetime | None = None,
    ) -> list[tuple[AutopostConfig, PreviewResult]]:
        from services.autopost_preview import AutopostPreviewService

        results: list[tuple[AutopostConfig, PreviewResult]] = []
        preview = AutopostPreviewService()
        configs = await self.db.list_autopost_configs(enabled_only=True)
        for config in configs:
            result = await preview.preview_config(
                config.region_slug,
                config_id=config.id,
                now=now,
            )
            results.append((config, result))
            logger.info(
                "Autopost dry-run config_id=%s region=%s status=%s daily=%s change=%s blockers=%s",
                config.id,
                config.region_slug,
                result.status,
                result.daily_eligible,
                result.change_eligible,
                ",".join(blocker.code for blocker in result.blockers) or "none",
            )
        return results

    async def run_once(self, *, now: datetime | None = None) -> None:
        if self.mode != "live":
            self.disarm_live()
            await self.run_dry_run(now=now)
            return
        await self.db.recover_expired_autopost_messages()
        for config in await self.db.list_autopost_configs(enabled_only=True):
            try:
                await self.run_config(config, now=now)
            except Exception:
                logger.exception("Autopost processing failed for config_id=%s", config.id)
        for publication_id in await self.db.list_dispatchable_autopost_publications():
            try:
                await self.process_publication(publication_id)
            except Exception:
                logger.exception(
                    "Autopost delivery failed for publication_id=%s",
                    publication_id,
                )
