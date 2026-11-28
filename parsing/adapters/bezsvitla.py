from __future__ import annotations

import re
from datetime import date, datetime
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from parsing.base import SourceAdapter
from parsing.models import FetchStatus, ScheduleInterval, SourceScheduleObservation, SourceTarget
from parsing.normalization import covers_full_day, interval_from_times, local_date, normalize_intervals
from parsing.source_utils import make_observation


_OPERATOR_HOST_IDS = {
    "cherkasyoblenergo.com": "cherkasyoblenergo",
}


class BezSvitlaParser(SourceAdapter):
    source_id = "bezsvitla"

    def parse(self, html: str, target: SourceTarget, observed_at: datetime) -> SourceScheduleObservation:
        soup = BeautifulSoup(html, "html.parser")
        operator_id = self._operator_id(soup)
        region_name = self._page_region_name(soup, target)
        if region_name is None:
            return self._failed(
                target, observed_at, operator_id, "page_context_mismatch"
            )
        if operator_id is None:
            return self._failed(
                target, observed_at, None, "operator_identity_unverified"
            )
        if target.operator_id is None or operator_id != target.operator_id:
            return self._failed(
                target, observed_at, operator_id, "operator_context_mismatch"
            )

        queue_name = f"{target.queue}.{target.subqueue}"
        card = None
        for button in soup.select("[data-save-key]"):
            key = str(button.get("data-save-key", ""))
            if (
                not key.endswith("|" + queue_name)
                or str(button.get("data-queue-code", "")) != queue_name
            ):
                continue
            candidate = button.find_parent("article")
            label_node = candidate.select_one(
                "[data-bz-history-open][data-label]"
            ) if candidate else None
            if (
                label_node is not None
                and str(label_node.get("data-queue", "")) == str(target.queue)
                and str(label_node.get("data-subqueue", "")) == str(target.subqueue)
                and re.fullmatch(
                    rf"{re.escape(region_name)}\s*·\s*Черга\s+{re.escape(queue_name)}",
                    str(label_node.get("data-label", "")).strip(),
                    flags=re.IGNORECASE,
                )
            ):
                card = candidate
                break
        if card is None:
            return self._failed(
                target, observed_at, operator_id, "target_queue_missing"
            )

        date_button = card.select_one("[data-date]")
        raw_date = str(date_button.get("data-date", "") if date_button else "")
        try:
            schedule_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            schedule_date = None
        if schedule_date is None:
            stamp = soup.select_one(".bz-schedule-hero__stamp time")
            stamp_text = str(stamp.get("datetime", "")) if stamp else ""
            try:
                schedule_date = datetime.fromisoformat(stamp_text).date()
            except ValueError:
                return self._failed(
                    target, observed_at, operator_id, "schedule_date_missing"
                )

        intervals: list[ScheduleInterval] = []
        slots = card.select(".bz-schedule-slot")
        if not slots:
            return self._failed(
                target, observed_at, operator_id, "schedule_slots_missing", schedule_date
            )
        for slot in slots:
            time_node = slot.select_one(".bz-schedule-slot__time")
            match = re.fullmatch(
                r"\s*(\d{1,2}:\d{2})\s*[–-]\s*(\d{1,2}:\d{2}|24:00)\s*",
                time_node.get_text(" ", strip=True) if time_node else "",
            )
            if not match:
                return self._failed(
                    target, observed_at, operator_id, "invalid_schedule_slot", schedule_date
                )
            classes = set(slot.get("class", []))
            has_on = "bz-schedule-slot--on" in classes
            has_off = "bz-schedule-slot--off" in classes
            if has_on == has_off:
                return self._failed(
                    target, observed_at, operator_id, "invalid_schedule_state", schedule_date
                )
            state = "off" if has_off else "on"
            try:
                intervals.extend(interval_from_times(match.group(1), match.group(2), state))
            except ValueError:
                return self._failed(
                    target, observed_at, operator_id, "invalid_schedule_slot", schedule_date
                )
        try:
            normalized = normalize_intervals(intervals)
        except ValueError:
            return self._failed(
                target, observed_at, operator_id, "overlapping_or_invalid_intervals", schedule_date
            )
        if schedule_date != local_date(observed_at) or not covers_full_day(normalized):
            return self._failed(
                target, observed_at, operator_id, "schedule_date_or_full_day_invalid", schedule_date
            )

        source_updated_at = None
        invalid_update = False
        updated_stamps = soup.select(".bz-schedule-hero__stamp time")
        for stamp in updated_stamps:
            label = stamp.parent.get_text(" ", strip=True)
            if "Оновлено" in label:
                try:
                    source_updated_at = datetime.fromisoformat(str(stamp.get("datetime", "")))
                except ValueError:
                    invalid_update = True
                break
        if source_updated_at is None or source_updated_at.tzinfo is None or source_updated_at.utcoffset() is None:
            error_code = "source_update_time_invalid" if invalid_update or source_updated_at else "source_update_time_missing"
            return self._failed(
                target, observed_at, operator_id, error_code, schedule_date
            )

        return make_observation(source_id=self.source_id, target=target, observed_at=observed_at,
                                operator_id=operator_id, schedule_date=schedule_date,
                                source_updated_at=source_updated_at,
                                fetch_status=FetchStatus.SUCCESS, intervals=normalized)

    @staticmethod
    def _page_region_name(soup: BeautifulSoup, target: SourceTarget) -> str | None:
        region_slug = target.source_region_slug
        parsed_url = urlparse(target.source_url)
        if (
            parsed_url.hostname not in {"bezsvitla.com.ua", "www.bezsvitla.com.ua"}
            or not region_slug
            or parsed_url.path.strip("/") != region_slug
        ):
            return None

        region_input = soup.select_one("#meta-region-name")
        region_name = str(region_input.get("value", "") if region_input else "").strip()
        breadcrumb = soup.find("a", href=f"/{region_slug}")
        if (
            not region_name
            or breadcrumb is None
            or breadcrumb.get_text(" ", strip=True) != region_name
        ):
            return None
        return region_name

    @staticmethod
    def _operator_id(soup: BeautifulSoup) -> str | None:
        source_marker = soup.find(string=re.compile(r"Дані отримано з сайту", re.IGNORECASE))
        paragraph = source_marker.find_parent("p") if source_marker else None
        source_link = paragraph.find("a", href=True) if paragraph else None
        if source_link is None:
            return None
        host = urlparse(str(source_link.get("href", ""))).hostname
        if host is None:
            return None
        return _OPERATOR_HOST_IDS.get(host.lower().removeprefix("www."))

    def _failed(
        self,
        target: SourceTarget,
        observed_at: datetime,
        operator_id: str | None,
        error_code: str,
        schedule_date: date | None = None,
    ) -> SourceScheduleObservation:
        return make_observation(
            source_id=self.source_id,
            target=target,
            observed_at=observed_at,
            operator_id=operator_id,
            schedule_date=schedule_date,
            source_updated_at=None,
            fetch_status=FetchStatus.INCOMPLETE,
            error_code=error_code,
        )
