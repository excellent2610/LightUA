from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from parsing.config import load_parser_config
from parsing.coverage import city_source_matrix, region_source_matrix
from parsing.manager import ParserManager
from parsing.models import FetchStatus, ScheduleInterval, SourceScheduleObservation
from parsing.normalization import KYIV_TZ


NOW = datetime(2026, 11, 28, 8, 0, tzinfo=timezone.utc)
SOURCES = ("egrafik", "mapasvitla", "alerts_energy", "bezsvitla", "alerts_org")
INTERVALS = (
    ScheduleInterval(0, 360, "on"),
    ScheduleInterval(360, 480, "off"),
    ScheduleInterval(480, 1440, "on"),
)


def valid_observation(
    source_id: str,
    region: str = "cherkaska-oblast",
    queue: int = 4,
    subqueue: int = 2,
    now: datetime = NOW,
) -> SourceScheduleObservation:
    return SourceScheduleObservation(
        source_id=source_id,
        region_slug=region,
        operator_id="cherkasyoblenergo",
        queue=queue,
        subqueue=subqueue,
        schedule_date=now.astimezone(KYIV_TZ).date(),
        observed_at=now,
        source_updated_at=None,
        fetch_status=FetchStatus.SUCCESS,
        intervals=INTERVALS,
        poll_id=uuid4(),
        is_cached=False,
        poll_completed_at=now + timedelta(milliseconds=1),
    )


class ParserFailoverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.config_path = Path(self.tempdir.name) / "parsers.json"
        self.config_path.write_text(json.dumps({
            "enabled": True,
            "default_source": "egrafik",
            "consensus_enabled": False,
            "consensus_min_sources": 2,
            "fallback_enabled": True,
            "timeout_seconds": 2,
            "max_retries": 0,
            "parallelism": 2,
            "failback_success_threshold": 3,
            "recovery_cooldown_seconds": 5,
            "failure_backoff_base_seconds": 5,
            "failure_backoff_max_seconds": 60,
            "parsers": {
                source: {
                    "enabled": True,
                    "priority": index,
                    "check_interval_seconds": 5,
                }
                for index, source in enumerate(SOURCES, 1)
            },
        }), encoding="utf-8")
        self.manager = ParserManager(config_path=self.config_path)

    def tearDown(self) -> None:
        self.manager.close()
        self.tempdir.cleanup()

    def fake_fetch(self, failing: set[str] = frozenset()):
        def fetch(source: str, target, now: datetime) -> SourceScheduleObservation:
            health = self.manager._health_for(
                source, target.region_slug, target.queue, target.subqueue
            )
            if source in failing:
                health.record_error("simulated_failure")
                return self.manager._failed(
                    source, target, now, "simulated_failure", FetchStatus.UNAVAILABLE
                )
            health.record_success(1, now, self.manager.config.failback_success_threshold)
            return valid_observation(
                source, target.region_slug, target.queue, target.subqueue, now
            )
        return fetch

    def test_profile_support_requires_a_configured_exact_route(self) -> None:
        self.assertTrue(self.manager.supports_region("cherkaska-oblast"))
        self.assertFalse(self.manager.supports_region("dnipropetrovska-oblast"))
        self.assertFalse(self.manager.supports_region("chernivetcka-oblast"))
        self.assertTrue(self.manager.supports_profile("kyiv", 60, 1))
        self.assertFalse(self.manager.supports_profile("kyiv", 60, 2))
        self.assertFalse(
            self.manager.supports_profile("dnipropetrovska-oblast", 1, 1)
        )

    def test_unverified_source_cannot_make_a_profile_selectable(self) -> None:
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        for source in config["parsers"]:
            config["parsers"][source]["enabled"] = source == "egrafik"
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        self.manager.reload_config()

        self.assertFalse(self.manager.supports_region("cherkaska-oblast"))
        self.assertFalse(self.manager.supports_profile("cherkaska-oblast", 4, 2))

    def test_verified_source_is_selected_when_default_operator_is_unknown(self) -> None:
        with patch.object(self.manager, "_fetch", side_effect=self.fake_fetch()):
            selected, _consensus, cached = self.manager.fetch_schedule(
                "cherkaska-oblast", 4, 2, now=NOW
            )
        self.assertEqual(selected.source_id, "mapasvitla")
        self.assertFalse(cached)

    def test_unverified_default_is_skipped_before_fetch(self) -> None:
        with patch.object(self.manager, "_fetch", side_effect=self.fake_fetch()):
            selected, _consensus, _cached = self.manager.fetch_schedule(
                "cherkaska-oblast", 4, 2, now=NOW
            )
        self.assertEqual(selected.source_id, "mapasvitla")
        self.assertFalse(
            self.manager.was_source_considered("cherkaska-oblast", 4, 2, "egrafik")
        )

    def test_sources_are_probed_sequentially(self) -> None:
        active = 0
        max_active = 0
        lock = threading.Lock()

        def fetch(source: str, target, now: datetime) -> SourceScheduleObservation:
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.01)
            with lock:
                active -= 1
            return valid_observation(
                source, target.region_slug, target.queue, target.subqueue, now
            )

        with patch.object(self.manager, "_fetch", side_effect=fetch):
            self.manager.fetch_schedule("cherkaska-oblast", 4, 2, now=NOW)

        self.assertEqual(max_active, 1)

    def test_http_success_with_invalid_schedule_falls_back(self) -> None:
        def fetch(source: str, target, now: datetime) -> SourceScheduleObservation:
            if source == "mapasvitla":
                self.manager._health_for(
                    source, target.region_slug, target.queue, target.subqueue
                ).record_invalid_data("missing_schedule")
                return self.manager._failed(
                    source, target, now, "missing_schedule", FetchStatus.INCOMPLETE
                )
            return self.fake_fetch()(source, target, now)

        with patch.object(self.manager, "_fetch", side_effect=fetch):
            selected, _consensus, _cached = self.manager.fetch_schedule(
                "cherkaska-oblast", 4, 2, now=NOW
            )
        self.assertEqual(selected.source_id, "bezsvitla")

    def test_two_backup_failures_advance_to_next_valid_source(self) -> None:
        with patch.object(
            self.manager,
            "_fetch",
            side_effect=self.fake_fetch({"egrafik", "mapasvitla", "alerts_energy"}),
        ):
            selected, _consensus, _cached = self.manager.fetch_schedule(
                "cherkaska-oblast", 4, 2, now=NOW
            )
        self.assertEqual(selected.source_id, "bezsvitla")

    def test_all_sources_unavailable_returns_no_fabricated_schedule(self) -> None:
        with patch.object(self.manager, "_fetch", side_effect=self.fake_fetch(set(SOURCES))):
            selected, _consensus, _cached = self.manager.fetch_schedule(
                "cherkaska-oblast", 4, 2, now=NOW
            )
        self.assertIsNone(selected)

    def test_one_success_does_not_fail_back_but_three_valid_checks_do(self) -> None:
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        for source in config["parsers"]:
            config["parsers"][source]["enabled"] = source in {"mapasvitla", "bezsvitla"}
        config["parsers"]["mapasvitla"]["priority"] = 1
        config["parsers"]["bezsvitla"]["priority"] = 2
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        self.manager.reload_config()
        fail_primary = {"active": True}

        def fetch(source: str, target, now: datetime) -> SourceScheduleObservation:
            health = self.manager._health_for(
                source, target.region_slug, target.queue, target.subqueue
            )
            if source == "mapasvitla" and fail_primary["active"]:
                health.record_error("simulated_failure")
                return self.manager._failed(
                    source, target, now, "simulated_failure", FetchStatus.UNAVAILABLE
                )
            health.record_success(1, now, self.manager.config.failback_success_threshold)
            return valid_observation(source, target.region_slug, target.queue, target.subqueue, now)

        with patch.object(self.manager, "_fetch", side_effect=fetch):
            fallback = self.manager.fetch_schedule(
                "cherkaska-oblast", 4, 2, now=NOW
            )[0]
            fail_primary["active"] = False
            first = self.manager.fetch_schedule(
                "cherkaska-oblast", 4, 2, now=NOW + timedelta(seconds=5)
            )[0]
            second = self.manager.fetch_schedule(
                "cherkaska-oblast", 4, 2, now=NOW + timedelta(seconds=10)
            )[0]
            recovered = self.manager.fetch_schedule(
                "cherkaska-oblast", 4, 2, now=NOW + timedelta(seconds=15)
            )[0]

        self.assertEqual(fallback.source_id, "bezsvitla")
        self.assertEqual(first.source_id, "bezsvitla")
        self.assertEqual(second.source_id, "bezsvitla")
        self.assertEqual(recovered.source_id, "mapasvitla")
        self.assertEqual(
            self.manager.health_by_profile[
                ("mapasvitla", "cherkaska-oblast", 4, 2)
            ].state,
            "healthy",
        )

    def test_health_is_scoped_to_region_and_queue(self) -> None:
        first_target = self.manager._target("cherkaska-oblast", 4, 1, "egrafik")
        other_target = self.manager._target("cherkaska-oblast", 4, 2, "egrafik")
        self.manager._health_for("egrafik", first_target.region_slug, 4, 1).record_error("timeout")
        other_health = self.manager._health_for("egrafik", other_target.region_slug, 4, 2)
        other_health.record_success(1, NOW, 3)
        self.assertEqual(
            self.manager.health_by_profile[
                ("egrafik", "cherkaska-oblast", 4, 1)
            ].state,
            "degraded",
        )
        self.assertEqual(other_health.state, "healthy")

    def test_unmapped_oblast_is_unsupported_not_rewritten(self) -> None:
        def unavailable(source, target, now):
            return self.manager._failed(
                source, target, now, "unavailable", FetchStatus.UNAVAILABLE
            )

        with patch.object(self.manager, "_fetch", side_effect=unavailable) as fetch:
            selected, _consensus, _cached = self.manager.fetch_schedule(
                "donetcka-oblast", 4, 2, now=NOW
            )
        fetch.assert_not_called()
        self.assertEqual(
            self.manager.health_by_profile[
                ("egrafik", "donetcka-oblast", 4, 2)
            ].state,
            "unsupported",
        )
        self.assertEqual(
            self.manager.health_by_profile[
                ("alerts_org", "donetcka-oblast", 4, 2)
            ].state,
            "unsupported",
        )
        self.assertIsNone(selected)

    def test_kyiv_city_has_its_own_legacy_target(self) -> None:
        target = self.manager._target("kyiv", 4, 2, "alerts_org")
        self.assertEqual(target.region_slug, "kyiv")
        self.assertEqual(target.source_url, "https://alerts.org.ua/kyiv/")

    def test_retry_after_is_honored_without_retrying_429_immediately(self) -> None:
        target = self.manager._target("cherkaska-oblast", 4, 2, "egrafik")
        response = Mock(
            status_code=429,
            headers={"Retry-After": "120"},
            text="<html>rate limited</html>",
        )
        session = Mock(get=Mock(return_value=response))
        with patch.object(self.manager, "_get_session", return_value=session):
            result = self.manager._fetch("egrafik", target, NOW)
        self.assertEqual(result.fetch_status, FetchStatus.UNAVAILABLE)
        session.get.assert_called_once()
        health = self.manager._health_for("egrafik", target.region_slug, 4, 2)
        self.manager._schedule_retry("egrafik", health, NOW)
        self.assertGreaterEqual(
            health.next_check_at,
            NOW + timedelta(seconds=120),
        )

    def test_redirect_to_another_region_is_rejected(self) -> None:
        target = self.manager._target("cherkaska-oblast", 4, 2, "egrafik")
        response = Mock(
            status_code=200,
            headers={"Content-Type": "text/html"},
            text="<html><body>valid-looking schedule</body></html>",
            url="https://e-grafik.pp.ua/grafik/kyivska-oblast/",
        )
        with patch.object(
            self.manager,
            "_get_session",
            return_value=Mock(get=Mock(return_value=response)),
        ):
            result = self.manager._fetch("egrafik", target, NOW)
        self.assertEqual(result.fetch_status, FetchStatus.INCOMPLETE)
        self.assertEqual(result.error_code, "redirect_target_mismatch")

    def test_operatorless_e_grafik_schedule_is_rejected_by_manager(self) -> None:
        target = self.manager._target("harkivska-oblast", 1, 1, "egrafik")
        html = (
            Path(__file__).parent / "fixtures" / "egrafik.html"
        ).read_text(encoding="utf-8").replace(
            "Черкаській області", "Харківській області"
        )
        response = Mock(
            status_code=200,
            headers={"Content-Type": "text/html"},
            text=html,
            url=target.source_url,
        )
        with patch.object(
            self.manager,
            "_get_session",
            return_value=Mock(get=Mock(return_value=response)),
        ):
            result = self.manager._fetch("egrafik", target, NOW)
        self.assertEqual(result.fetch_status, FetchStatus.INCOMPLETE)
        self.assertEqual(result.error_code, "source_context_mismatch")

    def test_manager_accepts_context_bound_bezsvitla_fixture(self) -> None:
        target = self.manager._target("cherkaska-oblast", 4, 2, "bezsvitla")
        html = (
            Path(__file__).parent / "fixtures" / "bezsvitla.html"
        ).read_text(encoding="utf-8")
        response = Mock(
            status_code=200,
            headers={"Content-Type": "text/html"},
            text=html,
            url=target.source_url,
        )
        with patch.object(
            self.manager,
            "_get_session",
            return_value=Mock(get=Mock(return_value=response)),
        ):
            result = self.manager._fetch("bezsvitla", target, NOW)
        self.assertEqual(result.fetch_status, FetchStatus.SUCCESS)
        self.assertEqual(result.operator_id, "cherkasyoblenergo")
        self.assertEqual(result.queue_name, "4.2")


