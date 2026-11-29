import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock
from weakref import WeakValueDictionary

import discord
import pytest

from shazzzbot import commands as C
from shazzzbot import helperclient as H
from shazzzbot import vmcmd as V
from tests.botkit import OPER, STRANGER, VIEWER, cmd_bot, ctx, wire

ADMIN = 7


@pytest.fixture
def setup(tmp_path, monkeypatch):
    bot, commands = cmd_bot(tmp_path)
    bot.cfg.perms = {**bot.cfg.perms, "admin": {"users": [ADMIN]}}
    bot.cfg.helper = H.Settings("/socket/helper.sock", "TEST_HELPER_KEY")
    bot.audit = AsyncMock(return_value=True)
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=True))
    monkeypatch.setattr(H, "act", AsyncMock(return_value=H.Result(0, [], False, 0.1)))
    return bot, commands


def call(commands, action, name="Guest VM", who=ADMIN, guild=None):
    c = ctx(who) if guild is None else ctx(who, guild=guild)
    asyncio.run(commands["vm " + action].callback(c, name))
    return c


@pytest.mark.parametrize("action", V.ACTIONS)
@pytest.mark.parametrize("who,guild", [(VIEWER, None), (OPER, None), (STRANGER, None), (ADMIN, 999)])
def test_every_action_requires_admin_in_configured_guild(setup, action, who, guild):
    bot, commands = setup
    c = call(commands, action, who=who, guild=guild)
    c.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
    bot.audit.assert_not_awaited()
    C.confirm.assert_not_awaited()
    H.act.assert_not_awaited()


@pytest.mark.parametrize("action", V.ACTIONS)
def test_helper_audit_channel_and_confirmation_are_required(setup, action):
    bot, commands = setup
    settings, bot.cfg.helper = bot.cfg.helper, None
    assert call(commands, action).respond.await_args.args[0] == "The host helper is not set up."
    bot.cfg.helper = settings
    wire(bot)
    assert call(commands, action).respond.await_args.args[0] == C.NO_AUDIT
    wire(bot, audit_ch=MagicMock(spec=discord.TextChannel))
    C.confirm.return_value = False
    call(commands, action)
    H.act.assert_not_awaited()
    bot.audit.assert_not_awaited()


@pytest.mark.parametrize("name", ["", "-x", "x/y", ".", "..", "x\n", "x\x7f", "x" * 129])
def test_invalid_name_never_reaches_confirm_audit_or_helper(setup, name):
    bot, commands = setup
    assert "exact VM name" in call(commands, "force-stop", name).respond.await_args.args[0]
    C.confirm.assert_not_awaited()
    bot.audit.assert_not_awaited()
    H.act.assert_not_awaited()


@pytest.mark.parametrize("action,verb,done,prompt", [
    ("start", "starting", "Started", "Start"),
    ("shutdown", "requesting shutdown of", "Shutdown requested for", "Shut down"),
    ("restart", "restarting", "Restarted", "Restart"), ("pause", "pausing", "Paused", "Pause"),
    ("resume", "resuming", "Resumed", "Resume"),
    ("force-stop", "force stopping", "Force stopped", "Force stop (like pulling the power)"),
])
def test_each_action_has_exact_target_prompt_helper_action_and_audits(setup, action, verb, done, prompt, caplog):
    bot, commands = setup
    order = []

    async def audit(user, text):
        order.append(text)
        return True

    async def act(*args):
        order.append("helper")
        return H.Result(0, [], False, 0.5)

    bot.audit.side_effect = audit
    H.act.side_effect = act
    with caplog.at_level(logging.INFO, logger="shazzzbot.vmcmd"):
        c = call(commands, action)
    assert C.confirm.await_args.args == (c, f"{prompt} VM `Guest VM`?")
    assert H.act.await_args.args == (bot.cfg.helper, "vm." + action, {"name": "Guest VM"})
    assert order == [f"is {verb} VM `Guest VM`", "helper", f"VM `Guest VM` {action}: success"]
    assert c.edit.await_args.kwargs["content"] == f"{done} VM `Guest VM`."
    assert c.edit.await_args.kwargs["allowed_mentions"].to_dict()["parse"] == []
    assert "success in" in caplog.text and "Guest VM" not in caplog.text
    option = commands["vm " + action].options[0]
    assert option.name == "name" and option.max_length == 128 and callable(option.autocomplete)


