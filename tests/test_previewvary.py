import json
from dataclasses import asdict
from pathlib import Path

from shazzzbot import panel, previewvary, unraid
from shazzzbot.host import Snapshot

ROOT = Path(__file__).resolve().parent.parent
FIELDS = (("cpu_pct", "resource"), ("iowait_pct", "iowait"), ("disk_util_pct", "disk_busy"), ("temp_c", "temp"))


def test_missing_snapshot_fields_and_recent_history_stay_null_in_live_variations():
    base = json.loads((ROOT / "docs/demo/snapshots.json").read_text())["sets"]["helper"][0]
    base["host_source"] = "api"
    base["events"].update(enabled=True, archive_available=False)
    sample = asdict(Snapshot.unavailable())
    sample["net_rx_bytes"] = 42
    sample["disk_io"] = {"sda": [1, 2, 0]}
    base["snap"] = sample
    base["array"]["disks"][0]["rotational"] = None
    out = json.loads(previewvary.vary(json.dumps(base), 1, "api"))
    assert out["host_source"] == "api" and out["events"]["archive_available"] is False
    assert all(out["snap"][key] is None for key, value in sample.items() if value is None)
    assert out["snap"]["disk_io"]["sda"][0] > 0
    assert out["snap"]["net_rx_bytes"] == 42
    assert out["history"][-1][1:] == [None] * 6


def levels(data: dict) -> list[int]:
    s = data["snap"]
    th = panel.DEFAULT_THRESHOLDS
    out = [panel.level(s[k], th[key]) for k, key in FIELDS]
    out.append(panel.level(s["ram_used_mb"] / s["ram_total_mb"] * 100, th["resource"]))
    out.append(panel.level(s["load"][0] / data["cores"], th["load"]))
    for d in data["array"]["disks"]:
        out.append(panel.level(d["temp"], th[unraid.temp_key(d["device"], d["rotational"])]))
    return out


def test_each_step_stays_in_its_profile_bands_changes_every_metric_and_repeats_exactly():
    names = json.loads((ROOT / "docs" / "demo" / "snapshots.json").read_text())["names"]
    data = json.loads((ROOT / "docs" / "demo" / "snapshots.json").read_text())
    snaps = data["sets"]["helper"]
    for i, base in enumerate(snaps):
        profile = i // data["steps"]
        if names[profile] == "Max width":
            continue
        text = json.dumps(base)
        assert previewvary.vary(text, 0, "p") == text
        prev = base
        for step in range(1, 5):
            out = json.loads(previewvary.vary(text, step, f"helper:{i}"))
            assert levels(out) == levels(base), (names[profile], step)
            for k, _ in FIELDS:
                assert out["snap"][k] != prev["snap"][k], (names[profile], step, k)
            assert out["snap"]["ram_used_mb"] != prev["snap"]["ram_used_mb"]
            assert out["snap"]["top_cpu"] != prev["snap"]["top_cpu"]
            assert out["history"][-1] != prev["history"][-1]
            assert previewvary.vary(text, step, f"helper:{i}") == json.dumps(out)
            prev = out


def test_worst_case_widths_survive_variety():
    snaps = json.loads((ROOT / "docs" / "demo" / "snapshots.json").read_text())
    for step in range(snaps["steps"]):
        base = snaps["sets"]["helper"][snaps["names"].index("Max width") * snaps["steps"] + step]
        out = json.loads(previewvary.vary(json.dumps(base), 3, "w"))
        for k in ("cpu_pct", "temp_c", "iowait_pct", "disk_util_pct"):
            assert out["snap"][k] == base["snap"][k]


def test_first_live_variation_continues_from_the_last_prebuilt_step():
    data = json.loads((ROOT / "docs/demo/snapshots.json").read_text())
    for snapshots in data["sets"].values():
        for profile in range(len(data["names"])):
            group = snapshots[profile * data["steps"]:(profile + 1) * data["steps"]]
            base = group[-1]
            varied = json.loads(previewvary.vary(json.dumps(base), 1, f"p:{profile}"))
            for key in ("net_rx_bytes", "net_tx_bytes"):
                assert varied["snap"][key] >= base["snap"][key]
            assert varied["snap"]["uptime_s"] == base["snap"]["uptime_s"] + 60


