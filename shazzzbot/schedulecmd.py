"""/schedule: every scheduled task run in the next 7 days."""
from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import TYPE_CHECKING

import discord

from . import jobs
from .panel import fit, plain

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger(__name__)
NO_HELPER = "Scheduled tasks need the Shazzzbot helper."


def reply(runs: list[tuple[datetime, str]], omitted: int) -> str:
    if not runs:
        return "No scheduled tasks in the next 7 days."
    return fit(["Scheduled tasks in the next 7 days:",
                *(f"`{t.strftime('%a %I:%M %p').replace(' 0', ' ')}` {plain(name, 60)}" for t, name in runs)], omitted)

def register(bot: Bot) -> None:
    from .commands import denied, floor

    @bot.slash_command(description="List scheduled tasks for the next 7 days")
    @floor("view")
    async def schedule(ctx: discord.ApplicationContext) -> None:
        if await denied(bot, ctx):
            return
        await ctx.defer(ephemeral=True)
        data = await bot._read_tasks()
        if data is None:
            log.info("schedule refused: no task data")
        elif (age := time.time() - data.get("generated", 0)) > jobs.STALE:
            log.info("schedule refused: stale task data, %.0f s old", age)
            data = None
        if data is None:
            await ctx.respond(NO_HELPER, ephemeral=True)
            return
        if await denied(bot, ctx, fresh=True):
            return
        runs, omitted = jobs.week(data, datetime.now(bot.tz), bot.cfg.tasks_ignore, bot.cfg.tasks_rename,
                                  bot.containers)
        log.info("schedule: %d runs, %d omitted", len(runs), omitted)
        await ctx.respond(reply(runs, omitted), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