def test_failed_audit_changes_nothing(setup):
    bot, commands = setup
    bot.audit.return_value = False
    assert call(commands, "start").edit.await_args.kwargs["content"] == C.NO_AUDIT
    H.act.assert_not_awaited()


def test_maintenance_and_admin_are_rechecked_after_confirm_before_the_starting_audit(setup, monkeypatch, caplog):
    bot, commands = setup

    async def lock(*_args):
        monkeypatch.setattr(C, "locked", lambda *_args: True)
        return True

    C.confirm.side_effect = lock
    with caplog.at_level(logging.INFO, logger="shazzzbot.vmcmd"):
        assert call(commands, "shutdown").edit.await_args.kwargs["content"] == V.LOCKED
    assert "vm shutdown refused after confirm: locked" in caplog.text and "Guest VM" not in caplog.text
    H.act.assert_not_awaited()
    bot.audit.assert_not_awaited()
    monkeypatch.setattr(C, "locked", lambda *_args: False)

    async def revoked(*_args):
        bot.cfg.perms["admin"] = {}
        return True

    C.confirm.side_effect = revoked
    assert call(commands, "force-stop").edit.await_args.kwargs["content"] == "Not allowed."
    H.act.assert_not_awaited()
    bot.audit.assert_not_awaited()


@pytest.mark.parametrize("reason,text", [("refused", "Check that vm is in its enabled list and the VM name is exact."),
                                       ("busy", "The host helper is busy."),
                                       ("timeout", "The action may still complete; check the VM state."),
                                       ("unreachable", "The host helper could not complete the action.")])
def test_helper_errors_are_safe_and_audited(setup, reason, text, caplog):
    bot, commands = setup
    H.act.side_effect = H.Error("private socket path or key", reason=reason)
    with caplog.at_level(logging.INFO, logger="shazzzbot.vmcmd"):
        c = call(commands, "pause", "Private VM")
    assert text in c.edit.await_args.kwargs["content"]
    assert bot.audit.await_args.args[1] == f"VM `Private VM` pause: {reason}"
    assert "Private VM" not in caplog.text and "private socket" not in caplog.text


def test_failed_result_hides_helper_output_everywhere(setup, caplog):
    bot, commands = setup
    lines = ["/private/guest/image", "token=example-test-value", "@everyone"]
    H.act.return_value = H.Result(7, lines, True, 1)
    with caplog.at_level(logging.DEBUG, "shazzzbot.vmcmd"):
        c = call(commands, "start", "guest`")
    assert c.edit.await_args.kwargs["content"] == "VM action failed (exit 7)."
    assert c.edit.await_args.kwargs["allowed_mentions"].to_dict()["parse"] == []
    assert C.confirm.await_args.args[1] == "Start VM `guest'`?"
    assert H.act.await_args.args[2] == {"name": "guest`"}
    assert bot.audit.await_args.args[1] == "VM `guest'` start: exit 7"
    assert "vm start failed: exit 7" in caplog.text
    for line in lines:
        assert line not in caplog.text and all(line not in call.args[1] for call in bot.audit.await_args_list)


def test_result_audit_failure_is_visible_without_retrying_the_action(setup):
    bot, commands = setup
    bot.audit.side_effect = [True, False]
    c = call(commands, "resume")
    assert c.edit.await_args.kwargs["content"] == "Resumed VM `Guest VM`. Audit logging failed."
    H.act.assert_awaited_once()


