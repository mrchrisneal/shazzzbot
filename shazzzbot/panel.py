"""Build the status message sections. Data in, sections out; view.py draws them as text, embed or image.

Text tables are plain monospace code blocks so columns line up. Each row starts with a two-cell status slot that is
near-invisible when the row is fine. Discord timestamps do not render inside code blocks, so ages are computed here.
"""
import os
import re
import time
from collections import Counter
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import NamedTuple

import discord

from . import glyphs, schema
from . import smart as health
from .apphistory import AppHistory
from .docker import Container, Engine
from .glyphs import CRIT, GREEN, OK, WARN
from .host import Snapshot
from .unraid import Array, Disk

FINE, WARNING, CRITICAL = 0, 1, 2
CONT = -1  # a wrapped line that continues the row above it: indented, no glyph
NOTE = -3
MORE = -2  # the "not visible" summary under capped issues: a plus, not a level glyph
SLOT = (OK, WARN, CRIT)
COAL = discord.Color(0x1E1F22)  # one neutral embed border; status lives in the rows
LABEL = 5
ICON_TEXT_WIDTH = 3
WIDTH = 50  # desktop embed code blocks fit about 55 monospace columns; the status slot takes 3
ELL = chr(0x2026)
Thresholds = dict[str, tuple[float, float]]
DEFAULT_THRESHOLDS: dict[str, tuple[float, float]] = schema.threshold_defaults()
CORES = os.cpu_count() or 1  # the host's, since containers see every host CPU
Row = tuple[int, str]
ANSI = {WARNING: "\x1b[1;33m", CRITICAL: "\x1b[1;31m"}  # Discord ansi blocks: bold is the brightest


class Trend(NamedTuple):
    samples: Sequence[tuple[float, float]]
    start: float
    end: float
    gap: float
    colour: tuple[int, int, int]


class Part(NamedTuple):
    rows: Sequence[tuple[int, tuple[str, ...]]]
    heading: str = ""
    align: str = ""  # 'l' or 'r' per column; left when unset
    heads: bool = False  # the first row names the columns
    cut: int | None = 0  # the column clipped to fit a phone in text mode; None wraps instead
    on_value: bool = False  # image dot sits before the row's last value, not its label
    grid: bool = False  # embed view: one inline field per row, label above its values
    only: str = ""  # the views that show this part, space separated: text, embed, image
    marks: Sequence[tuple[int, ...]] = ()  # per row, a level per grid value line, or per table cell in the image
    icons: Sequence[str] = ()  # per row, an image state icon: run, pause, stop, warn, or ""
    block: bool = False  # embed view: one "**label:** head: value" line per row, not inline fields
    trends: Sequence[Trend | None] = ()
    colours: Sequence[tuple[int, ...]] = ()
    disk_icons: bool = False


class Section(NamedTuple):
    key: str
    title: str
    parts: list[Part]
    note: str = ""  # shown above the parts
    footer: str = ""
    stamp: bool = False  # Discord's own timestamp in the footer
    issues: Sequence[Row] = ()
    issues_limit: int | None = None


_HEALTHY: ContextVar[str] = ContextVar("healthy_glyph", default=OK)


@contextmanager
def healthy_glyph(green: bool) -> Iterator[None]:
    """Renders inside this block use the bot's healthy glyph; tasks and to_thread workers get their own copy."""
    token = _HEALTHY.set(GREEN if green else OK)
    try:
        yield
    finally:
        _HEALTHY.reset(token)


def slot(lv: int) -> str:
    return _HEALTHY.get() if lv == FINE else SLOT[lv]


def level(value: float, th: tuple[float, float]) -> int:
    warn, crit = th
    return CRITICAL if value >= crit else WARNING if value >= warn else FINE


def glyph(lv: int) -> str:
    return "+" if lv == MORE else "  " if lv == NOTE else " " if lv == CONT else slot(lv)


def worst(rows: list[Row]) -> int:
    return max((lv for lv, _ in rows), default=FINE)


