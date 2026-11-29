"""Read-only diagnostics for Discord permissions and the host source."""
from __future__ import annotations

import asyncio
import copy
import logging
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import aiohttp
import discord

from . import discordauth, paging, perms

if TYPE_CHECKING:
    from .bot import Bot

Severity = Literal["info", "problem", "warning", "unchecked"]
Rules = dict[tuple[int, int], bool]
TIMEOUT = 10.0
SYNC_WAIT = 60.0
USER_LIMIT = 25
ERRORS = (discord.HTTPException, discordauth.Blocked, TimeoutError, aiohttp.ClientError, OSError)
log = logging.getLogger(__name__)
CHANNEL_FLAGS = {"view_channel": "View Channel", "send_messages": "Send Messages", "embed_links": "Embed Links",
                 "attach_files": "Attach Files", "read_message_history": "Read Message History",
                 "manage_messages": "Manage Messages"}
HOST_CHECKS = {
    "Info": ("API identity", "info"),
    "Metrics": ("CPU and memory", "metrics"),
    "Network": ("Network", "network"),
    "Array": ("Array", "array"),
    "ParityStatus": ("Parity status", "parity"),
    "Vms": ("VM inventory", "vms"),
    "Archive": ("Event archive", "archive"),
    "Telemetry": ("Helper telemetry", "telemetry"),
}
HOST_FIXES: dict[str, tuple[Severity, str]] = {
    "tls": ("problem", "TLS verification failed. Check the server certificate and the TLS settings."),
    "refused": ("problem", "Access denied. Check the Unraid API key in .env and its read permissions."),
    "unsupported version": ("problem", ("Use Unraid 7.2.8 with API 4.36.1 or Unraid 7.3.3 with API 4.37.5 "
                                        "or a supported newer version.")),
    "unsupported": ("warning", "This read uses fields the installed API does not support. Check the API version."),
    "malformed": ("warning", "The API returned invalid data. Check the response on the Unraid server."),
    "missing": ("warning", "The API replied with missing data. Check this measurement on the Unraid server."),
    "stale": ("warning", "No fresh data. Check whether this read is still working on the Unraid server."),
    "timeout": ("warning", "The read timed out. Check the connection and try again."),
    "oversize": ("warning", "The response exceeded the size limit. Check the amount of data on the Unraid server."),
    "redirect": ("problem", "The endpoint redirected the request. Check the HTTPS origin in config.toml."),
    "graphql": ("warning", "The API rejected this query. Check the read permissions and the server log."),
    "unavailable": ("warning", "The read failed. Check the connection and the server log."),
    "unchecked": ("unchecked", "No result yet. Check the API identity and run /doctor again."),
}
TELEMETRY_FIXES: dict[str, tuple[Severity, str]] = {
    "refused": ("warning", "The helper refused this read. Check its key and whether telemetry is enabled."),
    "stale": ("warning", "No fresh telemetry. Check the host helper."),
    "oversize": ("warning", "Telemetry exceeded the response limit. Check the host helper."),
    "malformed": ("warning", "The helper returned invalid telemetry. Check the host helper."),
    "timeout": ("warning", "The telemetry read timed out. Check the host helper."),
    "unchecked": ("unchecked", "No telemetry result yet. Check the API identity and the host helper."),
    "unavailable": ("warning", "The telemetry read failed. Check the host helper and socket."),
}


@dataclass(frozen=True)
class Finding:
    severity: Severity
    where: str
    fix: str
    check: str = "configuration"


@dataclass(frozen=True)
class Command:
    name: str
    leaves: tuple[str, ...]
    id: int | None
    default: int | None
    known: bool


