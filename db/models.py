from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional
from uuid import UUID


USERS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS users (
    telegram_id INTEGER PRIMARY KEY,
    region_slug TEXT NOT NULL,
    region_name TEXT NOT NULL,
    queue INTEGER NOT NULL,
    subqueue INTEGER NOT NULL,
    notifications_enabled INTEGER NOT NULL DEFAULT 0,
    quiet_start TEXT NULL,
    quiet_end TEXT NULL
);
"""


LAST_STATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS last_state (
    telegram_id INTEGER PRIMARY KEY,
    last_light_state TEXT NOT NULL CHECK (last_light_state IN ('on', 'off')),
    last_checked_at TEXT NOT NULL,
    FOREIGN KEY (telegram_id) REFERENCES users (telegram_id) ON DELETE CASCADE
);
"""

AD_CAMPAIGNS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS ad_campaigns (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    button_text TEXT NOT NULL,
    destination_url TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

AD_IMPRESSIONS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS ad_impressions (
    id BIGSERIAL PRIMARY KEY,
    reservation_id UUID NOT NULL UNIQUE,
    campaign_id TEXT NOT NULL REFERENCES ad_campaigns(id) ON UPDATE CASCADE,
    telegram_id BIGINT NOT NULL,
    shown_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

AD_CLICKS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS ad_clicks (
    id BIGSERIAL PRIMARY KEY,
    campaign_id TEXT NOT NULL REFERENCES ad_campaigns(id) ON UPDATE CASCADE,
    telegram_id BIGINT NOT NULL,
    clicked_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

AD_USER_STATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS ad_user_state (
    telegram_id BIGINT PRIMARY KEY,
    call_count BIGINT NOT NULL DEFAULT 0,
    last_ad_id TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

AD_ROTATION_STATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS ad_rotation_state (
    singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    last_ad_id TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

AD_IMPRESSION_RESERVATIONS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS ad_impression_reservations (
    reservation_id UUID PRIMARY KEY,
    campaign_id TEXT NOT NULL REFERENCES ad_campaigns(id) ON UPDATE CASCADE,
    telegram_id BIGINT NOT NULL,
    reserved_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL DEFAULT 'reserved',
    delivered_at TIMESTAMPTZ,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMPTZ,
    lease_until TIMESTAMPTZ,
    last_error TEXT
);
"""

AD_CLICK_SIGNING_KEY_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS ad_click_signing_key (
    singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    secret TEXT NOT NULL
);
"""

AD_STATISTICS_INDEXES_SQL = (
    "CREATE INDEX IF NOT EXISTS ad_impressions_campaign_time_idx "
    "ON ad_impressions (campaign_id, shown_at)",
    "CREATE INDEX IF NOT EXISTS ad_impressions_user_time_idx "
    "ON ad_impressions (telegram_id, shown_at)",
    "CREATE INDEX IF NOT EXISTS ad_clicks_campaign_time_idx "
    "ON ad_clicks (campaign_id, clicked_at)",
    "CREATE INDEX IF NOT EXISTS ad_clicks_user_time_idx "
    "ON ad_clicks (telegram_id, clicked_at)",
    "CREATE INDEX IF NOT EXISTS ad_reservations_user_expiry_idx "
    "ON ad_impression_reservations (telegram_id, expires_at)",
)

AUTOPOST_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS autopost_configs (
        id BIGSERIAL PRIMARY KEY,
        chat_id BIGINT NOT NULL UNIQUE,
        channel_username TEXT NOT NULL,
        region_slug TEXT NOT NULL,
        post_time TIME NOT NULL,
        timezone TEXT NOT NULL DEFAULT 'Europe/Kyiv'
            CHECK (timezone = 'Europe/Kyiv'),
        enabled BOOLEAN NOT NULL DEFAULT TRUE,
        last_published_fingerprint TEXT,
        last_published_schedule_date DATE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        CHECK ((last_published_fingerprint IS NULL) =
               (last_published_schedule_date IS NULL))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS autopost_publications (
        id BIGSERIAL PRIMARY KEY,
        config_id BIGINT NOT NULL
            REFERENCES autopost_configs(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
        schedule_date DATE NOT NULL,
        schedule_fingerprint TEXT NOT NULL,
        trigger_type TEXT NOT NULL CHECK (trigger_type IN ('daily', 'change')),
        status TEXT NOT NULL DEFAULT 'queued'
            CHECK (status IN ('queued', 'processing', 'sent', 'retry_wait', 'unknown', 'failed')),
        payload_json JSONB NOT NULL,
        part_count INTEGER NOT NULL CHECK (part_count BETWEEN 1 AND 100),
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (config_id, schedule_date, schedule_fingerprint),
        UNIQUE (id, config_id, schedule_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS autopost_daily_runs (
        id BIGSERIAL PRIMARY KEY,
        config_id BIGINT NOT NULL
            REFERENCES autopost_configs(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
        schedule_date DATE NOT NULL,
        publication_id BIGINT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued'
            CHECK (status IN ('queued', 'processing', 'completed', 'retry_wait', 'unknown', 'failed')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (config_id, schedule_date),
        UNIQUE (publication_id),
        FOREIGN KEY (publication_id, config_id, schedule_date)
            REFERENCES autopost_publications(id, config_id, schedule_date)
            ON DELETE RESTRICT ON UPDATE RESTRICT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS autopost_publication_messages (
        id BIGSERIAL PRIMARY KEY,
        publication_id BIGINT NOT NULL
            REFERENCES autopost_publications(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
        part_index INTEGER NOT NULL CHECK (part_index BETWEEN 0 AND 99),
        text TEXT NOT NULL,
        entities_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        status TEXT NOT NULL DEFAULT 'queued'
            CHECK (status IN ('queued', 'processing', 'sent', 'retry_wait', 'unknown', 'failed')),
        telegram_message_id BIGINT,
        error TEXT,
        attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
        available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        lease_owner TEXT,
        lease_until TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (publication_id, part_index),
        CHECK (
            (status = 'processing' AND lease_owner IS NOT NULL AND lease_until IS NOT NULL)
            OR (status <> 'processing' AND lease_owner IS NULL AND lease_until IS NULL)
        ),
        CHECK ((status = 'sent') = (telegram_message_id IS NOT NULL))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS autopost_change_candidates (
        config_id BIGINT PRIMARY KEY
            REFERENCES autopost_configs(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
        schedule_date DATE NOT NULL,
        schedule_fingerprint TEXT NOT NULL,
        consecutive_observations INTEGER NOT NULL
            CHECK (consecutive_observations BETWEEN 1 AND 2),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS autopost_change_observations (
        config_id BIGINT NOT NULL
            REFERENCES autopost_configs(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
        observation_id TEXT NOT NULL
            CHECK (observation_id ~ '^[0-9a-f]{64}$'),
        schedule_date DATE NOT NULL,
        schedule_fingerprint TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (config_id, observation_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS autopost_configs_enabled_idx "
    "ON autopost_configs (enabled, id)",
    "CREATE INDEX IF NOT EXISTS autopost_publications_status_idx "
    "ON autopost_publications (status, created_at)",
    "CREATE INDEX IF NOT EXISTS autopost_daily_runs_status_idx "
    "ON autopost_daily_runs (status, schedule_date)",
    "CREATE INDEX IF NOT EXISTS autopost_publication_messages_ready_idx "
    "ON autopost_publication_messages (publication_id, status, part_index, available_at)",
    "CREATE INDEX IF NOT EXISTS autopost_publication_messages_lease_idx "
    "ON autopost_publication_messages (status, lease_until, publication_id)",
)

# Intentionally empty until a region has an independently verified full-profile
# coverage definition. Values are the expected (queue, subqueue) pairs.
AUTOPOST_REGION_PROFILES: dict[str, frozenset[tuple[int, int]]] = {}


@dataclass(slots=True)
class User:
    telegram_id: int
    region_slug: str
    region_name: str
    queue: int
    subqueue: int
    notifications_enabled: bool
    quiet_start: Optional[str]
    quiet_end: Optional[str]


@dataclass(slots=True)
class LastState:
    telegram_id: int
    last_light_state: str
    last_checked_at: datetime | str


@dataclass(slots=True)
class NoOutageNotificationEvent:
    event_key: str
    telegram_id: int
    region_slug: str
    queue: int
    subqueue: int
    schedule_date: date
    schedule_fingerprint: str
    event_type: str
    status: str
    attempt_count: int
    last_attempt_at: datetime


@dataclass(slots=True)
class ScheduleChangeDelivery:
    event_id: int
    recipient_id: int
    previous_json: str
    current_json: str
    queue: int
    subqueue: int
    attempt_count: int
    lease_owner: str


@dataclass(slots=True)
class NotifyTestDelivery:
    event_key: str
    telegram_id: int
    region_name: str
    queue: int
    subqueue: int
    attempt_count: int
    lease_owner: str


@dataclass(frozen=True, slots=True)
class AdCampaign:
    id: str
    name: str
    enabled: bool
    button_text: str
    destination_url: str


@dataclass(frozen=True, slots=True)
class AdImpression:
    id: int
    reservation_id: UUID
    campaign_id: str
    telegram_id: int
    shown_at: datetime


@dataclass(frozen=True, slots=True)
class AdClick:
    id: int
    campaign_id: str
    telegram_id: int
    clicked_at: datetime


@dataclass(frozen=True, slots=True)
class AdStatistics:
    campaign_id: str | None
    name: str | None
    enabled: bool | None
    impressions: int
    unique_users: int
    clicks: int
    unique_clicks: int
    first_impression: datetime | None
    last_impression: datetime | None

    @property
    def ctr(self) -> float:
        if self.impressions == 0:
            return 0.0
        return self.clicks / self.impressions * 100


@dataclass(frozen=True, slots=True)
class AutopostConfig:
    id: int
    chat_id: int
    channel_username: str
    region_slug: str
    post_time: str
    enabled: bool
    last_published_fingerprint: str | None
    last_published_schedule_date: date | None


@dataclass(frozen=True, slots=True)
class AutopostPreviewState:
    config_id: int
    region_slug: str
    post_time: str
    enabled: bool
    last_published_fingerprint: str | None
    last_published_schedule_date: date | None
    daily_run_exists: bool
    daily_run_status: str | None
    fingerprint_publication_exists: bool
    fingerprint_publication_statuses: tuple[str, ...]
    observation_exists: bool
    candidate_fingerprint: str | None
    candidate_observations: int


@dataclass(frozen=True, slots=True)
class AutopostPublication:
    id: int
    config_id: int
    schedule_date: date
    schedule_fingerprint: str
    status: str
    part_count: int


@dataclass(frozen=True, slots=True)
class AutopostPublicationMessage:
    id: int
    publication_id: int
    part_index: int
    text: str
    entities_json: str
    status: str
    attempt_count: int
    lease_owner: str
