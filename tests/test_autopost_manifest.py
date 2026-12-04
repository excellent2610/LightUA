from __future__ import annotations

import asyncio
import json
import unittest
from datetime import date, datetime
from zoneinfo import ZoneInfo

from autopost.coverage import manifest_integrity_issues, validate_coverage
from autopost.generator import generate_post
from autopost.manifest import (
    COVERAGE_MANIFEST_VERIFIED,
    MANIFEST_VERSION,
    OPERATOR_ID,
    REGION_SLUG,
    SOURCE_PAGE_URL,
    VALID_FROM,
    VALID_UNTIL,
    manifest_groups,
)
from autopost.models import ScheduleInterval, ScheduleSnapshot
from autopost.reader import ReadOnlySnapshotReader
from parsing.coverage import SOURCE_REGION_TARGETS
from parsing.manager import ParserManager


_CHECKED_AT = datetime(2026, 12, 4, 12, 0, tzinfo=ZoneInfo("Europe/Kyiv"))
_EXPECTED_DOCUMENTS = {
    "1.1": "30a2df3e-5bc0-425e-b6f2-fa497bad54e9",
    "1.2": "4a3858af-8bb2-420a-a857-7bc1751ef1ae",
    "2.1": "a3679955-4545-4721-9cd6-282fe3ddefb6",
    "2.2": "7935eb4b-1a31-41d3-adfa-b901a5b2ddc2",
    "3.1": "d585ac05-a11b-4404-a9e3-415b77771018",
    "3.2": "70d213bb-6275-41e9-bf50-d5262a6624eb",
    "4.1": "affa2da7-4a50-49eb-b5ea-8bebbe7962e7",
    "4.2": "2e0a34c5-ac70-43f2-905e-d4e36e614314",
    "5.1": "7913d93e-b04a-42ea-8bcb-866b3abed6bb",
    "5.2": "8d245972-8b36-47f4-94ae-1b8a3c92acd1",
    "6.1": "2c166b66-b814-45a8-99bb-9509b04cf96c",
    "6.2": "17fe67d1-9c99-4d0f-8325-7d5654e7d805",
}
_EXPECTED_SUBUNIT_COUNTS = {
    "1.1": 12, "1.2": 8, "2.1": 12, "2.2": 10,
    "3.1": 12, "3.2": 10, "4.1": 12, "4.2": 10,
    "5.1": 12, "5.2": 10, "6.1": 12, "6.2": 10,
}


def _snapshot(queue: int, subqueue: int, **changes) -> ScheduleSnapshot:
    values = {
        "region_slug": REGION_SLUG,
        "region_name": "Черкаська область",
        "operator_id": None,
        "queue": queue,
        "subqueue": subqueue,
        "schedule_json": '{"intervals":[["00:00","24:00","on"]]}',
        "logical_date": date(2026, 12, 4),
        "observed_date": date(2026, 12, 4),
        "source_schedule_date": date(2026, 12, 4),
        "updated_at": _CHECKED_AT,
        "candidate_json": None,
        "candidate_count": 0,
        "intervals": (ScheduleInterval(0, 1440, "on"),),
    }
    values.update(changes)
    return ScheduleSnapshot(**values)


def _all_snapshots() -> tuple[ScheduleSnapshot, ...]:
    return tuple(
        _snapshot(queue, subqueue)
        for queue in range(1, 7)
        for subqueue in (1, 2)
    )


class _ReaderTransaction:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        self.connection.in_transaction = True
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        self.connection.in_transaction = False


class _ReaderConnection:
    def __init__(self):
        self.in_transaction = False
        self.read_only = False
        self.query = None

    def transaction(self):
        return _ReaderTransaction(self)

    async def execute(self, query):
        self.read_only = query.strip().upper() == "SET TRANSACTION READ ONLY"

    async def fetch(self, query, region_slugs):
        self.query = query
        if not self.in_transaction or not self.read_only or not query.lstrip().upper().startswith("SELECT"):
            raise AssertionError("Reader must issue SELECT inside a READ ONLY transaction")
        return [
            {
                "region_slug": group.region_slug,
                "queue": group.queue,
                "subqueue": group.subqueue,
                "schedule_json": json.dumps({"intervals": [["00:00", "24:00", "on"]]}),
                "updated_at": _CHECKED_AT,
                "logical_date": date(2026, 12, 4),
                "observed_date": date(2026, 12, 4),
                "source_schedule_date": date(2026, 12, 4),
                "candidate_json": None,
                "candidate_count": 0,
            }
            for group in manifest_groups()
            if group.region_slug in region_slugs
        ]


