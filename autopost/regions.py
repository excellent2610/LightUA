from __future__ import annotations

from collections.abc import Iterable

from parsing.regions import CITY_REGIONS, STATIC_REGIONS, Region


REGIONS: tuple[Region, ...] = (*STATIC_REGIONS, *CITY_REGIONS)
REGIONS_BY_SLUG = {region.slug: region for region in REGIONS}


def normalize_region_slugs(region_slugs: Iterable[str]) -> tuple[str, ...]:
    if isinstance(region_slugs, (str, bytes)):
        raise ValueError("Region selection must be a collection of exact region slugs")

    selected: set[str] = set()
    unknown: set[str] = set()
    for slug in region_slugs:
        if not isinstance(slug, str):
            raise ValueError("Region selection contains a non-string slug")
        if slug not in REGIONS_BY_SLUG:
            unknown.add(slug)
        else:
            selected.add(slug)

    if unknown:
        raise ValueError(f"Unknown region slug(s): {', '.join(sorted(unknown))}")
    return tuple(region.slug for region in REGIONS if region.slug in selected)
