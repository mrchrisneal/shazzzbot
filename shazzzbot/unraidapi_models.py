"""Validate Unraid API host data before it enters the cache or display models."""
from __future__ import annotations

import re
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from heapq import nlargest
from typing import Any

from . import events, host, panel, unraid
from .helper.platforms.telemetry import _WHOLE_DISK, MAX_CPU_LINES, MAX_OWNERS
from .helper.security import target_name

MAX_U64 = 2**64 - 1
MAX_CORES = 256
MAX_INTERFACES = 256
MAX_DISKS = 64
MAX_EVENTS = 64
MAX_VMS = 200
NETWORK_MAX_AGE = 30.0
NETWORK_FUTURE = 5.0
TELEMETRY_MAX_AGE = 25.0
TELEMETRY_FIELDS = {"cpu", "disks", "net", "iface", "net_speed", "owners", "procs_total",
                    "mem_kb", "load", "uptime", "temp_c"}
ISO_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                      r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")
ARRAY_STATES = frozenset({
    "STARTED", "STOPPED", "NEW_ARRAY", "RECON_DISK", "DISABLE_DISK", "SWAP_DSBL",
    "INVALID_EXPANSION", "PARITY_NOT_BIGGEST", "TOO_MANY_MISSING_DISKS", "NEW_DISK_TOO_SMALL", "NO_DATA_DISKS",
})
DISK_GROUPS = {"parities": {"PARITY"}, "disks": {"DATA"}, "caches": {"CACHE"}, "bootDevices": {"BOOT", "FLASH"}}
DISK_STATUSES = frozenset({
    "DISK_NP", "DISK_OK", "DISK_NP_MISSING", "DISK_INVALID", "DISK_WRONG",
    "DISK_DSBL", "DISK_NP_DSBL", "DISK_DSBL_NEW", "DISK_NEW",
})
DISK_COLORS = frozenset({
    "GREEN_ON", "GREEN_BLINK", "BLUE_ON", "BLUE_BLINK", "YELLOW_ON", "YELLOW_BLINK", "RED_ON", "RED_OFF", "GREY_OFF",
})
PARITY_STATES = {
    "NEVER_RUN": (False, False),
    "RUNNING": (True, False),
    "PAUSED": (True, True),
    "COMPLETED": (False, False),
    "CANCELLED": (False, False),
    "FAILED": (False, False),
}
LEVELS = {"INFO": panel.FINE, "WARNING": panel.WARNING, "ALERT": panel.CRITICAL}
VM_STATES = {
    "RUNNING": "running", "PAUSED": "paused", "NOSTATE": "stopped", "IDLE": "stopped",
    "SHUTDOWN": "stopped", "SHUTOFF": "stopped", "CRASHED": "stopped", "PMSUSPENDED": "stopped",
}


@dataclass(frozen=True)
class Info:
    hostname: str | None
    unraid_version: str | None
    api_version: str | None
    boot_at: float | None
    iface: str | None
    speed_mbps: int | None

    def uptime_s(self, now: float) -> int | None:
        if self.boot_at is None or self.boot_at > now:
            return None
        return int(now - self.boot_at)


@dataclass(frozen=True)
class Metrics:
    cpu_pct: float | None
    cpu_cores: tuple[float, ...] | None
    mem_total: int | None
    mem_available: int | None


@dataclass(frozen=True)
class Network:
    name: str
    rx_bytes: int
    tx_bytes: int
    rx_bytes_s: float
    tx_bytes_s: float
    updated: float

    def fresh(self, now: float) -> bool:
        return -NETWORK_FUTURE <= now - self.updated <= NETWORK_MAX_AGE


