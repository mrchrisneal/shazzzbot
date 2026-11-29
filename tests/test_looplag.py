import asyncio
import logging

import pytest

from shazzzbot import looplag


def test_stalls_are_reported_once_per_quiet_window_with_a_count(caplog):
    # (before, after) pairs; tick 0 so lag = after - before.
    times = iter([0, 0.2, 1, 3, 4, 6.5, 7, 9, 70, 72.5])

    def clock():
        try:
            return next(times)
        except StopIteration:
            raise asyncio.CancelledError from None

    caplog.set_level(logging.DEBUG, "shazzzbot.looplag")
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(looplag.watch(tick=0, stall=1, quiet=60, clock=clock))
    assert [r.getMessage() for r in caplog.records] == [
        "event loop stalled 2.0s",
        "event loop stalled 2.5s; 2 more since the last report, worst 2.5s",
    ]


def test_stop_cancels_and_awaits_the_watchdog_and_start_is_idempotent():
    async def run():
        looplag.start()
        task = looplag._task
        looplag.start()
        assert looplag._task is task and not task.done()
        await looplag.stop()
        assert task.cancelled() and looplag._task is None
        await looplag.stop()

    asyncio.run(run())


def test_stop_keeps_the_callers_own_cancellation():
    async def run():
        looplag.start()

        async def slow_to_stop():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0.01)

        looplag._task.cancel()
        looplag._task = asyncio.create_task(slow_to_stop())
        await asyncio.sleep(0)
        caller = asyncio.create_task(looplag.stop())
        await asyncio.sleep(0)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

    asyncio.run(asyncio.wait_for(run(), 5))


def test_a_task_left_on_an_earlier_event_loop_is_ignored():
    async def leave():
        looplag.start()
    asyncio.run(leave())

    async def run():
        await looplag.stop()
        looplag._task = stale
        looplag.start()
        assert looplag._task is not stale and not looplag._task.done()
        await looplag.stop()
    stale = looplag._task
    asyncio.run(run())
