import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from shazzzbot import rateevents
from shazzzbot.outbox import Outbox


@pytest.mark.parametrize("kind,notice", [("UPS power", "power"), ("Task", "task"),
                                        ("Maintenance", "maintenance"), ("private unknown", "other")])
def test_outbox_records_only_closed_notice_labels_and_resets_its_context(kind, notice):
    outbox = Outbox(kind)
    outbox.add("private name", "private content")
    captured = []

    async def audit(user, text):
        captured.append(rateevents.current().activity)
        return True

    asyncio.run(outbox._deliver(SimpleNamespace(audit=audit), SimpleNamespace(id=1)))
    assert captured[0].kind == "notice" and captured[0].notice == notice
    assert "private" not in str(captured[0]) and rateevents.current().history is None


def test_outbox_does_not_swallow_errors_or_change_the_existing_failure_message(caplog):
    outbox = Outbox("Task")
    outbox.add("test", "private content")
    bot = SimpleNamespace(audit=AsyncMock(side_effect=OSError("private exception")))
    asyncio.run(outbox._deliver(bot, SimpleNamespace(id=1)))
    assert "Task notice (test) was not posted: OSError" in caplog.text
    assert "private" not in caplog.text and rateevents.current().history is None


def test_full_queue_discards_only_the_oldest_notice(caplog):
    outbox = Outbox("Task")
    for number in range(6):
        outbox.add(str(number), f"notice {number}")
    assert [name for name, _ in outbox.queue] == [str(number) for number in range(1, 6)]
    assert "Task notice dropped, queue full: 0" in caplog.text


def test_pump_admits_one_delivery_and_close_cancels_a_blocked_send():
    async def go():
        outbox = Outbox("Task")
        outbox.add("one", "notice")
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def audit(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        bot = SimpleNamespace(is_ready=lambda: True, user=SimpleNamespace(id=1), audit=audit)
        outbox.pump(bot)
        task = outbox.task
        outbox.pump(bot)
        assert outbox.task is task
        await entered.wait()
        await outbox.close()
        assert cancelled.is_set() and task.cancelled()

    asyncio.run(go())
