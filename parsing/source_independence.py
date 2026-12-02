from __future__ import annotations

from types import MappingProxyType
from typing import Mapping


# Assignments are limited to documented upstreams. Unlisted sources stay unverified.
SOURCE_INDEPENDENCE_GROUPS_BY_REGION: Mapping[str, Mapping[str, str]] = (
    MappingProxyType(
        {
            "cherkaska-oblast": MappingProxyType(
                {
                    "mapasvitla": "cherkasyoblenergo",
                    "bezsvitla": "cherkasyoblenergo",
                }
            )
        }
    )
)


def source_independence_groups_for_region(region_slug: str) -> Mapping[str, str]:
    return SOURCE_INDEPENDENCE_GROUPS_BY_REGION.get(region_slug, MappingProxyType({}))
