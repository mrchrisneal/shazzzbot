import asyncio
import json
import logging
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import discord
import pytest

from shazzzbot import commands as C
from shazzzbot import helperclient as H
from shazzzbot import paritycmd as P
from shazzzbot import unraidapi_models as models
from shazzzbot.commands import confirm as real_confirm
from shazzzbot.unraid import Array, Parity
from tests.botkit import OPER, STRANGER, VIEWER, cmd_bot, ctx, make_bot, press, wire

ADMIN = 7


def array(running=False, paused=False, action="check P", **values):
    parity = Parity(action, running, paused, 10, 123.4, 1, 0, 0, 0,
                    resync_pos=int(running), resync=int(running and not paused))
    return Array("array", "7.3.4", "STARTED", False, replace(parity, **values))


@pytest.mark.parametrize("status", ["NEVER_RUN", "RUNNING", "PAUSED"])
def test_api_derived_parity_never_authorizes_a_parity_action(status):
    reading = models.parse_parity({"parityCheckStatus": {
        "status": status, "running": None, "paused": None, "progress": 0, "correcting": None,
    }})
    current = Array("fixture-unraid", "7.3.3", "STARTED", None, reading)
    for action in ("start", "pause", "resume", "cancel"):
        assert P.refusal(current, action) == "state unavailable"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    bot, commands = cmd_bot(tmp_path)
    bot.cfg.perms = {**bot.cfg.perms, "admin": {"users": [ADMIN]}}
    bot.cfg.helper = H.Settings("/socket/helper.sock", "TEST_HELPER_KEY")
    bot.parity_log.begin = AsyncMock(return_value=True)
    bot.parity_log.notice = AsyncMock()
    bot.audit = AsyncMock(return_value=True)
    monkeypatch.setattr(P, "array", AsyncMock(return_value=array()))
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=True))
    monkeypatch.setattr(H, "act", AsyncMock(return_value=H.Result(0, [], False, 0.1)))
    return bot, commands


def call(commands, action, *args, who=ADMIN, guild=None):
    c = ctx(who) if guild is None else ctx(who, guild=guild)
    asyncio.run(commands["parity " + action].callback(c, *args))
    return c


@pytest.mark.parametrize("action", ["start", "pause", "resume", "cancel"])
@pytest.mark.parametrize("who,guild", [(VIEWER, None), (OPER, None), (STRANGER, None), (ADMIN, 999)])
def test_admin_only_in_configured_guild(setup, action, who, guild):
    bot, commands = setup
    c = call(commands, action, who=who, guild=guild)
    c.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
    H.act.assert_not_awaited()
    P.array.assert_not_awaited()
    bot.audit.assert_not_awaited()


@pytest.mark.parametrize("action", P.VERBS)
def test_api_mode_refuses_parity_writes_before_reading_or_requesting_confirmation(setup, action):
    bot, commands = setup
    bot.cfg.host_source = "api"
    c = call(commands, action)
    c.respond.assert_awaited_once_with(
        "Parity is read-only in API mode. Helper-backed changes need a rollout decision.", ephemeral=True)
    P.array.assert_not_awaited()
    H.act.assert_not_awaited()
    C.confirm.assert_not_awaited()
    bot.audit.assert_not_awaited()


def test_helper_audit_and_confirmation_are_required(setup):
    bot, commands = setup
    settings, bot.cfg.helper = bot.cfg.helper, None
    assert call(commands, "start").respond.await_args.args[0] == "The host helper is not set up."
    bot.cfg.helper = settings
    wire(bot)
    assert call(commands, "start").respond.await_args.args[0] == C.NO_AUDIT
    wire(bot, audit_ch=MagicMock(spec=discord.TextChannel))
    C.confirm.return_value = False
    call(commands, "start")
    H.act.assert_not_awaited()
    bot.audit.assert_not_awaited()


@pytest.mark.parametrize("action,current,text", [
    ("start", None, "unavailable"), ("start", replace(array(), state="STOPPED"), "not started"),
    ("start", array(True), "already running"), ("pause", array(), "No parity check"),
    ("resume", array(), "No parity check"), ("cancel", array(), "No parity check"),
    ("pause", array(True, True), "already paused"), ("resume", array(True), "not paused"),
])
def test_wrong_state_refuses_before_confirmation(setup, action, current, text):
    _, commands = setup
    P.array.return_value = current
    c = call(commands, action)
    c.defer.assert_awaited_once_with(ephemeral=True)
    c.respond.assert_not_awaited()
    assert text in c.edit.await_args.kwargs["content"]
    C.confirm.assert_not_awaited()
    H.act.assert_not_awaited()