def table(rows: list[Row], limit: int = 1024, leads: Sequence[str] = ()) -> str:
    """Status glyphs only when a row has a status. Rows that would pass Discord's `limit` are cut."""
    status = any(leads) or any(lv > FINE for lv, _ in rows)
    lines = [(f"{leads[i] if i < len(leads) and leads[i] else glyph(lv)} {text}"
              if status or lv == MORE else text).rstrip() for i, (lv, text) in enumerate(rows)]
    out, cut = lines, 0
    fence = "```ansi\n" if any("\x1b" in line for line in lines) else "```\n"
    while len(text := fence + "\n".join(out) + "\n```") > limit:
        cut += 1
        out = lines[:-cut] + [f"...and {cut} more"]
    return text


def clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n - 1].rstrip() + ELL


def plain(text: str, n: int) -> str:
    """Untrusted text as one literal line in Discord: no markdown, mentions, or masked links. n caps the input."""
    flat = clip(" ".join("".join(c if c.isprintable() else " " for c in text).split()), n)
    out = re.sub(r"([\\*_~|`\[\]<])", r"\\\1", flat).replace("@", "@\u200b")
    return re.sub(r"^(\d+)([.)])", r"\1\\\2", re.sub(r"^([#>+-])", r"\\\1", out))


def fit(lines: Sequence[str], omitted: int = 0, limit: int = 1870) -> str:
    """lines[0] is a heading; the rest stop before limit, and the cut ones count into "...and N more."."""
    out, size = list(lines[:1]), sum(len(line) + 1 for line in lines[:1])
    for i, line in enumerate(lines[1:]):
        if size + len(line) > limit:
            omitted += len(lines) - 1 - i
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out + ([f"...and {omitted} more."] if omitted else []))

def drive(name: str) -> str:
    return clip(name, 11)


def count(n: int) -> str:
    return str(n) if n < 100_000 else "99,999+"


def grid(rows: Sequence[tuple[int, tuple[str, ...]]], align: str, cut: int = 0, width: int = WIDTH,
         marks: Sequence[tuple[int, ...]] = ()) -> list[Row]:
    """Each column as wide as its widest cell, but column `cut` (the names) is clipped so a row fits `width`, never
    below 6 characters: a rare wrapped row reads better than an unreadable name. Columns are two spaces apart, or one
    when two would not fit. align is 'l' or 'r' per column."""
    w = [max(map(len, col)) for col in zip(*(cells for _, cells in rows))]
    gap = 2 if sum(w) + 2 * (len(w) - 1) <= width else 1
    w[cut] = max(6, min(w[cut], width - (sum(w) - w[cut]) - gap * (len(w) - 1)))

    def cell(i: int, c: str, n: int, a: str) -> str:
        c = clip(c, n) if i == cut else c
        return c.rjust(n) if a == "r" else c.ljust(n)

    def paint(r: int, i: int, text: str) -> str:
        lv = marks[r][i] if r < len(marks) and i < len(marks[r]) else FINE
        return f"{ANSI[lv]}{text}\x1b[0m" if lv > FINE else text
    return [(lv, (" " * gap).join(paint(r, i, cell(i, *z)) for i, z in enumerate(zip(cells, w, align))))
            for r, (lv, cells) in enumerate(rows)]


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'s' * (n != 1)}"


def more(counts: Sequence[tuple[int, str]]) -> list[Row]:
    phrases = [plural(n, word) for n, word in counts if n]
    return [(MORE, " and ".join(phrases).replace(" ", " additional ", 1) + " not visible")] if phrases else []


def kv(lv: int, label: str, value: str, width: int = LABEL) -> Row:
    return lv, f"{label:<{width}} {clip(value, WIDTH - width - 1)}"


def mem(mb: float) -> str:
    decimal = mb * 2**20 / 1e6
    return size(mb * 1024) if decimal >= 1000 else f"{decimal:.0f}MB"


def capacity(used: float, total: float, divisor: float, unit: str) -> str:
    return f"{used / divisor:.1f}{unit}/{total / divisor:.1f}{unit}"


def uptime(seconds: int) -> str:
    d, s = divmod(seconds, 86400)
    return f"{d}d {s // 3600:02d}h {s % 3600 // 60:02d}m"


