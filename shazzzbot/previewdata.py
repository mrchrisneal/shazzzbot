"""The inputs Bot.collect reads, as JSON, and one frame rendered from them by the bot's own code.

The live preview dumps a running bot; the demo dumps invented data. The browser loads either into a fresh Bot under
Pyodide and renders text, rich, and image views exactly as the bot would post them.
"""
import dataclasses
import json
import math
import os
import re
import tempfile
from array import array
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from datetime import datetime, tzinfo
from typing import Any, Self, cast
from unittest import mock
from urllib.parse import urlsplit, urlunsplit

import aiohttp
import discord
from PIL import Image

from . import (
    board_delivery,
    config,
    delivery,
    events,
    helperclient,
    jobs,
    panel,
    panelwork,
    previewcfg,
    previewlog,
    smart,
    sysimage,
    tasktimes,
    unraid,
    view,
)
from . import bot as B
from .boards import Message
from .docker import Container, Docker, Engine
from .helper import formats
from .host import Snapshot
from .services import Result, Service
from .ups import Reading

FORMAT = 8
URL = re.compile(r'''(?i)(?<![a-z0-9+.-])[a-z][a-z0-9+.-]*://[^\s<>"']+''')
NAMED_MAPS = {("snap", key) for key in ("apps_cpu", "apps_ram", "app_instances", "disk_io")} | {
    ("apps", key, metric) for key in ("samples", "instances") for metric in ("cpu", "ram")}
NAMED_MAPS |= {("tasks", key) for key in ("running", "kinds", "durations")}
MODES: tuple[tuple[str, str | None], ...] = (("text", "text"), ("rich", "embed"), ("image", "image"),
                                             ("default", None))


class _ApiReplay(B.Bot):
    async def collect(self, at: float | None = None) -> list[panel.Section]:
        return await panelwork.collect(self, at, display_api=True)


class Clock:
    def __init__(self, t: float) -> None:
        self.t, self.mono = t, 1000.0

    def time(self) -> float:
        return self.t

    def monotonic(self) -> float:
        return self.mono