@dataclass(frozen=True)
class Snapshot:
    guild: discord.Guild | None
    guild_id: int
    app_id: int | None
    channels: dict[int, Any]
    boards: set[int]
    commands: set[int]
    audit: int | None
    cleanup: bool
    tiers: dict
    groups: perms.Groups | None
    floors: dict[str, str | None]
    options: dict[str, dict[str, int]]
    roles: dict[int, int]
    role_ids: set[int]
    users: set[int]
    roots: tuple[Command, ...]

    @classmethod
    def take(cls, bot: Bot) -> Snapshot:
        guild = bot.get_guild(bot.cfg.guild_id)
        tiers, groups = copy.deepcopy(bot.cfg.perms), copy.deepcopy(bot.perm_groups)
        principals = [*tiers.values(), *(groups or {}).values()]
        role_ids = {rid for p in principals for rid in p.get("roles", [])}
        users = {uid for p in principals for uid in p.get("users", [])}
        boards = {b.channel_id for b in bot.boards}
        commands = set(bot.command_channels())
        audit = bot.cfg.audit_channel_id
        channels = {cid: bot.get_channel(cid) for cid in boards | commands | ({audit} if audit else set())}
        floors = dict(bot.floors)
        parents = {}
        for parent in [*bot.pending_application_commands, *bot.application_commands]:
            if parent.name not in parents or parent.id is not None:
                parents[parent.name] = parent
        roots = []
        for name in dict.fromkeys(key.split()[0] for key in floors):
            parent = parents.get(name)
            default = parent.default_member_permissions if parent is not None else None
            known = parent is not None and (default is None or isinstance(default, discord.Permissions))
            roots.append(Command(name, tuple(k for k in floors if k.split()[0] == name),
                                 _maybe_id(parent.id) if parent is not None else None,
                                 default.value if isinstance(default, discord.Permissions) else None, known))
        return cls(guild, bot.cfg.guild_id, bot.application_id, channels, boards, commands, audit,
                   bool(bot.cfg.cleanup_hours), tiers, groups, floors, copy.deepcopy(bot.permission_options),
                   {r.id: r.permissions.value for r in guild.roles} if guild else {}, role_ids, users, tuple(roots))

    def authorized(self, command: Command, role: int | None = None, user: int = 0) -> bool:
        roles = {self.guild_id, role} if role is not None else {self.guild_id}
        for leaf in command.leaves:
            if perms.allowed(self.tiers, self.groups, self.floors, leaf, {}, user, roles, self.options):
                return True
            for group in (self.groups or {}).values():
                if user not in group["users"] and not roles.intersection(group["roles"]):
                    continue
                for row in group["grants"]:
                    if row["command"] == leaf and not perms.check_row(self.floors, self.options, row):
                        args = {row["option"]: row["value"]} if "option" in row else {}
                        if perms.allowed(self.tiers, self.groups, self.floors, leaf, args, user, roles, self.options):
                            return True
        return False


def _unchecked(check: str, where: str, error: BaseException | None = None) -> Finding:
    reason = f" ({type(error).__name__})" if error is not None else ""
    return Finding("unchecked", where, f"Could not finish this check{reason}. "
                   "Check bot access and run /doctor again.", check)


def _configuration(s: Snapshot) -> list[Finding]:
    out = []
    if s.groups is None:
        out.append(Finding("problem", "Permission groups", "Fix perms.json in the data folder, then restart; "
                           "only file permissions currently apply.", "groups"))
    for name, group in (s.groups or {}).items():
        if perms.admin_level(group, s.floors):
            out.append(Finding("warning", "Group " + paging.escape(name), "This group has admin-level access. "
                               "Review its tier and grants with /perms show.", "admin-reach"))
    if not s.audit:
        out.append(Finding("warning", "Audit channel", "Set audit_channel_id in config.toml; audited actions "
                           "are unavailable without an audit channel.", "channels"))
    return out


