"""/net: a saved host list and ping checks of it. Names pass nettarget.target() first: only [a-z0-9.:-]."""
from __future__ import annotations

import asyncio
import errno
import ipaddress
import logging
import math
import os
import socket
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import discord

from . import netdns, netping, nettrace
from .nettarget import NAME, RESOLVE_WAIT, allowed, resolve, target
from .panel import fit

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger(__name__)
HOSTS = 25
AT_ONCE = 5
RUN_WAIT = 30.0
COOLDOWN = 5.0
PORT_WAIT = 3.0
CLOSE_WAIT = 1.0
_said_unavailable: set[str] = set()


def restore(raw: object) -> list[str]:
    """The saved list, canonical, unique and capped. Bad entries are dropped and logged by index only."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        log.warning("saved host list is not a list; it starts empty")
        return []
    hosts: list[str] = []
    for i, entry in enumerate(raw):
        try:
            name = target(entry) if isinstance(entry, str) else None
        except ValueError:
            name = None
        if name is None or name in hosts or len(hosts) == HOSTS:
            log.warning("saved host list entry %d dropped", i)
        else:
            hosts.append(name)
    return hosts


def line(name: str, address: str, result: netping.Result) -> str:
    shown = name if name == address else f"{name} ({address})"
    if not result.ms:
        why = result.error or f"0/{result.sent} replies, 100% loss"
        return f"`down` {shown} -- {why}"
    got, loss = len(result.ms), round(100 * (result.sent - len(result.ms)) / result.sent)
    low, mean, high = min(result.ms), sum(result.ms) / got, max(result.ms)
    after = f", then {result.error}" if result.error else ""
    return (f"`{'warn' if loss or after else 'ok'}` {shown} -- {got}/{result.sent} replies, {loss}% loss, "
            f"{low:.1f}/{mean:.1f}/{high:.1f} ms min/avg/max{after}")


async def check(name: str) -> str:
    """One host's result line."""
    try:
        address = (await resolve(name))[0]
    except ValueError as e:
        return f"`down` {name} -- {e}"
    except (OSError, TimeoutError):
        return f"`down` {name} -- could not resolve"
    try:
        return line(name, address, await netping.ping(address))
    except netping.Unavailable as e:
        _unavailable(str(e))
        shown = name if name == address else f"{name} ({address})"
        return f"`down` {shown} -- ICMP is not available in this container ({e})"
    except OSError as e:
        log.warning("net ping: socket error %s", errno.errorcode.get(e.errno or 0, type(e).__name__))
        shown = name if name == address else f"{name} ({address})"
        return f"`down` {shown} -- {os.strerror(e.errno).lower() if e.errno else 'socket error'}"


async def run(names: list[str]) -> list[str]:
    """A line per name, in order, bounded to RUN_WAIT overall."""
    lines: dict[str, str] = {}
    gate = asyncio.Semaphore(AT_ONCE)

    async def one(name: str) -> None:
        async with gate:
            lines[name] = await check(name)

    try:
        async with asyncio.timeout(RUN_WAIT):
            await asyncio.gather(*(one(name) for name in names))
    except TimeoutError:
        log.warning("net ping: time limit, %d of %d hosts checked", len(lines), len(names))
    return [lines.get(name, f"`down` {name} -- not checked (time limit)") for name in names]


def _unavailable(why: str) -> None:
    if why not in _said_unavailable:
        _said_unavailable.add(why)
        log.error("ICMP datagram sockets are refused (%s); ping cannot run over that family", why)


async def port_check(name: str, port: int) -> list[str]:
    try:
        address = (await resolve(name))[0]
    except ValueError as exc:
        return [f"`down` {name} -- {exc}"]
    except (OSError, TimeoutError):
        return [f"`down` {name} -- could not resolve"]
    shown = name if name == address else f"{name} ({address})"
    head = f"{shown} port {port} -- "
    started = time.monotonic()
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(address, port), PORT_WAIT)
    except TimeoutError:
        return [f"`down` {head}timed out"]
    except ConnectionRefusedError:
        return [f"`down` {head}refused"]
    except OSError as exc:
        why = os.strerror(exc.errno).lower() if exc.errno else type(exc).__name__
        return [f"`down` {head}{why}"]
    ms = (time.monotonic() - started) * 1000
    try:
        return [f"`ok` {head}open, {ms:.1f} ms"]
    finally:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), CLOSE_WAIT)
        except (OSError, TimeoutError):
            pass


