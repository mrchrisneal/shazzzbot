import asyncio
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest

from shazzzbot import bot as B
from shazzzbot import commands as C
from shazzzbot import forges, netdata, panel, rateevents, releases, unraid
from shazzzbot.config import IMAGE_FLOOR, Output
from shazzzbot.host import Snapshot
from tests.botkit import (
    AUDIT,
    OPER,
    PANEL,
    channel,
    cmd_bot,
    ctx,
    make_bot,
    release_reply,
    sampled,
    stub_render,
    wire,
    with_array,
)


@pytest.mark.parametrize("blocked", [False, True])
def test_blowup_discord_error_stops_sequence(tmp_path, monkeypatch, caplog, blocked):
    b, cmds = cmd_bot(tmp_path)
    b.cfg.blowup_user_id = 42
    sleep = AsyncMock()
    monkeypatch.setattr(B.asyncio, "sleep", sleep)
    c = ctx(OPER)
    c.author.display_name = "Caller"
    c.channel = channel()
    error = B.discordauth.Blocked() if blocked else discord.HTTPException(MagicMock(status=403), "forbidden")
    c.channel.send.side_effect = [None, error]
    asyncio.run(cmds["blowup"].callback(c, "help"))
    assert c.channel.send.await_count == 2
    sleep.assert_awaited_once_with(2)
    assert "blowup send failed" in caplog.text
    c.respond.assert_awaited_with("Sent 1 of 5 pings.", ephemeral=True)
    b.audit.assert_awaited_once_with(c.author, "requested blowup: help")


def test_upload_budget_survives_a_restart(tmp_path):
    import time as t
    b = make_bot(tmp_path)
    b._upload_wall = t.time() - 100
    b._save_state()
    again = make_bot(tmp_path)
    assert 90 < t.monotonic() - again._upload_at < 200


def test_a_timed_out_upload_preserves_the_unknown_outcome_without_a_second_send(tmp_path, monkeypatch):
    b = make_bot(tmp_path)
    monkeypatch.setattr(B, "IMAGE_WAIT", 0.01)
    calls = []

    async def send(**kw):
        calls.append(sorted(kw))
        if "files" in kw:
            await asyncio.sleep(1)
        return MagicMock()
    with pytest.raises(TimeoutError):
        asyncio.run(b._send(b.main, send, [], [MagicMock()], ("x",), edit=False))
    assert calls == [["embeds", "files"]] and b.main.image_wanted and b.main.image_slot is None


def test_slots_follow_local_wall_clock_across_dst_end(tmp_path, monkeypatch):
    b = make_bot(tmp_path, timezone="America/Los_Angeles")
    before, after = 1793523600 - 60, 1793523600 + 60  # 01:59 PDT, then 01:01 PST, as DST ends
    monkeypatch.setattr(B.time, "time", lambda: before)
    first = b._slot(60)
    monkeypatch.setattr(B.time, "time", lambda: after)
    assert b._slot(60) != first and b._slot(300) == b._slot(300)


def test_upload_completion_reserves_a_full_floor_after_a_slow_send(tmp_path, monkeypatch):
    b = make_bot(tmp_path, timezone="UTC")
    b._sections = [panel.Section("history", "H", [])]
    b.main.modes = {"history": "image"}
    clock = [1800000007.0, 1000.0]
    monkeypatch.setattr(B.time, "time", lambda: clock[0])
    monkeypatch.setattr(B.time, "monotonic", lambda: clock[1])
    b._save_state = MagicMock()
    other = B.Board(21, modes={"history": "image"})
    b.boards.append(other)
    msg = MagicMock()

    async def send(**kwargs):
        assert b._upload_wall == clock[0] and b._upload_at == clock[1]
        assert not b._due(other, False)
        clock[0] += 100.0
        clock[1] += 100.0
        return msg

    async def go():
        assert await b._send(b.main, send, [], [MagicMock()], ("history",), edit=False) is msg
    asyncio.run(go())
    expected = B.math.ceil(clock[0] / B.TICK) * B.TICK
    assert b._upload_wall == expected
    assert b._upload_at == clock[1] + expected - clock[0]
    assert not b._due(other, False)
    plan = b.schedule(clock[0])
    assert min(times[0] for times in plan.values()) == expected + IMAGE_FLOOR
    assert expected + IMAGE_FLOOR - clock[0] >= IMAGE_FLOOR
    assert b.main.image_slot == b._slot(b.main.image_every)
    elapsed = expected + IMAGE_FLOOR - clock[0]
    clock[0] += elapsed
    clock[1] += elapsed
    assert b._due(other, False)
    assert b._save_state.call_count == 2
    assert all(call.args == () and call.kwargs == {} for call in b._save_state.call_args_list)