@pytest.mark.parametrize("button", [0, 1, None])
def test_defers_before_array_read_and_uses_only_the_original(setup, monkeypatch, button):
    bot, commands = setup
    monkeypatch.setattr(C, "confirm", real_confirm)
    c = ctx(ADMIN)
    reading, release = asyncio.Event(), asyncio.Event()

    async def read(_):
        reading.set()
        await release.wait()
        return array()

    async def edit(*, content, view=None, **_):
        if view is not None:
            await press(button, ADMIN)(content, view, True)

    async def run():
        task = asyncio.create_task(commands["parity start"].callback(c))
        try:
            await asyncio.wait_for(reading.wait(), 2)
            c.defer.assert_awaited_once_with(ephemeral=True)
            c.edit.assert_not_awaited()
            bot.audit.assert_not_awaited()
            H.act.assert_not_awaited()
        finally:
            release.set()
            await task

    monkeypatch.setattr(P, "array", read)
    c.edit.side_effect = edit
    asyncio.run(run())
    c.respond.assert_not_awaited()
    assert c.edit.await_args_list[0].kwargs["content"].startswith("Start a parity check")
    if button == 0:
        H.act.assert_awaited_once()
        assert c.edit.await_args.kwargs["content"] == "Parity start requested."
    else:
        H.act.assert_not_awaited()
        bot.audit.assert_not_awaited()
        if button is None:
            c.edit.assert_awaited_with(content="Timed out. Nothing changed.", view=None)
        else:
            c.edit.assert_awaited_once()


@pytest.mark.parametrize("action", ["start", "pause", "resume", "cancel"])
@pytest.mark.parametrize("operation", ["recon D", "recon P", "clear", "unknown", "", "checker"])
@pytest.mark.parametrize("after", [False, True])
def test_other_resync_operations_are_never_touched_before_or_after_confirm(setup, action, operation, after):
    bot, commands = setup
    running = action != "start"
    before = array(running, action == "resume")
    bad = array(running, action == "resume", operation)
    P.array.side_effect = [before, bad] if after else [bad]
    c = call(commands, action)
    assert c.edit.await_args.kwargs["content"] == P.OTHER
    H.act.assert_not_awaited()
    bot.audit.assert_not_awaited()


@pytest.mark.parametrize("action,operation,correct", [("start", "nocorrect", False), ("start", "check", True),
                                                    ("pause", "pause", False), ("resume", "resume", False),
                                                    ("cancel", "cancel", False)])
@pytest.mark.parametrize("kind", ["check", "check P", "check P Q"])
def test_success_correct_mapping_audit_order_log_and_tracking(setup, action, operation, correct, kind, caplog):
    bot, commands = setup
    P.array.return_value = array(action != "start", action == "resume", kind)
    order = []

    async def audit(user, text):
        order.append(text)
        return True

    async def act(*args):
        order.append("helper")
        return H.Result(0, [], False, 0.2)

    bot.audit.side_effect = audit
    H.act.side_effect = act
    with caplog.at_level(logging.INFO, logger="shazzzbot.paritycmd"):
        c = call(commands, action, *([correct] if action == "start" else []))
    assert H.act.await_args.args == (bot.cfg.helper, "parity." + operation, {})
    assert order == [f"is {P.VERBS[action]} parity", "helper", f"parity {action}: success"]
    assert c.edit.await_args.kwargs["content"] == f"Parity {action} requested."
    assert c.edit.await_args.kwargs["allowed_mentions"].to_dict()["parse"] == []
    assert "success in" in caplog.text and "socket" not in caplog.text
    if action == "start":
        assert ("with corrections" if correct else "no corrections") in C.confirm.await_args.args[1]
    if action in ("start", "resume"):
        bot.parity_log.begin.assert_awaited_once_with(c.channel, action)
    else:
        bot.parity_log.notice.assert_awaited_once_with(action)


def test_fresh_state_is_rechecked_and_failed_audit_stops_action(setup):
    bot, commands = setup
    P.array.side_effect = [array(), array(True)]
    assert "already running" in call(commands, "start").edit.await_args.kwargs["content"]
    P.array.side_effect = None
    bot.audit.return_value = False
    assert call(commands, "start").edit.await_args.kwargs["content"] == C.NO_AUDIT
    H.act.assert_not_awaited()


def test_lock_and_permissions_are_rechecked_before_the_starting_audit(setup, monkeypatch, caplog):
    bot, commands = setup
    monkeypatch.setattr(C, "locked", Mock(side_effect=[False, True]))
    with caplog.at_level(logging.INFO, logger="shazzzbot.paritycmd"):
        assert call(commands, "start").edit.await_args.kwargs["content"] == P.LOCKED
    assert "parity start refused after confirm: locked" in caplog.text
    H.act.assert_not_awaited()
    bot.audit.assert_not_awaited()
    monkeypatch.setattr(C, "locked", lambda *_args: False)

    async def confirm(*_args, **_kwargs):
        bot.cfg.perms["admin"] = {}
        return True

    C.confirm.side_effect = confirm
    assert call(commands, "start").edit.await_args.kwargs["content"] == "Not allowed."
    H.act.assert_not_awaited()
    bot.audit.assert_not_awaited()


