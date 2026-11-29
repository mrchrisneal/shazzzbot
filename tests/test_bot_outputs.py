import asyncio
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from shazzzbot import bot as B
from shazzzbot import commands as C
from shazzzbot import discordauth, forges, panel, prep, relay
from shazzzbot.config import IMAGE_FLOOR, Output
from shazzzbot.docker import Container
from shazzzbot.host import Snapshot
from shazzzbot.maintenance import Mode
from shazzzbot.services import Result, Service
from tests.botkit import (
    GUILD,
    OPER,
    PANEL,
    STRANGER,
    channel,
    cmd_bot,
    ctx,
    edited,
    make_bot,
    named,
    press,
    sampled,
    stub_render,
    titles,
    wire,
)
from tests.test_forge import DATE, TOKEN, Response


def test_only_the_panel_channel_is_answered(tmp_path, monkeypatch):
    seen = []

    async def base(self, interaction, auto_sync=None):
        seen.append(interaction.channel_id)
    monkeypatch.setattr(discord.Bot, "process_application_commands", base)
    b = make_bot(tmp_path)
    for ch in (PANEL, PANEL + 1):
        asyncio.run(b.process_application_commands(SimpleNamespace(channel_id=ch, guild_id=GUILD, data={})))
    assert seen == [PANEL]


def test_a_command_outside_the_channels_is_logged_without_names(tmp_path, caplog):
    caplog.set_level(logging.INFO, "shazzzbot")
    b = make_bot(tmp_path)
    caplog.clear()
    hit = SimpleNamespace(channel_id=PANEL + 1, guild_id=GUILD, data={},
                          type=discord.InteractionType.application_command,
                          response=SimpleNamespace(send_message=AsyncMock()))
    asyncio.run(b.process_application_commands(hit))
    assert [r.getMessage() for r in caplog.records] == ["command refused: outside the command channels"]


def test_commands_are_answered_only_in_the_configured_commands_channel(tmp_path, monkeypatch):
    seen = []
    async def base(self, interaction, auto_sync=None):
        seen.append(interaction.channel_id)
    monkeypatch.setattr(discord.Bot, "process_application_commands", base)
    b = make_bot(tmp_path, outputs=[Output(41), Output(42)], commands_channel_id=43)
    for target in (PANEL, 41, 42, 43, 44):
        asyncio.run(b.process_application_commands(SimpleNamespace(channel_id=target, guild_id=GUILD, data={})))
    asyncio.run(b.process_application_commands(SimpleNamespace(channel_id=41, guild_id=666)))
    assert seen == [43]
    assert b.command_channels() == {43}


@pytest.mark.parametrize("command_channel", [None, 0])
def test_commands_fall_back_to_all_output_channels_when_not_configured(tmp_path, monkeypatch, command_channel):
    base = AsyncMock()
    monkeypatch.setattr(discord.Bot, "process_application_commands", base)
    b = make_bot(tmp_path, outputs=[Output(41), Output(42)], commands_channel_id=command_channel)
    interactions = [SimpleNamespace(channel_id=target, guild_id=GUILD, data={}) for target in (41, 42, 43)]
    for interaction in interactions:
        asyncio.run(b.process_application_commands(interaction))
    assert [call.args[0] for call in base.await_args_list] == interactions[:2]
    assert b.command_channels() == {41, 42}
    assert b.channels_text() == "<#41>, <#42>"