def size(kb: float) -> str:
    kb *= 1024 / 1000
    for unit in "KMGTPEZ":
        if kb < 999.95:
            return f"{kb:.1f}{unit}B"
        kb /= 1000
    return f"{kb:.1f}YB"


def system_checks(s: Snapshot, th: Thresholds) -> list[Row]:
    rows = [(level(v, th[key]), f"{name} {v:.0f}%") for name, v, key in (
        ("CPU", s.cpu_pct, "resource"), ("RAM", s.ram_pct, "resource"), ("I/O wait", s.iowait_pct, "iowait"),
    ) if v is not None]
    loads = s.load or ()
    for lv in (CRITICAL, WARNING):
        names = [f"{v:.2f} ({m})" for v, m in zip(loads, ("1m", "5m", "15m"))
                 if level(v / CORES, th["load"]) == lv]
        if names:
            rows.append((lv, "Load " + ", ".join(names)))
    if s.disk_util_pct is not None:
        rows.append((level(s.disk_util_pct, th["disk_busy"]), f"Disk I/O {s.disk_util_pct:.0f}% busiest"))
    if s.net_speed_mbps and s.net_rx_mbps is not None and s.net_tx_mbps is not None:
        pct = 100 * max(s.net_rx_mbps, s.net_tx_mbps) / s.net_speed_mbps
        rows.append((level(pct, th["resource"]), f"Net I/O {pct:.0f}% of link"))
    if s.temp_c is not None:
        rows.append((level(s.temp_c, th["temp"]), f"CPU temp {s.temp_c:.0f}C"))
    return rows


def disk_temp(d: Disk, th: Thresholds) -> int:
    key = d.temp_key
    return level(d.temp, th[key]) if d.temp is not None and key is not None else FINE


def smart_warnings(d: Disk, smart: Collection[str] | None) -> int:
    """Unraid's unacknowledged SMART warnings; without them, the raw counters, raised by any helper count."""
    if d.flags is not None:
        return len(d.flags)
    n = health.warnings(d.smart)
    return n if smart is None else max(n, sum(name == d.name for name in smart))


def smart_known(d: Disk) -> bool:
    return bool(d.smart or d.flags) or d.acked


def smart_cell(d: Disk, smart: Collection[str] | None) -> str:
    n = smart_warnings(d, smart)
    return plural(n, "warning") if n else "ok" if smart_known(d) else "-"


def disk_checks(d: Disk, smart: Collection[str] | None = None, th: Thresholds = DEFAULT_THRESHOLDS) -> list[Row]:
    """Unraid's own health verdict: disk status, read/write errors, unacknowledged SMART warnings, temperature."""
    rows = []
    if d.status is not None and d.status != "DISK_OK":
        rows.append((CRITICAL, f"{d.name} {d.status}"))
    if d.errors:
        rows.append((CRITICAL, f"{d.name} {count(d.errors)} read/write errors"))
    if n := smart_warnings(d, smart):
        detail = f": {health.flag_text(d.flags)}" if d.flags else f": {health.summary(d.smart)}" if d.smart else ""
        label = "SMART warning" if n == 1 else f"{n} SMART warnings"
        rows.append((WARNING, f"{d.name} {label}{detail}"))
    if d.used_pct is not None and (full := level(d.used_pct, th["disk_full"])):
        rows.append((full, f"{d.name} {d.used_pct:.0f}% used"))
    if temp_level := disk_temp(d, th):
        rows.append((temp_level, f"{d.name} running {'hot' if temp_level == CRITICAL else 'warm'} ({d.temp}C)"))
    return rows


def array_checks(a: Array, smart: Collection[str] | None = None, th: Thresholds = DEFAULT_THRESHOLDS) -> list[Row]:
    rows = [(FINE if a.state == "STARTED" else CRITICAL, f"Array {a.state}")]
    p = a.parity
    if p.running is False and (p.last_exit or p.last_errors):
        exit_code = "-" if p.last_exit is None else p.last_exit
        errors = "-" if p.last_errors is None else p.last_errors
        rows.append((WARNING, f"Last parity check: exit {exit_code}, {errors} errors"))
    for d in a.disks:
        rows += disk_checks(d, smart, th)
    return rows


