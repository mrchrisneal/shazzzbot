"""Passive SMART values from Unraid's existing emhttp cache."""
import configparser
import logging
import os
import re
import stat
import time
from collections.abc import Iterable
from typing import Any

from .helper import smartini

LIMIT = 16 * 1024
TOTAL = 1024 * 1024
MAX_AGE = 2 * 3600
MAX_FILES = 256
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.~-]{0,127}")
ATA = {5: "realloc", 197: "pend", 198: "unc", 199: "crc"}
NVME = {"Critical Warning": "critical", "Available Spare": "spare", "Percentage Used": "used",
        "Media and Data Integrity Errors": "media"}
NUMBER = re.compile(r"(?:0x[0-9a-fA-F]{1,16}|[0-9]{1,40}|[0-9]{1,3}(?:,[0-9]{3}){1,13})%?")
log = logging.getLogger(__name__)


def parse(text: str) -> dict[str, int] | None:
    out: dict[str, int] = {}
    nvme = any(line.startswith("Critical Warning:") for line in text.splitlines())
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if nvme:
            if sep and key.strip() in NVME and NUMBER.fullmatch(value.strip()):
                raw = value.strip().removesuffix("%").replace(",", "")
                out[NVME[key.strip()]] = int(raw, 16 if raw.startswith("0x") else 10)
        else:
            cols = line.split()
            if len(cols) >= 10 and len(cols[0]) <= 3 and cols[0].isdigit() and int(cols[0]) in ATA \
                    and cols[9].isdigit() and len(cols[9]) <= 40:
                out[ATA[int(cols[0])]] = int(cols[9])
    if not out:
        return None
    return {"kind": int(nvme), **out}


def read(root: str, names: Iterable[str], now: float | None = None) -> dict[str, dict[str, int]]:
    now = time.time() if now is None else now
    out: dict[str, dict[str, int]] = {}
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        base = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            directory = os.open("smart", flags | os.O_DIRECTORY, dir_fd=base)
        finally:
            os.close(base)
    except OSError as error:
        log.debug("SMART cache unavailable (%s)", type(error).__name__)
        return out
    remaining = TOTAL
    try:
        for index, name in enumerate(names):
            if index >= MAX_FILES or remaining <= 0:
                log.warning("SMART cache read budget reached")
                break
            if not NAME.fullmatch(name) or name in {".", ".."}:
                continue
            try:
                fd = os.open(name, flags, dir_fd=directory)
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or not 0 <= now - info.st_mtime <= MAX_AGE \
                            or info.st_size > LIMIT:
                        continue
                    raw = os.read(fd, min(LIMIT + 1, remaining + 1))
                    if len(raw) > remaining:
                        log.warning("SMART cache read budget reached")
                        break
                    remaining -= len(raw)
                    if len(raw) > LIMIT:
                        continue
                    data = parse(raw.decode("ascii"))
                    if data is not None:
                        out[name] = data
                finally:
                    os.close(fd)
            except (OSError, UnicodeError) as error:
                log.debug("SMART cache entry unavailable (%s)", type(error).__name__)
    finally:
        os.close(directory)
    return out


SHOWN = 3
_monitor_error: str | None = None


def monitor(root: str) -> dict[str, list[str]] | None:
    """Unraid's SMART flags per disk from emhttp monitor.ini (see smartini.flags). None when the file is
    unreadable or malformed."""
    global _monitor_error
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        base = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fd = os.open("monitor.ini", flags, dir_fd=base)
        finally:
            os.close(base)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("not a regular file")
            raw = os.read(fd, LIMIT + 1)
        finally:
            os.close(fd)
        if len(raw) > LIMIT:
            raise ValueError("oversize")
        if not raw:
            log.debug("SMART monitor empty; using cached counters")
            return None
        out = smartini.flags(raw.decode("utf-8"))
    except FileNotFoundError:
        log.debug("SMART monitor absent; using cached counters")
        return None
    except (OSError, ValueError, UnicodeError, configparser.Error) as error:
        if _monitor_error != type(error).__name__:
            log.warning("SMART monitor unreadable (%s); using cached counters", type(error).__name__)
        _monitor_error = type(error).__name__
        return None
    _monitor_error = None
    log.debug("SMART monitor: %d disks flagged, %d acknowledged", sum(map(bool, out.values())),
              sum(not found for found in out.values()))
    return out


def apply(disks: Iterable[Any], flagged: dict[str, list[str]] | None) -> None:
    for disk in disks:
        disk.flags = None if flagged is None else flagged.get(disk.name, [])
        disk.acked = flagged is not None and flagged.get(disk.name) == []


def flag_text(flags: list[str]) -> str:
    shown = ", ".join(flags[:SHOWN])
    return shown + (f" +{len(flags) - SHOWN} more" if len(flags) > SHOWN else "")


def summary(data: dict[str, int] | None) -> str:
    if not data:
        return "-"
    fields = ("spare", "used", "media") if data["kind"] else ("realloc", "pend", "unc", "crc")
    return " ".join(f"{key} {data.get(key, '-')}" + ("%" if key in {"spare", "used"} and key in data else "")
                    for key in fields)


def warnings(data: dict[str, int] | None) -> int:
    return sum(data.get(key, 0) > 0 for key in ("critical", "realloc", "pend", "unc")) if data else 0


def warning(data: dict[str, int] | None) -> bool:
    return warnings(data) > 0
