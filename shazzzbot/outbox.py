"""Audit notices delivered one at a time outside the sample loop, never retried."""
from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

import aiohttp
import discord

from . import rateevents

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger("shazzzbot")
QUEUE = 5
SEND_WAIT = 30.0


class Outbox:
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.queue: collections.deque[tuple[str, str]] = collections.deque()
        self.task: asyncio.Task | None = None
        self.mark: Callable[[], str] = lambda: ""  # decided when queued, not when sent

    def add(self, name: str, text: str) -> None:
        if len(self.queue) == QUEUE:
            log.warning("%s notice dropped, queue full: %s", self.kind, self.queue.popleft()[0])
        self.queue.append((name, self.mark() + text))

    def pump(self, bot: Bot) -> None:
        if self.queue and (self.task is None or self.task.done()) and bot.is_ready() and bot.user is not None:
            self.task = asyncio.create_task(self._deliver(bot, bot.user))

    async def _deliver(self, bot: Bot, user: discord.ClientUser) -> None:
        while self.queue:
            name, text = self.queue.popleft()
            try:
                notice = {"UPS power": "power", "Task": "task", "Maintenance": "maintenance"}.get(self.kind, "other")
                with rateevents.scope(rateevents.current().history, "notice", "audit", command="", notice=notice):
                    ok, why = await asyncio.wait_for(bot.audit(user, text), SEND_WAIT), "audit channel unavailable"
            except (TimeoutError, aiohttp.ClientError, OSError) as e:
                ok, why = False, type(e).__name__
            if not ok:
                log.warning("%s notice (%s) was not posted: %s", self.kind, name, why)

    async def close(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
