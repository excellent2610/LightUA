from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime

import asyncpg

from autopost.models import ScheduleInterval, ScheduleSnapshot
from autopost.regions import REGIONS, normalize_region_slugs


class ReadOnlySnapshotReader:
    def __init__(self, database_url: str, *, pool: asyncpg.Pool | None = None) -> None:
        self.database_url = database_url
        self._pool = pool

    async def open(self) -> None:
        if self._pool is None:
            self._pool = await asyncpg.create_pool(self.database_url, min_size=1, max_size=3)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def read_snapshots(
        self,
        *,
        region_slugs: Sequence[str],
    ) -> tuple[ScheduleSnapshot, ...]:
        if region_slugs is None:
            raise ValueError("Region selection must be provided")
        selected_regions = normalize_region_slugs(region_slugs)
        if not selected_regions:
            return ()
        if self._pool is None:
            await self.open()
        assert self._pool is not None
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute("SET TRANSACTION READ ONLY")
                query = """
                    SELECT region_slug, queue, subqueue, schedule_json, updated_at,
                           logical_date, observed_date, source_schedule_date,
                           candidate_json, candidate_count
                    FROM schedule_snapshots
                    WHERE region_slug = ANY($1::text[])
                """
                rows = await connection.fetch(query, list(selected_regions))
        names = {item.slug: item.name for item in REGIONS}
        snapshots: list[ScheduleSnapshot] = []
        for row in rows:
            intervals: list[ScheduleInterval] = []
            try:
                payload = json.loads(row["schedule_json"])
                raw = payload.get("intervals", payload) if isinstance(payload, dict) else payload
                if isinstance(raw, list):
                    for item in raw:
                        if isinstance(item, (list, tuple)) and len(item) >= 3:
                            start, end, state = item[:3]
                            if isinstance(start, str):
                                hour, minute = map(int, start.split(":"))
                                start_minute = hour * 60 + minute
                            else:
                                start_minute = int(start)
                            if end == "24:00":
                                end_minute = 1440
                            elif isinstance(end, str):
                                hour, minute = map(int, end.split(":"))
                                end_minute = hour * 60 + minute
                            else:
                                end_minute = int(end)
                            intervals.append(ScheduleInterval(start_minute, end_minute, str(state)))
            except (TypeError, ValueError, json.JSONDecodeError, AttributeError):
                pass
            snapshots.append(ScheduleSnapshot(
                region_slug=row["region_slug"],
                region_name=names.get(row["region_slug"], row["region_slug"]),
                operator_id=None,
                queue=int(row["queue"]),
                subqueue=int(row["subqueue"]),
                schedule_json=row["schedule_json"],
                logical_date=row["logical_date"],
                observed_date=row["observed_date"],
                source_schedule_date=row["source_schedule_date"],
                updated_at=row["updated_at"],
                candidate_json=row["candidate_json"],
                candidate_count=int(row["candidate_count"] or 0),
                intervals=tuple(intervals),
            ))
        return tuple(snapshots)