@pytest.mark.parametrize("reason,text", [("refused", "enabled list"), ("busy", "busy"),
                                       ("timeout", "may still complete; check the parity state"),
                                       ("unreachable", "could not complete"), ("malformed", "could not complete")])
def test_helper_failures_are_clean_audited_and_do_not_start_tracking(setup, reason, text, caplog):
    bot, commands = setup
    H.act.side_effect = H.Error("private key or socket path", reason=reason)
    with caplog.at_level(logging.INFO, logger="shazzzbot.paritycmd"):
        c = call(commands, "start")
    assert text in c.edit.await_args.kwargs["content"]
    assert bot.audit.await_args.args[1] == f"parity start: {reason}"
    assert "private" not in caplog.text and "key" not in caplog.text and "socket" not in caplog.text
    bot.parity_log.begin.assert_not_awaited()


def test_nonzero_exit_and_result_audit_or_log_failure_are_reported(setup):
    bot, commands = setup
    H.act.return_value = H.Result(7, ["private output"], True, 1)
    c = call(commands, "start")
    assert c.edit.await_args.kwargs["content"] == "Parity action failed (exit 7)."
    assert "private output" not in c.edit.await_args.kwargs["content"]
    assert bot.audit.await_args.args[1] == "parity start: exit 7"
    bot.parity_log.begin.assert_not_awaited()
    H.act.return_value = H.Result(0, [], False, 0)
    bot.audit.side_effect = [True, False]
    bot.parity_log.begin.return_value = False
    c = call(commands, "start")
    assert c.edit.await_args.kwargs["content"].endswith("Live log unavailable. Audit logging failed.")


@pytest.fixture
def live(tmp_path, monkeypatch):
    bot = make_bot(tmp_path)
    bot._connection.user = SimpleNamespace(id=42)
    clock = SimpleNamespace(wall=time.time(), mono=100.0)
    monkeypatch.setattr(P, "time", SimpleNamespace(time=lambda: clock.wall, monotonic=lambda: clock.mono))
    message = SimpleNamespace(id=20, channel=SimpleNamespace(id=10), author=SimpleNamespace(id=42),
                              content=P.TITLE + "\nold", edit=AsyncMock())
    channel = SimpleNamespace(id=10, guild=SimpleNamespace(id=bot.cfg.guild_id), send=AsyncMock(return_value=message),
                              fetch_message=AsyncMock(return_value=message))
    bot.get_channel = lambda _cid: channel
    monkeypatch.setattr(bot.parity_log, "start", lambda: None)
    monkeypatch.setattr(P, "array", AsyncMock(return_value=array(True)))
    return bot, channel, message, clock


def test_live_progress_buckets_edit_throttle_and_twenty_line_cap(live):
    bot, channel, message, clock = live
    log = bot.parity_log

    async def go():
        assert await log.begin(channel, "start")
        await log.tick()
        assert not message.edit.await_count
        assert "10% - 123.4 MB/s" in log.record["lines"][-1]
        initial = len(log.record["lines"])
        P.array.return_value = array(True, pct=14.9)
        clock.mono += 10
        await log.tick()
        assert len(log.record["lines"]) == initial and not message.edit.await_count
        P.array.return_value = array(True, pct=15.1)
        clock.mono += 10
        await log.tick()
        assert message.edit.await_count == 1 and "15%" in log.record["lines"][-1]
        for i in range(30):
            log.add(f"event {i}")
        assert len(log.record["lines"]) == 20 and log.record["lines"][0].endswith("event 10")
        assert len(log.content()) < 2000

    asyncio.run(go())
    channel.send.assert_awaited_once()
    assert channel.send.await_args.args[0].startswith(P.TITLE + "\n")
    assert channel.send.await_args.kwargs["allowed_mentions"].to_dict()["parse"] == []
    saved = json.loads(Path(bot.cfg.state_file).read_text())["parity_log"]
    assert set(saved) == {"channel", "message", "started", "last_pct", "lines"}
    assert saved["last_pct"] == 15 and len(saved["lines"]) == 20