def test_collect_merges_disk_io_into_disks(tmp_path):
    with_array(tmp_path)
    b = make_bot(tmp_path)
    b._snap = Snapshot(disk_io={"sdb": (4.0, 0.5, 25.0)})
    sections = asyncio.run(b.collect())
    assert "disk_io" not in {s.key for s in sections}
    disks = next(s for s in sections if s.key == "disks")
    row = next(cells for _, cells in disks.parts[1].rows if cells[0] == "disk1")
    assert row[-5:] == ("4MB/s", "512KB/s", "25%", "0", "-")
    assert disks.parts[0].rows[1:] == [(panel.FINE, ("Total read: 4MB/s",)), (panel.FINE, ("Total write: 512KB/s",)),
                                     (panel.FINE, ("Busiest disk: 25%",))]


def test_newer_compares_release_tags():
    assert releases.newer("v0.2.0", "0.1.0") and releases.newer("1.0.0", "0.9.9")
    assert not releases.newer("v0.1.0", "0.1.0") and not releases.newer("v0.0.9", "0.1.0")
    assert not releases.newer("latest", "0.1.0")
    for invalid in ("1.0", "1.0.0-rc.1", "01.0.0", "1.0.0+build"):
        assert not releases.newer(invalid, "0.9.9") and not releases.newer("1.0.0", invalid)


