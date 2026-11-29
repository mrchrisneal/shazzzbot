"""Confirmed VM actions through the host helper's fixed action list."""
from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from weakref import WeakValueDictionary

import discord

from . import helperclient, paging, restarts
from .helper.security import target_name
from .maintenance import LOCKED

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger(__name__)
ACTIONS = {"start": ("starting", "Started", "Start"),
           "shutdown": ("requesting shutdown of", "Shutdown requested for", "Shut down"),
           "restart": ("restarting", "Restarted", "Restart"),
           "pause": ("pausing", "Paused", "Pause"),
           "resume": ("resuming", "Resumed", "Resume"),
           "force-stop": ("force stopping", "Force stopped", "Force stop (like pulling the power)")}


async def perform(bot: Bot, ctx: discord.ApplicationContext, action: str, name: str,
                  locks: WeakValueDictionary[str, asyncio.Lock]) -> None:
    from . import commands as C

    async def refuse(reason: str, text: str) -> None:
        C.log_refusal("vm " + action, reason, "vm %s refused: %s", action, reason, logger=log)
        await ctx.respond(text, ephemeral=True)

    if await C.denied(bot, ctx):
        return
    if bot.cfg.helper is None:
        await refuse("no helper", "The host helper is not set up.")
        return
    if bot.audit_channel() is None:
        await refuse("no audit channel", C.NO_AUDIT)
        return
    try:
        name = target_name(name)
    except ValueError:
        await refuse("invalid name", "Give an exact VM name of 1-128 characters, with no leading '-', controls or '/'.")
        return
    verb, done, prompt = ACTIONS[action]
    label = restarts.labels([name])
    if not await C.confirm(ctx, f"{prompt} VM {label}?"):
        return
    lock = locks.setdefault(name, asyncio.Lock())
    async with lock:
        text = await C.recheck(bot, ctx)
        why = ("locked" if text == LOCKED else "not allowed") if text else ""
        if not why and not await C.audited(bot, ctx.author, f"is {verb} VM {label}"):
            why, text = "audit failed", C.NO_AUDIT
        if not why and (text := await C.recheck(bot, ctx)):
            why = "locked" if text == LOCKED else "not allowed"
        if why:
            C.log_refusal("vm " + action, why, "vm %s refused after confirm: %s", action, why, logger=log)
            await ctx.edit(content=text, allowed_mentions=discord.AllowedMentions.none())
            return
        started = time.monotonic()
        log.debug("vm %s target=%r", action, name)
        try:
            result = await helperclient.act(bot.cfg.helper, "vm." + action, {"name": name})
            if result.rc == 0:
                outcome, text = "success", f"{done} VM {label}."
            else:
                outcome = f"exit {result.rc}"
                text = f"VM action failed (exit {result.rc})."
                log.warning("vm %s failed: exit %d", action, result.rc)
        except helperclient.Error as exc:
            outcome = exc.reason
            C.log_refusal("vm " + action, "helper " + exc.reason, "vm %s refused: %s", action, exc.reason,
                          logger=log, level=logging.WARNING)
            if isinstance(exc, helperclient.ProtocolMismatch):
                log.warning("vm helper protocol mismatch: expected %d, received %d", exc.expected, exc.received)
            refused = "The host helper refused it. Check that vm is in its enabled list and the VM name is exact."
            text = (refused if exc.reason == "refused" else "The host helper is busy." if exc.reason == "busy" else
                    "The host helper did not answer in time. The action may still complete; check the VM state."
                    if exc.reason == "timeout" else "The host helper could not complete the action.")
        log.info("vm %s: %s in %.0fms", action, outcome, (time.monotonic() - started) * 1000)
        if not await C.audited(bot, ctx.author, f"VM {label} {action}: {outcome}"):
            text += " Audit logging failed."
        await ctx.edit(content=text, allowed_mentions=discord.AllowedMentions.none())


def register(bot: Bot) -> None:
    from .commands import can, floor, locked

    group = bot.create_group("vm", "VM actions through the host helper")
    locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def add(action: str) -> None:
        async def vm_names(actx: discord.AutocompleteContext) -> list[str]:
            interaction = actx.interaction
            if interaction.user is None or interaction.guild_id != bot.cfg.guild_id \
                    or bot.cfg.helper is None:
                return []
            inventory = bot.vms
            if bot.cfg.host_source == "api":
                inventory = bot.api_source.cached_vms() if bot.api_source is not None else None
            if inventory is None:
                return []
            states = ("stopped",) if action == "start" else ("paused",) if action == "resume" else ("running", "paused")
            allowed = set(bot.cfg.vms_allow)
            typed = str(actx.value or "").casefold()
            choices = []
            for name in sorted(name for state in states for name in inventory[state]):
                if typed not in name.casefold() or allowed and name not in allowed or paging.units(name) > 100:
                    continue
                data = {"name": "vm", "options": [{"name": action, "type": 1,
                         "options": [{"name": "name", "type": 3, "value": name}]}]}
                who = SimpleNamespace(author=interaction.user, guild_id=interaction.guild_id,
                    command=SimpleNamespace(qualified_name="vm " + action), interaction=SimpleNamespace(data=data))
                context = cast("discord.ApplicationContext", who)
                if not locked(bot, context) and can(bot, context):
                    choices.append(name)
                if len(choices) == 25:
                    break
            return choices

        @group.command(name=action, description=f"{ACTIONS[action][2]} a VM")
        @discord.option("name", str, description="Exact VM name", max_length=128, autocomplete=vm_names)
        @floor("admin")
        async def command(ctx: discord.ApplicationContext, name: str) -> None:
            await perform(bot, ctx, action, name, locks)

    for action in ACTIONS:
        add(action)