class ParserCoverageAndConfigTests(unittest.TestCase):
    def test_coverage_matrix_is_24_by_five_and_only_claims_verified_mappings(self) -> None:
        matrix = region_source_matrix()
        self.assertEqual(len(matrix), 24)
        self.assertTrue(all(len(item["sources"]) == 5 for item in matrix))
        by_slug = {item["region_slug"]: item["sources"] for item in matrix}
        self.assertEqual(
            {
                source
                for source, data in by_slug["cherkaska-oblast"].items()
                if source != "alerts_org"
                and data["status"] in {
                    "supported", "verified", "partial", "unavailable", "unknown", "blocked"
                }
            },
            {"egrafik", "mapasvitla", "alerts_energy", "bezsvitla"},
        )
        self.assertEqual(
            by_slug["cherkaska-oblast"]["egrafik"]["status"], "partial"
        )
        self.assertEqual(
            by_slug["cherkaska-oblast"]["egrafik"]["live_verified_queues"], ()
        )
        self.assertEqual(
            by_slug["cherkaska-oblast"]["bezsvitla"]["status"], "supported"
        )
        self.assertEqual(
            by_slug["cherkaska-oblast"]["bezsvitla"]["live_verified_queues"],
            tuple(f"{queue}.{subqueue}" for queue in range(1, 7) for subqueue in (1, 2)),
        )
        self.assertEqual(
            by_slug["harkivska-oblast"]["egrafik"]["status"], "partial"
        )
        self.assertEqual(
            by_slug["cherkaska-oblast"]["alerts_energy"]["queues"], ("4.2",)
        )
        self.assertEqual(
            by_slug["cherkaska-oblast"]["alerts_energy"]["status"], "blocked"
        )
        self.assertEqual(
            by_slug["cherkaska-oblast"]["mapasvitla"]["live_verified_queues"],
            tuple(
                json.loads(
                    (Path(__file__).parent / "fixtures" / "mapasvitla_routes.json")
                    .read_text(encoding="utf-8")
                )["regions"]["cherkaska-oblast"]["queues"]
            ),
        )
        self.assertEqual(
            by_slug["chernigivska-oblast"]["mapasvitla"]["status"], "supported"
        )
        self.assertEqual(
            by_slug["chernivetcka-oblast"]["mapasvitla"]["status"], "unsupported"
        )
        self.assertEqual(
            by_slug["chernivetcka-oblast"]["mapasvitla"]["queues"], ()
        )
        self.assertEqual(
            by_slug["vinnytcka-oblast"]["bezsvitla"]["status"], "unsupported"
        )
        self.assertEqual(
            by_slug["vinnytcka-oblast"]["bezsvitla"]["operator_id"], None
        )
        self.assertEqual(
            by_slug["dnipropetrovska-oblast"]["egrafik"]["status"], "unsupported"
        )
        self.assertTrue(all(
            data["status"] == "blocked"
            for data in (sources["alerts_org"] for sources in by_slug.values())
        ))
        self.assertIn("4.1", by_slug["cherkaska-oblast"]["egrafik"]["queues"])
        self.assertIn("4.2", by_slug["cherkaska-oblast"]["egrafik"]["queues"])

    def test_route_fixtures_match_exact_e_grafik_mappings(self) -> None:
        fixture_path = Path(__file__).parent / "fixtures" / "egrafik_routes.json"
        routes = json.loads(fixture_path.read_text(encoding="utf-8"))["regions"]
        with ParserManager() as manager:
            for region, entry in routes.items():
                for queue_name in entry["queues"]:
                    with self.subTest(region=region, queue=queue_name):
                        queue, subqueue = map(int, queue_name.split("."))
                        target = manager._target(region, queue, subqueue, "egrafik")
                        self.assertEqual(
                            target.source_url,
                            f"https://e-grafik.pp.ua/grafik/{entry['source_region']}/",
                        )
                        self.assertEqual(target.operator_id, entry["operator_id"])
                        self.assertEqual(target.region_marker, entry["region_marker"])
            self.assertIsNone(
                manager._target("sumska-oblast", 1, 1, "egrafik").operator_id
            )
            with self.assertRaises(ValueError):
                manager._target("hmelnitcka-oblast", 4, 2, "egrafik")

    def test_route_fixtures_match_exact_mapasvitla_mappings(self) -> None:
        fixture_path = Path(__file__).parent / "fixtures" / "mapasvitla_routes.json"
        routes = json.loads(fixture_path.read_text(encoding="utf-8"))["regions"]
        with ParserManager() as manager:
            for region, entry in routes.items():
                for queue_name in entry["queues"]:
                    with self.subTest(region=region, queue=queue_name):
                        queue, subqueue = map(int, queue_name.split("."))
                        target = manager._target(region, queue, subqueue, "mapasvitla")
                        self.assertEqual(
                            target.source_url,
                            "https://mapasvitla.com.ua/"
                            f"{entry['source_region']}/{entry['operator_id']}/{queue_name}",
                        )
                        self.assertEqual(target.operator_id, entry["operator_id"])
            self.assertEqual(
                routes["chernivetcka-oblast"]["plain_queue_ids"],
                [str(queue) for queue in range(1, 13)],
            )
            with self.assertRaises(ValueError):
                manager._target("chernivetcka-oblast", 1, 1, "mapasvitla")
            for source in ("egrafik", "mapasvitla"):
                with self.subTest(source=source):
                    with self.assertRaises(ValueError):
                        manager._target("dnipropetrovska-oblast", 1, 1, source)

    def test_city_coverage_is_separate_from_oblast_coverage(self) -> None:
        matrix = city_source_matrix()
        self.assertEqual([item["region_slug"] for item in matrix], ["kyiv"])
        sources = matrix[0]["sources"]
        self.assertEqual(sources["egrafik"]["status"], "partial")
        self.assertEqual(sources["mapasvitla"]["status"], "supported")
        self.assertEqual(sources["egrafik"]["queues"][:3], ("1.1", "2.1", "3.1"))
        self.assertEqual(sources["mapasvitla"]["operator_id"], "dtek-kem")
        self.assertEqual(
            sources["mapasvitla"]["live_verified_queues"],
            tuple(
                json.loads(
                    (Path(__file__).parent / "fixtures" / "mapasvitla_routes.json")
                    .read_text(encoding="utf-8")
                )["regions"]["kyiv"]["queues"]
            ),
        )
        self.assertNotIn("1.2", sources["mapasvitla"]["queues"])

    def test_config_exposes_failback_and_source_probe_intervals(self) -> None:
        config = load_parser_config(self.config_path_for_production())
        self.assertEqual(config.failback_success_threshold, 3)
        self.assertEqual(config.recovery_cooldown_seconds, 60)
        self.assertEqual(config.parsers["alerts_org"]["priority"], 5)
        self.assertGreater(config.parsers["alerts_energy"]["check_interval_seconds"], 0)

    @staticmethod
    def config_path_for_production() -> Path:
        return Path(__file__).resolve().parents[1] / "config" / "parsers.json"

    def test_invalid_failback_configuration_falls_back_to_safe_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "parsers.json"
            path.write_text(json.dumps({
                "enabled": True,
                "default_source": "egrafik",
                "failback_success_threshold": 0,
            }), encoding="utf-8")
            config = load_parser_config(path)
        self.assertEqual(config.failback_success_threshold, 3)


if __name__ == "__main__":
    unittest.main()
