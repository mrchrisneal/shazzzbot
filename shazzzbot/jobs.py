"""Host maintenance tasks and container schedules, plus parity and mover state."""
import re
import shlex
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta, tzinfo
from fnmatch import fnmatch

from . import taskstyle, tasktimes
from .docker import Container
from .panel import CONT, FINE, NOTE, WARNING, Part, Section, clip
from .unraid import Array, Parity

SHOWN = 20
WEEK_CAP = 50
STALE = 300
MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
WEEKDAYS = ("SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT")
# Host processes that mean a maintenance job is running.
PROCS = {"bunker": "File integrity check", "btrfs scrub": "Btrfs scrub", "btrfs balance": "Btrfs balance",
         "btrfs_scrub": "Btrfs scrub", "fstrim": "SSD trim", "ssd_trim": "SSD trim", "mover": "Mover", "move": "Mover",
         "xfs_fsr": "XFS defrag", "user-script.sh": "VM backup"}  # host command names
Active = tuple[float | None, str, int]  # (elapsed seconds or None, name, level)
SEVERE = ("Data rebuild", "Parity sync")  # array operations that run without full parity protection
# Names derived from Unraid's own cron comments.
NAMES = {
    "Btrfs balance cache": "Cache balance", "Btrfs scrub cache": "Cache scrub", "TRIM": "SSD trim",
    "Docker monitoring": "Docker update check", "Plugins version check": "Plugin update check",
    "Languages version check": "Language update check", "Unraid OS update check": "OS update check",
    "Array status check": "Array health check", "System monitoring": "System monitor",
    "Appdata.Backup": "Appdata backup", "VM Backup plugin default": "VM backup",
}


def display(name: str, rename: dict[str, str]) -> str:
    if name in rename or name in NAMES:
        return rename.get(name) or NAMES[name]
    if " " in name:
        return name
    pretty = name.removesuffix(".sh").replace("-", " ").replace("_", " ")
    return pretty[:1].upper() + pretty[1:]


def _field(spec: str, lo: int, hi: int) -> set[int]:
    out: set[int] = set()
    for part in spec.split(","):
        rng, _, step = part.partition("/")
        if rng == "*":
            a, b = lo, hi
        elif "-" in rng:
            a, b = map(int, rng.split("-"))
        else:
            a = b = int(rng)
            b = hi if step else b
        out.update(range(a, b + 1, int(step or 1)))
    return out


def next_run(expr: str, after: datetime) -> datetime | None:
    """Next fire time strictly after `after`, in after's zone. Day of month and day of week OR when both are set."""
    mi, hr, dom, mon, dow = expr.split()
    mins, hours = sorted(_field(mi, 0, 59)), sorted(_field(hr, 0, 23))
    days, months = _field(dom, 1, 31), _field(mon, 1, 12)
    wdays = {d % 7 for d in _field(dow, 0, 7)}
    both = dom != "*" and dow != "*"
    start: date = after.date()
    for i in range(400):
        d = start + timedelta(days=i)
        on_dom, on_dow = d.day in days, (d.weekday() + 1) % 7 in wdays
        if d.month not in months or not ((on_dom or on_dow) if both else (on_dom and on_dow)):
            continue
        for h in hours:
            for m in mins:
                t = datetime(d.year, d.month, d.day, h, m, tzinfo=after.tzinfo)
                if t.tzinfo:
                    t = t.astimezone(UTC).astimezone(t.tzinfo)  # a time skipped by a clock change moves past it
                if t > after:
                    return t
    return None


def dur(seconds: float) -> str:
    m = max(0, int(seconds)) // 60
    if m < 60:
        return f"{m}m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h{m:02d}m"
    d, h = divmod(h, 24)
    return f"{d}d{h:02d}h"