@pytest.mark.parametrize("target", [PANEL, PANEL + 1])
def test_other_channels_get_a_pointer_not_silence(tmp_path, monkeypatch, target):
    monkeypatch.setattr(discord.Bot, "process_application_commands", AsyncMock())
    b = make_bot(tmp_path, commands_channel_id=43)

    def run(kind, error=None):
        response = SimpleNamespace(send_message=AsyncMock(side_effect=error),
                                   send_autocomplete_result=AsyncMock(side_effect=error))
        asyncio.run(b.process_application_commands(
            SimpleNamespace(channel_id=target, guild_id=GUILD, data={}, type=kind, response=response)))
        return response
    r = run(discord.InteractionType.application_command)
    r.send_message.assert_awaited_once_with("Use this bot's commands in <#43>.", ephemeral=True)
    run(discord.InteractionType.auto_complete).send_autocomplete_result.assert_awaited_once_with(choices=[])
    r = run(discord.InteractionType.component)
    r.send_message.assert_not_awaited()
    r.send_autocomplete_result.assert_not_awaited()
    run(discord.InteractionType.application_command, discordauth.Blocked())
    discord.Bot.process_application_commands.assert_not_awaited()


def test_autocomplete_routes_only_granted_commands_and_filters_exact_targets(tmp_path, monkeypatch):
    b, _ = cmd_bot(tmp_path)
    b.cfg.restart_allow = ["*"]
    b.containers = [Container("one", "web-private", "running", ""),
                    Container("two", "web", "running", "")]
    docker = next(command for command in b.pending_application_commands if command.name == "docker")

    async def dispatch(interaction, auto_sync=None):
        await docker.invoke_autocomplete_callback(discord.AutocompleteContext(b, interaction))

    sdk = AsyncMock(side_effect=dispatch)
    monkeypatch.setattr(discord.Bot, "process_application_commands", sdk)

    def choices(user, value, target=PANEL):
        hit = SimpleNamespace(channel_id=target, guild_id=GUILD, user=ctx(user).author,
                              type=discord.InteractionType.auto_complete,
                              response=SimpleNamespace(send_autocomplete_result=AsyncMock()),
                              data={"name": "docker", "options": [{"name": "stop", "type": 1, "options": [
                                  {"name": "container", "type": 3, "value": value, "focused": True}]}]})
        asyncio.run(b.process_application_commands(hit))
        selected = hit.response.send_autocomplete_result.await_args.kwargs["choices"]
        return [item.value for item in selected]

    assert choices(STRANGER, "web") == []
    sdk.assert_not_awaited()
    assert choices(OPER, "web") == ["web-private", "web"]
    b.perm_groups = {"team": {"tier": None, "users": [STRANGER], "roles": [], "grants": [
        {"command": "docker stop", "option": "container", "value": "web"}]}}
    assert choices(STRANGER, "w") == ["web"]
    assert choices(STRANGER, "web") == ["web"]
    assert choices(STRANGER, "web", PANEL + 1) == []
    b.maintenance = Mode("work", None, OPER)
    assert choices(STRANGER, "web") == []
    assert sdk.await_count == 3


def test_output_never_posts_to_a_channel_in_another_guild(tmp_path):
    b = make_bot(tmp_path, outputs=[Output(PANEL)])
    ch = channel()
    ch.guild.id = 666
    wire(b, ch)
    asyncio.run(b.refresh())
    ch.send.assert_not_awaited()


def test_output_formats_sections_and_periods_are_independent(tmp_path):
    outputs = [Output(PANEL, {"system": "embed", "apps": "text"}, ["system", "apps"], 600, 30),
               Output(21, {"history": "text"}, ["history"])]
    b = make_bot(tmp_path, outputs=outputs, order=["apps", "system", "history"], image_every=180, edit_every=45)
    async def go():
        await sampled(b)
        first = await b.build()
        second = b._fit(b.boards[1], b._sections)
        return first, second
    first, second = asyncio.run(go())
    assert titles(first) == ["Top Apps", "Unraid System Info"]
    assert len(second) == 1 and second[0].title.startswith("History, last ")
    assert b.main.modes == {"apps": "text", "system": "embed"} and b.boards[1].modes == {"history": "text"}
    assert [(o.image_every, o.edit_every) for o in b.boards] == [(600, 30), (180, 45)]
    b.main.render["system"] = "text"
    assert outputs[0].render["system"] == "embed" and "system" not in b.boards[1].render


