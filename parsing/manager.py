from __future__ import annotations

import logging
import re
import time
from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Lock, local
from urllib.parse import urlsplit
from uuid import uuid4

import requests

from parsing.adapters import BezSvitlaParser, EGrafikParser, MapaSvitlaParser
from parsing.alerts_energy import AlertsEnergyParser
from parsing.alerts_org import AlertsOrgParser
from parsing.base import SourceAdapter
from parsing.cache import ScheduleCache
from parsing.config import load_parser_config
from parsing.consensus import ConsensusResult, build_consensus
from parsing.coverage import SOURCE_REGION_TARGETS
from parsing.health import ParserHealth
from parsing.models import FetchStatus, SourceScheduleObservation, SourceTarget
from parsing.normalization import KYIV_TZ, covers_full_day
from parsing.regions import CITY_REGIONS, STATIC_REGIONS
from parsing.source_independence import source_independence_groups_for_region


logger = logging.getLogger(__name__)
MAX_SOURCE_UPDATE_AGE = timedelta(hours=36)
MAX_OBSERVATION_AGE = timedelta(minutes=45)


class ParserManager:
    def __init__(
        self,
        *,
        config_path=None,
        timeout_seconds: int | None = None,
        source_independence_groups: Mapping[str, str] | None = None,
    ) -> None:
        self.config_path = config_path
        self.config = load_parser_config(config_path) if config_path else load_parser_config()
        self._source_independence_groups = (
            None
            if source_independence_groups is None
            else dict(source_independence_groups)
        )
        self._timeout_override = timeout_seconds
        if timeout_seconds is not None:
            if timeout_seconds < 1:
                raise ValueError("timeout_seconds must be positive")
            self.config = replace(self.config, timeout_seconds=timeout_seconds)
        self.adapters: dict[str, SourceAdapter] = {
            "egrafik": EGrafikParser(),
            "mapasvitla": MapaSvitlaParser(),
            "alerts_energy": AlertsEnergyParser(),
            "bezsvitla": BezSvitlaParser(),
            "alerts_org": AlertsOrgParser(),
        }
        self.cache = ScheduleCache(ttl_seconds=900)
        self.health_by_profile: dict[tuple[str, str, int, int], ParserHealth] = {}
        self.health = {source_id: ParserHealth() for source_id in self.adapters}
        self._last_observations: dict[
            tuple[str, str, int, int], SourceScheduleObservation
        ] = {}
        self._active_sources: dict[tuple[str, int, int], str] = {}
        self._considered_sources: dict[tuple[str, int, int], frozenset[str]] = {}
        self._profile_locks: dict[tuple[str, int, int], Lock] = {}
        self._lock = Lock()
        self._executor_lock = Lock()
        self._executor_parallelism = self.config.parallelism
        self._executor: ThreadPoolExecutor | None = ThreadPoolExecutor(
            max_workers=self._executor_parallelism,
            thread_name_prefix="lightua-parser",
        )
        self._closed = False
        self._session_local = local()
        self._sessions: list[requests.Session] = []

    def _get_session(self) -> requests.Session:
        session = getattr(self._session_local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers.update({
                "User-Agent": "Mozilla/5.0 (compatible; LightUA/3.0; schedule reader)",
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "uk-UA,uk;q=0.9,en;q=0.5",
            })
            with self._lock:
                self._sessions.append(session)
            self._session_local.session = session
        return session

    def reload_config(self) -> None:
        updated = load_parser_config(self.config_path) if self.config_path else load_parser_config()
        if self._timeout_override is not None:
            updated = replace(updated, timeout_seconds=self._timeout_override)
        elif self.config_path is None:
            updated = replace(updated, timeout_seconds=self.config.timeout_seconds)
        if updated.parallelism != self._executor_parallelism:
            self._resize_executor(updated.parallelism)
        self.config = updated
        for source_id, health in self.health.items():
            health.enabled = bool(self.config.parsers.get(source_id, {}).get("enabled", True))
        for (source_id, _region, _queue, _subqueue), health in self.health_by_profile.items():
            health.enabled = bool(self.config.parsers.get(source_id, {}).get("enabled", True))

    def _close_sessions(self) -> None:
        with self._lock:
            sessions, self._sessions = self._sessions, []
        for session in sessions:
            session.close()

    def _resize_executor(self, parallelism: int) -> None:
        with self._executor_lock:
            if self._closed:
                raise RuntimeError("ParserManager is closed")
            if parallelism == self._executor_parallelism:
                return
            previous = self._executor
            self._executor = ThreadPoolExecutor(
                max_workers=parallelism,
                thread_name_prefix="lightua-parser",
            )
            self._executor_parallelism = parallelism
            if previous is not None:
                previous.shutdown(wait=True)
            self._close_sessions()

    def close(self) -> None:
        with self._executor_lock:
            if self._closed:
                return
            self._closed = True
            executor, self._executor = self._executor, None
            if executor is not None:
                executor.shutdown(wait=True)
            self._close_sessions()

    def __enter__(self) -> "ParserManager":
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def _target(self, region_slug: str, queue: int, subqueue: int, source_id: str) -> SourceTarget:
        region = region_slug.strip() if isinstance(region_slug, str) else ""
        if not region:
            raise ValueError("Region slug is required")
        if source_id == "alerts_org":
            known_slugs = {item.slug for item in (*STATIC_REGIONS, *CITY_REGIONS)}
            if region not in known_slugs:
                raise ValueError(f"Region is not in the verified legacy region catalog: {region}")
            if queue > 60:
                raise ValueError(f"Legacy queue is outside the parser's verified range: {queue}")
            url = f"https://alerts.org.ua/{region}/"
            target_config = {}
        else:
            target_config = SOURCE_REGION_TARGETS.get(region, {}).get(source_id)
            if target_config is None:
                raise ValueError(f"Region has no verified operator mapping: {region}")
            if f"{queue}.{subqueue}" not in target_config["queues"]:
                raise ValueError(f"Queue has no verified mapping for {source_id}: {queue}.{subqueue}")
            source_region = target_config["source_region_slug"]
            if source_id == "mapasvitla":
                url = target_config["url_template"].format(
                    source_region=source_region,
                    operator=target_config["operator_id"],
                    queue=queue,
                    subqueue=subqueue,
                )
            elif source_id == "alerts_energy":
                url = target_config["url_template"].format(
                    source_region=source_region, queue=queue, subqueue=subqueue
                )
            elif source_id in {"egrafik", "bezsvitla"}:
                url = target_config["url_template"].format(source_region=source_region)
            else:
                raise ValueError(f"Unknown parser source: {source_id}")
        if source_id not in self.adapters:
            raise ValueError(f"Unknown parser source: {source_id}")
        return SourceTarget(
            url,
            region,
            queue,
            subqueue,
            operator_id=target_config.get("operator_id"),
            source_region_slug=target_config.get("source_region_slug"),
            region_marker=target_config.get("region_marker"),
        )

    def supports_region(self, region_slug: str) -> bool:
        if not self.config.enabled:
            return False
        return any(
            source_id in self.adapters
            and source_id != "alerts_org"
            and self.config.parsers.get(source_id, {}).get("enabled", False)
            and self._has_verified_route(target)
            for source_id, target in SOURCE_REGION_TARGETS.get(region_slug, {}).items()
        )

    def supports_profile(self, region_slug: str, queue: int, subqueue: int) -> bool:
        if (
            not self.config.enabled
            or queue < 1
            or subqueue < 1
        ):
            return False
        queue_name = f"{queue}.{subqueue}"
        return any(
            source_id in self.adapters
            and source_id != "alerts_org"
            and self.config.parsers.get(source_id, {}).get("enabled", False)
            and self._has_verified_route(target, queue_name)
            for source_id, target in SOURCE_REGION_TARGETS.get(region_slug, {}).items()
        )

    def supported_profiles(self, region_slug: str) -> tuple[tuple[int, int], ...]:
        if not self.config.enabled:
            return ()

        profiles: set[str] = set()
        for source_id, target in SOURCE_REGION_TARGETS.get(region_slug, {}).items():
            if (
                source_id in self.adapters
                and source_id != "alerts_org"
                and self.config.parsers.get(source_id, {}).get("enabled", False)
                and self._has_verified_route(target)
            ):
                profiles.update(
                    set(target.get("queues", ()))
                    & set(target.get("live_verified_queues", ()))
                )

        result: list[tuple[int, int]] = []
        for queue_name in profiles:
            queue, separator, subqueue = queue_name.partition(".")
            if separator and queue.isdigit() and subqueue.isdigit():
                result.append((int(queue), int(subqueue)))
        return tuple(sorted(result))

    @staticmethod
    def _has_verified_route(
        target: dict,
        queue_name: str | None = None,
    ) -> bool:
        if target.get("live_status") != "valid":
            return False
        operator_id = target.get("operator_id")
        if not isinstance(operator_id, str) or not operator_id.strip():
            return False
        configured_queues = set(target.get("queues", ()))
        verified_queues = set(target.get("live_verified_queues", ()))
        if queue_name is None:
            return bool(configured_queues & verified_queues)
        return queue_name in configured_queues and queue_name in verified_queues

    def _health_for(
        self, source_id: str, region: str, queue: int, subqueue: int
    ) -> ParserHealth:
        key = (source_id, region, queue, subqueue)
        health = self.health_by_profile.setdefault(key, ParserHealth())
        health.enabled = bool(self.config.parsers.get(source_id, {}).get("enabled", True))
        self.health[source_id] = health
        return health

    def was_source_considered(
        self, region: str, queue: int, subqueue: int, source_id: str
    ) -> bool:
        considered = self._considered_sources.get((region, queue, subqueue), frozenset())
        return source_id in considered

    def _fetch(self, source_id: str, target: SourceTarget, observed_at: datetime) -> SourceScheduleObservation:
        health = self._health_for(
            source_id, target.region_slug, target.queue, target.subqueue
        )
        started = time.monotonic()
        try:
            for attempt in range(self.config.max_retries + 1):
                poll_id = uuid4()
                try:
                    response = self._get_session().get(
                        target.source_url,
                        timeout=self.config.timeout_seconds,
                        allow_redirects=True,
                    )
                except requests.RequestException as exc:
                    if attempt < self.config.max_retries:
                        time.sleep(0.5 * (2 ** attempt))
                        continue
                    health.record_error(type(exc).__name__.lower())
                    return self._failed(
                        source_id,
                        target,
                        observed_at,
                        type(exc).__name__.lower(),
                        FetchStatus.UNAVAILABLE,
                    )
                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After")
                    retry_after_at = self._parse_retry_after(retry_after, observed_at)
                    health.record_error("http_429_rate_limited", retry_after_at)
                    return self._failed(source_id, target, observed_at, "http_429",
                                        FetchStatus.UNAVAILABLE)
                if 500 <= response.status_code < 600:
                    if attempt < self.config.max_retries:
                        time.sleep(0.5 * (2 ** attempt))
                        continue
                if response.status_code != 200:
                    health.record_error(f"http_{response.status_code}")
                    return self._failed(source_id, target, observed_at, "http_error",
                                        FetchStatus.UNAVAILABLE)
                response_url = getattr(response, "url", None)
                if isinstance(response_url, str) and not self._response_matches_target(
                    response_url, target
                ):
                    health.record_invalid_data("redirect_target_mismatch")
                    return self._failed(source_id, target, observed_at, "redirect_target_mismatch",
                                        FetchStatus.INCOMPLETE)

                content_type = response.headers.get("Content-Type", "").lower()
                if "text/html" not in content_type and "application/json" not in content_type:
                    health.record_invalid_data("unexpected_content_type")
                    return self._failed(source_id, target, observed_at, "unexpected_content_type",
                                        FetchStatus.ERROR)
                try:
                    observation = self.adapters[source_id].parse(
                        self._response_text(response), target, observed_at
                    )
                except Exception as exc:
                    logger.exception("Parser raised exception source=%s", source_id)
                    health.record_invalid_data("parser_error")
                    return self._failed(source_id, target, observed_at, "parser_error",
                                        FetchStatus.ERROR)

                elapsed_ms = (time.monotonic() - started) * 1000
                expected_operator = (
                    SOURCE_REGION_TARGETS.get(target.region_slug, {})
                    .get(source_id, {})
                    .get("operator_id")
                )
                if (
                    observation.source_id != source_id
                    or observation.region_slug != target.region_slug
                    or observation.queue != target.queue
                    or observation.subqueue != target.subqueue
                    or expected_operator is None
                    or observation.operator_id is None
                    or observation.operator_id != expected_operator
                ):
                    health.record_invalid_data("source_context_mismatch")
                    return self._failed(source_id, target, observed_at, "source_context_mismatch",
                                        FetchStatus.INCOMPLETE)
                if (
                    observation.fetch_status is FetchStatus.SUCCESS
                    and observation.is_valid
                    and observation.schedule_date is None
                ):
                    health.record_invalid_data("schedule_date_missing")
                    return self._failed(source_id, target, observed_at, "schedule_date_missing",
                                        FetchStatus.INCOMPLETE)
                if (
                    observation.schedule_date is not None
                    and observation.schedule_date != observed_at.astimezone(KYIV_TZ).date()
                ):
                    health.record_stale_data("stale_schedule_date")
                    return self._failed(source_id, target, observed_at, "stale_schedule_date",
                                        FetchStatus.INCOMPLETE)
                if observation.fetch_status is FetchStatus.SUCCESS and observation.is_valid:
                    if observation.source_updated_at is not None:
                        update_age = observed_at.astimezone(timezone.utc) - observation.source_updated_at
                        if update_age < -timedelta(minutes=5) or update_age > MAX_SOURCE_UPDATE_AGE:
                            health.record_stale_data("stale_source_update")
                            return self._failed(source_id, target, observed_at, "stale_source_update",
                                                FetchStatus.INCOMPLETE)
                    if not covers_full_day(observation.intervals):
                        health.record_invalid_data("incomplete_schedule")
                        return self._failed(source_id, target, observed_at, "schedule_does_not_cover_full_day",
                                            FetchStatus.INCOMPLETE)
                    health.record_success(
                        elapsed_ms,
                        observed_at,
                        self.config.failback_success_threshold,
                    )
                    return replace(
                        observation,
                        poll_id=poll_id,
                        is_cached=False,
                        poll_completed_at=datetime.now(timezone.utc),
                    )
                health.record_invalid_data(observation.error_code or "invalid_data")
                return observation
        except requests.RequestException as exc:
            health.record_error(type(exc).__name__.lower())
            return self._failed(source_id, target, observed_at, type(exc).__name__.lower(),
                                FetchStatus.UNAVAILABLE)
        except Exception as exc:
            logger.exception("Unexpected request failure source=%s", source_id)
            health.record_error("unexpected_error")
            return self._failed(source_id, target, observed_at, "unexpected_error",
                                FetchStatus.ERROR)

        health.record_error("request_retries_exhausted")
        return self._failed(source_id, target, observed_at, "request_retries_exhausted",
                            FetchStatus.UNAVAILABLE)

    @staticmethod
    def _response_text(response: requests.Response) -> str:
        content = getattr(response, "content", None)
        if not isinstance(content, bytes):
            return response.text

        content_type = response.headers.get("Content-Type", "")
        declared = re.search(r"\bcharset\s*=\s*['\"]?([^;'\"]+)", content_type, re.I)
        encoding = declared.group(1).strip() if declared else getattr(response, "apparent_encoding", None)
        if not isinstance(encoding, str) or not encoding:
            encoding = "utf-8"
        try:
            return content.decode(encoding, errors="replace")
        except LookupError:
            apparent = getattr(response, "apparent_encoding", None)
            if isinstance(apparent, str) and apparent:
                try:
                    return content.decode(apparent, errors="replace")
                except LookupError:
                    pass
            return content.decode("utf-8", errors="replace")

    @staticmethod
    def _parse_retry_after(value: str | None, now: datetime) -> datetime | None:
        if not value:
            return None
        try:
            if value.strip().isdigit():
                deadline = now.astimezone(timezone.utc) + timedelta(seconds=int(value.strip()))
            else:
                deadline = parsedate_to_datetime(value)
                if deadline.tzinfo is None or deadline.utcoffset() is None:
                    return None
                deadline = deadline.astimezone(timezone.utc)
            return deadline
        except (TypeError, ValueError, OverflowError):
            return None

    @staticmethod
    def _response_matches_target(response_url: str, target: SourceTarget) -> bool:
        final_url = urlsplit(response_url)
        expected_url = urlsplit(target.source_url)
        final_host = (final_url.hostname or "").removeprefix("www.")
        expected_host = (expected_url.hostname or "").removeprefix("www.")
        return (
            final_url.scheme == "https"
            and final_host == expected_host
            and final_url.path.rstrip("/") == expected_url.path.rstrip("/")
        )

    @staticmethod
    def _failed(source_id: str, target: SourceTarget, observed_at: datetime,
                error_code: str, status: FetchStatus) -> SourceScheduleObservation:
        return SourceScheduleObservation(
            source_id=source_id,
            region_slug=target.region_slug,
            operator_id=None,
            queue=target.queue,
            subqueue=target.subqueue,
            schedule_date=None,
            observed_at=observed_at,
            source_updated_at=None,
            fetch_status=status,
            source_url=target.source_url,
            error_code=error_code,
        )

    def fetch_schedule(
        self,
        region_slug: str,
        queue: int,
        subqueue: int,
        *,
        now: datetime | None = None,
    ) -> tuple[SourceScheduleObservation | None, ConsensusResult, bool]:
        profile = (region_slug, queue, subqueue)
        with self._lock:
            profile_lock = self._profile_locks.setdefault(profile, Lock())
        with profile_lock:
            return self._fetch_schedule(region_slug, queue, subqueue, now=now)

    def _fetch_schedule(
        self,
        region_slug: str,
        queue: int,
        subqueue: int,
        *,
        now: datetime | None = None,
    ) -> tuple[SourceScheduleObservation | None, ConsensusResult, bool]:
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        self._considered_sources[(region_slug, queue, subqueue)] = frozenset()
        self.reload_config()
        if not self.config.enabled:
            return None, ConsensusResult(reason="parsers_globally_disabled"), False

        cached = self.cache.get(region_slug, queue, subqueue)
        if cached is not None:
            try:
                cached_target = self._target(
                    region_slug, queue, subqueue, cached.source_id
                )
            except ValueError:
                cached = None
            else:
                cached_mapping = SOURCE_REGION_TARGETS.get(region_slug, {}).get(
                    cached.source_id, {}
                )
                if (
                    not self._has_verified_route(
                        cached_mapping, f"{queue}.{subqueue}"
                    )
                    or not self._is_usable_observation(
                        cached, cached_target, now, cached.source_id
                    )
                ):
                    cached = None
        if cached is not None:
            observation_age = now.astimezone(timezone.utc) - cached.observed_at
            cache_update_age = (
                now.astimezone(timezone.utc) - cached.source_updated_at
                if cached.source_updated_at is not None
                else None
            )
            if (
                cached.schedule_date != now.astimezone(KYIV_TZ).date()
                or observation_age < -timedelta(minutes=5)
                or observation_age > MAX_OBSERVATION_AGE
                or (
                    cache_update_age is not None
                    and (
                        cache_update_age < -timedelta(minutes=5)
                        or cache_update_age > MAX_SOURCE_UPDATE_AGE
                    )
                )
            ):
                cached = None
        enabled = [
            source_id for source_id, item in self.config.parsers.items()
            if item["enabled"]
        ]
        enabled.sort(key=lambda source_id: (
            self.config.parsers[source_id]["priority"],
            source_id,
        ))
        if cached is not None and cached.source_id not in enabled:
            cached = None

        # Disabled default is replaced by the highest-priority available source.
        if not enabled:
            return None, ConsensusResult(reason="all_parsers_disabled"), False

        default_source = self.config.default_source if self.config.default_source in enabled else (
            enabled[0] if enabled else None
        )
        if not self.config.fallback_enabled:
            enabled = [source for source in enabled if source == default_source]
        if not self.config.consensus_enabled and default_source in enabled:
            enabled = [default_source] + (
                [source for source in enabled if source != default_source]
                if self.config.fallback_enabled
                else []
            )
        targets = []
        observations: list[SourceScheduleObservation] = []
        considered_sources: set[str] = set()
        profile_key = (region_slug, queue, subqueue)
        for source_id in enabled:
            try:
                target = self._target(region_slug, queue, subqueue, source_id)
            except ValueError:
                self._health_for(source_id, region_slug, queue, subqueue).record_unsupported(
                    "region_or_operator_unsupported"
                )
                continue

            route = SOURCE_REGION_TARGETS.get(region_slug, {}).get(source_id, {})
            if not self._has_verified_route(route, f"{queue}.{subqueue}"):
                self._health_for(source_id, region_slug, queue, subqueue).record_unsupported(
                    "route_not_live_verified"
                )
                continue

            considered_sources.add(source_id)
            health = self._health_for(source_id, region_slug, queue, subqueue)
            observation_key = (source_id, region_slug, queue, subqueue)
            latest = self._last_observations.get(observation_key)
            if health.next_check_at is not None and now < health.next_check_at:
                if self._is_usable_observation(latest, target, now, source_id):
                    observations.append(replace(latest, is_cached=True))
                continue
            targets.append((source_id, target))

        self._considered_sources[profile_key] = frozenset(considered_sources)

        for source_id, target in targets:
            with self._executor_lock:
                if self._closed or self._executor is None:
                    raise RuntimeError("ParserManager is closed")
                future = self._executor.submit(
                    self._fetch, source_id, target, now
                )
            try:
                observation = future.result()
                health = self._health_for(
                    source_id, region_slug, queue, subqueue
                )
                profile_observation_key = (
                    source_id, region_slug, queue, subqueue
                )
                if self._is_usable_observation(
                    observation, target, now, source_id
                ):
                    self._last_observations[profile_observation_key] = observation
                    interval = self.config.parsers[source_id]["check_interval_seconds"]
                    if health.status() == "recovering":
                        interval = max(interval, self.config.recovery_cooldown_seconds)
                    health.next_check_at = now + timedelta(seconds=interval)
                else:
                    self._schedule_retry(source_id, health, now)
                    previous = self._last_observations.get(profile_observation_key)
                    if self._is_usable_observation(previous, target, now, source_id):
                        observations.append(replace(previous, is_cached=True))
                observations.append(observation)
            except Exception:
                logger.exception("Unexpected parser manager failure source=%s", source_id)
                health = self._health_for(source_id, region_slug, queue, subqueue)
                health.record_error("unexpected_error")
                self._schedule_retry(source_id, health, now)

        selectable_observations = [
            item for item in observations
            if self._health_for(
                item.source_id, region_slug, queue, subqueue
            ).status() != "recovering"
        ]

        priorities = {
            source_id: item["priority"]
            for source_id, item in self.config.parsers.items()
        }
        independence_groups = (
            self._source_independence_groups
            if self._source_independence_groups is not None
            else source_independence_groups_for_region(region_slug)
        )
        consensus = build_consensus(
            tuple(selectable_observations),
            now=now,
            min_sources=self.config.consensus_min_sources if self.config.consensus_enabled else 2**31,
            priorities=priorities,
            source_independence_groups=independence_groups,
        )

        if consensus.selected is not None:
            if consensus.has_conflict:
                # Multiple quorum groups disagree; select by configured priority but never label it confirmed.
                consensus = replace(
                    consensus,
                    is_unverified_consensus=True,
                    reason="conflicting_consensus_groups",
                )
            if not consensus.has_conflict:
                self.cache.put(consensus.selected)
            self._record_active_source(profile_key, consensus.selected.source_id, consensus.reason)
            contributors = consensus.contributors or (consensus.selected,)
            is_cached = any(item.is_cached is not False for item in contributors)
            return consensus.selected, consensus, is_cached

        valid = []
        for item in selectable_observations:
            try:
                target = self._target(
                    region_slug, queue, subqueue, item.source_id
                )
                if self._is_usable_observation(
                    item, target, now, item.source_id
                ):
                    valid.append(item)
            except ValueError:
                continue
        if valid:
            # Keep conflicting data explicitly unconfirmed, preferring the configured order.
            selected = min(valid, key=lambda item: (
                priorities.get(item.source_id, 100),
                item.source_id,
            ))
            has_conflict = consensus.has_conflict
            selected_context = (
                selected.region_slug,
                selected.operator_id,
                selected.queue,
                selected.subqueue,
                selected.schedule_date,
            )
            contributors = tuple(
                item
                for item in consensus.contributors
                if (
                    item.region_slug,
                    item.operator_id,
                    item.queue,
                    item.subqueue,
                    item.schedule_date,
                )
                == selected_context
            ) or (selected,)
            fallback_result = ConsensusResult(
                selected=selected,
                has_conflict=has_conflict,
                is_unverified_consensus=True,
                reason="conflicting_sources_using_highest_priority"
                if has_conflict else "using_highest_priority_valid_source",
                contributors=contributors,
            )
            if not has_conflict:
                self.cache.put(selected)
            self._record_active_source(profile_key, selected.source_id, fallback_result.reason)
            return selected, fallback_result, any(
                item.is_cached is not False for item in contributors
            )

        if cached is not None and not consensus.has_conflict:
            cached_observation = replace(cached, is_cached=True)
            return cached_observation, ConsensusResult(
                selected=cached_observation,
                is_unverified_consensus=True,
                reason="cached",
                contributors=(cached_observation,),
            ), True
        return None, consensus, False

    def _schedule_retry(self, source_id: str, health: ParserHealth, now: datetime) -> None:
        base = self.config.failure_backoff_base_seconds
        exponent = max(0, health.consecutive_errors - 1)
        delay = max(
            self.config.parsers[source_id]["check_interval_seconds"],
            min(
                self.config.failure_backoff_max_seconds,
                base * (2 ** min(exponent, 16)),
            ),
        )
        next_check = now + timedelta(seconds=delay)
        if health.retry_after_at is not None:
            next_check = max(next_check, health.retry_after_at)
        health.next_check_at = next_check

    @staticmethod
    def _is_usable_observation(
        observation: SourceScheduleObservation | None,
        target: SourceTarget,
        now: datetime,
        source_id: str,
    ) -> bool:
        if (
            observation is None
            or not observation.is_valid
            or observation.source_id != source_id
            or observation.region_slug != target.region_slug
            or observation.operator_id is None
            or target.operator_id is None
            or observation.operator_id != target.operator_id
            or (observation.queue, observation.subqueue)
            != (target.queue, target.subqueue)
            or observation.schedule_date != now.astimezone(KYIV_TZ).date()
        ):
            return False
        observation_age = now.astimezone(timezone.utc) - observation.observed_at
        if (
            observation_age < -timedelta(minutes=5)
            or observation_age > MAX_OBSERVATION_AGE
        ):
            return False
        if observation.source_updated_at is not None:
            update_age = now.astimezone(timezone.utc) - observation.source_updated_at
            if update_age < -timedelta(minutes=5) or update_age > MAX_SOURCE_UPDATE_AGE:
                return False
        try:
            return covers_full_day(observation.intervals)
        except ValueError:
            return False

    def _record_active_source(
        self,
        profile: tuple[str, int, int],
        source_id: str,
        reason: str,
    ) -> None:
        previous_source = self._active_sources.get(profile)
        if previous_source is not None and previous_source != source_id:
            health = self._health_for(previous_source, *profile)
            previous_priority = self.config.parsers[previous_source]["priority"]
            selected_priority = self.config.parsers[source_id]["priority"]
            health.failover_reason = (
                "higher_priority_source_recovered"
                if selected_priority < previous_priority
                else reason or "higher_priority_source_unavailable"
            )
        selected_priority = self.config.parsers[source_id]["priority"]
        for candidate, settings in self.config.parsers.items():
            if settings["priority"] >= selected_priority:
                continue
            health = self._health_for(candidate, *profile)
            if health.last_error is not None and health.state in {"degraded", "unavailable"}:
                health.failover_reason = reason or health.last_error
        self._active_sources[profile] = source_id