def test_prebuilt_steps_keep_the_profile_levels_ups_and_parity_state():
    data = json.loads((ROOT / "docs/demo/snapshots.json").read_text())
    for snapshots in data["sets"].values():
        for profile, name in enumerate(data["names"]):
            group = snapshots[profile * data["steps"]:(profile + 1) * data["steps"]]
            base = group[0]
            for snap in group[1:]:
                assert levels(snap) == levels(base), name
                assert snap["ups"] == base["ups"], name
                for key in ("action", "running", "paused", "correcting", "last_exit", "last_errors"):
                    assert snap["array"]["parity"][key] == base["array"]["parity"][key], (name, key)


def test_fresh_history_and_unknown_disk_temperature_stay_absent_while_metrics_vary():
    snapshots = json.loads((ROOT / "docs/demo/snapshots.json").read_text())
    base = snapshots["sets"]["helper"][0]
    base["history"] = []
    base["array"]["disks"][0]["temp"] = None
    snapshot = json.dumps(base)
    varied = previewvary.vary(snapshot, 1, "fresh")
    out = json.loads(varied)
    assert out["history"] == []
    assert out["array"]["disks"][0]["temp"] is None
    assert out["array"]["disks"][0]["name"] == base["array"]["disks"][0]["name"]
    assert out["snap"]["cpu_pct"] != base["snap"]["cpu_pct"]
    assert out["snap"]["uptime_s"] == base["snap"]["uptime_s"] + 60
    assert json.loads(snapshot) == base
    assert previewvary.vary(snapshot, 1, "fresh") == varied


def test_network_totals_only_grow_with_each_step_and_stop_at_the_counter_limit():
    base = json.loads((ROOT / "docs" / "demo" / "snapshots.json").read_text())["sets"]["helper"][0]
    totals = [json.loads(previewvary.vary(json.dumps(base), step, "p"))["snap"] for step in range(4)]
    for key in ("net_rx_bytes", "net_tx_bytes"):
        values = [s[key] for s in totals]
        assert values[0] == base["snap"][key] and values == sorted(set(values))
        assert values[1] - values[0] == int(base["snap"][key.replace("bytes", "mbps")] * 1e6 / 8 * 60)
    base["snap"]["net_tx_mbps"] = -5.0
    varied = json.loads(previewvary.vary(json.dumps(base), 3, "p"))
    assert varied["snap"]["net_tx_bytes"] == base["snap"]["net_tx_bytes"]
    base["snap"]["net_rx_bytes"] = 2**64 - 1
    assert json.loads(previewvary.vary(json.dumps(base), 3, "p"))["snap"]["net_rx_bytes"] == 2**64 - 1


def test_smart_variety_keeps_zeroes_neutral_and_varies_only_existing_nonzero_counters():
    data = json.loads((ROOT / "docs/demo/snapshots.json").read_text())["sets"]["helper"][0]
    disks = data["array"]["disks"]
    disks[0]["smart"] = {"kind": 0, "realloc": 0, "pend": 1, "unc": 0, "crc": 8}
    disks[1]["smart"] = None
    varied = json.loads(previewvary.vary(json.dumps(data), 2))["array"]["disks"]
    assert varied[0]["smart"] == {"kind": 0, "realloc": 0, "pend": 3, "unc": 0, "crc": 10}
    assert varied[1]["smart"] is None
    assert varied[0]["pool"] == disks[0]["pool"]


def test_partial_samples_vary_only_the_fields_they_carry():
    base = json.loads((ROOT / "docs/demo/snapshots.json").read_text())["sets"]["helper"][0]
    sample = asdict(Snapshot.unavailable())
    sample.update(cpu_pct=40.0, net_rx_mbps=5.0, net_speed_mbps=1000.0, disk_io={"sda": [1.0, 2.0, 0]})
    base["snap"] = sample
    out = json.loads(previewvary.vary(json.dumps(base), 1, "partial"))["snap"]
    assert out["cpu_pct"] not in (None, 40.0) and out["cpu_cores"] is None
    assert out["net_rx_mbps"] not in (None, 5.0) and out["net_rx_bytes"] is None
    read, write, _ = out["disk_io"]["sda"]
    assert isinstance(read, float) and isinstance(write, float) and read != 1.0 and write != 2.0
    assert out["disk_read_mbs"] is None
    base["snap"] = {**sample, "disk_io": None}
    varied = json.loads(previewvary.vary(json.dumps(base), 1, "partial"))
    assert varied["snap"]["disk_io"] is None and out["disk_write_mbs"] is None