def test_output_with_no_available_sections_keeps_a_nonempty_message(tmp_path):
    b = make_bot(tmp_path, outputs=[Output(PANEL, sections=["disks"])])
    embeds = asyncio.run(b.build())
    assert [e.description for e in embeds] == ["No data is available for the selected sections."]
    assert b.image_keys() == ()
    embeds, files = asyncio.run(b.status_reply())
    assert len(embeds) == 1 and not files


def test_history_can_be_a_standalone_output_or_precede_system(tmp_path):
    b = make_bot(tmp_path, outputs=[Output(PANEL, sections=["history"])], order=["history", "system"])
    async def go():
        await sampled(b)
        embeds = await b.build()
        files = await b.image_files()
        assert len(embeds) == 1 and embeds[0].title.startswith("History, last ")
        assert [f.filename for f in files] == ["history.png"]
        b.main.sections = ["system", "history"]
        embeds = await b.build()
        files = await b.image_files()
        assert titles(embeds) == ["History, last 30m", "Unraid System Info"]
        assert [f.filename for f in files] == ["history.png", "system.png"]
        assert files[0].fp.read(8) == b"\x89PNG\r\n\x1a\n"
    asyncio.run(go())


def test_each_output_edits_on_its_own_wall_clock_period(tmp_path, monkeypatch):
    start = 1_800_000_000
    clock = [start + 1]
    monkeypatch.setattr(B.time, "time", lambda: clock[0])
    b = make_bot(tmp_path, outputs=[Output(PANEL, edit_every=30), Output(21, edit_every=120)])
    b._snap = Snapshot()
    stub_render(b, keys=())
    msgs = {cid: edited(MagicMock(id=cid)) for cid in (PANEL, 21)}
    chans = {cid: channel() for cid in msgs}
    for cid, ch in chans.items():
        ch.send.return_value = msgs[cid]
    monkeypatch.setattr(b, "get_channel", chans.get)
    async def go():
        for elapsed in (1, 29, 30, 30, 60, 120, 135):
            clock[0] = start + elapsed
            await b.panel_loop.coro(b)
    asyncio.run(go())
    assert all(ch.send.await_count == 1 for ch in chans.values())
    assert msgs[PANEL].edit.await_count == 3 and msgs[21].edit.await_count == 1


def test_saved_outputs_restore_by_channel_and_wait_for_their_own_period(tmp_path, monkeypatch):
    start = 1_800_000_000
    clock = [start + 45]
    monkeypatch.setattr(B.time, "time", lambda: clock[0])
    state = tmp_path / "data" / "state.json"
    state.parent.mkdir()
    state.write_text(json.dumps({"format": 1, "messages": {str(PANEL): 5, "21": 6}}))
    b = make_bot(tmp_path, outputs=[Output(21, edit_every=120), Output(PANEL, edit_every=30)])
    assert b.main.channel_id == 21 and [o.message_id for o in b.boards] == [6, 5]
    b._snap = Snapshot()
    stub_render(b, keys=())
    msgs = {cid: edited(MagicMock(id=cid)) for cid in (PANEL, 21)}
    chans = {cid: channel() for cid in msgs}
    for cid, ch in chans.items():
        ch.fetch_message.return_value = msgs[cid]
    monkeypatch.setattr(b, "get_channel", chans.get)
    async def go():
        await b.panel_loop.coro(b)
        assert not any(m.edit.await_count for m in msgs.values())
        clock[0] = start + 60
        await b.panel_loop.coro(b)
        assert not any(m.edit.await_count for m in msgs.values())
        clock[0] = start + 75
        await b.panel_loop.coro(b)
        assert msgs[PANEL].edit.await_count == 1 and not msgs[21].edit.await_count
        clock[0] = start + 120
        await b.panel_loop.coro(b)
    asyncio.run(go())
    assert msgs[PANEL].edit.await_count == 2 and msgs[21].edit.await_count == 1
    assert not any(ch.send.await_count for ch in chans.values())


