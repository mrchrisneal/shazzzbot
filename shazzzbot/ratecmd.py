"""The /ratelimits command: the learned Discord rate budget, shown privately."""
from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import discord

from . import paging, rateevents, view

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .bot import Bot

LIMIT = 2000
MAJOR = re.compile(r"/(channels|guilds|webhooks)/(\d+)$")


def rate(value: float | None) -> str:
    if value is None or not math.isfinite(value) or value <= 0:
        return "none"
    return f"{value:.2f}/s" if value >= 1 else f"1 per {1 / value:.0f}s"


def where(route: str, rate_channel: Callable[[int], str] | None = None,
          known_channels: set[int] | None = None) -> str:
    match = MAJOR.search(route)
    if not match:
        return route
    kind, num = match.groups()
    label = f"<#{num}>" if kind == "channels" else kind[:-1]
    if (kind == "channels" and rate_channel is not None and rate_channel(int(num)) == "other"
            and int(num) not in (known_channels or set())):
        label = "removed channel"
    return f"{route[:match.start()]} in {label}"


def line(key: str, row: dict[str, Any], tz: Any,
         rate_channel: Callable[[int], str] | None = None, known_channels: set[int] | None = None) -> str:
    route = key.split("|", 1)[0]
    last = row.get("last_429") or 0
    parts = [f"target {rate(row.get('target_rate'))}"]
    if row.get("header_limit") and (row.get("window") or 0) >= 1:
        parts.append(f"limit {row['header_limit']} per {row.get('window') or 0:g}s")
    if row.get("buffer") is not None:
        parts.append(f"buffer {row['buffer']}, {row.get('remaining')} left")
    parts.append(f"{row.get('429_count', 0)} x 429" + (f", last {view.clock(last, tz)}" if last else ""))
    if row.get("scope"):
        parts.append(f"scope {row['scope']}")
    if row.get("divergent"):
        parts.append("media and text differ")
    return f"**{row.get('class', '?')}** `{where(route, rate_channel, known_channels)}`\n" + ", ".join(parts)


def duration(value: float | None) -> str:
    return "-" if value is None else f"{value:.2g}"


def event_line(event: rateevents.Event, tz: Any, alias: str) -> str:
    activity = event.activity
    label = ("audit:" + activity.command if activity.kind == "audit" and activity.command else
             "notice:" + activity.notice if activity.notice else
             "/" + activity.command if activity.command else activity.kind)
    label = label[:23] + "~" if len(label) > 24 else label
    sections = "".join(dict(zip(rateevents.SECTIONS, "SHDV CAMTFE".replace(" ", ""), strict=True))[s]
                       for s in activity.sections)
    where = (activity.channel + (f"p{activity.packet}" if activity.packet else "")
             + (f"[{sections}]" if sections else ""))
    method, _, path = event.route.partition(" ")
    paths = {"message": "msg", "messages": "msgs", "bulk-delete": "bulk", "interaction": "int",
             "webhook": "wh", "webhook-message": "whmsg", "command-permissions": "perm", "commands": "cmds",
             "member": "mem", "gateway": "gate", "self": "self", "channel": "chan"}
    operation = {("PATCH", "message"): "edit", ("POST", "messages"): "post", ("GET", "messages"): "hist",
                 ("DELETE", "message"): "del", ("POST", "bulk-delete"): "purge", ("POST", "interaction"): "reply",
                 ("POST", "webhook"): "follow"}.get((method, path), method[:1] + ":" + paths.get(path, "other"))
    result = {"pending": "retry", "success": "ok", "http-failure": "HTTP", "cancelled": "cancel", "timeout": "TO?",
              "untraced": "trace?", "interrupted": "restart", "unknown": "?"}[event.result]
    scope = {"user": "U", "shared": "S", "global": "G", "unknown": "?"}[event.scope]
    at = datetime.fromtimestamp(event.at, tz or UTC).strftime("%m/%d %H:%M:%S")
    return (f"{at} {where} {label} {'M' if event.media else 'T'}{scope} {operation} {alias} "
            f"H{duration(event.header)}/B{duration(event.body)} {result} "
            f"I{duration(event.before)}>{duration(event.after)} "
            f"M{duration(event.image_before)}>{duration(event.image_after)}")


def report(summary: dict[str, dict[str, Any]], tz: Any, history: rateevents.History,
           rate_channel: Callable[[int], str] | None = None, known_channels: set[int] | None = None) -> str:
    if not summary and not history.items and not history.unavailable:
        return "No rate data yet. The budget learns from Discord replies as the panel updates."
    recent = []
    if history.unavailable:
        recent.append("Rate-limit history unavailable.")
    if history.items:
        zone = getattr(tz, "key", None) or str(tz or "UTC")
        recent += ["Recent 429s (" + zone[:24] + "; newest first):",
                   "o=output p=packet M/T=media/text U/S/G=scope",
                   ("H/B=retry sec I=learned sec M=spacing sec; a>b=before>after; "
                    "TO?=timeout trace?=untraced ?=unknown")]
        aliases: dict[str, str] = {}
        for event in reversed(history.items):
            alias = aliases.setdefault(event.bucket, f"b{len(aliases) + 1}") if event.bucket else "-"
            recent.append(event_line(event, tz, alias))
    elif not history.unavailable:
        recent.append("No 429 details kept; the counts below are totals since tracking began."
                      if any(row.get("429_count") for row in summary.values()) else "No observed 429s.")
    header = "Discord rate budget (keeps a 10% buffer under each learned limit):"
    merged: dict[str, dict[str, Any]] = {}
    for key, row in summary.items():
        base = key.rsplit("|", 1)[0] if key.rsplit("|", 1)[-1] in {"user", "shared", "global"} else key
        if base not in merged:
            merged[base] = dict(row)
            continue
        prior = merged[base]
        prior["429_count"] = max(prior.get("429_count") or 0, row.get("429_count") or 0)
        prior["last_429"] = max(prior.get("last_429") or 0, row.get("last_429") or 0)
        if prior.get("target_rate") is None or (row.get("target_rate") is not None
                                                and row["target_rate"] < prior["target_rate"]):
            prior["target_rate"] = row["target_rate"]
        if not prior.get("scope"):
            prior["scope"] = row.get("scope")
    rows = sorted(merged.items(), key=lambda kv: (-(kv[1].get("429_count") or 0), kv[0]))
    out = ([*recent, header] if history.items or history.unavailable else [header, *recent])
    rendered = list(dict.fromkeys(line(key, row, tz, rate_channel, known_channels) for key, row in rows))
    if len(rendered) < len(rows):
        log.debug("ratelimits: %d rows render alike; listed as %d", len(rows), len(rendered))
    for i, text in enumerate(rendered):
        omission = f"...and {len(rendered) - i - 1} more."
        if paging.units("\n".join([*out, text, omission])) > LIMIT:
            out.append(f"...and {len(rendered) - i} more.")
            break
        out.append(text)
    return "\n".join(out)


def register(bot: Bot) -> None:
    from .commands import denied, floor

    @bot.slash_command(description="Show recent Discord rate limits and the learned budget")
    @floor("view")
    async def ratelimits(ctx: discord.ApplicationContext) -> None:
        if await denied(bot, ctx):
            return
        known = {board.channel_id for board in bot.boards} | bot.command_channels()
        if bot.cfg.audit_channel_id:
            known.add(bot.cfg.audit_channel_id)
        await ctx.respond(report(bot.rate_budget.summary(), bot.tz, bot.rate_budget.events, bot.rate_channel, known),
                          ephemeral=True,
                          allowed_mentions=discord.AllowedMentions.none())
