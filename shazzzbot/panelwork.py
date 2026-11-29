"""Gather external panel inputs before committing a coherent render snapshot."""
from __future__ import annotations

import asyncio
import logging
import math
import time
import weakref
from collections import Counter
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import tzinfo
from typing import TYPE_CHECKING, Any

import aiohttp
import discord

from . import (
    SOURCE_URL,
    charts,
    collectors,
    config,
    doctor,
    forges,
    health,
    helperclient,
    hostsource,
    jellyfin,
    jobs,
    looplag,
    maintenance,
    panel,
    services,
    smart,
    speedtest,
    sysimage,
    tasktimes,
    unraid,
    unraidapi,
    view,
)
from .boards import Board
from .docker import Docker
from .host import Snapshot
from .unraidapi import Operation

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger("shazzzbot")
_MOVERS: weakref.WeakKeyDictionary[Bot, tasktimes.MoverRun] = weakref.WeakKeyDictionary()


async def start_workers(bot: Bot) -> None:
    if bot.cfg.host_source == "api":
        bot.api_source = await _start_api(bot.cfg, lambda: invalidate_api_render(bot))
    bot.http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
    if bot.cfg.docker_proxy and bot.runs.on("docker"):
        bot.docker = Docker(bot.cfg.docker_proxy, bot.http_session)
    bot.sample_loop.start()
    looplag.start()
    from . import preview

    await preview.start(bot)


@dataclass(frozen=True)
class RenderSnapshot:
    sections: tuple[panel.Section, ...]
    system: tuple[sysimage.Row, ...]
    status: tuple[int, str] | None
    samples: tuple[memoryview, ...]
    disks: tuple[charts.DiskBar, ...]
    window: int
    tz: tzinfo
    gap: float
    update_available: bool
    api: bool = False
    api_until: float | None = None
    api_generation: int = 0
    api_hostname: str | None = None


@dataclass
class _Gathered:
    snap: Snapshot
    arr: unraid.Array | None
    task_data: dict | None
    ups_shutdown: dict
    vms: dict[str, list[str]] | None
    smart_list: list[str] | None
    issues: list[panel.Row]
    disk_alerts: dict[str, panel.Row]
    streams: Counter[str] | None
    speed: speedtest.State | None
    api_until: float | None = None
    api_generation: int = 0


async def _start_api(cfg: config.Config, invalidate: Callable[[], None] | None = None) -> hostsource.ApiSource:
    health.publish_api_admission(None)
    settings = unraidapi.settings(cfg.unraid_api_url, cfg.unraid_api_tls_name, cfg.unraid_api_tls_sha256)

    def lost() -> None:
        health.publish_api_admission(None)
        if invalidate is not None:
            invalidate()

    try:
        source = await hostsource.ApiSource.start(
            settings, events=cfg.events_enabled, helper=cfg.helper, on_admission_lost=lost,
        )
    except unraidapi.Error:
        raise SystemExit("Set a valid UNRAID_API_KEY in the bot's .env file.") from None
    health.publish_api_admission(source.admission_deadline(), cfg.interval)
    return source


def invalidate_api_render(bot: Bot) -> None:
    bot._sections, bot._snapshot, bot._system, bot._status = [], None, [], None
    bot.array = bot.vms = None
    bot._drawn.clear()
    bot.events.set_archive(None)


def _api_current(bot: Bot, expiry: float, generation: int) -> bool:
    source = bot.api_source
    return source is not None and source.current(expiry, generation)


def render_current(bot: Bot, snapshot: RenderSnapshot | None) -> bool:
    return bot.cfg.host_source != "api" or (snapshot is not None and (
        snapshot.api_until is None or _api_current(bot, snapshot.api_until, snapshot.api_generation)))


def discord_connected() -> None:
    logger = logging.getLogger("shazzzbot.connection")  # setup's readiness check waits for this exact line
    logger.setLevel(logging.INFO)
    logger.info("Discord connected")


async def startup_step(bot: Bot, step: Coroutine[Any, Any, None]) -> bool:
    """Until a data generation finishes starting, a failed startup callback stops the bot instead of idling unready."""
    if bot.activation_failed:
        step.close()
        return False
    try:
        await step
    except Exception as error:
        if bot._startup_complete():
            raise
        await bot._activation_failed(error)
        return False
    return True


