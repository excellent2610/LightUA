from __future__ import annotations

import re
from datetime import datetime
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from parsing.base import SourceAdapter
from parsing.models import FetchStatus, ScheduleInterval, SourceScheduleObservation, SourceTarget
from parsing.normalization import complete_from_outages, covers_full_day, interval_from_times, local_date, normalize_intervals
from parsing.source_utils import make_observation


class MapaSvitlaParser(SourceAdapter):
    source_id = "mapasvitla"

    def parse(self, html: str, target: SourceTarget, observed_at: datetime) -> SourceScheduleObservation:
        soup = BeautifulSoup(html, "html.parser")
        requested = urlsplit(target.source_url)
        path_parts = [part for part in requested.path.strip("/").split("/") if part]
        queue_name = f"{target.queue}.{target.subqueue}"
        if (
            requested.scheme != "https"
            or requested.hostname != "mapasvitla.com.ua"
            or len(path_parts) != 3
            or path_parts[2] != queue_name
        ):
            return make_observation(source_id=self.source_id, target=target, observed_at=observed_at,
                                    operator_id=target.operator_id, schedule_date=None,
                                    source_updated_at=None, fetch_status=FetchStatus.INCOMPLETE,
                                    error_code="target_route_invalid")

        route_region, route_operator, _route_queue = path_parts
        operator_id = target.operator_id or route_operator
        canonical = soup.select_one('link[rel="canonical"]')
        canonical_url = urlsplit(str(canonical.get("href", ""))) if canonical else None
        canonical_matches = bool(
            canonical_url
            and canonical_url.scheme == "https"
            and canonical_url.hostname == requested.hostname
            and canonical_url.path.rstrip("/") == requested.path.rstrip("/")
        )
        region_matches = (
            target.source_region_slug is None
            or target.source_region_slug == route_region
        )
        operator_matches = (
            target.operator_id is None or target.operator_id == route_operator
        )
        region_link = soup.find("a", href=f"/{route_region}")
        operator_link = soup.find("a", href=f"/{route_region}#op-{route_operator}")
        heading = soup.find("h1")
        queue_matches = bool(
            heading
            and re.search(r"\bЧерга\s+" + re.escape(queue_name) + r"\b", heading.get_text(" ", strip=True))
        )
        if not (
            canonical_matches
            and region_matches
            and operator_matches
            and region_link
            and operator_link
            and queue_matches
        ):
            return make_observation(source_id=self.source_id, target=target, observed_at=observed_at,
                                    operator_id=operator_id, schedule_date=None,
                                    source_updated_at=None, fetch_status=FetchStatus.INCOMPLETE,
                                    error_code="page_context_mismatch")

        text = " ".join(soup.get_text(" ", strip=True).split())

        today_match = re.search(r"Сьогодні[^0-9]*([0-9]{1,2})\.([0-9]{1,2})", text)
        schedule_date = None
        if today_match:
            try:
                schedule_date = datetime(local_date(observed_at).year, int(today_match.group(2)),
                                         int(today_match.group(1))).date()
            except ValueError:
                pass
        if schedule_date is None:
            return make_observation(source_id=self.source_id, target=target, observed_at=observed_at,
                                    operator_id=operator_id, schedule_date=None,
                                    source_updated_at=None, fetch_status=FetchStatus.INCOMPLETE,
                                    error_code="schedule_date_missing")

        today = soup.find("div", attrs={"data-day": "today"})
        search_text = " ".join(today.get_text(" ", strip=True).split()) if today else text
        outage_ranges: list[tuple[str, str]] = []
        # In the live Next.js page the descriptive block explicitly lists outage ranges.
        paragraph_match = re.search(
            r"Графік черги " + re.escape(queue_name) + r"[^.]*?відключення ([^.]+)\.",
            text,
            re.IGNORECASE,
        )
        if paragraph_match:
            for start, end in re.findall(
                r"(\d{1,2}:\d{2})\s*[–-]\s*(\d{1,2}:\d{2})",
                paragraph_match.group(1),
            ):
                outage_ranges.append((start, end))

        if not outage_ranges:
            # Visible card: find the text immediately under "План на сьогодні"
            block = re.search(
                r"План на сьогодні.{0,1000}?(?=Графіки інших черг|Усі черги|Про чергу)",
                text,
                re.IGNORECASE | re.DOTALL,
            )
            source_text = block.group(0) if block else search_text
            outage_ranges = re.findall(
                r"(\d{1,2}:\d{2})\s*[–-]\s*(\d{1,2}:\d{2})",
                source_text,
            )

        explicitly_no_outages = bool(
            today
            and re.search(
                r"У отриманому графіку відключень не заплановано",
                search_text,
                re.IGNORECASE,
            )
        )
        if not outage_ranges and not explicitly_no_outages:
            return make_observation(source_id=self.source_id, target=target, observed_at=observed_at,
                                    operator_id=operator_id, schedule_date=schedule_date,
                                    source_updated_at=None, fetch_status=FetchStatus.INCOMPLETE,
                                    error_code="schedule_intervals_missing")

        outages: list[ScheduleInterval] = []
        try:
            for start, end in outage_ranges:
                outages.extend(interval_from_times(start, end, "off"))
            intervals = complete_from_outages(normalize_intervals(outages))
        except ValueError:
            return make_observation(source_id=self.source_id, target=target, observed_at=observed_at,
                                    operator_id=operator_id, schedule_date=schedule_date,
                                    source_updated_at=None, fetch_status=FetchStatus.INCOMPLETE,
                                    error_code="overlapping_or_invalid_intervals")
        if schedule_date != local_date(observed_at) or not covers_full_day(intervals):
            return make_observation(source_id=self.source_id, target=target, observed_at=observed_at,
                                    operator_id=operator_id, schedule_date=schedule_date,
                                    source_updated_at=None, fetch_status=FetchStatus.INCOMPLETE,
                                    error_code="schedule_date_or_full_day_invalid")

        update_match = re.search(r"Оновлено\s+(\d{1,2}):(\d{2})\s*за київським часом", text)
        source_updated_at = None
        if update_match:
            from parsing.normalization import kyiv_timestamp_to_utc
            source_updated_at = kyiv_timestamp_to_utc(schedule_date, int(update_match.group(1)), int(update_match.group(2)))

        return make_observation(source_id=self.source_id, target=target, observed_at=observed_at,
                                operator_id=operator_id, schedule_date=schedule_date,
                                source_updated_at=source_updated_at,
                                fetch_status=FetchStatus.SUCCESS, intervals=intervals)
