from types import SimpleNamespace

import pytest

from shazzzbot import host
from shazzzbot.helper.auth import canonical
from shazzzbot.helper.platforms import telemetry
from tests.test_host import CID, PROCS, _stat, _tree


def _reader(root):
    return telemetry.Reader(str(root / "proc"), str(root / "sys"))


def test_complete_reader_reports_raw_counters_and_classified_owners(tmp_path):
    _tree(tmp_path, [0] * 8, 1024, 7)
    scrub = tmp_path / "proc/500"
    scrub.mkdir()
    (scrub / "stat").write_text(_stat("500", "btrfs", 93, 2))
    (scrub / "cgroup").write_text("0::/\n")
    (scrub / "cmdline").write_text("/usr/bin/btrfs\0scrub\0start\0/mnt/private\0")
    iface = tmp_path / "sys/class/net/br0"
    iface.mkdir(parents=True)
    (iface / "speed").write_text("2500\n")
    hwmon = tmp_path / "sys/class/hwmon/hwmon0"
    hwmon.mkdir(parents=True)
    (hwmon / "name").write_text("coretemp\n")
    (hwmon / "temp1_input").write_text("50250\n")
    reader = _reader(tmp_path)
    sample = reader.sample()
    by_pid = {row[0]: row[1:] for row in sample["procs"]}
    assert len(by_pid) == len(PROCS) + 1
    assert by_pid["100"][1] == "ct:" + CID
    assert by_pid["200"][1] == "vm:Win-11"
    assert by_pid["360"][1] == "lxc:pihole"
    assert by_pid["350"][1] == "*Parity/array I/O"
    assert by_pid["500"] == ("7", "btrfs scrub", 93, 2 * host._PAGE)
    assert {k: v for k, v in sample.items() if k != "procs"} == {
        "cpu": [[0] * 8] * 3, "disks": {"sda": (100, 200, 500)},
        "net": (1024, 1024), "iface": "br0", "net_speed": 2500,
        "mem_kb": (2048, 1024), "load": (1.0, 2.0, 3.0), "uptime": 90061.5, "temp_c": 50.25,
    }
    (tmp_path / "proc/200/cgroup").unlink()
    assert "vm:Win-11" in [row[2] for row in reader.sample()["procs"]]
    (tmp_path / "proc/200/stat").write_text(_stat("200", "new-proc", 3, 1).replace(" 7 ", " 8 "))
    assert "new-proc" in [row[2] for row in reader.sample()["procs"]]
    payload = canonical({"telemetry": telemetry.wire_sample(reader)})
    assert b"btrfs scrub" in payload
    assert b"/mnt/private" not in payload and b"/usr/bin/btrfs" not in payload


def test_wire_telemetry_fits_4096_processes_with_300_owners(tmp_path):
    _tree(tmp_path, [0] * 8, 1024, 0)
    for pid in range(1, 4097):
        index = (pid - 1) % 300
        proc = tmp_path / "proc" / str(pid)
        proc.mkdir(exist_ok=True)
        (proc / "stat").write_text(_stat(str(pid), f"worker-{index}", 500000 + pid * 10, 1024 + pid))
        cgroup = f"/docker/{index + 1:064x}" if index < 60 else "/"
        (proc / "cgroup").write_text("0::" + cgroup + "\n")
    reader = _reader(tmp_path)
    assert len(reader.sample()["procs"]) == 4096
    wire = telemetry.wire_sample(reader)
    owners = {name: (ticks, rss, count) for name, ticks, rss, count in wire["owners"]}
    assert wire["procs_total"] == sum(count for _, _, count in owners.values()) == 4096
    assert len(owners) == 300 and sum(name.startswith("ct:") for name in owners) == 60
    worker_pids = range(300, 4097, 300)
    assert owners["worker-299"] == (
        sum(500000 + pid * 10 for pid in worker_pids),
        sum(1024 + pid for pid in worker_pids) * host._PAGE,
        len(worker_pids),
    )
    assert "procs" not in wire and "truncated" not in wire
    size = len(canonical({"telemetry": wire}))
    print(f"4096 processes across 300 owners: {size} bytes")
    assert size < 65536 * 3 // 4


def test_wire_caps_owners_devices_cpu_and_labels_without_changing_reader(tmp_path, monkeypatch):
    _tree(tmp_path, [0] * 8, 1024, 0)
    reader = _reader(tmp_path)
    sample = reader.sample()
    sample["procs"] = [(str(i), "7", f"worker-{i:04}", i, 0) for i in range(1025)]
    sample["procs"].append(("2000", "7", "x" * 90, 99999, 42))
    sample["disks"] = {f"nvme{i}n1": (0, 0, 0) for i in range(65)}
    sample["cpu"] = [[0] * 8] * 258
    sample["iface"] = "i" * 45
    monkeypatch.setattr(reader, "_sample", lambda: sample)
    wire = telemetry.wire_sample(reader)
    assert wire["truncated"] is True
    assert wire["procs_total"] == 1026 and len(wire["owners"]) == 1024
    assert wire["owners"][0] == ["x" * 80, 99999, 42, 1]
    assert wire["owners"][-1] == ["worker-0002", 2, 0, 1]
    assert len(wire["disks"]) == 64 and len(wire["cpu"]) == 257 and wire["iface"] == "i" * 40
    assert len(reader.sample()["procs"]) == 1026


def test_host_normalizes_process_ticks_using_the_sampled_cores(tmp_path, monkeypatch):
    _tree(tmp_path, [0] * 8, 0, 0)
    file_host = host.Host(str(tmp_path))
    clock = iter([0, 0, 0, 1, 1, 1])
    monkeypatch.setattr(host, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(host.os, "cpu_count", lambda: 20)
    file_host.poll()
    _tree(tmp_path, [1] * 8, 0, host._TICK)
    snapshot = file_host.poll({CID: "plex"})
    assert snapshot.apps_cpu["plex"] == 250.0


def test_an_incomplete_reader_sample_is_refused_not_sent():
    for failure in (IndexError("cpu"), KeyError("mem")):
        def broken(failure=failure):
            raise failure
        with pytest.raises(ValueError, match="incomplete telemetry sample"):
            telemetry.wire_sample(SimpleNamespace(sample=broken))
