from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING

import aiohttp
import discord

from . import schema
from .helper.constants import version_number

if TYPE_CHECKING:
    from .bot import Bot, Node

MAX_BYTES = 65536
MAX_RETRY_AFTER = 3600.0
TIMEOUT = 10.0
SUMMARY_LIMIT = 256 * 1024
log = logging.getLogger("shazzzbot")
_cached: dict[str, tuple[str, str]] = {}


@dataclass(frozen=True)
class Check:
    tag: str | None
    error: str | None
    retry_after: float = 0.0


def retry_after(raw: str | None, now: float) -> float:
    if raw is None:
        return 0.0
    try:
        seconds = float(raw)
    except ValueError:
        try:
            date = parsedate_to_datetime(raw)
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            seconds = date.timestamp() - now
        except (ValueError, OverflowError):
            return 0.0
    return max(0.0, min(MAX_RETRY_AFTER, seconds)) if math.isfinite(seconds) else 0.0


async def fetch(http: aiohttp.ClientSession, repo: str) -> Check:
    retry = 0.0
    try:
        url = f"https://api.github.com/repos/{repo}/releases/latest"
        etag, cached = _cached.get(repo, ("", ""))
        headers = {"If-None-Match": etag} if etag else {}
        async with asyncio.timeout(TIMEOUT), http.get(url, headers=headers) as response:
            retry = retry_after(response.headers.get("Retry-After"), time.time())
            if response.status == 304 and cached:
                return Check(cached, None)
            if response.status != 200:
                return Check(None, f"HTTP {response.status}", retry)
            data = bytearray()
            async for chunk in response.content.iter_chunked(16384):
                if len(data) + len(chunk) > MAX_BYTES:
                    return Check(None, "response too large", retry)
                data.extend(chunk)
            body = json.loads(data)
            tag = body.get("tag_name") if isinstance(body, dict) else None
            if not isinstance(tag, str):
                return Check(None, "invalid release data", retry)
            version_number(tag)
            if response.headers.get("ETag"):
                _cached[repo] = (response.headers["ETag"], tag)
            else:
                _cached.pop(repo, None)
            return Check(tag, None)
    except TimeoutError:
        return Check(None, "timeout", retry)
    except aiohttp.ClientError:
        return Check(None, "network error", retry)
    except (ValueError, RecursionError):
        return Check(None, "invalid release data", retry)


def newer(tag: str, current: str) -> bool:
    """True when release tag `tag` (v1.2.3) is a higher version than `current`."""
    try:
        return version_number(tag) > version_number(current)
    except ValueError:
        return False


def update_report(bot: Bot, node: Node) -> str:
    setting = bot.cfg.node_updates.get(node.key, {})
    current = bot._node_hostname() if bot.cfg.host_source == "api" and node.key in ("bot", "helper") \
        else node.hostname
    hostname = setting.get("hostname", current).replace("`", "'")[:253]
    kind = node.key if node.key in {"bot", "helper"} else "relay"
    label = f"**NODE:** {kind} on `{hostname}`"
    text = f"{label}\n{node.current_text()}"
    latest = bot.latest_release
    if latest is None:
        text += "Latest public release: unavailable."
    else:
        label = "Latest known public release" if bot._release_error else "Latest public release"
        text += f"{label}: {discord.utils.escape_markdown(latest[:64])}\n"
        needed = node.update_needed(latest)
        text += ("Version comparison unavailable." if needed is None else
                 "Update available." if needed else
                 "No newer release in last-known result." if bot._release_error else "No update available.")
    if bot._release_checked is not None:
        stamp = datetime.fromtimestamp(bot._release_checked, bot.tz).strftime("%Y-%m-%d %I:%M %p %Z")
        text += f"\nRelease check: {stamp} - {bot._release_error or 'ok'}."
    command = setting.get("command")
    if node.key == "helper" and not command:
        command = schema.update_command(helper=True)
    if command:
        run_on = setting.get("run_on") or hostname
        text += f"\nRun on `{run_on}`:\n```\n{command}\n```"
    else:
        text += "\nUpdate command not configured (node_updates)."
    if node.key == "helper":
        if latest is not None and node.bundle_version is not None and newer(latest, node.bundle_version):
            text += "\nFull helper bundle update required."
        if setting.get("command"):
            text += "\nFull helper bundle: run the verified release installer with --upgrade --helper on this host."
    return text


def update_summary(bot: Bot) -> str:
    """Every node's report in inventory order; past SUMMARY_LIMIT whole reports are dropped and counted."""
    nodes = bot.node_inventory()
    kept: list[str] = []
    used = 0
    for node in nodes:
        block = bot.update_report(node)
        used += len(block.encode()) + 2
        if used > SUMMARY_LIMIT - 64:
            break
        kept.append(block)
    text = "\n\n".join(kept)
    if omitted := len(nodes) - len(kept):
        log.debug("Update summary omitted %d of %d node reports at the size limit", omitted, len(nodes))
        text += f"\n\n{omitted} more node report{'s' if omitted != 1 else ''} omitted (size limit)."
    return text
