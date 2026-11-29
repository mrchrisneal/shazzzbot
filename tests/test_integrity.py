import json
import os
import zipfile
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from shazzzbot import helperclient
from shazzzbot.helper.files import trusted_open
from shazzzbot.helper.platforms import integrity as I
from shazzzbot.helper.platforms.tasks import TOTAL_LIMIT, CollectionLimit, Collector


@pytest.fixture
def sources(tmp_path, monkeypatch):
    proc, monitors = tmp_path / "proc", tmp_path / "monitors"
    proc.mkdir()
    monitors.mkdir(mode=0o1777)
    monitors.chmod(0o1777)
    (proc / "uptime").write_text("1000 0\n")
    monkeypatch.setattr(I.time, "time", lambda: 2000)
    return Collector({"proc": proc, "integrity": monitors}, strict=True)


def process(reader, disk="disk1", pid=100, started=100, flags="-V", comm="bunker"):
    folder = reader.paths["proc"] / str(pid)
    folder.mkdir()
    fields = ["S", *(["0"] * 18), str(int(started * os.sysconf("SC_CLK_TCK")))]
    (folder / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n")
    (folder / "cmdline").write_bytes(b"\0".join(s.encode() for s in ("/bin/bash", I.BUNKER, flags,
                                                                    "/mnt/" + disk)) + b"\0")
    return folder


def monitor(reader, name, text="25.5%#<span>private task</span>#[ETA: 01:02:03]", at=1100):
    path = reader.paths["integrity"] / name
    path.write_text(text)
    os.utime(path, (at, at))
    return path


def test_verify_process_and_five_second_boundary_include_early_finishers_not_old_runs(sources):
    process(sources)
    monitor(sources, "disk1.tmp")
    monitor(sources, "disk2.tmp.end", "100%#<span>Verify</span> Finished - private data\nprivate mismatch", 1095)
    monitor(sources, "disk3.tmp.end", "100%#Finished", 1094.999)
    data = I.collect(sources)
    assert data == {"complete": True, "disks": [
        {"disk": "disk1", "state": "running", "percent": 25.5, "eta": 3723},
        {"disk": "disk2", "state": "done", "percent": 100, "eta": None}]}
    assert "private" not in json.dumps(data) and "span" not in json.dumps(data)
    (sources.paths["integrity"] / "disk1.tmp").unlink()
    assert I.collect(sources) == {"complete": False, "disks": []}


def test_finished_records_can_be_hours_apart_and_manual_checks_join_the_count(sources, monkeypatch):
    monkeypatch.setattr(I.time, "time", lambda: 20000)
    (sources.paths["proc"] / "uptime").write_text("19000 0\n")
    process(sources)
    process(sources, "disk4", 101, started=18000)
    monitor(sources, "disk1.tmp", "99.9%#Verify#")
    monitor(sources, "disk4.tmp", "10.0%#Verify#[ETA: 123:45:06]", at=19000)
    monitor(sources, "disk2.tmp.end", "100%#Finished", at=1098)
    monitor(sources, "disk3.tmp.end", "100%#Finished", at=18000)
    data = I.collect(sources)
    assert data["complete"] and [d["disk"] for d in data["disks"]] == ["disk1", "disk4", "disk2", "disk3"]
    assert data["disks"][0]["eta"] is None and data["disks"][1]["eta"] == 445506


def test_a_bad_running_record_does_not_hide_valid_finished_disk_progress(sources):
    process(sources)
    monitor(sources, "disk1.tmp", "private malformed record")
    monitor(sources, "disk2.tmp.end", "100%#Finished")
    data = I.collect(sources)
    assert data == {"complete": False, "disks": [
        {"disk": "disk2", "state": "done", "percent": 100, "eta": None}]}
    assert helperclient.integrity_data(data) == data


@pytest.mark.parametrize("flags,comm", [("-a", "bunker"), ("-V", "unrelated")])
def test_only_live_verify_bunkers_admit_running_records(sources, flags, comm):
    process(sources, flags=flags, comm=comm)
    monitor(sources, "disk1.tmp")
    monitor(sources, "disk2.tmp.end", "100%#Finished")
    assert I.collect(sources) == {"complete": True, "disks": []}


@pytest.mark.parametrize("bad", ["symlink", "fifo", "mode", "long", "percent", "eta", "done"])
def test_bad_entries_are_skipped_without_losing_good_progress(sources, bad):
    process(sources)
    monitor(sources, "disk1.tmp")
    path = sources.paths["integrity"] / "disk2.tmp.end"
    if bad == "symlink":
        path.symlink_to(monitor(sources, "other", "100%#private"))
    elif bad == "fifo":
        os.mkfifo(path)
    else:
        text = {"mode": "100%#Finished", "long": "100%#" + "x" * I.LIMIT,
                "percent": "101%#Finished", "eta": "100%#Verify#[ETA: 00:99:00]", "done": "99.9%#Finished"}[bad]
        monitor(sources, path.name, text)
        if bad == "mode":
            path.chmod(0o666)
    data = I.collect(sources)
    assert not data["complete"] and [d["disk"] for d in data["disks"]] == ["disk1"]


def test_first_line_reader_accepts_short_eof_and_ignores_large_mismatch_tails(sources, monkeypatch):
    process(sources)
    path = monitor(sources, "disk1.tmp", "25%#Verify#\n" + "private mismatch\n" * 100000)
    inode = path.stat().st_ino
    read = I.os.read
    used = 0
    def bounded(fd, size):
        nonlocal used
        if os.fstat(fd).st_ino == inode:
            used += size
        return read(fd, size)
    monkeypatch.setattr(I.os, "read", bounded)
    assert I.collect(sources)["disks"][0]["percent"] == 25 and used == I.LIMIT + 1
    for size, valid in ((I.LIMIT, True), (I.LIMIT + 1, False)):
        monitor(sources, "disk1.tmp", "25%#" + "x" * (size - 4))
        assert bool(I.collect(sources)["disks"]) is valid


def test_sticky_endpoint_is_scoped_and_never_allows_writable_entries(sources):
    root = sources.paths["integrity"]
    with pytest.raises(ValueError), trusted_open(root, directory=True):
        pass
    with trusted_open(root, directory=True, sticky_root=True):
        pass
    with pytest.raises(ValueError), trusted_open(root, ("nested", "entry"), sticky_root=True):
        pass
    root.chmod(0o1770)
    assert I.collect(sources)["complete"]
    process(sources)
    assert not I.collect(sources)["complete"]


def test_directory_work_is_bounded_and_a_large_directory_marks_partial(sources, monkeypatch):
    process(sources)
    monitor(sources, "disk1.tmp")
    for i in range(1100):
        (sources.paths["integrity"] / f"unrelated-{i}").touch()
    scan = I.os.scandir
    counts = []
    @contextmanager
    def bounded(fd):
        counts.append(0)
        index = len(counts) - 1
        with scan(fd) as entries:
            def names():
                for entry in entries:
                    counts[index] += 1
                    yield entry
            yield names()
    monkeypatch.setattr(I.os, "scandir", bounded)
    assert not I.collect(sources)["complete"] and max(counts) == I.ENTRIES


def test_forty_disk_cap_and_stale_finished_files_do_not_consume_it(sources):
    process(sources)
    monitor(sources, "disk1.tmp")
    for i in range(2, 90):
        monitor(sources, f"disk{i}.tmp.end", "100%#Finished", at=1094)
    assert I.collect(sources)["complete"]
    for i in range(2, 43):
        monitor(sources, f"disk{i}.tmp.end", "100%#Finished")
    data = I.collect(sources)
    assert len(data["disks"]) == 40 and not data["complete"]


@pytest.mark.parametrize("field,value", [("complete", 1), ("disks", {}), ("disks", [{}]),
    ("disks", [{"disk": "disk1", "state": "running", "percent": True, "eta": None}]),
    ("disks", [{"disk": "disk1", "state": "running", "percent": float("nan"), "eta": None}]),
    ("disks", [{"disk": "disk1", "state": "done", "percent": 99, "eta": None}]),
    ("disks", [{"disk": "../private", "state": "running", "percent": 1, "eta": None}]),
    ("disks", [{"disk": "disk1", "state": "running", "percent": 1, "eta": True}]),
    ("disks", [{"disk": "disk1", "state": "running", "percent": 1, "eta": 36000000}])])
def test_client_requires_bounded_numeric_progress(field, value):
    with pytest.raises(helperclient.Error, match="invalid integrity"):
        helperclient.integrity_data({"complete": True, "disks": [], field: value})


def test_reader_budget_failure_and_invalid_entry_never_fail_other_task_sources(sources, tmp_path):
    from shazzzbot.helper.platforms.tasks import TOTAL_LIMIT
    from tests.test_helper_support import source_paths

    process(sources)
    monitor(sources, "disk1.tmp")
    sources.used = TOTAL_LIMIT
    assert I.collect(sources) == {"complete": False, "disks": []}
    paths = source_paths(tmp_path / "tasks") | sources.paths
    monitor(sources, "disk2.tmp.end", "private malformed content")
    result = Collector(paths, strict=True).collect()
    assert result["jobs"] == [] and not result["integrity"]["complete"]
    assert result["integrity"]["disks"][0]["disk"] == "disk1"
    assert "private" not in json.dumps(result)


def test_pid_reuse_during_discovery_marks_progress_incomplete(sources, monkeypatch):
    process(sources)
    monitor(sources, "disk1.tmp")
    first = I._first
    calls = 0
    def replaced(reader, *parts, **kwargs):
        nonlocal calls
        value = first(reader, *parts, **kwargs)
        if parts[-1] == "stat":
            calls += 1
            if calls == 2:
                return b"100 (bunker) S " + b"0 " * 18 + b"1", 0
        return value
    monkeypatch.setattr(I, "_first", replaced)
    assert I.collect(sources) == {"complete": False, "disks": []}


def test_a_process_disappearing_during_discovery_marks_the_snapshot_partial(sources):
    process(sources)
    (sources.paths["proc"] / "101").mkdir()
    monitor(sources, "disk1.tmp")
    result = I.collect(sources)
    assert not result["complete"] and result["disks"][0]["disk"] == "disk1"


def test_real_helper_build_contains_the_new_reader(tmp_path):
    from tools.build_helper import build

    archive = tmp_path / "helper.pyz"
    build(archive)
    with zipfile.ZipFile(archive) as contents:
        assert contents.read("helper/platforms/integrity.py")


def test_tasks_payload_requires_integrity_and_rejects_duplicate_disks():
    from tests.test_helperclient import snapshot

    value = snapshot()
    del value["integrity"]
    with pytest.raises(helperclient.Error, match="invalid tasks"):
        helperclient.tasks_data(value)
    disk = {"disk": "disk1", "state": "running", "percent": 1, "eta": None}
    with pytest.raises(helperclient.Error, match="invalid integrity"):
        helperclient.integrity_data({"complete": True, "disks": [disk, disk]})
    assert helperclient.integrity_data({"complete": False, "disks": [disk]})["disks"] == [disk]


def test_first_rejects_nonregular_sources_and_exhausted_budget(sources):
    path = monitor(sources, "disk1.tmp")
    reader = Collector(sources.paths, strict=False)
    path.unlink()
    os.mkfifo(path)
    with pytest.raises(ValueError, match="invalid integrity source"):
        I._first(reader, "integrity", path.name)
    path.unlink()
    monitor(sources, path.name)
    reader.used = TOTAL_LIMIT + 1
    with pytest.raises(CollectionLimit, match="read budget"):
        I._first(reader, "integrity", path.name)


def test_first_rejects_a_record_modified_during_read(sources, monkeypatch):
    path = monitor(sources, "disk1.tmp")
    reader = Collector(sources.paths, strict=False)
    original = os.fstat
    calls = 0

    def changed(fd):
        nonlocal calls
        info = original(fd)
        if info.st_ino == path.stat().st_ino:
            calls += 1
            if calls == 2:
                return SimpleNamespace(st_mtime_ns=info.st_mtime_ns + 1)
        return info

    monkeypatch.setattr(I.os, "fstat", changed)
    with pytest.raises(ValueError, match="changed during read"):
        I._first(reader, "integrity", path.name)


@pytest.mark.parametrize("uptime", ["nan 0", "inf 0", "-1 0"])
def test_invalid_uptime_never_admits_integrity_processes(sources, uptime):
    (sources.paths["proc"] / "uptime").write_text(uptime)
    with pytest.raises(ValueError, match="invalid uptime"):
        I._processes(sources)


@pytest.mark.parametrize("strict", [False, True])
def test_nonroot_process_directories_are_never_used(sources, strict):
    folder = process(sources)
    os.chown(folder, 10001, 10001)
    reader = Collector(sources.paths, strict=strict)
    assert I._processes(reader) == ({}, True)


def test_process_disappearing_before_directory_open_marks_discovery_partial(sources, monkeypatch):
    process(sources)
    original = sources._open

    def vanished(parts, **kwargs):
        if parts == ("proc", "100"):
            raise ProcessLookupError
        return original(parts, **kwargs)

    monkeypatch.setattr(sources, "_open", vanished)
    assert I._processes(sources) == ({}, False)


@pytest.mark.parametrize("bad", ["future", "negative", "multiple", "encoding", "short"])
def test_malformed_process_identity_marks_discovery_partial(sources, bad):
    folder = process(sources, started=2000 if bad == "future" else -1 if bad == "negative" else 100)
    if bad == "multiple":
        with (folder / "cmdline").open("ab") as stream:
            stream.write(b"/mnt/disk2\0")
    elif bad == "encoding":
        (folder / "cmdline").write_bytes(b"\xff")
    elif bad == "short":
        (folder / "stat").write_text("100 (bunker) S")
    assert I._processes(sources) == ({}, False)


def test_duplicate_verify_processes_keep_the_oldest_start_and_mark_partial(sources):
    process(sources, pid=100, started=200)
    process(sources, pid=101, started=100)
    assert I._processes(sources) == ({"disk1": 1100}, False)


def test_missing_one_running_monitor_does_not_hide_another(sources):
    process(sources)
    process(sources, "disk2", pid=101)
    monitor(sources, "disk1.tmp")
    monitor(sources, "disk3.tmp")
    result = I.collect(sources)
    assert not result["complete"]
    assert [disk["disk"] for disk in result["disks"]] == ["disk1"]


def test_more_than_forty_running_disks_are_bounded_and_marked_partial(sources):
    for number in range(1, 42):
        process(sources, f"disk{number}", pid=100 + number)
        monitor(sources, f"disk{number}.tmp")
    result = I.collect(sources)
    assert not result["complete"] and len(result["disks"]) == I.DISKS
