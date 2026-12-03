from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import timedelta

from dotenv import load_dotenv


@dataclass(frozen=True, slots=True)
class AutopostConfig:
    read_database_url: str
    autopost_database_url: str
    snapshot_max_age: timedelta
    live_enabled_default: bool = False
    scheduler_interval_seconds: int = 300


def load_autopost_config() -> AutopostConfig:
    load_dotenv()
    read_url = os.getenv("AUTOPOST_READ_DATABASE_URL", "").strip()
    autopost_url = os.getenv("AUTOPOST_DATABASE_URL", "").strip()
    if not autopost_url:
        raise RuntimeError("AUTOPOST_DATABASE_URL is required")

    try:
        max_age_hours = int(os.getenv("AUTOPOST_SNAPSHOT_MAX_AGE_HOURS", "24"))
        interval = int(os.getenv("AUTOPOST_SCHEDULER_INTERVAL_SECONDS", "300"))
    except ValueError as exc:
        raise RuntimeError("Invalid Autopost numeric configuration") from exc
    if max_age_hours < 1:
        raise RuntimeError("AUTOPOST_SNAPSHOT_MAX_AGE_HOURS must be >= 1")
    if interval < 30:
        raise RuntimeError("AUTOPOST_SCHEDULER_INTERVAL_SECONDS must be >= 30")
    if not read_url:
        raise RuntimeError("AUTOPOST_READ_DATABASE_URL is required")

    return AutopostConfig(
        read_database_url=read_url,
        autopost_database_url=autopost_url,
        snapshot_max_age=timedelta(hours=max_age_hours),
        live_enabled_default=False,
        scheduler_interval_seconds=interval,
    )
