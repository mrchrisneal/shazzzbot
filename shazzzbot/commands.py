"""Slash commands and the permission and confirm helpers they share."""
from __future__ import annotations

import asyncio
import io
import logging
import math
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar

import aiohttp
import discord

from . import (
    SOURCE_URL,
    __version__,
    botstats,
    burst,
    chartgen,
    charts,
    configcmd,
    delivery,
    discordauth,
    dockercmd,
    doctorcmd,
    maintenance,
    netcmd,
    panel,
    paritycmd,
    perms,
    permscmd,
    ratecmd,
    releases,
    restarts,
    schedulecmd,
    servicecmd,
    speedtestcmd,
    view,
    vmcmd,
)

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger("shazzzbot")
Callback = TypeVar("Callback", bound=Callable[..., Any])


def floor(tier: str | None) -> Callable[[Callback], Callback]:
    if tier is not None and tier not in perms.TIERS:
        raise SystemExit("command has an invalid permission floor")

    def decorate(callback: Callback) -> Callback:
        callback.__dict__["floor"] = tier
        return callback
    return decorate


def registry(bot: Bot) -> tuple[dict[str, str | None], dict[str, dict[str, int]]]:
    floors: dict[str, str | None] = {}
    options: dict[str, dict[str, int]] = {}
    for parent in bot.pending_application_commands:
        leaves = parent.walk_commands() if isinstance(parent, discord.SlashCommandGroup) else [parent]
        for command in leaves:
            if not isinstance(command, discord.SlashCommand):
                continue
            attrs = command.callback.__dict__
            key = command.qualified_name
            if "floor" not in attrs or attrs["floor"] is not None and attrs["floor"] not in perms.TIERS:
                raise SystemExit(f"command {key} has no valid permission floor")
            if key in floors:
                raise SystemExit("duplicate command permission key")
            floors[key] = attrs["floor"]
            options[key] = {}
            for option in command.options:
                if not isinstance(option.name, str) or option.name in options[key]:
                    raise SystemExit("command has invalid permission options")
                options[key][option.name] = option.input_type.value
    if not floors:
        raise SystemExit("command permission registry is empty")
    return floors, options


def tier_allowed(bot: Bot, ctx: discord.ApplicationContext, tier: str, member: discord.Member | None = None) -> bool:
    user = member if member is not None else ctx.author
    roles = {r.id for r in getattr(user, "roles", [])}
    return ctx.guild_id == bot.cfg.guild_id and perms.tier_allowed(
        bot.cfg.perms, bot.perm_groups, tier, user.id, roles)


def can(bot: Bot, ctx: discord.ApplicationContext, member: discord.Member | None = None) -> bool:
    key = getattr(getattr(ctx, "command", None), "qualified_name", None)
    if not isinstance(key, str):
        return False
    data = getattr(getattr(ctx, "interaction", None), "data", None)
    args = perms.invocation(data, key, bot.permission_options)
    return _allowed(bot, member if member is not None else ctx.author, ctx.guild_id, key, args)


def _allowed(bot: Bot, user: discord.Member | discord.User | None, guild_id: int | None, key: str,
             args: dict[str, str], *, any_arguments: bool = False, autocomplete: bool = False) -> bool:
    if user is None or guild_id != bot.cfg.guild_id:
        return False
    roles = {r.id for r in getattr(user, "roles", [])}
    if autocomplete and maintenance.active(bot.maintenance, time.time()) and not perms.tier_allowed(
            bot.cfg.perms, bot.perm_groups, "admin", user.id, roles):
        return False
    return perms.allowed(bot.cfg.perms, bot.perm_groups, bot.floors, key, args, user.id, roles,
                         bot.permission_options, any_arguments=any_arguments)


def can_autocomplete(bot: Bot, interaction: discord.Interaction, key: str) -> bool:
    return _allowed(bot, interaction.user, interaction.guild_id, key, {}, any_arguments=True, autocomplete=True)


