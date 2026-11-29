import asyncio
import json
import logging
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import discord

from shazzzbot import bot as B
from shazzzbot import charts, panel
from shazzzbot import commands as C
from shazzzbot.config import IMAGE_FLOOR, Output
from shazzzbot.host import Snapshot
from tests.botkit import PANEL, channel, edited, limited, make_bot, not_found, sampled, stub_render, wire, with_array


def test_image_files(tmp_path, monkeypatch):
    with_array(tmp_path)
    b = make_bot(tmp_path)
    seen, bars = [], []
    real, real_bars = charts.render, charts.disk_bars

    def spy(samples, window, now, tz, gap):
        seen.append((window, gap))
        return real(samples, window, now, tz, gap)

    def spy_bars(disks, now, tz, *, wrap):
        bars.append((disks, wrap))
        return real_bars(disks, now, tz, wrap=wrap)
    monkeypatch.setattr(charts, "render", spy)
    monkeypatch.setattr(charts, "disk_bars", spy_bars)

    async def go():
        await sampled(b)
        await b.build()
        return await b.image_files()
    files = asyncio.run(go())
    assert [f.filename for f in files] == ["system.png", "history.png", "disks.png", "apps.png", "tasks.png"]
    assert all(f.fp.read(8) == b"\x89PNG\r\n\x1a\n" for f in files)
    assert seen == [(b.window, 30)]
    assert bars == [([("disk1", 98.0, None, 90.0, 95.0)], False)]


def test_schedule_spaces_uploads_one_floor_apart_on_ticks(tmp_path, monkeypatch):
    b = make_bot(tmp_path, timezone="UTC")
    b._sections = [panel.Section("history", "H", [])]
    slow = B.Board(9, image_every=1800, modes={"history": "image"}, message_id=3)
    b.main.modes = {"history": "image"}
    b.boards += [slow, B.Board(8, modes={"history": "text"})]
    now = 1_800_000_000.0 + 7  # a whole half hour plus 7s
    monkeypatch.setattr(B.time, "time", lambda: now)
    slow.image_slot = b._slot(1800)
    plan = b.schedule(now, b.main)
    assert plan[b.main.channel_id][:2] == [now - 7 + 90, now - 7 + 165]  # floor 75, on 15s ticks
    assert plan[slow.channel_id][0] == now - 7 + 1815 and 8 not in plan
    b._upload_wall = None
    assert b.schedule(now)[b.main.channel_id][0] == now - 7 + 15
    b.main.image_wanted = True
    assert C.images_note(b) == " Images follow at 8:00 AM."
    b.main.modes = {}
    assert b.schedule(now)[slow.channel_id] == [now - 7 + 1800, now - 7 + 3600]  # idle until its slot


def test_ticks_upload_due_images_between_edit_cycles(tmp_path, monkeypatch):
    monkeypatch.setattr(B.time, "time", lambda: 1_800_000_001.0)
    b = make_bot(tmp_path)
    b._snap = Snapshot()
    stub_render(b)
    other = B.Board(31, message_id=6, msg=edited(MagicMock()))
    b.main.message_id, b.main.msg = 5, edited(MagicMock())
    b.boards.append(other)
    wire(b, channel())
    for board in b.boards:
        board.edit_slot = b._slot(board.edit_every)
    b._due = lambda board, force: board is b.main  # type: ignore[method-assign]
    asyncio.run(b.panel_loop.coro(b))
    b.main.msg.edit.assert_awaited_once()
    other.msg.edit.assert_not_awaited()
    asyncio.run(b.panel_loop.coro(b))  # same tick: nothing
    b.main.msg.edit.assert_awaited_once()


def test_panel_over_the_embed_limit_preserves_configured_modes(tmp_path, monkeypatch, caplog):
    with_array(tmp_path)
    b = make_bot(tmp_path, outputs=[Output(PANEL, {"disks": "text"})])
    monkeypatch.setattr(B, "EMBED_LIMIT", 400)
    with caplog.at_level(logging.WARNING, "shazzzbot"):
        asyncio.run(b.build())
        asyncio.run(b.build())
    assert set(b.image_keys()) == {"system", "history", "apps", "tasks"}
    assert b.main.modes["disks"] == "text" and "drawing" not in caplog.text


