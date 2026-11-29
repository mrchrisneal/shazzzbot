"""Debounced UPS power transitions for the optional Events section."""
from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from .panel import CRITICAL, FINE, WARNING
from .sysimage import ups_load
from .tasktimes import elapsed
from .ups import Reading

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger("shazzzbot")
HOLD = 2
WORDS = {"online": "back on mains power", "battery": "on battery", "low battery": "on battery, low battery",
         "shutdown": "forced shutdown started"}


def state(reading: Reading) -> str | None:
    flags = set(reading.status)
    if "FSD" in flags:
        return "shutdown"
    if "OB" in flags:
        return "low battery" if "LB" in flags else "battery"
    return "online" if "OL" in flags else None


def line(name: str, reading: Reading) -> str:
    facts = [f"{reading.charge:.0f}%" if reading.charge is not None else "",
             f"{elapsed(reading.runtime)} left" if reading.runtime is not None else "", ups_load(reading)]
    detail = ", ".join(filter(None, facts))
    return f"UPS: {WORDS[name]}" + (f" -- {detail}" if detail else "")


class Watch:
    def __init__(self) -> None:
        self.seen: str | None = None
        self.pending: str | None = None
        self.count = 0

    def observe(self, bot: Bot, reading: Reading | None) -> None:
        """Record one read; a new state must hold for HOLD reads in a row before it is accepted."""
        name = state(reading) if reading else None
        if reading is None or name is None or name == self.seen:
            self.pending, self.count = None, 0
        else:
            self.count = self.count + 1 if name == self.pending else 1
            self.pending = name
            if self.count >= HOLD:
                self._accept(bot, name, reading)

    def _accept(self, bot: Bot, name: str, reading: Reading) -> None:
        first, self.seen, self.pending, self.count = self.seen is None, name, None, 0
        log.info("UPS power state is now %s", name)
        if not (first and name == "online") and bot.cfg.events_enabled:
            level = FINE if name == "online" else WARNING if name == "battery" else CRITICAL
            bot.events.add(time.time(), level, bot.maintenance_mark() + line(name, reading))
