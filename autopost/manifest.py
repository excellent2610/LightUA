from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ManifestGroup:
    stable_id: str
    region_slug: str
    region_name: str
    operator_id: str
    queue: int
    subqueue: int
    enabled: bool
    confirmation_source: str
    catalog_version: str


# This starts deliberately unverified. Existing repository evidence does not
# prove a complete national catalog, especially for all regions/operators.
COVERAGE_MANIFEST_VERIFIED = False
MANIFEST_VERSION = "unverified-0"


def manifest_groups() -> tuple[ManifestGroup, ...]:
    return ()