async def dns_check(name: str, kind: str, server: str) -> list[str]:
    kinds = ("A", "AAAA") if kind == "both" else (kind,)
    head = f"DNS: {name} ({'+'.join(kinds)}) via {server or 'the system resolver'}"
    records: list[tuple[str, str]] = []
    errors: list[str] = []
    if server:
        for qtype in kinds:
            answer = await netdns.query(server, name, qtype)
            records.extend(answer.records)
            if answer.error:
                errors.append(f"{qtype}: {answer.error}")
    else:
        family = socket.AF_UNSPEC if kind == "both" else socket.AF_INET if kind == "A" else socket.AF_INET6
        try:
            infos = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(name, None, family=family,
                                                                                 type=socket.SOCK_DGRAM), RESOLVE_WAIT)
            for *_, source in infos:
                ip = ipaddress.ip_address(source[0])
                records.append(("A" if ip.version == 4 else "AAAA", str(ip)))
        except TimeoutError:
            errors.append("timed out")
        except OSError:
            errors.append("could not resolve")
    unique = list(dict.fromkeys(records))[:netdns.RECORDS]
    return [head, *(f"{kind} {value}" for kind, value in unique), *errors,
            *(["No records."] if not unique and not errors else [])]


async def trace_check(name: str) -> list[str]:
    started = time.monotonic()
    try:
        address = (await resolve(name))[0]
    except (ValueError, OSError, TimeoutError) as exc:
        why = str(exc) if isinstance(exc, ValueError) else "could not resolve"
        log.info("net trace: 0 hops, reached no, resolve failed, %.0f ms", (time.monotonic() - started) * 1000)
        return [f"`down` {name} -- {why}"]
    result = await nettrace.trace(address, nettrace.TOTAL - (time.monotonic() - started))
    shown = name if name == address else f"{name} ({address})"
    lines = [f"Trace: {shown}, {len(result.hops)} hops"]
    for hop in result.hops:
        text = "*" if hop.ms is None else f"{hop.address}  {hop.ms:.1f} ms"
        note = " (reached)" if hop.reached else f" {hop.error}" if hop.error else ""
        lines.append(f"{hop.number}  {text}{note}")
    if result.error:
        lines.append(result.error)
    log.info("net trace: %d hops, reached %s, end %s, %.0f ms", len(result.hops), "yes" if result.reached else "no",
             _end(result), (time.monotonic() - started) * 1000)
    return lines


def _end(result: nettrace.Trace) -> str:
    if result.error:
        return "time limit" if result.error == "time limit" else "socket error"
    if result.reached:
        return "reached"
    return "unreachable" if result.hops and result.hops[-1].error else "hop limit"


def _outcome(command: str, lines: list[str], records: int) -> str:
    if command == "port":
        return "open" if lines[0].startswith("`ok`") else "down"
    if not records:
        return "no records" if lines[-1] == "No records." else "failed"
    return "partial" if len(lines) > records + 1 else "answered"