class _ReaderAcquire:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, exc_type, exc_value, traceback):
        return False


class _ReaderPool:
    def __init__(self, connection):
        self.connection = connection

    def acquire(self):
        return _ReaderAcquire(self.connection)


class CherkasyManifestTests(unittest.TestCase):
    def test_all_twelve_official_pdf_sources_and_subunits_are_catalogued(self):
        groups = manifest_groups()
        self.assertEqual(len(groups), 12)
        self.assertEqual(
            {f"{group.queue}.{group.subqueue}": group.document_id for group in groups},
            _EXPECTED_DOCUMENTS,
        )
        self.assertEqual(
            {f"{group.queue}.{group.subqueue}": len(group.official_subunits) for group in groups},
            _EXPECTED_SUBUNIT_COUNTS,
        )
        for group in groups:
            with self.subTest(group=group.stable_id):
                self.assertEqual(group.stable_id, f"{REGION_SLUG}:{group.queue}.{group.subqueue}")
                self.assertEqual(group.region_slug, REGION_SLUG)
                self.assertEqual(group.operator_id, OPERATOR_ID)
                self.assertEqual(group.confirmation_source, SOURCE_PAGE_URL)
                self.assertEqual(group.catalog_version, MANIFEST_VERSION)
                self.assertEqual(group.valid_from, VALID_FROM)
                self.assertEqual(group.valid_until, VALID_UNTIL)
                self.assertEqual(
                    group.document_url,
                    "https://www.cherkasyoblenergo.com/cherkasyoblenergo/"
                    f"uploads/pages/files/{group.document_id}.pdf",
                )
                roman = "І" if group.subqueue == 1 else "ІІ"
                self.assertEqual(
                    group.document_title,
                    f"{group.queue} черга, {roman} підчерга графіку погодинних "
                    "відключень з 1 жовтня 2026 по 1 квітня 2027",
                )
                self.assertEqual(len(group.official_subunits), len(set(group.official_subunits)))

    def test_manifest_groups_match_parser_routes_and_operator(self):
        expected = {f"{group.queue}.{group.subqueue}" for group in manifest_groups()}
        targets = SOURCE_REGION_TARGETS[REGION_SLUG]
        for source_id in ("egrafik", "mapasvitla", "bezsvitla"):
            with self.subTest(source=source_id):
                self.assertEqual(set(targets[source_id]["queues"]), expected)
        self.assertEqual(targets["mapasvitla"]["operator_id"], OPERATOR_ID)
        self.assertIn("4.2", targets["alerts_energy"]["queues"])

        manager = ParserManager()
        try:
            self.assertEqual(
                set(manager.supported_profiles(REGION_SLUG)),
                {
                    (group.queue, group.subqueue)
                    for group in manifest_groups()
                },
            )
        finally:
            manager.close()

    def test_read_only_reader_returns_exact_twelve_internal_group_slugs(self):
        async def scenario():
            connection = _ReaderConnection()
            reader = ReadOnlySnapshotReader(
                "postgresql://shared-database",
                pool=_ReaderPool(connection),
            )
            snapshots = await reader.read_snapshots(region_slugs=(REGION_SLUG,))
            return snapshots, connection

        snapshots, connection = asyncio.run(scenario())
        expected = {
            f"{REGION_SLUG}:{group.queue}.{group.subqueue}"
            for group in manifest_groups()
        }
        actual = {
            f"{snapshot.region_slug}:{snapshot.queue}.{snapshot.subqueue}"
            for snapshot in snapshots
        }
        self.assertEqual(actual, expected)
        self.assertEqual(len(snapshots), 12)
        self.assertTrue(all(snapshot.operator_id is None for snapshot in snapshots))
        self.assertTrue(connection.read_only)
        self.assertTrue(connection.query.lstrip().upper().startswith("SELECT"))

    def test_document_period_is_valid_only_within_the_published_window(self):
        self.assertEqual(
            manifest_integrity_issues(_CHECKED_AT),
            (),
        )
        before = manifest_integrity_issues(
            datetime(2026, 9, 30, 23, 59, tzinfo=ZoneInfo("Europe/Kyiv"))
        )
        after = manifest_integrity_issues(
            datetime(2027, 4, 2, 0, 0, tzinfo=ZoneInfo("Europe/Kyiv"))
        )
        self.assertIn("COVERAGE_DOCUMENT_PERIOD_EXPIRED", {issue.code for issue in before})
        self.assertIn("COVERAGE_DOCUMENT_PERIOD_EXPIRED", {issue.code for issue in after})
        self.assertNotIn(
            "COVERAGE_DOCUMENT_PERIOD_EXPIRED",
            {issue.code for issue in manifest_integrity_issues(
                datetime(2027, 4, 1, 0, 0, tzinfo=ZoneInfo("Europe/Kyiv"))
            )},
        )

    def test_exact_twelve_groups_allow_cherkasy_preview_coverage(self):
        result = validate_coverage(
            _all_snapshots(),
            checked_at=_CHECKED_AT,
            manifest_verified=COVERAGE_MANIFEST_VERIFIED,
            region_slugs=(REGION_SLUG,),
        )
        self.assertTrue(result.ok, [issue.code for issue in result.issues])

        preview = generate_post(
            _all_snapshots(),
            checked_at=_CHECKED_AT,
            manifest_verified=COVERAGE_MANIFEST_VERIFIED,
            region_slugs=(REGION_SLUG,),
        )
        self.assertTrue(preview.ok, [issue.code for issue in preview.issues])
        self.assertIn("Черкаська область", preview.text or "")

    def test_missing_unknown_duplicate_and_wrong_slug_groups_are_reported(self):
        all_snapshots = _all_snapshots()
        selection = (REGION_SLUG,)

        missing = validate_coverage(
            all_snapshots[:-1],
            checked_at=_CHECKED_AT,
            region_slugs=selection,
        )
        self.assertIn("COVERAGE_MISSING_GROUPS", {issue.code for issue in missing.issues})
        self.assertEqual(
            [issue.group_id for issue in missing.issues if issue.code == "COVERAGE_MISSING_GROUPS"],
            [f"{REGION_SLUG}:6.2"],
        )

        unknown = validate_coverage(
            (*all_snapshots, _snapshot(7, 1)),
            checked_at=_CHECKED_AT,
            region_slugs=selection,
        )
        self.assertIn("COVERAGE_UNKNOWN_GROUP", {issue.code for issue in unknown.issues})
        self.assertIn(
            f"{REGION_SLUG}:7.1",
            {issue.group_id for issue in unknown.issues if issue.code == "COVERAGE_UNKNOWN_GROUP"},
        )

        duplicate = validate_coverage(
            (*all_snapshots, all_snapshots[0]),
            checked_at=_CHECKED_AT,
            region_slugs=selection,
        )
        self.assertIn("DUPLICATE_GROUP", {issue.code for issue in duplicate.issues})

        wrong_slug = validate_coverage(
            (*all_snapshots[:-1], _snapshot(6, 2, region_slug="cherkaska")),
            checked_at=_CHECKED_AT,
            region_slugs=selection,
        )
        self.assertIn("COVERAGE_UNKNOWN_GROUP", {issue.code for issue in wrong_slug.issues})
        self.assertIn("COVERAGE_MISSING_GROUPS", {issue.code for issue in wrong_slug.issues})

    def test_global_coverage_requires_an_explicit_verified_region(self):
        result = validate_coverage(
            _all_snapshots(),
            checked_at=_CHECKED_AT,
            manifest_verified=COVERAGE_MANIFEST_VERIFIED,
        )
        self.assertFalse(result.ok)
        self.assertIn(
            "COVERAGE_REGION_SELECTION_REQUIRED",
            {issue.code for issue in result.issues},
        )


if __name__ == "__main__":
    unittest.main()
