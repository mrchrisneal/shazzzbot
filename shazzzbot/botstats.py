"""/ping and /botstats: gateway latency, process uptime, and commands received."""
from __future__ import annotations

import collections
import math
import time
from typing import TYPE_CHECKING

import discord

from .glyphs import CRIT
from .schema import COLLECTORS
from .tasktimes import elapsed

if TYPE_CHECKING:
    from .bot import Bot

TOP = 5
WHY_LINES = 5


def latency(seconds: float) -> str:
    return f"Gateway latency: {seconds * 1000:.0f} ms." if math.isfinite(seconds) else \
        "Gateway latency: not measured yet."


def stats(uptime: float, runs: collections.Counter[str], ping: float) -> str:
    top = ", ".join(f"/{name} {count}" for name, count in runs.most_common(TOP))
    return "\n".join((f"Bot process uptime: {elapsed(uptime)}.",
                      f"Commands received since start: {runs.total()}" + (f" ({top})." if top else "."),
                      latency(ping)))


def collector_lines(bot: Bot, now: float) -> list[str]:
    cfg = bot.cfg
    configured = {"docker": bool(cfg.docker_proxy), "ups": bool(cfg.ups), "netdata": bool(cfg.netdata_url),
                  "jellyfin": bool(cfg.jellyfin_url), "forges": bool(cfg.forges),
                  "services": bool(cfg.services or cfg.public_host or cfg.relays), "release": True,
                  "speedtest": bool(cfg.speedtest_url)}
    out = ["Collectors:"]
    why: list[str] = []
    for name in COLLECTORS:
        names = [name, *(f"forges {i + 1}" for i in range(len(cfg.forges)))] if name == "forges" else [name]
        for key in names:
            run = bot.runs.latest.get(key)
            mark = ""
            if not bot.runs.on(name):
                text = "disabled"
            elif not configured[name]:
                text = "not configured"
            elif run is None:
                text = "waiting"
            else:
                seconds = min(99 * 86400, run.seconds)
                age = elapsed(min(99 * 86400, max(0, now - run.at)))
                text = f"{'failed' if run.error else 'ok'}, {seconds:.1f} s, {age} ago"
                if run.error:
                    mark = CRIT + " "
                    details = bot.collector_why.get(key, []) if run.error == "failed" else [run.error]
                    why.extend(f"{key}: {line}" for line in details[:WHY_LINES] or ["no detail recorded"])
                    if len(details) > WHY_LINES:
                        why.append(f"{key}: {len(details) - WHY_LINES} more")
            out.append(f"{mark}{key}: {text}")
    return out + (["", "Why:", *why] if why else [])


def register(bot: Bot) -> None:
    from .commands import denied, floor

    started = time.monotonic()

    @bot.slash_command(description="Show the bot's gateway latency")
    @floor("view")
    async def ping(ctx: discord.ApplicationContext) -> None:
        if await denied(bot, ctx):
            return
        await ctx.respond(latency(bot.latency), ephemeral=True)

    @bot.slash_command(description="Show bot uptime, commands received, and latency")
    @floor("view")
    async def botstats(ctx: discord.ApplicationContext) -> None:
        if await denied(bot, ctx):
            return
        await ctx.respond(stats(time.monotonic() - started, bot.command_counts, bot.latency) + "\n\n" +
                          "\n".join(collector_lines(bot, time.time())), ephemeral=True)