def _cached(s: Snapshot) -> list[Finding]:
    if s.guild is None or s.guild.unavailable:
        return [_unchecked("guild", "Configured server cache")]
    if s.guild_id not in s.roles:
        return [_unchecked("guild", "Default role cache")]
    out = []
    for rid in sorted(s.role_ids - s.roles.keys()):
        out.append(Finding("problem", f"Role <@&{rid}>", "Remove or replace this missing role id in config.toml "
                           "or its permission group.", "roles"))
    for cid, channel in sorted(s.channels.items()):
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != s.guild_id:
            out.append(Finding("problem", f"Channel <#{cid}>", "Replace this configured id with a text channel "
                               "in the configured server.", "channels"))
            continue
        flags = {"view_channel", "send_messages"}
        if cid in s.boards:
            flags |= {"embed_links", "attach_files", "read_message_history"}
        if s.cleanup and cid != s.audit and cid in s.boards | s.commands:
            flags |= {"manage_messages", "read_message_history"}
        if s.guild.me is None:
            out.append(_unchecked("channels", f"Bot permissions in <#{cid}>"))
        else:
            try:
                available = channel.permissions_for(s.guild.me)
                missing = [label for flag, label in CHANNEL_FLAGS.items()
                           if flag in flags and not getattr(available, flag)]
                if missing:
                    out.append(Finding("problem", f"Bot permissions in <#{cid}>",
                                       f"Channel settings for <#{cid}> > Permissions > Shazzzbot: allow "
                                       + ", ".join(missing) + ".", "channels"))
            except ERRORS as error:
                out.append(_unchecked("channels", f"Bot permissions in <#{cid}>", error))
        if cid not in s.commands:
            continue
        for rid in sorted({s.guild_id, *s.role_ids} & s.roles.keys()):
            role = s.guild.get_role(rid)
            if not any(s.authorized(root, rid) for root in s.roots):
                continue
            if role is None:
                out.append(_unchecked("role-access", f"Role <@&{rid}> in <#{cid}>"))
                continue
            try:
                access = channel.permissions_for(role)
                if not access.use_application_commands or not access.view_channel:
                    out.append(Finding("warning", f"Channel permissions may block <@&{rid}> in <#{cid}>",
                                       f"Channel settings for <#{cid}> > Permissions > <@&{rid}>: review "
                                       "View Channel and Use Application Commands; "
                                       "other member roles may allow access.",
                                       "role-access"))
            except ERRORS as error:
                out.append(_unchecked("role-access", f"Role <@&{rid}> in <#{cid}>", error))
    return out


def _id(value: Any) -> int:
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal() and int(value) > 0:
        return int(value)
    raise ValueError("invalid permission id")


def _maybe_id(value: Any) -> int | None:
    try:
        return _id(value)
    except ValueError:
        return None


def _rules(data: Any, s: Snapshot) -> dict[int, Rules]:
    if not isinstance(data, list):
        raise TypeError("invalid permission response")
    out = {}
    for entry in data:
        if not isinstance(entry, dict) or _id(entry.get("application_id")) != s.app_id \
                or _id(entry.get("guild_id")) != s.guild_id or not isinstance(entry.get("permissions"), list) \
                or len(entry["permissions"]) > 100:
            raise ValueError("invalid permission entry")
        cid = _id(entry.get("id"))
        if cid in out:
            raise ValueError("duplicate permission entry")
        rules: Rules = {}
        for row in entry["permissions"]:
            if not isinstance(row, dict) or type(row.get("type")) is not int or row["type"] not in {1, 2, 3} \
                    or type(row.get("permission")) is not bool:
                raise ValueError("invalid permission rule")
            key = row["type"], _id(row.get("id"))
            if key in rules:
                raise ValueError("duplicate permission rule")
            rules[key] = row["permission"]
        out[cid] = rules
    return out


def _role_allowed(s: Snapshot, root: Command, role: int, app: Rules, specific: Rules) -> bool | None:
    flags = s.roles.get(role)
    if flags is None:
        return None
    flags |= s.roles.get(s.guild_id, 0)
    if flags & discord.Permissions.administrator.flag:
        return True
    rules = app | specific
    key = (1, role) if (1, role) in rules else (1, s.guild_id)
    if rules.get(key) is False:
        return False
    if specific.get(key) is True:
        return True
    if not root.known:
        return None
    if root.default is None:
        return True
    return bool(root.default) and flags & root.default == root.default


