"""Collector switches and the latest completed observations."""
from __future__ import annotations

import logging
import math
import re
import time
from dataclasses import dataclass

from .schema import COLLECTORS

LOGGERS = {name: "shazzzbot." + ("releases" if name == "release" else name) for name in COLLECTORS}


@dataclass(frozen=True)
class Run:
    at: float
    seconds: float
    error: str | None


class Runs:
    def __init__(self, disabled: list[str] | tuple[str, ...] = ()) -> None:
        self.disabled = frozenset(disabled)
        self.latest: dict[str, Run] = {}

    def on(self, name: str) -> bool:
        return name in COLLECTORS and name not in self.disabled

    def done(self, name: str, started: float, error: str | None = None) -> None:
        base = "forges" if re.fullmatch(r"forges [1-3]", name) else name
        if not self.on(base):
            return
        seconds = time.monotonic() - started
        seconds = max(0.0, seconds) if math.isfinite(seconds) else 0.0
        safe = error if error is None or re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,47}", error) else "failed"
        run = Run(time.time(), seconds, safe)
        self.latest[name] = run
        if name != base:
            children = [value for key, value in self.latest.items() if key.startswith("forges ")]
            self.latest[base] = Run(run.at, sum(value.seconds for value in children),
                                    next((value.error for value in children if value.error), None))
        logging.getLogger(LOGGERS[base]).debug("collector %s %.2fs %s", name, seconds, safe or "ok")
