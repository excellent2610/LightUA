from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Callable, Protocol

import asyncpg

from bot.message_signature import MAX_MESSAGE_LENGTH
from db.models import AUTOPOST_REGION_PROFILES, AutopostPreviewState
from parsing.alerts_parser import AlertsParser, DaySchedule
from services.autopost import (
    AutopostError,
    CollectionValidationReport,
    CoverageUnavailableError,
    IncompleteScheduleError,
    ScheduleValidationError,
    _get_complete_schedule,
    _validate_collection_provenance,
    is_region_eligible,
    parse_post_time,
    utf16_length,
)
from utils.time_utils import KYIV_TZ


@dataclass(frozen=True, slots=True)
class PreviewBlocker:
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class PreviewResult:
    allowed: bool
    region_slug: str
    schedule_date: date | None
    completeness_ok: bool | None
    freshness_ok: bool | None
    provenance_ok: bool | None
    blockers: tuple[PreviewBlocker, ...]
    collection_id: str | None
    fingerprint: str | None
    parts: tuple[str, ...]
    part_lengths: tuple[int, ...]
    part_limits_ok: tuple[bool, ...]
    daily_eligible: bool | None
    change_eligible: bool | None
    eligibility_available: bool
    observations_summary: tuple[str, ...] = ()
    daily_run_exists: bool | None = None
    fingerprint_publication_exists: bool | None = None
    observation_already_seen: bool | None = None
    candidate_observations: int | None = None
    confirmations_after_observation: int | None = None
    daily_run_status: str | None = None
    fingerprint_publication_statuses: tuple[str, ...] = ()

    @property
    def coverage_ok(self) -> bool:
        return not any(
            blocker.code in {"no_approved_profiles", "coverage_mismatch"}
            for blocker in self.blockers
        )

    @property
    def part_count(self) -> int:
        return len(self.parts)

    @property
    def status(self) -> str:
        return "READY" if self.allowed else "BLOCKED"


class _Parser(Protocol):
    def supported_profiles(self, region_slug: str) -> tuple[tuple[int, int], ...]: ...

    def get_schedule(self, region_slug: str, queue: int, subqueue: int) -> DaySchedule: ...

    def close(self) -> None: ...


class _PreviewStateReader(Protocol):
    async def read_autopost_preview_state(
        self,
        *,
        config_id: int,
        schedule_date: date,
        fingerprint: str,
        observation_id: str | None,
    ) -> AutopostPreviewState | None: ...


_BLOCKER_MESSAGES = {
    "no_approved_profiles": "Для регіону немає затверджених expected profiles.",
    "coverage_mismatch": "Expected profiles не збігаються з профілями графіка.",
    "schedule_incomplete": "Графік неповний або не пройшов production validation.",
    "schedule_fetch_failed": "Не вдалося отримати повний графік.",
    "schedule_freshness_failed": "Графік застарілий або має невалідний час отримання.",
    "schedule_stale": "Час отримання графіка старший за production freshness limit.",
    "schedule_timestamp_in_future": "Час отримання графіка надто далеко в майбутньому.",
    "missing_or_invalid_fetch_timestamp": "У графіку немає валідного часу отримання.",
    "profile_observation_skew": "Профілі отримані надто далеко один від одного.",
    "schedule_date_mismatch": "Дата графіка не відповідає поточній даті.",
    "schedule_profile_mismatch": "Повернутий графік не відповідає expected profile.",
    "invalid_source_metadata": "У графіку відсутні валідні метадані джерела.",
    "schedule_conflict": "Для графіка виявлено conflict.",
    "consensus_unverified": "Consensus графіка не підтверджений.",
    "consensus_missing": "У графіку немає підтверджених consensus contributors.",
    "invalid_default_state": "Графік має невалідний default state.",
    "invalid_confirmed_empty_schedule": "Порожній графік має несумісні інтервали або default state.",
    "unconfirmed_empty_schedule": "Порожній графік не позначений як підтверджено порожній.",
    "schedule_does_not_cover_full_day": "Інтервали не покривають повний день.",
    "invalid_schedule_intervals": "Інтервали графіка невалідні.",
    "formatting_failed": "Не вдалося сформувати production-повідомлення.",
    "provenance_missing": "Provenance не підтверджена; change confirmation заблоковано.",
    "provenance_cached": "Є cached або неоднозначний contributor; change confirmation заблоковано.",
    "provenance_stale": "Provenance застаріла або має неузгоджені timestamps.",
    "provenance_invalid": "Provenance має відсутній, повторний або невалідний contributor.",
    "profile_coverage_mismatch": "Provenance не охоплює рівно всі expected profiles.",
    "part_over_limit": "Принаймні одна частина перевищує Telegram UTF-16 ліміт.",
    "config_required_for_eligibility": "Для оцінки eligibility потрібен Autopost config ID.",
    "eligibility_unavailable": "Безпечний read-only стан Autopost у БД недоступний.",
    "config_not_found": "Autopost-конфігурацію не знайдено.",
    "config_region_mismatch": "Регіон конфігурації не відповідає Preview.",
    "config_disabled": "Autopost-конфігурація вимкнена.",
    "daily_time_not_reached": "Щоденний час публікації ще не настав.",
    "daily_already_exists": "Щоденний запуск для цієї дати вже існує.",
    "observation_already_seen": "Цей collection ID вже записаний; він не збільшує лічильник.",
    "candidate_needs_observation": "Candidate ще потребує незалежного повного спостереження.",
    "no_change_baseline": "Немає попереднього fingerprint для підтвердження зміни.",
    "fingerprint_unchanged": "Fingerprint збігається з останньою опублікованою версією.",
}


