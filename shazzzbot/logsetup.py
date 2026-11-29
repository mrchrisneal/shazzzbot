"""Apply log_level from config.toml. Debug covers only Shazzzbot's own loggers and turns off after debug_hours."""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from .collectors import LOGGERS

log = logging.getLogger("shazzzbot")
LEVELS = ("debug", "info", "warning", "error")


def configure(level: str, hours: int, timer: Callable[..., threading.Timer] = threading.Timer, *,
              overrides: dict[str, str] | None = None) -> None:
    value = logging.getLevelNamesMapping()[level.upper()]
    root = max(value, logging.INFO)
    logging.getLogger().setLevel(root)
    # delivery.py learns Discord cooldowns from discord.http WARNING records, so never filter those out.
    logging.getLogger("discord.http").setLevel(min(root, logging.WARNING))
    log.setLevel(value)
    for name in LOGGERS.values():
        logging.getLogger(name).setLevel(logging.NOTSET)
    for name, override in (overrides or {}).items():
        logging.getLogger(LOGGERS[name]).setLevel(override.upper())
    if value != logging.DEBUG and "debug" not in (overrides or {}).values():
        return
    if not hours:
        log.info("debug logging is on with no time limit")
        return
    t = timer(hours * 3600, off, (hours,))
    t.daemon = True
    t.start()
    log.info("debug logging is on for %d hours", hours)


def off(hours: int) -> None:
    if log.level == logging.DEBUG:
        log.setLevel(logging.INFO)
    for name in LOGGERS.values():
        child = logging.getLogger(name)
        if child.level == logging.DEBUG:
            child.setLevel(logging.INFO)
    log.info("debug logging turned off after %d hours", hours)