def _channels(s: Snapshot, rules: Rules, label: str) -> list[Finding]:
    out = []
    all_channels = rules.get((3, s.guild_id - 1), True)
    place = "Server Settings > Integrations > Shazzzbot > " + label + " > Channels: "
    if all_channels:
        out.append(Finding("problem", label + " channel access", place + "deny All Channels, then allow only "
                           + ", ".join(f"<#{cid}>" for cid in sorted(s.commands)) + ".", "integrations"))
    for cid in sorted(s.commands):
        if not rules.get((3, cid), all_channels):
            out.append(Finding("problem", f"{label} is denied in <#{cid}>", place + f"allow <#{cid}>.", "integrations"))
    for (kind, cid), allowed in rules.items():
        if kind == 3 and cid != s.guild_id - 1 and cid not in s.commands and allowed:
            out.append(Finding("problem", f"{label} is exposed in <#{cid}>", place + f"deny <#{cid}>.", "integrations"))
    return out


def _commands(s: Snapshot, entries: dict[int, Rules]) -> list[Finding]:
    app = entries.get(s.app_id or 0, {})
    counts = Counter(root.id for root in s.roots if root.id is not None)
    known_ids = {cid for cid, count in counts.items() if count == 1 and cid != s.app_id}
    out = [Finding("unchecked", f"Discord command {cid}", "This command id is not in the bot registry. "
                   "Wait for command synchronization, then run /doctor again.", "command-access")
           for cid in sorted(entries) if cid != s.app_id and cid not in known_ids]
    app_channels_checked = False
    for root in s.roots:
        if root.id is None or root.id not in known_ids:
            out.append(_unchecked("command-access", f"Registered id for /{root.name}"))
            continue
        specific = entries.get(root.id, {})
        rules = app | specific
        if any(kind == 3 for kind, _ in specific):
            out.extend(_channels(s, rules, "/" + root.name))
        elif not app_channels_checked:
            out.extend(_channels(s, rules, "App"))
            app_channels_checked = True
        candidates = {s.guild_id, *s.role_ids, *(rid for kind, rid in rules if kind == 1)}
        for rid in sorted(candidates):
            if not s.authorized(root, rid):
                continue
            permitted = _role_allowed(s, root, rid, app, specific)
            if permitted is None:
                out.append(_unchecked("command-access", f"/{root.name} access for <@&{rid}>"))
            elif not permitted:
                out.append(Finding("warning", f"Discord may block <@&{rid}> from /{root.name}",
                                   f"Server Settings > Integrations > Shazzzbot > /{root.name} > Roles and Members: "
                                   f"review access for <@&{rid}>; other member roles may allow access.",
                                   "command-access"))
        for (kind, uid), allowed in rules.items():
            if kind == 2 and not allowed and s.authorized(root, user=uid):
                out.append(Finding("unchecked", f"/{root.name} access for <@{uid}>", "A member-specific deny exists. "
                                   "Review Roles and Members for this command; member-level access was not evaluated.",
                                   "command-access"))
    if not s.roots:
        out.append(_unchecked("command-access", "Command registry"))
    return out


async def _members(s: Snapshot, guild: discord.Guild) -> list[Finding]:
    out = []
    users = sorted(s.users)
    for uid in users[:USER_LIMIT]:
        try:
            await asyncio.wait_for(guild.fetch_member(uid), TIMEOUT)
        except discord.NotFound:
            out.append(Finding("problem", f"User <@{uid}>", "Remove or replace this absent user id in config.toml "
                               "or its permission group.", "members"))
        except ERRORS as error:
            out.append(_unchecked("members", f"User <@{uid}>", error))
    if len(users) > USER_LIMIT:
        out.append(Finding("unchecked", "Configured users",
                           f"{len(users) - USER_LIMIT} more user ids were not checked; "
                           f"each run checks at most {USER_LIMIT} unique users.", "members"))
    return out


