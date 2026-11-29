"""Host metrics from a read-only bind of the host's /proc and /sys. Rates come from deltas between polls."""
from __future__ import annotations

import logging
import os
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from heapq import nlargest

from .helper.platforms import telemetry

PROC_NAMES = telemetry.PROC_NAMES
_PAGE = telemetry._PAGE
_TICK = os.sysconf("SC_CLK_TCK")
TOP_N = 10
Instance = tuple[str, str]


log = logging.getLogger(__name__)


@dataclass
class Snapshot:
    uptime_s: int | None = 0
    cpu_pct: float | None = 0.0
    cpu_cores: list[float] | None = field(default_factory=list)
    iowait_pct: float | None = 0.0
    ram_used_mb: float | None = 0.0
    ram_total_mb: float | None = 0.0
    load: tuple[float, float, float] | None = (0.0, 0.0, 0.0)
    disk_read_mbs: float | None = 0.0
    disk_write_mbs: float | None = 0.0
    disk_util_pct: float | None = 0.0
    net_rx_mbps: float | None = 0.0
    net_tx_mbps: float | None = 0.0
    net_speed_mbps: float | None = None
    net_rx_bytes: int | None = 0
    net_tx_bytes: int | None = 0
    temp_c: float | None = None
    apps_cpu: dict[str, float] | None = None
    apps_ram: dict[str, float] | None = None
    app_instances: dict[str, frozenset[Instance]] | None = field(default_factory=dict)
    grouped_apps: frozenset[str] | None = frozenset()
    top_cpu: list[tuple[str, float]] | None = field(default_factory=list)
    top_ram: list[tuple[str, float]] | None = field(default_factory=list)
    # device (sdb, nvme0n1) -> (read MB/s, write MB/s, busy %)
    disk_io: dict[str, tuple[float, float, float]] | None = field(default_factory=dict)
    disk_io_unmeasured: list[str] | None = field(default_factory=list)
    procs: frozenset[str] | None = frozenset()  # command names of host processes outside containers and VMs

    @classmethod
    def unavailable(cls) -> Snapshot:
        return cls(uptime_s=None, cpu_pct=None, cpu_cores=None, iowait_pct=None,
                   ram_used_mb=None, ram_total_mb=None, load=None,
                   disk_read_mbs=None, disk_write_mbs=None, disk_util_pct=None,
                   net_rx_mbps=None, net_tx_mbps=None, net_rx_bytes=None, net_tx_bytes=None,
                   app_instances=None, grouped_apps=None, top_cpu=None, top_ram=None,
                   disk_io=None, disk_io_unmeasured=None, procs=None)

    @property
    def ram_pct(self) -> float | None:
        if self.ram_used_mb is None or self.ram_total_mb is None:
            return None
        return 100 * self.ram_used_mb / self.ram_total_mb if self.ram_total_mb else 0.0


