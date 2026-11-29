"""Confirmed permission-group transactions and private listings."""
from __future__ import annotations

import asyncio
import copy
import logging
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import discord

from . import paging, perms
from .panel import plain

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger(__name__)
UNREADABLE = ("Group state is unreadable. Fix or delete perms.json in the data folder; "
              "config.toml permissions still apply.")
ROOT_ONLY = "Only a root admin from config.toml may change an admin-level group."
CHANGED = "Permissions changed while this request was waiting. Nothing changed; run the command again."
UNCERTAIN = "The save could not be verified. Group access is turned off. " + UNREADABLE
TIERS = ("none", *perms.TIERS)


@dataclass(frozen=True)
class Change:
    action: str
    name: str
    tier: str = "none"
    member: int = 0
    role: bool = False
    command: str = ""
    option: str | None = None
    value: str | None = None


@dataclass(frozen=True)
class Proposal:
    before: perms.Groups
    after: perms.Groups
    revision: int
    note: str


def row_text(row: dict[str, str]) -> str:
    text = plain(row["command"], len(row["command"]))
    if "option" in row:
        text += " " + plain(row["option"], len(row["option"])) + "=" + plain(row["value"], len(row["value"]))
    return text


def propose(bot: Bot, change: Change) -> Proposal:
    if perms.GROUP_NAME.fullmatch(change.name) is None:
        raise ValueError("Use a group name of 1 to 32 lowercase letters, digits, underscores or hyphens.")
    before = copy.deepcopy(bot.perm_groups)
    if before is None:
        raise ValueError(UNREADABLE)
    after = copy.deepcopy(before)
    name, action = change.name, change.action
    if action == "create":
        if name in after:
            raise ValueError("That group already exists.")
        if len(after) >= 20:
            raise ValueError("There may be at most 20 groups.")
        if change.tier not in TIERS:
            raise ValueError("Use tier none, view, operate or admin.")
        after[name] = {"tier": None if change.tier == "none" else change.tier, "users": [], "roles": [], "grants": []}
        note = f"group `{name}` created: tier {change.tier}"
    else:
        if name not in after:
            raise ValueError("That group does not exist.")
        group = after[name]
        if action == "edit":
            if change.tier not in TIERS:
                raise ValueError("Use tier none, view, operate or admin.")
            new = None if change.tier == "none" else change.tier
            if group["tier"] == new:
                raise ValueError("That group already has this tier.")
            note = f"group `{name}`: tier {group['tier'] or 'none'} -> {change.tier}"
            group["tier"] = new
        elif action == "delete":
            level = "admin-level, " if perms.admin_level(group, bot.floors) else ""
            note = (f"group `{name}` deleted ({level}{len(group['users']) + len(group['roles'])} members, "
                    f"{len(group['grants'])} grants)")
            del after[name]
        elif action in {"add", "remove"}:
            if type(change.member) is not int or change.member < 1 or change.role and change.member == bot.cfg.guild_id:
                raise ValueError("Choose a user or role other than @everyone.")
            members = group["roles" if change.role else "users"]
            if (change.member in members) == (action == "add"):
                raise ValueError("That member is already present." if action == "add"
                                 else "That member is not present.")
            if action == "add" and len(members) >= 25:
                raise ValueError("A group may have at most 25 users and 25 roles.")
            count = len(group["users"]) + len(group["roles"])
            if action == "add":
                members.append(change.member)
            else:
                members.remove(change.member)
            note = (f"group `{name}`: {action} {'role' if change.role else 'user'} {change.member}, "
                    f"{count} -> {len(group['users']) + len(group['roles'])} members")
        elif action in {"grant", "revoke"}:
            row = {"command": change.command}
            if change.option is not None:
                row["option"] = change.option
            if change.value is not None:
                row["value"] = change.value
            error = perms.check_row(bot.floors, bot.permission_options, row)
            if error and not (action == "revoke" and row in group["grants"]):
                raise ValueError(error)
            if (row in group["grants"]) == (action == "grant"):
                raise ValueError("That grant already exists." if action == "grant" else "That grant is not present.")
            if action == "grant" and len(group["grants"]) >= 50:
                raise ValueError("A group may have at most 50 grants.")
            if action == "grant":
                group["grants"].append(row)
            else:
                group["grants"].remove(row)
            note = f"group `{name}`: {action} {row_text(row)}"
        else:
            raise ValueError("Unknown permission change.")
    perms.validate(after, bot.cfg.guild_id)
    return Proposal(before, after, bot.perms_revision, note)


