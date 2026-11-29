"""Confirmed parity controls and a bounded, persistent companion log."""
from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import datetime
from typing import TYPE_CHECKING, cast

import discord

from . import discordauth, helperclient, unraid
from .maintenance import LOCKED
from .panel import fit, plain

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger(__name__)
POLL = 10.0
EDIT = 15.0
LIFETIME = 48 * 3600
HTTP_WAIT = 15.0
TITLE = "Parity check log"
OTHER = "The array operation is a disk rebuild or something other than a parity check. Nothing changed."
HTTP_ERRORS = (discord.HTTPException, discordauth.Blocked, TimeoutError, OSError)
VERBS = {"start": "starting", "pause": "pausing", "resume": "resuming", "cancel": "cancelling"}
DONE = {"start": "Started", "pause": "Paused", "resume": "Resumed", "cancel": "Cancelled"}
REFUSALS = {"state unavailable": "Array state is unavailable. Nothing changed.",
            "array not started": "The array is not started. Nothing changed.",
            "other operation": OTHER,
            "already running": "An array operation is already running.",
            "not running": "No parity check is running.",
            "already paused": "The parity check is already paused.",
            "not paused": "The parity check is not paused."}


async def array(bot: Bot) -> unraid.Array | None:
    if bot.cfg.host_source == "api":
        return await bot._read_array()
    try:
        return await asyncio.to_thread(unraid.read, bot.cfg.emhttp)
    except (OSError, ValueError) as exc:
        log.warning("parity state unavailable: %s", type(exc).__name__)
        return None


def refusal(current: unraid.Array | None, action: str) -> str:
    """A REFUSALS key, or "" when the action may run."""
    if current is None:
        return "state unavailable"
    if current.state != "STARTED":
        return "array not started"
    parity = current.parity
    if parity.action is None:
        return "state unavailable"
    if not (parity.action == "check" or parity.action.startswith("check ")):  # idle: what mdcmd check would run
        return "other operation"
    if action == "start":
        pos, resync = parity.resync_pos, parity.resync
        if pos is None or resync is None or pos < 0 or resync < 0:
            return "state unavailable"
        return "already running" if pos or resync else ""
    if parity.running is None or (action in ("pause", "resume") and parity.paused is None):
        return "state unavailable"
    if not parity.running:
        return "not running"
    if action == "pause" and parity.paused:
        return "already paused"
    if action == "resume" and not parity.paused:
        return "not paused"
    return ""


def restore(raw: object) -> dict | None:
    if raw is None:
        return None
    try:
        valid = (isinstance(raw, dict) and set(raw) == {"channel", "message", "started", "last_pct", "lines"}
                 and all(type(raw[key]) is int and 0 < raw[key] < 2**64 for key in ("channel", "message"))
                 and type(raw["started"]) in (int, float) and math.isfinite(raw["started"])
                 and 0 <= time.time() - raw["started"] <= LIFETIME
                 and type(raw["last_pct"]) is int and -1 <= raw["last_pct"] <= 100
                 and isinstance(raw["lines"], list) and 0 < len(raw["lines"]) <= 20
                 and all(isinstance(line, str) and 0 < len(line) <= 80 and line.isascii() and line.isprintable()
                         for line in raw["lines"]))
    except (ValueError, OverflowError):
        valid = False
    if not valid:
        log.warning("saved parity log is invalid or expired; tracking dropped")
        return None
    return {**cast(dict, raw), "lines": list(cast(dict, raw)["lines"])}