@pytest.mark.parametrize("known", [None, B.__version__, "v99.0.0"])
def test_failed_release_checks_retain_cache_and_retry_after_completion(tmp_path, monkeypatch, known):
    b = make_bot(tmp_path)
    b.http_session = MagicMock()
    b.latest_release = known
    b.update_available = known == "v99.0.0"
    clock = [1000.0]
    monkeypatch.setattr(B.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(B.time, "time", lambda: 1700000000.0)
    async def fetch(http, repo):
        assert http is b.http_session and repo == "o/r"
        clock[0] += 10
        return B.releases.Check(None, "HTTP 429", 900)
    probe = AsyncMock(side_effect=fetch)
    monkeypatch.setattr(B.releases, "fetch", probe)
    asyncio.run(b._check_release("o/r"))
    assert b.latest_release == known and b.update_available == (known == "v99.0.0")
    assert b._release_checked == 1700000000.0 and b._release_error == "HTTP 429"
    assert b._release_at == 1010 and b._release_wait == 900
    report = b.update_report(b.node_inventory()[0])
    assert "Release check:" in report and "HTTP 429" in report
    assert "No update available." not in report
    assert ("Latest known public release:" in report) == (known is not None)
    assert ("No newer release in last-known result." in report) == (known == B.__version__)
    clock[0] = 1909
    asyncio.run(b._check_release("o/r"))
    assert probe.await_count == 1
    clock[0] = 1910
    probe.side_effect = None
    probe.return_value = B.releases.Check("v99.0.0", None)
    asyncio.run(b._check_release("o/r"))
    assert probe.await_count == 2 and b.update_available
    assert b._release_wait == B.RELEASE_EVERY and b._release_error is None
    assert "Latest known" not in b.update_report(b.node_inventory()[0])


def test_release_check_flags_newer_and_keeps_flag_on_failure(tmp_path):
    b = make_bot(tmp_path)
    b.http_session = MagicMock(get=MagicMock(return_value=release_reply(200, {"tag_name": "v99.0.0"})))
    asyncio.run(b._check_release("o/r"))
    assert b.update_available and b.latest_release == "v99.0.0"
    b.http_session.get.reset_mock()
    asyncio.run(b._check_release("o/r"))
    assert not b.http_session.get.called  # cached until RELEASE_EVERY passes
    for status, body in ((404, {}), (200, ["x"]), (200, {"tag_name": 5}), (200, {"tag_name": ""}),
                         (200, {"tag_name": "latest"}), (200, {"tag_name": "9" * 5000})):
        b._release_at = -B.RELEASE_EVERY
        b.http_session.get.return_value = release_reply(status, body)
        asyncio.run(b._check_release("o/r"))
        assert b.update_available and b.latest_release == "v99.0.0"
        assert b._release_checked is not None and b._release_error
    b.update_available, b.latest_release, b._release_at = True, "v99.0.0", -B.RELEASE_EVERY
    b.http_session.get.side_effect = aiohttp.ClientError("down")
    asyncio.run(b._check_release("o/r"))
    assert b.update_available and b.latest_release == "v99.0.0"


def test_repost_when_the_stored_message_belongs_to_another_bot(tmp_path, monkeypatch):
    monkeypatch.setattr(B.Bot, "user", SimpleNamespace(id=1))
    b = make_bot(tmp_path)
    b.main.message_id = 5
    stub_render(b)
    ch = channel()
    ch.fetch_message.return_value = MagicMock(author=SimpleNamespace(id=2), edit=AsyncMock())
    wire(b, ch)
    asyncio.run(b.refresh())
    ch.fetch_message.return_value.edit.assert_not_awaited()
    assert ch.send.await_count == 1 and b.main.message_id == 777


def test_helper_tasks_and_identity_are_fresh_and_failure_discards_old_schedules(tmp_path, monkeypatch, caplog):
    from shazzzbot import helperclient

    b = make_bot(tmp_path, helper=helperclient.Settings("/run/helper.sock", "TEST_HELPER_KEY"))
    with_array(tmp_path)
    b.array = unraid.read(str(tmp_path / "emhttp"))
    data = {"generated": time.time(), "jobs": [{"name": "Backup", "cron": "0 2 * * *"}], "smart": [],
            "os_update": "", "running": {"Old task": time.time() - 60}, "finished": {}, "durations": {},
            "integrity": {"complete": True, "disks": []}}
    ask = AsyncMock(side_effect=[{"version": "0.1.0", "sha256": "a" * 64, "protocol": 1,
                                 "bundle_version": "0.1.0", "entry_sha256": "b" * 64}, data,
                                {"running": [], "paused": [], "stopped": []}])
    monkeypatch.setattr(helperclient, "request", ask)
    sections = asyncio.run(b.collect())
    task = next(s for s in sections if s.key == "tasks")
    assert "Backup" in str(task.parts) and "Old task" in str(task.parts)
    assert [c.args[1] for c in ask.await_args_list] == ["hello", "tasks", "vms"]
    assert b.helper_node.version == "0.1.0" and b.helper_node.level == panel.FINE
    assert b.helper_node.hostname == b.array.name and b.helper_node.ms >= 0
    assert "2 nodes ok" in b._status[1]
    ask.side_effect = helperclient.Error("secret remote detail")
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            sections = asyncio.run(b.collect())
            task = next(s for s in sections if s.key == "tasks")
            assert "needs the shazzzbot helper" in str(task.parts)
            assert "Old task" not in str(task.parts) and "Backup" not in str(task.parts)
            assert (panel.WARNING, "needs the shazzzbot helper") in task.issues
    assert caplog.text.count("helper is unavailable") == 1 and "secret" not in caplog.text
    assert b.helper_node.level == panel.WARNING and b.helper_node.version is None
    ask.side_effect = [{"version": "0.2.0", "sha256": "b" * 64, "protocol": 1,
                       "bundle_version": "0.2.0", "entry_sha256": "c" * 64}, helperclient.Error("refused")]
    assert asyncio.run(b._read_tasks()) is None and b.helper_node.version == "0.2.0"
    hello = {"version": "0.2.0", "sha256": "b" * 64, "protocol": 1, "bundle_version": "0.2.0", "entry_sha256": "c" * 64}
    ask.side_effect = [hello, data, hello, data]
    with caplog.at_level(logging.INFO, "shazzzbot"):
        assert asyncio.run(b._read_tasks()) == data and asyncio.run(b._read_tasks()) == data
    assert caplog.text.count("helper tasks readable again") == 1 and "could not be read: other" in caplog.text
    b.cfg.helper = None
    sections = asyncio.run(b.collect())
    task = next(s for s in sections if s.key == "tasks")
    assert b.helper_node is None
    assert (panel.WARNING, "needs the shazzzbot helper") not in task.issues
    assert "needs the shazzzbot helper" in str(task.parts)


def test_netdata_block_device_alarms_reach_disks_and_system_once_in_all_views(tmp_path, monkeypatch):
    from unittest.mock import patch

    from shazzzbot import view

    with_array(tmp_path)
    a = unraid.read(str(tmp_path / "emhttp"))
    device, name = a.disks[0].device, a.disks[0].name
    b = make_bot(tmp_path, netdata_url="http://netdata")
    b.http_session = MagicMock(get=MagicMock(return_value=release_reply(404, {})))
    text = "10min_disk_backlog 8000 ms"
    monkeypatch.setattr(netdata, "alarms", AsyncMock(return_value=[(panel.WARNING, f"{device} {text}")]))
    sections = asyncio.run(b.collect())
    disks = next(s for s in sections if s.key == "disks")
    system = next(r for r in b._system if r.label == "Alerts")
    expected = (panel.WARNING, f"{name} {text}")
    assert disks.issues.count(expected) == list(system.issues).count(expected) == 1
    assert not any(f"{device} {text}" == t for _, t in system.issues)
    assert text in view.text(disks).description and any(view._md(text) in f.value for f in view.rich(disks).fields)
    with patch.object(view, "_rows", wraps=view._rows) as draw:
        assert view.image(disks).startswith(b"\x89PNG")
    assert any(f"{name} {text}" in str(call.args[1].rows) for call in draw.call_args_list)


def test_opted_in_forge_system_row_uses_cached_results_in_every_view_and_fits_worst_case(tmp_path, monkeypatch):
    from PIL import ImageDraw

    from shazzzbot import sysimage, view
    from shazzzbot.forge import Entry

    name = "Forge " + "W" * 58
    cfg = forges.Settings("forgejo", "https://forge.example", "TEST_FORGE_TOKEN",
                          ("owner/one", "owner/two", "owner/three"), ("ci",), name, True)
    b = make_bot(tmp_path, forges=[cfg])
    monitor = b.forges[0]
    monitor.ready = True
    monitor.data = {"ci": (Entry("owner/one", ("pass",)), Entry("owner/two", ("fail",), level=panel.CRITICAL),
                            Entry("owner/three", ("fail",), level=panel.CRITICAL))}
    ask = AsyncMock()
    monkeypatch.setattr(forges, "poll", ask)
    sections = asyncio.run(b.collect())
    ask.assert_not_awaited()
    row = next(r for r in b._system if r.label == name)
    assert row.text == "3 repos: 1 passing, 2 failing" and row.level == row.dot == panel.CRITICAL
    system = next(s for s in sections if s.key == "system")
    assert "3 repos: 1 passing, 2 failing" in view.text(system).description
    assert "3 repos: 1 passing, 2 failing" in str(view.rich(system).to_dict())
    drawn = []
    original = ImageDraw.ImageDraw.text
    def capture(draw, xy, text, **kwargs):
        drawn.append((xy, text, kwargs))
        return original(draw, xy, text, **kwargs)
    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture)
    values = []
    original_value = sysimage._text
    def capture_value(*args):
        end = original_value(*args)
        values.append((args[4], end))
        return end
    monkeypatch.setattr(sysimage, "_text", capture_value)
    png = sysimage.render(b._system)
    assert png.startswith(b"\x89PNG") and any(text == name for _, text, _ in drawn)
    end = next(end for text, end in values if text == row.text)
    import io

    from PIL import Image
    width = Image.open(io.BytesIO(png)).width
    assert end <= width - 24
    monitor.data = {"ci": (Entry("Status", ("could not read (unreachable)",), level=panel.WARNING),)}
    asyncio.run(b.collect())
    row = next(r for r in b._system if r.label == name)
    assert row.text == "unreachable" and row.dot == row.level == panel.CRITICAL


