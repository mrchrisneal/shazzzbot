import asyncio
import sys

import pytest

from shazzzbot.bot import Node
from shazzzbot.host import Snapshot
from tests.botkit import make_bot


def test_render_snapshot_shares_read_only_history_buffers_and_survives_expiry(tmp_path):
    bot = make_bot(tmp_path)
    bot.history.keep = 60
    first = bot.history.add(Snapshot(cpu_pct=12, cpu_cores=[10, 20]), t=100)
    second = bot.history.add(Snapshot(cpu_pct=24, cpu_cores=[20, 30]), t=160)
    asyncio.run(bot.collect())
    snapshot = bot._snapshot
    assert snapshot is not None
    assert len(snapshot.samples) == 2
    for sample, row in zip(snapshot.samples, (first, second)):
        assert sample.readonly and sample.obj is row
        assert sample.format == "d" and sample.nbytes == len(row) * row.itemsize
        with pytest.raises(TypeError):
            sample[1] = 99
    expected = [list(sample) for sample in snapshot.samples]
    bot.history.store(second)
    bot.history.add(Snapshot(cpu_pct=48, cpu_cores=[40, 50]), t=221)
    assert len(bot.history.samples) == 1
    assert [list(sample) for sample in snapshot.samples] == expected
    asyncio.run(bot.collect())
    assert bot._snapshot is not snapshot and len(bot._snapshot.samples) == 1
    assert [list(sample) for sample in snapshot.samples] == expected
    bot.history.close()


def test_render_snapshot_adds_only_small_views_to_compact_high_core_history(tmp_path):
    bot = make_bot(tmp_path)
    for timestamp in range(1, 1001):
        bot.history.add(Snapshot(cpu_cores=[float(core) for core in range(128)]), t=timestamp)
    rows = list(bot.history.samples)
    asyncio.run(bot.collect())
    snapshot = bot._snapshot
    assert snapshot is not None
    assert all(sample.obj is row and sample.readonly for sample, row in zip(snapshot.samples, rows))
    raw_bytes = sum(len(row) * row.itemsize for row in rows)
    assert sum(sample.nbytes for sample in snapshot.samples) == raw_bytes
    view_bytes = sys.getsizeof(snapshot.samples) + sum(sys.getsizeof(sample) for sample in snapshot.samples)
    assert view_bytes <= len(rows) * 256 + 64
    assert raw_bytes + view_bytes < raw_bytes * 1.25
    bot.history.close()


def test_collect_feeds_task_notices_with_unknown_sources_as_none(tmp_path):
    from unittest.mock import MagicMock

    bot = make_bot(tmp_path)
    bot.tasks_watch.observe = MagicMock()
    bot._read_tasks = lambda: asyncio.sleep(0, None)
    asyncio.run(bot.collect())
    running = bot.tasks_watch.observe.call_args.args[1]
    assert running["procs"] is None and running["helper"] is None
    bot._snap = Snapshot(procs=frozenset({"fstrim"}))
    asyncio.run(bot.collect())
    assert bot.tasks_watch.observe.call_args.args[1]["procs"] == {"SSD trim"}


def test_gather_logs_step_times_and_the_step_that_failed(tmp_path, caplog):
    import logging

    bot = make_bot(tmp_path)
    bot._read_tasks = lambda: asyncio.sleep(0, None)
    with caplog.at_level(logging.DEBUG, "shazzzbot"):
        asyncio.run(bot.collect())
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("gather steps: "))
    assert [p.split()[0] for p in line.removeprefix("gather steps: ").split(", ")] == [
        "array", "tasks", "ups", "vms", "issues", "jellyfin", "speedtest", "events", "release"]

    async def boom():
        raise RuntimeError("secret detail")
    bot._read_ups_shutdown = boom
    caplog.clear()
    with caplog.at_level(logging.DEBUG, "shazzzbot"), pytest.raises(RuntimeError):
        asyncio.run(bot.collect())
    assert "gather failed in step ups: RuntimeError" in caplog.text and "secret detail" not in caplog.text


