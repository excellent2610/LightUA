from __future__ import annotations

import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg

from autopost.regions import normalize_region_slugs

logger = logging.getLogger(__name__)

DELIVERY_SMOKE_CONTENT_KEY = "delivery-smoke:v1"
DELIVERY_SMOKE_LEGACY_CONTENT_HASH = "98a38a32694de95c0f3648207e9a104cdaf8aebc1717c0148b4acb063057fd42"


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS autopost_schema_version (
    version INTEGER PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
INSERT INTO autopost_schema_version (version) VALUES (1)
ON CONFLICT (version) DO NOTHING;

CREATE TABLE IF NOT EXISTS autopost_settings (
    key TEXT PRIMARY KEY,
    value_json JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS autopost_channel (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    channel_id BIGINT,
    title TEXT,
    username TEXT,
    verified_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS autopost_scheduler (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    paused BOOLEAN NOT NULL DEFAULT FALSE,
    cron_hint TEXT NOT NULL DEFAULT 'every 5 minutes',
    live_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
INSERT INTO autopost_scheduler (id) VALUES (1) ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS autopost_publication_attempts (
    id BIGSERIAL PRIMARY KEY,
    mode TEXT NOT NULL CHECK (mode IN ('TEST','LIVE')),
    status TEXT NOT NULL CHECK (status IN ('PREPARED','SENDING','SENT','FAILED','UNCERTAIN')),
    channel_id BIGINT,
    content_key TEXT,
    schedule_date DATE,
    content_hash TEXT,
    message_id BIGINT,
    error_code TEXT,
    error_detail TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE autopost_publication_attempts
    DROP CONSTRAINT IF EXISTS autopost_publication_attempts_status_check;
ALTER TABLE autopost_publication_attempts
    ADD CONSTRAINT autopost_publication_attempts_status_check
    CHECK (status IN ('PREPARED','SENDING','SENT','FAILED','UNCERTAIN','VALIDATED'));
CREATE INDEX IF NOT EXISTS autopost_attempt_status_idx
    ON autopost_publication_attempts(status, created_at DESC);

CREATE TABLE IF NOT EXISTS autopost_live_history (
    id BIGSERIAL PRIMARY KEY,
    attempt_id BIGINT UNIQUE REFERENCES autopost_publication_attempts(id) ON DELETE CASCADE,
    channel_id BIGINT NOT NULL,
    message_id BIGINT,
    content_key TEXT NOT NULL,
    schedule_date DATE,
    content_hash TEXT NOT NULL,
    published_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS autopost_test_history (
    id BIGSERIAL PRIMARY KEY,
    attempt_id BIGINT UNIQUE REFERENCES autopost_publication_attempts(id) ON DELETE CASCADE,
    channel_id BIGINT NOT NULL,
    message_id BIGINT,
    content_key TEXT,
    result TEXT NOT NULL,
    error_code TEXT,
    status TEXT NOT NULL DEFAULT 'PREPARED',
    detail TEXT,
    tested_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE autopost_test_history
    ALTER COLUMN channel_id DROP NOT NULL;
ALTER TABLE autopost_test_history
    ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'PREPARED';
ALTER TABLE autopost_test_history
    ADD COLUMN IF NOT EXISTS detail TEXT;

CREATE TABLE IF NOT EXISTS autopost_test_deduplication (
    channel_id BIGINT NOT NULL,
    content_key TEXT NOT NULL,
    attempt_id BIGINT REFERENCES autopost_publication_attempts(id) ON DELETE SET NULL,
    status TEXT NOT NULL
        CHECK (status IN ('SENDING','SENT','UNCERTAIN','FAILED')),
    reserved_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (channel_id, content_key)
);
CREATE INDEX IF NOT EXISTS autopost_test_dedup_status_idx
    ON autopost_test_deduplication(status, reserved_at DESC);
INSERT INTO autopost_test_deduplication
    (channel_id,content_key,attempt_id,status)
SELECT DISTINCT ON (channel_id,content_key)
    channel_id,content_key,id,status
FROM autopost_publication_attempts
WHERE mode='TEST'
  AND status IN ('SENDING','SENT','UNCERTAIN')
  AND channel_id IS NOT NULL
  AND content_key IS NOT NULL
ORDER BY channel_id,content_key,
         CASE status WHEN 'UNCERTAIN' THEN 3 WHEN 'SENT' THEN 2 ELSE 1 END DESC,
         updated_at DESC
ON CONFLICT (channel_id,content_key) DO UPDATE SET
    attempt_id=EXCLUDED.attempt_id,
    status=EXCLUDED.status,
    reserved_at=LEAST(autopost_test_deduplication.reserved_at,EXCLUDED.reserved_at),
    updated_at=NOW();
INSERT INTO autopost_test_deduplication
    (channel_id,content_key,attempt_id,status)
SELECT DISTINCT ON (channel_id,content_key)
    channel_id,content_key,attempt_id,
    CASE
        WHEN UPPER(status) IN ('SENDING','SENT','UNCERTAIN') THEN UPPER(status)
        ELSE UPPER(result)
    END
FROM autopost_test_history
WHERE channel_id IS NOT NULL
  AND content_key IS NOT NULL
  AND (
      UPPER(status) IN ('SENDING','SENT','UNCERTAIN')
      OR UPPER(result) IN ('SENDING','SENT','UNCERTAIN')
  )
ORDER BY channel_id,content_key,
         CASE
             WHEN UPPER(status)='UNCERTAIN' OR UPPER(result)='UNCERTAIN' THEN 3
             WHEN UPPER(status)='SENT' OR UPPER(result)='SENT' THEN 2
             ELSE 1
         END DESC,
         tested_at DESC
ON CONFLICT (channel_id,content_key) DO UPDATE SET
    attempt_id=COALESCE(EXCLUDED.attempt_id,autopost_test_deduplication.attempt_id),
    status=EXCLUDED.status,
    reserved_at=LEAST(autopost_test_deduplication.reserved_at,EXCLUDED.reserved_at),
    updated_at=NOW();
-- Exact SHA-256 signature of the previous fixed delivery-smoke message.
INSERT INTO autopost_test_deduplication
    (channel_id,content_key,attempt_id,status,reserved_at,updated_at)
SELECT DISTINCT ON (a.channel_id)
    a.channel_id,'delivery-smoke:v1',a.id,
    CASE
        WHEN a.status='UNCERTAIN' OR UPPER(h.status)='UNCERTAIN'
             OR UPPER(h.result)='UNCERTAIN' THEN 'UNCERTAIN'
        WHEN a.status='SENDING' OR UPPER(h.status)='SENDING'
             OR UPPER(h.result)='SENDING' THEN 'SENDING'
        WHEN a.status='SENT' OR UPPER(h.status)='SENT'
             OR UPPER(h.result)='SENT' THEN 'SENT'
    END,
    LEAST(a.created_at,COALESCE(h.tested_at,a.created_at)),
    GREATEST(a.updated_at,COALESCE(h.tested_at,a.updated_at))
FROM autopost_publication_attempts a
LEFT JOIN autopost_test_history h ON h.attempt_id=a.id
WHERE a.mode='TEST'
  AND a.channel_id IS NOT NULL
  AND a.content_key IS NULL
  AND a.schedule_date IS NULL
  AND a.content_hash='98a38a32694de95c0f3648207e9a104cdaf8aebc1717c0148b4acb063057fd42'
  AND (
      a.status IN ('SENDING','SENT','UNCERTAIN')
      OR UPPER(h.status) IN ('SENDING','SENT','UNCERTAIN')
      OR UPPER(h.result) IN ('SENDING','SENT','UNCERTAIN')
  )
ORDER BY a.channel_id,
         CASE
             WHEN a.status='UNCERTAIN' OR UPPER(h.status)='UNCERTAIN'
                  OR UPPER(h.result)='UNCERTAIN' THEN 3
             WHEN a.status='SENDING' OR UPPER(h.status)='SENDING'
                  OR UPPER(h.result)='SENDING' THEN 2
             ELSE 1
         END DESC,
         GREATEST(a.updated_at,COALESCE(h.tested_at,a.updated_at)) DESC
ON CONFLICT (channel_id,content_key) DO UPDATE SET
    attempt_id=CASE
        WHEN autopost_test_deduplication.status='FAILED' THEN EXCLUDED.attempt_id
        ELSE autopost_test_deduplication.attempt_id
    END,
    status=CASE
        WHEN autopost_test_deduplication.status='FAILED' THEN EXCLUDED.status
        ELSE autopost_test_deduplication.status
    END,
    reserved_at=LEAST(autopost_test_deduplication.reserved_at,EXCLUDED.reserved_at),
    updated_at=CASE
        WHEN autopost_test_deduplication.status='FAILED' THEN EXCLUDED.updated_at
        ELSE autopost_test_deduplication.updated_at
    END;

CREATE TABLE IF NOT EXISTS autopost_deduplication (
    content_key TEXT PRIMARY KEY,
    attempt_id BIGINT NOT NULL REFERENCES autopost_publication_attempts(id) ON DELETE RESTRICT,
    channel_id BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'RESERVED'
        CHECK (status IN ('RESERVED','SENDING','SENT','UNCERTAIN','FAILED')),
    reserved_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    published_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS autopost_dedup_status_idx
    ON autopost_deduplication(status, reserved_at DESC);
ALTER TABLE autopost_deduplication
    ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'RESERVED';
ALTER TABLE autopost_deduplication
    ADD COLUMN IF NOT EXISTS reserved_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
ALTER TABLE autopost_deduplication
    ALTER COLUMN published_at DROP NOT NULL;

CREATE TABLE IF NOT EXISTS autopost_scheduler_leases (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    owner TEXT,
    lease_until TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS autopost_error_history (
    id BIGSERIAL PRIMARY KEY,
    code TEXT NOT NULL,
    detail TEXT,
    actor_user_id BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS autopost_uncertain_decisions (
    id BIGSERIAL PRIMARY KEY,
    attempt_id BIGINT NOT NULL REFERENCES autopost_publication_attempts(id) ON DELETE RESTRICT,
    admin_user_id BIGINT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('CLOSE_WITHOUT_RESEND','MARK_SENT_AFTER_CHECK')),
    note TEXT,
    decided_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(attempt_id)
);
"""

# The line "channel_id BIGINT NOT IS NULL" is corrected below with ALTER statements
# for databases created from an intermediate migration.
SCHEMA_SQL = SCHEMA_SQL.replace("updated_at TIMESTAMPTZ NOT NOT NULL", "updated_at TIMESTAMPTZ NOT NULL")


class AutopostDatabase:
    def __init__(
        self,
        database_url: str | None = None,
        *,
        pool: asyncpg.Pool | None = None,
    ) -> None:
        self.database_url = database_url
        self._pool = pool
        self._owns_pool = pool is None
        self._schema_initialized = False

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("Autopost database pool is not initialized. Call open() first.")
        return self._pool

    async def open(self) -> None:
        if self._pool is None:
            if not self.database_url:
                raise RuntimeError(
                    "DATABASE_URL is not configured and no shared PostgreSQL pool was provided"
                )
            self._pool = await asyncpg.create_pool(self.database_url, min_size=1, max_size=5)
        if not self._schema_initialized:
            async with self._pool.acquire() as connection:
                await connection.execute(SCHEMA_SQL)
            self._schema_initialized = True

    async def close(self) -> None:
        if self._pool is not None and self._owns_pool:
            await self._pool.close()
            self._pool = None
            self._schema_initialized = False

    async def get_setting(self, key: str, default: Any = None) -> Any:
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            value = await connection.fetchval(
                "SELECT value_json FROM autopost_settings WHERE key=$1",
                key,
            )
        return json.loads(value) if isinstance(value, str) else (value if value is not None else default)

    async def set_setting(self, key: str, value: Any) -> None:
        assert self._pool is not None
        encoded = json.dumps(value, ensure_ascii=False)
        async with self._pool.acquire() as connection:
            await connection.execute(
                """
                INSERT INTO autopost_settings(key, value_json)
                VALUES ($1, $2::jsonb)
                ON CONFLICT (key) DO UPDATE SET
                    value_json=EXCLUDED.value_json,
                    updated_at=NOW()
                """,
                key,
                encoded,
            )

    async def get_regions(self) -> tuple[str, ...]:
        value = await self.get_setting("selected_regions", [])
        if not isinstance(value, list):
            raise ValueError("Stored Autopost region selection must be a list")
        return normalize_region_slugs(value)

    async def set_regions(self, region_slugs: list[str] | tuple[str, ...]) -> None:
        selected = normalize_region_slugs(region_slugs)
        await self.set_setting("selected_regions", list(selected))

    async def get_channel(self) -> dict[str, Any] | None:
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT channel_id, title, username, verified_at FROM autopost_channel WHERE id=1"
            )
        return dict(row) if row and row["channel_id"] is not None else None

    async def set_channel(self, channel_id: int, title: str | None, username: str | None) -> None:
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            await connection.execute(
                """
                INSERT INTO autopost_channel(id, channel_id, title, username, verified_at, updated_at)
                VALUES (1,$1,$2,$3,NOW(),NOW())
                ON CONFLICT (id) DO UPDATE SET
                    channel_id=EXCLUDED.channel_id,
                    title=EXCLUDED.title,
                    username=EXCLUDED.username,
                    verified_at=EXCLUDED.verified_at,
                    updated_at=NOW()
                """,
                channel_id,
                title,
                username,
            )

    async def get_scheduler(self) -> dict[str, Any]:
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT enabled, paused, cron_hint, live_enabled FROM autopost_scheduler WHERE id=1"
            )
        return dict(row) if row else {"enabled": False, "paused": False, "cron_hint": "every 5 minutes", "live_enabled": False}

    async def set_scheduler(self, **changes: Any) -> dict[str, Any]:
        allowed = {"enabled", "paused", "cron_hint", "live_enabled"}
        filtered = {key: value for key, value in changes.items() if key in allowed}
        assert filtered
        assert self._pool is not None
        keys = list(filtered)
        assignments = ", ".join(f"{key}=${i + 1}" for i, key in enumerate(keys))
        values = list(filtered.values())
        async with self._pool.acquire() as connection:
            await connection.execute(
                f"UPDATE autopost_scheduler SET {assignments}, updated_at=NOW() WHERE id=1",
                *values,
            )
        return await self.get_scheduler()

    async def create_live_confirmation(self, *, admin_user_id: int, ttl_seconds: int = 300) -> str:
        nonce = secrets.token_urlsafe(24)
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)
        await self.set_setting(
            "live_confirmation",
            {
                "nonce": nonce,
                "admin_user_id": admin_user_id,
                "expires_at": expires_at.isoformat(),
                "consumed": False,
            },
        )
        return nonce

    async def consume_live_confirmation(self, *, nonce: str, admin_user_id: int) -> bool:
        confirmation = await self.get_setting("live_confirmation")
        if not isinstance(confirmation, dict):
            return False
        if confirmation.get("consumed"):
            return False
        if confirmation.get("nonce") != nonce:
            return False
        if confirmation.get("admin_user_id") != admin_user_id:
            return False
        try:
            expires_at = datetime.fromisoformat(str(confirmation["expires_at"]))
        except (KeyError, TypeError, ValueError):
            return False
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) >= expires_at:
            return False
        confirmation["consumed"] = True
        await self.set_setting("live_confirmation", confirmation)
        await self.set_scheduler(live_enabled=True)
        return True

    async def create_attempt(
        self,
        *,
        mode: str,
        channel_id: int,
        content_key: str | None,
        content_hash: str,
        schedule_date: datetime | None,
    ) -> int:
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                attempt_id = await connection.fetchval(
                    """
                    INSERT INTO autopost_publication_attempts
                        (mode,status,channel_id,content_key,schedule_date,content_hash)
                    VALUES ($1,'PREPARED',$2,$3,$4,$5)
                    RETURNING id
                    """,
                    mode,
                    channel_id,
                    content_key,
                    schedule_date.date() if isinstance(schedule_date, datetime) else schedule_date,
                    content_hash,
                )
        return int(attempt_id)

    async def record_test_validated(
        self,
        *,
        content_key: str,
        content_hash: str,
        schedule_date: datetime | None,
    ) -> int:
        """Record a successful validation-only Test without reserving or sending."""
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                attempt_id = await connection.fetchval(
                    """
                    INSERT INTO autopost_publication_attempts
                        (mode,status,content_key,schedule_date,content_hash)
                    VALUES ('TEST','VALIDATED',$1,$2,$3)
                    RETURNING id
                    """,
                    content_key,
                    schedule_date.date() if isinstance(schedule_date, datetime) else schedule_date,
                    content_hash,
                )
                await connection.execute(
                    """
                    INSERT INTO autopost_test_history
                        (attempt_id,channel_id,message_id,content_key,result,status,error_code,detail)
                    VALUES ($1,NULL,NULL,$2,'VALIDATED','VALIDATED',NULL,
                            'Coverage passed; no Telegram message sent')
                    """,
                    int(attempt_id),
                    content_key,
                )
        return int(attempt_id)

    async def reserve_test_attempt(
        self,
        *,
        channel_id: int,
        content_key: str,
        content_hash: str,
        schedule_date: datetime | None,
    ) -> int | None:
        """Atomically reserve one Test key; blocking states cannot be replaced."""
        if not content_key:
            raise ValueError("Test content_key must not be empty")
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                attempt_id = await connection.fetchval(
                    """
                    INSERT INTO autopost_publication_attempts
                        (mode,status,channel_id,content_key,schedule_date,content_hash)
                    VALUES ('TEST','SENDING',$1,$2,$3,$4)
                    RETURNING id
                    """,
                    channel_id,
                    content_key,
                    schedule_date.date() if isinstance(schedule_date, datetime) else schedule_date,
                    content_hash,
                )
                reserved = await connection.fetchval(
                    """
                    INSERT INTO autopost_test_deduplication
                        (channel_id,content_key,attempt_id,status,reserved_at,updated_at)
                    VALUES ($1,$2,$3,'SENDING',NOW(),NOW())
                    ON CONFLICT (channel_id,content_key) DO UPDATE SET
                        attempt_id=EXCLUDED.attempt_id,
                        status='SENDING',
                        reserved_at=NOW(),
                        updated_at=NOW()
                    WHERE autopost_test_deduplication.status='FAILED'
                    RETURNING attempt_id
                    """,
                    channel_id,
                    content_key,
                    int(attempt_id),
                )
                if reserved is None:
                    await connection.execute(
                        "DELETE FROM autopost_publication_attempts WHERE id=$1",
                        int(attempt_id),
                    )
                    return None
                await connection.execute(
                    """
                    INSERT INTO autopost_test_history
                        (attempt_id,channel_id,message_id,content_key,result,status,error_code,detail)
                    VALUES ($1,$2,NULL,$3,'PREPARED','SENDING',NULL,NULL)
                    ON CONFLICT (attempt_id) DO NOTHING
                    """,
                    int(attempt_id),
                    channel_id,
                    content_key,
                )
        return int(attempt_id)

    async def reserve_live_attempt(
        self,
        *,
        channel_id: int,
        content_key: str,
        content_hash: str,
        schedule_date: datetime | None,
    ) -> int | None:
        """Atomically create an attempt and reserve the Live content key."""
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                attempt_id = await connection.fetchval(
                    """
                    INSERT INTO autopost_publication_attempts
                        (mode,status,channel_id,content_key,schedule_date,content_hash)
                    VALUES ('LIVE','PREPARED',$1,$2,$3,$4)
                    RETURNING id
                    """,
                    channel_id,
                    content_key,
                    schedule_date.date() if isinstance(schedule_date, datetime) else schedule_date,
                    content_hash,
                )
                inserted = await connection.fetchval(
                    """
                    INSERT INTO autopost_deduplication
                        (content_key,attempt_id,channel_id,status,reserved_at,published_at)
                    VALUES ($1,$2,$3,'RESERVED',NOW(),NULL)
                    ON CONFLICT (content_key) DO NOTHING
                    RETURNING attempt_id
                    """,
                    content_key,
                    int(attempt_id),
                    channel_id,
                )
                if inserted is None:
                    await connection.execute(
                        "DELETE FROM autopost_publication_attempts WHERE id=$1",
                        int(attempt_id),
                    )
                    return None
        return int(attempt_id)

    async def mark_attempt_sending(self, attempt_id: int) -> bool:
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            result = await connection.execute(
                "UPDATE autopost_publication_attempts SET status='SENDING',updated_at=NOW() "
                "WHERE id=$1 AND status='PREPARED'",
                attempt_id,
            )
            if result.endswith(" 1"):
                async with connection.transaction():
                    await connection.execute(
                        """
                        UPDATE autopost_deduplication
                        SET status='SENDING'
                        WHERE attempt_id=$1
                        """,
                        attempt_id,
                    )
        return result.endswith(" 1")

    async def mark_test_attempt_sending(self, attempt_id: int) -> bool:
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                result = await connection.execute(
                    "UPDATE autopost_publication_attempts "
                    "SET status='SENDING',updated_at=NOW() "
                    "WHERE id=$1 AND mode='TEST' AND status='PREPARED'",
                    attempt_id,
                )
                if not result.endswith(" 1"):
                    return False
                await connection.execute(
                    """
                    UPDATE autopost_test_deduplication
                    SET status='SENDING',updated_at=NOW()
                    WHERE attempt_id=$1
                    """,
                    attempt_id,
                )
        return True

    async def mark_attempt_sent(
        self,
        *,
        attempt_id: int,
        mode: str,
        channel_id: int,
        message_id: int,
        content_key: str | None,
        content_hash: str,
        schedule_date: datetime | None,
    ) -> None:
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                attempt = await connection.fetchrow(
                    "SELECT mode FROM autopost_publication_attempts "
                    "WHERE id=$1 FOR UPDATE",
                    attempt_id,
                )
                if attempt is None:
                    return
                attempt_mode = attempt["mode"]
                if attempt_mode not in {"TEST", "LIVE"}:
                    raise ValueError(f"Unsupported publication attempt mode: {attempt_mode}")
                if mode != attempt_mode:
                    raise ValueError(
                        f"Publication attempt mode mismatch: expected {attempt_mode}, got {mode}"
                    )
                await connection.execute(
                    "UPDATE autopost_publication_attempts SET status='SENT',message_id=$2,"
                    "updated_at=NOW() WHERE id=$1",
                    attempt_id,
                    message_id,
                )
                if attempt_mode == "TEST":
                    await connection.execute(
                        """
                        INSERT INTO autopost_test_history
                            (attempt_id,channel_id,message_id,content_key,result,status,error_code,detail)
                        VALUES ($1,$2,$3,$4,'SENT','SENT',NULL,NULL)
                        ON CONFLICT (attempt_id) DO UPDATE SET
                            message_id=EXCLUDED.message_id,
                            status='SENT',
                            result='SENT',
                            error_code=NULL,
                            detail=NULL,
                            tested_at=NOW()
                        """,
                        attempt_id,
                        channel_id,
                        message_id,
                        content_key,
                    )
                    await connection.execute(
                        """
                        UPDATE autopost_test_deduplication
                        SET status='SENT',updated_at=NOW()
                        WHERE attempt_id=$1
                        """,
                        attempt_id,
                    )
                else:
                    await connection.execute(
                        """
                        INSERT INTO autopost_live_history
                            (attempt_id,channel_id,message_id,content_key,schedule_date,content_hash,published_at)
                        VALUES ($1,$2,$3,$4,$5,$6,NOW())
                        ON CONFLICT (attempt_id) DO NOTHING
                        """,
                        attempt_id,
                        channel_id,
                        message_id,
                        content_key,
                        schedule_date.date() if isinstance(schedule_date, datetime) else schedule_date,
                        content_hash,
                    )
                    await connection.execute(
                        """
                        UPDATE autopost_deduplication
                        SET status='SENT', published_at=NOW()
                        WHERE attempt_id=$2 AND content_key=$1
                        """,
                        content_key,
                        attempt_id,
                    )

    async def mark_attempt_failed(
        self,
        attempt_id: int,
        *,
        status: str,
        error_code: str,
        detail: str | None = None,
    ) -> None:
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                mode = await connection.fetchval(
                    "SELECT mode FROM autopost_publication_attempts WHERE id=$1",
                    attempt_id,
                )
                await connection.execute(
                    "UPDATE autopost_publication_attempts SET status=$2,error_code=$3,error_detail=$4,"
                    "updated_at=NOW() WHERE id=$1",
                    attempt_id,
                    status,
                    error_code,
                    detail,
                )
                if mode == "TEST":
                    row = await connection.fetchrow(
                        "SELECT channel_id,content_key,message_id FROM autopost_publication_attempts WHERE id=$1",
                        attempt_id,
                    )
                    await connection.execute(
                        """
                        INSERT INTO autopost_test_history
                            (attempt_id,channel_id,message_id,content_key,result,status,error_code,detail)
                        VALUES ($1,$2,$3,$4,$5,$5,$6,$7)
                        ON CONFLICT (attempt_id) DO UPDATE SET
                            status=EXCLUDED.status,
                            result=EXCLUDED.result,
                            error_code=EXCLUDED.error_code,
                            detail=EXCLUDED.detail,
                            tested_at=NOW()
                        """,
                        attempt_id,
                        row["channel_id"],
                        row["message_id"],
                        row["content_key"],
                        status,
                        error_code,
                        detail,
                    )
                    await connection.execute(
                        """
                        UPDATE autopost_test_deduplication
                        SET status=$2,updated_at=NOW()
                        WHERE attempt_id=$1
                        """,
                        attempt_id,
                        status,
                    )
                else:
                    await connection.execute(
                        "UPDATE autopost_deduplication SET status=$2 WHERE attempt_id=$1",
                        attempt_id,
                        status,
                    )

    async def live_deduplicated(self, content_key: str) -> bool:
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            return await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM autopost_deduplication WHERE content_key=$1)",
                content_key,
            )

    async def add_error(self, code: str, detail: str, actor_user_id: int | None = None) -> None:
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            await connection.execute(
                "INSERT INTO autopost_error_history(code,detail,actor_user_id) VALUES ($1,$2,$3)",
                code,
                detail,
                actor_user_id,
            )

    async def history(self, limit: int = 20) -> list[dict[str, Any]]:
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                """
                SELECT mode,status,channel_id,message_id,content_key,error_code,created_at,updated_at
                FROM autopost_publication_attempts
                ORDER BY created_at DESC LIMIT $1
                """,
                max(1, min(limit, 100)),
            )
        return [dict(row) for row in rows]

    async def record_test_prepared(
        self,
        *,
        attempt_id: int,
        channel_id: int,
        content_key: str | None,
    ) -> None:
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            await connection.execute(
                """
                INSERT INTO autopost_test_history
                    (attempt_id,channel_id,message_id,content_key,result,status,error_code,detail)
                VALUES ($1,$2,NULL,$3,'PREPARED','PREPARED',NULL,NULL)
                ON CONFLICT (attempt_id) DO NOTHING
                """,
                attempt_id,
                channel_id,
                content_key,
            )

    async def test_history(self, limit: int = 20) -> list[dict[str, Any]]:
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                """
                SELECT attempt_id,channel_id,message_id,content_key,result,status,error_code,detail,tested_at
                FROM autopost_test_history
                ORDER BY tested_at DESC LIMIT $1
                """,
                max(1, min(limit, 100)),
            )
        return [dict(row) for row in rows]

    async def uncertain_attempts(self, limit: int = 50) -> list[dict[str, Any]]:
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                """
                SELECT a.id,a.mode,a.status,a.channel_id,a.content_key,a.error_code,
                       a.error_detail,a.created_at,a.updated_at
                FROM autopost_publication_attempts a
                LEFT JOIN autopost_uncertain_decisions d ON d.attempt_id=a.id
                WHERE a.status='UNCERTAIN' AND d.id IS NULL
                ORDER BY a.created_at DESC LIMIT $1
                """,
                max(1, min(limit, 100)),
            )
        return [dict(row) for row in rows]

    async def close_uncertain(
        self,
        *,
        attempt_id: int,
        admin_user_id: int,
        decision: str,
        note: str | None,
    ) -> bool:
        if decision not in {"CLOSE_WITHOUT_RESEND", "MARK_SENT_AFTER_CHECK"}:
            return False
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                attempt = await connection.fetchrow(
                    "SELECT mode FROM autopost_publication_attempts "
                    "WHERE id=$1 AND status='UNCERTAIN' FOR UPDATE",
                    attempt_id,
                )
                if attempt is None:
                    return False
                mode = attempt["mode"]
                if decision == "MARK_SENT_AFTER_CHECK" and mode != "LIVE":
                    return False
                await connection.execute(
                    """
                    INSERT INTO autopost_uncertain_decisions
                        (attempt_id,admin_user_id,decision,note)
                    VALUES ($1,$2,$3,$4)
                    ON CONFLICT (attempt_id) DO NOTHING
                    """,
                    attempt_id,
                    admin_user_id,
                    decision,
                    note,
                )
                await connection.execute(
                    "UPDATE autopost_publication_attempts "
                    "SET status=$2,error_detail=COALESCE($3,error_detail),updated_at=NOW() "
                    "WHERE id=$1 AND status='UNCERTAIN'",
                    attempt_id,
                    "FAILED" if decision == "CLOSE_WITHOUT_RESEND" else "SENT",
                    note,
                )
                if mode == "TEST":
                    await connection.execute(
                        "UPDATE autopost_test_deduplication SET status=$2,updated_at=NOW() "
                        "WHERE attempt_id=$1",
                        attempt_id,
                        "UNCERTAIN",
                    )
                else:
                    await connection.execute(
                        "UPDATE autopost_deduplication SET status=$2 "
                        "WHERE attempt_id=$1",
                        attempt_id,
                        "FAILED" if decision == "CLOSE_WITHOUT_RESEND" else "SENT",
                    )
                if decision == "MARK_SENT_AFTER_CHECK":
                    await connection.execute(
                        "UPDATE autopost_deduplication "
                        "SET published_at=COALESCE(published_at,NOW()) "
                        "WHERE attempt_id=$1",
                        attempt_id,
                    )
                    row = await connection.fetchrow(
                        """
                        SELECT channel_id,message_id,content_key,schedule_date,content_hash
                        FROM autopost_publication_attempts
                        WHERE id=$1
                        """,
                        attempt_id,
                    )
                    if row is not None:
                        await connection.execute(
                            """
                            INSERT INTO autopost_live_history
                                (attempt_id,channel_id,message_id,content_key,
                                 schedule_date,content_hash,published_at)
                            VALUES ($1,$2,$3,$4,$5,$6,NOW())
                            ON CONFLICT (attempt_id) DO NOTHING
                            """,
                            attempt_id,
                            row["channel_id"],
                            row["message_id"],
                            row["content_key"],
                            row["schedule_date"],
                            row["content_hash"],
                        )
        return True

    async def acquire_scheduler_lease(self, owner: str, lease_seconds: int = 240) -> bool:
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            lease_id = await connection.fetchval(
                """
                INSERT INTO autopost_scheduler_leases(id,owner,lease_until,updated_at)
                VALUES (1,$1,NOW()+($2 * INTERVAL '1 second'),NOW())
                ON CONFLICT (id) DO UPDATE SET
                    owner=EXCLUDED.owner,
                    lease_until=EXCLUDED.lease_until,
                    updated_at=NOW()
                WHERE autopost_scheduler_leases.lease_until IS NULL
                   OR autopost_scheduler_leases.lease_until <= NOW()
                   OR autopost_scheduler_leases.owner = EXCLUDED.owner
                RETURNING id
                """,
                owner,
                lease_seconds,
            )
        return lease_id is not None

    async def release_scheduler_lease(self, owner: str) -> None:
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            await connection.execute(
                "UPDATE autopost_scheduler_leases SET owner=NULL,lease_until=NULL,updated_at=NOW() "
                "WHERE id=1 AND owner=$1",
                owner,
            )