def host_findings(bot: Bot) -> list[Finding]:
    if bot.cfg.host_source == "files":
        return [Finding("info", "Host source", "Files", "host-source")]
    if bot.api_source is None:
        return [Finding("info", "Host source", "Unraid API", "host-source"),
                Finding("unchecked", "API identity", "The startup capability check has no result yet.", "unraid-info")]
    report = bot.api_source.report()
    access = "read access ready" if report.admitted else "read access unavailable"
    out = [Finding("info", "Host source", f"Unraid API ({access})", "host-source")]
    if report.unraid_version is not None or report.api_version is not None:
        versions = f"Unraid {report.unraid_version or '-'}, API {report.api_version or '-'}"
        out.append(Finding("info", "Versions", versions, "unraid-versions"))
    metrics = "Host helper telemetry" if report.telemetry else "API only. Some measurements need helper telemetry."
    out.append(Finding("info", "Host metrics", metrics, "unraid-metrics"))
    available = []
    for operation, status in report.checks:
        if operation not in HOST_CHECKS or status == "disabled":
            continue
        label, check = HOST_CHECKS[operation]
        if status == "ok":
            available.append(label)
        else:
            fixes = TELEMETRY_FIXES if operation == "Telemetry" else HOST_FIXES
            severity, fix = fixes.get(status, fixes["unavailable"])
            out.append(Finding(severity, label, fix, "unraid-" + check))
    if report.admitted and available:
        out.append(Finding("info", "Available reads", ", ".join(available), "unraid-reads"))
    return out


async def run(bot: Bot, *, members: bool = True) -> list[Finding]:
    s = Snapshot.take(bot)
    found = host_findings(bot) + _configuration(s) + _cached(s)
    guild = s.guild
    if guild is None or guild.unavailable:
        return found
    if s.app_id is None:
        found.append(_unchecked("integrations", "Application id"))
    else:
        try:
            entries = await asyncio.wait_for(bot.http.get_guild_application_command_permissions(s.app_id, s.guild_id),
                                             TIMEOUT)
            found.extend(_commands(s, _rules(entries, s)))
        except (*ERRORS, ValueError, TypeError) as error:
            found.append(_unchecked("integrations", "Discord command permissions", error))
    if members:
        found.extend(await _members(s, guild))
    return list(dict.fromkeys(found))


def pages(findings: list[Finding]) -> list[str]:
    if not findings:
        return ["No problems found."]
    rows = [finding.where + " - " + finding.fix for finding in findings if finding.severity == "info"]
    if len(rows) == len(findings):
        rows.append("No problems found.")
    for severity, label in (("problem", "Problems"), ("warning", "Warnings"), ("unchecked", "Unchecked")):
        group = [finding for finding in findings if finding.severity == severity]
        if group:
            rows += [label + ":", *(finding.where + " - " + finding.fix for finding in group)]
    return paging.pages(rows, "Shazzzbot doctor:\n", escaped=True)


def record(findings: list[Finding]) -> None:
    findings = [finding for finding in findings if finding.severity != "info"]
    if not findings:
        log.info("doctor outcome=clean")
    for finding in findings:
        log.log(logging.INFO if finding.severity == "unchecked" else logging.WARNING,
                "doctor check=%s outcome=%s", finding.check, finding.severity)


async def startup(bot: Bot) -> None:
    try:
        await asyncio.wait_for(bot.commands_synced.wait(), SYNC_WAIT)
    except TimeoutError:
        log.warning("doctor startup: command sync did not finish; command checks stay unchecked")
    findings = await run(bot, members=False)
    record(findings)
    if not any(f.severity in {"problem", "warning"} for f in findings):
        return
    channel = bot.audit_channel()
    if not isinstance(channel, discord.TextChannel) or channel.guild.id != bot.cfg.guild_id:
        log.warning("doctor startup report unavailable: no valid audit channel")
        return
    for page in pages(findings):
        try:
            await asyncio.wait_for(channel.send(page, allowed_mentions=discord.AllowedMentions.none()), TIMEOUT)
        except ERRORS as error:
            log.warning("doctor startup report failed: %s", type(error).__name__)
            return