def autocomplete_filter(bot: Bot, ctx: discord.AutocompleteContext) -> Callable[[str], bool]:
    command = getattr(ctx, "command", None)
    if command is None:
        return lambda _: False
    key = command.qualified_name
    interaction, focus = ctx.interaction, ctx.focused.name
    args = perms.invocation(interaction.data, key, bot.permission_options)

    def allowed(value: str) -> bool:
        return focus in args and _allowed(bot, interaction.user, interaction.guild_id, key,
                                           {**args, focus: value}, autocomplete=True)
    return allowed


def is_root(bot: Bot, ctx: discord.ApplicationContext, member: discord.Member | None = None) -> bool:
    user = member if member is not None else ctx.author
    roles = {r.id for r in getattr(user, "roles", [])}
    return ctx.guild_id == bot.cfg.guild_id and perms.root(bot.cfg.perms, user.id, roles)


def locked(bot: Bot, ctx: discord.ApplicationContext, member: discord.Member | None = None) -> bool:
    """Maintenance mode is on and this user is not an admin."""
    return maintenance.active(bot.maintenance, time.time()) and not tier_allowed(bot, ctx, "admin", member)


def name(ctx: discord.ApplicationContext) -> str:
    command = getattr(ctx, "command", None)
    return command.qualified_name if command else "unknown"


def refusal(bot: Bot, ctx: discord.ApplicationContext, member: discord.Member | None = None) -> str:
    return maintenance.LOCKED if locked(bot, ctx, member) else "" if can(bot, ctx, member) else "Not allowed."


async def fetch_member(bot: Bot, ctx: discord.ApplicationContext) -> discord.Member | None:
    guild = ctx.guild
    if guild is None or guild.id != bot.cfg.guild_id or ctx.guild_id != guild.id:
        reason = "guild unavailable"
    else:
        try:
            member = await asyncio.wait_for(guild.fetch_member(ctx.author.id), timeout=3)
        except (TimeoutError, OSError, aiohttp.ClientError, discord.HTTPException, discordauth.Blocked) as error:
            reason = type(error).__name__
        else:
            if member is not None and member.id == ctx.author.id:
                return member
            reason = "unexpected member"
    log_refusal(name(ctx), "member " + reason, "command %s member lookup failed: %s", name(ctx), reason,
                level=logging.DEBUG)
    return None


def fresh_refusal(bot: Bot, ctx: discord.ApplicationContext, member: discord.Member | None, *,
                  root_only: str = "") -> str:
    if member is None:
        return "Not allowed."
    text = refusal(bot, ctx, member)
    if not text and root_only and not is_root(bot, ctx, member):
        text = root_only
    if text:
        log_refusal(name(ctx), "fresh permissions", "command %s fresh check refused: permission or maintenance changed",
                    name(ctx),
                    level=logging.DEBUG)
    return text


async def recheck(bot: Bot, ctx: discord.ApplicationContext, *, root_only: str = "") -> str:
    return fresh_refusal(bot, ctx, await fetch_member(bot, ctx), root_only=root_only)


async def denied(bot: Bot, ctx: discord.ApplicationContext, *, fresh: bool = False) -> bool:
    """True, after telling the user, when they may not use this command and its arguments."""
    if fresh:
        error = await recheck(bot, ctx)
        if error:
            await ctx.respond(error, ephemeral=True)
        return bool(error)
    if locked(bot, ctx):
        log_refusal(name(ctx), "maintenance", "command %s refused: maintenance", name(ctx))
        await ctx.respond(maintenance.LOCKED, ephemeral=True)
        return True
    if can(bot, ctx):
        return False
    log_refusal(name(ctx), "not allowed", "command %s refused: not allowed", name(ctx))
    await ctx.respond("Not allowed.", ephemeral=True)
    return True


REFUSAL_LOG_GAP = 60.0
_refusal_logged: dict[tuple[str, str], float] = {}


def log_refusal(command: str, reason: str, message: str, *args: object,
                logger: logging.Logger = log, level: int = logging.INFO) -> None:
    now = time.monotonic()
    key = command, reason
    if now - _refusal_logged.get(key, -math.inf) >= REFUSAL_LOG_GAP:
        _refusal_logged[key] = now
        logger.log(level, message, *args)


