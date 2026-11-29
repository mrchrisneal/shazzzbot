from __future__ import annotations

import logging
import math
import os
import re
import stat
import time
from itertools import islice
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from .tasks import Collector

DISK = r"(?:disk[0-9]{1,2}|cache[a-z0-9_-]{0,30})"
NAME = re.compile(f"({DISK})[.]tmp([.]end)?")
PERCENT = re.compile(r"([0-9]{1,3}(?:[.][0-9])?)%#")
ETA = re.compile(r"\[ETA: ([0-9]{1,4}):([0-5][0-9]):([0-5][0-9])\]")
BUNKER = "/usr/local/emhttp/plugins/dynamix.file.integrity/scripts/bunker"
LIMIT, ENTRIES, DISKS = 4096, 1024, 40
log = logging.getLogger(__name__)


def _names(reader: Collector, source: str) -> tuple[list[str], bool]:
    with reader._open((source,), directory=True) as fd, os.scandir(fd) as entries:
        names = [entry.name for entry in islice(entries, ENTRIES)]
    return sorted(names), len(names) < ENTRIES


def _first(reader: Collector, *parts: str, since: float | None = None) -> tuple[bytes, float] | None:
    from .tasks import TOTAL_LIMIT, CollectionLimit

    with reader._open(parts) as fd:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("invalid integrity source")
        if since is not None and before.st_mtime < since:
            return None
        data = b""
        while len(data) <= LIMIT and b"\n" not in data:
            remaining = TOTAL_LIMIT - reader.used
            if remaining < 0:
                raise CollectionLimit("integrity read budget exceeded")
            block = os.read(fd, min(LIMIT + 1 - len(data), remaining + 1))
            if not block:
                break
            reader.used += len(block)
            if reader.used > TOTAL_LIMIT:
                raise CollectionLimit("integrity read budget exceeded")
            data += block
        if before.st_mtime_ns != os.fstat(fd).st_mtime_ns:
            raise ValueError("integrity source changed during read")
        line = data.partition(b"\n")[0]
        if len(data) > LIMIT and b"\n" not in data[:LIMIT]:
            raise ValueError("integrity record exceeds limit")
        return line, before.st_mtime


def _processes(reader: Collector) -> tuple[dict[str, float], bool]:
    uptime = cast(tuple[bytes, float], _first(reader, "proc", "uptime"))
    elapsed = float(uptime[0].split()[0])
    boot = time.time() - elapsed
    if not math.isfinite(boot) or elapsed < 0:
        raise ValueError("invalid uptime")
    hz = os.sysconf("SC_CLK_TCK")
    names, complete = _names(reader, "proc")
    starts: dict[str, float] = {}
    for pid in names:
        if re.fullmatch(r"[1-9][0-9]{0,9}", pid) is None:
            continue
        try:
            with reader._open(("proc", pid), directory=True) as fd:
                if os.fstat(fd).st_uid != 0:
                    continue
        except (FileNotFoundError, ProcessLookupError):
            complete = False
            continue
        except ValueError:
            continue
        try:
            value = cast(tuple[bytes, float], _first(reader, "proc", pid, "stat"))
            head, _, tail = value[0].rpartition(b")")
            if head.partition(b"(")[2] not in (b"bunker", b"bash", b"sh"):
                continue
            ticks = int(tail.split()[19])
            argv_record = cast(tuple[bytes, float], _first(reader, "proc", pid, "cmdline"))
            argv = argv_record[0].decode("utf-8").rstrip("\0").split("\0")
            script = argv.index(BUNKER) if BUNKER in argv[:2] else -1
            if script < 0 or not any(arg.startswith("-V") for arg in argv[script + 1:]):
                continue
            targets = [arg.removeprefix("/mnt/") for arg in argv[script + 1:]
                       if re.fullmatch(f"/mnt/{DISK}", arg)]
            if len(targets) != 1 or ticks < 0 or ticks / hz > elapsed + 5:
                raise ValueError("invalid integrity process")
            again = _first(reader, "proc", pid, "stat")
            if again is None or int(again[0].rpartition(b")")[2].split()[19]) != ticks:
                complete = False
                continue
            disk = targets[0]
            if disk in starts:
                complete = False
            starts[disk] = min(starts.get(disk, math.inf), boot + ticks / hz)
        except (FileNotFoundError, ProcessLookupError):
            complete = False
            continue
        except (OSError, ValueError, IndexError, UnicodeError):
            complete = False
    return starts, complete


def _parse(raw: bytes) -> tuple[float, int | None]:
    text = raw.decode("utf-8")
    match = PERCENT.match(text)
    if match is None or not 0 <= (percent := float(match[1])) <= 100:
        raise ValueError("invalid integrity percentage")
    eta = None
    tail = text.rpartition("#")[2].strip()
    if tail.startswith("[ETA:"):
        clock = ETA.fullmatch(tail)
        if clock is None:
            raise ValueError("invalid integrity ETA")
        eta = int(clock[1]) * 3600 + int(clock[2]) * 60 + int(clock[3])
    return percent, eta


def collect(reader: Collector) -> dict[str, Any]:
    result: dict[str, Any] = {"complete": True, "disks": []}
    reasons: set[str] = set()
    try:
        starts, result["complete"] = _processes(reader)
        if not starts:
            if not result["complete"]:
                log.warning("integrity process discovery is incomplete")
            return result
        if not result["complete"]:
            reasons.add("process snapshot")
        names, complete = _names(reader, "integrity")
        result["complete"] &= complete
        if not complete:
            reasons.add("directory limit")
        files = {name for name in names if NAME.fullmatch(name)}
        if not any(disk + ".tmp" in files for disk in starts):
            result["complete"] = False
            log.warning("integrity progress is incomplete (missing monitor)")
            return result
        found = {match[1] for name in files if (match := NAME.fullmatch(name)) is not None}
        disks = sorted(starts) + sorted(found - starts.keys())
        if len(starts) > DISKS:
            result["complete"] = False
            reasons.add("disk limit")
        anchor = min(starts.values()) - 5
        for disk in disks:
            state = "running" if disk in starts else "done"
            name = disk + (".tmp" if state == "running" else ".tmp.end")
            if name not in files:
                if state == "running":
                    result["complete"] = False
                    reasons.add("missing monitor")
                continue
            try:
                value = _first(reader, "integrity", name, since=None if state == "running" else anchor)
                if value is None:
                    continue
                percent, eta = _parse(value[0])
                if state == "done" and percent != 100:
                    raise ValueError("incomplete finished integrity record")
                if len(result["disks"]) == DISKS:
                    result["complete"] = False
                    reasons.add("disk limit")
                else:
                    result["disks"].append({"disk": disk, "state": state, "percent": percent,
                                            "eta": eta if state == "running" else None})
            except (OSError, ValueError, UnicodeError) as error:
                result["complete"] = False
                reasons.add("record " + type(error).__name__)
        if not result["complete"]:
            log.warning("integrity progress is incomplete (%s)", ", ".join(sorted(reasons)))
    except (OSError, ValueError, IndexError) as error:
        result["complete"] = False
        log.warning("integrity progress could not be read (%s)", type(error).__name__)
    return result