def alerts(s: Snapshot, a: Array | None, cs: list[Container], th: Thresholds,
           smart: Collection[str] | None = None) -> list[Row]:
    rows = system_checks(s, th) + (array_checks(a, smart, th) if a else [])
    if a and a.usage:
        used, total = a.usage
        rows.append((level(100 * used / total, th["disk_full"]),
                     f"Array {capacity(used, total, 1e12 / 1024, 'TB')} ({100 * used / total:.0f}%)"))
    rows += [(CRITICAL, f"{c.name} unhealthy") for c in cs if c.unhealthy]
    return sorted((r for r in rows if r[0]), key=lambda r: -r[0])


def group_usage(rows: list[Row], th: Thresholds) -> list[Row]:
    """Per-disk usage alerts, folded to one line per level when more than one disk shares it."""
    out: list[Row] = []
    kinds = {"used": "disk_full", "busy": "disk_busy"}
    groups = {(lv, kind): [t for v, t in rows if v == lv and re.fullmatch(rf"\S+ \d+% {kind}", t)]
              for lv in (CRITICAL, WARNING) for kind in kinds}
    for lv, t in rows:
        kind = t.rsplit(" ", 1)[-1]
        group = groups.get((lv, kind), [])
        if t not in group or len(group) < 2:
            out.append((lv, t))
        elif t == group[0]:
            out.append((lv, f"{len(group)} disks {th[kinds[kind]][lv - 1]:.0f}%+ {kind}"))
    return out


def flow(mega: float, base: int, unit: str, sep: str = "") -> str:
    """Whole number, scaled K/M/G so it stays at three digits."""
    n = mega * base
    for prefix in "KM":
        if round(n) < 1000:
            return f"{n:.0f}{sep}{prefix}{unit}"
        n /= base
    return f"{n:.0f}{sep}G{unit}"


def apps_section(s: Snapshot, history: AppHistory | None = None, window: int | None = None,
                 now: float | None = None) -> Section:
    from .charts import BLUE, DEFAULT_WINDOW, GREEN, span
    from .glyphs import NO_DATA
    from .spark import TREND_WIDTH, spark

    seconds = window or DEFAULT_WINDOW
    end = time.time() if now is None else now
    start = end - seconds

    def top(apps: list[tuple[str, str]] | None, heading: str, metric: str) -> Part:
        if apps is None:
            return Part([(FINE, ("-",))], heading, "llrl")
        rows = []
        trends = []
        series = {name: history.values(metric, name, start, end) if history else [] for name, _ in apps}
        for i, (name, value) in enumerate(apps, 1):
            samples = series[name]
            trend = Trend(tuple(samples), start, end, history.interval * 3,
                          BLUE if metric == "cpu" else GREEN) if history and samples else None
            text = spark(samples, TREND_WIDTH, start=start, end=end) if trend else NO_DATA * TREND_WIDTH
            bare = name not in (s.grouped_apps or ()) and not name.startswith(("*", "VM:", "LXC:"))
            grouped = bare and s.app_instances is not None and (
                len(s.app_instances.get(name, ())) > 1 or bool(history and history.multiple(metric, name, start, end)))
            marker = " (+)" if grouped else ""
            limit = 32 - len(marker)
            label = (name if len(name) <= limit else name[:limit - 3] + "...") + marker
            rows.append((FINE, (str(i), label, value, text)))
            trends.append(trend)
        return Part(rows or [(FINE, ("none",))], heading, "llrl", cut=1 if apps else None,
                    trends=trends)
    cpu = "-" if s.cpu_pct is None else f"{s.cpu_pct:.0f}%"
    ram = "-" if s.ram_used_mb is None or s.ram_total_mb is None else capacity(
        s.ram_used_mb, s.ram_total_mb, 1e9 / 2**20, "GB")
    parts = [top(None if s.top_cpu is None else [(n, f"{v:.1f}%") for n, v in s.top_cpu], f"By CPU ({cpu})", "cpu"),
             top(None if s.top_ram is None else [(n, mem(v)) for n, v in s.top_ram], f"By RAM ({ram})", "ram")]
    partial = any(NO_DATA in row[1][3] for part in parts for row in part.rows if len(row[1]) == 4)
    note = f"Trends, last {span(seconds)}{' (partial data)' if partial else ''}" if history or partial else ""
    return Section("apps", "Top Apps", parts, note=note)