async def start_ready_workers(bot: Bot) -> None:
    first, bot._channels_checked = not bot._channels_checked, True
    try:
        discord_connected()
        if bot.cfg.host_source == "files":
            bot.parity_log.start()
        for g in bot.guilds:
            if g.id != bot.cfg.guild_id:
                log.warning("leaving unexpected guild %s", g.id)
                await g.leave()
        if not bot.panel_loop.is_running():
            bot.panel_loop.start()
    except BaseException:
        if first:
            bot._channels_checked = False
        raise
    if not first:
        return
    bot.cleanup.start()
    await doctor.startup(bot)
    bot.upgrade.ready = True
    log.debug("Finished the first ready handler")


async def _sample_host(bot: Bot) -> Snapshot | None:
    names = {container.id: container.name for container in bot.containers}
    host = bot.host
    if host is None:
        deadline = None
        try:
            source = bot.api_source
            if source is None:
                return Snapshot.unavailable()
            sample = await source.sample(names)
            deadline = source.admission_deadline()
            return sample
        finally:
            health.publish_api_admission(deadline, bot.cfg.interval)
    snap = await asyncio.to_thread(host.poll, names)
    if not bot._primed:
        bot._primed = True
        return None
    return snap


def latest_snapshot(bot: Bot) -> Snapshot:
    if bot.cfg.host_source == "api":
        return bot.api_source.latest_sample() if bot.api_source is not None else Snapshot.unavailable()
    return bot._snap or Snapshot()


async def _read_archive(bot: Bot) -> None:
    if not bot.cfg.events_enabled:
        return
    if bot.cfg.host_source == "api":
        archive = await bot.api_source.archive(bot.cfg.events_shown) if bot.api_source is not None else None
        bot.events.set_archive(archive)
    elif bot.cfg.events_notifications:
        await asyncio.to_thread(bot.events.poll, bot.cfg.events_notifications)


async def _read_ups_shutdown(bot: Bot) -> dict:
    if bot.cfg.helper is None or not bot.cfg.ups or not bot.runs.on("ups"):
        bot._ups_shutdown_error = None
        return {}
    try:
        value = await helperclient.request(bot.cfg.helper, "ups_shutdown")
    except helperclient.Error as error:
        if error.reason != bot._ups_shutdown_error:
            logging.getLogger(collectors.LOGGERS["ups"]).warning("helper ups_shutdown request failed: %s", error.reason)
        bot._ups_shutdown_error = error.reason
        return {}
    if bot._ups_shutdown_error is not None:
        logging.getLogger(collectors.LOGGERS["ups"]).info("helper ups_shutdown request recovered")
    bot._ups_shutdown_error = None
    return value


async def _read_vms(bot: Bot) -> dict[str, list[str]] | None:
    if bot.cfg.host_source == "api":
        bot.vms = await bot.api_source.vms() if bot.api_source is not None else None
        return bot.vms
    if bot.cfg.helper is None or bot.helper_node is not None and bot.helper_node.level != panel.FINE:
        bot.vms = None
        bot._vms_error = None
        return None
    try:
        bot.vms = await helperclient.request(bot.cfg.helper, "vms")
    except helperclient.Error as error:
        bot.vms = None
        if error.reason != bot._vms_error:
            log.warning("helper VM inventory request failed: %s", error.reason)
        bot._vms_error = error.reason
        return None
    if bot._vms_error is not None:
        log.info("helper VM inventory request recovered")
    bot._vms_error = None
    return bot.vms