def test_app_samples_persist_on_the_minute_and_shutdown_then_reload_with_the_window(tmp_path, monkeypatch):
    from shazzzbot import apphistory

    now, monotonic = [1000.0], [0.0]
    monkeypatch.setattr(B.time, "time", lambda: now[0])
    monkeypatch.setattr(apphistory.time, "monotonic", lambda: monotonic[0])
    monkeypatch.setattr(discord.Bot, "close", AsyncMock())
    b = make_bot(tmp_path)
    b.window = 300
    b._save_state()
    b.host.poll.return_value = Snapshot(top_cpu=[("app", 1)], top_ram=[("app", 64)])
    async def go():
        await sampled(b)
        path = tmp_path / "data" / "apps.json"
        assert json.loads(path.read_text())["samples"]["cpu"]["app"] == [[1000, 1]]
        now[0], monotonic[0] = 1010.0, 10.0
        b.host.poll.return_value = Snapshot(top_cpu=[("app", 2)], top_ram=[("app", 128)])
        await b.sample()
        assert json.loads(path.read_text())["samples"]["cpu"]["app"] == [[1000, 1]]
        await b.close()
        assert json.loads(path.read_text())["samples"]["cpu"]["app"] == [[1000, 1], [1010, 2]]
    asyncio.run(go())
    restarted = make_bot(tmp_path)
    assert restarted.window == 300
    assert restarted.app_history.values("cpu", "app", 0, 2000) == [(1000, 1), (1010, 2)]
    assert restarted.app_history.values("ram", "app", 0, 2000) == [(1000, 64), (1010, 128)]
    restarted.history.close()
    now[0] = 2000
    expired = make_bot(tmp_path)
    assert expired.app_history.samples == {"cpu": {}, "ram": {}}
    expired.history.close()