def available(bot: Bot) -> str:
    from .commands import NO_AUDIT

    if bot.perm_groups is None:
        return UNREADABLE
    return NO_AUDIT if bot.audit_channel() is None else ""


def needs_root(bot: Bot, change: Change, proposal: Proposal) -> bool:
    return any(perms.admin_level(state[change.name], bot.floors) for state in (proposal.before, proposal.after)
               if change.name in state)


def authority(bot: Bot, ctx: discord.ApplicationContext, change: Change, proposal: Proposal,
              access: str | None = None) -> str:
    from .commands import can, is_root

    if access:
        return access
    if access is None and not can(bot, ctx):
        return "Not allowed."
    if error := available(bot):
        return error
    if bot.perms_revision != proposal.revision or bot.perm_groups != proposal.before:
        return CHANGED
    if access is None and needs_root(bot, change, proposal) and not is_root(bot, ctx):
        return ROOT_ONLY
    try:
        current = propose(bot, change)
    except ValueError as invalid:
        return str(invalid)
    return "" if current == proposal else CHANGED


def record(change: Change, outcome: str, started: float) -> None:
    name = change.name if perms.GROUP_NAME.fullmatch(change.name) else "-"
    log.info("perms %s group=%s outcome=%s ms=%.1f", change.action, name, outcome, (time.monotonic() - started) * 1000)
    log.debug("perms %s group=%s member=%r command=%r option=%r value=%r", change.action, name,
              change.member, change.command, change.option, change.value)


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
        except ValueError as invalid:
            error = str(invalid)
    if error or proposal is None:
        record(change, "refused", started)
        await ctx.respond(error or "No change to apply.", ephemeral=True,
                          allowed_mentions=discord.AllowedMentions.none())
        return
    committed, requested = False, False
    try:
        if not await confirm(ctx, "Apply this permission change?\n" + proposal.note):
            record(change, "cancelled", started)
            return
        async with bot.perms_lock:
            root_only = ROOT_ONLY if needs_root(bot, change, proposal) else ""
            error = authority(bot, ctx, change, proposal, await recheck(bot, ctx, root_only=root_only))
            if not error:
                requested = await audited(bot, ctx.author, "perms: requested " + proposal.note)
                error = (authority(bot, ctx, change, proposal, await recheck(bot, ctx, root_only=root_only))
                         if requested else NO_AUDIT)
            if not error:
                try:
                    perms.save(bot.perms_path, proposal.after, bot.cfg.guild_id)
                except perms.UncertainSave as failure:
                    bot.perm_groups = None
                    bot.perms_revision += 1
                    log.error("permission group save uncertain: %s", type(failure).__name__)
                    error = UNCERTAIN
                except (OSError, ValueError) as failure:
                    log.error("permission group save failed: %s", type(failure).__name__)
                    error = FAILED
                else:
                    bot.perm_groups = proposal.after
                    bot.perms_revision += 1
                    committed = True
    except asyncio.CancelledError:
        record(change, "cancelled", started)
        raise
    record(change, "saved" if committed else "not saved", started)
    if requested:
        outcome = "saved " if committed else "not saved "
        if not await audited(bot, ctx.author, "perms: " + outcome + proposal.note):
            log.warning("permission group outcome audit failed")
    await ctx.edit(content="Permission change saved." if committed else error, view=None,
                   allowed_mentions=discord.AllowedMentions.none())


def pages(bot: Bot, name: str | None) -> list[str]:
    groups = bot.perm_groups
    if groups is None:
        return [UNREADABLE]
    if name is None:
        lines = ["Permission groups (u=users, r=roles, g=grants)"]
        for group_name, group in groups.items():
            mark = " | admin-level" if perms.admin_level(group, bot.floors) else ""
            lines.append(f"`{group_name}` | {group['tier'] or 'none'} | {len(group['users'])}u "
                         f"{len(group['roles'])}r {len(group['grants'])}g{mark}")
        lines.append("File tiers: " + "; ".join(f"{tier}: {len(bot.cfg.perms.get(tier, {}).get('users', []))} users, "
                     f"{len(bot.cfg.perms.get(tier, {}).get('roles', []))} roles" for tier in perms.TIERS))
        return paging.pages(lines, escaped=True)
    if name not in groups:
        return ["That group does not exist."]
    group = groups[name]
    header = f"Permission group `{name}` (tier {group['tier'] or 'none'})\n"
    lines = ["Users:", *(f"<@{member}>" for member in group['users']), "Roles:",
             *(f"<@&{member}>" for member in group['roles']), "Grants:"]
    for row in group["grants"]:
        stale = " (not a command)" if row["command"] not in bot.floors else ""
        lines.append(row_text(row) + stale)
    return paging.pages(lines, header, escaped=True)


