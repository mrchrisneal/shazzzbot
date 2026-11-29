"""Discord client: one self-updating status message plus permissioned slash commands."""
import asyncio
import collections
import errno
import io
import json
import logging
import math
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord.ext import tasks

from . import (
    __version__,
    apphistory,
    board_delivery,
    boards,
    charts,
    cleanup,
    collectors,
    commands,
    config,
    configstate,
    delivery,
    discordauth,
    discordlog,
    events,
    forges,
    health,
    helperclient,
    hostsource,
    jobs,
    logsetup,
    looplag,
    maintenance,
    netcmd,
    netdata,
    panel,
    panelwork,
    paritycmd,
    perms,
    power,
    prep,
    previewlog,
    rateevents,
    relay,
    releases,
    renderbudget,
    services,
    speedtest,
    sysimage,
    tasknotify,
    tasktimes,
    unraid,
    upgradegate,
    ups,
    view,
)
from .boards import Board, Message
from .docker import Container, Docker, Engine, Inventory
from .helper import formats
from .helper.constants import version_number
from .host import Host, Snapshot
from .outbox import Outbox

log = logging.getLogger("shazzzbot")
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
ENGINE_EVERY = 300.0
SERVICES_EVERY = 60.0
RELEASE_EVERY = 6 * 3600.0
RELEASE_RETRY = 300.0
UPLOAD_WAIT = 20.0  # py-cord retries a rate-limited send for minutes; give up and try next cycle
TICK = delivery.TICK
IMAGE_WAIT = 150.0  # an upload 429 asks for 20-140s; cutting the retry short wastes the attempt
FIRST_CHECK_WAIT = 60.0  # above three 8s URL stages plus relay calls, so a slow first check still lands
EMBED_LIMIT = 6000  # Discord's cap on all embed text in one message
NOTE_ROOM = 300  # room left for the note that names the sections a reply leaves out
Gate = Callable[[], Awaitable[bool]]


def failure(e: BaseException) -> str:
    """Class name plus errno or HTTP status; never the message, which can carry URLs and addresses."""
    code = getattr(e, "status", None)
    if isinstance(e, OSError) and e.errno:
        code = errno.errorcode.get(e.errno, e.errno)
    return f"{type(e).__name__} {code}" if code else type(e).__name__


@dataclass
class Node:
    key: str
    hostname: str
    version: str | None
    level: int = panel.FINE
    ms: float | None = None
    bundle_version: str | None = None
    entry_sha256: str | None = None

    def __post_init__(self) -> None:
        if self.key == "helper" and any(value is not None for value in
                (self.version, self.bundle_version, self.entry_sha256)) and any(value is None for value in
                (self.version, self.bundle_version, self.entry_sha256)):
            raise ValueError("helper identity is incomplete")

    def update_needed(self, latest: str) -> bool | None:
        values = (self.version, self.bundle_version) if self.key == "helper" else (self.version,)
        try:
            target = version_number(latest)
            versions = [version_number(value) if value is not None else None for value in values]
        except ValueError:
            return None
        if any(version is not None and version < target for version in versions):
            return True
        return None if None in versions else False

    def current_text(self) -> str:
        current = (discord.utils.escape_markdown(f"v{self.version[:64]}") if self.version
                   else "unavailable (not connected or not reported)")
        text = f"Current version: {current}\n"
        if self.key == "helper" and self.bundle_version is not None and self.bundle_version != self.version:
            bundle = discord.utils.escape_markdown(f"v{self.bundle_version[:64]}")
            text += f"Installed bundle version: {bundle}\n"
        return text


