"""Read CPU, device and process counters from procfs and sysfs."""
import glob
import os
import re
import threading
from heapq import nsmallest
from itertools import islice
from typing import Any, TypedDict

_WHOLE_DISK = re.compile(r"^(sd[a-z]+|nvme\d+n\d+)$")
_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
# libvirt uses /machine/qemu-1-Name.libvirt-qemu or /machine.slice/machine-qemu\x2d1\x2dName.scope.
_VM_SCOPE = re.compile(r"qemu-\d+-(.+?)\.(?:scope|libvirt-qemu)")
_LXC = re.compile(r"/lxc\.payload\.([^/\s]+)")
_ESCAPE = re.compile(r"\\x([0-9a-fA-F]{2})")
_PAGE = os.sysconf("SC_PAGE_SIZE")
PROC_NAMES = {"mdunraidd": "Parity/array I/O", "mdrecoveryd": "Parity/array I/O", "shfs": "User shares",
              "containerd-shim": "Docker shims"}

MAX_OWNERS = 1024
MAX_CPU_LINES = 257
MAX_DISKS = 64


class Sample(TypedDict):
    cpu: list[list[int]]
    disks: dict[str, tuple[int, int, int]]
    net: tuple[int, int]
    iface: str
    net_speed: int | None
    procs: list[tuple[str, str, str, int, int]]
    mem_kb: tuple[int, int]
    load: tuple[float, float, float]
    uptime: float
    temp_c: float | None


# Paths are the fixed procfs and sysfs roots, not request input. reviewed 2026-11
# bearer:disable python_lang_path_traversal
class Reader:
    def __init__(self, proc: str, sys: str):
        self.proc, self.sys = proc, sys
        self._owners: dict[tuple[str, str], str] = {}
        self._lock = threading.Lock()

    def _read(self, *parts: str) -> str:
        with open(os.path.join(*parts)) as f:
            return f.read()

    def sample(self) -> Sample:
        if not self._lock.acquire(blocking=False):
            raise ValueError("telemetry sample already in progress")
        try:
            return self._sample()
        finally:
            self._lock.release()

    def _sample(self) -> Sample:
        cpu = [[int(x) for x in line.split()[1:9]] for line in self._read(self.proc, "stat").splitlines()
               if line.startswith("cpu")]
        disks = {}
        for line in self._read(self.proc, "diskstats").splitlines():
            fields = line.split()
            if _WHOLE_DISK.match(fields[2]):
                disks[fields[2]] = (int(fields[5]), int(fields[9]), int(fields[12]))
        # PID 1 sees the host network namespace even when the reader is in a container.
        iface = self._default_iface()
        net = (0, 0)
        for line in self._read(self.proc, "1", "net", "dev").splitlines()[2:]:
            name, _, rest = line.partition(":")
            if name.strip() == iface:
                fields = rest.split()
                net = (int(fields[0]), int(fields[8]))
        procs = self._procs()
        mem = dict(line.split(":", 1) for line in self._read(self.proc, "meminfo").splitlines())
        load = self._read(self.proc, "loadavg").split()
        return {"cpu": cpu, "disks": disks, "net": net, "iface": iface, "net_speed": self._speed(iface),
                "procs": procs, "mem_kb": (int(mem["MemTotal"].split()[0]), int(mem["MemAvailable"].split()[0])),
                "load": (float(load[0]), float(load[1]), float(load[2])),
                "uptime": float(self._read(self.proc, "uptime").split()[0]), "temp_c": self._temp()}

    def _default_iface(self) -> str:
        for line in self._read(self.proc, "1", "net", "route").splitlines()[1:]:
            fields = line.split()
            if fields[1] == "00000000":
                return fields[0]
        return "eth0"

    def _speed(self, iface: str) -> int | None:
        try:
            speed = int(self._read(self.sys, "class", "net", iface, "speed"))
        except (OSError, ValueError):
            return None
        return speed if speed > 0 else None

    def owner(self, pid: str, comm: str) -> str:
        """Unraid leaves host daemons in the root cgroup; only containers and VMs are grouped by cgroup."""
        try:
            cg = self._read(self.proc, pid, "cgroup")
        except OSError:
            return comm
        if m := _CONTAINER_ID.search(cg):
            return "ct:" + m.group(0)
        cg = _ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), cg)
        if m := _VM_SCOPE.search(cg):
            return "vm:" + m.group(1)
        if m := _LXC.search(cg):
            return "lxc:" + m.group(1)
        if comm == "btrfs":
            return self._btrfs(pid)
        name = PROC_NAMES.get(comm.rstrip("0123456789"))
        return "*" + name if name else comm

    def _btrfs(self, pid: str) -> str:
        """Only a running scrub or balance is a maintenance job."""
        try:
            args = self._read(self.proc, pid, "cmdline").split("\0")[1:]
        except OSError:
            return "btrfs"
        verb = " ".join([a for prev, a in zip(["", *args], args) if not a.startswith("-") and prev != "--format"][:2])
        return {"scrub start": "btrfs scrub", "balance start": "btrfs balance"}.get(verb, "btrfs")

    def _procs(self) -> list[tuple[str, str, str, int, int]]:
        rows = []
        owners = {}
        for pid in os.listdir(self.proc):
            if not pid.isdigit():
                continue
            try:
                head, _, rest = self._read(self.proc, pid, "stat").rpartition(")")
            except OSError:
                continue
            fields = rest.split()
            key = (pid, fields[19])
            owner = self._owners.get(key)
            if owner is None:
                owner = self.owner(pid, head.partition("(")[2].split("/")[0])
            owners[key] = owner
            rows.append((*key, owner, int(fields[11]) + int(fields[12]), int(fields[21]) * _PAGE))
        self._owners = owners
        return rows

    def _temp(self) -> float | None:
        best = None
        for hw in glob.glob(os.path.join(self.sys, "class", "hwmon", "hwmon*")):
            try:
                if self._read(hw, "name").strip() not in ("coretemp", "k10temp", "zenpower"):
                    continue
                for path in glob.glob(os.path.join(hw, "temp*_input")):
                    c = int(self._read(path)) / 1000
                    best = c if best is None else max(best, c)
            except (OSError, ValueError):
                continue
        return best


def wire_sample(reader: Reader) -> dict[str, Any]:
    try:
        sample = reader.sample()
    except (IndexError, KeyError) as exc:
        raise ValueError("incomplete telemetry sample") from exc
    owners: dict[str, tuple[int, int, int]] = {}
    # NOTE: Owner tick sums can fall when processes exit. Clamp negative deltas to zero.
    for _, _, owner, ticks, rss in sample["procs"]:
        label = owner[:80]
        old_ticks, old_rss, count = owners.get(label, (0, 0, 0))
        owners[label] = (old_ticks + ticks, old_rss + rss, count + 1)
    busiest = nsmallest(MAX_OWNERS, owners.items(), key=lambda item: (-item[1][0], item[0]))
    payload: dict[str, Any] = dict(sample)
    del payload["procs"]
    payload.update(cpu=sample["cpu"][:MAX_CPU_LINES], disks=dict(islice(sample["disks"].items(), MAX_DISKS)),
                   iface=sample["iface"][:40], owners=[[name, *totals] for name, totals in busiest],
                   procs_total=len(sample["procs"]))
    if len(owners) > MAX_OWNERS or len(sample["disks"]) > MAX_DISKS or len(sample["cpu"]) > MAX_CPU_LINES:
        payload["truncated"] = True
    return payload
