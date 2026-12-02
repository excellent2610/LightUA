from __future__ import annotations

import asyncio
import unittest
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import patch

from db.database import Database
from db.models import AUTOPOST_REGION_PROFILES, AutopostPublicationMessage
from services.autopost import AutopostError, AutopostService


@dataclass
class PartState:
    id: int
    text: str
    status: str = "queued"
    message_id: int | None = None
    lease_owner: str | None = None


class DeliveryDatabase:
    def __init__(self, count: int, *, fail_sent_commit: bool = False) -> None:
        self.parts = [PartState(i + 1, f"saved text {i + 1}") for i in range(count)]
        self.lock = asyncio.Lock()
        self.fail_sent_commit = fail_sent_commit

    async def claim_next_autopost_message(self, publication_id, *, lease_owner, lease_seconds=180):
        async with self.lock:
            for index, part in enumerate(self.parts):
                if part.status in {"unknown", "failed"}:
                    return None
                if part.status != "queued":
                    continue
                if any(previous.status != "sent" for previous in self.parts[:index]):
                    return None
                part.status = "processing"
                part.lease_owner = lease_owner
                return (
                    AutopostPublicationMessage(
                        id=part.id,
                        publication_id=publication_id,
                        part_index=index,
                        text=part.text,
                        entities_json="[]",
                        status="processing",
                        attempt_count=1,
                        lease_owner=lease_owner,
                    ),
                    -100123,
                )
        return None

    async def finish_autopost_message(
        self,
        *,
        message_id,
        lease_owner,
        status,
        telegram_message_id=None,
        error=None,
        retry_after_seconds=0,
    ):
        async with self.lock:
            part = self.parts[message_id - 1]
            if self.fail_sent_commit and status == "sent":
                raise RuntimeError("simulated commit failure")
            if part.status != "processing" or part.lease_owner != lease_owner:
                return False
            part.status = status
            part.message_id = telegram_message_id
            part.lease_owner = None
            return True

    async def recover_expired_autopost_messages(self):
        for part in self.parts:
            if part.status == "processing":
                part.status = "unknown"
                part.lease_owner = None
        return 0


class FakeBot:
    def __init__(self, *, failure_on_call: int | None = None) -> None:
        self.calls: list[tuple[int, str]] = []
        self.failure_on_call = failure_on_call

    async def send_message(self, *, chat_id, text, entities):
        self.calls.append((chat_id, text))
        if len(self.calls) == self.failure_on_call:
            raise TimeoutError("response lost after send")
        await asyncio.sleep(0)
        return SimpleNamespace(message_id=1000 + len(self.calls))


class AutopostDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.coverage_patch = patch.dict(
            AUTOPOST_REGION_PROFILES,
            {"test-region": frozenset({(1, 1)})},
            clear=True,
        )
        self.coverage_patch.start()
        self.addCleanup(self.coverage_patch.stop)

    @staticmethod
    def make_service(bot, db, *, worker_id=None):
        service = AutopostService(
            bot=bot,
            db=db,
            parser=object(),
            worker_id=worker_id,
        )  # type: ignore[arg-type]
        service.authorize_live()
        return service

    async def test_timeout_marks_unknown_and_blocks_later_parts_and_restart(self):
        db = DeliveryDatabase(3)
        bot = FakeBot(failure_on_call=2)
        service = self.make_service(bot, db)

        await service.process_publication(1)

        self.assertEqual([part.status for part in db.parts], ["sent", "unknown", "queued"])
        self.assertEqual(len(bot.calls), 2)
        self.assertEqual(bot.calls[0][1], "saved text 1")
        self.assertEqual(bot.calls[1][1], "saved text 2")
        await self.make_service(bot, db).process_publication(1)
        self.assertEqual(len(bot.calls), 2)

    async def test_delivery_is_rejected_without_explicit_live_authorization(self):
        db = DeliveryDatabase(1)
        bot = FakeBot()
        service = AutopostService(
            bot=bot,
            db=db,
            parser=object(),
        )  # type: ignore[arg-type]

        with self.assertRaises(AutopostError):
            await service.process_publication(1)

        self.assertEqual(bot.calls, [])
        self.assertEqual(db.parts[0].status, "queued")

    async def test_commit_failure_after_send_becomes_unknown_after_recovery(self):
        db = DeliveryDatabase(1, fail_sent_commit=True)
        bot = FakeBot()
        service = self.make_service(bot, db)

        with patch("services.autopost.logger.exception"):
            await service.process_publication(1)
        self.assertEqual(len(bot.calls), 1)
        self.assertEqual(db.parts[0].status, "processing")

        await db.recover_expired_autopost_messages()
        await self.make_service(bot, db).process_publication(1)
        self.assertEqual(db.parts[0].status, "unknown")
        self.assertEqual(len(bot.calls), 1)

    async def test_two_workers_do_not_claim_the_same_part(self):
        db = DeliveryDatabase(2)
        bot = FakeBot()
        first = self.make_service(bot, db, worker_id="worker-1")
        second = self.make_service(bot, db, worker_id="worker-2")

        await asyncio.gather(
            first.process_publication(1),
            second.process_publication(1),
        )

        self.assertEqual([part.status for part in db.parts], ["sent", "sent"])
        self.assertEqual(len(bot.calls), 2)
        self.assertEqual(len({text for _, text in bot.calls}), 2)

    async def test_dispatch_query_excludes_publications_from_past_schedule_dates(self):
        database = Database("unused")
        with patch.object(Database, "_fetchall", return_value=[]) as fetchall:
            await database.list_dispatchable_autopost_publications()

        query = fetchall.await_args.args[0]
        self.assertIn("p.schedule_date =", query)
        self.assertIn("NOW() AT TIME ZONE 'Europe/Kyiv'", query)


if __name__ == "__main__":
    unittest.main()
