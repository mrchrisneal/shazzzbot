from __future__ import annotations

import asyncio
import fnmatch
import io
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Literal, cast

import aiohttp
import discord

from . import bot as B
from . import commands as C
from .docker import Container, Docker
from .maintenance import LOCKED
from .panel import plain

log = logging.getLogger("shazzzbot")
Kind = Literal["stack", "group"]
BATCH_TIMEOUT = 12 * 60


@dataclass
class RunResult:
    restarted: list[str] = field(default_factory=list)
    attempted: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    not_attempted: list[str] = field(default_factory=list)
    aborted: bool = False
    audit_ok: bool = True
    audit_pending: bool = False
    audit_cancelled: bool = False
    stop_reason: str = ""


async def result_audit(bot: B.Bot, ctx: discord.ApplicationContext, message: str, result: RunResult) -> bool:
    previous = result.audit_ok
    result.audit_ok, result.audit_pending = False, True
    try:
        ok = await bot.audit(ctx.author, message)
    except asyncio.CancelledError:
        result.audit_cancelled = True
        raise
    result.audit_pending = False
    result.audit_ok = previous and ok
    return ok


async def reply(ctx: discord.ApplicationContext, text: str, *, edit: bool = False,
                view: discord.ui.View | None = None) -> None:
    options: dict[str, Any] = {"allowed_mentions": discord.AllowedMentions.none(), "view": view}
    if len(text) > 1900:
        if edit:
            await ctx.edit(content="Restart results are attached below.", **options)
            edit = False
        options["file"] = discord.File(io.BytesIO(text.encode()), filename="restart-details.txt")
        text = "Restart details are in the attached file."
    if edit:
        await ctx.edit(content=text, **options)
    else:
        await ctx.respond(text, ephemeral=True, **options)


def blocked(bot: B.Bot, names: list[str]) -> list[str]:
    return [name for name in names if not any(fnmatch.fnmatchcase(name, glob) for glob in bot.cfg.restart_allow)]


def labels(names: list[str]) -> str:
    return ", ".join("`" + " ".join("".join(c if c.isprintable() else " " for c in name).split())[:100]
                     .replace("`", "'") + "`" for name in names)


async def ready(bot: B.Bot, ctx: discord.ApplicationContext, names: list[str], *, single: bool = False) -> bool:
    if await C.denied(bot, ctx):
        return False
    refusal = None
    if not bot.docker:
        refusal = "docker not configured", "Docker is not configured."
    elif not names:
        refusal = "no match", "No containers match."
    elif disallowed := blocked(bot, names):
        refusal = "not in restarts.allow", (f"{labels(names[:1])} is not in restarts.allow." if single else
                                            f"Not in restarts.allow: {labels(disallowed)}. Nothing changed.")
    elif bot.audit_channel() is None:
        refusal = "no audit channel", C.NO_AUDIT
    elif single and bot.containers and not any(c.name == names[0] for c in bot.containers):
        refusal = "not found", f"No container named {labels(names[:1])}."
    if refusal is None:
        return True
    reason, message = refusal
    C.log_refusal(C.name(ctx), reason, "command %s refused: %s", C.name(ctx), reason, logger=log)
    if single:
        await ctx.respond(message, ephemeral=True)
    else:
        await reply(ctx, message)
    return False


async def restart_container(bot: B.Bot, ctx: discord.ApplicationContext, container: str) -> None:
    if not await ready(bot, ctx, [container], single=True):
        return
    started = time.monotonic()
    reported = False

    def report(outcome: str) -> None:
        nonlocal reported
        reported = True
        log.info("container restart %s in %.0f ms", outcome, (time.monotonic() - started) * 1000)

    try:
        await restart_one(bot, ctx, container, report)
    finally:
        if not reported:
            report("raised")