def _blocker(code: str) -> PreviewBlocker:
    return PreviewBlocker(
        code=code,
        message=_BLOCKER_MESSAGES.get(code, "Перевірка Preview не пройдена."),
    )


def _create_isolated_parser() -> AlertsParser:
    return AlertsParser(timeout_seconds=15)


def _create_database_reader() -> _PreviewStateReader:
    from db.database import Database

    return Database("unused")


def _provenance_blocker_codes(report: CollectionValidationReport) -> tuple[str, ...]:
    codes: list[str] = []
    for reason in report.blockers:
        if reason == "missing_provenance":
            codes.append("provenance_missing")
        elif reason == "cached_or_ambiguous_contributor":
            codes.append("provenance_cached")
        elif reason in {
            "stale_or_future_contributor",
            "profile_observation_skew",
        }:
            codes.append("provenance_stale")
        elif reason == "profile_coverage_mismatch":
            codes.append("profile_coverage_mismatch")
        else:
            codes.append("provenance_invalid")
    return tuple(dict.fromkeys(codes))


class AutopostPreviewService:
    def __init__(
        self,
        *,
        parser_factory: Callable[[], _Parser] | None = None,
        database_reader_factory: Callable[[], _PreviewStateReader] | None = None,
    ) -> None:
        self._parser_factory = parser_factory or _create_isolated_parser
        self._database_reader_factory = (
            database_reader_factory or _create_database_reader
        )

    async def preview_config(
        self,
        region_slug: str,
        *,
        config_id: int | None = None,
        now: datetime | None = None,
    ) -> PreviewResult:
        if not is_region_eligible(region_slug):
            return PreviewResult(
                allowed=False,
                region_slug=region_slug,
                schedule_date=None,
                completeness_ok=None,
                freshness_ok=None,
                provenance_ok=None,
                blockers=(_blocker("no_approved_profiles"),),
                collection_id=None,
                fingerprint=None,
                parts=(),
                part_lengths=(),
                part_limits_ok=(),
                daily_eligible=None,
                change_eligible=None,
                eligibility_available=False,
            )

        local_now = (now or datetime.now(KYIV_TZ)).astimezone(KYIV_TZ)
        try:
            parser = self._parser_factory()
        except (OSError, RuntimeError, ValueError):
            return self._failed_result(
                region_slug,
                "schedule_fetch_failed",
            )

        try:
            try:
                (
                    schedule_date,
                    fingerprint,
                    collection_id,
                    _,
                    signed_parts,
                    schedules,
                ) = await _get_complete_schedule(parser, region_slug, now=local_now)
            except CoverageUnavailableError:
                return self._failed_result(
                    region_slug,
                    "coverage_mismatch",
                )
            except ScheduleValidationError as error:
                report = error.report
                blockers = tuple(
                    _blocker(
                        code
                        if code in _BLOCKER_MESSAGES
                        else "schedule_incomplete"
                    )
                    for code in report.blockers
                )
                return PreviewResult(
                    allowed=False,
                    region_slug=region_slug,
                    schedule_date=None,
                    completeness_ok=report.completeness_ok,
                    freshness_ok=report.freshness_ok,
                    provenance_ok=None,
                    blockers=blockers,
                    collection_id=None,
                    fingerprint=None,
                    parts=(),
                    part_lengths=(),
                    part_limits_ok=(),
                    daily_eligible=None,
                    change_eligible=None,
                    eligibility_available=False,
                )
            except IncompleteScheduleError:
                return self._failed_result(
                    region_slug,
                    "schedule_fetch_failed",
                )
            except AutopostError:
                return self._failed_result(
                    region_slug,
                    "formatting_failed",
                )
        finally:
            parser.close()

        expected_profiles = tuple(sorted(AUTOPOST_REGION_PROFILES[region_slug]))
        provenance = _validate_collection_provenance(
            region_slug,
            schedule_date,
            fingerprint,
            expected_profiles,
            schedules,
            now=local_now,
        )
        blockers = list(_blocker(code) for code in _provenance_blocker_codes(provenance))
        lengths = tuple(utf16_length(text) for text, _ in signed_parts)
        limits_ok = tuple(length <= MAX_MESSAGE_LENGTH for length in lengths)
        if not all(limits_ok):
            blockers.append(_blocker("part_over_limit"))

        daily_eligible: bool | None = None
        change_eligible: bool | None = None
        eligibility_available = False
        daily_run_exists: bool | None = None
        daily_run_status: str | None = None
        fingerprint_publication_exists: bool | None = None
        fingerprint_publication_statuses: tuple[str, ...] = ()
        observation_already_seen: bool | None = None
        candidate_observations: int | None = None
        confirmations_after_observation: int | None = None

        if config_id is None:
            blockers.append(_blocker("config_required_for_eligibility"))
        else:
            state_available, state = await self._read_eligibility_state(
                config_id=config_id,
                schedule_date=schedule_date,
                fingerprint=fingerprint,
                observation_id=collection_id,
            )
            if not state_available:
                blockers.append(_blocker("eligibility_unavailable"))
            elif state is None:
                blockers.append(_blocker("config_not_found"))
            else:
                eligibility_available = True
                daily_run_exists = state.daily_run_exists
                daily_run_status = state.daily_run_status
                fingerprint_publication_exists = (
                    state.fingerprint_publication_exists
                )
                fingerprint_publication_statuses = (
                    state.fingerprint_publication_statuses
                )
                observation_already_seen = state.observation_exists
                candidate_observations = state.candidate_observations
                config_matches = state.region_slug == region_slug

                if not config_matches:
                    blockers.append(_blocker("config_region_mismatch"))
                if not state.enabled:
                    blockers.append(_blocker("config_disabled"))
                daily_time_reached = (
                    local_now.time().replace(tzinfo=None)
                    >= parse_post_time(state.post_time)
                )
                daily_eligible = (
                    config_matches
                    and state.enabled
                    and daily_time_reached
                    and not state.daily_run_exists
                )
                if not daily_time_reached:
                    blockers.append(_blocker("daily_time_not_reached"))
                if state.daily_run_exists:
                    blockers.append(_blocker("daily_already_exists"))

                if state.last_published_fingerprint is None:
                    blockers.append(_blocker("no_change_baseline"))
                elif state.last_published_fingerprint == fingerprint:
                    blockers.append(_blocker("fingerprint_unchanged"))

                if collection_id is None:
                    confirmations_after_observation = 0
                elif state.candidate_fingerprint == fingerprint:
                    confirmations_after_observation = (
                        state.candidate_observations
                        if state.observation_exists
                        else min(2, state.candidate_observations + 1)
                    )
                elif state.observation_exists:
                    confirmations_after_observation = 0
                else:
                    confirmations_after_observation = 1
                if state.observation_exists:
                    blockers.append(_blocker("observation_already_seen"))
                if (
                    confirmations_after_observation is None
                    or confirmations_after_observation < 2
                ):
                    blockers.append(_blocker("candidate_needs_observation"))

                change_eligible = (
                    config_matches
                    and state.enabled
                    and state.last_published_fingerprint is not None
                    and state.last_published_fingerprint != fingerprint
                    and provenance.valid
                    and confirmations_after_observation is not None
                    and confirmations_after_observation >= 2
                )

        return PreviewResult(
            allowed=bool(limits_ok) and all(limits_ok),
            region_slug=region_slug,
            schedule_date=schedule_date,
            completeness_ok=True,
            freshness_ok=True,
            provenance_ok=provenance.valid,
            blockers=tuple(blockers),
            collection_id=collection_id,
            fingerprint=fingerprint,
            parts=tuple(text for text, _ in signed_parts),
            part_lengths=lengths,
            part_limits_ok=limits_ok,
            daily_eligible=daily_eligible,
            change_eligible=change_eligible,
            eligibility_available=eligibility_available,
            observations_summary=provenance.observations_summary,
            daily_run_exists=daily_run_exists,
            fingerprint_publication_exists=fingerprint_publication_exists,
            observation_already_seen=observation_already_seen,
            candidate_observations=candidate_observations,
            confirmations_after_observation=confirmations_after_observation,
            daily_run_status=daily_run_status,
            fingerprint_publication_statuses=fingerprint_publication_statuses,
        )

    async def _read_eligibility_state(
        self,
        *,
        config_id: int,
        schedule_date: date,
        fingerprint: str,
        observation_id: str | None,
    ) -> tuple[bool, AutopostPreviewState | None]:
        try:
            reader = self._database_reader_factory()
            return True, await reader.read_autopost_preview_state(
                config_id=config_id,
                schedule_date=schedule_date,
                fingerprint=fingerprint,
                observation_id=observation_id,
            )
        except (
            RuntimeError,
            OSError,
            TimeoutError,
            asyncpg.InterfaceError,
            asyncpg.PostgresError,
        ):
            return False, None

    @staticmethod
    def _failed_result(
        region_slug: str,
        blocker_code: str,
    ) -> PreviewResult:
        blockers = (_blocker(blocker_code),)
        return PreviewResult(
            allowed=False,
            region_slug=region_slug,
            schedule_date=None,
            completeness_ok=None,
            freshness_ok=None,
            provenance_ok=None,
            blockers=blockers,
            collection_id=None,
            fingerprint=None,
            parts=(),
            part_lengths=(),
            part_limits_ok=(),
            daily_eligible=None,
            change_eligible=None,
            eligibility_available=False,
        )


