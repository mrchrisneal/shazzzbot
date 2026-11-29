"""Bounded event history and read-only Unraid notification ingestion."""
from __future__ import annotations

import logging
import math
import os
import re
import stat
import threading
from collections import OrderedDict
from collections.abc import Iterable
from datetime import datetime, tzinfo
from typing import NamedTuple, Protocol

from . import logscrub, panel, view

log = logging.getLogger(__name__)
MAX_BYTES = 16 * 1024
SCAN_LIMIT = 256
SEEN_LIMIT = 1024
MAX_TIME = 253402214400.0
MAX_SHOWN = 20


class Event(NamedTuple):
    at: float
    level: int
    text: str


def valid_time(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= MAX_TIME \
        and math.isfinite(value)


class Scan(Protocol):
    def __next__(self) -> os.DirEntry[str]: ...
    def close(self) -> None: ...


def parse(data: bytes | bytearray) -> Event | None:
    fields = dict(line.partition("=")[::2] for line in data.decode("utf-8", "replace").splitlines() if "=" in line)
    try:
        at = float(fields.get("timestamp", ""))
    except ValueError:
        return None
    subject = fields.get("subject", "").strip()
    if not valid_time(at) or not subject:
        return None
    level = {"warning": panel.WARNING, "alert": panel.CRITICAL}.get(fields.get("importance", ""), panel.FINE)
    return Event(at, level, f"{fields.get('event') or 'Unraid'}: {subject}")


def clean_text(text: str, secrets: Iterable[str]) -> str:
    text = re.sub(r"\x1b\[[0-9;:]*m", "", text)
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    text = logscrub.credentials(text)
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split()).replace("`", "'")
    return panel.clip(text, 80)


class Feed:
    def __init__(self, shown: int, secrets: Iterable[str] = ()) -> None:
        self.shown = min(MAX_SHOWN, max(1, shown))
        self.secrets = tuple(sorted({value for secret in secrets for value in (secret, secret.strip()) if value},
                                    key=lambda s: (-len(s), s)))
        self._items: dict[str, Event] = {}
        self._archive: tuple[Event, ...] | None = None
        self._serial = 0
        self._lock = threading.Lock()
        self._poll_lock = threading.Lock()
        self.seen: OrderedDict[str, tuple[tuple[int, int, int], int]] = OrderedDict()
        self._generation = 0
        self._fd: int | None = None
        self._scan: Scan | None = None
        self._root: str | None = None
        self._problem: str | None = None

    def clean(self, text: str) -> str:
        return clean_text(text, self.secrets)

    def _put(self, key: str, event: Event) -> None:
        with self._lock:
            self._items[key] = event
            keep = sorted(self._items, key=lambda k: (self._items[k].at, k), reverse=True)[:self.shown]
            self._items = {k: self._items[k] for k in keep}

    def add(self, at: float, level: int, text: str) -> None:
        if not valid_time(at) or type(level) is not int or level not in (panel.FINE, panel.WARNING, panel.CRITICAL):
            return
        event = Event(at, level, self.clean(text))
        with self._lock:
            self._serial += 1
            key = f"local:{self._serial:020d}"
        self._put(key, event)

    def set_archive(self, records: list[Event] | None) -> None:
        archive = None if records is None else tuple(
            event._replace(text=self.clean(event.text)) for event in records[:self.shown])
        with self._lock:
            self._archive = archive

    def archive_available(self) -> bool:
        with self._lock:
            return self._archive is not None

    def snapshot(self) -> list[Event]:
        with self._lock:
            items = (*self._items.values(), *(self._archive or ()))
            return sorted(items, key=lambda e: e.at, reverse=True)[:self.shown]

    def _close(self) -> None:
        if self._scan is not None:
            self._scan.close()
            self._scan = None
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def close(self) -> None:
        with self._poll_lock:
            self._close()

    def _read(self, name: str) -> tuple[Event | None, tuple[int, int, int]]:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self._fd)
        try:
            info = os.fstat(fd)
            identity = (info.st_ino, info.st_mtime_ns, info.st_size)
            previous = self.seen.get(name)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES \
                    or previous is not None and previous[0] == identity:
                return None, identity
            data = bytearray()
            while len(data) <= MAX_BYTES:
                chunk = os.read(fd, MAX_BYTES + 1 - len(data))
                if not chunk:
                    break
                data.extend(chunk)
            event = parse(data) if len(data) <= MAX_BYTES else None
            if event is None:
                log.debug("notification skipped: invalid or oversized data")
            return event, identity
        finally:
            os.close(fd)

    def poll(self, root: str) -> None:
        with self._poll_lock:
            try:
                if self._root != root:
                    self._close()
                    self.seen.clear()
                    self._root = root
                if self._scan is None:
                    base = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        self._fd = os.open("archive", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=base)
                    finally:
                        os.close(base)
                    self._scan = os.scandir(self._fd)
                    self._generation += 1
                for _ in range(SCAN_LIMIT):
                    entry = next(self._scan, None)
                    if entry is None:
                        self._close()
                        self.seen = OrderedDict((key, value) for key, value in self.seen.items()
                                                if value[1] == self._generation)
                        break
                    if not entry.name.endswith(".notify"):
                        continue
                    try:
                        event, identity = self._read(entry.name)
                    except OSError as error:
                        log.debug("notification skipped: %s", type(error).__name__)
                        continue
                    self.seen[entry.name] = (identity, self._generation)
                    self.seen.move_to_end(entry.name)
                    if len(self.seen) > SEEN_LIMIT:
                        self.seen.popitem(last=False)
                    if event is not None:
                        self._put("file:" + entry.name, event._replace(text=self.clean(event.text)))
                if self._problem is not None:
                    log.info("Unraid notifications readable again")
                self._problem = None
            except (OSError, ValueError) as error:
                self._close()
                category = type(error).__name__
                if category != self._problem:
                    log.warning("Unraid notifications unavailable: %s", category)
                self._problem = category

    def section(self, tz: tzinfo | None, *, api: bool = False) -> panel.Section:
        rows = [(event.level, (datetime.fromtimestamp(event.at, tz).strftime("%b %d ") + view.clock(event.at, tz),
                               event.text)) for event in self.snapshot()]
        if api and not self.archive_available():
            rows.insert(0, (panel.FINE, ("Unraid archive", "-")))
        return panel.Section("events", "Events", [panel.Part(rows or [(panel.FINE, ("No events yet", ""))], cut=None)])

    def dump(self) -> list[dict]:
        return [event._asdict() for event in self.snapshot()]

    def restore(self, raw: object) -> None:
        if not isinstance(raw, list) or len(raw) > MAX_SHOWN:
            raise ValueError("invalid captured events")
        parsed = []
        for item in raw:
            if not isinstance(item, dict) or set(item) != {"at", "level", "text"} \
                    or not valid_time(item["at"]) or type(item["level"]) is not int \
                    or item["level"] not in (panel.FINE, panel.WARNING, panel.CRITICAL) \
                    or not isinstance(item["text"], str) or len(item["text"]) > 80:
                raise ValueError("invalid captured event")
            parsed.append(Event(**item))
        for event in reversed(parsed):
            self.add(*event)