@pytest.mark.parametrize("exit,outcome", [(0, "Completed"), (-4, "Cancelled"), (1, "Failed")])
def test_live_completion_uses_exit_and_error_counts(live, exit, outcome):
    bot, channel, message, clock = live

    async def go():
        await bot.parity_log.begin(channel, "start")
        await bot.parity_log.tick()
        P.array.return_value = array(last_end=int(clock.wall) + 1, last_exit=exit, last_errors=12)
        clock.mono += 20
        await bot.parity_log.tick()

    asyncio.run(go())
    assert f"{outcome}; errors 12; exit {exit}." in message.edit.await_args.kwargs["content"]
    assert bot.parity_log.record is None


@pytest.mark.parametrize("action", ["pause", "cancel"])
def test_other_command_appends_final_line_to_existing_log_without_edit_burst(live, action):
    bot, channel, message, clock = live

    async def go():
        await bot.parity_log.begin(channel, "start")
        await bot.parity_log.notice(action)
        assert not message.edit.await_count
        clock.mono += 20
        await bot.parity_log.tick()

    asyncio.run(go())
    assert P.DONE[action] + "." in message.edit.await_args.kwargs["content"]
    assert bot.parity_log.record is None and channel.send.await_count == 1


def test_restart_restores_and_edits_the_same_owned_message(live):
    bot, channel, message, clock = live

    async def go():
        await bot.parity_log.begin(channel, "start")
        other = make_bot(Path(bot.cfg.state_file).parent.parent)
        other._connection.user = SimpleNamespace(id=42)
        other.get_channel = lambda _cid: channel
        assert other.parity_log.record["message"] == 20
        await other.parity_log.tick()
        assert not message.edit.await_count and not channel.fetch_message.await_count
        clock.mono += 20
        await other.parity_log.tick()
        channel.fetch_message.assert_awaited_once_with(20)
        assert message.edit.await_count == 1
        await other.parity_log.close()

    asyncio.run(go())
    assert channel.send.await_count == 1


def test_missing_message_drops_saved_tracking(live):
    bot, channel, _, _ = live

    async def go():
        await bot.parity_log.begin(channel, "start")
        bot.parity_log.message = None
        bot.parity_log.edited = -float("inf")
        bot.parity_log.dirty = True
        channel.fetch_message.side_effect = discord.NotFound(MagicMock(status=404, reason="gone"), "gone")
        await bot.parity_log.flush()

    asyncio.run(go())
    assert bot.parity_log.record is None


@pytest.mark.parametrize("case", ["owner", "title", "guild"])
def test_recovery_never_edits_an_unrelated_message_or_guild(live, case):
    bot, channel, message, _ = live

    async def go():
        await bot.parity_log.begin(channel, "start")
        bot.parity_log.message = None
        bot.parity_log.edited = -float("inf")
        bot.parity_log.dirty = True
        if case == "owner":
            message.author.id = 99
        elif case == "title":
            message.content = "other content"
        else:
            channel.guild.id = 999
        await bot.parity_log.flush()

    asyncio.run(go())
    assert bot.parity_log.record is None and not message.edit.await_count


def test_live_paused_timeout_and_initial_state_lag(live):
    bot, channel, message, clock = live

    async def go():
        await bot.parity_log.begin(channel, "start")
        P.array.return_value = array()
        await bot.parity_log.tick()
        assert bot.parity_log.active
        P.array.return_value = array(True, True)
        clock.mono += 20
        await bot.parity_log.tick()
        assert "Paused." in message.edit.await_args.kwargs["content"]
        await bot.parity_log.begin(channel, "resume")
        clock.wall += P.LIFETIME
        clock.mono += 20
        await bot.parity_log.tick()
        assert "48 h time limit" in message.edit.await_args.kwargs["content"]
        assert bot.parity_log.record is None

    asyncio.run(go())


@pytest.mark.parametrize("raw", [[], {}, {"channel": "bad"}, {"channel": 1, "message": 2, "started": float("nan"),
                                                           "last_pct": 0, "lines": ["x"]}])
def test_restore_rejects_invalid_state(raw):
    assert P.restore(raw) is None
    assert P.restore(None) is None


def test_live_errors_do_not_leak_and_retries_are_throttled(live, caplog):
    bot, channel, message, clock = live

    async def go():
        channel.send.side_effect = TimeoutError("private")
        assert not await bot.parity_log.begin(channel, "start")
        channel.send.side_effect = None
        await bot.parity_log.begin(channel, "start")
        message.edit.side_effect = TimeoutError("private")
        clock.mono += 20
        await bot.parity_log.tick()
        assert message.edit.await_count == 1
        await bot.parity_log.tick()
        assert message.edit.await_count == 1
        message.edit.side_effect = None
        clock.mono += 20
        await bot.parity_log.tick()

    with caplog.at_level(logging.WARNING, logger="shazzzbot.paritycmd"):
        asyncio.run(go())
    assert "private" not in caplog.text and message.edit.await_count == 2