def test_refresh_without_channel(tmp_path, caplog):
    b = make_bot(tmp_path)
    stub_render(b)
    wire(b, panel_ch=MagicMock())
    with caplog.at_level(logging.ERROR, "shazzzbot"):
        asyncio.run(b.refresh())
    b._fit.assert_not_called()
    assert "panel channel 20 not found" in caplog.text


def test_refresh_posts_first_message_and_saves(tmp_path):
    b = make_bot(tmp_path)
    stub_render(b)
    ch = channel()
    wire(b, ch)
    asyncio.run(b.refresh())
    ch.send.assert_awaited_once_with(embeds=["E"], files=["F"], nonce=ANY, enforce_nonce=True)
    assert b.main.message_id == 777 and b._upload_at > 0
    assert json.loads((tmp_path / "data" / "state.json").read_text())["messages"] == {"20": 777}


def test_panel_loop_edits_once_per_local_slot_and_posts_immediately(tmp_path, monkeypatch):
    b = make_bot(tmp_path, edit_every=90, timezone="America/Los_Angeles")
    b._snap = Snapshot(load=(1.0, 1.0, 1.0))
    stub_render(b, keys=())
    ch = channel()
    msg = edited(MagicMock(id=777))
    ch.send.return_value = msg
    wire(b, ch)
    start = datetime(2026, 1, 1, 0, 0, tzinfo=ZoneInfo(b.cfg.timezone)).timestamp()
    clock = [start + 45]
    monkeypatch.setattr(B.time, "time", lambda: clock[0])

    async def go():
        await b.panel_loop.coro(b)
        await b.panel_loop.coro(b)
        clock[0] = start + 89
        await b.panel_loop.coro(b)
        clock[0] = start + 90
        await b.panel_loop.coro(b)
        await b.panel_loop.coro(b)

    asyncio.run(go())
    ch.send.assert_awaited_once()
    assert msg.edit.await_count == 1


def test_saved_panel_waits_for_next_local_slot(tmp_path, monkeypatch):
    start = datetime(2026, 1, 1, tzinfo=ZoneInfo("America/Los_Angeles")).timestamp()
    clock = [start + 45]
    monkeypatch.setattr(B.time, "time", lambda: clock[0])
    state = tmp_path / "data" / "state.json"
    state.parent.mkdir()
    state.write_text(json.dumps({"format": 1, "messages": {str(PANEL): 5}}))
    b = make_bot(tmp_path, edit_every=90, timezone="America/Los_Angeles")
    b._snap = Snapshot(load=(1.0, 1.0, 1.0))
    stub_render(b, keys=())
    msg = edited(MagicMock())
    ch = channel()
    ch.fetch_message.return_value = msg
    wire(b, ch)

    async def go():
        await b.panel_loop.coro(b)
        clock[0] = start + 90
        await b.panel_loop.coro(b)

    asyncio.run(go())
    msg.edit.assert_awaited_once()


def test_a_message_with_images_edits_only_when_they_upload(tmp_path, monkeypatch):
    b = make_bot(tmp_path)
    b.main.message_id = 5
    stub_render(b)
    ch = channel()
    msg = edited(MagicMock())
    ch.fetch_message.return_value = msg
    wire(b, ch)
    wall = [datetime(2026, 1, 1, tzinfo=ZoneInfo("UTC")).timestamp()]
    monkeypatch.setattr(B.time, "time", lambda: wall[0])

    async def go():
        await b.refresh()  # images due: never sent
        stamp = b._upload_at
        await b.refresh()
        await b.refresh(force_images=True)  # held: the last upload was under IMAGE_FLOOR ago
        assert b._upload_at == stamp and b.main.image_wanted
        b._upload_at -= IMAGE_FLOOR
        wall[0] += b.cfg.image_every
        await b.refresh()
        assert b._upload_at > stamp - IMAGE_FLOOR and not b.main.image_wanted
    asyncio.run(go())
    ch.fetch_message.assert_awaited_once_with(5)
    assert [c.kwargs for c in msg.edit.await_args_list] == [
        {"embeds": ["E"], "files": ["F"], "attachments": []}, {"embeds": ["E"], "files": ["F"], "attachments": []}]
    ch.send.assert_not_awaited()


