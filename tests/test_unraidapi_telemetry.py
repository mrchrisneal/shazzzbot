import json
from dataclasses import asdict, replace

import pytest

from shazzzbot import host
from shazzzbot.helper.auth import canonical
from shazzzbot.helper.platforms import telemetry
from shazzzbot.unraidapi_models import Info, Metrics, Network, SnapshotBuilder, parse_telemetry
from tests.test_host import CID, _tree


def wire():
    return json.loads(canonical({
        "cpu": [[100] * 8, [50] * 8, [50] * 8], "disks": {"sda": [5, 6, 100], "sdb": [9, 8, 150]},
        "net": [2**63, 100], "iface": "br0", "net_speed": 2500,
        "owners": [["ct:" + CID, 200, 2**20, 2], ["plex", 100, 3 * 2**20, 1],
                   ["vm:Win-11", 50, 4 * 2**20, 1], ["lxc:local", 25, 2**20, 1],
                   ["*Parity/array I/O", 10, 0, 1], ["bunker", 9, 0, 1]],
        "procs_total": 7, "mem_kb": [8192, 2048], "load": [0.5, 1, 2],
        "uptime": 123.5, "temp_c": 50.25,
    }))


def test_real_kernel_fixture_uses_the_same_helper_wire_shape(tmp_path):
    _tree(tmp_path, [100] * 8, 1024, 7)
    reader = telemetry.Reader(str(tmp_path / "proc"), str(tmp_path / "sys"))
    raw = json.loads(canonical(telemetry.wire_sample(reader)))
    reading = parse_telemetry(raw)
    assert reading.cpu == ((100,) * 8,) * 3
    assert reading.net == (1024, 1024) and reading.iface == "br0"
    assert reading.disks == {"sda": (100, 200, 500)}
    assert reading.owners_complete and reading.owners["ct:" + CID][2] == 2


@pytest.mark.parametrize(("field", "value"), [
    ("cpu", []), ("cpu", [[0] * 7]), ("cpu", [[False] * 8]), ("cpu", [[0] * 8] * 258),
    ("disks", {"sda1": [0, 0, 0]}), ("disks", {"sda": [0, 0]}),
    ("disks", {f"nvme{i}n1": [0, 0, 0] for i in range(65)}),
    ("net", [2**64, 0]), ("net", ["1", 0]), ("iface", "br0\n"), ("iface", "a" * 41),
    ("net_speed", 0), ("owners", [["a", 1, 1, 1]] * 1025),
    ("owners", [["a", 1, 1, 1]] * 2), ("owners", [["a", 0, 0, 0]]),
    ("owners", [["ct:short", 0, 0, 1]]), ("owners", [["vm:", 0, 0, 1]]),
    ("owners", [["bad\n", 0, 0, 1]]), ("procs_total", 6), ("procs_total", 8),
    ("mem_kb", [0, 0]), ("mem_kb", [1, 2]), ("load", [0, float("nan"), 0]),
    ("uptime", -1), ("temp_c", True), ("temp_c", float("inf")),
    ("truncated", False), ("unexpected", True),
])
def test_malformed_wire_is_rejected(field, value):
    with pytest.raises(ValueError):
        parse_telemetry({**wire(), field: value})


def test_api_only_maps_fresh_exact_network_samples_and_preserves_absence():
    speed = 2500
    info = Info("server", None, None, 123.5, "eth0", speed)
    metrics = Metrics(0, (0, 55), 2**63 + 101, 2**63 + 100)
    nic = Network("eth0", 2**63 + 5, 0, 125_000, 0, 370)
    other = replace(nic, name="eth1", rx_bytes=0)
    builder = SnapshotBuilder()
    sample = builder.from_api(info, metrics, (other, nic), now=400)
    assert sample.uptime_s == 276
    assert sample.cpu_pct == 0 and sample.cpu_cores == [0, 55]
    assert sample.ram_used_mb == 1 / 2**20
    assert sample.net_rx_bytes == 2**63 + 5 and sample.net_tx_bytes == 0
    assert sample.net_rx_mbps == 1 and sample.net_tx_mbps == 0 and sample.net_speed_mbps == speed
    assert all(getattr(sample, field) is None for field in (
        "iowait_pct", "load", "temp_c", "disk_read_mbs", "disk_write_mbs", "disk_util_pct", "disk_io",
        "disk_io_unmeasured", "apps_cpu", "apps_ram", "top_cpu", "top_ram", "grouped_apps", "procs", "app_instances",
    ))
    for absent in (None, (other,), (nic, nic), (replace(nic, updated=369.99),), (replace(nic, updated=406),)):
        sample = builder.from_api(info, metrics, absent, now=400)
        assert all(getattr(sample, field) is None for field in (
            "net_rx_bytes", "net_tx_bytes", "net_rx_mbps", "net_tx_mbps", "net_speed_mbps"))
    assert builder.from_api(None, None, None, now=400) == host.Snapshot.unavailable()