def test_vm_inventory_clears_on_absence_and_failure_and_logs_fixed_recovery(tmp_path, monkeypatch, caplog):
    import logging
    from unittest.mock import AsyncMock

    from shazzzbot import helperclient

    bot = make_bot(tmp_path)
    inventory = {"running": ["Guest"], "paused": [], "stopped": []}
    request = AsyncMock(return_value=inventory)
    monkeypatch.setattr(helperclient, "request", request)
    bot.vms = inventory
    assert asyncio.run(bot._read_vms()) is None and bot.vms is None
    request.assert_not_called()
    bot.cfg.helper = helperclient.Settings("/socket", "TEST_HELPER_KEY")
    bot.helper_node = Node("helper", "example", None)
    request.side_effect = helperclient.Error("private details", reason="refused")
    with caplog.at_level(logging.INFO, "shazzzbot"):
        assert asyncio.run(bot._read_vms()) is None
        assert asyncio.run(bot._read_vms()) is None
        assert bot.vms is None and caplog.text.count("VM inventory request failed: refused") == 1
        request.side_effect = None
        assert asyncio.run(bot._read_vms()) == inventory and bot.vms == inventory
    assert "VM inventory request recovered" in caplog.text and "private" not in caplog.text
    bot.history.close()


def test_vm_section_uses_filters_respects_order_and_disappears_on_failure(tmp_path, monkeypatch):
    import time
    from unittest.mock import AsyncMock

    from shazzzbot import helperclient

    bot = make_bot(tmp_path)
    bot.cfg.helper = helperclient.Settings("/socket", "TEST_HELPER_KEY")
    bot.helper_node = Node("helper", "example", None)
    bot._read_tasks = AsyncMock(return_value={"generated": time.time(), "jobs": [],
                                            "integrity": {"complete": True, "disks": []}})
    request = AsyncMock(return_value={"running": ["Guest", "Excluded"], "paused": [], "stopped": ["Stopped"]})
    monkeypatch.setattr(helperclient, "request", request)
    bot.cfg.vms_allow = ["Guest"]
    sections = asyncio.run(bot.collect())
    keys = [s.key for s in sections]
    assert keys.index("vms") == keys.index("apps") + 1
    vms = next(s for s in sections if s.key == "vms")
    assert [cells[0] for _, cells in vms.parts[0].rows[1:]] == ["Guest"]
    bot.cfg.order = ["vms", "system", "apps"]
    assert asyncio.run(bot.collect())[0].key == "vms"
    request.side_effect = helperclient.Error("private", reason="malformed")
    assert "vms" not in [s.key for s in asyncio.run(bot.collect())] and bot.vms is None
    bot.history.close()


def test_vm_only_image_output_waits_for_an_available_inventory(tmp_path):
    bot = make_bot(tmp_path)
    bot.main.sections = ["vms"]
    assert not bot._wants_images(bot.main)
    bot.vms = {"running": [], "paused": [], "stopped": []}
    assert bot._wants_images(bot.main)
    bot.vms = None
    assert not bot._wants_images(bot.main)
    bot.history.close()


def test_duplicate_ready_failure_keeps_the_original_startup_claim(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from shazzzbot import panelwork
    from shazzzbot.bot import Bot

    bot = make_bot(tmp_path)
    monkeypatch.setattr(bot.parity_log, "start", Mock())
    monkeypatch.setattr(bot.cleanup, "start", Mock())
    leave = AsyncMock(side_effect=RuntimeError("duplicate failed"))
    monkeypatch.setattr(Bot, "guilds", [SimpleNamespace(id=bot.cfg.guild_id + 1, leave=leave)])
    bot._channels_checked = True
    with pytest.raises(RuntimeError, match=r"^duplicate failed$"):
        asyncio.run(panelwork.start_ready_workers(bot))
    assert bot._channels_checked
    assert not bot.upgrade.ready
    bot.cleanup.start.assert_not_called()
