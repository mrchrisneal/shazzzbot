"""Unraid array, disk and parity state from the read-only emhttp ini files."""
import errno
import logging
import os
import re
import time
from dataclasses import dataclass, field

from . import smart

_SECTION = re.compile(r'^\["?(.+?)"?\]$')
log = logging.getLogger(__name__)
_read_error: tuple[str, str] | None = None
ETA_MAX = 100 * 86400  # longest shown ETA is 99d23h


def parse_ini(text: str) -> dict[str, dict[str, str]]:
    """emhttp writes quoted section names and values, which configparser mangles."""
    out: dict[str, dict[str, str]] = {"": {}}
    cur = out[""]
    for line in text.splitlines():
        line = line.strip()
        m = _SECTION.match(line)
        if m:
            cur = out.setdefault(m.group(1), {})
        elif "=" in line:
            k, _, v = line.partition("=")
            cur[k] = v.strip('"')
    return out


def temp_key(device: str, rotational: bool) -> str:
    return "nvme_temp" if device.startswith("nvme") else "hdd_temp" if rotational else "ssd_temp"


@dataclass
class Disk:
    name: str
    kind: str
    device: str | None
    status: str | None
    temp: int | None
    size_kb: int | None
    free_kb: int | None
    errors: int | None
    rotational: bool | None = True
    color: str | None = ""
    pool: str | None = ""
    smart: dict[str, int] | None = None
    flags: list[str] | None = None
    acked: bool = False

    @property
    def temp_key(self) -> str | None:
        if self.device is None:
            return None
        if self.rotational is None:
            return "nvme_temp" if self.device.startswith("nvme") else None
        return temp_key(self.device, self.rotational)

    @property
    def used_pct(self) -> float | None:
        if self.size_kb is None or self.free_kb is None or not 0 <= self.free_kb <= self.size_kb or self.size_kb <= 0:
            return None
        return 100 * (1 - self.free_kb / self.size_kb)


@dataclass
class Parity:
    action: str | None
    running: bool | None
    paused: bool | None
    pct: float | None
    speed_mbs: float | None
    started: int | None
    last_end: int | None
    last_exit: int | None
    last_errors: int | None
    correcting: bool | None = False
    eta_s: int | None = None
    resync_pos: int | None = None
    resync: int | None = None

    @property
    def label(self) -> str:
        return operation(self.action or "")


def operation(action: str) -> str:
    """Unraid webgui's names for mdResyncAction values."""
    verb, *rest = action.split() or [""]
    if verb == "recon":
        return "Data rebuild" if any(t.startswith("D") for t in rest) else "Parity sync"
    if verb == "check":
        return "Parity check" if rest else "Read check"
    return "Disk clear" if verb == "clear" else "Array operation"


@dataclass
class Array:
    name: str | None
    version: str | None
    state: str
    mover: bool | None
    parity: Parity
    disks: list[Disk] = field(default_factory=list)

    @property
    def usage(self) -> tuple[float, float] | None:
        """(used KB, total KB) across data disks; parity, pools and flash are left out."""
        data = [d for d in self.disks if d.kind == "Data"]
        if not data or any(d.used_pct is None for d in data):
            return None
        total = sum(d.size_kb or 0 for d in data)
        return total - sum(d.free_kb or 0 for d in data), total

    @property
    def capacities(self) -> list[tuple[str, tuple[float, float] | None]]:
        pools = dict.fromkeys(d.pool for d in self.disks if d.kind == "Cache" and d.pool)
        rows: list[tuple[str, tuple[float, float] | None]] = [("Array", self.usage)]
        leaders = {d.name: d for d in self.disks if d.kind == "Cache"}
        for name in pools:
            leader = leaders.get(name)
            usage = None
            if (leader and leader.size_kb is not None and leader.free_kb is not None
                    and leader.used_pct is not None):
                usage = (leader.size_kb - leader.free_kb, leader.size_kb)
            rows.append((name, usage))
        if any(d.kind == "Cache" and d.pool is None for d in self.disks):
            rows.append(("Pools", None))
        return rows


def pool_mount(values: dict[str, str]) -> str | None:
    mount = values.get("fsMountpoint", "")
    if mount.startswith("/mnt/") and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.~-]{0,127}", mount[5:]):
        return mount[5:]
    return None