def test_live_loop_lifecycle_and_poll_error(live, monkeypatch):
    bot, _, _, _ = live
    monkeypatch.undo()
    monkeypatch.setattr(P, "POLL", 0.001)
    entered = asyncio.Event()

    async def broken():
        entered.set()
        raise ValueError("private")

    async def go():
        bot.parity_log.record = {"lines": []}
        monkeypatch.setattr(bot.parity_log, "tick", broken)
        bot.parity_log.start()
        task = bot.parity_log.task
        bot.parity_log.start()
        assert bot.parity_log.task is task
        await entered.wait()
        await bot.parity_log.close()
        assert task.done()

    asyncio.run(go())


def test_resume_before_a_pending_pause_edit_reuses_the_one_log(live):
    bot, channel, message, clock = live

    async def go():
        await bot.parity_log.begin(channel, "start")
        await bot.parity_log.notice("pause")
        await bot.parity_log.begin(channel, "resume")
        assert channel.send.await_count == 1 and not message.edit.await_count
        clock.mono += 20
        await bot.parity_log.tick()

    asyncio.run(go())
    text = message.edit.await_args.kwargs["content"]
    assert "Paused." in text and "Resumed." in text and bot.parity_log.active


def test_protocol_mismatch_logs_only_the_expected_and_received_versions(setup, caplog):
    _, commands = setup
    H.act.side_effect = H.ProtocolMismatch(H.PROTOCOL, 2)
    with caplog.at_level(logging.WARNING, logger="shazzzbot.paritycmd"):
        call(commands, "start")
    assert f"expected {H.PROTOCOL}, received 2" in caplog.text


@pytest.mark.parametrize("error", [None, OSError("private path"), ValueError("private contents")])
def test_array_read_returns_state_or_a_clean_failure(monkeypatch, caplog, error):
    current = array()
    read = Mock(return_value=current, side_effect=error)
    monkeypatch.setattr(P.unraid, "read", read)
    bot = SimpleNamespace(cfg=SimpleNamespace(host_source="files", emhttp="/private/emhttp"))
    with caplog.at_level(logging.WARNING, logger="shazzzbot.paritycmd"):
        result = asyncio.run(P.array(bot))
    read.assert_called_once_with("/private/emhttp")
    assert result is (current if error is None else None)
    assert "private" not in caplog.text
    if error is not None:
        assert "parity state unavailable: " + type(error).__name__ in caplog.text


def test_restore_rejects_a_timestamp_too_large_for_float_conversion(caplog):
    raw = {"channel": 10, "message": 20, "started": 10**400, "last_pct": -1, "lines": ["12:00 Started."]}
    with caplog.at_level(logging.WARNING, logger="shazzzbot.paritycmd"):
        assert P.restore(raw) is None
    assert "invalid or expired" in caplog.text


def test_save_failure_keeps_pending_log_in_memory_without_leaking_details(live, monkeypatch, caplog):
    bot, channel, _, _ = live

    async def run():
        await bot.parity_log.begin(channel, "start")
        monkeypatch.setattr(bot, "_save_state", Mock(side_effect=OSError("private storage path")))
        bot.parity_log.add("Still running.")

    with caplog.at_level(logging.WARNING, logger="shazzzbot.paritycmd"):
        asyncio.run(run())
    assert bot.parity_log.record["lines"][-1].endswith("Still running.") and bot.parity_log.dirty
    assert "parity log state could not be saved" in caplog.text and "private" not in caplog.text


def test_an_empty_tracker_has_no_poll_notice_or_save_side_effects(live, monkeypatch):
    bot, _, _, _ = live
    save = Mock()
    monkeypatch.setattr(bot, "_save_state", save)
    tracker = P.Live(bot)

    async def run():
        tracker.add("Not recorded.")
        await tracker.notice("cancel")
        await tracker.tick()
        tracker.start()
        await tracker._run()
        await tracker.close()

    asyncio.run(run())
    assert tracker.dump() is None and tracker.content() == P.TITLE and tracker.task is None
    save.assert_not_called()
    P.array.assert_not_awaited()


def test_begin_recovers_an_existing_message_before_reusing_the_log(live, monkeypatch):
    bot, channel, message, clock = live

    async def run():
        await bot.parity_log.begin(channel, "start")
        tracker = P.Live(bot, bot.parity_log.dump())
        monkeypatch.setattr(tracker, "start", lambda: None)
        bot.parity_log = tracker
        clock.mono += 20
        assert await tracker.begin(channel, "resume")
        assert tracker.message is message and tracker.record["lines"][-1].endswith("Resumed.")

    asyncio.run(run())
    channel.fetch_message.assert_awaited_once_with(20)
    assert channel.send.await_count == 1 and message.edit.await_count == 1