def map_disk_alerts(a: Array, rows: Sequence[Row]) -> dict[str, Row]:
    names = {key: d.name for d in a.disks if d.device is not None for key in (d.device, "/dev/" + d.device)}
    out = {}
    for lv, text in rows:
        device, space, rest = text.partition(" ")
        name = device.removeprefix("/dev/")
        if device in names or re.fullmatch(
                r"(?:[hsv]d[a-z]+|xvd[a-z]+|nvme\d+n\d+(?:p\d+)?|mmcblk\d+(?:p\d+)?|dm-\d+|md\d+)", name):
            out[text] = (lv, names.get(device, name) + space + rest)
    return out


def array_section(a: Array | None, smart: Collection[str] | None = None,
                  io: dict[str, tuple[float, float, float]] | None = None,
                  th: Thresholds = DEFAULT_THRESHOLDS, unmeasured: Collection[str] | None = (), *,
                  io_incomplete: bool = False, api: bool = False) -> Section:
    if a is None:
        return Section("disks", "Disks", [Part([(FINE, ("-",))], "Array Status")])
    unknown_inventory = unmeasured is None
    unmeasured = unmeasured or ()
    io = io or {}
    cells = [(FINE, ("Disk", "Temp", "Used", "Free", "Read", "Write", "Busy", "Errors", "SMART"))]
    warned = {d.name: smart_warnings(d, smart) for d in a.disks}
    incomplete = io_incomplete or unknown_inventory or any(d.device is None or d.device in unmeasured for d in a.disks)
    marks: list[tuple[int, ...]] = [()]
    tr = tw = tb = 0.0
    loads = []
    busy_rows: list[Row] = []
    for d in a.disks:
        temp = f"{d.temp}C" if d.temp is not None else "-"
        percent = d.used_pct
        used = f"{percent:.0f}%" if percent is not None else "-"
        free_known = percent is not None or api and d.size_kb is None
        free = size(d.free_kb) if d.free_kb is not None and free_known else "-"
        r, w, busy = io.get(d.device or "", (0.0, 0.0, 0.0))
        loads.append(busy)
        tr, tw, tb = tr + r, tw + w, max(tb, busy)
        n = warned[d.name]
        smart_level = WARNING if n else FINE
        unknown_io = (unknown_inventory or d.device is None or d.device in unmeasured
                      or (io_incomplete and d.device not in io))
        busy_lv = FINE if unknown_io else level(busy, th["disk_busy"])
        if busy_lv:
            busy_rows.append((busy_lv, f"{d.name} {busy:.0f}% busy"))
        rates = ("-", "-", "-") if unknown_io else (flow(r, 1024, "B/s"), flow(w, 1024, "B/s"), f"{busy:.0f}%")
        errors_label = "-" if d.errors is None else count(d.errors)
        cells.append((max(worst(disk_checks(d, smart, th)), busy_lv, smart_level),
                      (drive(d.name), temp, used, free, *rates, errors_label, smart_cell(d, smart))))
        used_lv = FINE if percent is None else level(percent, th["disk_full"])
        marks.append((FINE, disk_temp(d, th), used_lv, *(FINE,) * 3, busy_lv, CRITICAL if d.errors else FINE,
                      smart_level))
    if a.disks:
        temps = [d.temp for d in a.disks if d.temp is not None]
        errors, n = sum(d.errors or 0 for d in a.disks), sum(warned[d.name] for d in a.disks)
        errors_label = "-" if any(d.errors is None for d in a.disks) else count(errors)
        avg_temp = sum(temps) / len(temps) if temps else None
        total_rates = ("-", "-", "-") if incomplete else (flow(tr, 1024, "B/s"), flow(tw, 1024, "B/s"),
                                                                     f"~{sum(loads) / len(loads):.0f}%")
        cells.append((FINE, ("Total", "-" if avg_temp is None else f"~{avg_temp:.0f}C",
                             "-", "-",
                             *total_rates,
                             errors_label, plural(n, "warning") if n else "ok" if any(smart_known(d) for d in a.disks)
                             else "-")))
        marks.append((FINE, max((disk_temp(d, th) for d in a.disks), default=FINE),
                      *(FINE,) * 5,
                      CRITICAL if errors else FINE, WARNING if n else FINE))
    reasons = [(lv, text) for lv, text in array_checks(a, smart, th) if lv > FINE] + busy_rows
    issues = sum(lv > FINE for lv, c in cells if c[0] != "Total")
    state = f"Array {a.state.lower()}"
    if a.state == "STARTED":
        unknown_health = any(d.status is None or d.errors is None for d in a.disks)
        empty_status = " (health -)" if unknown_health else " (no issues)"
        state += f" ({issues} issue{'s' * (issues != 1)})" if issues else empty_status
    head = (max((lv for lv, _ in cells), default=FINE) if a.state == "STARTED" else CRITICAL, (state,))
    total_read, total_write, busiest = ("-", "-", "-") if incomplete else (
        flow(tr, 1024, "B/s"), flow(tw, 1024, "B/s"), f"{tb:.0f}%")
    totals = [(FINE, (f"Total read: {total_read}",)), (FINE, (f"Total write: {total_write}",)),
              (FINE, (f"Busiest disk: {busiest}",))]
    icons = [""]
    for d in a.disks:
        temp_level = disk_temp(d, th)
        colour = ("yellow-on", "red-on")[temp_level - 1] if temp_level > FINE else d.color
        if warned[d.name] and colour and colour.startswith("green-"):
            colour = "yellow-" + colour.removeprefix("green-")
        valid = colour is not None and glyphs.UNRAID_COLOR.fullmatch(colour)
        icons.append(f"u:{colour}" if valid else "")
    if a.disks:
        icons.append("")
    capacity_rows = [(FINE, ("Storage", "Size", "Used", "Free", "Used%"))]
    for name, usage in a.capacities:
        values = (size(usage[1]), size(usage[0]), size(usage[1] - usage[0]), f"{100 * usage[0] / usage[1]:.0f}%") \
            if usage else ("-", "-", "-", "-")
        capacity_rows.append((FINE, (drive(name), *values)))
    smart_rows = [(WARNING if warned[d.name] else FINE, (drive(d.name), smart_cell(d, smart))) for d in a.disks]
    if a.disks:
        total_warnings = sum(warned[d.name] for d in a.disks)
        smart_rows.append((WARNING if total_warnings else FINE,
                           ("Total", plural(total_warnings, "warning") if total_warnings
                                     else "ok" if any(smart_known(d) for d in a.disks) else "-")))
    return Section("disks", "Disks", [Part([head, *totals], "Array Status", cut=None),
                                      Part(cells, align="lrrrrrrrr", heads=True, marks=marks, icons=icons,
                                           only="image", disk_icons=True),
                                      Part([(lv, c[:-1]) for lv, c in cells], align="lrrrrrrr", heads=True,
                                           marks=[m[:-1] for m in marks], icons=icons, only="embed", disk_icons=True),
                                      Part([(lv, c[:-2]) for lv, c in cells], align="lrrrrrr", heads=True,
                                           marks=[m[:-2] for m in marks], icons=icons, only="text", disk_icons=True),
                                      Part(capacity_rows, "Capacity", "lrrrr", heads=True),
                                      Part(smart_rows, "SMART", cut=None, only="text embed")],
                   issues=group_usage(reasons, th))