class Host:
    def __init__(self, root: str = "/host"):
        self._reader = telemetry.Reader(os.path.join(root, "proc"), os.path.join(root, "sys"))
        self._prev: dict | None = None

    def _owner(self, pid: str, comm: str) -> str:
        return self._reader.owner(pid, comm)

    def _raw(self) -> dict:
        stamp = time.monotonic()
        sample = self._reader.sample()
        procs = {(pid, start): (owner, ticks, rss) for pid, start, owner, ticks, rss in sample["procs"]}
        return {**sample, "t": stamp, "procs": procs}

    def poll(self, names: dict[str, str] | None = None) -> Snapshot:
        """names maps container id -> name; unknown ids show as a short id."""
        names = names or {}
        started = time.monotonic()
        now, prev = self._raw(), self._prev
        self._prev = now
        total, avail = (kb / 1024 for kb in now["mem_kb"])
        disk_io: dict[str, tuple[float, float, float]] = {}
        unmeasured: list[str] = []
        s = Snapshot(
            uptime_s=int(now["uptime"]),
            ram_used_mb=total - avail,
            ram_total_mb=total,
            load=now["load"],
            temp_c=now["temp_c"],
            procs=frozenset(o for o, _, _ in now["procs"].values() if not o.startswith(("ct:", "vm:", "lxc:"))),
            net_rx_bytes=now["net"][0],
            net_tx_bytes=now["net"][1],
            disk_io=disk_io,
            disk_io_unmeasured=unmeasured,
        )
        if prev is None:
            log.debug("host poll: first sample in %.0fms, interface %r, %d processes",
                      (time.monotonic() - started) * 1000, now["iface"][:40], len(now["procs"]))
            return s
        dt = now["t"] - prev["t"] or 1e-9
        s.cpu_pct, s.iowait_pct = _busy(now["cpu"][0], prev["cpu"][0])
        s.cpu_cores = [_busy(n, p)[0] for n, p in zip(now["cpu"][1:], prev["cpu"][1:])]
        for dev, (r, w, ticks) in now["disks"].items():
            if dev in prev["disks"]:
                pr, pw, pt = prev["disks"][dev]
                if r < pr or w < pw or ticks < pt:
                    unmeasured.append(dev)
                    continue
                disk_io[dev] = ((r - pr) * 512 / dt / 2**20, (w - pw) * 512 / dt / 2**20,
                                min(100.0, 100.0 * (ticks - pt) / (dt * 1000)))
        io = disk_io.values()
        if not unmeasured:
            s.disk_read_mbs, s.disk_write_mbs = sum(v[0] for v in io), sum(v[1] for v in io)
            s.disk_util_pct = max((v[2] for v in io), default=0.0)
        s.net_rx_mbps = max(0, now["net"][0] - prev["net"][0]) * 8 / dt / 1e6
        s.net_tx_mbps = max(0, now["net"][1] - prev["net"][1]) * 8 / dt / 1e6
        if now["net_speed"] is not None:
            s.net_speed_mbps = float(now["net_speed"])
        cpu: Counter[str] = Counter()
        ram: Counter[str] = Counter()
        instances: dict[str, set[Instance]] = {}
        grouped = set()
        for key, (owner, ticks, rss) in now["procs"].items():
            label = _label(owner, names)
            ram[label] += rss
            cpu[label] += ticks - prev["procs"][key][1] if key in prev["procs"] else 0
            if owner.startswith(("ct:", "vm:", "lxc:", "*")):
                grouped.add(label)
            else:
                instances.setdefault(label, set()).add(key)
        cores = len(now["cpu"]) - 1 or os.cpu_count() or 1
        scale = 100 / (dt * _TICK * cores)
        s.apps_cpu = {name: value * scale for name, value in cpu.items()}
        s.apps_ram = {name: value / 2**20 for name, value in ram.items()}
        s.top_cpu = nlargest(TOP_N, s.apps_cpu.items(), key=lambda item: item[1])
        s.top_ram = nlargest(TOP_N, s.apps_ram.items(), key=lambda item: item[1])
        s.grouped_apps = frozenset(grouped)
        s.app_instances = {name: frozenset(keys) for name, keys in instances.items() if name not in grouped}
        log.debug("host poll in %.0fms, interface %r, %d processes, %d disks", (time.monotonic() - started) * 1000,
                  now["iface"][:40], len(now["procs"]), len(disk_io))
        return s


def _busy(now: Sequence[int], prev: Sequence[int]) -> tuple[float, float]:
    """(busy %, iowait %) between two /proc/stat cpu lines."""
    dc = [a - b for a, b in zip(now, prev)]
    total = sum(dc) or 1
    return 100.0 * (total - dc[3] - dc[4]) / total, 100.0 * dc[4] / total


def _label(owner: str, names: dict[str, str]) -> str:
    kind, _, rest = owner.partition(":")
    if kind == "ct":
        return names.get(rest, rest[:12])
    return f"VM: {rest}" if kind == "vm" else f"LXC: {rest}" if kind == "lxc" else owner