def _cron(fields: list[str]) -> str | None:
    if len(fields) not in (5, 6):
        return None
    bounds = [(0, 59)] * (len(fields) - 5) + [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
    normalized = []
    for i, (spec, (lo, hi)) in enumerate(zip(fields, bounds)):
        names = MONTHS if i == len(fields) - 2 else WEEKDAYS if i == len(fields) - 1 else ()
        for number, name in enumerate(names, 1 if i == len(fields) - 2 else 0):
            spec = spec.upper().replace(name, str(number))
        if not all(re.fullmatch(r"(?:\*|[0-9]{1,2})(?:-[0-9]{1,2})?(?:/[0-9]{1,2})?", part)
                   for part in spec.split(",")):
            return None
        try:
            values = _field(spec, lo, hi)
        except ValueError:
            return None
        if not values or min(values) < lo or max(values) > hi:
            return None
        normalized.append(spec)
    return " ".join(normalized[-5:])


def container_jobs(containers: Sequence[Container]) -> list[dict[str, str]]:
    out = []
    for c in containers:
        if "watchtower" not in c.image.lower() or len(c.command) > 16384:
            continue
        try:
            words = shlex.split(c.command)
        except ValueError:
            continue
        flags = [i for i, word in enumerate(words) if word == "--schedule" or word.startswith("--schedule=")]
        if len(flags) != 1:
            continue
        i = flags[0]
        _, equals, value = words[i].partition("=")
        args = ([value] if equals else []) + words[i + 1:]
        if not args or not args[0]:
            continue
        fields = args[0].split()
        if len(fields) == 1:
            fields = []
            for arg in args:
                if arg.startswith("--") or re.match(r"-[A-Za-z]", arg):
                    break
                fields.append(arg)
            if len(fields) > 6 and (re.fullmatch(r"[0-9*/,-]+", fields[6]) or fields[6].upper() in MONTHS + WEEKDAYS):
                continue
            fields = fields[:6]
        if cron := _cron(fields):
            out.append({"name": c.name, "cron": cron})
    return out


def _first(job: dict, now: datetime) -> datetime | None:
    """Next run, or None for a bad cron or a job that fires more than once an hour (noise)."""
    try:
        first = next_run(job["cron"], now)
        second = next_run(job["cron"], first) if first else None
    except (KeyError, ValueError):
        return None
    return None if first is None or second and second - first < timedelta(hours=1) else first


def upcoming(jobs: list[dict], now: datetime) -> list[tuple[datetime, str]]:
    """Soonest run per job."""
    return sorted((first, j["name"]) for j in jobs if (first := _first(j, now)))


def week(data: dict, now: datetime, ignore: list[str], rename: dict[str, str],
         containers: Sequence[Container] = ()) -> tuple[list[tuple[datetime, str]], int]:
    """Every run before now + 7 days, soonest first and capped at WEEK_CAP, and how many were left out."""
    end, runs = now + timedelta(days=7), []
    for j in [*data.get("jobs", []), *container_jobs(containers)]:
        name = j.get("name", "")
        t = _first(j, now) if _shown(name, ignore, rename) else None
        while t is not None and t < end:
            runs.append((t, display(name, rename)))
            t = next_run(j["cron"], t)
    runs.sort()
    return runs[:WEEK_CAP], max(0, len(runs) - WEEK_CAP)


def _rows(items: list[tuple[float | None, str, int]],
          last: dict[str, float] | None = None) -> list[tuple[int, tuple[str, ...]]]:
    rows = []
    for t, name, lv in items:
        cells: tuple[str, ...] = ("" if t is None else dur(t), clip(name, 30))
        if last is not None:
            cells += (f"(last took {tasktimes.elapsed(last[name])})" if name in last else "",)
        rows.append((lv, cells))
    return rows


def _last_names(last: dict[str, float], rename: dict[str, str]) -> dict[str, float]:
    names: dict[str, list[float]] = {}
    for raw, seconds in last.items():
        if not raw.startswith(tasktimes.NATIVE):
            names.setdefault(display(raw, rename), []).append(seconds)
    return {name: seconds[0] for name, seconds in names.items() if len(seconds) == 1}


def _native_mover(durations: dict[str, float], last: dict[str, float], a: Array | None) -> None:
    if a and a.mover:
        durations.pop("Mover", None)
        if tasktimes.MOVER in last:
            durations["Mover"] = last[tasktimes.MOVER]


def _shown(name: str, ignore: list[str], rename: dict[str, str]) -> bool:
    return not any(fnmatch(n, pat) for pat in ignore for n in (name, display(name, rename)))


def _op_name(p: Parity) -> str:
    progress = "-" if p.pct is None else f"{p.pct:.0f}%"
    suffix = " paused" if p.paused is True else " done" if p.paused is False and p.pct is not None else ""
    return f"{p.label} - {progress}{suffix}"


def _op_note(p: Parity) -> str:
    parts = (["Correcting" if p.correcting else "No corrections"]
             if p.label == "Parity check" and p.correcting is not None else [])
    return ", ".join(parts + ([] if p.eta_s is None else ["ETA " + dur(p.eta_s)]))


def active(data: dict | None, a: Array | None, procs: frozenset[str] | None, ts: float, ignore: list[str],
           rename: dict[str, str], mover_elapsed: float | None = None) -> list[Active]:
    out: list[Active] = []
    if a and a.parity.running:
        p = a.parity
        elapsed = None if p.started is None else ts - p.started
        out.append((elapsed, _op_name(p), WARNING if p.paused or p.label in SEVERE else FINE))
    names = ["Mover"] * bool(a and a.mover) + [name for proc, name in PROCS.items() if proc in (procs or ())]
    out += [(mover_elapsed if name == "Mover" and a and a.mover else None, name, FINE)
            for name in dict.fromkeys(names)]
    if data:
        out += [(ts - t, display(n, rename), FINE)
                for n, t in sorted(data.get("running", {}).items(), key=lambda x: x[1]) if _shown(n, ignore, rename)]
    return out


def colours(data: dict | None, a: Array | None, procs: frozenset[str] | None, ts: float, ignore: list[str],
            rename: dict[str, str], last: dict[str, float], settings: taskstyle.Settings,
            mover_elapsed: float | None = None) -> dict[str, int]:
    kinds = {display(name, rename): kind for name, kind in (data or {}).get("kinds", {}).items()}
    if procs is not None and "bunker" in procs:
        kinds[PROCS["bunker"]] = "file_integrity"
    previous = _last_names(last, rename)
    _native_mover(previous, last, a)
    running = active(data, a, procs, ts, ignore, rename, mover_elapsed)
    if a and a.parity.running:
        name = _op_name(a.parity)
        kinds[name] = "parity"
        if a.parity.label == "Parity check" and "Parity check" in last:
            previous[name] = last["Parity check"]
    out = {name: WARNING for elapsed, name, _ in running
           if settings.yellow(elapsed, previous.get(name), kinds.get(name, ""))}
    if a and a.parity.running and a.parity.label in SEVERE:
        out[_op_name(a.parity)] = WARNING
    return out


def soonest(data: dict | None, now: datetime, ignore: list[str],
            rename: dict[str, str], containers: Sequence[Container] = (), *,
            scheduled: Sequence[dict[str, str]] = ()) -> list[tuple[float, str]]:
    """(seconds until, display name) of upcoming jobs, soonest first."""
    jobs = [j for j in [*(data or {}).get("jobs", []), *container_jobs(containers), *scheduled]
            if _shown(j.get("name", ""), ignore, rename)]
    return [((t - now).total_seconds(), display(n, rename)) for t, n in upcoming(jobs, now)]


def _integrity_parts(progress: dict | None) -> list[Part]:
    if progress is None or not progress["disks"]:
        return []
    disks = progress["disks"]
    done = sum(d["state"] == "done" for d in disks)
    groups: list[list[tuple[int, tuple[str, ...]]]] = []
    if progress["complete"]:
        percent = sum(d["percent"] for d in disks) / len(disks)
        etas = [d["eta"] for d in disks if d["state"] == "running"]
        eta = dur(max(etas)) if etas and all(t is not None for t in etas) else "-"
        groups.append([(FINE, (f"{percent:.1f}% - {done}/{len(disks)} disks done",)), (CONT, ("ETA " + eta,))])
    else:
        groups.append([(FINE, ("Partial data - per-disk progress only",))])
    for disk in disks:
        name = disk["disk"]
        if disk["state"] == "done":
            groups.append([(FINE, (f"{name} done",))])
        else:
            eta = dur(disk["eta"]) if disk["eta"] is not None else "-"
            groups.append([(FINE, (f"{name} {disk['percent']:.1f}%",)), (CONT, ("ETA " + eta,))])
    parts: list[Part] = []
    rows: list[tuple[int, tuple[str, ...]]] = []
    for group in groups:
        if len(rows) + len(group) > 10:
            parts.append(Part(rows, "File integrity progress" if not parts else "File integrity (continued)", cut=0))
            rows = []
        rows.extend(group)
    parts.append(Part(rows, "File integrity progress" if not parts else "File integrity (continued)", cut=0))
    return parts


def tasks_section(data: dict | None, a: Array | None, tz: tzinfo, ignore: list[str],
                  rename: dict[str, str], procs: frozenset[str] | None = frozenset(), shown: int = SHOWN,
                  containers: Sequence[Container] = (), last: dict[str, float] | None = None,
                  required: bool = True, style: taskstyle.Settings | None = None,
                  integrity: dict | None = None, *, scheduled: Sequence[dict[str, str]] = (),
                  activity_known: bool | None = None, mover_elapsed: float | None = None) -> Section:
    now = datetime.now(tz)
    ts = now.timestamp()
    if data is not None and ts - data.get("generated", 0) > STALE:
        data = None
        integrity = None
    known = last or {}
    durations = _last_names(known, rename)
    native_mover = bool(a and a.mover) or bool(procs and {"mover", "move"} & procs)
    op, note = (_op_name(a.parity), _op_note(a.parity)) if a and a.parity.running else ("", "")
    native_eta = bool(op and a and (a.parity.paused or a.parity.eta_s is not None))
    if op and a and a.parity.label == "Parity check" and "Parity check" in known:
        durations[op] = known["Parity check"]
    running = []
    tones: list[tuple[int, ...]] = []
    yellow = colours(data, a, procs, ts, ignore, rename, known, style or taskstyle.Settings(), mover_elapsed)
    tasks = active(data, a, procs, ts, ignore, rename, mover_elapsed)
    if integrity and integrity["disks"]:
        if "bunker" not in (procs or ()):
            tasks.append((None, PROCS["bunker"], FINE))
        if (style or taskstyle.Settings()).yellow(None, durations.get(PROCS["bunker"]), "file_integrity"):
            yellow[PROCS["bunker"]] = WARNING
    for elapsed, name, lv in tasks:
        when = dur(elapsed) if elapsed is not None else "" if activity_known is None else "-"
        running.append((lv, (when, clip(name, 30))))
        tones.append((yellow.get(name, FINE),) * 2)
        if name == op and note:
            running.append((NOTE, ("", note)))
            tones.append(())
        last_s = durations.get(name)
        if name == "Mover" and native_mover:
            native_mover, last_s = False, known.get(tasktimes.MOVER)
        if last_s is not None:
            took = "Last took " + tasktimes.elapsed(last_s)
            left = None if elapsed is None or elapsed < 0 else last_s - elapsed
            if left is not None and left >= 1 and not (name == op and native_eta):
                eta = tasktimes.elapsed(left)
                took += ", ETA " + ("" if eta.startswith(">") else "~") + eta
            running.append((NOTE, ("", took)))
            tones.append(())
    head: list[tuple[int, tuple[str, ...]]] = []
    upcoming = soonest(data, now, ignore, rename, containers, scheduled=scheduled)
    soon = _rows([(t, n, FINE) for t, n in upcoming[:shown]], durations)
    if data is None:
        head.append((WARNING if required else FINE, ("needs the shazzzbot helper",)))
    if activity_known is None:
        activity_known = procs is not None and (a is None or a.parity.running is not None)
    return Section("tasks", "Tasks", [
        Part(head, cut=None),
        Part(running, "Running (elapsed)", "rl", cut=1, colours=tones) if running
        else Part([(FINE, ("idle" if activity_known else "-",))], "Running (elapsed)", cut=None),
        *_integrity_parts(integrity),
        Part(soon, "Upcoming (starts in)", "rll", cut=1) if soon
        else Part([(FINE, ("none",))], "Upcoming (starts in)", cut=None)],
                   issues=[(lv, " ".join(cells).strip()) for lv, cells in head + running if lv > FINE])


def running(data: dict | None, a: Array | None, procs: frozenset[str] | None, ts: float, ignore: list[str],
            rename: dict[str, str]) -> dict[str, frozenset[str] | None]:
    """Shown running task names per source, or None for a source that could not be read."""
    def shown(names: Iterable[str]) -> frozenset[str]:
        return frozenset(display(n, rename) for n in names if _shown(n, ignore, rename))
    fresh = data is not None and ts - data.get("generated", 0) <= STALE
    array = None if a is None or a.parity.running is None else shown(
        [a.parity.label] * a.parity.running + ["Mover"] * bool(a.mover))
    return {"array": array,
            "procs": None if procs is None else shown(n for p, n in PROCS.items() if p in procs and n != "Mover"),
            "helper": shown(data.get("running", {})) if data is not None and fresh else None}
