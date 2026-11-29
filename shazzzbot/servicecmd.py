"""/services: every configured service with its state and links."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import discord

from .panel import CRITICAL, FINE, WARNING, fit, plain
from .services import Result, Service

if TYPE_CHECKING:
    from .bot import Bot

WORDS = {FINE: "up", WARNING: "warning", CRITICAL: "down"}
SAFE = re.compile(r"[A-Za-z0-9.:/\[\]-]{1,100}")


def origin(url: str) -> str:
    """scheme://host[:port] of a link, without userinfo, path, query or fragment; "" when it is not a plain web link."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return ""
    host = parts.hostname or ""
    if (parts.scheme not in ("http", "https") or not host or port == 0
            or parts.username is not None or parts.password is not None):
        return ""
    link = f"{parts.scheme}://{f'[{host}]' if ':' in host else host}" + (f":{port}" if port is not None else "")
    return link if SAFE.fullmatch(link) else ""


def line(s: Service, r: Result | None) -> str:
    if r is None:
        state, extra = "not checked yet", []
    else:
        state = WORDS.get(r.level, "warning")
        extra = [plain(r.container, 40)] if r.container not in ("", "ok") else []
        extra += [plain(r.why, 80)] if r.level > FINE and r.why else []
    pairs = ((s.public_url, "public"), (s.vpn_url, "VPN"))
    links = [f"<{link}> ({kind})" for url, kind in pairs if (link := origin(url))]
    return "".join([f"`{state}` {plain(s.name, 60)}", *(f" -- {', '.join(x)}" for x in (extra, links) if x)])


def reply(svcs: list[Service], results: list[Result]) -> str:
    if not svcs:
        return "No services are configured."
    return fit(["Services:", *(line(s, results[i] if i < len(results) else None) for i, s in enumerate(svcs))])


def register(bot: Bot) -> None:
    from .commands import denied, floor

    @bot.slash_command(description="List every configured service with its state and links")
    @floor("view")
    async def services(ctx: discord.ApplicationContext) -> None:
        if await denied(bot, ctx):
            return
        await ctx.respond(reply(bot.cfg.services, bot.svc_results), ephemeral=True,
                          allowed_mentions=discord.AllowedMentions.none())