def test_images_follow_image_every_but_never_beat_the_floor(tmp_path, monkeypatch):
    b = make_bot(tmp_path, image_every=600)
    stub_render(b)
    b._upload_at = b.main.image_at = 0.0
    b.main.image_keys = ("history",)
    b.main.message_id, b.main.msg = 5, edited(MagicMock())
    wire(b, channel())
    clock = [IMAGE_FLOOR + 1.0]
    monkeypatch.setattr(B.time, "monotonic", lambda: clock[0])
    wall = [datetime(2026, 1, 1, tzinfo=ZoneInfo("UTC")).timestamp() + 301]
    monkeypatch.setattr(B.time, "time", lambda: wall[0])
    b.main.image_slot = b._slot(b.cfg.image_every)
    asyncio.run(b.refresh())
    assert b.image_files.await_count == 0  # past the floor, not yet image_every
    clock[0] = 600.0
    wall[0] += 299
    asyncio.run(b.refresh())
    assert b.image_files.await_count == 1
    b._upload_at = -B.math.inf
    asyncio.run(b.refresh())
    assert b.image_files.await_count == 1


def test_refused_upload_defers_the_route_and_other_errors_are_logged(tmp_path, monkeypatch, caplog):
    b = make_bot(tmp_path)
    b.main.message_id = 5
    stub_render(b)
    msg = MagicMock()
    msg.edit = AsyncMock(side_effect=[limited(), msg])
    ch = channel()
    ch.fetch_message.return_value = msg
    wire(b, ch)
    wall = [datetime(2026, 1, 1, tzinfo=ZoneInfo("UTC")).timestamp()]
    monkeypatch.setattr(B.time, "time", lambda: wall[0])
    with caplog.at_level(logging.WARNING, "shazzzbot"):
        asyncio.run(b.refresh(force_images=True))
    assert [c.kwargs for c in msg.edit.await_args_list] == [
        {"embeds": ["E"], "files": ["F"], "attachments": []}]
    assert "400009" in caplog.text and b.main.image_wanted and b._upload_at > 0
    msg.edit = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500, reason="err"), "boom"))
    wall[0] += b._image_spacing
    b._upload_at = -B.math.inf
    b._image_retry = b.main.retry_at = 0
    with caplog.at_level(logging.ERROR, "shazzzbot"):
        asyncio.run(b.refresh())
    assert "panel update in channel 20 failed" in caplog.text
    assert b.main.image_wanted and b.main.image_slot is None  # the next free slot retries the upload