def register(bot: Bot) -> None:
    from .commands import FAILED, NO_AUDIT, audited, autocomplete_filter, denied, floor, log_refusal, recheck

    edit = asyncio.Lock()
    probe = {"busy": False, "after": 0.0}
    group = bot.create_group("net", "Network checks")

    async def listed(actx: discord.AutocompleteContext) -> list[str]:
        typed = str(actx.value or "").lower()
        allowed = autocomplete_filter(bot, actx)
        return [name for name in bot.net_hosts if typed in name and allowed(name)][:25]

    async def save(ctx: discord.ApplicationContext, change: Callable[[list[str]], list[str] | str], note: str) -> str:
        """change() maps the current list to the new one, or to an error reply, under the lock. Then audit,
        persist, and expose. An error reply, or "" when the list changed."""
        async with edit:
            if error := await recheck(bot, ctx):
                log.info("host list change refused: permission changed")
                return error
            hosts = change(bot.net_hosts)
            if isinstance(hosts, str):
                return hosts
            if not await audited(bot, ctx.author, "requested: " + note):
                return NO_AUDIT
            if error := await recheck(bot, ctx):
                log.info("host list change refused after audit: permission changed")
                return error
            previous, bot.net_hosts = bot.net_hosts, hosts
            try:
                bot._save_state()
            except OSError as e:
                bot.net_hosts = previous
                log.error("host list not saved: %s", type(e).__name__)
                return FAILED
            log.info("host list changed: %d hosts, saved", len(hosts))
        return ""

    async def refuse(ctx: discord.ApplicationContext, command: str, reason: str, text: str) -> None:
        log_refusal("net " + command, reason, "net %s refused: %s", command, reason, logger=log)
        await ctx.respond(text, ephemeral=True)

    async def admit(ctx: discord.ApplicationContext, command: str) -> bool:
        """Claim the one probe slot before any await, or reply why not."""
        wait = probe["after"] - time.monotonic()
        if probe["busy"] or wait > 0:
            reason = "busy" if probe["busy"] else "cooldown"
            log_refusal("net " + command, reason, "net %s refused: %s", command, reason, logger=log)
            text = "A network check is already running." if probe["busy"] else f"Try again in {math.ceil(wait)} s."
            await ctx.respond(text, ephemeral=True)
            return False
        probe["busy"] = True
        return True

    async def probed(ctx: discord.ApplicationContext, names: list[str]) -> None:
        started = time.monotonic()
        try:
            await ctx.defer(ephemeral=True)
            if await denied(bot, ctx, fresh=True):
                return
            lines = await run(names)
        finally:
            probe["busy"], probe["after"] = False, time.monotonic() + COOLDOWN
        down = sum(text.startswith("`down`") for text in lines)
        log.info("net ping: %d hosts, %d down, %d ms", len(names), down, (time.monotonic() - started) * 1000)
        await ctx.respond(fit([f"Ping: {len(names)} hosts, {down} down", *lines]), ephemeral=True,
                          allowed_mentions=discord.AllowedMentions.none())

    async def inspected(ctx: discord.ApplicationContext, command: str,
                        operation: Callable[[], Awaitable[list[str]]]) -> None:
        started = time.monotonic()
        try:
            await ctx.defer(ephemeral=True)
            if await denied(bot, ctx, fresh=True):
                return
            lines = await operation()
        finally:
            probe["busy"], probe["after"] = False, time.monotonic() + COOLDOWN
        if command != "trace":
            records = sum(line.startswith(("A ", "AAAA ", "CNAME ")) for line in lines)
            log.info("net %s: %s, %d records, %d ms", command, _outcome(command, lines, records), records,
                     (time.monotonic() - started) * 1000)
        await ctx.respond(fit(lines), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @group.command(description="Check one TCP port without sending data")
    @discord.option("host", str, description="Host name or IP address", max_length=NAME + 1)
    @discord.option("port", int, description="TCP port", min_value=1, max_value=65535)
    @floor("operate")
    async def port(ctx: discord.ApplicationContext, host: str, port: int) -> None:
        if await denied(bot, ctx):
            return
        try:
            name = target(str(host))
            if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
                raise ValueError("Give a port from 1 to 65535.")
        except ValueError as exc:
            await refuse(ctx, "port", "invalid input", str(exc))
            return
        if await admit(ctx, "port"):
            await inspected(ctx, "port", lambda: port_check(name, port))

    @group.command(description="Look up a host name through the system or a selected DNS server")
    @discord.option("name", str, description="Host name", max_length=NAME + 1)
    @discord.option("type", str, description="Record type", choices=["A", "AAAA", "both"])
    @discord.option("server", str, description="DNS server IP address", max_length=NAME + 1)
    @floor("operate")
    async def dns(ctx: discord.ApplicationContext, name: str, type: str = "both", server: str = "") -> None:
        if await denied(bot, ctx):
            return
        try:
            name = target(str(name))
            try:
                ipaddress.ip_address(name)
            except ValueError:
                pass
            else:
                raise ValueError("Give a host name, not an address.")
            if type not in ("A", "AAAA", "both"):
                raise ValueError("Choose A, AAAA or both.")
        except ValueError as exc:
            await refuse(ctx, "dns", "invalid input", str(exc))
            return
        if server:
            try:
                server = str(allowed(ipaddress.ip_address(server)))
            except ValueError:
                await refuse(ctx, "dns", "invalid server", "Give a DNS server IP address that can be checked.")
                return
        if await admit(ctx, "dns"):
            await inspected(ctx, "dns", lambda: dns_check(name, type, server))

    @group.command(description="Show the saved host list")
    @floor("operate")
    async def hosts(ctx: discord.ApplicationContext) -> None:
        if await denied(bot, ctx):
            return
        if not bot.net_hosts:
            await ctx.respond("The host list is empty. An admin can add hosts with /net add.", ephemeral=True)
            return
        await ctx.respond(fit([f"Hosts ({len(bot.net_hosts)} of {HOSTS}):",
                               *(f"{i}\\. {name}" for i, name in enumerate(bot.net_hosts, 1))]),
                          ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @group.command(description="Trace the route to one host with UDP probes")
    @discord.option("host", str, description="Host name or IP address", max_length=NAME + 1)
    @floor("operate")
    async def trace(ctx: discord.ApplicationContext, host: str) -> None:
        if await denied(bot, ctx):
            return
        try:
            name = target(str(host))
        except ValueError as exc:
            await refuse(ctx, "trace", "invalid host", str(exc))
            return
        if await admit(ctx, "trace"):
            await inspected(ctx, "trace", lambda: trace_check(name))

    @group.command(description="Add a host name or IP address to the host list")
    @discord.option("host", str, description="Host name or IP address", max_length=NAME + 1)
    @floor("admin")
    async def add(ctx: discord.ApplicationContext, host: str) -> None:
        if await denied(bot, ctx):
            return
        try:
            name = target(str(host))
        except ValueError as e:
            await refuse(ctx, "add", "invalid host", str(e))
            return
        await ctx.defer(ephemeral=True)
        if await denied(bot, ctx, fresh=True):
            return
        try:
            await resolve(name)
            warning = ""
        except ValueError as e:
            warning = f"\nWarning: {e}"
        except (OSError, TimeoutError):
            warning = "\nWarning: it does not resolve right now."

        def added(current: list[str]) -> list[str] | str:
            if name in current:
                return "That host is already in the list."
            if len(current) >= HOSTS:
                return f"The host list is full ({HOSTS}). Remove one first."
            return [*current, name]

        error = await save(ctx, added, f"added `{name}` to the host list")
        await ctx.respond(error or f"Added {name}.{warning}", ephemeral=True,
                          allowed_mentions=discord.AllowedMentions.none())

    @group.command(description="Remove a host from the host list")
    @discord.option("host", str, description="Host from the list", autocomplete=listed)
    @floor("admin")
    async def remove(ctx: discord.ApplicationContext, host: str) -> None:
        if await denied(bot, ctx):
            return
        name = str(host).strip().lower()

        def removed(current: list[str]) -> list[str] | str:
            return [h for h in current if h != name] if name in current else "That host is not in the list."

        await ctx.defer(ephemeral=True)
        error = await save(ctx, removed, f"removed `{name}` from the host list")
        await ctx.respond(error or f"Removed {name}.", ephemeral=True,
                          allowed_mentions=discord.AllowedMentions.none())

    @group.command(description="Ping one host name or IP address")
    @discord.option("host", str, description="Host name or IP address", max_length=NAME + 1)
    @floor("operate")
    async def ping(ctx: discord.ApplicationContext, host: str) -> None:
        if await denied(bot, ctx):
            return
        try:
            name = target(str(host))
        except ValueError as e:
            await refuse(ctx, "ping", "invalid host", str(e))
            return
        if await admit(ctx, "ping"):
            await probed(ctx, [name])

    @group.command(name="ping-all", description="Ping every host in the host list")
    @floor("operate")
    async def ping_all(ctx: discord.ApplicationContext) -> None:
        if await denied(bot, ctx):
            return
        if not bot.net_hosts:
            await ctx.respond("The host list is empty. An admin can add hosts with /net add.", ephemeral=True)
            return
        if await admit(ctx, "ping-all"):
            await probed(ctx, list(bot.net_hosts))
