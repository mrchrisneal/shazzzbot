"""Confirmed display-setting overrides and private effective-value listings."""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import discord

from . import configstate, paging, schema, stateio

if TYPE_CHECKING:
    from .bot import Bot

CHANGED = "Display settings changed while this request was waiting. Nothing changed; run the command again."
UNKNOWN = "That setting cannot be edited here. Choose a key from the autocomplete list."
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Change:
    action: str
    key: str
    text: str = ""


@dataclass(frozen=True)
class Proposal:
    before: dict[str, Any]
    after: dict[str, Any]
    base: str
    revision: int
    old: Any
    new: Any


def effective(bot: Bot) -> dict[str, Any]:
    raw = configstate.editable(bot.settings.base, bot.settings.values)
    out = {}
    for key, (section, name) in configstate.keys().items():
        root, dot, _leaf = key.partition(".")
        part = raw.get(root, {}) if dot else raw
        out[key] = part[name] if name in part else schema.default(section, name)
    return out


def display(value: Any) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(k, ensure_ascii=False)} = {display(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(display, value)) + "]"
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def brief(value: Any, limit: int = 800) -> str:
    """One audit-safe value; a long one is cut, since the full value stays in /config show."""
    text = paging.escape(display(value))
    if paging.units(text) <= limit:
        return text
    cut = text[:limit]
    while paging.units(cut) > limit or cut.endswith("\\"):
        cut = cut[:-1]
    return f"{cut}... (cut; /config show has the full value)"


def propose(bot: Bot, change: Change) -> Proposal:
    allowed = configstate.keys()
    if change.key not in allowed:
        raise ValueError(UNKNOWN)
    before = copy.deepcopy(bot.settings.values)
    after = copy.deepcopy(before)
    old = effective(bot)[change.key]
    if change.action == "set":
        after[change.key] = configstate.parse(change.text)
    elif change.action == "reset":
        if change.key not in after:
            raise ValueError("That setting has no override.")
        del after[change.key]
    else:
        raise ValueError("Unknown display-setting change.")
    configstate.candidate(bot.settings.base, after)
    root, dot, _leaf = change.key.partition(".")
    raw = configstate.editable(bot.settings.base, after)
    part = raw.get(root, {}) if dot else raw
    section, name = configstate.keys()[change.key]
    new = part[name] if name in part else schema.default(section, name)
    return Proposal(before, after, bot.settings.base, bot.settings.revision, old, new)


def available(bot: Bot) -> str:
    from .commands import NO_AUDIT

    if bot.settings.error:
        return bot.settings.error
    return NO_AUDIT if bot.audit_channel() is None else ""


def authority(bot: Bot, ctx: discord.ApplicationContext, change: Change, proposal: Proposal,
              access: str | None = None) -> str:
    from .commands import refusal

    if error := (refusal(bot, ctx) if access is None else access) or available(bot):
        return error
    if (bot.settings.revision != proposal.revision or bot.settings.values != proposal.before
            or bot.settings.base != proposal.base):
        return CHANGED
    try:
        current = propose(bot, change)
    except (ValueError, TypeError, RecursionError) as invalid:
        return str(invalid)
    return "" if current == proposal else CHANGED


def record(change: Change, outcome: str, started: float) -> None:
    allowed = configstate.keys()
    key = change.key if change.key in allowed else "-"
    action = change.action if change.action in {"set", "reset", "show"} else "-"
    log.info("config %s key=%s outcome=%s ms=%.1f", action, key, outcome, (time.monotonic() - started) * 1000)


async def respond(ctx: discord.ApplicationContext, pages: list[str], *, edit: bool = False) -> None:
    for i, page in enumerate(pages):
        if edit and i == 0:
            await ctx.edit(content=page, view=None, allowed_mentions=discord.AllowedMentions.none())
        else:
            await ctx.respond(page, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


async def transact(bot: Bot, ctx: discord.ApplicationContext, change: Change) -> None:
    from .commands import FAILED, NO_AUDIT, audited, confirm, denied, recheck

    started = time.monotonic()
    if await denied(bot, ctx):
        record(change, "not allowed", started)
        return
    error = available(bot)
    proposal = None
    if not error:
        try:
            proposal = propose(bot, change)
            error = authority(bot, ctx, change, proposal)
        except (ValueError, TypeError, RecursionError) as invalid:
            error = str(invalid)
    if error or proposal is None:
        record(change, "refused", started)
        await respond(ctx, paging.pages([error or "No change to apply."]))
        return
    committed, requested = False, False
    note = f"{change.action} {change.key}: {brief(proposal.old)} -> {brief(proposal.new)}"
    try:
        details = paging.pages(["Before: " + display(proposal.old), "After: " + display(proposal.new)],
                               f"Apply this display-setting change? {change.key}\n")
        confirm_ctx = ctx
        if len(details) > 1:
            await respond(ctx, ["Review the values below before you confirm."])

            async def replace(content: str, **kwargs: Any) -> None:
                kwargs.pop("ephemeral", None)
                await ctx.edit(content=content, allowed_mentions=discord.AllowedMentions.none(), **kwargs)

            confirm_ctx = cast("discord.ApplicationContext", SimpleNamespace(
                author=ctx.author, command=ctx.command, respond=replace, edit=ctx.edit))
        for page in details[:-1]:
            if await denied(bot, ctx, fresh=True):
                record(change, "not allowed", started)
                return
            await respond(ctx, [page])
        if await denied(bot, ctx, fresh=True):
            record(change, "not allowed", started)
            return
        if not await confirm(confirm_ctx, details[-1]):
            record(change, "cancelled", started)
            return
        async with bot.settings.lock:
            error = authority(bot, ctx, change, proposal, await recheck(bot, ctx))
            if not error:
                requested = await audited(bot, ctx.author, "config: requested " + note)
                error = authority(bot, ctx, change, proposal, await recheck(bot, ctx)) if requested else NO_AUDIT
            if not error:
                try:
                    bot.settings.commit(bot, proposal.after)
                except stateio.UncertainSave:
                    error = bot.settings.error
                except (OSError, ValueError, TypeError, RecursionError) as failure:
                    log.error("display override save failed: %s", type(failure).__name__)
                    error = FAILED
                else:
                    committed = True
    except asyncio.CancelledError:
        record(change, "cancelled", started)
        raise
    record(change, "saved" if committed else "not saved", started)
    if requested and not await audited(bot, ctx.author, "config: " + ("saved " if committed else "not saved ") + note):
        log.warning("display override outcome audit failed")
    await respond(ctx, paging.pages(["Display-setting change saved." if committed else error]), edit=True)


def pages(bot: Bot, key: str | None) -> list[str]:
    allowed = configstate.keys()
    if key is not None and key not in allowed:
        return paging.pages([f"No display setting named {key}. Use /config show with no key to list them."])
    lines = []
    if bot.settings.error:
        lines.append(bot.settings.error)
    if bot.settings.ignored:
        lines.append(f"Ignored {bot.settings.ignored} stored settings that are no longer editable.")
    for name, value in effective(bot).items():
        if key is None or name == key:
            source = "override" if name in bot.settings.values else "file"
            lines.append(f"{name} ({source}) = {display(value)}")
    return paging.pages(lines, "Display settings:\n")


def register(bot: Bot) -> None:
    from .commands import autocomplete_filter, denied, floor

    group = bot.create_group("config", "Display settings")

    async def keys(actx: discord.AutocompleteContext) -> list[str]:
        typed = str(actx.value or "").lower()
        allowed = autocomplete_filter(bot, actx)
        setting_keys = configstate.keys()
        return [key for key in setting_keys if typed in key.lower() and allowed(key)][:25]

    @group.command(description="Show effective display settings and where they come from")
    @discord.option("key", str, autocomplete=keys, default=None)
    @floor("admin")
    async def show(ctx: discord.ApplicationContext, key: str | None = None) -> None:
        started = time.monotonic()
        change = Change("show", key or "")
        if await denied(bot, ctx):
            record(change, "not allowed", started)
            return
        await ctx.defer(ephemeral=True)
        for page in pages(bot, key):
            if await denied(bot, ctx, fresh=True):
                return
            await respond(ctx, [page])
        record(change, "shown", started)

    @group.command(description="Override one display setting with a TOML value")
    @discord.option("key", str, autocomplete=keys)
    @floor("admin")
    async def set(ctx: discord.ApplicationContext, key: str, value: str) -> None:
        await transact(bot, ctx, Change("set", key, value))

    @group.command(description="Remove one display override and use its file value")
    @discord.option("key", str, autocomplete=keys)
    @floor("admin")
    async def reset(ctx: discord.ApplicationContext, key: str) -> None:
        await transact(bot, ctx, Change("reset", key))