def _jsonable_result(result: PreviewResult) -> dict[str, object]:
    payload = asdict(result)
    if result.schedule_date is not None:
        payload["schedule_date"] = result.schedule_date.isoformat()
    payload["status"] = result.status
    payload["coverage_ok"] = result.coverage_ok
    payload["part_count"] = result.part_count
    return payload


def format_preview_report(result: PreviewResult) -> str:
    if any(item.code == "no_approved_profiles" for item in result.blockers):
        heading = "BLOCKED: no approved expected profiles"
    else:
        heading = result.status

    def display(value: bool | None) -> str:
        if value is None:
            return "N/A"
        return "PASS" if value else "BLOCKED"

    lines = [
        heading,
        f"Region: {result.region_slug}",
        f"Coverage: {display(result.coverage_ok)}",
        f"Schedule date: {result.schedule_date or 'N/A'}",
        f"Completeness: {display(result.completeness_ok)}",
        f"Freshness: {display(result.freshness_ok)}",
        f"Provenance: {display(result.provenance_ok)}",
        f"Collection ID: {result.collection_id or 'N/A'}",
        f"Fingerprint: {result.fingerprint or 'N/A'}",
        f"Parts: {result.part_count}",
        f"Eligibility available: {display(result.eligibility_available)}",
        f"Daily eligible: {display(result.daily_eligible)}",
        f"Change eligible: {display(result.change_eligible)}",
    ]
    if result.daily_run_exists is not None:
        lines.append(f"Daily run exists: {display(result.daily_run_exists)}")
        lines.append(f"Daily run status: {result.daily_run_status or 'N/A'}")
    if result.fingerprint_publication_exists is not None:
        lines.append(
            "Fingerprint publication exists: "
            f"{display(result.fingerprint_publication_exists)}"
        )
        lines.append(
            "Fingerprint publication statuses: "
            f"{', '.join(result.fingerprint_publication_statuses) or 'N/A'}"
        )
    if result.observation_already_seen is not None:
        lines.append(
            f"Observation already seen: {display(result.observation_already_seen)}"
        )
    if result.candidate_observations is not None:
        lines.append(f"Candidate observations: {result.candidate_observations}")
    if result.confirmations_after_observation is not None:
        lines.append(
            "Confirmations after this observation: "
            f"{result.confirmations_after_observation}"
        )
    if result.observations_summary:
        lines.append("Observations:")
        lines.extend(f"- {item}" for item in result.observations_summary)

    if result.blockers:
        lines.append("Blockers:")
        lines.extend(
            f"- {item.code}: {item.message}" for item in result.blockers
        )
    if result.parts:
        lines.append("Signed parts (not sent):")
        for index, (part, length, within_limit) in enumerate(
            zip(result.parts, result.part_lengths, result.part_limits_ok, strict=True),
            start=1,
        ):
            limit_status = "within limit" if within_limit else "OVER LIMIT"
            lines.append(
                f"--- Part {index}: UTF-16 {length}/{MAX_MESSAGE_LENGTH} "
                f"({limit_status}) ---"
            )
            lines.append(part)
    return "\n".join(lines)


async def _run_cli(
    region_slug: str,
    config_id: int | None,
    *,
    as_json: bool = False,
) -> int:
    result = await AutopostPreviewService().preview_config(
        region_slug,
        config_id=config_id,
    )
    if as_json:
        print(json.dumps(_jsonable_result(result), ensure_ascii=False, indent=2))
    else:
        print(format_preview_report(result))
    if not result.allowed:
        return 1
    if config_id is not None and not result.eligibility_available:
        return 1
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only Autopost schedule preview")
    parser.add_argument("--region", required=True, help="Autopost region slug")
    parser.add_argument("--config-id", type=int, help="Autopost config ID for eligibility")
    parser.add_argument("--json", action="store_true", help="Print structured JSON")
    args = parser.parse_args()
    raise SystemExit(
        asyncio.run(_run_cli(args.region, args.config_id, as_json=args.json))
    )


if __name__ == "__main__":
    main()