def test_telemetry_delta_units_groups_by_owner_before_display_and_keeps_exact_vm():
    reading = parse_telemetry(wire())
    builder = SnapshotBuilder()
    names = {CID: "plex"}
    sample = builder.from_telemetry(reading, names, stamp=10)
    assert sample.ram_pct == 75 and sample.ram_total_mb == 8
    assert sample.load == (0.5, 1, 2) and sample.uptime_s == 123 and sample.temp_c == 50.25
    assert sample.net_rx_bytes == 2**63 and sample.net_speed_mbps == 2500
    assert sample.cpu_pct is sample.disk_io is sample.net_rx_mbps is sample.top_cpu is None
    assert sample.apps_ram == {"plex": 4, "VM: Win-11": 4, "LXC: local": 1, "*Parity/array I/O": 0, "bunker": 0}
    assert sample.app_instances is None and sample.procs == {"plex", "*Parity/array I/O", "bunker"}
    assert sample.grouped_apps == {"plex", "VM: Win-11", "LXC: local", "*Parity/array I/O"}
    rows = tuple(tuple(a + b for a, b in zip(row, (20, 0, 0, 60, 20, 0, 0, 0), strict=True))
                 for row in reading.cpu)
    owners = {**reading.owners, "ct:" + CID: (200 + host._TICK, 2**20, 2), "plex": (0, 2**20, 1),
              "vm:Win-11": (50 + host._TICK * 2, 4 * 2**20, 1)}
    sample = builder.from_telemetry(replace(reading, cpu=rows, uptime=125.5, owners=owners,
                                           disks={"sda": (4101, 8198, 1100), "sdb": (9, 8, 150)},
                                           net=(2**63 + 250_000, 500_100)), names, stamp=12)
    assert sample.cpu_pct == 20 and sample.cpu_cores == [20, 20] and sample.iowait_pct == 20
    assert sample.disk_io == {"sda": (1, 2, 50), "sdb": (0, 0, 0)}
    assert (sample.disk_read_mbs, sample.disk_write_mbs, sample.disk_util_pct) == (1, 2, 50)
    assert (sample.net_rx_mbps, sample.net_tx_mbps) == (1, 2)
    assert sample.apps_cpu["plex"] == 25 and sample.apps_cpu["VM: Win-11"] == 50
    assert sample.top_cpu[:2] == [("VM: Win-11", 50), ("plex", 25)] and sample.app_instances is None


@pytest.mark.parametrize("gap", ["failed", "stale", "reboot", "same-timestamp"])
def test_interrupted_counter_baselines_return_no_rates(gap):
    reading = parse_telemetry(wire())
    builder = SnapshotBuilder()
    builder.from_telemetry(reading, stamp=10)
    if gap == "failed":
        assert all(value is None for value in asdict(builder.from_telemetry(None, stamp=11)).values())
    uptime = 1 if gap == "reboot" else 125.5
    delta = replace(reading, uptime=uptime, net=(2**63 + 500, 200))
    after = builder.from_telemetry(delta, stamp={"stale": 35.01, "same-timestamp": 10}.get(gap, 12))
    assert after.cpu_pct is after.disk_io is after.net_rx_mbps is after.apps_cpu is None
    assert after.net_rx_bytes == 2**63 + 500


def test_resets_and_new_devices_preserve_known_rates_and_leave_totals_unknown():
    reading = parse_telemetry(wire())
    builder = SnapshotBuilder()
    builder.from_telemetry(reading, stamp=10)
    sample = builder.from_telemetry(replace(reading, uptime=124.5, cpu=((0,) * 8,) + reading.cpu[1:],
                                           disks={"sda": (1, 6, 100), "sdb": (9, 8, 150), "sdc": (0, 0, 0)},
                                           net=(0, 125_100)), stamp=11)
    assert sample.cpu_pct is None
    assert sample.disk_io_unmeasured == ["sda", "sdc"] and sample.disk_io == {"sdb": (0, 0, 0)}
    assert sample.disk_read_mbs is sample.disk_write_mbs is sample.disk_util_pct is None
    assert sample.net_rx_mbps is None and sample.net_tx_mbps == 1
    changed = builder.from_telemetry(replace(reading, iface="br1", uptime=125.5), stamp=12)
    assert changed.net_rx_mbps is changed.net_tx_mbps is None and changed.net_tx_bytes == 100


def test_reads_at_a_truncated_cap_leave_dependent_fields_unknown():
    raw = wire()
    raw.update(cpu=[[100] * 8] * 257, disks={f"nvme{i}n1": [0, 0, 0] for i in range(64)},
               owners=[[f"worker-{i}", 0, 0, 1] for i in range(1024)], procs_total=1025, truncated=True)
    prev = parse_telemetry(raw)
    raw["cpu"] = [[101] * 8] * 257
    now = parse_telemetry(raw)
    builder = SnapshotBuilder()
    builder.from_telemetry(prev, stamp=10)
    sample = builder.from_telemetry(now, stamp=35)
    assert sample.cpu_pct == 75 and sample.cpu_cores is None
    assert len(sample.disk_io) == 64 and sample.disk_io_unmeasured == []
    assert sample.disk_util_pct is sample.disk_read_mbs is sample.disk_write_mbs is None
    assert sample.procs is sample.apps_cpu is sample.apps_ram is sample.grouped_apps is None
    raw["procs_total"] = 1024
    assert parse_telemetry(raw).owners_complete


def test_an_owner_new_since_the_last_sample_has_ram_but_no_cpu_rate():
    reading = parse_telemetry(wire())
    builder = SnapshotBuilder()
    builder.from_telemetry(reading, {CID: "plex"}, stamp=10)
    rows = tuple(tuple(a + b for a, b in zip(row, (20, 0, 0, 60, 20, 0, 0, 0), strict=True))
                 for row in reading.cpu)
    names = {CID: "plex", "b" * 64: "plex"}
    owners = {**reading.owners, "ct:" + "b" * 64: (500, 2**20, 1)}
    grown = replace(reading, cpu=rows, uptime=125.5, owners=owners, procs_total=reading.procs_total + 1)
    sample = builder.from_telemetry(grown, names, stamp=12)
    assert sample.apps_cpu is not None and "plex" not in sample.apps_cpu and "VM: Win-11" in sample.apps_cpu
    assert sample.apps_ram["plex"] == 5