class Live:
    def __init__(self, bot: Bot, raw: object = None):
        self.bot = bot
        self.record = restore(raw)
        self.message: discord.Message | None = None
        self.task: asyncio.Task | None = None
        self.lock = asyncio.Lock()
        self.action_lock = asyncio.Lock()
        self.edited = time.monotonic() if self.record is not None else -math.inf
        self.dirty = self.record is not None
        last = self.record["lines"][-1][6:] if self.record else ""
        self.active = self.record is not None and not last.startswith(("Paused.", "Cancelled.", "Completed;",
            "Cancelled;", "Failed;", "Stopped;", "Tracking ended", "Parity check ended"))
        self.observed = self.record is not None
        self.status = ""
        self.warned = False

    def dump(self) -> dict | None:
        return None if self.record is None else {**self.record, "lines": list(self.record["lines"])}

    def save(self) -> None:
        try:
            self.bot._save_state()
        except OSError:
            log.warning("parity log state could not be saved")

    def add(self, text: str) -> None:
        if self.record is not None:
            clock = datetime.fromtimestamp(time.time(), self.bot.tz).strftime("%H:%M")
            self.record["lines"] = [*self.record["lines"], f"{clock} {text}"[:80]][-20:]
            log.debug("parity log line: %s", text)
            self.dirty = True
            self.save()

    def content(self) -> str:
        return fit([TITLE, *(plain(line, 80) for line in self.record["lines"])]) if self.record else TITLE

    def drop(self) -> None:
        self.record, self.message = None, None
        self.active = self.dirty = False
        self.save()

    async def begin(self, channel: discord.abc.Messageable, action: str) -> bool:
        async with self.lock:
            if self.record is not None and self.message is None:
                await self.flush()
            if self.record is not None and self.record["channel"] == getattr(channel, "id", None):
                self.add(DONE[action] + ".")
                self.active, self.observed, self.status = True, False, ""
                if action == "start":
                    self.record["started"], self.record["last_pct"] = time.time(), -1
                self.save()
                self.start()
                return True
            if self.record is not None:
                self.add("Tracking ended; continued in another channel.")
                self.active = False
                await asyncio.sleep(max(0, EDIT - (time.monotonic() - self.edited)))
                await self.flush()
                if self.record is not None:
                    return False
            clock = datetime.fromtimestamp(time.time(), self.bot.tz).strftime("%H:%M")
            line = f"{clock} {DONE[action]}."
            try:
                message = await asyncio.wait_for(channel.send(TITLE + "\n" + line,
                    allowed_mentions=discord.AllowedMentions.none()), HTTP_WAIT)
            except HTTP_ERRORS as exc:
                log.warning("parity log post failed: %s", type(exc).__name__)
                return False
            self.record = {"channel": message.channel.id, "message": message.id, "started": time.time(),
                           "last_pct": -1, "lines": [line]}
            self.message = message
            self.active, self.observed, self.dirty = True, False, False
            self.status = ""
            self.edited = time.monotonic()
            self.save()
            self.start()
            return True

    async def notice(self, action: str) -> None:
        async with self.lock:
            if self.record is not None and self.active:
                self.add(DONE[action] + ".")
                self.active = False
                await self.flush()

    async def flush(self) -> None:
        if self.record is None or not self.dirty or time.monotonic() - self.edited < EDIT:
            return
        try:
            if self.message is None:
                channel = self.bot.get_channel(self.record["channel"])
                if channel is None:
                    channel = await asyncio.wait_for(self.bot.fetch_channel(self.record["channel"]), HTTP_WAIT)
                if getattr(getattr(channel, "guild", None), "id", None) != self.bot.cfg.guild_id:
                    log.warning("parity log channel is outside the configured guild; tracking dropped")
                    self.drop()
                    return
                self.message = await asyncio.wait_for(cast(discord.TextChannel, channel).fetch_message(
                    self.record["message"]), HTTP_WAIT)
                if (self.bot.user is None or self.message.author.id != self.bot.user.id
                        or not self.message.content.startswith(TITLE + "\n")):
                    log.warning("parity log message identity is invalid; tracking dropped")
                    self.drop()
                    return
            await asyncio.wait_for(self.message.edit(content=self.content(),
                allowed_mentions=discord.AllowedMentions.none()), HTTP_WAIT)
        except (discord.NotFound, discord.Forbidden) as exc:
            log.info("parity log message is gone or not editable (%s); tracking dropped", type(exc).__name__)
            self.drop()
            return
        except HTTP_ERRORS as exc:
            if not self.warned:
                log.warning("parity log edit failed: %s", type(exc).__name__)
                self.warned = True
            self.edited = time.monotonic()
            return
        self.edited, self.dirty, self.warned = time.monotonic(), False, False
        if not self.active:
            self.drop()

    async def tick(self) -> None:
        async with self.lock:
            if self.record is None:
                return
            age = time.time() - self.record["started"]
            if self.active and age >= LIFETIME:
                self.add("Tracking ended (48 h time limit).")
                self.active = False
            if self.active:
                current = await array(self.bot)
                if current is not None:
                    parity = current.parity
                    action = parity.action
                    if action is not None and parity.running is True and parity.paused is not None:
                        if not (action == "check" or action.startswith("check ")):
                            self.add("Parity check ended; another array operation is running.")
                            self.active = False
                        elif parity.paused:
                            self.add("Paused.")
                            self.active = False
                        else:
                            self.observed = True
                            if self.status != "running":
                                self.add("Running.")
                            self.status = "running"
                            if (parity.pct is not None and parity.speed_mbs is not None
                                    and math.isfinite(parity.pct) and math.isfinite(parity.speed_mbs)):
                                pct = int(max(0, min(100, parity.pct)) // 5) * 5
                                if pct > self.record["last_pct"]:
                                    self.record["last_pct"] = pct
                                    self.add(f"{pct}% - {max(0, min(1e9, parity.speed_mbs)):.1f} MB/s")
                    elif action is not None and parity.running is False:
                        ended = parity.last_end is not None and parity.last_end >= self.record["started"]
                        if self.observed or age >= 30 or ended:
                            if ended and parity.last_exit is not None and parity.last_errors is not None:
                                outcome = ("Completed" if parity.last_exit == 0 else
                                           "Cancelled" if parity.last_exit == -4 else "Failed")
                                self.add(f"{outcome}; errors {parity.last_errors}; exit {parity.last_exit}.")
                                log.info("parity check ended: %s, errors %d, exit %d", outcome.lower(),
                                         parity.last_errors, parity.last_exit)
                            else:
                                self.add("Stopped; outcome unavailable.")
                                log.info("parity check ended: outcome unavailable")
                            self.active = False
            await self.flush()

    def start(self) -> None:
        if self.record is not None and (self.task is None or self.task.done()):
            self.task = asyncio.create_task(self._run())
            self.task.add_done_callback(_ended)

    async def _run(self) -> None:
        while self.record is not None:
            await asyncio.sleep(POLL)
            try:
                await self.tick()
            except (OSError, ValueError, TypeError, discord.HTTPException, discordauth.Blocked) as exc:
                log.warning("parity log poll failed: %s", type(exc).__name__)

    async def close(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


def _ended(task: asyncio.Task) -> None:
    if not task.cancelled() and (exc := task.exception()) is not None:
        log.error("parity log task stopped: %s", type(exc).__name__)


async def perform(bot: Bot, ctx: discord.ApplicationContext, action: str, correct: bool = False) -> None:
    from . import commands as C

    async def refuse(reason: str, text: str, *, deferred: bool = False) -> None:
        C.log_refusal("parity " + action, reason, "parity %s refused: %s", action, reason, logger=log)
        if deferred:
            await ctx.edit(content=text)
        else:
            await ctx.respond(text, ephemeral=True)

    if await C.denied(bot, ctx):
        return
    if bot.cfg.host_source == "api":
        await refuse("API mode", "Parity is read-only in API mode. Helper-backed changes need a rollout decision.")
        return
    if bot.cfg.helper is None:
        await refuse("no helper", "The host helper is not set up.")
        return
    if bot.audit_channel() is None:
        await refuse("no audit channel", C.NO_AUDIT)
        return
    await ctx.defer(ephemeral=True)
    current = await array(bot)
    why = refusal(current, action)
    if why or current is None:
        await refuse(why, REFUSALS[why], deferred=True)
        return
    choice = " (with corrections)" if correct else " (no corrections)"
    prompt = f"Start a parity check{choice}" if action == "start" else f"{action.capitalize()} the parity check"
    host = plain(current.name, 80) if current.name is not None else "the array"
    if not await C.confirm(ctx, f"{prompt} on {host}?", deferred=True):
        return
    async with bot.parity_log.action_lock:
        current = await array(bot)
        why = refusal(current, action)
        text = REFUSALS.get(why, "")
        if not why and (text := await C.recheck(bot, ctx)):
            why = "locked" if text == LOCKED else "not allowed"
        if not why and not await C.audited(bot, ctx.author, f"is {VERBS[action]} parity"):
            why, text = "audit failed", C.NO_AUDIT
        if not why and (text := await C.recheck(bot, ctx)):
            why = "locked" if text == LOCKED else "not allowed"
        if why:
            C.log_refusal("parity " + action, why, "parity %s refused after confirm: %s", action, why, logger=log)
            await ctx.edit(content=text, allowed_mentions=discord.AllowedMentions.none())
            return
        started = time.monotonic()
        operation = ("check" if correct else "nocorrect") if action == "start" else action
        ok = False
        try:
            result = await helperclient.act(bot.cfg.helper, "parity." + operation, {})
            ok = result.rc == 0
            text = f"Parity {action} requested." if ok else f"Parity action failed (exit {result.rc})."
            outcome = "success" if ok else f"exit {result.rc}"
        except helperclient.Error as exc:
            outcome = exc.reason
            C.log_refusal("parity " + action, "helper " + exc.reason, "parity %s refused: %s", action, exc.reason,
                          logger=log, level=logging.WARNING)
            if isinstance(exc, helperclient.ProtocolMismatch):
                log.warning("parity helper protocol mismatch: expected %d, received %d", exc.expected, exc.received)
            refused = "The host helper refused it. Check that parity is in its enabled list."
            text = (refused if exc.reason == "refused" else
                    "The host helper is busy." if exc.reason == "busy" else
                    "The host helper did not answer in time. The action may still complete; check the parity "
                    "state." if exc.reason == "timeout" else
                    "The host helper could not complete the action.")
        log.info("parity %s: %s in %.0fms", action, outcome, (time.monotonic() - started) * 1000)
        initial = text
        audit_ok = await C.audited(bot, ctx.author, f"parity {action}: {outcome}")
        await ctx.edit(content=text, allowed_mentions=discord.AllowedMentions.none())
        if ok:
            if action in ("start", "resume"):
                if not await bot.parity_log.begin(cast(discord.abc.Messageable, ctx.channel), action):
                    text += " Live log unavailable."
            else:
                await bot.parity_log.notice(action)
        if not audit_ok:
            text += " Audit logging failed."
        if text != initial:
            await ctx.edit(content=text, allowed_mentions=discord.AllowedMentions.none())


def register(bot: Bot) -> None:
    from .commands import floor

    group = bot.create_group("parity", "Parity checks through the host helper")

    @group.command(description="Start a parity check, without corrections by default")
    @discord.option("correct", bool, description="Write parity corrections", default=False)
    @floor("admin")
    async def start(ctx: discord.ApplicationContext, correct: bool = False) -> None:
        await perform(bot, ctx, "start", correct)

    @group.command(description="Pause the running parity check")
    @floor("admin")
    async def pause(ctx: discord.ApplicationContext) -> None:
        await perform(bot, ctx, "pause")

    @group.command(description="Resume a paused parity check")
    @floor("admin")
    async def resume(ctx: discord.ApplicationContext) -> None:
        await perform(bot, ctx, "resume")

    @group.command(description="Cancel the running parity check")
    @floor("admin")
    async def cancel(ctx: discord.ApplicationContext) -> None:
        await perform(bot, ctx, "cancel")
