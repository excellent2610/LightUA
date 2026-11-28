from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any


logger = logging.getLogger(__name__)
SOURCE_DEFAULTS = {
    "egrafik": {"priority": 1, "check_interval_seconds": 300},
    "mapasvitla": {"priority": 2, "check_interval_seconds": 300},
    "alerts_energy": {"priority": 3, "check_interval_seconds": 900},
    "bezsvitla": {"priority": 4, "check_interval_seconds": 300},
    "alerts_org": {"priority": 5, "check_interval_seconds": 900},
}
KNOWN_SOURCES = set(SOURCE_DEFAULTS)
CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "parsers.json"


@dataclass(frozen=True, slots=True)
class ParserConfig:
    enabled: bool
    default_source: str
    consensus_enabled: bool
    consensus_min_sources: int
    fallback_enabled: bool
    timeout_seconds: int
    max_retries: int
    parallelism: int
    failback_success_threshold: int
    recovery_cooldown_seconds: int
    failure_backoff_base_seconds: int
    failure_backoff_max_seconds: int
    parsers: dict[str, dict[str, Any]]


def _safe_default() -> ParserConfig:
    return ParserConfig(
        enabled=True,
        default_source="egrafik",
        consensus_enabled=True,
        consensus_min_sources=2,
        fallback_enabled=True,
        timeout_seconds=15,
        max_retries=2,
        parallelism=4,
        failback_success_threshold=3,
        recovery_cooldown_seconds=60,
        failure_backoff_base_seconds=30,
        failure_backoff_max_seconds=900,
        parsers={
            source: {"enabled": True, **settings}
            for source, settings in SOURCE_DEFAULTS.items()
        },
    )