def _fields(value: object, *names: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(name in value for name in names):
        raise ValueError("missing API fields")
    return value


def _text(value: object, limit: int, secret: str) -> str:
    if (not isinstance(value, str) or not 0 < len(value) <= limit or not value.isprintable()
            or any(char.isspace() for char in value) or (secret and secret in value)):
        raise ValueError("invalid API text")
    return value


def _optional_text(value: object, limit: int, secret: str) -> str | None:
    return None if value is None else _text(value, limit, secret)


def _timestamp(value: object) -> float:
    if not isinstance(value, str) or not ISO_TIME.fullmatch(value):
        raise ValueError("invalid API timestamp")
    try:
        result = datetime.fromisoformat(value).timestamp()
    except (ValueError, OverflowError):
        raise ValueError("invalid API timestamp") from None
    if result < 0:
        raise ValueError("invalid API timestamp")
    return result


def _uint64(value: object) -> int:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        value = int(value)
    if type(value) is not int or not 0 <= value <= MAX_U64:
        raise ValueError("invalid API counter")
    return value


def _value(value: object, highest: int) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= highest:
        raise ValueError("invalid API measurement")
    return float(value)


def parse_info(value: object, *, secret: str = "") -> Info:
    info = _fields(value, "versions", "os", "primaryNetwork")
    versions = _fields(info["versions"], "core")
    core = _fields(versions["core"], "unraid", "api")
    operating = _fields(info["os"], "hostname", "uptime")
    boot = operating["uptime"]
    iface, speed = None, None
    if info["primaryNetwork"] is not None:
        primary = _fields(info["primaryNetwork"], "name", "speed")
        iface = _text(primary["name"], 40, secret)
        speed = primary["speed"]
        if speed is not None and (type(speed) is not int or not -(2**31) <= speed < 2**31):
            raise ValueError("invalid API link speed")
    return Info(_optional_text(operating["hostname"], 253, secret), _optional_text(core["unraid"], 80, secret),
                _optional_text(core["api"], 80, secret), None if boot is None else _timestamp(boot),
                iface, speed if speed is not None and speed > 0 else None)


def parse_metrics(value: object) -> Metrics:
    raw = _fields(value, "cpu", "memory")
    cpu_pct, cores, total, available = None, None, None, None
    if raw["cpu"] is not None:
        cpu = _fields(raw["cpu"], "percentTotal", "cpus")
        cpus = cpu["cpus"]
        if not isinstance(cpus, list) or len(cpus) > MAX_CORES:
            raise ValueError("invalid API core list")
        cpu_pct = _value(cpu["percentTotal"], 100)
        cores = tuple(_value(_fields(core, "percentTotal")["percentTotal"], 100) for core in cpus)
    if raw["memory"] is not None:
        memory = _fields(raw["memory"], "total", "available")
        total, available = _uint64(memory["total"]), _uint64(memory["available"])
        if total == 0 or available > total:
            raise ValueError("invalid API memory")
    return Metrics(cpu_pct, cores, total, available)


def parse_network(value: object, *, secret: str = "") -> tuple[Network, ...]:
    interfaces = _fields(value, "network")["network"]
    if not isinstance(interfaces, list) or len(interfaces) > MAX_INTERFACES:
        raise ValueError("invalid API interface list")
    result = []
    seen = set()
    for entry in interfaces:
        row = _fields(entry, "name", "bytesReceived", "bytesSent", "rxSec", "txSec", "lastUpdated")
        name = _text(row["name"], 40, secret)
        if name in seen:
            raise ValueError("duplicate API interface")
        seen.add(name)
        result.append(Network(name, _uint64(row["bytesReceived"]), _uint64(row["bytesSent"]),
                              _value(row["rxSec"], MAX_U64), _value(row["txSec"], MAX_U64),
                              _timestamp(row["lastUpdated"])))
    return tuple(result)


def _enum(value: object, choices: frozenset[str] | set[str]) -> str:
    if not isinstance(value, str) or value not in choices:
        raise ValueError("invalid API enum")
    return value


def _optional_counter(value: object) -> int | None:
    return None if value is None else _uint64(value)


def _optional_bool(value: object) -> bool | None:
    if value is not None and not isinstance(value, bool):
        raise ValueError("invalid API flag")
    return value


def _disk(value: object, types: set[str], with_temperature: bool, secret: str) -> unraid.Disk | None:
    fields = ("name", "type", "device", "status", "color", "rotational", "fsSize", "fsFree", "numErrors")
    raw = _fields(value, *fields, *(("temp",) if with_temperature else ()))
    kind = _enum(raw["type"], types)
    status = None if raw["status"] is None else _enum(raw["status"], DISK_STATUSES)
    color = None if raw["color"] is None else _enum(raw["color"], DISK_COLORS)
    if color == "GREY_OFF" or (color is None and status is not None and status.startswith("DISK_NP")):
        return None
    if raw["name"] in ("", None) and raw["device"] in ("", None) and color is None and status is None:
        return None
    temp = raw["temp"] if with_temperature else None
    if temp is not None and (type(temp) is not int or not -(2**31) <= temp < 2**31):
        raise ValueError("invalid API disk temperature")
    device = _optional_text(raw["device"] if raw["device"] != "" else None, 128, secret)
    if device is not None:
        device = target_name(device.removeprefix("/dev/"))
    return unraid.Disk(
        name=target_name(_text(raw["name"], 128, secret)), kind=kind.title(), device=device, status=status,
        temp=temp, size_kb=None if kind == "PARITY" else _optional_counter(raw["fsSize"]),
        free_kb=None if kind == "PARITY" else _optional_counter(raw["fsFree"]),
        errors=_optional_counter(raw["numErrors"]), rotational=_optional_bool(raw["rotational"]),
        color=None if color is None else color.lower().replace("_", "-"), pool=None,
    )


def parse_array(value: object, *, with_temperature: bool = False, secret: str = "") -> unraid.Array:
    raw = _fields(value, "state", *DISK_GROUPS)
    state = _enum(raw["state"], ARRAY_STATES)
    disks = []
    seen = set()
    total = 0
    for group, types in DISK_GROUPS.items():
        rows = raw[group]
        if not isinstance(rows, list) or total + len(rows) > MAX_DISKS:
            raise ValueError("invalid API disk list")
        total += len(rows)
        for row in rows:
            disk = _disk(row, types, with_temperature, secret)
            if disk is None:
                continue
            if disk.name in seen:
                raise ValueError("duplicate API disk name")
            seen.add(disk.name)
            disks.append(disk)
    return unraid.Array(None, None, state, None, unknown_parity(), disks)


def unknown_parity() -> unraid.Parity:
    return unraid.Parity(None, None, None, None, None, None, None, None, None, correcting=None)


def parse_parity(value: object) -> unraid.Parity:
    raw = _fields(value, "parityCheckStatus")["parityCheckStatus"]
    data = _fields(raw, "status", "progress", "running", "paused", "correcting")
    status = data["status"]
    if not isinstance(status, str) or status not in PARITY_STATES:
        raise ValueError("invalid API parity status")
    running, paused = PARITY_STATES[status]
    for name, expected in (("running", running), ("paused", paused)):
        flag = _optional_bool(data[name])
        if flag is not None and flag != expected:
            raise ValueError("contradictory API parity status")
    progress = data["progress"]
    if progress is not None and (type(progress) is not int or not 0 <= progress <= 100):
        raise ValueError("invalid API parity progress")
    _optional_bool(data["correcting"])
    return unraid.Parity(None, running, paused, float(progress) if progress is not None else None,
                         None, None, None, None, None, correcting=None)


def _event(row: dict[str, Any], secret: str) -> events.Event | None:
    title, subject, importance = row.get("title"), row.get("subject"), row.get("importance")
    if not isinstance(title, str) or not isinstance(subject, str) or not subject.strip():
        return None
    if not isinstance(importance, str) or importance not in LEVELS:
        return None
    try:
        when = _timestamp(row.get("timestamp"))
    except ValueError:
        return None
    if not events.valid_time(when):
        return None
    text = events.clean_text(f"{title or 'Unraid'}: {subject}", (secret,))
    return events.Event(when, LEVELS[importance], text)


def parse_events(value: object, *, secret: str = "") -> list[events.Event]:
    rows = _fields(value, "list")["list"]
    if not isinstance(rows, list) or len(rows) > MAX_EVENTS:
        raise ValueError("invalid API event list")
    seen: dict[str, dict[str, Any]] = {}
    items = []
    for row in rows:
        raw = _fields(row, "id")
        key = _text(raw["id"], 256, secret)
        if key in seen:
            if seen[key] != raw:
                raise ValueError("conflicting API events")
            continue
        seen[key] = raw
        event = _event(raw, secret)
        if event is not None:
            items.append((key, event))
    items.sort(key=lambda item: (-item[1].at, item[0]))
    return [event for _, event in items[:events.MAX_SHOWN]]


def parse_vms(value: object, *, secret: str = "") -> dict[str, list[str]] | None:
    domains = None if value is None else _fields(value, "domains")["domains"]
    if domains is None:
        return None
    if not isinstance(domains, list) or len(domains) > MAX_VMS:
        raise ValueError("invalid API VM list")
    seen = set()
    groups: dict[str, list[str]] = {"running": [], "paused": [], "stopped": []}
    for row in domains:
        raw = _fields(row, "name", "state")
        name = target_name(raw["name"])
        state = raw["state"]
        if not isinstance(state, str) or state not in VM_STATES or (secret and secret in name) or name in seen:
            raise ValueError("invalid API VM inventory")
        seen.add(name)
        groups[VM_STATES[state]].append(name)
    return {state: sorted(names) for state, names in groups.items()}


@dataclass(frozen=True)
class Telemetry:
    cpu: tuple[tuple[int, ...], ...]
    disks: dict[str, tuple[int, int, int]]
    net: tuple[int, int]
    iface: str
    net_speed: int | None
    owners: dict[str, tuple[int, int, int]]
    procs_total: int
    mem_kb: tuple[int, int]
    load: tuple[float, float, float]
    uptime: float
    temp_c: float | None
    truncated: bool

    @property
    def owners_complete(self) -> bool:
        return sum(row[2] for row in self.owners.values()) == self.procs_total

    @property
    def cores_complete(self) -> bool:
        return not (self.truncated and len(self.cpu) == MAX_CPU_LINES)

    @property
    def disks_complete(self) -> bool:
        return not (self.truncated and len(self.disks) == MAX_DISKS)


def _wire_uint(value: object) -> int:
    if type(value) is not int:
        raise ValueError("invalid telemetry counter")
    return _uint64(value)


def _wire_row(value: object, length: int) -> list[Any]:
    if not isinstance(value, list) or len(value) != length:
        raise ValueError("invalid telemetry row")
    return value


def _wire_counters(value: object, length: int) -> tuple[int, ...]:
    return tuple(map(_wire_uint, _wire_row(value, length)))


def _wire_owners(value: object, total: int, truncated: bool) -> dict[str, tuple[int, int, int]]:
    if not isinstance(value, list) or len(value) > MAX_OWNERS:
        raise ValueError("invalid telemetry owner list")
    owners = {}
    for row in value:
        name, ticks, rss, count = _wire_row(row, 4)
        if not isinstance(name, str) or not 0 < len(name) <= 80 or not name.isprintable() or name in owners:
            raise ValueError("invalid telemetry owner")
        if name.startswith("ct:") and re.fullmatch(r"ct:[0-9a-f]{64}", name) is None:
            raise ValueError("invalid telemetry container owner")
        if name in {"vm:", "lxc:", "*"}:
            raise ValueError("invalid telemetry owner")
        n = _wire_uint(count)
        if n == 0:
            raise ValueError("invalid telemetry owner count")
        owners[name] = (_wire_uint(ticks), _wire_uint(rss), n)
    observed = sum(row[2] for row in owners.values())
    if observed > total or (observed < total and (not truncated or len(owners) != MAX_OWNERS)):
        raise ValueError("invalid telemetry process total")
    return owners


def parse_telemetry(value: object) -> Telemetry:
    raw = _fields(value, *TELEMETRY_FIELDS)
    if raw.keys() - TELEMETRY_FIELDS - {"truncated"} or ("truncated" in raw and raw["truncated"] is not True):
        raise ValueError("invalid telemetry fields")
    truncated = raw.get("truncated", False)
    cpu = raw["cpu"]
    if not isinstance(cpu, list) or not 1 <= len(cpu) <= MAX_CPU_LINES:
        raise ValueError("invalid telemetry CPU list")
    disks = raw["disks"]
    if not isinstance(disks, dict) or len(disks) > MAX_DISKS:
        raise ValueError("invalid telemetry disk list")
    disk_rows = {}
    for device, row in disks.items():
        if (not isinstance(device, str) or len(device) > 128 or not device.isascii()
                or not _WHOLE_DISK.fullmatch(device)):
            raise ValueError("invalid telemetry disk")
        r, w, busy = _wire_counters(row, 3)
        disk_rows[device] = (r, w, busy)
    rx, tx = _wire_counters(raw["net"], 2)
    total, available = _wire_counters(raw["mem_kb"], 2)
    if not 0 <= available <= total or total == 0:
        raise ValueError("invalid telemetry memory")
    load1, load5, load15 = (_value(part, MAX_U64) for part in _wire_row(raw["load"], 3))
    speed = None if raw["net_speed"] is None else _wire_uint(raw["net_speed"])
    if speed == 0:
        raise ValueError("invalid telemetry link speed")
    temp = raw["temp_c"]
    if temp is not None and (not isinstance(temp, (int, float)) or isinstance(temp, bool)
                             or not -273.15 <= temp <= MAX_U64):
        raise ValueError("invalid telemetry temperature")
    procs_total = _wire_uint(raw["procs_total"])
    owners = _wire_owners(raw["owners"], procs_total, truncated)
    return Telemetry(tuple(_wire_counters(row, 8) for row in cpu), disk_rows, (rx, tx),
                     _text(raw["iface"], 40, ""), speed, owners, procs_total, (total, available),
                     (load1, load5, load15), _value(raw["uptime"], MAX_U64),
                     float(temp) if temp is not None else None, truncated)


class SnapshotBuilder:
    def __init__(self) -> None:
        self._previous: tuple[float, Telemetry] | None = None

    def from_api(self, info: Info | None, metrics: Metrics | None,
                 network: tuple[Network, ...] | None, *, now: float | None = None) -> host.Snapshot:
        at = time.time() if now is None else now
        sample = host.Snapshot.unavailable()
        if metrics is not None:
            sample.cpu_pct = metrics.cpu_pct
            sample.cpu_cores = list(metrics.cpu_cores) if metrics.cpu_cores is not None else None
            if metrics.mem_total is not None and metrics.mem_available is not None:
                sample.ram_total_mb = metrics.mem_total / 2**20
                sample.ram_used_mb = (metrics.mem_total - metrics.mem_available) / 2**20
        if info is not None:
            sample.uptime_s = info.uptime_s(at)
            matching = [row for row in network or () if row.name == info.iface]
            if len(matching) == 1 and matching[0].fresh(at):
                row = matching[0]
                sample.net_rx_bytes, sample.net_tx_bytes = row.rx_bytes, row.tx_bytes
                sample.net_rx_mbps, sample.net_tx_mbps = row.rx_bytes_s * 8 / 1e6, row.tx_bytes_s * 8 / 1e6
                sample.net_speed_mbps = float(info.speed_mbps) if info.speed_mbps is not None else None
        return sample

    def from_telemetry(self, reading: Telemetry | None, names: dict[str, str] | None = None,
                       *, stamp: float | None = None) -> host.Snapshot:
        at = time.monotonic() if stamp is None else stamp
        prior = self._previous
        self._previous = (at, reading) if reading is not None else None
        sample = host.Snapshot.unavailable()
        if reading is None:
            return sample
        total, available = reading.mem_kb
        sample.ram_total_mb, sample.ram_used_mb = total / 1024, (total - available) / 1024
        sample.load, sample.uptime_s, sample.temp_c = reading.load, int(reading.uptime), reading.temp_c
        sample.net_rx_bytes, sample.net_tx_bytes = reading.net
        sample.net_speed_mbps = float(reading.net_speed) if reading.net_speed is not None else None

        dt = at - prior[0] if prior is not None else 0.0
        previous = prior[1] if prior is not None else None
        if previous is not None and (not 0 < dt <= TELEMETRY_MAX_AGE or reading.uptime < previous.uptime):
            previous = None
        if previous is not None:
            _cpu_rates(sample, reading, previous)
            _disk_rates(sample, reading, previous, dt)
            if reading.iface == previous.iface:
                sample.net_rx_mbps = _net_rate(reading.net[0], previous.net[0], dt)
                sample.net_tx_mbps = _net_rate(reading.net[1], previous.net[1], dt)
        if reading.owners_complete:
            _owner_usage(sample, reading, previous, dt, names or {})
        return sample


def _cpu_rates(sample: host.Snapshot, now: Telemetry, prev: Telemetry) -> None:
    def measured(a: tuple[int, ...], b: tuple[int, ...]) -> bool:
        return any(x > y for x, y in zip(a, b, strict=True)) and all(x >= y for x, y in zip(a, b, strict=True))

    if measured(now.cpu[0], prev.cpu[0]):
        sample.cpu_pct, sample.iowait_pct = host._busy(now.cpu[0], prev.cpu[0])
    if (not now.cores_complete or not prev.cores_complete or len(now.cpu) != len(prev.cpu)
            or len(now.cpu) < 2):
        return
    pairs = list(zip(now.cpu[1:], prev.cpu[1:], strict=True))
    if all(measured(a, b) for a, b in pairs):
        sample.cpu_cores = [host._busy(a, b)[0] for a, b in pairs]


def _disk_rates(sample: host.Snapshot, now: Telemetry, prev: Telemetry, dt: float) -> None:
    rates: dict[str, tuple[float, float, float]] = {}
    unmeasured = []
    for device, (r, w, busy) in now.disks.items():
        prior = prev.disks.get(device)
        if prior is None or r < prior[0] or w < prior[1] or busy < prior[2]:
            unmeasured.append(device)
            continue
        rates[device] = ((r - prior[0]) * 512 / dt / 2**20, (w - prior[1]) * 512 / dt / 2**20,
                         min(100.0, (busy - prior[2]) / (dt * 10)))
    sample.disk_io, sample.disk_io_unmeasured = rates, unmeasured
    if not unmeasured and now.disks_complete and prev.disks_complete:
        sample.disk_read_mbs = sum(row[0] for row in rates.values())
        sample.disk_write_mbs = sum(row[1] for row in rates.values())
        sample.disk_util_pct = max((row[2] for row in rates.values()), default=0.0)


def _net_rate(now: int, prev: int, dt: float) -> float | None:
    return (now - prev) * 8 / dt / 1e6 if now >= prev else None


def _owner_usage(sample: host.Snapshot, now: Telemetry, prev: Telemetry | None,
                 dt: float, names: dict[str, str]) -> None:
    prefixes = ("ct:", "vm:", "lxc:")
    ram: Counter[str] = Counter()
    cpu: Counter[str] = Counter()
    unmeasured = set()
    labels = {owner: host._label(owner, names) for owner in now.owners}
    sample.procs = frozenset(owner for owner in labels if not owner.startswith(prefixes))
    sample.grouped_apps = frozenset(label for owner, label in labels.items() if owner.startswith((*prefixes, "*")))
    complete_cores = (prev is not None and now.cores_complete and prev.cores_complete
                      and len(now.cpu) == len(prev.cpu) and len(now.cpu) > 1 and sample.cpu_pct is not None)
    old_owners = prev.owners if prev is not None and prev.owners_complete and complete_cores else None
    for owner, (ticks, rss, _) in now.owners.items():
        label = labels[owner]
        ram[label] += rss
        if old_owners is not None:
            prior = old_owners.get(owner)
            if prior is None:
                unmeasured.add(label)
            else:
                # Owner sums can fall when processes exit.
                cpu[label] += max(0, ticks - prior[0])
    sample.apps_ram = {label: value / 2**20 for label, value in ram.items()}
    sample.top_ram = nlargest(host.TOP_N, sample.apps_ram.items(), key=lambda row: row[1])
    if old_owners is not None:
        scale = 100 / (dt * host._TICK * (len(now.cpu) - 1))
        sample.apps_cpu = {label: value * scale for label, value in cpu.items() if label not in unmeasured}
        sample.top_cpu = nlargest(host.TOP_N, sample.apps_cpu.items(), key=lambda row: row[1])