async def restart_one(bot: B.Bot, ctx: discord.ApplicationContext, container: str,
                      report: Callable[[str], None]) -> None:
    docker = cast(Docker, bot.docker)
    if not await C.confirm(ctx, f"Restart {labels([container])}?"):
        report("not confirmed")
        return
    if reason := await C.recheck(bot, ctx):
        report("stopped by maintenance" if reason == LOCKED else "permission changed")
        await ctx.edit(content=reason)
        return
    try:  # a fresh list, so a container renamed since the last poll is never restarted under its old name
        target = next((c for c in await docker.list() if c.name == container), None)
    except (TimeoutError, aiohttp.ClientError) as e:
        log.warning("docker list failed: %s", type(e).__name__)
        target = None
    if not target:
        report("not found")
        await ctx.edit(content=f"{labels([container])} could not be confirmed. Nothing changed.")
        return
    if reason := await C.recheck(bot, ctx):
        report("stopped by maintenance" if reason == LOCKED else "permission changed")
        await ctx.edit(content=reason)
        return
    if blocked(bot, [target.name]):
        report("allowlist changed")
        await ctx.edit(content=f"{labels([target.name])} is not in restarts.allow.")
        return
    if not await bot.audit(ctx.author, f"is restarting `{target.name}`"):
        report("audit failed")
        await ctx.edit(content=C.NO_AUDIT)
        return
    try:
        current = next((c for c in await docker.list() if c.id == target.id), None)
    except (TimeoutError, aiohttp.ClientError) as e:
        log.warning("docker list failed: %s", type(e).__name__)
        current = None
    reason = await C.recheck(bot, ctx)
    if reason == LOCKED:
        report("stopped by maintenance")
        await bot.audit(ctx.author, f"restart of `{target.name}` stopped: maintenance mode")
        await ctx.edit(content=LOCKED)
        return
    if not reason and (current is None or current.name != target.name):
        report("container changed")
        await bot.audit(ctx.author, f"restart of `{target.name}` stopped: container changed or could not be read")
        await ctx.edit(content=f"{labels([target.name])} could not be confirmed. Nothing changed.")
        return
    if reason or blocked(bot, [target.name]):
        report("permission or allowlist changed")
        await bot.audit(ctx.author, f"restart of {labels([target.name])} stopped: permissions or allowlist changed")
        await ctx.edit(content="Not allowed.")
        return
    try:
        await docker.restart(target.id)
    except (TimeoutError, aiohttp.ClientError) as e:
        log.warning("container restart failed: %s", type(e).__name__)
        report("failed")
        await bot.audit(ctx.author, f"restart of `{target.name}` FAILED: {type(e).__name__}")
        await ctx.edit(content=C.FAILED)
        return
    report("done")
    await bot.audit(ctx.author, f"restarted `{target.name}`")
    await ctx.edit(content=f"Restarted `{target.name}`.")


def matches(bot: B.Bot, container: Container, kind: Kind, name: str) -> bool:
    if kind == "stack":
        return bool(name) and container.project == name
    return any(fnmatch.fnmatchcase(container.name, glob) for glob in bot.cfg.restart_groups.get(name, []))


async def confirm(ctx: discord.ApplicationContext, names: list[str]) -> bool:
    view = C.Confirm(ctx.author.id, C.name(ctx))
    await reply(ctx, "Restart these containers?\n" + labels(names), view=view)
    timed_out = await view.wait()
    view.settled(timed_out)
    if timed_out:
        await reply(ctx, "Timed out. Nothing changed.", edit=True)
    return bool(view.ok)


async def run(bot: B.Bot, ctx: discord.ApplicationContext, targets: list[Container],
              kind: Kind, name: str, result: RunResult) -> RunResult:
    docker = cast(Docker, bot.docker)
    for index, target in enumerate(targets):
        try:
            fresh = next((c for c in await docker.list() if c.id == target.id), None)
        except (TimeoutError, aiohttp.ClientError) as error:
            log.warning("docker list failed: %s", type(error).__name__)
            result.aborted = True
            result.stop_reason = "inventory"
            result.not_attempted.extend(item.name for item in targets[index:])
            await result_audit(bot, ctx, "remaining restarts stopped: Docker inventory unavailable", result)
            return result
        member = await C.fetch_member(bot, ctx)
        if reason := C.fresh_refusal(bot, ctx, member):
            result.aborted = True
            result.stop_reason = "maintenance" if reason == LOCKED else "permissions"
            result.not_attempted.extend(item.name for item in targets[index:])
            stop = "maintenance mode" if reason == LOCKED else "permissions changed"
            await result_audit(bot, ctx, f"remaining restarts stopped: {stop}", result)
            return result
        same = fresh and fresh.name == target.name and matches(bot, fresh, kind, name)
        if same and not blocked(bot, [target.name]):
            result.attempted.append(target.name)
            try:
                await docker.restart(target.id)
            except (TimeoutError, aiohttp.ClientError) as error:
                log.warning("container restart failed: %s", type(error).__name__)
                result.failed.append(target.name)
                message = f"restart of {labels([target.name])} FAILED"
            else:
                result.restarted.append(target.name)
                message = f"restarted {labels([target.name])}"
        else:
            result.not_attempted.append(target.name)
            reason = "no longer present in the confirmed selection" if not same else "no longer in restarts.allow"
            message = f"restart of {labels([target.name])} not attempted: {reason}"
        if not await result_audit(bot, ctx, message, result):
            result.aborted = index < len(targets) - 1
            result.not_attempted.extend(item.name for item in targets[index + 1:])
            return result
    return result