async def _gather(bot: Bot) -> _Gathered:
    times: dict[str, float] = {}
    step, mark = "array", time.monotonic()
    source = bot.api_source if bot.cfg.host_source == "api" else None
    generation = source.generation if source is not None else 0
    deadlines: list[float] = []

    def capture(*operations: Operation) -> None:
        if source is not None:
            for operation in operations:
                deadline = source.read_deadline(operation)
                deadlines.append(deadline if deadline is not None else -math.inf)

    def lap(name: str) -> None:
        nonlocal step, mark
        now = time.monotonic()
        times[step], step, mark = now - mark, name, now

    try:
        snap = latest_snapshot(bot)
        if source is not None:
            arr, array_until = await source.array_observation()
            if array_until is not None:
                deadlines.append(array_until)
        else:
            arr = await bot._read_array()
        async with bot._lock:
            bot.array = arr
        lap("tasks")
        task_data = await bot._read_tasks()
        if arr is not None and bot.cfg.host_source == "files" and task_data and "smart_flags" in task_data:
            smart.apply(arr.disks, task_data["smart_flags"])
        lap("ups")
        ups_shutdown = await bot._read_ups_shutdown() if bot.runs.on("ups") else {}
        lap("vms")
        vms = await bot._read_vms()
        if vms is not None:
            capture(Operation.INFO, Operation.VMS)
        if bot.cfg.host_source == "api":
            lap("events")
            await _read_archive(bot)
            if bot.events.archive_available():
                capture(Operation.INFO, Operation.ARCHIVE)
            snap = latest_snapshot(bot)
            if source is not None and (deadline := source.sample_deadline()) is not None:
                deadlines.append(deadline)
        lap("issues")
        smart_list = list(task_data["smart"]) if task_data and "smart" in task_data else None
        issues = await bot._issues(snap, arr, smart_list)
        disk_alerts = panel.map_disk_alerts(arr, issues) if arr and source is None else {}
        issues = [disk_alerts.get(text, (lv, text)) for lv, text in issues]
        lap("jellyfin")
        streams = None
        if bot.cfg.jellyfin_url and bot.http_session and bot.runs.on("jellyfin"):
            started, error = time.monotonic(), None
            try:
                streams = await jellyfin.streams(bot.http_session, bot.cfg.jellyfin_url, bot.cfg.jellyfin_key)
            except (TimeoutError, aiohttp.ClientError, ValueError) as e:
                error = type(e).__name__
                logging.getLogger(collectors.LOGGERS["jellyfin"]).warning("jellyfin sessions failed: %s", error)
            except (Exception, asyncio.CancelledError) as exc:
                error = type(exc).__name__
                raise
            finally:
                bot.runs.done("jellyfin", started, error)
        lap("speedtest")
        speed = (await bot.speedtest.read(bot.http_session, bot.cfg, bot.runs)
                 if bot.cfg.speedtest_url and bot.runs.on("speedtest") else None)
        if bot.cfg.host_source == "files":
            lap("events")
            await _read_archive(bot)
        lap("release")
        if bot.runs.on("release"):
            await bot._check_release(SOURCE_URL.removeprefix("https://github.com/"))
        lap("")
    except Exception as e:
        log.debug("gather failed in step %s: %s", step, type(e).__name__)
        raise
    log.debug("gather steps: %s", ", ".join(f"{k} {v:.2f}s" for k, v in times.items()))
    return _Gathered(snap, arr, task_data, ups_shutdown, vms, smart_list, issues, disk_alerts, streams, speed,
                     min(deadlines, default=None), generation)