def test_refused_first_post_waits_for_the_cooldown_before_posting(tmp_path, monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr(B.time, "time", lambda: clock[0])
    monkeypatch.setattr(B.time, "monotonic", lambda: clock[0])
    b = make_bot(tmp_path)
    stub_render(b)
    ch = channel()
    ch.send.side_effect = [limited(), SimpleNamespace(id=777)]
    wire(b, ch)
    asyncio.run(b.refresh())
    assert [c.kwargs for c in ch.send.await_args_list] == [
        {"embeds": ["E"], "files": ["F"], "nonce": ANY, "enforce_nonce": True}]
    assert b.main.message_id is None and b.main.image_wanted
    clock[0] += b._image_spacing + B.TICK
    asyncio.run(b.refresh())
    assert ch.send.await_count == 2 and b.main.message_id == 777 and not b.main.image_wanted


def test_repost_when_message_gone_respects_the_floor(tmp_path):
    b = make_bot(tmp_path)
    b.main.message_id, b._upload_at = 5, B.time.monotonic()
    stub_render(b)
    ch = channel()
    ch.fetch_message.side_effect = not_found()
    wire(b, ch)
    asyncio.run(b.refresh())
    ch.send.assert_awaited_once_with(embeds=["E"], nonce=ANY, enforce_nonce=True)
    assert b.main.message_id == 777 and b.main.image_wanted


def test_repost_after_a_failed_image_edit_renders_fresh_files(tmp_path, monkeypatch):
    b = make_bot(tmp_path)
    b.main.message_id = 5
    stub_render(b)
    msg = MagicMock(edit=AsyncMock(side_effect=not_found()))
    ch = channel()
    ch.fetch_message.return_value = msg
    wire(b, ch)
    b._upload_at = -B.math.inf
    asyncio.run(b.refresh(force_images=True))
    assert b.image_files.await_count == 1
    assert ch.send.await_args.kwargs == {"embeds": ["E"], "nonce": ANY, "enforce_nonce": True}
    b2 = make_bot(tmp_path / "2")
    b2.main.message_id = 5
    stub_render(b2)
    monkeypatch.setattr(B.delivery, "due", lambda *args: True)
    wire(b2, ch)
    ch.send.reset_mock()
    asyncio.run(b2.refresh())
    assert b2.image_files.await_count == 2
    assert ch.send.await_args.kwargs == {"embeds": ["E"], "files": ["F"], "nonce": ANY, "enforce_nonce": True}


def test_text_only_panels_clear_old_images_once_and_never_spend_the_budget(tmp_path):
    b = make_bot(tmp_path)
    stub_render(b, keys=())
    b.main.message_id, b.main.msg = 5, edited(MagicMock())
    wire(b, channel())
    asyncio.run(b.refresh())
    asyncio.run(b.refresh())
    assert [c.kwargs for c in b.main.msg.edit.await_args_list] == [
        {"embeds": ["E"], "files": [], "attachments": []}, {"embeds": ["E"]}]
    assert b._upload_at == -B.math.inf


def test_mirrors_get_their_own_message_and_one_failure_spares_the_rest(tmp_path, caplog):
    outputs = [Output(PANEL), Output(21, dict.fromkeys(B.config.SECTIONS, "text")),
               Output(22, dict.fromkeys(B.config.SECTIONS, "embed"))]
    b = make_bot(tmp_path, outputs=outputs)
    asyncio.run(sampled(b))
    chans = {PANEL: channel(), 21: channel(), 22: channel()}
    chans[21].send.side_effect = RuntimeError("boom")
    b.get_channel = chans.get  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR, "shazzzbot"):
        asyncio.run(b.refresh())
    assert "panel update in channel 21 failed" in caplog.text
    main, rich = (chans[k].send.await_args.kwargs for k in (PANEL, 22))
    assert len(main["files"]) == 4 and rich["files"] == []
    assert set(b.boards[2].modes.values()) == {"embed"} and set(b.boards[1].modes.values()) == {"text"}
    assert json.loads((tmp_path / "data" / "state.json").read_text())["messages"] == {"20": 777, "22": 777}
    assert [x.message_id for x in make_bot(tmp_path, outputs=outputs).boards] == [777, None, 777]


def test_sweep_deletes_only_this_bots_older_panels(tmp_path, monkeypatch):
    monkeypatch.setattr(B.Bot, "user", SimpleNamespace(id=9))

    def post(mid, author, embeds=(), attachments=()):
        return SimpleNamespace(id=mid, author=SimpleNamespace(id=author), embeds=list(embeds),
                               attachments=list(attachments), delete=AsyncMock())
    old, old_pic, audit, other, live = (post(1, 9, ["e"]), post(2, 9, attachments=["a"]), post(3, 9),
                                        post(4, 8, ["e"]), post(5, 9, ["e"]))
    b = make_bot(tmp_path)
    stub_render(b)
    b.main.message_id, b.main.msg = 5, edited(MagicMock(author=live.author))
    b.main.surplus = [B.Message(PANEL, message_id=m.id, msg=m) for m in (old, old_pic, other)]
    ch = channel(old, old_pic, audit, other, live)
    wire(b, ch)
    asyncio.run(b.refresh())
    asyncio.run(b.refresh())
    assert [m.delete.await_count for m in (old, old_pic, audit, other, live)] == [1, 1, 0, 0, 0]


def test_sweep_failure_is_logged(tmp_path, caplog):
    b = make_bot(tmp_path)
    stub_render(b)
    ch = channel()

    b.main.surplus = [B.Message(PANEL, message_id=5)]
    ch.fetch_message.side_effect = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "no access")
    wire(b, ch)
    with caplog.at_level(logging.WARNING, "shazzzbot"):
        asyncio.run(b.refresh())
    assert "could not remove surplus panel message" in caplog.text and b.main.message_id == 777