def register(bot: Bot) -> None:
    from .commands import denied, floor, tier_allowed

    group = bot.create_group("perms", "Permission groups and exact command grants")
    manage = group.create_subgroup("group", "Create, edit or delete a permission group")

    async def autocomplete(actx: discord.AutocompleteContext, *, commands: bool = False) -> list[str]:
        who = SimpleNamespace(author=actx.interaction.user, guild_id=actx.interaction.guild_id)
        if who.author is None or not tier_allowed(bot, cast("discord.ApplicationContext", who), "admin"):
            return []
        names = ([key for key, tier in bot.floors.items() if tier is not None and not key.startswith("perms ")]
                 if commands else list(bot.perm_groups or {}))
        typed = str(actx.value or "").lower()
        return [name for name in names if typed in name][:25]

    async def groups(actx: discord.AutocompleteContext) -> list[str]:
        return await autocomplete(actx)

    async def commands(actx: discord.AutocompleteContext) -> list[str]:
        return await autocomplete(actx, commands=True)

    @manage.command(description="Create a permission group")
    @discord.option("tier", str, choices=TIERS, default="none")
    @floor("admin")
    async def create(ctx: discord.ApplicationContext, name: str, tier: str = "none") -> None:
        await transact(bot, ctx, Change("create", name, tier=tier))

    @manage.command(description="Change a permission group's tier")
    @discord.option("name", str, autocomplete=groups)
    @discord.option("tier", str, choices=TIERS)
    @floor("admin")
    async def edit(ctx: discord.ApplicationContext, name: str, tier: str) -> None:
        await transact(bot, ctx, Change("edit", name, tier=tier))

    @manage.command(description="Delete a permission group")
    @discord.option("name", str, autocomplete=groups)
    @floor("admin")
    async def delete(ctx: discord.ApplicationContext, name: str) -> None:
        await transact(bot, ctx, Change("delete", name))

    @group.command(description="Add a user or role to a permission group")
    @discord.option("group", str, autocomplete=groups)
    @discord.option("member", discord.SlashCommandOptionType.mentionable)
    @floor("admin")
    async def add(ctx: discord.ApplicationContext, group: str, member: discord.Member | discord.Role) -> None:
        await transact(bot, ctx, Change("add", group, member=member.id, role=isinstance(member, discord.Role)))

    @group.command(description="Remove a user or role from a permission group")
    @discord.option("group", str, autocomplete=groups)
    @discord.option("member", discord.SlashCommandOptionType.mentionable)
    @floor("admin")
    async def remove(ctx: discord.ApplicationContext, group: str, member: discord.Member | discord.Role) -> None:
        await transact(bot, ctx, Change("remove", group, member=member.id, role=isinstance(member, discord.Role)))

    @group.command(description="Grant one command, optionally for an exact argument")
    @discord.option("group", str, autocomplete=groups)
    @discord.option("command", str, autocomplete=commands)
    @floor("admin")
    async def grant(ctx: discord.ApplicationContext, group: str, command: str,
                    option: str | None = None, value: str | None = None) -> None:
        await transact(bot, ctx, Change("grant", group, command=command, option=option, value=value))

    @group.command(description="Revoke an exact command grant")
    @discord.option("group", str, autocomplete=groups)
    @discord.option("command", str, autocomplete=commands)
    @floor("admin")
    async def revoke(ctx: discord.ApplicationContext, group: str, command: str,
                     option: str | None = None, value: str | None = None) -> None:
        await transact(bot, ctx, Change("revoke", group, command=command, option=option, value=value))

    @group.command(description="List permission groups or show one group in full")
    @discord.option("group", str, autocomplete=groups, default=None)
    @floor("admin")
    async def show(ctx: discord.ApplicationContext, group: str | None = None) -> None:
        started = time.monotonic()
        change = Change("show", group or "")
        if await denied(bot, ctx):
            record(change, "not allowed", started)
            return
        await ctx.defer(ephemeral=True)
        for page in pages(bot, group):
            if await denied(bot, ctx, fresh=True):
                return
            await ctx.respond(page, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        record(change, "shown", started)