def pool_name(name: str, values: dict[str, str], mounted: set[str]) -> str:
    mount = pool_mount(values)
    if mount is not None:
        return mount.partition("~")[0]
    root = name.partition("~")[0]
    suffix = len(root.rstrip("0123456789"))
    for end in range(min(len(root) - 1, 128), suffix - 1, -1):
        if root[:end] in mounted:
            return root[:end]
    return root


def _int(v: str | None) -> int | None:
    try:
        return int(v) if v is not None else None
    except ValueError:
        return None


# Path comes from the operator's config, not from a Discord user or the network. reviewed 2026-11
# bearer:disable python_lang_path_traversal
def read(emhttp: str) -> Array | None:
    global _read_error
    name = "var.ini"
    started = time.monotonic()
    try:
        with open(os.path.join(emhttp, name)) as f:
            var = parse_ini(f.read())[""]
        name = "disks.ini"
        with open(os.path.join(emhttp, name)) as f:
            disks = parse_ini(f.read())
    except OSError as error:
        state = name, errno.errorcode.get(error.errno or 0, "UNKNOWN")
        log.debug("emhttp %s unreadable (%s)", *state)
        if state != _read_error:
            log.warning("emhttp %s unreadable (%s); Disks and array info hidden", *state)
        _read_error = state
        return None
    result = build(var, disks)
    cached = smart.read(emhttp, (d.name for d in result.disks if d.kind in {"Data", "Cache", "Parity"}))
    for disk in result.disks:
        disk.smart = cached.get(disk.name)
    smart.apply(result.disks, smart.monitor(emhttp))
    log.debug("emhttp read in %.0fms: %d disks, array %r", (time.monotonic() - started) * 1000,
              len(result.disks), result.state[:40])
    if _read_error is not None:
        log.info("emhttp readable again; %d disks", len(result.disks))
    _read_error = None
    return result


def build(var: dict[str, str], disks: dict[str, dict[str, str]]) -> Array:
    resync_pos, resync = _int(var.get("mdResyncPos")), _int(var.get("mdResync"))
    pos, size = resync_pos or 0, _int(var.get("mdResyncSize")) or 0
    dt, db = _int(var.get("mdResyncDt")) or 0, _int(var.get("mdResyncDb")) or 0
    paused = pos > 0 and (resync or 0) == 0
    eta = (size - pos) * dt // db if pos > 0 and not paused and dt > 0 and db > 0 and size > pos else None
    parity = Parity(
        action=var.get("mdResyncAction", ""),
        running=pos > 0,
        paused=paused,
        pct=100.0 * pos / size if size else 0.0,
        speed_mbs=db / dt / 1024 if dt else 0.0,
        started=_int(var.get("sbSynced")) or 0,
        last_end=_int(var.get("sbSynced2")) or 0,
        last_exit=_int(var.get("sbSyncExit")) or 0,
        last_errors=_int(var.get("sbSyncErrs")) or 0,
        correcting=var.get("mdResyncCorr") == "1",
        eta_s=eta if eta is not None and eta < ETA_MAX else None,
        resync_pos=resync_pos,
        resync=resync,
    )
    out = Array(
        name=var.get("NAME", "unraid"),
        version=var.get("version", "?"),
        state=var.get("mdState", "?"),
        mover={"yes": True, "no": False}.get(var.get("shareMoverActive", "")),
        parity=parity,
    )
    mounted = {name for name, values in disks.items()
               if values.get("type") == "Cache" and pool_mount(values) == name}
    for name, d in disks.items():
        status = d.get("status", "")
        color = d.get("color")
        if not name or color == "grey-off" or (not color and status.startswith("DISK_NP")):
            continue
        out.disks.append(Disk(
            name=name,
            kind=d.get("type", ""),
            device=d.get("device", ""),
            status=status,
            temp=_int(d.get("temp")),
            size_kb=max(0, _int(d.get("fsSize")) or 0),
            free_kb=_int(d.get("fsFree")),
            errors=_int(d.get("numErrors")) or 0,
            rotational=d.get("rotational") != "0",
            color=color or "",
            pool=pool_name(name, d, mounted) if d.get("type") == "Cache" else "",
        ))
    return out