def _compose(bot: Bot, data: _Gathered, at: float | None, *, display_api: bool | None = None) -> list[panel.Section]:
    from . import bot as runtime

    snap, arr, task_data = data.snap, data.arr, data.task_data
    api = bot.cfg.host_source == "api" if display_api is None else display_api
    ups_shutdown, smart_list = data.ups_shutdown, data.smart_list
    issues, disk_alerts, streams = data.issues, data.disk_alerts, data.streams
    th = bot.cfg.thresholds
    vms, expiry = data.vms, data.api_until
    if expiry is not None and not _api_current(bot, expiry, data.api_generation):
        snap = Snapshot.unavailable()
        bot.array = arr = None
        bot.vms = vms = None
        bot.events.set_archive(None)
        expiry = None
    if bot.cfg.host_source == "api":
        host_issues = panel.alerts(snap, arr, bot.containers if bot.runs.on("docker") else [], th,
                                   smart_list)
        combined = host_issues + issues
        disk_alerts = panel.map_disk_alerts(arr, combined) if arr else {}
        issues = [disk_alerts.get(text, (lv, text)) for lv, text in combined]
    now = runtime.datetime.now(bot.tz)
    mover = _MOVERS.setdefault(bot, tasktimes.MoverRun())
    mono = time.monotonic()
    if (took := mover.observe(arr.mover if arr else None, mono)) is not None:
        mover.pending = {"at": now.timestamp(), "seconds": took}
        log.debug("mover run finished after %.0fs", took)
    previous_times = bot._task_times.copy()
    changed = tasktimes.merge(bot._task_times, (task_data or {}).get("durations"), now.timestamp())
    if mover.pending is not None:
        bot._task_times[tasktimes.MOVER] = mover.pending
    if changed or mover.pending is not None:
        try:
            bot._save_state()
        except OSError:
            bot._task_times = previous_times
            raise
        mover.pending = None
    mover_elapsed = mover.shown
    ignore, rename = bot.cfg.tasks_ignore, bot.cfg.tasks_rename
    running = jobs.running(task_data, arr, snap.procs if bot._snap is not None else None,
                           now.timestamp(), ignore, rename)
    activity_known = (running["array"] is not None and running["procs"] is not None
                      and (bot.cfg.helper is None or running["helper"] is not None)) if api else None
    last = {n: r["seconds"] for n, r in bot._task_times.items() if r["seconds"] is not None}
    bot._system = sysimage.rows(snap, th, f"Unraid {arr.version}" if arr and arr.version is not None else "",
                                 (task_data or {}).get("os_update", ""), arr.usage if arr else None,
                                 bot._loads[0] if bot._loads else snap.load, hostname=(arr.name or "") if arr else "",
                                 ups=bot._ups if bot.runs.on("ups") else None, ups_shutdown=ups_shutdown, api=api)
    if mode := bot.maintenance if maintenance.active(bot.maintenance, now.timestamp()) else None:
        bot._system.insert(0, sysimage.Row("Maintenance", f"{mode.reason} ({maintenance.ends(mode, bot.tz)})",
                                           dot=panel.WARNING, level=panel.WARNING))
    for monitor in bot.forges:
        if monitor.settings.system_row:
            lv, text = monitor.summary()
            bot._system.append(sysimage.Row(monitor.section().title, text, dot=lv, level=lv))
    if data.speed is not None:
        bot._system.append(speedtest.row(data.speed, now.timestamp(), bot.cfg.speedtest_stale_hours))
    rest = [panel.apps_section(snap, bot.app_history, bot.window)]
    if vms is not None or api:
        rest.append(panel.vms_section(vms, snap, bot.cfg.vms_allow, bot.cfg.vms_states))
    if arr or api:
        disks = panel.array_section(arr, smart_list, snap.disk_io, th, snap.disk_io_unmeasured,
                                    io_incomplete=snap.disk_read_mbs is None or snap.disk_write_mbs is None, api=api)
        rest.append(disks._replace(issues=list(dict.fromkeys([*disks.issues, *disk_alerts.values()]))))
    if bot.docker and bot.runs.on("docker"):
        rest.append(panel.docker_section(bot.containers, bot.engine)._replace(note=bot._inventory.note()))
    if bot.runs.on("services") and (bot.svc_results or bot.exposed is not None):
        rest.extend(services.sections(bot.cfg.services, bot.svc_results, bot.exposed,
                                      tuple(bot.cfg.service_columns)))
    container_jobs = bot._container_jobs()
    rest.append(jobs.tasks_section(task_data, arr, bot.tz, ignore, rename, snap.procs,
                                  bot.cfg.tasks_shown, scheduled=container_jobs,
                                  last=last, required=bot.cfg.helper is not None, style=bot.cfg.tasks,
                                  integrity=task_data["integrity"] if task_data is not None else None,
                                  activity_known=activity_known, mover_elapsed=mover_elapsed))
    fresh = bot.docker is not None and bot._inventory.updated is not None and not bot._inventory.failed
    watched = forges.watched(bot.forges, bot.containers, fresh)
    rest.extend(monitor.section(containers=watched) for monitor in bot.forges)
    feed = {t: lv for lv, t in issues}
    checks = [*(i for sec in rest for i in sec.issues), *(i for row in bot._system for i in row.issues)]
    for lv, t in (i for i in checks if i[0] > panel.FINE):
        feed[t] = max(lv, feed.get(t, lv))
    issues = list(dict.fromkeys(panel.group_usage(sorted(((lv, t) for t, lv in feed.items()),
                                                         key=lambda r: -r[0]), th)))
    bot.tasks_watch.observe(bot, running, time.monotonic())
    if bot.cfg.events_enabled:
        rest.append(bot.events.section(bot.tz, api=api))
    bot._system += sysimage.status_rows(
        issues, jobs.active(task_data, arr, snap.procs, now.timestamp(), ignore, rename, mover_elapsed),
        jobs.soonest(task_data, now, ignore, rename, scheduled=container_jobs), streams,
        bool(bot.cfg.jellyfin_url) and bot.runs.on("jellyfin"),
        jobs.colours(task_data, arr, snap.procs, now.timestamp(), ignore, rename, last, bot.cfg.tasks,
                     mover_elapsed),
        activity_known=(snap.procs is not None and (arr is None or arr.parity.running is not None)
                        if activity_known is None else activity_known))
    bot_ms = bot.latency * 1000 if math.isfinite(bot.latency) else None
    nodes = bot.node_inventory()
    outdated = bot.latest_release is not None and any(
        n.update_needed(bot.latest_release) is True for n in nodes)
    bot._status = None if bot.nodes is None and bot.helper_node is None else sysimage.node_status(
        [(panel.FINE, bot_ms), *((lv, ms) for lv, ms, _ in bot.nodes or []),
         *([(bot.helper_node.level, bot.helper_node.ms)] if bot.helper_node else [])], outdated)
    upcoming = view.clock(bot._boundary(time.time() if at is None else at, bot.main.edit_every), bot.tz)
    sections = [sysimage.section(bot.cfg.title, bot.cfg.subtitle, upcoming, bot._system, bot._status,
                                 sysimage.trends(list(bot.history.samples), bot.window, now.timestamp()),
                                 () if api and not snap.cpu_cores else sysimage.cores(snap.cpu_cores)),
                charts.section(list(bot.history.samples), bot.window), *rest]
    rank = {k: i for i, k in enumerate(dict.fromkeys([*bot.cfg.order, *config.SECTIONS]))}
    sections.sort(key=lambda s: rank.get(forges.group(s.key), len(rank)))
    bot._sections = sections
    bot._snapshot = RenderSnapshot(
        tuple(sections), tuple(bot._system), bot._status,
        tuple(memoryview(row).toreadonly() for row in bot.history.samples),
        tuple((panel.drive(disk.name), disk.used_pct, disk.temp, *th["disk_full"])
              for disk in (arr.disks if arr else []) if disk.used_pct is not None),
        bot.window, bot.tz, 3 * bot.cfg.interval, bot.update_available, api=api, api_until=expiry,
        api_generation=data.api_generation, api_hostname=arr.name if arr is not None and api else None)
    return sections