@pytest.mark.parametrize("cancel_first", [False, True])
def test_draw_workers_keep_the_shared_budget_lock_until_real_work_finishes(tmp_path, monkeypatch, cancel_first):
    b = make_bot(tmp_path)
    b._sections = [panel.Section("apps", "Apps", [])]
    b._check_release = AsyncMock()
    monkeypatch.setattr(B.delivery, "keys", lambda *_args: ("apps",))
    monkeypatch.setattr(B.delivery, "message_schedule", lambda *_args: {})
    monkeypatch.setattr(B.view, "stack", lambda pngs, *_args, **_kwargs: pngs[0])
    release = threading.Event()
    calls = []
    counters = threading.Lock()

    async def go():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=2))
        first_started, second_attempted = asyncio.Event(), asyncio.Event()
        worker_lock = threading.RLock()
        attempts = 0

        class ObservedLock:
            def __enter__(self):
                nonlocal attempts
                with counters:
                    attempts += 1
                    if attempts == 2:
                        loop.call_soon_threadsafe(second_attempted.set)
                worker_lock.acquire()
                return self

            def __exit__(self, *_args):
                worker_lock.release()

        monkeypatch.setattr(B.renderbudget, "LOCK", ObservedLock())
        def image(*_args, **_kwargs):
            with counters:
                calls.append("allocation")
                first = len(calls) == 1
            if first:
                loop.call_soon_threadsafe(first_started.set)
                if not release.wait(5):
                    raise TimeoutError("first render was not released")
            return b"rendered"
        monkeypatch.setattr(B.view, "image", image)
        async def locked_draw():
            return await b.draw_images(b.main, 1_800_000_001)
        tasks = [asyncio.create_task(locked_draw())]
        try:
            await asyncio.wait_for(first_started.wait(), 2)
            if cancel_first:
                tasks[0].cancel()
                with pytest.raises(asyncio.CancelledError):
                    await tasks[0]
                assert not b._lock.locked()
                tasks.append(asyncio.create_task(locked_draw()))
            else:
                tasks.append(asyncio.create_task(b.draw_images(b.main, 1_800_000_001)))
            if cancel_first:
                await asyncio.wait_for(second_attempted.wait(), 2)
            else:
                await asyncio.sleep(0)
            assert calls == ["allocation"] and not tasks[1].done()
            if cancel_first:
                assert b._lock.locked()
            release.set()
            assert await asyncio.wait_for(tasks[1], 2) == [("apps.png", b"rendered")]
            if not cancel_first:
                assert await asyncio.wait_for(tasks[0], 2) == [("apps.png", b"rendered")]
            assert calls == ["allocation", "allocation"]
        finally:
            release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    asyncio.run(go())