def load_parser_config(path: Path | str = CONFIG_PATH) -> ParserConfig:
    default = _safe_default()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
        if not isinstance(raw, dict):
            raise ValueError("configuration root must be an object")
        known_root_keys = {
            "enabled", "default_source", "consensus_enabled", "consensus_min_sources",
            "fallback_enabled", "timeout_seconds", "max_retries", "parallelism", "parsers",
            "failback_success_threshold", "recovery_cooldown_seconds",
            "failure_backoff_base_seconds", "failure_backoff_max_seconds",
        }
        unknown_root_keys = set(raw) - known_root_keys
        if unknown_root_keys:
            logger.warning("Ignoring unknown parser configuration keys: %s", sorted(unknown_root_keys))

        enabled = raw.get("enabled", default.enabled)
        default_source = raw.get("default_source", default.default_source)
        consensus_enabled = raw.get("consensus_enabled", default.consensus_enabled)
        consensus_min_sources = raw.get("consensus_min_sources", default.consensus_min_sources)
        fallback_enabled = raw.get("fallback_enabled", default.fallback_enabled)
        timeout_seconds = raw.get("timeout_seconds", default.timeout_seconds)
        max_retries = raw.get("max_retries", default.max_retries)
        parallelism = raw.get("parallelism", default.parallelism)
        failback_success_threshold = raw.get(
            "failback_success_threshold", default.failback_success_threshold
        )
        recovery_cooldown_seconds = raw.get(
            "recovery_cooldown_seconds", default.recovery_cooldown_seconds
        )
        failure_backoff_base_seconds = raw.get(
            "failure_backoff_base_seconds", default.failure_backoff_base_seconds
        )
        failure_backoff_max_seconds = raw.get(
            "failure_backoff_max_seconds", default.failure_backoff_max_seconds
        )

        if not isinstance(enabled, bool) or not isinstance(consensus_enabled, bool):
            raise ValueError("enabled flags must be boolean")
        if not isinstance(fallback_enabled, bool):
            raise ValueError("fallback_enabled must be boolean")
        if default_source not in KNOWN_SOURCES:
            raise ValueError(f"unknown default_source: {default_source}")
        if not isinstance(consensus_min_sources, int) or isinstance(consensus_min_sources, bool) or consensus_min_sources < 1:
            raise ValueError("consensus_min_sources must be a positive integer")
        if not isinstance(timeout_seconds, int) or isinstance(timeout_seconds, bool) or not 1 <= timeout_seconds <= 60:
            raise ValueError("timeout_seconds must be between 1 and 60")
        if not isinstance(max_retries, int) or isinstance(max_retries, bool) or not 0 <= max_retries <= 5:
            raise ValueError("max_retries must be between 0 and 5")
        if not isinstance(parallelism, int) or isinstance(parallelism, bool) or not 1 <= parallelism <= 8:
            raise ValueError("parallelism must be between 1 and 8")
        for key, value, minimum, maximum in (
            ("failback_success_threshold", failback_success_threshold, 1, 10),
            ("recovery_cooldown_seconds", recovery_cooldown_seconds, 1, 86400),
            ("failure_backoff_base_seconds", failure_backoff_base_seconds, 1, 3600),
            ("failure_backoff_max_seconds", failure_backoff_max_seconds, 1, 86400),
        ):
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or not minimum <= value <= maximum
            ):
                raise ValueError(f"{key} must be between {minimum} and {maximum}")
        if failure_backoff_max_seconds < failure_backoff_base_seconds:
            raise ValueError("failure_backoff_max_seconds must not be less than its base")

        parsers = raw.get("parsers", {})
        if not isinstance(parsers, dict):
            raise ValueError("parsers must be an object")
        unknown = set(parsers) - KNOWN_SOURCES
        if unknown:
            logger.warning("Ignoring unknown parser configuration entries: %s", sorted(unknown))

        clean: dict[str, dict[str, Any]] = {}
        priorities: list[int] = []
        for source in SOURCE_DEFAULTS:
            item = parsers.get(source)
            if item is None:
                item = {"enabled": source != "alerts_org" or "parsers" not in raw}
            if not isinstance(item, dict):
                raise ValueError(f"configuration for {source} must be an object")
            unknown_source_keys = set(item) - {
                "enabled", "priority", "check_interval_seconds"
            }
            if unknown_source_keys:
                logger.warning(
                    "Ignoring unknown keys for parser %s: %s",
                    source,
                    sorted(unknown_source_keys),
                )
            source_enabled = item.get("enabled", True)
            source_defaults = SOURCE_DEFAULTS[source]
            priority = item.get("priority", source_defaults["priority"])
            check_interval_seconds = item.get(
                "check_interval_seconds",
                source_defaults["check_interval_seconds"],
            )
            if not isinstance(source_enabled, bool):
                raise ValueError(f"{source}.enabled must be boolean")
            if not isinstance(priority, int) or isinstance(priority, bool) or priority < 1:
                raise ValueError(f"{source}.priority must be a positive integer")
            if (
                not isinstance(check_interval_seconds, int)
                or isinstance(check_interval_seconds, bool)
                or not 5 <= check_interval_seconds <= 86400
            ):
                raise ValueError(f"{source}.check_interval_seconds must be between 5 and 86400")
            clean[source] = {
                "enabled": source_enabled,
                "priority": priority,
                "check_interval_seconds": check_interval_seconds,
            }
            priorities.append(priority)
        if len(set(priorities)) != len(priorities):
            logger.warning("Parser priorities contain duplicates; source order will be stable")

        if default_source not in clean or not clean[default_source]["enabled"]:
            logger.warning("Default parser %s is disabled or absent", default_source)

        return ParserConfig(
            enabled=enabled,
            default_source=default_source,
            consensus_enabled=consensus_enabled,
            consensus_min_sources=consensus_min_sources,
            fallback_enabled=fallback_enabled,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            parallelism=parallelism,
            failback_success_threshold=failback_success_threshold,
            recovery_cooldown_seconds=recovery_cooldown_seconds,
            failure_backoff_base_seconds=failure_backoff_base_seconds,
            failure_backoff_max_seconds=failure_backoff_max_seconds,
            parsers=clean,
        )
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        logger.error("Invalid parser configuration (%s); using safe defaults", exc)
        return default
