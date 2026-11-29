"""Debounced task transitions for the optional Events section."""
from __future__ import annotations

import logging
import math
import time
from typing import TYPE_CHECKING

from .panel import FINE, plain
from .tasktimes import elapsed

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger("shazzzbot")
HOLD = 2
MIN_GAP = 20.0


class Watch:
    def __init__(self) -> None:
        self.seen: dict[str, frozenset[str]] = {}  # accepted running names per source
        self.pending: dict[tuple[str, str], tuple[int, float]] = {}  # (source, name) -> (count, first time)
        self.started: dict[tuple[str, str], float] = {}  # starts observed by this process
        self.last: dict[str, float] = {}

    def observe(self, bot: Bot, running: dict[str, frozenset[str] | None], now: float) -> None:
        """Count one observation per known source; unknown sources (None) keep their state untouched."""
        for source, names in running.items():
            if names is None or now - self.last.get(source, -math.inf) < MIN_GAP:
                continue
            self.last[source] = now
            if source not in self.seen:
                self.seen[source] = names
                continue
            changed = names ^ self.seen[source]
            for key in [k for k in self.pending if k[0] == source and k[1] not in changed]:
                del self.pending[key]
            for name in sorted(changed):
                count, first = self.pending.get((source, name), (0, now))
                if count + 1 < HOLD:
                    self.pending[(source, name)] = (count + 1, first)
                else:
                    self.pending.pop((source, name), None)
                    self._accept(bot, source, name, name in names, first)

    def _accept(self, bot: Bot, source: str, name: str, running: bool, at: float) -> None:
        key, label = (source, name), plain(name, 80)
        if running:
            self.seen[source] |= {name}
            self.started[key] = at
            text = f"Task started: {name}"
        else:
            self.seen[source] -= {name}
            began = self.started.pop(key, None)
            ran = f" (ran about {elapsed(at - began)})" if began is not None else ""
            text = f"Task finished: {name}{ran}"
        log.info("task %s %s", label, "started" if running else "finished")
        if bot.cfg.events_enabled:
            bot.events.add(time.time(), FINE, bot.maintenance_mark() + text)