def test_outputs_share_the_upload_floor_and_slow_edits_do_not_starve_images(tmp_path, monkeypatch):
    start = 1_800_000_000
    clock = [start + 1]
    monkeypatch.setattr(B.time, "time", lambda: clock[0])
    monkeypatch.setattr(B.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(prep, "hold", AsyncMock())  # a frozen monotonic clock never ends a real sleep
    b = make_bot(tmp_path, outputs=[Output(PANEL, image_every=60, edit_every=5),
                                   Output(21, image_every=1800, edit_every=600)])
    b._snap = Snapshot()
    stub_render(b)
    msgs = {cid: edited(MagicMock(id=cid)) for cid in (PANEL, 21)}
    chans = {cid: channel() for cid in msgs}
    for cid, ch in chans.items():
        ch.send.return_value = msgs[cid]
    monkeypatch.setattr(b, "get_channel", chans.get)
    async def go():
        await b.panel_loop.coro(b)
        assert chans[PANEL].send.await_args.kwargs["files"] == ["F"]
        chans[21].send.assert_not_awaited()
        for clock[0] in (start + 4, start + IMAGE_FLOOR - 1):
            await b.panel_loop.coro(b)
            chans[21].send.assert_not_awaited()
        clock[0] = start + IMAGE_FLOOR + B.TICK
        await b.panel_loop.coro(b)
        assert chans[21].send.await_args.kwargs["files"] == ["F"]
        msgs[PANEL].edit.assert_not_awaited()
    asyncio.run(go())


def test_saved_output_loads_image_modes_before_its_slow_text_edit(tmp_path, monkeypatch):
    start = 1_800_000_000
    clock = [start + 45]
    monkeypatch.setattr(B.time, "time", lambda: clock[0])
    monkeypatch.setattr(B.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(prep, "hold", AsyncMock())  # a frozen monotonic clock never ends a real sleep
    state = tmp_path / "data" / "state.json"
    state.parent.mkdir()
    state.write_text(json.dumps({"format": 1, "messages": {str(PANEL): 5}, "upload_at": start + 30}))
    b = make_bot(tmp_path, outputs=[Output(PANEL, sections=["history"], image_every=60, edit_every=600)])
    b._snap = Snapshot()
    send = AsyncMock()
    monkeypatch.setattr(b, "_refresh", send)
    async def go():
        await b.panel_loop.coro(b)
        assert b.image_keys() == ("history",)
        send.assert_not_awaited()
        clock[0] = start + 105
        await b.panel_loop.coro(b)
        send.assert_awaited_once()
    asyncio.run(go())


def test_new_section_appears_on_image_period_without_waiting_for_slow_edits(tmp_path, monkeypatch):
    start = 1_800_000_000
    clock = [start + 1]
    monkeypatch.setattr(B.time, "time", lambda: clock[0])
    monkeypatch.setattr(B.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(prep, "hold", AsyncMock())  # a frozen monotonic clock never ends a real sleep
    b = make_bot(tmp_path, outputs=[Output(PANEL, sections=["services"], image_every=60, edit_every=600)],
                 services=[Service("Outside", tcp="host:22")])
    b._snap = Snapshot()
    msg = edited(MagicMock(id=777))
    ch = channel()
    ch.send.return_value = msg
    wire(b, ch)
    async def go():
        await b.panel_loop.coro(b)
        assert ch.send.await_args.kwargs["embeds"][0].description == (
            "No data is available for the selected sections.")
        assert ch.send.await_args.kwargs["files"] == []
        clock[0] = start + 60
        await b.panel_loop.coro(b)
        msg.edit.assert_not_awaited()
        b.svc_results = [Result(panel.FINE, "", "1ms", "N/A", "N/A")]
        clock[0] = start + 120
        await b.panel_loop.coro(b)
        assert [f.filename for f in msg.edit.await_args.kwargs["files"]] == ["services.png"]
        assert msg.edit.await_args.kwargs["embeds"][0].title == "Services"
        upload = b._upload_at
        b.svc_results = []
        await b.refresh()
        assert msg.edit.await_args.kwargs["files"] == [] and msg.edit.await_args.kwargs["attachments"] == []
        assert b._upload_at == upload
    asyncio.run(go())


def test_output_footer_and_private_status_follow_primary_output_options(tmp_path, monkeypatch):
    now = 1_800_000_001
    monkeypatch.setattr(B.time, "time", lambda: now)
    b = make_bot(tmp_path, outputs=[Output(PANEL, {"system": "text"}, ["system"], edit_every=30),
                                   Output(21, {"system": "embed"}, ["system"], edit_every=120)])
    sections = asyncio.run(b.collect())
    first = b._fit(b.main, sections)[0]
    second = b._fit(b.boards[1], sections)[0]
    assert f"Update at {B.view.clock(b._boundary(now, 30), b.tz)}" in first.footer.text
    assert f"Update at {B.view.clock(B.delivery.edit_boundary(b, b.boards[1], now), b.tz)}" in second.footer.text
    embeds, files = asyncio.run(b.status_reply())
    assert len(embeds) == 1 and not files and embeds[0].description
    b._upload_at = B.time.monotonic()
    embeds, files = asyncio.run(b.status_reply())
    assert len(embeds) == 1 and not files and embeds[0].fields


def test_confirm_buttons_and_timeout():
    for index, want in ((0, True), (1, False), (None, False)):
        c = ctx(OPER)
        c.respond.side_effect = press(index)
        assert asyncio.run(C.confirm(c, "Sure?")) is want
        assert c.edit.await_count == (index is None)


def test_confirm_uses_the_deferred_original_for_buttons_and_timeout():
    for index, want in ((0, True), (1, False), (None, False)):
        c = ctx(OPER)

        async def edit(*, content, view, button=index):
            if view is None:
                assert content == "Timed out. Nothing changed."
            else:
                await press(button)(content, view, True)

        c.edit.side_effect = edit
        assert asyncio.run(C.confirm(c, "Sure?", deferred=True)) is want
        c.respond.assert_not_awaited()
        assert c.edit.await_args_list[0].kwargs["content"] == "Sure?"
        assert c.edit.await_count == (2 if index is None else 1)


def test_confirm_only_the_asker_may_press():
    async def go():
        v = C.Confirm(OPER)
        assert [b.label for b in v.children] == ["Confirm", "Cancel"]
        for user in (SimpleNamespace(id=STRANGER), None):
            hit = SimpleNamespace(user=user, response=SimpleNamespace(send_message=AsyncMock()))
            assert not await v.interaction_check(hit)
            hit.response.send_message.assert_awaited_once_with("This prompt is not yours.", ephemeral=True)
        assert await v.interaction_check(SimpleNamespace(user=SimpleNamespace(id=OPER)))
        for done in (False, True):
            hit = SimpleNamespace(response=SimpleNamespace(is_done=lambda d=done: d, send_message=AsyncMock()),
                                  followup=SimpleNamespace(send=AsyncMock()))
            await v.on_error(ValueError("x"), v.children[0], hit)
            (hit.followup.send if done else hit.response.send_message).assert_awaited_once_with(
                C.FAILED, ephemeral=True)
        hit.followup.send.side_effect = discord.HTTPException(MagicMock(status=404), "gone")
        await v.on_error(ValueError("x"), v.children[0], hit)
        assert v.is_finished()
    asyncio.run(go())


def test_a_failed_confirm_press_is_not_consent():
    async def go():
        v = C.Confirm(OPER)
        hit = SimpleNamespace(user=SimpleNamespace(id=OPER),
                              response=SimpleNamespace(edit_message=AsyncMock(side_effect=discord.HTTPException(
                                  MagicMock(status=404), "gone"))))
        try:
            await v.children[0].callback(hit)
        except discord.HTTPException:
            pass
        assert v.ok is None and not v.is_finished()
    asyncio.run(go())


def test_refusals_and_confirm_outcomes_are_logged(tmp_path, caplog):
    caplog.set_level(logging.INFO, "shazzzbot")
    b, _ = cmd_bot(tmp_path)
    caplog.clear()
    assert asyncio.run(C.denied(b, named(STRANGER, "docker restart")))
    assert not asyncio.run(C.denied(b, named(OPER, "docker restart")))
    b.maintenance = Mode("work", None, 7)
    assert asyncio.run(C.denied(b, named(STRANGER, "docker restart")))
    assert asyncio.run(C.denied(b, named(STRANGER, None)))
    for index in (0, 1, None):
        c = named(OPER, "vm")
        c.respond.side_effect = press(index)
        asyncio.run(C.confirm(c, "Sure?"))

    async def failed():
        C.Confirm(OPER, "vm").settled(False)
    asyncio.run(failed())
    assert [r.getMessage() for r in caplog.records] == [
        "command docker restart refused: not allowed", "command docker restart refused: maintenance",
        "command unknown refused: maintenance", "confirm vm: confirmed", "confirm vm: cancelled",
        "confirm vm: timed out", "confirm vm: failed"]


def test_other_user_presses_are_logged_once_a_minute_per_command(caplog, monkeypatch):
    caplog.set_level(logging.INFO, "shazzzbot")
    clock = [1000.0]
    monkeypatch.setattr(C, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    monkeypatch.setattr(C, "_refusal_logged", {})

    async def go():
        views = [C.Confirm(OPER, "vm"), C.Confirm(OPER, "vm"), C.Confirm(OPER, "parity")]
        for when, v in ((1000.0, views[0]), (1059.0, views[1]), (1059.0, views[2]), (1060.0, views[0])):
            clock[0] = when
            hit = SimpleNamespace(user=SimpleNamespace(id=STRANGER), response=SimpleNamespace(send_message=AsyncMock()))
            assert not await v.interaction_check(hit)
    asyncio.run(go())
    assert [r.getMessage() for r in caplog.records] == [
        "confirm vm: refused a press from another user", "confirm parity: refused a press from another user",
        "confirm vm: refused a press from another user"]


def test_refusal_throttle_is_shared_and_keys_command_and_reason(caplog, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(C, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(C, "_refusal_logged", {})
    with caplog.at_level(logging.INFO, logger="shazzzbot"):
        for when in (0.0, 59.0, 60.0):
            clock[0] = when
            C.log_refusal("net ping", "busy", "busy")
            C.log_refusal("net ping", "busy", "busy")
        C.log_refusal("net ping", "cooldown", "cooldown")
        C.log_refusal("net dns", "busy", "dns busy")
    assert [r.getMessage() for r in caplog.records] == ["busy", "busy", "cooldown", "dns busy"]


def test_command_and_button_errors_log_only_the_class(tmp_path, caplog):
    b = make_bot(tmp_path)
    caller = named(OPER, "panel refresh")

    async def go():
        await b.on_application_command_error(caller, discord.DiscordException("private"))
        view = C.Confirm(OPER)
        hit = MagicMock()
        hit.response.is_done.return_value = False
        hit.response.send_message = AsyncMock()
        await view.on_error(ValueError("private"), MagicMock(label="private"), hit)

    with caplog.at_level(logging.ERROR, logger="shazzzbot"):
        asyncio.run(go())
    assert "DiscordException" in caplog.text and "ValueError" in caplog.text
    assert "private" not in caplog.text
    assert all(r.exc_info is None for r in caplog.records)


def test_dispatch_errors_log_only_the_class_and_release_the_board(tmp_path, caplog):
    b = make_bot(tmp_path)
    stub_render(b)
    wire(b, channel())
    b._refresh = AsyncMock(side_effect=RuntimeError("private"))  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR, logger="shazzzbot"):
        asyncio.run(b.refresh())
    assert "panel update in channel 20 failed: RuntimeError" in caplog.text
    assert "private" not in caplog.text and all(r.exc_info is None for r in caplog.records)
    assert not b.main.lock.locked()


def test_relay_transition_categories_never_log_remote_text(tmp_path, monkeypatch, caplog):
    b = make_bot(tmp_path, relays=[relay.Relay("https://private.example:8443", "x" * 32, "a" * 64)])
    monkeypatch.setattr(relay, "ping", AsyncMock(return_value=(panel.CRITICAL, 0, "private exception", None)))
    with caplog.at_level(logging.INFO, logger="shazzzbot"):
        asyncio.run(b._check_nodes(MagicMock()))
    assert "relay 1: certificate mismatch" in caplog.text
    assert "private" not in caplog.text


def test_a_failed_command_is_logged_and_answered(tmp_path, caplog):
    b = make_bot(tmp_path)
    for fails in (False, True):
        c = ctx(OPER)
        if fails:
            c.respond.side_effect = discord.HTTPException(MagicMock(status=404), "expired")
        asyncio.run(b.on_application_command_error(c, discord.DiscordException("boom")))
        c.respond.assert_awaited_once_with(C.FAILED, ephemeral=True)
    assert caplog.text.count("failed") == 2


def test_close_closes_the_http_session(tmp_path, monkeypatch):
    closed = []

    async def base(self):
        closed.append(True)
    monkeypatch.setattr(discord.Bot, "close", base)
    b = make_bot(tmp_path)
    b.cleanup.cancel = MagicMock()
    asyncio.run(b.close())
    b.http_session = MagicMock(close=AsyncMock())
    b._svc_task = MagicMock()
    monitor = MagicMock(close=AsyncMock())
    b.forges = [monitor]
    b.events.close = MagicMock()
    asyncio.run(b.close())
    b.events.close.assert_called_once_with()
    monitor.close.assert_awaited_once_with()
    b.http_session.close.assert_awaited_once_with()
    b._svc_task.cancel.assert_called_once_with()
    assert b.cleanup.cancel.call_count == 2
    b.cleanup.cancel.assert_called_with()
    assert closed == [True, True]


def test_forges_feed_alerts_and_follow_output_selection_modes_and_order(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    setting = forges.Settings("forgejo", "https://forge.example", "TEST_FORGE_TOKEN", ("owner/repo",), ("ci",))
    b = make_bot(tmp_path, forges=[setting], order=["forges", "system"])
    b._check_release = AsyncMock()
    b.http_session = MagicMock()
    b.http_session.get.return_value = Response({"total_count": 1,
                                               "workflow_runs": [{"status": "failure", "updated": DATE}]})

    async def go():
        sections = await b.collect()
        again = await b.collect()
        assert [s.key for s in sections] == [s.key for s in again]
        return sections

    sections = asyncio.run(go())
    assert sections[0].key == "forge_0"
    b.http_session.get.assert_called_once()
    issue = sections[0].issues[0]
    assert issue[0] == panel.CRITICAL and "owner/repo fail" in issue[1]
    system = next(s for s in sections if s.key == "system")
    assert issue[1] in str(system)
    b.main.sections = ["forges"]
    for mode in ("text", "embed", "image"):
        b.main.render = {"forges": mode}
        embeds = b._fit(b.main, sections)
        assert len(embeds) == 1 and embeds[0].title == sections[0].title
        assert b.main.modes == {"forge_0": mode}
        assert TOKEN not in str(embeds[0].to_dict())
    assert b._wants_images(b.main)
    b.forges = []
    b.main.modes = {}
    assert not b._wants_images(b.main)
