from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from aiogram import Bot

from db.database import Database
from db.models import AutopostConfig
from parsing.alerts_parser import AlertsParser
from services.autopost import (
    AUTOPOST_INTERVAL_SECONDS,
    AutopostService,
)

if TYPE_CHECKING:
    from services.autopost_preview import PreviewResult

logger = logging.getLogger(__name__)


class AutopostScheduler:
    def __init__(
        self,
        *,
        bot: Bot,
        db: Database,
        parser: AlertsParser,
        interval_seconds: int = AUTOPOST_INTERVAL_SECONDS,
    ) -> None:
        self.service = AutopostService(bot=bot, db=db, parser=parser)
        self.interval_seconds = max(1, interval_seconds)
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self.service.disarm_live()
        self._task = asyncio.create_task(self._run(), name="autopost-scheduler")

    async def stop(self) -> None:
        self.service.disarm_live()
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    @property
    def mode(self) -> str:
        return self.service.mode

    def authorize_live(self) -> None:
        self.service.authorize_live()

    def disarm_live(self) -> None:
        self.service.disarm_live()

    async def run_dry_run(
        self,
        *,
        now=None,
    ) -> list[tuple[AutopostConfig, PreviewResult]]:
        return await self.service.run_dry_run(now=now)

    async def _run(self) -> None:
        while True:
            try:
                await self.service.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Autopost scheduler iteration failed")
            await asyncio.sleep(self.interval_seconds)
