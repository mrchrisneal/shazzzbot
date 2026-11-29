"""Private report-only permission diagnostics."""
from __future__ import annotations

from typing import TYPE_CHECKING

import discord

from . import doctor

if TYPE_CHECKING:
    from .bot import Bot


def register(bot: Bot) -> None:
    from .commands import denied, floor

    @bot.slash_command(name="doctor", description="Check Discord and configured command permissions")
    @floor("admin")
    async def doctor_command(ctx: discord.ApplicationContext) -> None:
        if await denied(bot, ctx):
            return
        await ctx.defer(ephemeral=True)
        if await denied(bot, ctx, fresh=True):
            return
        findings = await doctor.run(bot)
        doctor.record(findings)
        for page in doctor.pages(findings):
            if await denied(bot, ctx, fresh=True):
                return
            await ctx.respond(page, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
