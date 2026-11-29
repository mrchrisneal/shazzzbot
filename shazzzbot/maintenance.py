"""Maintenance mode: while on, only admins can use commands."""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import TYPE_CHECKING

import discord

from .panel import plain

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger(__name__)
REASON = 100
MAX_HOURS = 168
UNREADABLE = "Maintenance state was unreadable; an admin must turn it off."
LOCKED = "Maintenance mode is on: only admins can use commands."
UNREADABLE_STATE: dict = {"reason": None}  # what a broken state file restores as: maintenance on


@dataclass(frozen=True)
class Mode:
    reason: str
    until: float | None
    by: int


def active(mode: Mode | None, now: float) -> bool:
    return mode is not None and (mode.until is None or now < mode.until)


def clean(reason: str) -> str:
    """One printable line with no backticks or asterisks, so no view can turn it into markdown."""
    text = "".join(c if c.isprintable() else " " for c in reason).replace("`", "'").replace("*", "")
    return " ".join(text.split())[:REASON]


def dump(mode: Mode | None) -> dict | None:
    return None if mode is None else {"reason": mode.reason, "until": mode.until, "by": mode.by}


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def restore(raw: object, now: float) -> Mode | None:
    """None when off. An entry that does not restore turns maintenance on: fail closed."""
    if raw is None:
        return None
    try:
        if not isinstance(raw, dict):
            raise TypeError("maintenance state is not an object")
        reason, until, by = raw["reason"], raw["until"], raw["by"]
        ok = (isinstance(reason, str) and 0 < len(reason) <= REASON and clean(reason) == reason
              and _number(by) and isinstance(by, int) and by > 0
              and (until is None or (_number(until) and math.isfinite(until)
                                     and until <= now + (MAX_HOURS + 1) * 3600)))
        if ok and until is not None:
            datetime.fromtimestamp(until)
    except (TypeError, KeyError, ValueError, OverflowError, OSError):
        ok = False
    if ok:
        return Mode(reason, None if until is None else float(until), by)
    log.error("maintenance state unreadable; maintenance stays on until an admin turns it off")
    return Mode(UNREADABLE, None, 0)


def ends(mode: Mode, tz: tzinfo | None) -> str:
    if mode.until is None:
        return "until turned off"
    return "until " + datetime.fromtimestamp(mode.until, tz).strftime("%a %I:%M %p %Z").replace(" 0", " ")


async def change(bot: Bot, ctx: discord.ApplicationContext, mode: Mode | None, note: str) -> bool:
    """Audit, then persist, then expose. False, after replying, when nothing changed."""
    from .commands import FAILED, NO_AUDIT, audited, recheck

    failure = ""
    async with bot.maintenance_lock:
        failure = await recheck(bot, ctx)
        if failure:
            log.info("maintenance change refused: permission changed")
        elif not await audited(bot, ctx.author, "requested: " + note):
            log.info("maintenance change refused: audit failed")
            failure = NO_AUDIT
        elif failure := await recheck(bot, ctx):
            log.info("maintenance change refused after audit: permission changed")
        else:
            previous, bot.maintenance = bot.maintenance, mode
            try:  # no await between assign and save, so no other task sees an unsaved mode
                bot._save_state()
            except OSError as e:
                bot.maintenance = previous
                log.error("maintenance state not saved: %s", type(e).__name__)
                failure = FAILED
            else:
                log.info("maintenance %s, saved", "off" if mode is None else
                         "on until turned off" if mode.until is None else "on with an end time")
    if failure:  # replied outside the lock, so a slow Discord reply never blocks other changes
        await ctx.respond(failure, ephemeral=True)
    return not failure


async def tick(bot: Bot, now: float) -> None:
    """End an expired mode once, with a notice."""
    bot.maintenance_notices.pump(bot)
    if bot.maintenance is None or active(bot.maintenance, now):
        return
    async with bot.maintenance_lock:
        if bot.maintenance is None or active(bot.maintenance, now):
            return
        previous, bot.maintenance = bot.maintenance, None
        try:
            bot._save_state()
        except OSError as e:
            bot.maintenance = previous
            log.error("maintenance end not saved: %s", type(e).__name__)
            return
    log.info("maintenance off, saved: end time reached")
    bot.maintenance_notices.add("maintenance", "Maintenance mode ended (end time reached).")


def register(bot: Bot) -> None:
    from .commands import denied, floor

    group = bot.create_group("maintenance", "Maintenance mode: only admins can use commands")

    @group.command(description="Turn maintenance mode on; only admins can use commands")
    @discord.option("reason", str, description="Why", max_length=REASON)
    @discord.option("hours", int, description="Hours until it ends; 0 keeps it on until turned off",
                    min_value=0, max_value=MAX_HOURS, default=0)
    @floor("admin")
    async def on(ctx: discord.ApplicationContext, reason: str, hours: int = 0) -> None:
        if await denied(bot, ctx):
            return
        text = clean(str(reason))
        if not text or not 0 <= hours <= MAX_HOURS:
            await ctx.respond("Give a reason and 0 to 168 hours.", ephemeral=True)
            return
        await ctx.defer(ephemeral=True)
        mode = Mode(text, time.time() + hours * 3600 if hours else None, ctx.author.id)
        if await change(bot, ctx, mode, f"turned maintenance mode on, {ends(mode, bot.tz)}: {plain(text, REASON)}"):
            await ctx.respond(f"Maintenance mode is on, {ends(mode, bot.tz)}. Only admins can use commands.",
                              ephemeral=True)

    @group.command(description="Turn maintenance mode off")
    @floor("admin")
    async def off(ctx: discord.ApplicationContext) -> None:
        if await denied(bot, ctx):
            return
        if not active(bot.maintenance, time.time()):
            await ctx.respond("Maintenance mode is already off.", ephemeral=True)
            return
        await ctx.defer(ephemeral=True)
        if await change(bot, ctx, None, "turned maintenance mode off"):
            await ctx.respond("Maintenance mode is off.", ephemeral=True)
