from __future__ import annotations

import threading
import time

from parsing.models import SourceScheduleObservation
from parsing.normalization import covers_full_day


class ScheduleCache:
    def __init__(self, ttl_seconds: int = 900, max_entries: int = 512) -> None:
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds must be positive")
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._data: dict[tuple[str, int, int], tuple[float, SourceScheduleObservation]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def key(region: str, queue: int, subqueue: int) -> tuple[str, int, int]:
        return region, queue, subqueue

    def get(self, region: str, queue: int, subqueue: int) -> SourceScheduleObservation | None:
        key = self.key(region, queue, subqueue)
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return None
            expires_at, observation = item
            if time.monotonic() >= expires_at:
                del self._data[key]
                return None
            return observation

    def put(self, observation: SourceScheduleObservation) -> bool:
        if (
            not observation.is_valid
            or observation.operator_id is None
            or observation.schedule_date is None
        ):
            return False
        try:
            if not covers_full_day(observation.intervals):
                return False
        except ValueError:
            return False
        key = self.key(observation.region_slug, observation.queue, observation.subqueue)
        with self._lock:
            existing = self._data.get(key)
            if existing is not None:
                existing_observation = existing[1]
                if existing_observation.observed_at >= observation.observed_at:
                    return False
            self._data[key] = (time.monotonic() + self.ttl_seconds, observation)
            if len(self._data) > self.max_entries:
                oldest = min(self._data, key=lambda item: self._data[item][0])
                del self._data[oldest]
            return True