def test_one_vm_is_serialized_but_another_vm_can_run_concurrently(setup):
    _, commands = setup
    entered, release = asyncio.Event(), asyncio.Event()
    live = set()
    calls = []

    async def act(settings, action, args):
        name = args["name"]
        assert name not in live
        live.add(name)
        calls.append(name)
        if len(calls) == 1:
            entered.set()
            await release.wait()
        live.remove(name)
        return H.Result(0, [], False, 0)

    H.act.side_effect = act

    async def run():
        first = asyncio.create_task(commands["vm start"].callback(ctx(ADMIN), "one"))
        await entered.wait()
        second = asyncio.create_task(commands["vm pause"].callback(ctx(ADMIN), "one"))
        await commands["vm start"].callback(ctx(ADMIN), "two")
        assert calls == ["one", "two"]
        release.set()
        await asyncio.gather(first, second)

    asyncio.run(run())
    assert calls == ["one", "two", "one"]


def test_completed_vm_locks_are_not_retained(setup):
    bot, _ = setup
    locks = WeakValueDictionary()
    from tests.botkit import commands
    from tests.command_context import bind

    context = bind(ctx(ADMIN), commands(bot)["vm start"], "guest")
    asyncio.run(V.perform(bot, context, "start", "guest", locks))
    assert not locks


def test_protocol_mismatch_is_logged_without_target_or_raw_exception(setup, caplog):
    _, commands = setup
    H.act.side_effect = H.ProtocolMismatch(H.PROTOCOL, 2)
    with caplog.at_level(logging.WARNING, logger="shazzzbot.vmcmd"):
        call(commands, "restart", "Private VM")
    assert f"expected {H.PROTOCOL}, received 2" in caplog.text and "Private VM" not in caplog.text


def test_debug_target_is_bounded_and_uses_repr(setup, caplog):
    _, commands = setup
    with caplog.at_level(logging.DEBUG, logger="shazzzbot.vmcmd"):
        call(commands, "start", "Guest VM")
    assert "target='Guest VM'" in caplog.text


def test_cancellation_releases_the_vm_lock_for_a_waiting_action(setup):
    _, commands = setup
    entered = asyncio.Event()
    calls = 0

    async def act(*_args):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await asyncio.Event().wait()
        return H.Result(0, [], False, 0)

    H.act.side_effect = act

    async def run():
        first = asyncio.create_task(commands["vm start"].callback(ctx(ADMIN), "guest"))
        await entered.wait()
        second = asyncio.create_task(commands["vm shutdown"].callback(ctx(ADMIN), "guest"))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await asyncio.wait_for(second, 1)

    asyncio.run(run())
    assert calls == 2


def test_refusals_log_action_and_fixed_reason_only(setup, caplog):
    bot, commands = setup
    with caplog.at_level(logging.INFO, logger="shazzzbot.vmcmd"):
        call(commands, "start", "-Private VM")
        bot.audit.return_value = False
        call(commands, "pause")
        bot.audit_channel = lambda: None
        call(commands, "resume")
        bot.cfg.helper = None
        call(commands, "restart")
    for line in ("vm start refused: invalid name", "vm pause refused after confirm: audit failed",
                 "vm resume refused: no audit channel", "vm restart refused: no helper"):
        assert line in caplog.text
    assert "Private VM" not in caplog.text and "Guest VM" not in caplog.text


def test_outcome_is_audited_even_when_the_reply_edit_fails(setup):
    bot, commands = setup
    c = ctx(ADMIN)
    c.edit.side_effect = discord.HTTPException(MagicMock(status=500, reason="x"), "x")
    with pytest.raises(discord.HTTPException):
        asyncio.run(commands["vm start"].callback(c, "Guest VM"))
    assert bot.audit.await_args.args[1] == "VM `Guest VM` start: success"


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
    text = call(commands, "force-stop").edit.await_args.kwargs["content"]
    assert text == (V.LOCKED if change == "locked" else "Not allowed.")
    bot.audit.assert_awaited_once()
    H.act.assert_not_awaited()


