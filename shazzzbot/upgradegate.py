"""Hold external work until the installer durably commits this data generation."""
from __future__ import annotations

import asyncio
import logging
import os
import stat
from collections.abc import Awaitable, Callable
from pathlib import Path

from .helper.recovery_journal import TXN

ENV = "SHAZZZBOT_DATA_GENERATION"
MOUNT = Path("/run/shazzzbot-upgrade")
log = logging.getLogger("shazzzbot")


class Gate:
    def __init__(self, generation: str = "", root: Path = MOUNT):
        if generation and (not generation.startswith("data.") or TXN.fullmatch(generation[5:]) is None):
            raise ValueError("invalid data generation setting")
        self.generation = generation
        self.root = root
        self.active = not generation
        self.task: asyncio.Task[None] | None = None
        self.deferred: set[str] = set()
        self.ready = False
        self._proof_seen = False

    def _matches(self, directory: int, name: str) -> bool:
        expected = (self.generation + "\n").encode()
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            return (stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                    and stat.S_IMODE(info.st_mode) == 0o444 and stream.read(len(expected) + 1) == expected)

    def committed(self) -> bool:
        if self.active or self._proof_seen:
            return True
        try:
            directory = os.open(self.root, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return False
        try:
            info = os.fstat(directory)
            if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o711 or not self._matches(directory, "committed"):
                return False
            try:
                admitted = self._matches(directory, "admitted")
            except OSError:
                admitted = False
            if not admitted:
                log.warning("Data upgrade admission marker is unavailable; the committed generation will start")
            self._proof_seen = True
            log.debug("Verified the committed data generation")
            return True
        except OSError:
            return False
        finally:
            os.close(directory)

    def defer(self, event: str) -> bool:
        if self.active:
            return False
        self.deferred.add(event)
        return True

    async def wait(self, heartbeat: Callable[[], bool]) -> None:
        log.debug("Holding external work for the data trial")
        clock = asyncio.get_running_loop().time
        next_beat = clock()
        while not self.committed():
            if clock() >= next_beat and heartbeat():
                next_beat = clock() + 5
            await asyncio.sleep(1)

    def start(self, activate: Callable[[], Awaitable[None]],
              failed: Callable[[Exception], Awaitable[None]]) -> None:
        async def run() -> None:
            try:
                await activate()
            except Exception as error:  # noqa: BLE001 - any detached activation failure stops the candidate; reviewed 2026-11
                await failed(error)

        if self.task is None:
            self.task = asyncio.create_task(run())

    async def close(self) -> None:
        task, self.task = self.task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def from_environment() -> Gate:
    return Gate(os.environ.get(ENV, ""))


def capability() -> None:
    print("data-generation-v1")