def down(c: Container) -> bool:
    return c.state != "running"


def stack_state(cs: list[Container]) -> Row:
    if not any(c.state == "running" for c in cs):
        return FINE, "stopped"
    if any(down(c) for c in cs):
        return CRITICAL, "degraded"
    return (WARNING, "unhealthy") if any(c.unhealthy for c in cs) else (FINE, "up")


def stack_icon(state: Row) -> str:
    lv, name = state
    return f"dot{lv}" if lv else "run" if name == "up" else "stop"


def vms_section(vms: dict[str, list[str]] | None, s: Snapshot, allow: Sequence[str] = (),
                states: Sequence[str] = schema.VM_STATES) -> Section:
    if vms is None:
        return Section("vms", "VMs", [Part([(FINE, ("-",))], "Virtual machines")])
    counts = Counter(name for names in vms.values() for name in names)
    allowed, visible = set(allow), set(states)
    rows: list[tuple[int, tuple[str, ...]]] = [(FINE, ("VM", "State", "CPU", "RAM"))]
    icons = [""]
    for state in schema.VM_STATES:
        if state not in visible:
            continue
        for name in sorted(vms[state]):
            if allowed and name not in allowed:
                continue
            cpu = ram = "-"
            if state == "running" and counts[name] == 1 and re.fullmatch(r"[A-Za-z0-9_.-]{1,57}", name):
                key = "VM: " + name
                if s.apps_cpu is not None and key in s.apps_cpu:
                    cpu = f"{s.apps_cpu[key]:.1f}%"
                if s.apps_ram is not None and key in s.apps_ram:
                    ram = size(s.apps_ram[key] * 1024)
            label = "".join(c if c.isprintable() else " " for c in name).replace("`", "'")
            rows.append((FINE, (label, state, cpu, ram)))
            icons.append({"running": "run", "paused": "pause", "stopped": "stop"}[state])
    if len(rows) == 1:
        rows.append((FINE, ("none", "", "", "")))
        icons.append("")
    return Section("vms", "VMs", [Part(rows, "Virtual machines", heads=True, block=True,
                                       align="llrr", cut=0, icons=icons)])