class Bot(discord.Bot):
    def __init__(self, cfg: config.Config, settings: configstate.State | None = None, *,
                 upgrade: upgradegate.Gate | None = None):
        super().__init__(intents=discord.Intents(guilds=True), debug_guilds=[cfg.guild_id],
                         allowed_mentions=discord.AllowedMentions.none())
        self.rate_budget = discordlog.install(self.http, self._save_state, lambda cid: discordauth.notify(self, cid))
        self.cfg = cfg
        self.upgrade = upgrade or upgradegate.Gate()
        self.runs = collectors.Runs(cfg.collectors_disabled)
        self.command_counts: collections.Counter[str] = collections.Counter()
        self.collector_why: dict[str, list[str]] = {}
        self.settings = settings if settings is not None else configstate.State("")
        self.perms_path = str(Path(cfg.state_file).with_name("perms.json"))
        self.perm_groups = perms.load(self.perms_path, cfg.guild_id)
        self.perms_lock = asyncio.Lock()
        self.perms_revision = 0
        self.floors: dict[str, str | None] = {}
        self.permission_options: dict[str, dict[str, int]] = {}
        self.tz = ZoneInfo(cfg.timezone)
        api_mode = cfg.host_source == "api"
        self.host = None if api_mode else Host(cfg.host_root)
        self.api_source: hostsource.ApiSource | None = None
        self.http_session: aiohttp.ClientSession | None = None
        self.docker: Docker | None = None
        self.containers: list[Container] = []
        self._channels_checked = False
        self._audit_wrong_guild_warned = False
        self.commands_synced = asyncio.Event()
        self.activation_failed = False
        self.cleanup = cleanup.Cleanup(self)
        self._inventory = Inventory()
        self.engine: Engine | None = None
        self._engine_at = -ENGINE_EVERY
        self._release_at = -RELEASE_EVERY
        self._release_wait = RELEASE_EVERY
        self._release_checked: float | None = None
        self._release_error: str | None = None
        self.update_available = False
        self.latest_release: str | None = None
        self.svc_results: list[services.Result] = []
        self.exposed: list[tuple[str, int]] | None = None
        self.nodes: list[tuple[int, float | None, str]] | None = (
            None if cfg.relays and self.runs.on("services") else [])  # None: not pinged yet
        self.node_versions: dict[str, str | None] = {}
        self.helper_node: Node | None = None
        self._helper_error: str | None = None
        self._ups_shutdown_error: str | None = None
        self._vms_error: str | None = None
        self.vms: dict[str, list[str]] | None = None
        self.speedtest = speedtest.Poller()
        self._svc_at = -SERVICES_EVERY
        self._svc_task: asyncio.Task | None = None
        self.array: unraid.Array | None = None
        state = self._load_state()
        self.rate_budget.restore(state["rate_budget"])
        self._task_times: dict[str, tasktimes.Record] = state["task_times"]
        self.maintenance: maintenance.Mode | None = state["maintenance"]
        self.maintenance_lock = asyncio.Lock()
        self.net_hosts: list[str] = state["net_hosts"]
        self.parity_log = paritycmd.Live(self, state["parity_log"])
        self.maintenance_notices = Outbox("Maintenance")
        self.boards = [Board(o.channel, render={**cfg.render, **o.render}, sections=o.sections,
                             image_every=o.image_every if o.image_every is not None else cfg.image_every,
                             edit_every=o.edit_every if o.edit_every is not None else cfg.edit_every)
                       for o in cfg.outputs]
        self.main = self.boards[0]
        for n, b in enumerate(self.boards):
            b.phase = n * min(board.edit_every for board in self.boards) / len(self.boards)
            ids = state["messages"].get(b.channel_id, [])
            for i, mid in enumerate(ids):
                message = b if i == 0 else boards.child(b, i)
                if i:
                    b.messages.append(message)
                message.message_id = mid
                message.phase = b.phase + i * min(1.0, b.edit_every / len(ids))
                message.image_slot = self._slot(message.image_every)
                message.edit_slot = delivery.edit_slot(self, message)
        self.window = min(charts.parse_span(state.get("window", "")) or charts.DEFAULT_WINDOW,
                          cfg.history_days * charts.DAY)
        history_name = "history-api.db" if api_mode else "history.db"
        # Path comes from the operator's config, not from a Discord user or the network. reviewed 2026-11
        # bearer:disable python_lang_path_traversal
        self.history = charts.History(os.path.join(os.path.dirname(cfg.state_file) or ".", history_name),
                                      cfg.history_days * charts.DAY)
        self._snap: Snapshot | None = None
        self._ups = ups.Reading() if cfg.ups and self.runs.on("ups") else None
        self.events = events.Feed(cfg.events_shown, (*previewlog.secrets_of(cfg), cfg.token, cfg.jellyfin_key,
            cfg.speedtest_key, cfg.speedtest_run_key, *(r.key for r in cfg.relays),
            *(os.environ.get(f.token_env, "") for f in cfg.forges),
            os.environ.get(cfg.helper.key_env, "") if cfg.helper else ""))
        self.power = power.Watch()
        self.tasks_watch = tasknotify.Watch()
        self.forges = [forges.Monitor(settings, i) for i, settings in enumerate(cfg.forges)] \
            if self.runs.on("forges") else []
        self.sample_loop.change_interval(seconds=cfg.interval)
        apps_name = "apps-api.json" if api_mode else "apps.json"
        # Fixed filename under the operator-configured state directory, never an app name. reviewed 2026-11
        # bearer:disable python_lang_path_traversal
        self.app_history = apphistory.AppHistory(int(cast(float, self.sample_loop.seconds)),
                                                  os.path.join(os.path.dirname(cfg.state_file) or ".", apps_name),
                                                  self.window)
        self._primed = False
        self._upload_at = -math.inf
        self._upload_wall = state["upload_at"]  # kept across restarts, so a restart cannot spend the budget again
        if self._upload_wall is not None:
            self._upload_at = time.monotonic() - (time.time() - self._upload_wall)
        self._image_spacing = state["image_spacing"]
        self._image_retry = state["image_retry"]
        delivery.restored(self)
        self._tick: int | None = None
        self._delivery_started = False
        self._system: list[sysimage.Row] = []
        self._status: tuple[int, str] | None = None
        self._sections: list[panel.Section] = []
        self._loads: collections.deque[tuple[float, float, float]] = collections.deque(
            maxlen=max(2, 60 // cfg.interval + 1))
        self._lock = asyncio.Lock()
        self._media_lock = asyncio.Lock()
        self._collect_lock = asyncio.Lock()
        self._snapshot: panelwork.RenderSnapshot | None = None
        self.lead = prep.Lead()
        self._drawn: dict[tuple[int, int], tuple[tuple[str, ...], list[tuple[str, bytes]]]] = {}

    @property
    def _image_spacing(self) -> float:
        return max(self._base_image_spacing, self.rate_budget.media_spacing(delivery.MAX_IMAGE_SPACING))

    @_image_spacing.setter
    def _image_spacing(self, value: float) -> None:
        self._base_image_spacing = value

    def _slot(self, every: int) -> int:
        """Local wall-clock slot number; it moves back an hour when DST ends, which still reads as a new slot."""
        now = time.time()
        offset = datetime.fromtimestamp(now, self.tz).utcoffset()
        return int((now + (offset.total_seconds() if offset else 0)) // every)

    # Path comes from the operator's config, not from a Discord user or the network. reviewed 2026-11
    # bearer:disable python_lang_path_traversal
    def _load_state(self) -> dict:
        try:
            with open(self.cfg.state_file) as f:
                state = formats.load(json.load(f), "bot state", 1)
        except FileNotFoundError:
            log.info("no state file; first start")
            state = {}
        except OSError as error:
            delivery.state_unreadable(error)
            state = {"maintenance": maintenance.UNREADABLE_STATE}
        except formats.FormatError:
            raise
        except (TypeError, ValueError):
            log.warning("state file is invalid; Discord rate budget starts fresh")
            state = {"maintenance": maintenance.UNREADABLE_STATE}
        got = state.get("messages")
        messages = {int(k): ids for k, v in got.items() if k.isdigit() and (ids := boards.restore_ids(v))} \
            if isinstance(got, dict) else {}
        def number(name: str, default: float) -> float:
            value = state.get(name)
            return (float(value) if isinstance(value, (int, float)) and not isinstance(value, bool)
                    and 0 <= value <= 10**12 else default)
        upload = number("upload_at", -math.inf)
        retry = number("image_retry", 0.0)
        if upload > time.time() + config.MAX_IMAGE_SPACING:
            upload = -math.inf
        if retry > time.time() + 86400:
            retry = 0.0
        return {"messages": messages, "window": state.get("window") if isinstance(state.get("window"), str) else "",
                "rate_budget": state.get("rate_budget"),
                "upload_at": upload if math.isfinite(upload) else None,
                "image_spacing": delivery.bounded_spacing(number("image_spacing", config.IMAGE_FLOOR)),
                "image_retry": retry,
                "task_times": tasktimes.restore(state.get("task_times")),
                "maintenance": maintenance.restore(state.get("maintenance"), time.time()),
                "net_hosts": netcmd.restore(state.get("net_hosts")), "parity_log": state.get("parity_log")}

    # Path comes from the operator's config, not from a Discord user or the network. reviewed 2026-11
    # bearer:disable python_lang_path_traversal
    def _save_state(self) -> None:
        os.makedirs(os.path.dirname(self.cfg.state_file) or ".", exist_ok=True)
        tmp = self.cfg.state_file + ".tmp"
        spacing = self._image_spacing
        with open(tmp, "w") as f:
            json.dump(formats.dump({"messages": boards.message_state(self.boards),
                       "window": charts.span(self.window), "upload_at": self._upload_wall,
                       "task_times": self._task_times,
                       **({"maintenance": maintenance.dump(self.maintenance)} if self.maintenance else {}),
                       **({"net_hosts": self.net_hosts} if self.net_hosts else {}),
                       **({"parity_log": self.parity_log.dump()} if self.parity_log.record else {}),
                       **({"rate_budget": budget} if (budget := self.rate_budget.dump()) is not None else {}),
                       **({"image_spacing": spacing, "image_retry": self._image_retry}
                          if spacing > config.IMAGE_FLOOR or self._image_retry else {})}, 1), f)
        os.replace(tmp, self.cfg.state_file)

    def maintenance_mark(self) -> str:
        return "During maintenance: " if maintenance.active(self.maintenance, time.time()) else ""

    def command_channels(self) -> set[int]:
        return {channel} if (channel := self.cfg.commands_channel_id) else {board.channel_id for board in self.boards}

    def channels_text(self) -> str:
        return ", ".join(f"<#{c}>" for c in sorted(self.command_channels())[:20])

    def rate_channel(self, channel_id: int | None) -> str:
        if channel_id == self.cfg.audit_channel_id and channel_id:
            return "audit"
        for n, board in enumerate(self.boards, 1):
            if board.channel_id == channel_id:
                return f"o{n}" if n <= 999 else "other"
        return "commands" if channel_id in self.command_channels() else "other"

    async def invoke_application_command(self, ctx: discord.ApplicationContext) -> None:
        qualified = ctx.command.qualified_name if ctx.command else None
        if qualified:
            self.command_counts[qualified.split()[0]] += 1
        key = rateevents.command(ctx.interaction.data, self.floors, qualified)
        with rateevents.scope(self.rate_budget.events, "command", self.rate_channel(ctx.interaction.channel_id),
                              command=key):
            await super().invoke_application_command(ctx)

    async def process_application_commands(
            self, interaction: discord.Interaction, auto_sync: bool | None = None) -> None:
        """Route commands and autocomplete only to the configured command channels."""
        if not self.upgrade.active or interaction.guild_id != self.cfg.guild_id:
            return
        kind = getattr(interaction, "type", None)
        in_channel = interaction.channel_id in self.command_channels()
        if in_channel and kind != discord.InteractionType.auto_complete:
            await super().process_application_commands(interaction, auto_sync)
            return
        key = rateevents.command(interaction.data, self.floors)
        if in_channel and commands.can_autocomplete(self, interaction, key):
            await super().process_application_commands(interaction, auto_sync)
            return
        try:
            with rateevents.scope(self.rate_budget.events, "command", self.rate_channel(interaction.channel_id),
                                  command=key):
                if kind == discord.InteractionType.auto_complete:
                    await interaction.response.send_autocomplete_result(choices=[])
                elif kind == discord.InteractionType.application_command:
                    commands.log_refusal("routing", "outside channels", "command refused: outside the command channels")
                    await interaction.response.send_message(
                        f"Use this bot's commands in {self.channels_text()}.", ephemeral=True)
        except (discord.HTTPException, discordauth.Blocked) as e:
            log.warning("could not answer a command outside the bot's channels: %s", failure(e))

    async def start(self, token: str, *, reconnect: bool = True) -> None:
        """Sampling starts before login, so the history keeps filling while Discord is down or rate limited."""
        try:
            if self.upgrade.committed():
                self.upgrade.active = True
                await panelwork.start_workers(self)
            else:
                self.upgrade.start(self._admit_trial, self._activation_failed)
            await super().start(token, reconnect=reconnect)
        except (Exception, asyncio.CancelledError):
            await self.upgrade.close()
            await looplag.stop()
            if self.api_source is not None:
                self.sample_loop.cancel()
                await self.api_source.close()
            raise

    def _trial_heartbeat(self) -> bool:
        if not self.is_ready():
            return False
        health.beat(self.cfg.interval, trial=True)
        return True

    async def _admit_trial(self) -> None:
        await self.upgrade.wait(self._trial_heartbeat)
        await panelwork.start_workers(self)
        self.upgrade.active = True
        if "connect" in self.upgrade.deferred:
            await self.on_connect()
        if "ready" in self.upgrade.deferred and self.is_ready():
            await self.on_ready()
        self.upgrade.deferred.clear()

    async def _activation_failed(self, error: Exception) -> None:
        if self.activation_failed:
            return
        log.error("Data generation activation failed (%s); stopping so the container restarts", type(error).__name__)
        self.activation_failed = True
        await self.close()

    def _startup_complete(self) -> bool:
        return not self.upgrade.generation or (not self.activation_failed and self.upgrade.ready
                                               and self.commands_synced.is_set())

    async def on_connect(self) -> None:
        if self.upgrade.defer("connect"):
            return
        if await panelwork.startup_step(self, super().on_connect()):
            self.commands_synced.set()

    async def on_ready(self) -> None:
        if self.upgrade.defer("ready"):
            return
        await panelwork.startup_step(self, panelwork.start_ready_workers(self))

    async def on_guild_join(self, guild: discord.Guild) -> None:
        if self.upgrade.active and guild.id != self.cfg.guild_id:
            await guild.leave()

    async def on_application_command_error(self, ctx: discord.ApplicationContext,
                                           exception: discord.DiscordException) -> None:
        log.error("command %s failed: %s", commands.name(ctx), failure(exception))
        try:
            await ctx.respond(commands.FAILED, ephemeral=True)
        except discord.HTTPException:
            pass

    async def on_application_command_completion(self, ctx: discord.ApplicationContext) -> None:
        """Timed from Discord's interaction timestamp, so the figure includes delivery to the bot."""
        ms = (discord.utils.utcnow() - ctx.interaction.created_at).total_seconds() * 1000
        log.info("command %s returned in %.0f ms", commands.name(ctx), ms)

    async def close(self) -> None:
        try:
            await self.upgrade.close()
            await looplag.stop()
            self.sample_loop.cancel()
            self.panel_loop.cancel()
            self.cleanup.cancel()
            if self.api_source is not None:
                await self.api_source.close()
            await self.parity_log.close()
            await asyncio.to_thread(self.events.close)
            await self.maintenance_notices.close()
            try:
                self._save_state()
            except OSError:
                log.warning("could not persist the Discord rate budget on shutdown")
            for monitor in self.forges:
                await monitor.close()
            if self._svc_task:
                self._svc_task.cancel()
            if self.http_session:
                await self.http_session.close()
            await asyncio.to_thread(self.app_history.close)
            self.history.close()
        finally:
            await super().close()

    async def sample(self) -> None:
        """Poll and record the host. File mode uses its first poll to set the rate baseline."""
        await self._poll_docker()
        if self.cfg.ups and self.runs.on("ups"):
            started = time.monotonic()
            try:
                self._ups = await ups.read(self.cfg.ups)
            except (Exception, asyncio.CancelledError) as error:
                self.runs.done("ups", started, type(error).__name__)
                raise
            self.runs.done("ups", started, ups._failure)
            self.power.observe(self, self._ups)
        snap = await panelwork._sample_host(self)
        if snap is None:
            return
        self._snap = snap
        if snap.load is None:
            self._loads.clear()
        else:
            self._loads.append(snap.load)
        row = self.history.add(snap)
        self.app_history.add(snap, self.window, row[0])
        await asyncio.to_thread(self.history.store, row)
        await asyncio.to_thread(self.app_history.store)

    @tasks.loop(seconds=10)
    async def sample_loop(self) -> None:
        try:
            await self.sample()
            if self._startup_complete():
                health.beat(self.cfg.interval)
        except Exception as e:  # noqa: BLE001 -- the loop must survive any error; only the class is logged. reviewed 2026-11
            detail = failure(e)
            log.error("sampling failed: %s", detail)

    async def _poll_docker(self) -> None:
        if not self.docker or not self.runs.on("docker"):
            return
        started, error = time.monotonic(), None
        try:
            try:
                self.containers = await self.docker.list()
                self._inventory.success()
            except (TimeoutError, aiohttp.ClientError) as e:
                self._inventory.failed = True
                error = type(e).__name__
                logging.getLogger(collectors.LOGGERS["docker"]).warning("docker list failed: %s", failure(e))
            if time.monotonic() - self._engine_at > ENGINE_EVERY:
                self._engine_at = time.monotonic()
                try:
                    self.engine = await self.docker.info()
                except (TimeoutError, aiohttp.ClientError, ValueError) as e:
                    error = type(e).__name__
                    logging.getLogger(collectors.LOGGERS["docker"]).warning("docker info failed: %s", failure(e))
        except (Exception, asyncio.CancelledError) as exc:
            error = type(exc).__name__
            raise
        finally:
            self.runs.done("docker", started, error)

    async def _issues(self, snap: Snapshot, arr: unraid.Array | None, smart: list[str] | None) -> list[panel.Row]:
        """One feed: the local checks, Netdata's alarms, and the service alerts, worst first."""
        issues = [] if self.cfg.host_source == "api" else panel.alerts(
            snap, arr, self.containers if self.runs.on("docker") else [], self.cfg.thresholds, smart)
        if self.http_session and self.runs.on("forges"):
            await forges.poll(self.forges, self.http_session, FIRST_CHECK_WAIT, self.runs)
        if self.cfg.netdata_url and self.http_session and self.runs.on("netdata"):
            started, error = time.monotonic(), None
            try:
                issues += await netdata.alarms(self.http_session, self.cfg.netdata_url, self.cfg.netdata_ignore)
            except (TimeoutError, aiohttp.ClientError, ValueError) as e:
                error = type(e).__name__
                logging.getLogger(collectors.LOGGERS["netdata"]).warning("netdata alarms failed: %s", failure(e))
                issues.append((panel.WARNING, "Netdata unreachable"))
            except (Exception, asyncio.CancelledError) as exc:
                error = type(exc).__name__
                raise
            finally:
                self.runs.done("netdata", started, error)
        if (self.runs.on("services") and (self.cfg.services or self.cfg.public_host or self.cfg.relays)
                and self.http_session
                and time.monotonic() - self._svc_at >= SERVICES_EVERY
                and (self._svc_task is None or self._svc_task.done())):
            self._svc_at = time.monotonic()
            self._svc_task = asyncio.create_task(self._check_services(self.http_session))
            if not self.svc_results and self.exposed is None:  # first run: the first image upload must include it
                await asyncio.wait({self._svc_task}, timeout=FIRST_CHECK_WAIT)
        return sorted(issues + (services.alerts(self.cfg.services, self.svc_results)
                                if self.runs.on("services") else []), key=lambda r: -r[0])

    @property
    def embed_limit(self) -> int:
        return EMBED_LIMIT

    def _fit(self, board: Board, sections: list[panel.Section], images: bool = True) -> list[discord.Embed]:
        return board_delivery.render(self, board, sections, not images or not board.channel_id, EMBED_LIMIT, NOTE_ROOM)

    async def build(self) -> list[discord.Embed]:
        """The main panel's embeds from fresh sections."""
        sections = await self.collect()
        async with self._lock:
            return self._fit(self.main, sections)

    def _container_jobs(self) -> list[dict[str, str]]:
        return jobs.container_jobs(self.containers)

    async def _read_tasks(self) -> dict | None:
        if self.cfg.helper is None:
            self.helper_node = None
            self._helper_error = None
            return None
        hostname = self.array.name if self.array and self.array.name else "unknown"
        started, version, ms = time.monotonic(), None, None
        bundle_version, entry_sha256 = None, None
        try:
            identity = await helperclient.request(self.cfg.helper, "hello")
            version, ms = identity["version"], (time.monotonic() - started) * 1000
            bundle_version, entry_sha256 = identity["bundle_version"], identity["entry_sha256"]
            data = await helperclient.request(self.cfg.helper, "tasks")
        except helperclient.Error as error:
            message = (str(error) if isinstance(error, helperclient.ProtocolMismatch)
                       else f"helper is unavailable or its tasks could not be read: {error.reason}")
            if message != self._helper_error:
                log.warning("%s", message)
            self._helper_error = message
            self.helper_node = Node("helper", hostname, version, panel.WARNING, ms, bundle_version, entry_sha256)
            return None
        if self._helper_error is not None:
            log.info("helper tasks readable again")
        self._helper_error = None
        self.helper_node = Node("helper", hostname, version, panel.FINE, ms, bundle_version, entry_sha256)
        return data

    async def collect(self, at: float | None = None) -> list[panel.Section]:
        return await panelwork.collect(self, at)

    async def _read_array(self) -> unraid.Array | None:
        if self.cfg.host_source == "api":
            return await self.api_source.array() if self.api_source is not None else None
        return await asyncio.to_thread(unraid.read, self.cfg.emhttp)

    async def _read_vms(self) -> dict[str, list[str]] | None:
        return await panelwork._read_vms(self)

    async def _read_ups_shutdown(self) -> dict:
        return await panelwork._read_ups_shutdown(self)

    async def _check_services(self, http: aiohttp.ClientSession) -> None:
        if not self.runs.on("services"):
            return
        started, error = time.monotonic(), None
        try:
            started = self._svc_at if self._svc_task is asyncio.current_task() else time.monotonic()
            rs = self.cfg.relays
            await self._check_nodes(http)
            async def remote(target: str, expect: str) -> tuple[bool, str, float] | None:
                if not target.startswith("tcp://"):
                    return await relay.probe_any(http, rs, target, expect)
                answers = await asyncio.gather(*(relay.ask(http, r, [{"tcp": target[6:]}]) for r in rs))
                got = [answer[0] for answer in answers if answer]
                return next((g for g in got if g[0]), got[0] if got else None)
            cache: services.Cache = getattr(self, "_svc_cache", {})
            self._svc_cache = cache
            self.svc_results = await services.check_all(
                self.cfg.services, self.containers, http, remote if rs else None, cache=cache, every=SERVICES_EVERY,
                now=started)
            if rs and self.cfg.public_host:
                by_port = {p: c.name for c in self.containers for p in c.ports}
                got = await relay.open_ports_any(http, rs, self.cfg.public_host, list(by_port))
                self.exposed = None if got is None else [(by_port[p], p) for p in got]
        except Exception as e:  # noqa: BLE001 -- the loop must survive any error; only the class is logged. reviewed 2026-11
            detail = failure(e)
            error = type(e).__name__
            logging.getLogger(collectors.LOGGERS["services"]).error("service checks failed: %s", detail)
        else:
            why = [f"{svc.name}: {result.why or 'not ok'}" for svc, result in zip(self.cfg.services, self.svc_results)
                   if result.level > panel.FINE]
            why += [f"relay {i + 1}: {reason.split(' (', 1)[0] or 'not ok'}"
                    for i, (lv, _, reason) in enumerate(self.nodes or []) if lv > panel.FINE]
            if self.exposed is None and self.cfg.public_host and self.cfg.relays:
                why.append("open-port check: no result")
            if why:
                error = "failed"
                self.collector_why["services"] = [panel.clip(panel.plain(line, 200), 80) for line in why]
        if error != "failed":
            self.collector_why.pop("services", None)
        self.runs.done("services", started, error)

    async def _check_nodes(self, http: aiohttp.ClientSession) -> None:
        rs = self.cfg.relays
        pinged = await asyncio.gather(*(relay.ping(http, r) for r in rs))
        for index, ((was, _, _), (lv, _, _, _)) in enumerate(zip(
                self.nodes or [(panel.FINE, None, "")] * len(rs), pinged), 1):
            if lv != was:
                logging.getLogger(collectors.LOGGERS["services"]).log(
                    logging.INFO if lv == panel.FINE else logging.ERROR, "relay %d: %s", index,
                        "ok" if lv == panel.FINE else "certificate mismatch" if lv == panel.CRITICAL else "unreachable")
        self.nodes = [(lv, ms, why) for lv, ms, why, _ in pinged]
        self.node_versions = {r.url: version for r, (_, _, _, version) in zip(rs, pinged)}

    def _node_hostname(self) -> str:
        if self.cfg.host_source == "api":
            snapshot = self._snapshot
            if snapshot is None or not panelwork.render_current(self, snapshot):
                return "unknown"
            return snapshot.api_hostname or "unknown"
        return self.array.name if self.array and self.array.name else "unknown"

    def node_inventory(self) -> list[Node]:
        hostname = self._node_hostname()
        nodes = [Node("bot", hostname, __version__)]
        nodes.extend(Node(r.url, urlsplit(r.url).hostname or "unknown", self.node_versions.get(r.url))
                     for r in self.cfg.relays)
        helper = self.helper_node
        if helper is not None and self.cfg.host_source == "api":
            helper = replace(helper, hostname=hostname)
        nodes.append(helper or Node("helper", hostname, None))
        return nodes

    def update_report(self, node: Node) -> str:
        return releases.update_report(self, node)

    @tasks.loop(seconds=2)  # cheap when the slot has not changed; keeps edits within 2s of the boundary
    async def panel_loop(self) -> None:
        if self._snap is None:
            return
        try:
            await self._run_due()
            if not self._pending() and (prepared := await prep.ahead(self)) is not None:
                await self._run_due(prepared)
        except Exception as e:  # noqa: BLE001 -- the loop must survive any error; only the class is logged. reviewed 2026-11
            detail = failure(e)
            log.error("panel update failed: %s", detail)

    def _pending(self) -> bool:
        return any(delivery.edit_due(self, message) and time.time() >= board.retry_at
                   for board in self.boards for message in board.messages)

    async def _run_due(self, prepared: prep.Prepared | None = None) -> None:
        full = self._pending()
        tick = self._slot(TICK)
        if not full and tick == self._tick:
            return
        self._tick = tick
        if full:
            await self.refresh(scheduled=True, prepared=prepared)
        else:
            if not self._sections:
                sections = await self.collect()
                for board in self.boards:
                    self._fit(board, sections)
            if any(self._wants_images(b) and self._due(b, False) for b in self.boards):
                await self.refresh(images_only=True, prepared=prepared)

    def _boundary(self, t: float, every: int) -> float:
        """The next local wall-clock multiple of every after t."""
        offset = datetime.fromtimestamp(t, self.tz).utcoffset()
        off = offset.total_seconds() if offset else 0
        return ((t + off) // every + 1) * every - off

    def schedule(self, now: float, uploaded: Message | None = None) -> dict[int, list[float]]:
        """Projected upload times, two per channel with images, from the real budget: the last upload, IMAGE_FLOOR,
        TICK alignment, each channel's slot, and the longest-waiting-first order refresh() uses."""
        return delivery.schedule(self, now, uploaded)

    def image_keys(self, board: Message | None = None) -> tuple[str, ...]:
        board = board or self.main
        sections = board.snapshot.sections if board.snapshot else self._sections
        return tuple(s.key for s in sections if board.modes.get(s.key) == "image")

    def _wants_images(self, board: Message) -> bool:
        selected = [key for key in (config.SECTIONS if board.sections is None else board.sections)
                    if (key != "forges" or self.forges) and (key != "events" or self.cfg.events_enabled)
                    and (key != "vms" or self.vms is not None)]
        return bool(self.image_keys(board)) or any(
            (board.mode or board.render.get(key, "image")) == "image" for key in selected)

    async def _check_release(self, repo: str) -> None:
        """Cache the latest public release for a few hours; network failures keep the last known result."""
        if not self.runs.on("release") or time.monotonic() - self._release_at < self._release_wait \
                or not self.http_session:
            return
        self._release_at = time.monotonic()
        started = time.monotonic()
        try:
            result = await releases.fetch(self.http_session, repo)
        except (Exception, asyncio.CancelledError) as error:
            self.runs.done("release", started, type(error).__name__)
            raise
        if result.error:
            self.collector_why["release"] = [result.error]
        else:
            self.collector_why.pop("release", None)
        self.runs.done("release", started, "failed" if result.error else None)
        self._release_at = time.monotonic()
        self._release_checked, self._release_error = time.time(), result.error
        self._release_wait = RELEASE_EVERY if result.error is None else max(RELEASE_RETRY, result.retry_after)
        if result.error:
            logging.getLogger(collectors.LOGGERS["release"]).debug("release check failed: %s", result.error)
        else:
            self.latest_release = result.tag
            self.update_available = result.tag is not None and releases.newer(result.tag, __version__)

    async def image_files(self, board: Message | None = None) -> list[discord.File]:
        board = board or self.main
        ready = self._drawn.pop(delivery.identity(board), None)
        if ready is None or ready[0] != delivery.keys(self, board):
            ready = (), await self.draw_images(board, board.render_at if board.render_at is not None else time.time())
        return [discord.File(io.BytesIO(png), name) for name, png in ready[1]]

    async def draw_images(self, board: Message, now: float) -> list[tuple[str, bytes]]:
        async with self._lock:
            snapshot = board.snapshot or self._snapshot
            disks = list(snapshot.disks) if snapshot else [
                (panel.drive(d.name), d.used_pct, d.temp, *self.cfg.thresholds["disk_full"])
                for d in (self.array.disks if self.array else []) if d.used_pct is not None]
            samples = list(snapshot.samples) if snapshot else list(self.history.samples)
            sections = snapshot.sections if snapshot else tuple(self._sections)
            system = list(snapshot.system) if snapshot else list(self._system)
            status = snapshot.status if snapshot else self._status
            window, tz = (snapshot.window, snapshot.tz) if snapshot else (self.window, self.tz)
            gap = snapshot.gap if snapshot else 3 * self.cfg.interval
            update = snapshot.update_available if snapshot else self.update_available
            wanted = set(delivery.keys(self, board))
            plan = delivery.message_schedule(self, now, board).get(delivery.identity(board)) or [now, now]
            note = view.footer_spans(plan[0] if board.channel_id else None, tz, update)

            @renderbudget.serialized
            def draw() -> list[tuple[str, bytes]]:
                out = []
                for s in (s for s in sections if s.key in wanted):
                    if s.key == "system":
                        bars = charts.disk_bars(disks, now, tz, wrap=snapshot is not None and snapshot.api)
                        parts = [sysimage.render(system, now, tz, status), *([bars] if bars else [])]
                    elif s.key == "history":
                        parts = [charts.render(samples, window, now, tz, gap=gap)]
                    else:
                        parts = [view.image(s, now=now, tz=tz)]
                    out.append((view.filename(s), parts))
                return [(name, view.stack(parts, note, icon="github")) for name, parts in out]
            return await asyncio.to_thread(draw)

    async def refresh(self, force_images: bool = False, images_only: bool = False, scheduled: bool = False,
                      prepared: prep.Prepared | None = None, gate: Gate | None = None) -> None:
        """Refresh outputs, or only due edits/images when scheduled; a failed output does not stop the others.
        prepared holds sections and images drawn ahead for this boundary, so the send does not wait on them.
        gate must allow the refresh before it and before each board that waited for its lock."""
        if prepared and not panelwork.render_current(self, prepared.snapshot):
            prepared = None
        sections = prepared.sections if prepared else await self.collect()
        snapshot = prepared.snapshot if prepared else self._snapshot
        if gate and not await gate():
            return
        held = {}
        waiting = []
        tasks = []
        def configure(board: Board) -> None:
            board.snapshot = snapshot
            board.modes = {s.key: board.mode or board.render.get(forges.group(s.key), "image") for s in sections
                           if board.sections is None or forges.group(s.key) in board.sections}
            channel = self.get_channel(board.channel_id)
            if isinstance(channel, discord.TextChannel) and channel.guild.id == self.cfg.guild_id:
                board_delivery.layout(self, board, sections, EMBED_LIMIT)
            for message in board.messages:
                message.snapshot = snapshot
                if force_images:
                    delivery.due(self, message, True)
            if prepared:
                self._drawn.update({key: value for key, value in prepared.files.items()
                                    if key[0] == board.channel_id})

        try:
            for board in self.boards:
                if not board.lock.locked():
                    await board.lock.acquire()
                    held[id(board)] = board
                else:
                    waiting.append(board)
            async with self._lock:
                if scheduled and not self._delivery_started:
                    self._delivery_started = True
                    for board in held.values():
                        if board.message_id is None:
                            board.retry_at = max(board.retry_at, time.time() + board.phase)
                for board in held.values():
                    configure(board)

            async def dispatch(board: Board, queued: bool) -> None:
                if queued:
                    await board.lock.acquire()
                    held[id(board)] = board
                try:
                    if queued and gate and not await gate():
                        return
                    if queued:
                        async with self._lock:
                            configure(board)
                    await update(board)
                except Exception as e:  # noqa: BLE001 -- the loop must survive any error; only the class is logged. reviewed 2026-11
                    detail = failure(e)
                    log.error("panel update in channel %s failed: %s", board.channel_id, detail)
                finally:
                    for key in [key for key in self._drawn if key[0] == board.channel_id]:
                        self._drawn.pop(key)
                    held.pop(id(board))
                    board.lock.release()

            async def update(board: Board) -> None:
                if images_only and not (self._wants_images(board) and self._due(board, False)):
                    return
                if time.time() < board.retry_at:
                    return
                pending = any(delivery.edit_due(self, message) for message in board.messages)
                if scheduled and not pending \
                        and not (self._wants_images(board) and self._due(board, False)):
                    return
                only_images = images_only or scheduled and not pending
                board.scheduled = scheduled
                await self._refresh(board, sections, force_images, images_only=only_images)

            ready = [(board, False) for board in held.values()] + [(board, True) for board in waiting]
            tasks = [asyncio.create_task(dispatch(board, queued))
                     for board, queued in sorted(ready, key=lambda entry: entry[0].image_at)]
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            for board in held.values():
                board.lock.release()

    async def latest(self) -> list[discord.Embed]:
        """The main panel's last embeds, built once if the loop has not run yet. Never polls the host a second time."""
        if not self.main.embeds:
            async with self.main.lock:
                if not self.main.embeds:
                    self.main.embeds = await self.build()
        return [embed for message in self.main.messages for embed in message.embeds]

    async def status_reply(self) -> tuple[list[discord.Embed], list[discord.File]]:
        return await panelwork.status_reply(self)

    def _due(self, board: Message, force: bool) -> bool:
        """Images every image_every seconds per channel, and at most one upload per IMAGE_FLOOR for the whole bot,
        forced or not. A text-only edit keeps the images already on a message."""
        if isinstance(board, Board):
            if not self.image_keys(board) and self._wants_images(board) \
                    and board.image_slot != self._slot(board.image_every) \
                    and time.monotonic() - self._upload_at >= self._image_spacing:
                return True
            return any(delivery.due(self, message, force) for message in board.messages)
        return delivery.due(self, board, force)

    async def _refresh(self, board: Board, sections: list[panel.Section], force_images: bool,
                       images_only: bool = False) -> None:
        await board_delivery.refresh(self, board, sections, force_images, images_only)

    async def _send(self, board: Message, send, embeds: list[discord.Embed], files: list[discord.File] | None,
                    keys: tuple[str, ...], edit: bool) -> discord.Message:
        sections = tuple(dict.fromkeys(forges.group(k) for k in board.embed_keys
                                       if forges.group(k) in config.SECTIONS))
        with rateevents.scope(self.rate_budget.events, "panel-edit" if edit else "panel-post",
                              self.rate_channel(board.channel_id), packet=min(99, board.position + 1),
                              sections=sections):
            return await delivery.transmit(self, board, send, embeds, files, keys, edit,
                                           upload_wait=UPLOAD_WAIT, image_wait=IMAGE_WAIT)

    async def _sweep(self, channel: discord.TextChannel, board: Board) -> None:
        await board_delivery.cleanup(self, channel, board)

    def audit_channel(self) -> discord.TextChannel | None:
        ch = self.get_channel(self.cfg.audit_channel_id) if self.cfg.audit_channel_id else None
        if not isinstance(ch, discord.TextChannel):
            return None
        if ch.guild.id != self.cfg.guild_id:
            if not self._audit_wrong_guild_warned:
                self._audit_wrong_guild_warned = True
                log.warning("audit channel is outside the configured guild")
            return None
        return ch

    async def audit(self, user: discord.User | discord.Member | discord.ClientUser, text: str) -> bool:
        """Log and post to the audit channel. False when the post did not land, so callers can fail closed."""
        log.info("audit: %s (%s) %s", user, user.id, text)
        ch = self.audit_channel()
        if ch is None or self.rate_budget.auth.blocked(ch.id):
            log.warning("audit post skipped: %s", "no audit channel" if ch is None else "channel blocked")
            return False
        try:
            with rateevents.scope(self.rate_budget.events, "audit", "audit"):
                await ch.send(f"<@{user.id}> {text}", allowed_mentions=discord.AllowedMentions.none())
        except (discord.HTTPException, discordauth.Blocked) as e:
            log.error("audit post failed: %s", failure(e))
            return False
        return True


def main() -> None:
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    path = os.environ.get("SHAZZZBOT_CONFIG", "/config/config.toml")
    try:
        cfg, settings = configstate.State.load(path)
    except formats.FormatError as e:
        raise SystemExit(f"{path}: {e}") from None
    logsetup.configure(cfg.log_level, cfg.debug_hours, overrides=cfg.collectors_log_levels)
    bot = Bot(cfg, settings, upgrade=upgradegate.from_environment())
    commands.register(bot)
    bot.run(cfg.token)
    if bot.activation_failed:
        raise SystemExit(1)
