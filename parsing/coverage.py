from __future__ import annotations

from typing import Any

from parsing.regions import STATIC_REGIONS


VERIFIED_CHERKASY_QUEUES = tuple(
    f"{queue}.{subqueue}"
    for queue in range(1, 7)
    for subqueue in (1, 2)
)
_KYIV_CITY_QUEUES = tuple(f"{queue}.1" for queue in range(1, 61))


def _target(
    url_template: str,
    *,
    source_region_slug: str,
    operator_id: str | None,
    queues: tuple[str, ...],
    region_marker: str | None = None,
    live_verified_queues: tuple[str, ...] = (),
    live_status: str = "not_checked",
    live_reason: str = "",
) -> dict[str, Any]:
    return {
        "url_template": url_template,
        "source_region_slug": source_region_slug,
        "operator_id": operator_id,
        "queues": queues,
        "live_verified_queues": live_verified_queues,
        "live_status": live_status,
        "live_check_date": "2026-11-28",
        "live_reason": live_reason,
        "region_marker": region_marker,
    }


_EGRAFIK_COMMON = VERIFIED_CHERKASY_QUEUES
_MAPA_COMMON = VERIFIED_CHERKASY_QUEUES
_MAPA_REGIONS = {
    "chernigivska-oblast": ("chernihivska-oblast", "chernihivoblenergo", "valid"),
    "ivano-frankivska-oblast": ("ivano-frankivska-oblast", "prykarpattiaoblenergo", "valid"),
    "harkivska-oblast": ("kharkivska-oblast", "kharkivoblenergo", "valid"),
    "hmelnitcka-oblast": ("khmelnytska-oblast", "khmelnytskoblenergo", "valid"),
    "kirovogradska-oblast": ("kirovohradska-oblast", "kirovohradoblenergo", "valid"),
    "kyiv": ("kyiv", "dtek-kem", "valid"),
    "kyivska-oblast": ("kyivska-oblast", "dtek-krem", "valid"),
    "lvivska-oblast": ("lvivska-oblast", "lvivoblenergo", "valid"),
    "mykolaivska-oblast": ("mykolaivska-oblast", "mykolaivoblenergo", "valid"),
    "odeska-oblast": ("odeska-oblast", "dtek-oem", "valid"),
    "poltavska-oblast": ("poltavska-oblast", "poltavaoblenergo", "valid"),
    "rivnenska-oblast": ("rivnenska-oblast", "rivneoblenergo", "valid"),
    "sumska-oblast": ("sumska-oblast", "sumyoblenergo", "valid"),
    "ternopilska-oblast": ("ternopilska-oblast", "ternopiloblenergo", "valid"),
    "vinnytcka-oblast": ("vinnytska-oblast", "voe", "valid"),
    "volynska-oblast": ("volynska-oblast", "volynoblenergo", "valid"),
    "zakarpatska-oblast": ("zakarpatska-oblast", "zakarpattiaoblenergo", "valid"),
    "zaporizka-oblast": ("zaporizka-oblast", "zaporizhzhiaoblenergo", "valid"),
    "zhytomyrska-oblast": ("zhytomyrska-oblast", "zhytomyroblenergo", "valid"),
}
_MAPA_LIVE_QUEUES = {region: _MAPA_COMMON for region in _MAPA_REGIONS}
_MAPA_LIVE_QUEUES["cherkaska-oblast"] = _MAPA_COMMON
_MAPA_LIVE_QUEUES["kyiv"] = _KYIV_CITY_QUEUES