def test_a_new_check_in_the_same_channel_resets_start_time_and_progress(live):
    bot, channel, _, clock = live

    async def run():
        await bot.parity_log.begin(channel, "start")
        await bot.parity_log.tick()
        assert bot.parity_log.record["last_pct"] == 10
        clock.wall += 60
        assert await bot.parity_log.begin(channel, "start")

    asyncio.run(run())
    assert bot.parity_log.record["started"] == clock.wall and bot.parity_log.record["last_pct"] == -1
    assert channel.send.await_count == 1 and not bot.parity_log.observed


@pytest.mark.parametrize("failure", [False, True])
def test_moving_to_another_channel_finishes_the_old_log_before_posting(live, failure):
    bot, channel, message, clock = live
    next_message = SimpleNamespace(id=21, channel=SimpleNamespace(id=11))
    next_channel = SimpleNamespace(id=11, send=AsyncMock(return_value=next_message))

    async def run():
        await bot.parity_log.begin(channel, "start")
        if failure:
            message.edit.side_effect = TimeoutError("private")
        clock.mono += 20
        assert await bot.parity_log.begin(next_channel, "resume") is not failure

    asyncio.run(run())
    assert "continued in another channel" in message.edit.await_args.kwargs["content"]
    if failure:
        next_channel.send.assert_not_awaited()
        assert bot.parity_log.record["channel"] == 10 and not bot.parity_log.active
    else:
        next_channel.send.assert_awaited_once()
        assert bot.parity_log.record["channel"] == 11 and bot.parity_log.active


def test_a_second_notice_after_pause_does_not_duplicate_the_terminal_line(live):
    bot, channel, _, _ = live

    async def run():
        await bot.parity_log.begin(channel, "start")
        await bot.parity_log.notice("pause")
        before = bot.parity_log.dump()
        await bot.parity_log.notice("pause")
        assert bot.parity_log.dump() == before

    asyncio.run(run())


def test_recovery_fetches_a_channel_missing_from_the_discord_cache(live):
    bot, channel, message, clock = live

    async def run():
        await bot.parity_log.begin(channel, "start")
        bot.parity_log.message = None
        bot.parity_log.dirty = True
        bot.get_channel = lambda _cid: None
        bot.fetch_channel = AsyncMock(return_value=channel)
        clock.mono += 20
        await bot.parity_log.flush()

    asyncio.run(run())
    bot.fetch_channel.assert_awaited_once_with(10)
    channel.fetch_message.assert_awaited_once_with(20)
    message.edit.assert_awaited_once()


def test_an_edit_outage_warns_once_then_recovers_after_two_failed_attempts(live, caplog):
    bot, channel, message, clock = live

    async def run():
        await bot.parity_log.begin(channel, "start")
        message.edit.side_effect = TimeoutError("private")
        for _ in range(2):
            clock.mono += 20
            await bot.parity_log.tick()
        assert message.edit.await_count == 2 and bot.parity_log.warned and bot.parity_log.dirty
        message.edit.side_effect = None
        clock.mono += 20
        await bot.parity_log.tick()

    with caplog.at_level(logging.WARNING, logger="shazzzbot.paritycmd"):
        asyncio.run(run())
    assert caplog.text.count("parity log edit failed") == 1 and "private" not in caplog.text
    assert message.edit.await_count == 3 and not bot.parity_log.warned and not bot.parity_log.dirty


def test_missing_array_data_keeps_tracking_without_inventing_a_completion(live):
    bot, channel, message, clock = live

    async def run():
        await bot.parity_log.begin(channel, "start")
        P.array.return_value = None
        clock.mono += 20
        await bot.parity_log.tick()

    asyncio.run(run())
    assert bot.parity_log.active and bot.parity_log.record["lines"][-1].endswith("Started.")
    message.edit.assert_not_awaited()


def test_a_new_array_operation_ends_only_the_parity_log(live):
    bot, channel, message, clock = live

    async def run():
        await bot.parity_log.begin(channel, "start")
        P.array.return_value = array(True, action="recon D")
        clock.mono += 20
        await bot.parity_log.tick()

    asyncio.run(run())
    assert "Parity check ended; another array operation is running." in message.edit.await_args.kwargs["content"]
    assert bot.parity_log.record is None


