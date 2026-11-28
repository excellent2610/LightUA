from __future__ import annotations

import re
from datetime import datetime

from bs4 import BeautifulSoup

from parsing.base import SourceAdapter
from parsing.models import FetchStatus, ScheduleInterval, SourceScheduleObservation, SourceTarget
from parsing.normalization import complete_from_outages, covers_full_day, interval_from_times, local_date, normalize_intervals
from parsing.source_utils import make_observation


class EGrafikParser(SourceAdapter):
    source_id = "egrafik"

    def parse(self, html: str, target: SourceTarget, observed_at: datetime) -> SourceScheduleObservation:
        soup = BeautifulSoup(html, "html.parser")
        operator_id = target.operator_id
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        if target.region_marker and target.region_marker.casefold() not in title.casefold():
            return make_observation(source_id=self.source_id, target=target, observed_at=observed_at,
                                    operator_id=operator_id, schedule_date=None,
                                    source_updated_at=None, fetch_status=FetchStatus.INCOMPLETE,
                                    error_code="target_region_missing")
        day = soup.find(id="day-0")
        if day is None:
            return make_observation(source_id=self.source_id, target=target, observed_at=observed_at,
                                    operator_id=operator_id, schedule_date=None,
                                    source_updated_at=None, fetch_status=FetchStatus.INCOMPLETE,
                                    error_code="schedule_day_missing")

        raw_date = str(day.get("data-date", ""))
        try:
            schedule_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            schedule_date = None

        card = None
        queue_name = f"{target.queue}.{target.subqueue}"
        for wrap in day.select(".queue-wrap"):
            if str(wrap.get("data-queue", "")) == queue_name:
                card = wrap
                break
        if card is None:
            return make_observation(source_id=self.source_id, target=target, observed_at=observed_at,
                                    operator_id=operator_id, schedule_date=schedule_date,
                                    source_updated_at=None, fetch_status=FetchStatus.INCOMPLETE,
                                    error_code="target_queue_missing")

        outage_intervals: list[ScheduleInterval] = []
        ranges = card.select(".outage-time .time-row")
        if not ranges:
            status = str(day.get("data-status", "")).lower()
            if status not in {"ok", "success"}:
                return make_observation(source_id=self.source_id, target=target, observed_at=observed_at,
                                        operator_id=operator_id, schedule_date=schedule_date,
                                        source_updated_at=None, fetch_status=FetchStatus.INCOMPLETE,
                                        error_code="schedule_queue_empty")
        for node in ranges:
            match = re.search(r"(\d{1,2}:\d{2})\s*[-–—]\s*(\d{1,2}:\d{2}|24:00)", node.get_text(" ", strip=True))
            if not match:
                return make_observation(source_id=self.source_id, target=target, observed_at=observed_at,
                                        operator_id=operator_id, schedule_date=schedule_date,
                                        source_updated_at=None, fetch_status=FetchStatus.INCOMPLETE,
                                        error_code="invalid_outage_range")
            try:
                outage_intervals.extend(interval_from_times(match.group(1), match.group(2), "off"))
            except ValueError:
                return make_observation(source_id=self.source_id, target=target, observed_at=observed_at,
                                        operator_id=operator_id, schedule_date=schedule_date,
                                        source_updated_at=None, fetch_status=FetchStatus.INCOMPLETE,
                                        error_code="invalid_outage_range")

        try:
            normalized = complete_from_outages(normalize_intervals(outage_intervals))
        except ValueError:
            return make_observation(source_id=self.source_id, target=target, observed_at=observed_at,
                                    operator_id=operator_id, schedule_date=schedule_date,
                                    source_updated_at=None, fetch_status=FetchStatus.INCOMPLETE,
                                    error_code="overlapping_or_invalid_intervals")
        if schedule_date is None or schedule_date != local_date(observed_at) or not covers_full_day(normalized):
            return make_observation(source_id=self.source_id, target=target, observed_at=observed_at,
                                    operator_id=operator_id, schedule_date=schedule_date,
                                    source_updated_at=None, fetch_status=FetchStatus.INCOMPLETE,
                                    error_code="schedule_date_or_full_day_invalid")

        status_node = soup.find(id="statusBar")
        raw_updated = str(status_node.get("data-updated", "")).strip() if status_node else ""
        try:
            source_updated_at = datetime.fromisoformat(raw_updated.replace("Z", "+00:00"))
        except ValueError:
            source_updated_at = None
        if (
            source_updated_at is None
            or source_updated_at.tzinfo is None
            or source_updated_at.utcoffset() is None
        ):
            return make_observation(
                source_id=self.source_id,
                target=target,
                observed_at=observed_at,
                operator_id=operator_id,
                schedule_date=schedule_date,
                source_updated_at=None,
                fetch_status=FetchStatus.INCOMPLETE,
                error_code="source_update_time_missing_or_invalid",
            )

        return make_observation(source_id=self.source_id, target=target, observed_at=observed_at,
                                operator_id=operator_id, schedule_date=schedule_date,
                                source_updated_at=source_updated_at,
                                fetch_status=FetchStatus.SUCCESS, intervals=normalized)