_EGRAFIK_REGIONS = {
    "harkivska-oblast": ("kharkivska-oblast", "Харківській області", _EGRAFIK_COMMON),
    "kyiv": ("kyiv", "Києві", _KYIV_CITY_QUEUES),
    "sumska-oblast": ("sumska-oblast", "Сумській області", _EGRAFIK_COMMON),
    "zhytomyrska-oblast": ("zhytomyrska-oblast", "Житомирській області", _EGRAFIK_COMMON),
    "mykolaivska-oblast": ("mykolaivska-oblast", "Миколаївській області", _EGRAFIK_COMMON),
    "kirovogradska-oblast": ("kirovohradska-oblast", "Кіровоградській області", _EGRAFIK_COMMON),
    "zaporizka-oblast": ("zaporizka-oblast", "Запорізькій області", _EGRAFIK_COMMON),
    "hmelnitcka-oblast": ("khmelnytska-oblast", "Хмельницькій області", ("1.1", "5.1")),
    "lvivska-oblast": ("lvivska-oblast", "Львівській області", _EGRAFIK_COMMON),
}

SOURCE_REGION_TARGETS: dict[str, dict[str, dict[str, Any]]] = {
    "cherkaska-oblast": {
        "egrafik": _target(
            "https://e-grafik.pp.ua/grafik/{source_region}/",
            source_region_slug="cherkaska-oblast",
            operator_id=None,
            queues=_EGRAFIK_COMMON,
            region_marker="Черкаській області",
            live_status="schedule_seen_operator_unverified",
            live_reason=(
                "All 12 queue cards parsed for 2026-11-28, but the live page "
                "does not identify the schedule operator"
            ),
        ),
        "mapasvitla": _target(
            "https://mapasvitla.com.ua/{source_region}/{operator}/{queue}.{subqueue}",
            source_region_slug="cherkaska-oblast",
            operator_id="cherkasyoblenergo",
            queues=_MAPA_COMMON,
            live_verified_queues=_MAPA_LIVE_QUEUES["cherkaska-oblast"],
            live_status="valid",
            live_reason=(
                "All 12 exact queue routes returned HTTP 200 and valid current-day "
                "schedules for 2026-11-28"
            ),
        ),
        "alerts_energy": _target(
            "https://alerts.energy/{source_region}/schedule/cherkaska-oblast-oblenergo/{queue}.{subqueue}",
            source_region_slug="cherkaska-oblast",
            operator_id="cherkasyoblenergo",
            queues=("4.2",),
            live_verified_queues=("4.2",),
            live_status="previously_valid_but_current_access_limited",
            live_reason="Earlier exact-page validation; latest homepage probe was HTTP 429",
        ),
        "bezsvitla": _target(
            "https://bezsvitla.com.ua/{source_region}",
            source_region_slug="cherkaska-oblast",
            operator_id="cherkasyoblenergo",
            queues=_EGRAFIK_COMMON,
            live_verified_queues=_EGRAFIK_COMMON,
            live_status="valid",
            live_reason=(
                "The exact region page returned a current full-day schedule and "
                "the 12 queue cards are bound to the official Cherkasyoblenergo link"
            ),
        ),
    }
}

for region_slug, (source_region, operator_id, live_status) in _MAPA_REGIONS.items():
    live_queues = _MAPA_LIVE_QUEUES.get(region_slug, ())
    SOURCE_REGION_TARGETS.setdefault(region_slug, {})["mapasvitla"] = _target(
        "https://mapasvitla.com.ua/{source_region}/{operator}/{queue}.{subqueue}",
        source_region_slug=source_region,
        operator_id=operator_id,
        queues=_KYIV_CITY_QUEUES if region_slug == "kyiv" else _MAPA_COMMON,
        live_verified_queues=live_queues,
        live_status=live_status,
        live_reason=(
            f"All {len(live_queues)} exact queue routes returned HTTP 200 and "
            "valid current-day schedules for 2026-11-28"
        ),
    )

for region_slug, (source_region, region_marker, queues) in _EGRAFIK_REGIONS.items():
    SOURCE_REGION_TARGETS.setdefault(region_slug, {})["egrafik"] = _target(
        "https://e-grafik.pp.ua/grafik/{source_region}/",
        source_region_slug=source_region,
        operator_id=None,
        queues=queues,
        region_marker=region_marker,
        live_status="schedule_seen_operator_unverified",
        live_reason=(
            "The live page and every listed queue card parsed for 2026-11-28; "
            "the page does not expose an operator ID, so manager rejects the result"
        ),
    )


