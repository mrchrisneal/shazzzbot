"""Queue a manual Speedtest Tracker run, with SPEEDTEST_RUN_KEY if set, else SPEEDTEST_KEY."""
from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import TYPE_CHECKING, cast

import aiohttp
import discord

from . import forge, maintenance, speedtest

if TYPE_CHECKING:
    from .bot import Bot

COOLDOWN = 600.0
NOT_CONFIGURED = "Manual speedtests are not set up."
QUEUED = "Speedtest queued. The Speedtest row updates when it finishes."
ERRORS = frozenset({"token rejected", "unreachable", "invalid URL", "response too large"})
log = logging.getLogger(__name__)


def failure(error: forge.Problem) -> str:
    text = str(error)
    return text if text in ERRORS or text == f"HTTP {error.status}" else "unreachable"


class Runner:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self.busy = False
        self.until = -math.inf

    def key(self) -> str:
        return self.bot.cfg.speedtest_run_key or self.bot.cfg.speedtest_key

    def refusal(self) -> tuple[str, str]:
        if not self.bot.cfg.speedtest_url or not self.key():
            return "not configured", NOT_CONFIGURED
        if self.bot.http_session is None:
            return "no session", "Speedtest failed: unreachable."
        result = self.bot.speedtest.state.result
        if result is not None and result.status in speedtest.RUNNING:
            return "already running", "A speedtest is already running."
        remaining = self.until - time.monotonic()
        if remaining > 0:
            seconds = math.ceil(remaining)
            unit = "second" if seconds == 1 else "seconds"
            return "cooldown", f"Speedtest is on cooldown for {seconds} {unit}."
        return "", ""

    def refused(self, reason: str) -> None:
        from .commands import log_refusal

        log_refusal("speedtest run", reason, "speedtest run refused: %s; HTTP 0", reason, logger=log)

    async def perform(self, ctx: discord.ApplicationContext) -> str:
        from . import commands as C

        if text := await C.recheck(self.bot, ctx):
            self.refused("maintenance" if text == maintenance.LOCKED else "not allowed")
            return text
        reason, text = self.refusal()
        if reason:
            self.refused(reason)
            return text
        source = self.bot.cfg.speedtest_url, self.key()
        if not await C.audited(self.bot, ctx.author, "requested speedtest run"):
            self.refused("audit failed")
            return C.NO_AUDIT
        if text := await C.recheck(self.bot, ctx):
            reason = "maintenance" if text == maintenance.LOCKED else "not allowed"
        elif source != (self.bot.cfg.speedtest_url, self.key()):
            reason, text = "settings changed", "Speedtest settings changed. Run the command again."
        else:
            reason, text = self.refusal()
        if reason:
            self.refused(reason)
            await C.audited(self.bot, ctx.author, f"speedtest run refused: {reason}")
            return text
        session = cast(aiohttp.ClientSession, self.bot.http_session)
        try:
            await speedtest.run(session, *source)
        except asyncio.CancelledError:
            log.warning("speedtest run cancelled; HTTP 0")
            await C.audited(self.bot, ctx.author, "speedtest run cancelled; result unknown")
            raise
        except forge.Problem as error:
            why = failure(error)
            log.warning("speedtest run failed: %s; HTTP %d", why, error.status)
            outcome, text = f"speedtest run failed: {why}", f"Speedtest failed: {why}."
        else:
            self.until = time.monotonic() + COOLDOWN
            self.bot.speedtest.invalidate()
            log.info("speedtest run queued; HTTP 201")
            outcome, text = "speedtest run queued", QUEUED
        if not await C.audited(self.bot, ctx.author, outcome):
            log.warning("speedtest run outcome audit failed; HTTP 0")
            text += " Audit logging failed."
        return text

    async def handle(self, ctx: discord.ApplicationContext) -> None:
        from .commands import denied

        if await denied(self.bot, ctx):
            return
        if self.busy:
            self.refused("busy")
            text = "A manual speedtest request is already in progress."
        else:
            self.busy = True
            try:
                await ctx.defer(ephemeral=True)
                text = await self.perform(ctx)
            finally:
                self.busy = False
        await ctx.respond(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


def register(bot: Bot) -> None:
    from .commands import floor

    runner = Runner(bot)
    group = bot.create_group("speedtest", "Speedtest Tracker")

    @group.command(description="Queue a speedtest using the configured tracker")
    @floor("operate")
    async def run(ctx: discord.ApplicationContext) -> None:
        await runner.handle(ctx)