def test_autocomplete_filters_by_action_allowlist_and_actual_authority(setup, monkeypatch):
    from types import SimpleNamespace

    bot, commands = setup
    bot.vms = {"running": ["Running", " 5"], "paused": ["Paused"], "stopped": ["Stopped", "Other"]}
    bot.cfg.vms_allow = ["Running", "Paused", "Stopped", " 5"]
    bot.cfg.vms_states = ["running"]
    request = AsyncMock()
    monkeypatch.setattr(H, "request", request)

    def context(user=ADMIN, guild=None, value=""):
        who = SimpleNamespace(id=user, roles=[]) if user is not None else None
        return SimpleNamespace(value=value, interaction=SimpleNamespace(
            user=who, guild_id=bot.cfg.guild_id if guild is None else guild))

    async def go():
        for action in V.ACTIONS:
            complete = commands["vm " + action].options[0].autocomplete
            expected = (["Stopped"] if action == "start" else ["Paused"] if action == "resume"
                        else [" 5", "Paused", "Running"])
            assert await complete(context()) == expected
            assert await complete(context(OPER)) == []
            assert await complete(context(None)) == []
            assert await complete(context(guild=999)) == []
            assert await complete(context(value="NIN")) == (["Running"] if action not in ("start", "resume") else [])
        bot.perm_groups = {"limited": {"users": [OPER], "roles": [], "grants": [
            {"command": "vm start", "option": "name", "value": "Stopped"}]}}
        assert await commands["vm start"].options[0].autocomplete(context(OPER)) == ["Stopped"]
        assert await commands["vm pause"].options[0].autocomplete(context(OPER)) == []
        bot.vms = None
        assert await commands["vm start"].options[0].autocomplete(context()) == []
    asyncio.run(go())
    request.assert_not_called()


def test_autocomplete_caps_at_twenty_five_and_keeps_long_names_manual_only(setup):
    from types import SimpleNamespace

    bot, commands = setup
    bot.vms = {"running": [], "paused": [], "stopped": ["V" * 128, *[f"guest{i:02d}" for i in range(40)]]}
    actx = SimpleNamespace(value="", interaction=SimpleNamespace(user=SimpleNamespace(id=ADMIN, roles=[]),
                                                                guild_id=bot.cfg.guild_id))
    choices = asyncio.run(commands["vm start"].options[0].autocomplete(actx))
    assert choices == [f"guest{i:02d}" for i in range(25)]
    assert commands["vm start"].options[0].max_length == 128


def test_api_autocomplete_uses_the_fresh_source_cache_only(setup, monkeypatch):
    from types import SimpleNamespace

    bot, commands = setup
    bot.cfg.host_source = "api"
    bot.vms = {"running": [], "paused": [], "stopped": ["Old"]}
    fresh = {"running": [], "paused": [], "stopped": ["New"]}
    bot.api_source = SimpleNamespace(cached_vms=MagicMock(side_effect=[fresh, None]))
    request = AsyncMock()
    monkeypatch.setattr(H, "request", request)
    actx = SimpleNamespace(value="", interaction=SimpleNamespace(user=SimpleNamespace(id=ADMIN, roles=[]),
                                                                guild_id=bot.cfg.guild_id))
    complete = commands["vm start"].options[0].autocomplete
    assert asyncio.run(complete(actx)) == ["New"]
    assert asyncio.run(complete(actx)) == []
    bot.api_source = None
    assert asyncio.run(complete(actx)) == []
    request.assert_not_called()


def test_vm_allowlist_is_not_an_action_authorization_boundary(setup):
    bot, commands = setup
    bot.cfg.vms_allow = ["Shown only"]
    call(commands, "start", "Not in display filter")
    H.act.assert_awaited_once_with(bot.cfg.helper, "vm.start", {"name": "Not in display filter"})
