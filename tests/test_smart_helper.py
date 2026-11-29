import asyncio
import json
import os
from unittest.mock import AsyncMock

import pytest

from shazzzbot import helperclient, panel, panelwork, previewdata, unraid
from shazzzbot.helper import readings
from shazzzbot.helper.auth import canonical
from shazzzbot.helper.platforms import tasks
from tests.botkit import make_bot
from tests.test_disk_capacity import _renders
from tests.test_helper_support import source_paths, tree
from tests.test_helperclient import snapshot

FLAGS = {"disk2": ["realloc 8", "reported unc 1"], "cache2": ["crc 2"], "disk1": []}


def _worker(tmp_path, cap=1 << 20, smart_on=True):
    incoming, outgoing = os.pipe()
    with os.fdopen(incoming, "rb") as stream:
        readings._worker(source_paths(tmp_path), cap, os.dup(incoming), outgoing, smart_on)
        return json.loads(stream.read())["tasks"]


@pytest.mark.parametrize("smart_on", [True, False])
def test_strict_worker_reads_a_root_only_monitor_once_for_both_fields(tmp_path, smart_on):
    tree(tmp_path, {})
    (tmp_path / "emhttp" / "monitor.ini").chmod(0o600)
    data = _worker(tmp_path, smart_on=smart_on)
    assert data.get("smart_flags") == (FLAGS if smart_on else None)
    assert data["smart"] == ["cache2", "disk2", "disk2"]
    collector = tasks.Collector(source_paths(tmp_path), strict=True)
    assert collector.smart_flags() == FLAGS and collector.used == 0


@pytest.mark.parametrize("case", ["malformed", "undecodable", "empty", "missing", "symlink", "oversize", "budget"])
def test_a_bad_monitor_drops_only_the_flags(tmp_path, monkeypatch, case):
    tree(tmp_path, {})
    path = tmp_path / "emhttp" / "monitor.ini"
    if case == "missing":
        path.unlink()
    elif case == "symlink":
        (tmp_path / "outside.ini").write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(tmp_path / "outside.ini")
    elif case == "budget":
        real = tasks.Collector._data

        def data(self, *parts, **kwargs):
            if parts == ("emhttp", "monitor.ini"):
                raise tasks.CollectionLimit("task source size limit exceeded")
            return real(self, *parts, **kwargs)
        monkeypatch.setattr(tasks.Collector, "_data", data)
    else:
        path.write_bytes({"malformed": b"[smart\n", "undecodable": b"\xff\xfe", "empty": b"",
                          "oversize": b"[smart]\n" + b"#" * tasks.SMART_LIMIT}[case])
    data = _worker(tmp_path)
    assert "smart_flags" not in data and data["smart"] == [] and data["jobs"]


def test_worker_omits_the_whole_flag_map_when_it_would_exceed_the_cap(monkeypatch, tmp_path):
    monkeypatch.setattr(tasks.Collector, "collect", lambda _: {"jobs": [], "smart_flags": {"disk1": ["x" * 500]}})
    assert _worker(tmp_path, cap=len(canonical({"tasks": {"jobs": []}})) + 10) == {"jobs": []}


@pytest.mark.parametrize("profile", ["api", "full"])
def test_only_file_profile_helpers_produce_flags(helper, profile):
    helper.cfg.update(enabled=["tasks"], output_bytes=65536, profile=profile)
    helper.platform.read = AsyncMock(return_value={"jobs": []})
    asyncio.run(helper.dispatch("tasks", {}, AsyncMock()))
    assert helper.platform.read.await_args.kwargs["smart"] is (profile == "full")


@pytest.mark.parametrize("bad", [[], {"bad name!": []}, {"disk1": "crc 2"}, {"disk1": [3]}, {"disk1": ["x" * 65]},
                                 {"disk1": ["`@everyone`"]}, {"disk1": ["<@1>"]}, {"disk1": [""]},
                                 {f"disk{i}": [] for i in range(65)}, {"disk1": ["crc"] * 33}])
def test_client_keeps_valid_flags_and_drops_bad_ones_without_losing_tasks(bad):
    assert helperclient.tasks_data({**snapshot(), "smart_flags": FLAGS})["smart_flags"] == FLAGS
    kept = helperclient.tasks_data({**snapshot(), "smart_flags": bad})
    assert "smart_flags" not in kept and kept["smart"] == ["cache"]


def _host(tmp_path):
    from tests.test_smart import ATA

    (tmp_path / "var.ini").write_text('mdState="STARTED"\n')
    (tmp_path / "disks.ini").write_text("".join(
        f'[{name}]\nstatus="DISK_OK"\ntype="Data"\nfsSize="1000"\nfsFree="250"\ncolor="green-on"\n'
        for name in ("disk1", "disk2")))
    (tmp_path / "smart").mkdir()
    for name in ("disk1", "disk2"):
        (tmp_path / "smart" / name).write_text(ATA)
    (tmp_path / "monitor.ini").write_bytes(b"")
    return unraid.read(str(tmp_path))


def test_an_empty_local_monitor_never_clears_cached_warnings(tmp_path):
    arr = _host(tmp_path)
    assert all(d.flags is None for d in arr.disks)
    assert len(panel.array_section(arr, []).issues) == 2


def test_live_collection_and_preview_use_only_fresh_helper_flags(tmp_path, monkeypatch):
    (tmp_path / "emhttp").mkdir()
    _host(tmp_path / "emhttp")
    bot = make_bot(tmp_path)
    bot._read_tasks = AsyncMock(return_value={**snapshot(), "smart_flags": {"disk1": [], "disk2": ["realloc 17"]}})
    live = asyncio.run(panelwork._gather(bot)).arr
    assert [(d.flags, d.acked) for d in live.disks] == [([], True), (["realloc 17"], False)]
    captured = json.loads(json.dumps(asyncio.run(previewdata.dump(bot))))
    assert "smart_flags" not in captured["tasks"]
    replayed = previewdata._array(captured["array"])
    for array in (live, replayed):
        section = panel.array_section(array, [])
        assert section.issues == [(panel.WARNING, "disk2 SMART warning: realloc 17")]
        for found in _renders(monkeypatch, section)[:3]:
            assert "realloc 17" in found and " ok" in found.rsplit("disk1", 1)[1].split("disk2")[0]
    for local in (True, False):
        if not local:
            bot.array = live
            bot._read_array = AsyncMock(return_value=None)
        bot._read_tasks = AsyncMock(return_value=snapshot())
        stale = json.loads(json.dumps(asyncio.run(previewdata.dump(bot))))
        assert all(d["flags"] is None and not d["acked"] for d in stale["array"]["disks"])
    bot._read_tasks = AsyncMock(return_value={**snapshot(), "smart_flags": {"disk1": [], "disk2": ["realloc 17"]}})
    fresh = json.loads(json.dumps(asyncio.run(previewdata.dump(bot))))
    assert [(d["flags"], d["acked"]) for d in fresh["array"]["disks"]] == [([], True), (["realloc 17"], False)]
    assert [(d.flags, d.acked) for d in live.disks] == [([], True), (["realloc 17"], False)]
