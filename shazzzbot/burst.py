"""Flag one account sending many slash commands in a short window."""
from __future__ import annotations

import asyncio
import collections
import logging
import math
import time
from typing import TYPE_CHECKING

import aiohttp
import discord

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger(__name__)
USERS = 1000
GAP = 60.0
POST_TIMEOUT = 10.0


class Watch:
    def __init__(self, limit: int, window: float) -> None:
        self.limit, self.window = limit, window
        self.seen_at: collections.OrderedDict[int, collections.deque[float]] = collections.OrderedDict()
        self.flagged: set[int] = set()

    def seen(self, user: int, now: float) -> int | None:
        """The count when this command starts a burst, else None. One flag per burst."""
        times = self.seen_at.pop(user, None) or collections.deque(maxlen=self.limit)
        self.seen_at[user] = times
        while times and times[0] <= now - self.window:
            times.popleft()
        if len(times) < self.limit:
            self.flagged.discard(user)
        times.append(now)
        while len(self.seen_at) > USERS:
            self.flagged.discard(self.seen_at.popitem(last=False)[0])
        if len(times) < self.limit or user in self.flagged:
            return None
        self.flagged.add(user)
        return len(times)


class Gate:
    """One audit post at a time and at most one per GAP; flags in between are counted, not posted."""

    def __init__(self) -> None:
        self.last, self.busy, self.held = -math.inf, False, 0

    def take(self, now: float) -> int | None:
        if self.busy or now - self.last < GAP:
            self.held += 1
            return None
        held, self.held, self.busy, self.last = self.held, 0, True, now
        return held


def register(bot: Bot) -> None:
    if bot.cfg.burst_commands <= 0:
        return
    watch, gate = Watch(bot.cfg.burst_commands, bot.cfg.burst_seconds), Gate()

    async def check(ctx: discord.ApplicationContext) -> None:
        n = watch.seen(ctx.author.id, time.monotonic())
        if n is None:
            return
        name = ctx.command.qualified_name.split()[0] if ctx.command else "unknown"
        held = gate.take(time.monotonic())
        if held is None:
            log.debug("command burst from user %s held: audit post gate closed", ctx.author.id)
            return
        try:
            text = f"flag: {n} commands in {watch.window}s (latest /{name})"
            if held:
                text += f" (+{held} more flags since the last post)"
            log.warning("command burst: user %s %s", ctx.author.id, text)
            try:
                posted = await asyncio.wait_for(bot.audit(ctx.author, text), POST_TIMEOUT)
                why = "" if posted else ": audit channel unavailable"
            except (TimeoutError, aiohttp.ClientError, OSError) as e:
                posted, why = False, f": {type(e).__name__}"
            if not posted:
                log.error("command burst flag was not posted%s", why)
        finally:
            gate.busy = False

    bot.add_listener(check, "on_application_command")