def frozen(clock: Clock) -> type[datetime]:
    class Frozen(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromtimestamp(clock.t, tz)
    return Frozen


class OfflineDocker(Docker):
    """Marks Docker as configured in a preview; previews replay inventory, so every proxy call is refused."""

    def __init__(self) -> None:
        self.url = "offline"

    async def _call(self, op: str, method: str, path: str, convert: Any = None, **kw: Any) -> Any:
        raise aiohttp.ClientConnectionError(f"preview has no Docker proxy for {op}")


@contextmanager
def at(clock: Clock, cores: int) -> Iterator[None]:
    with ExitStack() as stack:
        for name in ("time", "monotonic"):
            stack.enter_context(mock.patch.object(B.time, name, getattr(clock, name)))
        moment = frozen(clock)
        stack.enter_context(mock.patch.object(B, "datetime", moment))
        stack.enter_context(mock.patch.object(jobs, "datetime", moment))
        stack.enter_context(mock.patch.object(panel, "CORES", cores))
        stack.enter_context(mock.patch.object(sysimage, "CORES", cores))
        yield


def _url(url: str) -> str:
    if not url:
        return ""
    try:
        p = urlsplit(url)
        if not p.hostname or p.port == 0:
            return previewlog.REDACTED
    except ValueError:
        return previewlog.REDACTED
    netloc = p.netloc.rsplit("@", 1)[-1]
    return urlunsplit((p.scheme, netloc, "", "", ""))


def _plain(value: Any, secrets: Sequence[str] = (), path: tuple[str, ...] = ()) -> Any:
    if isinstance(value, str):
        return previewlog.redact(URL.sub(lambda match: _url(match[0]), value), secrets)
    if isinstance(value, (set, frozenset)):
        value = sorted(value)
    if isinstance(value, dict):
        return {(_plain(key, secrets) if path in NAMED_MAPS else key): _plain(item, secrets, (*path, key))
                for key, item in value.items()}
    if isinstance(value, (list, tuple, deque)):
        return [_plain(item, secrets, path) for item in value]
    return value


def _number(value: object) -> float | None:
    number = cast(float, value)
    return float(number) if type(value) in (int, float) and 0 <= number <= 1e12 else None


def _delivery(value: object) -> dict[str, dict]:
    if not isinstance(value, dict):
        return {}
    clean = {}
    for key, record in value.items():
        if not isinstance(key, str) or not re.fullmatch(r"[a-z0-9_]+:(text|embed|image)", key) \
                or not isinstance(record, dict):
            continue
        success = _number(record.get("last_success"))
        reason = record.get("reason", "")
        clean[key] = {"last_success": success, "last_failed": record.get("last_failed") is True,
                      "reason": reason if isinstance(reason, str) and re.fullmatch(r"[A-Za-z_]{0,64}", reason) else ""}
    return clean


def _scheduled(value: object) -> dict[str, dict] | None:
    if value is None:
        return None
    clean: dict[str, dict] = {}
    if not isinstance(value, dict):
        return clean
    for key, record in value.items():
        if isinstance(key, str) and re.fullmatch(r"[a-z0-9_]+:(text|embed|image)", key) \
                and isinstance(record, dict) and (nominal := _number(record.get("nominal"))):
            clean[key] = {"next": _number(record.get("next")), "nominal": nominal,
                          "image_gap": _number(record.get("image_gap"))}
    return clean


def _schedule(bot: B.Bot, now: float) -> dict:
    records = {}
    images = delivery.message_schedule(bot, now)
    for message in bot.main.messages:
        edits = delivery.edit_boundary(bot, message, now)
        dates = images.get(delivery.identity(message), [])
        image_at = dates[0] if dates else None
        gap = dates[1] - dates[0] if len(dates) > 1 else None
        for key in message.embed_keys:
            kind = message.modes.get(key, "embed")
            image = kind == "image"
            records[f"{key}:{kind}"] = {"next": image_at if image else edits,
                                       "nominal": message.image_every if image else message.edit_every,
                                       "image_gap": gap if image else None}
    return _scheduled(records) or {}


async def dump(bot: B.Bot) -> dict:
    """What the bot would render now; nothing secret: no token, ids, URL credentials, or container commands."""
    now = B.time.time()
    tasks = await bot._read_tasks()
    shutdown = await bot._read_ups_shutdown()
    vms = await bot._read_vms()
    if bot.cfg.host_source == "api":
        arr = await bot._read_array()
        await panelwork._read_archive(bot)
    else:
        arr = await bot._read_array()
        if arr is None and bot.array is not None:
            arr = dataclasses.replace(bot.array, disks=[dataclasses.replace(d) for d in bot.array.disks])
            smart.apply(arr.disks, None)
        if arr is not None and tasks is not None and "smart_flags" in tasks:
            smart.apply(arr.disks, tasks["smart_flags"])
    source = "api" if isinstance(bot, _ApiReplay) else bot.cfg.host_source
    apps = bot.app_history
    secrets = sorted(previewlog.secrets_of(bot.cfg), key=lambda text: (-len(text), text))
    captured = _plain({
        "vms": {"inventory": vms, "allow": list(bot.cfg.vms_allow), "states": list(bot.cfg.vms_states)},
        "events": {"enabled": bot.cfg.events_enabled, "shown": bot.cfg.events_shown, "items": bot.events.dump(),
                   "archive_available": bot.events.archive_available() if source == "api" and bot.cfg.events_enabled
                   else None},
        "now": now, "cores": panel.CORES, "interval": bot.cfg.interval, "window": bot.window,
        "snap": dataclasses.asdict(panelwork.latest_snapshot(bot)),
        "loads": bot._loads,
        "history": [[r[0], *(v if math.isfinite(v) else None for v in r[1:])]
                    for r in bot.history.samples if r[0] >= now - bot.window],
        "apps": formats.dump({"samples": apps.samples,
                 "instances": {m: {n: [[*k, t] for k, t in ids.items()] for n, ids in names.items()}
                               for m, names in apps.instances.items()}}, 2),
        "array": dataclasses.asdict(arr) if arr else None,
        "mover": {"elapsed": run.shown if (run := panelwork._MOVERS.get(bot)) and arr and arr.mover else None,
                  "times": {k: v for k, v in bot._task_times.items() if k.startswith(tasktimes.NATIVE)}},
        "helper": bot.cfg.helper is not None,
        "tasks": ({key: value for key, value in tasks.items() if key not in {"finished", "smart_flags"}}
                  if tasks is not None else None),
        "ups_shutdown": shutdown,
        "helper_node": dataclasses.asdict(bot.helper_node) if bot.helper_node else None,
        "nodes": bot.nodes,
        "ups": dataclasses.asdict(bot._ups) if bot._ups else None,
        "speedtest": {"stale_hours": bot.cfg.speedtest_stale_hours, **bot.speedtest.dump()}
        if bot.cfg.speedtest_url else None,
        "docker": bot.docker is not None, "engine": list(bot.engine) if bot.engine else None,
        "containers": [{"name": c.name, "state": c.state, "status": c.status, "project": c.project,
                        "networks": c.networks} for c in bot.containers],
        "container_jobs": bot._container_jobs(),
        "services": [{"name": s.name, "container": s.container} for s in bot.cfg.services],
        "results": bot.svc_results, "exposed": bot.exposed,
        "render": dict(bot.cfg.outputs[0].render), "render_base": dict(bot.cfg.render),
        "sections": bot.main.sections, "timing": timing(bot),
        "budget": _budget(bot), "delivery": _delivery(getattr(bot, "_preview_delivery", {})),
        "schedule": _schedule(bot, now),
    }, secrets)
    return formats.dump({**captured, "host_source": source}, FORMAT)


def _budget(bot: B.Bot) -> dict | None:
    """Anonymous learned limits and events for preview playback."""
    raw = bot.rate_budget.dump()
    if raw is None:
        return None
    ids = {bot.main.channel_id: 2}
    hashes: dict[str, str] = {}
    names = {key: f"bucket-{i}" for i, key in enumerate(dict.fromkeys(
        [*raw["buckets"], *raw["routes"].values()]), 1)}

    def anon(key: str) -> str:
        return re.sub(r"/(channels|guilds|webhooks)/(\d+)",
                      lambda m: f"/{m[1]}/{ids.setdefault(int(m[2]), len(ids) + 2)}", key)

    events = [{**event, "bucket": hashes.setdefault(event["bucket"], f"{len(hashes) + 1:032x}")
               if event["bucket"] is not None else None} for event in raw["events"]]
    return {**raw, "routes": {anon(k): names[v] for k, v in raw["routes"].items()},
            "buckets": {names[k]: v for k, v in raw["buckets"].items()},
            "evidence": {anon(k): v for k, v in raw["evidence"].items()}, "events": events}


def _snapshot(raw: dict) -> Snapshot:
    convert: dict[str, Callable[[Any], Any]] = {
        "load": tuple,
        "app_instances": lambda v: {k: frozenset(tuple(x) for x in items) for k, items in v.items()},
        "grouped_apps": frozenset,
        "procs": frozenset,
        "top_cpu": lambda v: [tuple(x) for x in v],
        "top_ram": lambda v: [tuple(x) for x in v],
        "disk_io": lambda v: {k: tuple(x) for k, x in v.items()},
    }
    return Snapshot(**{k: convert[k](v) if k in convert and v is not None else v for k, v in raw.items()})


def _array(raw: dict | None) -> unraid.Array | None:
    if raw is None:
        return None
    return unraid.Array(**{**raw, "parity": unraid.Parity(**raw["parity"]),
                           "disks": [unraid.Disk(**d) for d in raw["disks"]]})


def _mover(raw: object, array: object) -> tuple[float | None, dict[str, tasktimes.Record]]:
    if not isinstance(raw, dict) or set(raw) != {"elapsed", "times"} or not isinstance(raw["times"], dict):
        raise ValueError("invalid captured mover state")
    elapsed, times = raw["elapsed"], raw["times"]
    running = isinstance(array, dict) and array.get("mover") is True
    kept = tasktimes.restore(times)
    if elapsed is not None and not (running and tasktimes._number(elapsed)) or kept.keys() != times.keys() \
            or any(not name.startswith(tasktimes.NATIVE) or set(times[name]) != {"at", "seconds"} for name in kept):
        raise ValueError("invalid captured mover state")
    return None if elapsed is None else float(elapsed), kept


def load(data: dict, cfg: config.Config, tmp: str) -> B.Bot:
    """A Bot holding the dumped inputs and the edited display settings, ready for collect()."""
    data = formats.load(data, "preview snapshot", FORMAT)
    source = data.get("host_source")
    if source not in ("api", "files"):
        raise ValueError("invalid captured host source")
    captured = data["events"]
    if not isinstance(captured, dict) or set(captured) != {"enabled", "shown", "items", "archive_available"} \
            or type(captured["enabled"]) is not bool or type(captured["shown"]) is not int \
            or not 1 <= captured["shown"] <= events.MAX_SHOWN:
        raise ValueError("invalid captured event settings")
    available = captured["archive_available"]
    if not (type(available) is bool if source == "api" and captured["enabled"] else available is None):
        raise ValueError("invalid captured archive status")
    cfg.events_enabled, cfg.events_shown = captured["enabled"], captured["shown"]
    vm_settings = data["vms"]
    try:
        if not isinstance(vm_settings, dict) or set(vm_settings) != {"inventory", "allow", "states"}:
            raise ValueError("invalid VM settings")
        config.schema.validate("vms", {"allow": vm_settings["allow"], "states": vm_settings["states"]})
        for name in vm_settings["allow"]:
            helperclient.target_name(name)
        vms = None if vm_settings["inventory"] is None else helperclient.vms_data(vm_settings["inventory"])
    except (ValueError, SystemExit, helperclient.Error):
        raise ValueError("invalid captured VM settings") from None
    cfg.vms_allow, cfg.vms_states = list(vm_settings["allow"]), list(vm_settings["states"])
    if data["tasks"] is not None:
        try:
            helperclient.integrity_data(data["tasks"]["integrity"])
        except (KeyError, TypeError, helperclient.Error):
            raise ValueError("invalid captured integrity progress") from None
    mover_elapsed, mover_times = _mover(data.get("mover"), data.get("array"))
    # The caller creates this private TemporaryDirectory; snapshot data cannot choose it. reviewed 2026-11
    # bearer:disable python_lang_path_traversal
    cfg.state_file, cfg.emhttp, cfg.host_root = (os.path.join(tmp, "state.json"), os.path.join(tmp, "emhttp"),
                                                 os.path.join(tmp, "host"))
    cfg.interval = data["interval"]
    cfg.host_source = "files"
    cfg.services = [Service(**s) for s in data["services"]]
    # This simulated socket is inside the same caller-owned temporary directory. reviewed 2026-11
    # bearer:disable python_lang_path_traversal
    cfg.helper = helperclient.Settings(os.path.join(tmp, "helper.sock"), "SHAZZZBOT_PREVIEW") \
        if data["helper"] else None
    cfg.ups = "ups@preview" if data["ups"] is not None else ""
    speed = data["speedtest"]
    cfg.speedtest_url = "http://speedtest.preview" if speed else ""
    cfg.speedtest_stale_hours = speed["stale_hours"] if speed else cfg.speedtest_stale_hours
    cfg.outputs[0].render = dict(data.get("render", {}))
    bot = _ApiReplay(cfg) if source == "api" else B.Bot(cfg)
    bot._task_times.update(mover_times)
    if mover_elapsed is not None:
        run = panelwork._MOVERS.setdefault(bot, tasktimes.MoverRun())
        run.state, run.since, run.shown = True, B.time.monotonic() - mover_elapsed, mover_elapsed
        # replay shows the captured value; recomputing it from since can round across a minute
        cast(Any, run).elapsed = lambda _mono: mover_elapsed
    bot.events.restore(captured["items"])
    if available is True:
        bot.events.set_archive([])
    bot.cfg.events_notifications = ""
    bot.main.sections = data.get("sections")
    when = data.get("timing", {})
    bot.main.edit_every = when.get("edit_every", bot.main.edit_every)
    bot.main.image_every = when.get("image_every", bot.main.image_every)
    bot.rate_budget.restore(data.get("budget"))
    cast(Any, bot)._preview_delivery = _delivery(data.get("delivery"))
    live = {**data.get("render_base", {}), **cfg.outputs[0].render}
    same = all(live.get(s, "image") == bot.main.render.get(s, "image") for s in config.SECTIONS)
    cast(Any, bot)._preview_schedule = _scheduled(data.get("schedule")) if same else None
    previewcfg.apply(bot, cfg)
    bot.window = data["window"]
    if speed:
        bot.speedtest.restore(speed, cfg)
    bot._snap = _snapshot(data["snap"])
    bot._loads.extend(tuple(x) for x in data["loads"])
    bot.history.samples.extend(array("d", (r[0], *(math.nan if v is None else v for v in r[1:])))
                               for r in data["history"])
    bot.app_history._restore(data["apps"], bot.window, data["now"])
    node = B.Node(**data["helper_node"]) if data["helper_node"] else None

    async def tasks() -> dict | None:
        bot.helper_node = node
        return data["tasks"]

    async def shutdown() -> dict:
        return data["ups_shutdown"]

    async def machines() -> dict[str, list[str]] | None:
        bot.vms = vms
        return vms

    bot.vms = vms
    # Each fake reader keeps the real method's signature; mypy rejects any assignment to a method. reviewed 2026-11
    bot._read_vms = machines  # type: ignore[method-assign]
    bot._read_tasks = tasks  # type: ignore[method-assign]
    bot._read_ups_shutdown = shutdown  # type: ignore[method-assign]
    bot.nodes = None if data["nodes"] is None else [tuple(n) for n in data["nodes"]]
    bot._ups = Reading(**{**data["ups"], "status": tuple(data["ups"]["status"])}) \
        if data["ups"] and bot.runs.on("ups") else None
    bot.docker = OfflineDocker() if data["docker"] and bot.runs.on("docker") else None
    bot.engine = Engine(*data["engine"]) if data["engine"] else None
    bot.containers = [Container(id="", **{**c, "networks": tuple(c["networks"])})
                      for c in data["containers"]] if bot.runs.on("docker") else []
    scheduled = data["container_jobs"] if bot.runs.on("docker") else []
    # The fake keeps _container_jobs's signature; mypy rejects any assignment to a method. reviewed 2026-11
    bot._container_jobs = lambda: scheduled  # type: ignore[method-assign]
    bot.svc_results = [Result(*r) for r in data["results"]]
    bot.exposed = None if data["exposed"] is None else [tuple(x) for x in data["exposed"]]
    return bot


def timing(bot: B.Bot) -> dict:
    """The main output's update cadence; image uploads share one spacing across every output that has images."""
    return {"edit_every": bot.main.edit_every, "image_every": bot.main.image_every,
            "image_spacing": bot._image_spacing, "image_outputs": sum(map(bot._wants_images, bot.boards))}


def steady(bot: B.Bot, sections: list[panel.Section]) -> None:
    """Every message as already posted, so footers and schedules show the bot's running cadence, not a first post."""
    for _, mode in MODES:
        bot.main.mode = mode
        board_delivery.layout(bot, bot.main, sections, B.EMBED_LIMIT)
        for m in [bot.main, *bot.main.messages]:
            if m.message_id is None:
                m.message_id = m.position + 1
                m.image_slot = bot._slot(m.image_every)


def due_at(bot: B.Bot, message: Message, name: str | None, now: float) -> float:
    """The time this embed's footer shows: delivery.stamp's own choice of schedule."""
    if delivery.keys(bot, message):
        plan = delivery.message_schedule(bot, now, message)
        return plan.get(delivery.identity(message), [delivery.edit_boundary(bot, message, now)])[0]
    return delivery.edit_boundary(bot, message, now)


def plan(bot: B.Bot, now: float) -> list[dict]:
    """Per message of the current layout: each embed's key, kind, and title, the next edit, and the next two
    uploads its footer names."""
    return [{"embeds": [{"key": k, "kind": m.modes.get(k, "embed"),
                         "title": (e.title if isinstance(e, discord.Embed) and e.title else k)}
                        for e, k in zip(m.planned, m.embed_keys)],
             "edit_every": m.edit_every, "image_every": m.image_every,
             "edit_at": None if delivery.keys(bot, m) else delivery.edit_boundary(bot, m, now),
             "images": [t for t in delivery.message_schedule(bot, now, m).get(delivery.identity(m), [])
                        if math.isfinite(t)]}
            for m in bot.main.messages]


def _held(bot: B.Bot, message: Message, embed: discord.Embed, at: float) -> dict:
    """What a text edit shows for this image before its first upload: delivery.outgoing's own placeholder."""
    pending = view.footer(at, bot.tz, bot.update_available)
    return dict(delivery.outgoing(message, [embed], False, pending)[0].to_dict())


def _timing(bot: B.Bot, message: Message, key: str, name: str | None, now: float,
            mode: str | None, observed: dict[str, dict], at: float) -> dict:
    kind = message.modes.get(key, "embed")
    images = bool(delivery.keys(bot, message))
    nominal = message.image_every if images else message.edit_every
    gap: float | None = None
    if images:
        dates = delivery.message_schedule(bot, now, message).get(delivery.identity(message), [])
        if len(dates) > 1 and all(math.isfinite(t) for t in dates[:2]) and dates[1] > dates[0]:
            gap = dates[1] - dates[0]
    schedule = getattr(bot, "_preview_schedule", None)
    if mode is None and schedule is not None:
        actual = schedule.get(f"{key}:{kind}", {})
        at, nominal, gap = actual.get("next"), actual.get("nominal", nominal), actual.get("image_gap")
    old = observed.get(f"{key}:{kind}", {}) if mode is None else {}
    if old.get("last_success") is not None and at is not None and math.isfinite(at):
        gap = max(0.0, at - old["last_success"])
    return {"last_success": old.get("last_success"), "last_failed": old.get("last_failed", False),
            "reason": old.get("reason", ""), "nominal": nominal, "planned_gap": gap, "sent": mode is None,
            "kind": kind, "next": at if at is not None and math.isfinite(at) else None}


async def frame(bot: B.Bot, sections: list[panel.Section], images: bool = True,
                plans: dict[str, list] | None = None) -> dict:
    """Each mode as the Discord messages the bot would post: lists of {embed, name, png, at}. "default" uses the
    output's own render map. Without images, image items carry only their name, as an edit keeps the last upload;
    held is the embed an edit shows when nothing was uploaded yet.
    at is the time the embed's footer names: the next edit, or for an image the next upload."""
    out: dict[str, list] = {}
    files: dict[str, bytes] = {}
    observed = _delivery(getattr(bot, "_preview_delivery", {}))
    for key, mode in MODES:
        bot.main.mode = mode
        board_delivery.layout(bot, bot.main, sections, B.EMBED_LIMIT)
        now = cast(float, bot.main.render_at)  # layout sets it
        if plans is not None:
            plans[key] = plan(bot, now)
        messages = [[(m, e, section, delivery.image_name(e), due_at(bot, m, delivery.image_name(e), now))
                     for e, section in zip(m.planned, m.embed_keys)]
                    for m in bot.main.messages]
        for m, msg in zip(bot.main.messages, messages):
            if images and any(name not in files for _, _, _, name, _ in msg if name):
                files.update({str(f.filename): f.fp.read() for f in await bot.image_files(m)})
        out[key] = [[{"embed": delivery.stamp(bot, m, e.copy(), now).to_dict(), "key": section,
                      "timing": _timing(bot, m, section, name, now, mode, observed, at),
                      **({"at": at} if math.isfinite(at) else {}),
                      **({"name": name, "held": _held(bot, m, e, at),
                          **({"png": files[name]} if name in files else {})} if name else {})}
                     for m, e, section, name, at in msg] for msg in messages]
    return out


def _fast_png(save: Callable) -> Callable:
    def fast(im: Image.Image, fp: object, format: str | None = None, **params: object) -> None:
        params.pop("optimize", None)
        save(im, fp, format, compress_level=0, **params)
    return fast


async def render(snapshot: str, toml: str, images: bool = True) -> dict:
    """Browser entry: diagnostics for the edited TOML, and the frame when it has no errors. The PNGs are
    pixel-identical to the bot's, only less compressed, since zlib is slow under WebAssembly."""
    diagnostics, cfg = previewcfg.check(toml, previewcfg.BASE)
    if cfg is None or not snapshot:
        return {"diagnostics": diagnostics, "frame": None}
    data = formats.load(json.loads(snapshot), "preview snapshot", FORMAT)
    with tempfile.TemporaryDirectory() as tmp, at(Clock(data["now"]), data["cores"]):
        bot = load(data, cfg, tmp)
        try:
            with mock.patch.object(unraid, "read", lambda _path: _array(data["array"])), \
                    mock.patch.object(Image.Image, "save", _fast_png(Image.Image.save)):
                offset = datetime.fromtimestamp(data["now"], bot.tz).utcoffset()
                sections = await bot.collect()
                steady(bot, sections)
                plans: dict[str, list] = {}
                shown = await frame(bot, sections, images, plans)
                when = {**data.get("timing", {}), "utc_offset": offset.total_seconds() if offset else 0,
                        "learned": data.get("budget") is not None, "messages": plans}
                return {"diagnostics": diagnostics, "frame": shown, "timing": when}
        finally:
            bot.history.close()
            bot.app_history.close()