def region_source_matrix() -> list[dict[str, Any]]:
    """Return configured routes with live page evidence kept separate from route coverage."""
    matrix: list[dict[str, Any]] = []
    for region in STATIC_REGIONS:
        sources: dict[str, dict[str, Any]] = {}
        region_targets = SOURCE_REGION_TARGETS.get(region.slug, {})
        for source_id in ("egrafik", "mapasvitla", "alerts_energy", "bezsvitla"):
            target = region_targets.get(source_id)
            if target is None:
                if region.slug == "vinnytcka-oblast" and source_id == "bezsvitla":
                    sources[source_id] = {
                        "status": "unsupported",
                        "url_template": None,
                        "checked_url": "https://bezsvitla.com.ua/vinnytska-oblast",
                        "source_region_slug": "vinnytska-oblast",
                        "operator_id": None,
                        "queues": (),
                        "observed_queues": VERIFIED_CHERKASY_QUEUES,
                        "live_verified_queues": (),
                        "last_live_check": "2026-11-28",
                        "live_status": "schedule_seen_not_mapped",
                        "reason": (
                            "The page shows today's queues but exposes no operator ID; "
                            "the adapter correctly rejects this route as unverified"
                        ),
                    }
                    continue
                unavailable_mapasvitla_pages = {
                    "donetcka-oblast": (
                        "donetska-oblast",
                        "The page says the operator has not published today's schedule",
                    ),
                    "hersonska-oblast": (
                        "khersonska-oblast",
                        "The page says schedule data is not published for this region",
                    ),
                    "luganska-oblast": (
                        "luhanska-oblast",
                        "The page says schedule data is not published for this region",
                    ),
                }
                if (
                    source_id == "mapasvitla"
                    and region.slug in unavailable_mapasvitla_pages
                ):
                    source_region, reason = unavailable_mapasvitla_pages[region.slug]
                    sources[source_id] = {
                        "status": "unavailable",
                        "url_template": None,
                        "checked_url": f"https://mapasvitla.com.ua/{source_region}",
                        "source_region_slug": source_region,
                        "operator_id": None,
                        "queues": (),
                        "live_verified_queues": (),
                        "last_live_check": "2026-11-28",
                        "live_status": "no_schedule_published",
                        "reason": reason,
                    }
                    continue
                if region.slug == "chernivetcka-oblast" and source_id == "mapasvitla":
                    sources[source_id] = {
                        "status": "unsupported",
                        "url_template": None,
                        "checked_url": (
                            "https://mapasvitla.com.ua/"
                            "chernivetska-oblast/chernivtsioblenergo/1.1"
                        ),
                        "source_region_slug": "chernivetska-oblast",
                        "operator_id": "chernivtsioblenergo",
                        "queues": (),
                        "live_verified_queues": (),
                        "last_live_check": "2026-11-28",
                        "live_status": "unsupported_queue_model",
                        "reason": (
                            "The region lists plain queue IDs 1–12, not dotted "
                            "subqueues; the checked 1.1 page had no schedule. "
                            "The normalized bot model cannot represent these queues."
                        ),
                    }
                    continue
                reason = "No confirmed route and operator mapping is configured"
                if source_id == "alerts_energy":
                    sources[source_id] = {
                        "status": "blocked",
                        "url_template": None,
                        "operator_id": None,
                        "queues": (),
                        "live_verified_queues": (),
                        "last_live_check": "2026-11-28",
                        "live_status": "homepage_http_429",
                        "reason": (
                            "The homepage returned HTTP 429; this confirms host-level "
                            "access limitation only, not a regional route or schedule"
                        ),
                    }
                    continue
                if region.slug == "dnipropetrovska-oblast" and source_id in {"egrafik", "mapasvitla"}:
                    reason = (
                        "Separate CEK and DTEK DnEM routes exist; MapaSvitla "
                        "confirms overlapping queue 1.1 schedules, but the bot "
                        "has no operator selector"
                    )
                sources[source_id] = {
                    "status": "unsupported" if source_id in {"egrafik", "mapasvitla"} else "unknown",
                    "url_template": None,
                    "operator_id": None,
                    "queues": (),
                    "live_verified_queues": (),
                    "last_live_check": "2026-11-28" if source_id in {"egrafik", "mapasvitla"} else None,
                    "live_status": "not_available",
                    "reason": reason,
                }
                continue
            status = "partial"
            if target["live_status"] == "no_current_schedule":
                status = "unavailable"
            elif target["live_status"] == "previously_valid_but_current_access_limited":
                status = "blocked"
            elif target["live_status"] == "not_checked":
                status = "unknown"
            elif (
                target["live_status"] == "valid"
                and target["operator_id"] is not None
                and target["queues"]
                and set(target["queues"]) <= set(target["live_verified_queues"])
            ):
                status = "supported"
            sources[source_id] = {
                "status": status,
                "url_template": target["url_template"],
                "operator_id": target["operator_id"],
                "source_region_slug": target["source_region_slug"],
                "queues": target["queues"],
                "live_verified_queues": target["live_verified_queues"],
                "last_live_check": target["live_check_date"],
                "live_status": target["live_status"],
                "reason": target["live_reason"],
            }
        sources["alerts_org"] = {
            "status": "blocked",
            "url_template": None,
            "operator_id": None,
            "queues": (),
            "live_verified_queues": (),
            "last_live_check": "2026-11-28",
            "live_status": "homepage_http_403",
            "reason": "Homepage returned HTTP 403; no regional URL/operator/queue mapping was verified",
        }
        matrix.append({"region_slug": region.slug, "region_name": region.name, "sources": sources})
    return matrix