def test_only_messages_without_images_wake_the_edit_clock(tmp_path):
    b = make_bot(tmp_path, outputs=[Output(PANEL), Output(21)])
    image, text = b.boards[0].messages[0], b.boards[1].messages[0]
    b.image_keys = lambda board=None: ("history",) if board is image else ()  # type: ignore[method-assign]
    image.edit_slot = text.edit_slot = -1
    assert not B.delivery.edit_due(b, image) and B.delivery.edit_due(b, text)
    assert b._pending()
    text.edit_slot = B.delivery.edit_slot(b, text)
    assert not b._pending()


@pytest.mark.parametrize(("error", "level", "message"), [
    (FileNotFoundError("private-path"), "INFO", "no state file; first start"),
    (PermissionError(13, "private-contents", "private-path"), "WARNING", "state file unreadable (EACCES)"),
    (OSError("private-details"), "WARNING", "state file unreadable (OSError)"),
])
def test_state_read_failure_is_explained_without_private_details(tmp_path, monkeypatch, caplog, error, level, message):
    b = make_bot(tmp_path)
    def fail(*_args, **_kwargs):
        raise error
    monkeypatch.setattr(B, "open", fail, raising=False)
    caplog.set_level("INFO", logger="shazzzbot")
    caplog.clear()
    state = b._load_state()
    assert state["messages"] == {} and state["upload_at"] is None
    records = [r for r in caplog.records if r.name == "shazzzbot"]
    assert len(records) == 1 and records[0].levelname == level and message in caplog.text
    assert "private" not in caplog.text
    assert (state["maintenance"] is None) == isinstance(error, FileNotFoundError)


def test_register_adds_only_the_burst_listener(tmp_path):
    b, _ = cmd_bot(tmp_path)
    mods = sorted(fn.__module__ for fn in b._event_handlers["on_application_command"])
    assert mods == ["shazzzbot.burst"]


def test_unknown_command_dispatch_does_not_increment_counts_and_audit_has_its_own_kind(tmp_path, monkeypatch):
    bot = make_bot(tmp_path)
    context = ctx(OPER)
    context.command = None
    context.interaction = SimpleNamespace(data={}, channel_id=None)
    parent = AsyncMock()
    monkeypatch.setattr(discord.Bot, "invoke_application_command", parent)
    asyncio.run(bot.invoke_application_command(context))
    parent.assert_awaited_once_with(context)
    assert not bot.command_counts
    assert bot.rate_channel(AUDIT) == "audit"


def test_connect_sets_the_command_sync_event_only_after_the_sdk_connect_hook(tmp_path, monkeypatch):
    bot = make_bot(tmp_path)

    async def connected():
        assert not bot.commands_synced.is_set()

    parent = AsyncMock(side_effect=connected)
    monkeypatch.setattr(discord.Bot, "on_connect", parent)
    asyncio.run(bot.on_connect())
    parent.assert_awaited_once_with()
    assert bot.commands_synced.is_set()


@pytest.mark.parametrize("key,allowed", [("system.title", True), ("system.subtitle", False)])
def test_command_observation_keeps_exact_grants_and_never_captures_values(tmp_path, monkeypatch, key, allowed):
    from tests.command_context import bind
    b, cmds = cmd_bot(tmp_path)
    b.perm_groups = {"team": {"tier": None, "users": [OPER], "roles": [],
                              "grants": [{"command": "config set", "option": "key", "value": "system.title"}]}}
    hit = bind(ctx(OPER), cmds["config set"], key, '"private content"')
    hit.interaction.channel_id = PANEL
    seen = []
    async def invoke(self, context):
        seen.append(rateevents.current().activity)
        assert C.can(self, context) == allowed
    monkeypatch.setattr(discord.Bot, "invoke_application_command", invoke)
    asyncio.run(b.invoke_application_command(hit))
    assert len(seen) == 1 and seen[0].command == "config set" and seen[0].channel == "o1"
    assert "private" not in str(seen) and rateevents.current().history is None