def test_overflowing_host_progress_is_not_rendered_as_a_percentage(live):
    bot, channel, message, clock = live
    current = P.unraid.build({"mdState": "STARTED", "mdResyncAction": "check P", "mdResync": "1",
                              "mdResyncPos": str(10**307), "mdResyncSize": "1"}, {})
    assert current.parity.pct == float("inf")

    async def run():
        await bot.parity_log.begin(channel, "start")
        P.array.return_value = current
        clock.mono += 20
        await bot.parity_log.tick()

    asyncio.run(run())
    assert "Running." in message.edit.await_args.kwargs["content"]
    assert "%" not in message.edit.await_args.kwargs["content"] and bot.parity_log.record["last_pct"] == -1


@pytest.mark.parametrize("observed", [False, True])
def test_a_stopped_check_without_a_matching_end_time_has_unknown_outcome(live, observed):
    bot, channel, message, clock = live

    async def run():
        await bot.parity_log.begin(channel, "start")
        if observed:
            await bot.parity_log.tick()
        else:
            clock.wall += 30
        P.array.return_value = array()
        clock.mono += 20
        await bot.parity_log.tick()

    asyncio.run(run())
    assert "Stopped; outcome unavailable." in message.edit.await_args.kwargs["content"]
    assert "Completed" not in message.edit.await_args.kwargs["content"] and bot.parity_log.record is None


def test_the_background_loop_exits_naturally_after_recording_completion(live, monkeypatch):
    bot, channel, message, clock = live
    monkeypatch.setattr(P, "POLL", 0)

    async def run():
        await bot.parity_log.begin(channel, "start")
        tracker = P.Live(bot, bot.parity_log.dump())
        bot.parity_log = tracker
        P.array.return_value = array(last_end=int(clock.wall) + 1)
        clock.mono += 20
        tracker.start()
        await asyncio.wait_for(tracker.task, 1)
        assert tracker.task.done() and tracker.record is None
        await tracker.close()

    asyncio.run(run())
    assert "Completed; errors 0; exit 0." in message.edit.await_args.kwargs["content"]


# --- logging and review follow-ups ---

@pytest.mark.parametrize("current, reason", [
    (None, "state unavailable"), (replace(array(), state="STOPPED"), "array not started"),
    (array(action="recon P"), "other operation"), (array(True), "already running")])
def test_refusals_before_confirm_log_fixed_reasons(setup, caplog, current, reason):
    _, commands = setup
    P.array.return_value = current and replace(current, name="tower-secret")
    with caplog.at_level(logging.INFO, logger="shazzzbot.paritycmd"):
        c = call(commands, "start")
    assert c.edit.await_args.kwargs["content"] == P.REFUSALS[reason]
    assert f"parity start refused: {reason}" in caplog.text and "tower-secret" not in caplog.text


@pytest.mark.parametrize(("pos", "resync", "reason"), [
    ("0", "100", "already running"), ("-1", "0", "state unavailable"),
    ("0", "-1", "state unavailable"), (None, "0", "state unavailable"), ("0", "bad", "state unavailable"),
])
def test_start_requires_two_valid_zero_counters(setup, pos, resync, reason):
    _, commands = setup
    values = {"mdState": "STARTED", "mdResyncAction": "check P"}
    values.update({name: value for name, value in (("mdResyncPos", pos), ("mdResync", resync)) if value is not None})
    P.array.return_value = P.unraid.build(values, {})
    assert call(commands, "start").edit.await_args.kwargs["content"] == P.REFUSALS[reason]
    C.confirm.assert_not_awaited()
    H.act.assert_not_awaited()


def test_missing_helper_and_audit_channel_refusals_are_logged(setup, caplog):
    bot, commands = setup
    with caplog.at_level(logging.INFO, logger="shazzzbot.paritycmd"):
        bot.cfg.helper, helper = None, bot.cfg.helper
        call(commands, "start")
        bot.cfg.helper = helper
        bot.audit_channel = lambda: None
        call(commands, "start")
    assert "parity start refused: no helper" in caplog.text
    assert "parity start refused: no audit channel" in caplog.text


def test_refusal_after_confirm_and_failed_audit_are_logged(setup, caplog):
    bot, commands = setup
    P.array.side_effect = [array(True), array()]
    with caplog.at_level(logging.INFO, logger="shazzzbot.paritycmd"):
        assert call(commands, "pause").edit.await_args.kwargs["content"] == P.REFUSALS["not running"]
        P.array.side_effect = None
        bot.audit.return_value = False
        call(commands, "start")
    assert "parity pause refused after confirm: not running" in caplog.text
    assert "parity start refused after confirm: audit failed" in caplog.text


def test_outcome_is_audited_even_when_the_reply_edit_fails(setup):
    bot, commands = setup
    c = ctx(ADMIN)
    c.edit.side_effect = discord.HTTPException(MagicMock(status=500, reason="x"), "x")
    with pytest.raises(discord.HTTPException):
        asyncio.run(commands["parity start"].callback(c))
    assert bot.audit.await_args.args[1] == "parity start: success"