class Confirm(discord.ui.View):
    def __init__(self, user_id: int, command: str = "unknown"):
        super().__init__(timeout=30)
        self.user_id = user_id
        self.command = command
        self.ok: bool | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user is not None and interaction.user.id == self.user_id:
            return True
        log_refusal(self.command, "other user", "confirm %s: refused a press from another user", self.command)
        await interaction.response.send_message("This prompt is not yours.", ephemeral=True)
        return False

    def settled(self, timed_out: bool) -> None:
        outcome = "timed out" if timed_out else {True: "confirmed", False: "cancelled", None: "failed"}[self.ok]
        log.info("confirm %s: %s", self.command, outcome)

    async def on_error(self, error: Exception, item: discord.ui.Item, interaction: discord.Interaction) -> None:
        log.error("confirm button failed: %s", type(error).__name__)
        self.stop()
        try:
            if interaction.response.is_done():
                await interaction.followup.send(FAILED, ephemeral=True)
            else:
                await interaction.response.send_message(FAILED, ephemeral=True)
        except discord.HTTPException:
            pass

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def yes(self, _: discord.ui.Button, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(content="Working...", view=None)
        self.ok = True  # only once the edit landed, so a failed press never counts as consent
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def no(self, _: discord.ui.Button, interaction: discord.Interaction) -> None:
        self.ok = False
        await interaction.response.edit_message(content="Cancelled.", view=None)
        self.stop()


async def confirm(ctx: discord.ApplicationContext, prompt: str, *, deferred: bool = False) -> bool:
    view = Confirm(ctx.author.id, name(ctx))
    if deferred:
        await ctx.edit(content=prompt, view=view)
    else:
        await ctx.respond(prompt, view=view, ephemeral=True)
    timed_out = await view.wait()
    view.settled(timed_out)
    if timed_out:
        await ctx.edit(content="Timed out. Nothing changed.", view=None)
    return bool(view.ok)


def images_note(bot: Bot) -> str:
    plan = bot.schedule(time.time()).get(bot.main.channel_id)
    if plan and any(message.image_wanted for message in bot.main.messages):
        return (f" Images follow at {view.clock(plan[0], bot.tz)}." if math.isfinite(plan[0])
                else " Images wait for the rate budget.")
    return ""


NO_AUDIT = "The audit channel is not set or not reachable, so changes are turned off."
FAILED = "That did not work. The details are in the bot log."
AUDIT_WAIT = 10.0
UPDATE_DEADLINE = 60.0
UPDATE_REFRESH = 30.0
INLINE_LIMIT = 1900


async def _update(bot: Bot, ctx: discord.ApplicationContext) -> None:
    if not await bot.audit(ctx.author, "requested bot update check"):
        await ctx.respond(NO_AUDIT, ephemeral=True)
        return
    if await denied(bot, ctx, fresh=True):
        return
    try:
        async with asyncio.timeout(UPDATE_REFRESH):
            await bot._check_release(SOURCE_URL.removeprefix("https://github.com/"))
            if bot.http_session:
                await bot._check_nodes(bot.http_session)
    except TimeoutError:
        log.debug("/update refresh timed out after %.0fs", UPDATE_REFRESH)
        if not await denied(bot, ctx, fresh=True):
            await ctx.respond("Update check timed out.", ephemeral=True)
        return
    text = releases.update_summary(bot)
    if await denied(bot, ctx, fresh=True):
        return
    options: dict[str, Any] = {"ephemeral": True, "allowed_mentions": discord.AllowedMentions.none()}
    if len(text) <= INLINE_LIMIT:
        await ctx.respond(text, **options)
        return
    report = discord.File(io.BytesIO(text.encode()), filename="node-updates.txt")
    try:
        await ctx.respond("Node update details are in the attached file.", file=report, **options)
    finally:
        report.close()


async def audited(bot: Bot, user: discord.User | discord.Member | discord.ClientUser, text: str) -> bool:
    """bot.audit with a time limit; a slow or failed post counts as not posted, so callers fail closed."""
    try:
        return await asyncio.wait_for(bot.audit(user, text), AUDIT_WAIT)
    except (TimeoutError, aiohttp.ClientError, OSError) as e:
        log.warning("audit post failed: %s", type(e).__name__)
        return False


def register(bot: Bot) -> None:
    blowup_until = -math.inf
    blowup_busy = False

    async def container_names(actx: discord.AutocompleteContext) -> list[str]:
        q = str(actx.value or "").lower()
        allowed = autocomplete_filter(bot, actx)
        names = [c.name for c in bot.containers if q in c.name.lower() and allowed(c.name)]
        return [n for n in names if n not in restarts.blocked(bot, [n])][:25]

    panel_cmd = bot.create_group("panel", "Status panel")

    @panel_cmd.command(description="Refresh the status panel now")
    @floor("operate")
    async def refresh(ctx: discord.ApplicationContext) -> None:
        if await denied(bot, ctx):
            return
        await ctx.defer(ephemeral=True)
        if await denied(bot, ctx, fresh=True):
            return
        refusal = ""

        async def allowed() -> bool:
            nonlocal refusal
            reason = await recheck(bot, ctx)
            refusal = refusal or reason
            return not refusal

        await bot.refresh(force_images=True, gate=allowed)
        if refusal:
            log.debug("panel refresh stopped after a wait: permission or maintenance changed")
            await ctx.respond(refusal, ephemeral=True)
            return
        await ctx.respond("Refresh requested." + images_note(bot), ephemeral=True)

    @bot.slash_command(description="Show the primary output privately")
    @floor("view")
    async def status(ctx: discord.ApplicationContext) -> None:
        if await denied(bot, ctx):
            return
        await ctx.defer(ephemeral=True)
        if await denied(bot, ctx, fresh=True):
            return
        embeds, files = await bot.status_reply()
        if await denied(bot, ctx, fresh=True):
            return
        await ctx.respond(embeds=embeds, files=files, ephemeral=True)
        if files:
            bot._image_spacing = delivery.recovered_spacing(bot._image_spacing)
            bot._save_state()

    @bot.slash_command(description="Show the version, license, and source code link")
    @floor(None)
    async def about(ctx: discord.ApplicationContext) -> None:  # open to all: static, and AGPL wants the source offered
        if await denied(bot, ctx):
            return
        await ctx.respond(f"Shazzzbot v{__version__}, licensed AGPL-3.0-or-later. Source: <{SOURCE_URL}>",
                          ephemeral=True)

    @bot.slash_command(description="Show node versions and the terminal commands to update them")
    @floor("admin")
    async def update(ctx: discord.ApplicationContext) -> None:
        try:
            async with asyncio.timeout(UPDATE_DEADLINE):
                if await denied(bot, ctx):
                    return
                await ctx.defer(ephemeral=True)
                if await denied(bot, ctx, fresh=True):
                    return
                await _update(bot, ctx)
        except TimeoutError:
            log.debug("/update reached its %.0fs deadline; the reply is not retried", UPDATE_DEADLINE)

    async def spans(actx: discord.AutocompleteContext) -> list[str]:
        allowed = autocomplete_filter(bot, actx)
        return [span for span in charts.span_choices(str(actx.value or ""), bot.cfg.history_days * charts.DAY)
                if allowed(span)]

    charts_cmd = bot.create_group("charts", "History charts")

    @charts_cmd.command(description="Set the time span the charts cover (5m to 7d)")
    @discord.option("span", str, description="Like 45m or 6h", autocomplete=spans)
    @floor("operate")
    async def window(ctx: discord.ApplicationContext, span: str) -> None:
        if await denied(bot, ctx):
            return
        seconds = charts.parse_span(span)
        if seconds is None:
            await ctx.respond("Use a span from 5m to 7d, like `45m`, `6h` or `3d`.", ephemeral=True)
            return
        if bot.audit_channel() is None:
            await ctx.respond(NO_AUDIT, ephemeral=True)
            return
        await ctx.defer(ephemeral=True)
        if await denied(bot, ctx, fresh=True):
            return
        seconds = min(seconds, bot.cfg.history_days * charts.DAY)
        if not await audited(bot, ctx.author, f"requested chart window {charts.span(seconds)}"):
            await ctx.respond(NO_AUDIT, ephemeral=True)
            return
        if await denied(bot, ctx, fresh=True):
            return
        bot.window = seconds
        bot._save_state()
        await bot.refresh(force_images=True)
        await ctx.respond(f"Charts now cover the last {charts.span(seconds)}." + images_note(bot), ephemeral=True)
        await audited(bot, ctx.author, f"set chart window to {charts.span(seconds)}")

    @bot.slash_command(description="Ping the configured owner five times for attention")
    @discord.option("reason", str, description="Why attention is needed", required=False, default="")
    @floor("operate")
    async def blowup(ctx: discord.ApplicationContext, reason: str = "") -> None:
        nonlocal blowup_until, blowup_busy
        if await denied(bot, ctx):
            return
        target = bot.cfg.blowup_user_id
        if not target:
            await ctx.respond("Blowup is not configured.", ephemeral=True)
            return
        if bot.audit_channel() is None:
            await ctx.respond(NO_AUDIT, ephemeral=True)
            return
        send = getattr(ctx.channel, "send", None)
        if send is None:
            await ctx.respond(FAILED, ephemeral=True)
            return
        now = time.monotonic()
        if blowup_busy:
            await ctx.respond("Blowup is already running.", ephemeral=True)
            return
        if now < blowup_until:
            await ctx.respond(f"Blowup is on cooldown for {math.ceil(blowup_until - now)} seconds.", ephemeral=True)
            return
        blowup_busy = True
        try:
            await ctx.defer(ephemeral=True)
            if await denied(bot, ctx, fresh=True):
                return
            reason = panel.plain(reason, 200)
            if not await audited(bot, ctx.author, f"requested blowup: {reason}"):
                await ctx.respond(NO_AUDIT, ephemeral=True)
                return
            mentions = discord.AllowedMentions(users=[discord.Object(target)], everyone=False, roles=False,
                                               replied_user=False)
            text = f"<@{target}> -- {panel.plain(ctx.author.display_name, 64)}: {reason}"
            for i in range(5):
                if i:
                    await asyncio.sleep(2)
                if await denied(bot, ctx, fresh=True):
                    if i:
                        await ctx.respond(f"Sent {i} of 5 pings.", ephemeral=True)
                    return
                try:
                    await send(text, allowed_mentions=mentions)
                except (OSError, aiohttp.ClientError, discord.HTTPException, discordauth.Blocked) as e:
                    log.error("blowup send failed: %s", type(e).__name__)
                    await ctx.respond(f"Sent {i} of 5 pings.", ephemeral=True)
                    return
                if i == 0:
                    blowup_until = time.monotonic() + 600
                    await ctx.respond("Sending five attention pings.", ephemeral=True)
        finally:
            blowup_busy = False

    docker_cmd = bot.create_group("docker", "Docker containers")

    @docker_cmd.command(description="Restart a container")
    @discord.option("container", str, description="Container name", autocomplete=container_names)
    @floor("operate")
    async def restart(ctx: discord.ApplicationContext, container: str) -> None:
        await restarts.restart_container(bot, ctx, container)

    restarts.register(bot, docker_cmd)
    dockercmd.register(bot, docker_cmd)
    paritycmd.register(bot)
    vmcmd.register(bot)
    ratecmd.register(bot)
    botstats.register(bot)
    burst.register(bot)
    maintenance.register(bot)
    netcmd.register(bot)
    schedulecmd.register(bot)
    servicecmd.register(bot)
    speedtestcmd.register(bot)
    chartgen.register(bot)
    permscmd.register(bot)
    configcmd.register(bot)
    doctorcmd.register(bot)
    bot.floors, bot.permission_options = registry(bot)
