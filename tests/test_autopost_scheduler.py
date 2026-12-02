from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from bot.autopost_scheduler import AutopostScheduler
from db.models import AUTOPOST_REGION_PROFILES
from services.autopost import CoverageUnavailableError


class SchedulerDatabase:
    def __init__(self) -> None:
        self.recovery_calls = 0
        self.config_list_calls = 0

    async def recover_expired_autopost_messages(self):
        self.recovery_calls += 1

    async def list_autopost_configs(self, *, enabled_only=False):
        self.config_list_calls += 1
        return []

    async def list_dispatchable_autopost_publications(self):
        return []


class AutopostSchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_is_idempotent_and_stop_cancels_worker(self):
        db = SchedulerDatabase()
        scheduler = AutopostScheduler(
            bot=object(),  # type: ignore[arg-type]
            db=db,  # type: ignore[arg-type]
            parser=object(),  # type: ignore[arg-type]
            interval_seconds=60,
        )
        await scheduler.start()
        task = scheduler._task
        await scheduler.start()
        self.assertIs(scheduler._task, task)
        await asyncio.sleep(0)
        await scheduler.stop()
        self.assertIsNone(scheduler._task)
        self.assertEqual(db.recovery_calls, 0)
        self.assertGreaterEqual(db.config_list_calls, 1)

    async def test_live_requires_approved_coverage_and_is_cleared_on_stop(self):
        db = SchedulerDatabase()
        scheduler = AutopostScheduler(
            bot=object(),  # type: ignore[arg-type]
            db=db,  # type: ignore[arg-type]
            parser=object(),  # type: ignore[arg-type]
        )
        with self.assertRaises(CoverageUnavailableError):
            scheduler.authorize_live()

        with patch.dict(
            AUTOPOST_REGION_PROFILES,
            {"test-region": frozenset({(1, 1)})},
            clear=True,
        ):
            scheduler.authorize_live()
            self.assertEqual(scheduler.mode, "live")
            await scheduler.start()
            self.assertEqual(scheduler.mode, "dry-run")
            await scheduler.stop()
        self.assertEqual(scheduler.mode, "dry-run")

    async def test_dry_run_uses_preview_without_production_recovery(self):
        config = type(
            "Config",
            (),
            {"id": 9, "region_slug": "test-region", "channel_username": "@testchannel"},
        )()
        db = SchedulerDatabase()
        list_configs = AsyncMock(return_value=[config])
        db.list_autopost_configs = list_configs
        scheduler = AutopostScheduler(
            bot=object(),  # type: ignore[arg-type]
            db=db,  # type: ignore[arg-type]
            parser=object(),  # type: ignore[arg-type]
        )
        preview_result = type(
            "PreviewResult",
            (),
            {
                "status": "BLOCKED",
                "daily_eligible": None,
                "change_eligible": None,
                "blockers": (),
            },
        )()

        with patch(
            "services.autopost_preview.AutopostPreviewService"
        ) as preview_factory:
            preview_factory.return_value.preview_config = AsyncMock(
                return_value=preview_result
            )
            result = await scheduler.run_dry_run()

        self.assertEqual(result, [(config, preview_result)])
        self.assertEqual(db.recovery_calls, 0)
        list_configs.assert_awaited_once_with(enabled_only=True)
        preview_factory.return_value.preview_config.assert_awaited_once_with(
            "test-region",
            config_id=9,
            now=None,
        )


if __name__ == "__main__":
    unittest.main()