def test_forbidden_edit_drops_tracking(live, caplog):
    bot, channel, message, clock = live

    async def go():
        await bot.parity_log.begin(channel, "start")
        bot.parity_log.add("x")
        message.edit.side_effect = discord.Forbidden(MagicMock(status=403, reason="no"), "no")
        clock.mono += 20
        await bot.parity_log.flush()

    with caplog.at_level(logging.INFO, logger="shazzzbot.paritycmd"):
        asyncio.run(go())
    assert bot.parity_log.record is None and "not editable (Forbidden); tracking dropped" in caplog.text


def test_live_add_logs_at_debug_and_final_results_at_info(live, caplog):
    bot, channel, _, clock = live

    async def go():
        await bot.parity_log.begin(channel, "start")
        P.array.return_value = array(last_end=int(clock.wall) + 1, last_exit=-4, last_errors=3)
        clock.mono += 20
        await bot.parity_log.tick()

    with caplog.at_level(logging.DEBUG, logger="shazzzbot.paritycmd"):
        asyncio.run(go())
    assert "parity log line: Cancelled; errors 3; exit -4." in caplog.text
    assert "parity check ended: cancelled, errors 3, exit -4" in caplog.text


def test_unavailable_outcome_is_logged(live, caplog):
    bot, channel, _, clock = live

    async def go():
        await bot.parity_log.begin(channel, "start")
        clock.wall += 30
        P.array.return_value = array()
        await bot.parity_log.tick()

    with caplog.at_level(logging.INFO, logger="shazzzbot.paritycmd"):
        asyncio.run(go())
    assert "parity check ended: outcome unavailable" in caplog.text


def test_uncaught_task_termination_is_logged(live, monkeypatch, caplog):
    bot, _, _, _ = live
    monkeypatch.undo()
    monkeypatch.setattr(P, "POLL", 0)

    async def broken():
        raise KeyError("private")

    async def go():
        bot.parity_log.record = {"lines": []}
        monkeypatch.setattr(bot.parity_log, "tick", broken)
        bot.parity_log.start()
        await asyncio.gather(bot.parity_log.task, return_exceptions=True)
        await asyncio.sleep(0)
        bot.parity_log.start()
        await bot.parity_log.close()

    with caplog.at_level(logging.ERROR, logger="shazzzbot.paritycmd"):
        asyncio.run(go())
    assert caplog.text.count("parity log task stopped: KeyError") == 1
    assert "private" not in caplog.text


@pytest.mark.parametrize("change", ["locked", "revoked"])
def test_changes_during_the_starting_audit_still_stop_the_action(setup, monkeypatch, change):
    bot, commands = setup

    async def audit(*_args):
        if change == "locked":
            monkeypatch.setattr(C, "locked", lambda *_: True)
        else:
            bot.cfg.perms["admin"] = {}
        return True

    bot.audit.side_effect = audit
    text = call(commands, "start").edit.await_args.kwargs["content"]
    assert text == (P.LOCKED if change == "locked" else "Not allowed.")
    bot.audit.assert_awaited_once()
    H.act.assert_not_awaited()


@pytest.mark.parametrize(("unknown", "action"), [
    ({"running": None}, "cancel"), ({"running": None}, "pause"),
    ({"paused": None}, "pause"), ({"paused": None}, "resume")])
def test_unknown_running_or_paused_state_refuses_the_dependent_actions(unknown, action):
    current = array(True)
    current = replace(current, parity=replace(current.parity, **unknown))
    assert P.refusal(current, action) == "state unavailable"
    assert P.refusal(replace(current, parity=replace(current.parity, running=True, paused=False)), action) != (
        "state unavailable")


def test_a_check_not_yet_seen_running_gets_a_grace_window_before_it_is_called_stopped(live):
    bot, channel, message, clock = live

    async def run():
        await bot.parity_log.begin(channel, "start")
        P.array.return_value = array()
        clock.wall += 29
        clock.mono += 20
        await bot.parity_log.tick()
        assert bot.parity_log.active and "Stopped" not in str(message.edit.await_args)
        clock.wall += 1
        clock.mono += 20
        await bot.parity_log.tick()

    asyncio.run(run())
    assert "Stopped; outcome unavailable." in message.edit.await_args.kwargs["content"]


def test_an_array_reading_without_a_parity_action_keeps_tracking(live):
    bot, channel, message, clock = live

    async def run():
        await bot.parity_log.begin(channel, "start")
        P.array.return_value = array(action=None)
        clock.wall += 60
        clock.mono += 20
        await bot.parity_log.tick()

    asyncio.run(run())
    assert bot.parity_log.active and "Stopped" not in str(message.edit.await_args)