async def status_reply(bot: Bot) -> tuple[list[discord.Embed], list[discord.File]]:
    sections = bot._sections if render_current(bot, bot._snapshot) else []
    sections = sections or await bot.collect()
    async with bot._lock:
        board = Board(0, render=bot.main.render, sections=bot.main.sections,
                      image_every=bot.main.image_every, edit_every=bot.main.edit_every)
        board.snapshot = bot._snapshot
        if bot.cfg.host_source == "api" and board.snapshot is not None:
            sections = list(board.snapshot.sections)
        if not render_current(bot, board.snapshot):
            return [discord.Embed(title=bot.cfg.title, description="Unraid API data: -")], []
        if _upload_blocked(bot):
            board.mode = "embed"
            return bot._fit(board, sections, images=False), []
        embeds = bot._fit(board, sections)
    files = await bot.image_files(board)
    async with bot._lock:
        if not render_current(bot, board.snapshot):
            return [discord.Embed(title=bot.cfg.title, description="Unraid API data: -")], []
        if files and _upload_blocked(bot):
            board.mode = "embed"
            return bot._fit(board, sections, images=False), []
        if files:
            bot._upload_at, bot._upload_wall = time.monotonic(), time.time()
            bot._save_state()
        return embeds, files


def _upload_blocked(bot: Bot) -> bool:
    return (bot._media_lock.locked() or time.monotonic() - bot._upload_at < bot._image_spacing
            or time.time() < bot._image_retry)


async def collect(bot: Bot, at: float | None = None, *, display_api: bool | None = None) -> list[panel.Section]:
    async with bot._collect_lock:
        await maintenance.tick(bot, time.time())
        started = time.monotonic()
        data = await _gather(bot)
        gathered = time.monotonic()
        async with bot._lock:
            sections = _compose(bot, data, at, display_api=display_api)
        log.debug("cycle: gather %.2fs, compose %.2fs, %d sections", gathered - started,
                  time.monotonic() - gathered, len(sections))
        return sections
