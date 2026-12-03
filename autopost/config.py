from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv


@dataclass(frozen=True, slots=True)
class AutopostConfig:
    database_url: str
    live_enabled_default: bool = False
    scheduler_interval_seconds: int = 300


def load_autopost_config() -> AutopostConfig:
    load_dotenv()
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        raise RuntimeError("DATABASE_URL is required")

    try:
        interval = int(os.getenv("AUTOPOST_SCHEDULER_INTERVAL_SECONDS", "300"))
    except ValueError as exc:
        raise RuntimeError("Invalid Autopost numeric configuration") from exc
    if interval < 30:
        raise RuntimeError("AUTOPOST_SCHEDULER_INTERVAL_SECONDS must be >= 30")

    return AutopostConfig(
        database_url=database_url,
        live_enabled_default=False,
        scheduler_interval_seconds=interval,
    )
