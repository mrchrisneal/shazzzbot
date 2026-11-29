"""Event-loop stall watchdog: a stall long enough to miss Discord's 3 s autocomplete window gets one WARNING."""
from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Callable

log = logging.getLogger(__name__)
TICK = 0.5
STALL = 1.0
QUIET = 60.0


async def watch(tick: float = TICK, stall: float = STALL, quiet: float = QUIET,
                clock: Callable[[], float] = time.monotonic) -> None:
    reported, suppressed, worst = -math.inf, 0, 0.0
    while True:
        before = clock()
        await asyncio.sleep(tick)
        after = clock()
        lag = after - before - tick
        if lag < stall:
            continue
        if after - reported < quiet:
            suppressed, worst = suppressed + 1, max(worst, lag)
            continue
        extra = f"; {suppressed} more since the last report, worst {worst:.1f}s" if suppressed else ""
        log.warning("event loop stalled %.1fs%s", lag, extra)
        reported, suppressed, worst = after, 0, 0.0


_task: asyncio.Task | None = None


def _current() -> asyncio.Task | None:
    return _task if _task is not None and _task.get_loop() is asyncio.get_running_loop() else None


def start() -> None:
    global _task
    task = _current()
    if task is None or task.done():
        log.debug("loop stall watchdog: tick %.1fs, report at %.1fs, at most one report per %.0fs", TICK, STALL, QUIET)
        _task = asyncio.create_task(watch(), name="looplag")


async def stop() -> None:
    global _task
    task, _task = _current(), None
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