def test_status_reply_uploads_only_within_the_budget(tmp_path):
    b = make_bot(tmp_path)
    asyncio.run(sampled(b))
    embeds, files = asyncio.run(b.status_reply())
    assert len(files) == 4 and b._upload_at > 0
    embeds, files = asyncio.run(b.status_reply())
    assert files == [] and not any(e.image for e in embeds)
    b2 = make_bot(tmp_path / "2", outputs=[Output(PANEL, {
        k: "text" for k in ("system", "history", "apps", "tasks")})])
    asyncio.run(sampled(b2))
    assert asyncio.run(b2.status_reply())[1] == [] and b2._upload_at == -B.math.inf


def test_boards_take_turns_at_the_upload_budget(tmp_path):
    b = make_bot(tmp_path, outputs=[Output(PANEL), Output(21, dict.fromkeys(B.config.SECTIONS, "image"))])
    stub_render(b)
    msgs = {cid: edited(MagicMock(id=cid)) for cid in (PANEL, 21)}
    chans = {cid: channel() for cid in msgs}
    for cid, ch in chans.items():
        ch.send.return_value = msgs[cid]
    b.get_channel = chans.get  # type: ignore[method-assign]
    asyncio.run(b.refresh())  # main goes first and takes the upload
    assert "files" in chans[PANEL].send.await_args.kwargs and "files" not in chans[21].send.await_args.kwargs
    b._upload_at -= IMAGE_FLOOR + B.TICK
    asyncio.run(b.refresh())  # the mirror has waited longest
    assert msgs[21].edit.await_args.kwargs["files"] == ["F"]
    msgs[PANEL].edit.assert_not_awaited()


def test_status_without_the_budget_leaves_out_what_only_fits_as_an_image(tmp_path):
    b = make_bot(tmp_path)
    big = panel.Section("docker", "Docker", [panel.Part([(0, ("x" * 1000,))] * 5, cut=None)])
    small = panel.Section("tasks", "Tasks", [panel.Part([(0, ("ok",))])])
    b._sections = [big, big._replace(key="services", title="Services"), small]
    b._upload_at = B.time.monotonic()
    embeds, files = asyncio.run(b.status_reply())
    assert files == [] and not any(e.image for e in embeds) and sum(map(len, embeds)) <= B.EMBED_LIMIT
    assert "Not shown" in embeds[-1].description and ("Docker" in embeds[-1].description) != (
        "Services" in embeds[-1].description)


def test_refreshes_share_board_delivery_and_latest_reuses_the_panel(tmp_path):
    b = make_bot(tmp_path)
    stub_render(b)
    ch = channel()
    ch.send.return_value = MagicMock(id=777, edit=AsyncMock())
    wire(b, ch)
    async def collect():
        await asyncio.sleep(0.01)
        return []
    b.collect = collect  # type: ignore[method-assign]

    async def go():
        await asyncio.gather(b.refresh(), b.refresh(), b.latest())
        return await b.latest()
    assert asyncio.run(go()) == ["E"]
    ch.send.assert_awaited_once()
    fresh = make_bot(tmp_path)
    fresh.build = AsyncMock(return_value=["X"])  # type: ignore[method-assign]
    assert asyncio.run(fresh.latest()) == ["X"] and asyncio.run(fresh.latest()) == ["X"]
    fresh.build.assert_awaited_once()


def test_panel_loop_waits_for_a_sample_and_swallows_errors(tmp_path, monkeypatch, caplog):
    b = make_bot(tmp_path)
    b.refresh = AsyncMock(side_effect=[None, RuntimeError("x")])  # type: ignore[method-assign]
    clock = [datetime(2026, 1, 1, tzinfo=ZoneInfo("UTC")).timestamp()]
    monkeypatch.setattr(B.time, "time", lambda: clock[0])
    asyncio.run(b.panel_loop.coro(b))
    b.refresh.assert_not_awaited()
    b._snap = Snapshot()
    caplog.clear()
    with caplog.at_level(logging.ERROR, "shazzzbot"):
        asyncio.run(b.panel_loop.coro(b))
        assert not caplog.records
        clock[0] += b.cfg.edit_every
        asyncio.run(b.panel_loop.coro(b))
    assert "panel update failed" in caplog.text and b.refresh.await_count == 2
    assert all(record.exc_info is None for record in caplog.records)