async def restart_many(bot: B.Bot, ctx: discord.ApplicationContext, kind: Kind, name: str) -> None:
    targets = list({c.id: replace(c) for c in bot.containers if matches(bot, c, kind, name)}.values())
    names = [c.name for c in targets]
    if not await ready(bot, ctx, names) or not await confirm(ctx, names):
        return
    if reason := await C.recheck(bot, ctx):
        if reason == LOCKED:
            await bot.audit(ctx.author, f"restart-{kind} stopped: maintenance mode")
        else:
            C.log_refusal(C.name(ctx), "permission changed",
                          "command %s refused after confirmation: permission changed", C.name(ctx))
        await reply(ctx, reason, edit=True)
        return
    selection = plain(name, 200)
    description = f"restart-{kind} {selection} ({len(names)} containers)"
    if not await bot.audit(ctx.author, "starting " + description):
        await reply(ctx, C.NO_AUDIT, edit=True)
        return
    result = RunResult()
    note = ""
    try:
        await asyncio.wait_for(run(bot, ctx, targets, kind, name, result), BATCH_TIMEOUT)
    except TimeoutError:
        log.warning("restart-%s timed out", kind)
        finished = set(result.restarted + result.failed + result.not_attempted)
        result.aborted = result.aborted or any(item not in finished for item in names)
        resolved = set(result.restarted + result.failed)
        result.failed.extend(item for item in result.attempted if item not in resolved)
        seen = set(result.attempted + result.not_attempted)
        result.not_attempted.extend(item for item in names if item not in seen)
        note = ("\nRestart result audit timed out." if result.audit_pending else
                "\nRestart sequence timed out; remaining restarts were not confirmed.")
    if result.stop_reason == "maintenance":
        note += "\nMaintenance mode started; the remaining restarts were stopped."
    elif result.stop_reason == "permissions":
        note += "\nPermissions changed; the remaining restarts were stopped."
    elif result.stop_reason == "inventory":
        note += "\nThe Docker inventory could not be read; the remaining restarts were stopped."
    if result.not_attempted:
        log.debug("batch restart skipped %d targets", len(result.not_attempted))
    await result_audit(bot, ctx,
        f"ended {description}: {len(result.restarted)} restarted, {len(result.failed)} failed, "
        f"{len(result.not_attempted)} not attempted", result)
    text = (f"Restarted: {labels(result.restarted) or 'none'}\nFailed: {labels(result.failed) or 'none'}"
            f"\nNot attempted: {labels(result.not_attempted) or 'none'}" + note)
    if not result.audit_ok:
        text += "\nAudit logging failed."
    if result.aborted:
        text += "\nNo further restarts were attempted."
    await reply(ctx, text, edit=True)


def choices(bot: B.Bot, kind: Kind, ctx: discord.AutocompleteContext) -> list[str]:
    names = {c.project for c in bot.containers} if kind == "stack" else set(bot.cfg.restart_groups)
    query = str(ctx.value or "").lower()
    allowed = C.autocomplete_filter(bot, ctx)
    return [name for name in sorted(names)
            if name and len(name) <= 100 and query in name.lower() and allowed(name)][:25]


def register(bot: B.Bot, group: discord.SlashCommandGroup) -> None:
    async def stacks(ctx: discord.AutocompleteContext) -> list[str]:
        return choices(bot, "stack", ctx)

    async def groups(ctx: discord.AutocompleteContext) -> list[str]:
        return choices(bot, "group", ctx)

    @group.command(name="restart-stack", description="Restart all containers in a compose stack")
    @discord.option("stack", str, description="Compose project name", autocomplete=stacks)
    @C.floor("operate")
    async def restart_stack(ctx: discord.ApplicationContext, stack: str) -> None:
        await restart_many(bot, ctx, "stack", stack)

    @group.command(name="restart-group", description="Restart a configured group of containers")
    @discord.option("group", str, description="Configured restart group", autocomplete=groups)
    @C.floor("operate")
    async def restart_group(ctx: discord.ApplicationContext, group: str) -> None:
        await restart_many(bot, ctx, "group", group)