def city_source_matrix() -> list[dict[str, Any]]:
    """Return separately configured city routes; Kyiv city is not Kyiv oblast."""
    from parsing.regions import CITY_REGIONS

    matrix = []
    for region in CITY_REGIONS:
        targets = SOURCE_REGION_TARGETS.get(region.slug, {})
        sources = {}
        for source_id in ("egrafik", "mapasvitla"):
            target = targets.get(source_id)
            status = "unsupported"
            if target:
                status = "partial"
                if target["live_status"] == "no_current_schedule":
                    status = "unavailable"
                elif target["live_status"] == "previously_valid_but_current_access_limited":
                    status = "blocked"
                elif target["live_status"] == "not_checked":
                    status = "unknown"
                elif (
                    target["live_status"] == "valid"
                    and target["operator_id"] is not None
                    and target["queues"]
                    and set(target["queues"]) <= set(target["live_verified_queues"])
                ):
                    status = "supported"
            sources[source_id] = {
                "status": status,
                "url_template": target["url_template"] if target else None,
                "source_region_slug": target["source_region_slug"] if target else None,
                "operator_id": target["operator_id"] if target else None,
                "queues": target["queues"] if target else (),
                "live_verified_queues": target["live_verified_queues"] if target else (),
                "last_live_check": target["live_check_date"] if target else None,
                "live_status": target["live_status"] if target else "not_available",
                "reason": target["live_reason"] if target else "No exact city route configured",
            }
        sources.update({
            "alerts_energy": {"status": "blocked", "url_template": None, "operator_id": None,
                              "queues": (), "live_verified_queues": (), "last_live_check": "2026-11-28",
                              "live_status": "homepage_http_429",
                              "reason": "Homepage returned HTTP 429; no city route was verified"},
            "bezsvitla": {"status": "unknown", "url_template": None, "operator_id": None,
                          "queues": (), "live_verified_queues": (), "last_live_check": None,
                          "live_status": "not_checked", "reason": "No verified city route"},
            "alerts_org": {"status": "blocked", "url_template": None, "operator_id": None,
                           "queues": (), "live_verified_queues": (), "last_live_check": "2026-11-28",
                           "live_status": "homepage_http_403",
                           "reason": "No city route/operator/queue mapping verified"},
        })
        matrix.append({"region_slug": region.slug, "region_name": region.name, "sources": sources})
    return matrix