def test_audit_observation_keeps_a_notice_origin_without_its_text(tmp_path):
    b = make_bot(tmp_path)
    audit_ch = channel()
    captured = []
    async def send(*args, **kwargs):
        captured.append(rateevents.current().activity)
    audit_ch.send = send
    wire(b, audit_ch=audit_ch)
    with rateevents.scope(None, "notice", "audit", notice="task"):
        assert asyncio.run(b.audit(SimpleNamespace(id=OPER), "private notice"))
    assert captured[0].kind == "audit" and captured[0].notice == "task"
    assert "private" not in str(captured) and rateevents.current().history is None


def test_events_are_absent_and_never_request_images_when_off(tmp_path):
    from shazzzbot import schema

    b = make_bot(tmp_path, render={key: "text" for key in schema.SECTIONS if key != "events"})
    b.events.add(1, panel.CRITICAL, "Past notification")
    sections = asyncio.run(b.collect())
    assert "events" not in [s.key for s in sections]
    assert not b._wants_images(b.main)
    b.history.close()


def test_events_poll_only_when_enabled_and_use_the_same_section_in_all_modes(tmp_path):
    b = make_bot(tmp_path, events_enabled=True, events_notifications="/configured")
    b.events.poll = MagicMock()
    b.events.add(1, panel.CRITICAL, "Past notification")
    sections = asyncio.run(b.collect())
    b.events.poll.assert_called_once_with("/configured")
    section = next(s for s in sections if s.key == "events")
    assert not section.issues and all("Past notification" not in t for s in sections for _, t in s.issues)
    b.cfg.events_notifications = ""
    asyncio.run(b.collect())
    assert b.events.poll.call_count == 1
    b.cfg.events_enabled = False
    b.cfg.events_notifications = "/configured"
    asyncio.run(b.collect())
    assert b.events.poll.call_count == 1
    b.history.close()


@pytest.mark.parametrize("error", [TimeoutError(), aiohttp.ClientError(), OSError()])
def test_blowup_network_failure_reports_the_confirmed_partial_count(tmp_path, monkeypatch, error):
    bot, commands = cmd_bot(tmp_path)
    bot.cfg.blowup_user_id = 42
    monkeypatch.setattr(B.asyncio, "sleep", AsyncMock())
    caller = ctx(OPER)
    caller.author.display_name = "Caller"
    caller.channel = channel()
    caller.channel.send.side_effect = [None, None, error]
    asyncio.run(commands["blowup"].callback(caller))
    assert caller.channel.send.await_count == 3
    caller.respond.assert_awaited_with("Sent 2 of 5 pings.", ephemeral=True)


def test_blowup_cancellation_propagates_and_releases_the_inflight_guard(tmp_path, monkeypatch):
    bot, commands = cmd_bot(tmp_path)
    bot.cfg.blowup_user_id = 42
    monkeypatch.setattr(B.asyncio, "sleep", AsyncMock())
    caller = ctx(OPER)
    caller.author.display_name = "Caller"
    caller.channel = channel()
    caller.channel.send.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(commands["blowup"].callback(caller))
    caller.channel.send.side_effect = None
    asyncio.run(commands["blowup"].callback(caller))
    assert caller.channel.send.await_count == 6


@pytest.mark.parametrize("reason", ["permissions", "maintenance"])
def test_blowup_midrun_revocation_reports_the_pings_already_sent(tmp_path, monkeypatch, reason):
    bot, commands = cmd_bot(tmp_path)
    bot.cfg.blowup_user_id = 42
    monkeypatch.setattr(B.asyncio, "sleep", AsyncMock())
    stopped = [False]
    if reason == "maintenance":
        monkeypatch.setattr(C, "locked", lambda *args: stopped[0])
    caller = ctx(OPER)
    caller.author.display_name = "Caller"
    caller.channel = channel()

    async def send(*args, **kwargs):
        if caller.channel.send.await_count == 2:
            if reason == "permissions":
                bot.cfg.perms = {}
            stopped[0] = True

    caller.channel.send.side_effect = send
    asyncio.run(commands["blowup"].callback(caller))
    assert caller.channel.send.await_count == 2
    caller.respond.assert_awaited_with("Sent 2 of 5 pings.", ephemeral=True)