def docker_section(cs: list[Container], engine: Engine | None) -> Section:
    stacks: dict[str, list[Container]] = {}
    for c in cs:
        stacks.setdefault(c.project, []).append(c)
    loose = stacks.pop("", [])
    states = {name: stack_state(members) for name, members in stacks.items()}
    running = sum(c.state == "running" for c in cs)
    sick = [c for c in cs if c.state == "running" and c.unhealthy]
    up = sum(t == "up" for _, t in states.values())
    summary: list[tuple[int, tuple[str, ...]]] = []
    if engine:
        summary += [(FINE, ("Engine", f"{engine.version} {engine.driver}")), (FINE, ("Images", str(engine.images)))]
    summary += [(WARNING if sick else FINE, ("Running", f"{running} of {len(cs)}")),
                (worst(list(states.values())),
                 ("Stacks", f"{up} of {plural(len(states), 'stack')} up" if states else "none")),
                (FINE, ("Networks", f"{plural(len({n for c in cs for n in c.networks}), 'network')} in use"))]
    cells: list[tuple[int, tuple[str, ...]]] = [(FINE, ("Stack", "Up"))]
    icons = [""]

    def line(lv: int, name: str, members: list[Container]) -> tuple[int, tuple[str, ...]]:
        return lv, (name, f"{sum(c.state == 'running' for c in members)}/{len(members)}")
    for name in sorted(stacks, key=lambda n: (-states[n][0], n)):
        cells.append(line(states[name][0], name, stacks[name]))
        icons.append(stack_icon(states[name]))
    if loose:  # standalone containers are not a stack: stopped ones are normal, never degraded
        cells.append(line(FINE, "(no stack)", loose))
        icons.append("")
    problems = [(WARNING, (c.name, "unhealthy")) for c in sick]
    def degraded(members: list[Container]) -> str:
        lines = [f"{c.name} {c.state} ({c.exit_code})" if c.exit_code is not None else f"{c.name} {c.state}"
                 for c in members if down(c)]
        return "degraded:" + "".join("\n" + line for line in lines[:5]) + (
            f"\n...and {len(lines) - 5} more" if len(lines) > 5 else "")
    problems += [(CRITICAL, (name, degraded(members))) for name, members in stacks.items()
                 if states[name][0] == CRITICAL]
    return Section("docker", "Docker Containers", [Part(summary, "Platform", cut=1, on_value=True, grid=True),
                                                  Part(cells, "Stacks", align="lr", heads=True, on_value=True,
                                                       icons=icons, block=True)],
                   issues=[(lv, " ".join(cells)) for lv, cells in problems])
