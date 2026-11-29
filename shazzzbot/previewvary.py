"""New, unique sample data within one demo profile: every metric is re-drawn inside the band its current level sits
in, from the bot's own thresholds, so a "Mostly good" profile stays mostly good. Deterministic per base and step."""
import copy
import json
import math
import random

from . import panel, unraid
from .helper import formats
from .previewdata import FORMAT


def band(key: str, level: int, top: float) -> tuple[float, float]:
    """A value range at level for threshold key, from the bot's own default thresholds."""
    warn, crit = panel.DEFAULT_THRESHOLDS[key]
    if math.isinf(crit):
        level, crit = min(level, 1), top
    return ((warn * .4, warn * .9), (warn, warn + (crit - warn) * .9), (crit, crit + (top - crit) * .9))[level]


class _Draw:
    def __init__(self, seed: str) -> None:
        self.r = random.Random(seed)  # seeded sample data, not security. reviewed 2026-11  # nosec B311

    def level(self, value: float, key: str, top: float) -> float:
        """A new value at value's level; a value at or past top (a worst-case width) stays as it is."""
        if value >= top:
            return value
        lo, hi = band(key, panel.level(value, panel.DEFAULT_THRESHOLDS[key]), top)
        lo, hi = max(lo, 0.0), min(hi, top)
        new = self.r.uniform(lo, hi)
        if abs(new - value) < (hi - lo) * .05:
            new = lo + (new - lo + (hi - lo) / 2) % (hi - lo)
        return new

    def jitter(self, value: float, cap: float = math.inf) -> float:
        return min(cap, value * self.r.uniform(.7, 1.3) + .1)


def vary(snapshot: str, step: int, seed: str = "") -> str:
    """snapshot with every metric re-drawn for step of profile seed; step 0 returns it unchanged."""
    data = formats.load(json.loads(snapshot), "preview snapshot", FORMAT)
    if not step:
        return snapshot
    d = _Draw(f"{seed}:{step}")
    out = copy.deepcopy(data)
    s = out["snap"]
    if s["cpu_pct"] is not None:
        s["cpu_pct"] = d.level(s["cpu_pct"], "resource", 100)
        if s["cpu_cores"] is not None:
            s["cpu_cores"] = [max(0.0, min(100.0, s["cpu_pct"] + d.r.uniform(-15, 15))) for _ in s["cpu_cores"]]
    if s["iowait_pct"] is not None:
        s["iowait_pct"] = d.level(s["iowait_pct"], "iowait", 50)
    total = s["ram_total_mb"]
    if total and s["ram_used_mb"] is not None:
        s["ram_used_mb"] = d.level(s["ram_used_mb"] / total * 100, "resource", 100) * total / 100
    if s["load"] is not None:
        cores = data["cores"]
        core = d.level(s["load"][0] / cores, "load", 2) * cores
        s["load"] = [core, core * .9, core * .8] if core != s["load"][0] else s["load"]
    for key, threshold, ceiling in (("disk_util_pct", "disk_busy", 100), ("temp_c", "temp", 105)):
        if s[key] is not None:
            s[key] = d.level(s[key], threshold, ceiling)
    for key in ("rx", "tx"):
        counter, rate = f"net_{key}_bytes", f"net_{key}_mbps"
        if s[rate] is None:
            continue
        if s[counter] is not None:
            grown = s[counter] + int(max(0, s[rate]) * 1e6 / 8 * 60 * step)
            s[counter] = min(2**64 - 1, grown)
        s[rate] = d.jitter(s[rate], s["net_speed_mbps"] if s["net_speed_mbps"] is not None else math.inf)
    if s["disk_io"] is not None:
        s["disk_io"] = {dev: [d.jitter(rd), d.jitter(wr), busy] for dev, (rd, wr, busy) in s["disk_io"].items()}
        for index, key in enumerate(("disk_read_mbs", "disk_write_mbs")):
            if s[key] is not None:
                s[key] = sum(v[index] for v in s["disk_io"].values())
    for key in ("top_cpu", "top_ram"):
        if s[key] is not None:
            s[key] = sorted(([name, round(d.jitter(v), 1)] for name, v in s[key]), key=lambda x: -x[1])
    if s["uptime_s"] is not None:
        s["uptime_s"] += step * 60
    if out.get("history"):
        last = out["history"][-1]
        ram = s["ram_used_mb"] / total * 100 if total and s["ram_used_mb"] is not None else None
        out["history"][-1] = [last[0], s["cpu_pct"], ram, s["disk_read_mbs"],
                              s["disk_write_mbs"], s["net_rx_mbps"], s["net_tx_mbps"],
                              *(s["cpu_cores"] or ())][:len(last)]
    for disk in (out.get("array") or {}).get("disks", []):
        health = disk["smart"]
        if health is not None:
            for key in ("media",) if health["kind"] else ("realloc", "pend", "unc", "crc"):
                if health.get(key, 0) > 0:
                    health[key] = max(1, health[key] + step)

        threshold_key = unraid.Disk(**disk).temp_key if disk.get("temp") is not None else None
        if threshold_key is not None:
            top = 70 if threshold_key == "hdd_temp" else 90
            disk["temp"] = round(d.level(disk["temp"], threshold_key, top))
    return json.dumps(out)
