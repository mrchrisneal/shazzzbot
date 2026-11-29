"""Permissioned one-container start, stop and one-shot stats commands."""
from __future__ import annotations

import logging
import socket
import time
from typing import TYPE_CHECKING, Literal, cast

import aiohttp
import discord

from . import restarts
from .docker import Container, Docker, Stats
from .maintenance import LOCKED
from .panel import size

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger(__name__)
Action = Literal["start", "stop", "stats"]
ERRORS = (TimeoutError, aiohttp.ClientError, OSError)


def stats_line(name: str, stats: Stats) -> str:
    def amount(value: int | None) -> str:
        return "-" if value is None else size(value / 1024)

    cpu = "-" if stats.cpu is None else f"{stats.cpu:.1f}%"
    pids = "-" if stats.pids is None else str(stats.pids)
    return (f"{restarts.labels([name])} -- CPU {cpu}  RAM {amount(stats.memory)}/{amount(stats.limit)}  "
            f"Net down {amount(stats.rx)} up {amount(stats.tx)}  Disk R {amount(stats.read)} "
            f"W {amount(stats.write)}  PIDs {pids}")


def stop_refusal(rows: list[Container], target: Container) -> tuple[str, str]:
    """(reason code, reply), or two empty strings when the stop may go ahead."""
    own = [row for row in rows if row.id[:12] == socket.gethostname()]
    if len(own) != 1:
        return "no identity", "Cannot identify this bot's container. Stopping containers is turned off."
    if not own[0].project:
        return "no project", "This bot has no compose project. Stopping containers is turned off."
    if target.project == own[0].project:
        return "own project", "Cannot stop containers in this bot's compose project."
    return "", ""


def _outcome(action: Action, outcome: str, started: float) -> None:
    log.info("docker %s: %s in %.0fms", action, outcome, (time.monotonic() - started) * 1000)


async def perform(bot: Bot, ctx: discord.ApplicationContext, name: str, action: Action) -> None:
    from . import commands as C

    if not await restarts.ready(bot, ctx, [name], single=True):
        return
    started = time.monotonic()
    if action == "stop":
        if not await C.confirm(ctx, f"Stop {restarts.labels([name])}?"):
            _outcome(action, "not confirmed", started)
            return
    else:
        await ctx.defer(ephemeral=True)
    docker = cast(Docker, bot.docker)

    async def edit(text: str) -> None:
        await ctx.edit(content=text, view=None, allowed_mentions=discord.AllowedMentions.none())

    if refusal := await C.recheck(bot, ctx):
        _outcome(action, "maintenance" if refusal == LOCKED else "permission changed", started)
        await edit(refusal)
        return
    try:
        rows = await docker.list()
    except ERRORS as exc:
        log.warning("docker %s inventory failed: %s", action, type(exc).__name__)
        await edit("The container could not be confirmed. Nothing changed.")
        _outcome(action, "inventory failed", started)
        return
    target = next((row for row in rows if row.name == name), None)
    if target is None:
        await edit(f"{restarts.labels([name])} could not be confirmed. Nothing changed.")
        _outcome(action, "not found", started)
        return
    reason, refusal = stop_refusal(rows, target) if action == "stop" else ("", "")
    if restarts.blocked(bot, [target.name]):
        reason, refusal = "not in restarts.allow", f"{restarts.labels([target.name])} is not in restarts.allow."
    if refusal:
        await edit(refusal)
        _outcome(action, f"refused: {reason}", started)
        return
    if action == "start" and target.state == "running":
        await edit(f"{restarts.labels([target.name])} is already running.")
        _outcome(action, "already running", started)
        return
    if action != "start" and target.state != "running":
        await edit(f"{restarts.labels([target.name])} is not running.")
        _outcome(action, "not running", started)
        return
    verb = {"start": "starting", "stop": "stopping", "stats": "reading stats"}[action]
    if refusal := await C.recheck(bot, ctx):
        _outcome(action, "maintenance" if refusal == LOCKED else "permission changed", started)
        await edit(refusal)
        return
    if action != "stats" and not await C.audited(bot, ctx.author, f"is {verb} {restarts.labels([target.name])}"):
        await edit(C.NO_AUDIT)
        _outcome(action, "audit failed", started)
        return
    current: Container | None = target
    if action != "stats":
        try:
            current = next((row for row in await docker.list() if row.id == target.id), None)
        except ERRORS as exc:
            log.warning("docker %s inventory failed: %s", action, type(exc).__name__)
            current = None
    refusal = await C.recheck(bot, ctx) if action != "stats" else ""
    if not refusal and (current is None or current.name != target.name):
        await C.audited(bot, ctx.author,
                        f"{action} of {restarts.labels([target.name])} stopped: container changed or could not be read")
        await edit(f"{restarts.labels([target.name])} could not be confirmed. Nothing changed.")
        _outcome(action, "container changed", started)
        return
    if refusal == LOCKED:
        await C.audited(bot, ctx.author, f"{action} of {restarts.labels([target.name])} stopped: maintenance mode")
        _outcome(action, "maintenance", started)
        await edit(LOCKED)
        return
    if refusal:
        _outcome(action, "permission changed", started)
        await edit(refusal)
        return
    if restarts.blocked(bot, [target.name]):
        await edit(f"{restarts.labels([target.name])} is not in restarts.allow.")
        _outcome(action, "allowlist changed", started)
        return
    result = ""
    try:
        if action == "stats":
            text = stats_line(target.name, await docker.stats(target.id))
        else:
            await (docker.start(target.id) if action == "start" else docker.stop(target.id))
            done = "Started" if action == "start" else "Stopped"
            text = f"{done} {restarts.labels([target.name])}."
            result = f"{done.lower()} {restarts.labels([target.name])}"
    except ERRORS as exc:
        log.warning("docker %s failed: %s", action, type(exc).__name__)
        text = C.FAILED
        result = f"{action} of {restarts.labels([target.name])} FAILED: {type(exc).__name__}"
        _outcome(action, "failed", started)
    else:
        _outcome(action, "success", started)
    audit_ok = action == "stats" or await C.audited(bot, ctx.author, result)
    await edit(text if audit_ok else text + " Audit logging failed.")


def register(bot: Bot, group: discord.SlashCommandGroup) -> None:
    from .commands import autocomplete_filter, floor

    def complete(running: bool):
        async def choices(ctx: discord.AutocompleteContext) -> list[str]:
            query = str(ctx.value or "").lower()
            allowed = autocomplete_filter(bot, ctx)
            return [row.name for row in bot.containers if (row.state == "running") == running
                    and query in row.name.lower() and len(row.name) <= 100
                    and not restarts.blocked(bot, [row.name]) and allowed(row.name)][:25]
        return choices

    @group.command(description="Start one stopped container")
    @discord.option("container", str, description="Container name", autocomplete=complete(False))
    @floor("operate")
    async def start(ctx: discord.ApplicationContext, container: str) -> None:
        await perform(bot, ctx, container, "start")

    @group.command(description="Stop one running container after confirmation")
    @discord.option("container", str, description="Container name", autocomplete=complete(True))
    @floor("operate")
    async def stop(ctx: discord.ApplicationContext, container: str) -> None:
        await perform(bot, ctx, container, "stop")

    @group.command(description="Read one running container's current resource usage")
    @discord.option("container", str, description="Container name", autocomplete=complete(True))
    @floor("operate")
    async def stats(ctx: discord.ApplicationContext, container: str) -> None:
        await perform(bot, ctx, container, "stats")
