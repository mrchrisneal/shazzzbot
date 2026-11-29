import asyncio
import logging
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import discord
import pytest

from shazzzbot import commands as C
from shazzzbot import dockercmd as D
from shazzzbot.docker import Container, Stats
from shazzzbot.maintenance import LOCKED, Mode
from tests.botkit import OPER, STRANGER, VIEWER, cmd_bot, ctx, wire
from tests.command_context import completion

OWN = Container("a" * 64, "bot", "running", "Up", "shazzzbot")
PROXY = Container("b" * 64, "proxy", "running", "Up", "shazzzbot")
WEB = Container("c" * 64, "web", "running", "Up", "apps")
OFF = Container("d" * 64, "off", "exited", "Exited (0)", "apps")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    bot, commands = cmd_bot(tmp_path)
    bot.cfg.restart_allow = ["*"]
    bot.containers = [replace(row) for row in (OWN, PROXY, WEB, OFF)]
    bot.docker.list = AsyncMock(return_value=bot.containers)
    bot.docker.start = AsyncMock()
    bot.docker.stop = AsyncMock()
    bot.docker.stats = AsyncMock(return_value=Stats(3.1, 412 * 1024**2, 32 * 1024**3,
                                                   1024**3, 300 * 1024**2, 2 * 1024**3, 1024**3, 41))
    monkeypatch.setattr(D.socket, "gethostname", lambda: "a" * 12)
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=True))
    return bot, commands


def call(commands, action, name, who=OPER, guild=None):
    caller = ctx(who) if guild is None else ctx(who, guild=guild)
    asyncio.run(commands["docker " + action].callback(caller, name))
    return caller


def edited(caller):
    return caller.edit.await_args.kwargs["content"]


@pytest.mark.parametrize("action", ["start", "stop", "stats"])
@pytest.mark.parametrize("who,guild", [(VIEWER, None), (STRANGER, None), (OPER, 999)])
def test_every_command_denies_unprivileged_and_wrong_guild(setup, action, who, guild):
    bot, commands = setup
    caller = call(commands, action, "web", who, guild)
    caller.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
    bot.docker.list.assert_not_awaited()
    bot.audit.assert_not_awaited()
    C.confirm.assert_not_awaited()


@pytest.mark.parametrize("action", ["start", "stop", "stats"])
def test_every_command_requires_allowlist_docker_audit_channel_and_maintenance(setup, action):
    bot, commands = setup
    bot.cfg.restart_allow = []
    assert "not in restarts.allow" in call(commands, action, "web").respond.await_args.args[0]
    bot.cfg.restart_allow = ["*"]
    wire(bot)
    assert call(commands, action, "web").respond.await_args.args[0] == C.NO_AUDIT
    docker, bot.docker = bot.docker, None
    assert call(commands, action, "web").respond.await_args.args[0] == "Docker is not configured."
    bot.docker = docker
    bot.maintenance = Mode("work", None, 7)
    assert call(commands, action, "web").respond.await_args.args[0] == LOCKED
    docker.list.assert_not_awaited()


def test_stop_cancel_or_timeout_does_nothing(setup):
    bot, commands = setup
    C.confirm.return_value = False
    caller = call(commands, "stop", "web")
    C.confirm.assert_awaited_once_with(caller, "Stop `web`?")
    bot.docker.list.assert_not_awaited()
    bot.docker.stop.assert_not_awaited()
    bot.audit.assert_not_awaited()


@pytest.mark.parametrize("action,name,done", [("start", "off", "Started"), ("stop", "web", "Stopped")])
def test_success_order_mentions_and_info_log(setup, action, name, done, caplog):
    bot, commands = setup
    order = []

    async def fresh():
        order.append("list")
        return bot.containers

    async def audit(user, text):
        order.append(text)
        return True

    async def act(cid):
        order.append("call")
        assert cid == (OFF.id if action == "start" else WEB.id)

    bot.docker.list.side_effect = fresh
    bot.audit.side_effect = audit
    getattr(bot.docker, action).side_effect = act
    with caplog.at_level(logging.INFO, logger="shazzzbot.dockercmd"):
        caller = call(commands, action, name)
    verb = "starting" if action == "start" else "stopping"
    assert order == ["list", f"is {verb} `{name}`", "list", "call", f"{done.lower()} `{name}`"]
    assert edited(caller) == f"{done} `{name}`."
    assert caller.edit.await_args.kwargs["allowed_mentions"].to_dict()["parse"] == []
    assert caller.defer.await_count == int(action == "start")
    assert C.confirm.await_count == int(action == "stop")
    assert "success in" in caplog.text and WEB.id not in caplog.text


@pytest.mark.parametrize("name", ["bot", "proxy"])
def test_stop_refuses_the_entire_own_project(setup, name):
    bot, commands = setup
    assert edited(call(commands, "stop", name)) == "Cannot stop containers in this bot's compose project."
    bot.docker.stop.assert_not_awaited()
    bot.audit.assert_not_awaited()


@pytest.mark.parametrize("own,message", [(None, "Cannot identify this bot's container."),
                                        (replace(OWN, project=""), "This bot has no compose project.")])
def test_stop_fails_closed_without_fresh_identity_or_project(setup, own, message):
    bot, commands = setup
    bot.docker.list.return_value = [WEB] + ([own] if own else [])
    assert edited(call(commands, "stop", "web")).startswith(message)
    bot.docker.stop.assert_not_awaited()
    bot.audit.assert_not_awaited()


def test_stop_uses_fresh_project_not_cached_project(setup):
    bot, commands = setup
    bot.docker.list.return_value = [OWN, replace(WEB, project=OWN.project)]
    assert "bot's compose project" in edited(call(commands, "stop", "web"))
    bot.docker.stop.assert_not_awaited()


@pytest.mark.parametrize("action,name,text", [("start", "web", "already running"),
                                            ("stop", "off", "not running"), ("stats", "off", "not running")])
def test_inappropriate_state_refuses_action(setup, action, name, text):
    bot, commands = setup
    assert text in edited(call(commands, action, name))
    getattr(bot.docker, action).assert_not_awaited()
    bot.audit.assert_not_awaited()


@pytest.mark.parametrize("action,name", [("start", "off"), ("stop", "web")])
def test_audit_failure_and_maintenance_start_during_audit_prevent_call(setup, action, name):
    bot, commands = setup
    bot.audit.return_value = False
    assert edited(call(commands, action, name)) == C.NO_AUDIT
    getattr(bot.docker, action).assert_not_awaited()

    async def audit(*_args):
        bot.maintenance = Mode("work", None, 7)
        return True

    bot.audit.side_effect = audit
    assert edited(call(commands, action, name)) == LOCKED
    getattr(bot.docker, action).assert_not_awaited()


def test_maintenance_and_allowlist_rechecked_after_confirmation(setup):
    bot, commands = setup

    async def confirm(*_args):
        bot.maintenance = Mode("work", None, 7)
        return True

    C.confirm.side_effect = confirm
    assert edited(call(commands, "stop", "web")) == LOCKED
    bot.docker.stop.assert_not_awaited()
    bot.maintenance = None

    async def denied(*_args):
        bot.cfg.restart_allow = []
        return True

    C.confirm.side_effect = denied
    assert "not in restarts.allow" in edited(call(commands, "stop", "web"))
    bot.docker.stop.assert_not_awaited()


def test_allowlist_change_during_audit_prevents_the_write(setup):
    bot, commands = setup

    async def audit(*_args):
        bot.cfg.restart_allow = []
        return True

    bot.audit.side_effect = audit
    assert "not in restarts.allow" in edited(call(commands, "start", "off"))
    bot.docker.start.assert_not_awaited()


def test_stats_rechecks_maintenance_after_inventory_without_audit(setup):
    bot, commands = setup

    async def fresh():
        bot.maintenance = Mode("work", None, 7)
        return bot.containers

    bot.docker.list.side_effect = fresh
    assert edited(call(commands, "stats", "web")) == LOCKED
    bot.docker.stats.assert_not_awaited()
    bot.audit.assert_not_awaited()


@pytest.mark.parametrize("action,name", [("start", "off"), ("stop", "web"), ("stats", "web")])
@pytest.mark.parametrize("error", [TimeoutError(), aiohttp.ClientError("http://secret@private"), OSError("private")])
def test_failures_are_safe_logged_and_mutations_audited(setup, action, name, error, caplog):
    bot, commands = setup
    getattr(bot.docker, action).side_effect = error
    with caplog.at_level(logging.INFO, logger="shazzzbot.dockercmd"):
        assert edited(call(commands, action, name)) == C.FAILED
    assert "failed in" in caplog.text and "secret" not in caplog.text and "private" not in caplog.text
    assert bot.audit.await_count == (0 if action == "stats" else 2)
    if action != "stats":
        assert bot.audit.await_args.args[1] == f"{action} of `{name}` FAILED: {type(error).__name__}"


def test_inventory_failure_missing_target_and_changed_allowlist_fail_closed(setup):
    bot, commands = setup
    bot.docker.list.side_effect = TimeoutError
    assert "could not be confirmed" in edited(call(commands, "start", "off"))
    bot.docker.start.assert_not_awaited()
    bot.docker.list.side_effect = None
    bot.docker.list.return_value = []
    assert "could not be confirmed" in edited(call(commands, "start", "off"))


def test_result_audit_failure_is_reported(setup):
    bot, commands = setup
    bot.audit.side_effect = [True, False]
    caller = call(commands, "start", "off")
    assert edited(caller) == "Started `off`. Audit logging failed."
    bot.docker.start.assert_awaited_once_with(OFF.id)


def test_stats_is_one_ephemeral_response_without_confirmation_or_audit(setup):
    bot, commands = setup
    caller = call(commands, "stats", "web")
    bot.docker.stats.assert_awaited_once_with(WEB.id)
    assert edited(caller) == ("`web` -- CPU 3.1%  RAM 432.0MB/34.4GB  Net down 1.1GB up 314.6MB  "
                              "Disk R 2.1GB W 1.1GB  PIDs 41")
    caller.defer.assert_awaited_once_with(ephemeral=True)
    caller.edit.assert_awaited_once()
    C.confirm.assert_not_awaited()
    bot.audit.assert_not_awaited()


def test_stats_unknown_fields_and_hostile_long_names_are_safe_and_bounded():
    name = "we`b\n<@123456789012345678>" + "x" * 2000
    line = D.stats_line(name, Stats())
    assert "CPU -  RAM -/-  Net down - up -  Disk R - W -  PIDs -" in line
    assert "\n" not in line and line.count("`") == 2 and len(line) < 2000
    values = D.stats_line("x" * 100, Stats(1e38, *([2**64 - 1] * 7)))
    assert len(values) < 2000


def test_autocomplete_filters_state_allowlist_and_caps_at_25(setup):
    bot, commands = setup
    bot.cfg.restart_allow = ["web", "off"]
    for action, names in (("start", ["off"]), ("stop", ["web"]), ("stats", ["web"])):
        command = commands["docker " + action]
        complete = command.options[0].autocomplete
        assert asyncio.run(complete(completion(command, ctx(OPER), None))) == names
        assert asyncio.run(complete(completion(command, ctx(OPER), "W"))) == [name for name in names if "w" in name]
    bot.containers = [Container(str(i), f"web{i}", "exited", "") for i in range(30)]
    bot.containers.append(Container("long", "x" * 101, "exited", ""))
    bot.cfg.restart_allow = ["*"]
    command = commands["docker start"]
    complete = command.options[0].autocomplete
    assert len(asyncio.run(complete(completion(command, ctx(OPER))))) == 25


def refusals(caplog):
    return [r.getMessage().rsplit(" in ", 1)[0] for r in caplog.records if ": refused: " in r.getMessage()]


def test_stop_refusals_log_distinct_reasons_without_names(setup, caplog):
    bot, commands = setup
    caplog.set_level(logging.INFO, "shazzzbot.dockercmd")
    call(commands, "stop", "proxy")
    for rows in ([WEB], [WEB, replace(OWN, project="")]):
        bot.docker.list.return_value = rows
        call(commands, "stop", "web")
    bot.docker.list.return_value = bot.containers
    bot.cfg.restart_allow = ["*"]

    async def denied(*_args):
        bot.cfg.restart_allow = []
        return True

    C.confirm.side_effect = denied
    call(commands, "stop", "web")
    assert refusals(caplog) == ["docker stop: refused: own project", "docker stop: refused: no identity",
                                "docker stop: refused: no project", "docker stop: refused: not in restarts.allow"]
    assert all(name not in caplog.text for name in ("web", "proxy"))


@pytest.mark.parametrize("action,name", [("start", "off"), ("stop", "web")])
def test_the_outcome_is_audited_even_when_the_reply_edit_fails(setup, action, name):
    bot, commands = setup
    caller = ctx(OPER)
    caller.edit.side_effect = discord.HTTPException(SimpleNamespace(status=404, reason="gone"), "expired")
    with pytest.raises(discord.HTTPException):
        asyncio.run(commands["docker " + action].callback(caller, name))
    done = "started" if action == "start" else "stopped"
    assert bot.audit.await_args.args[1] == f"{done} `{name}`"


@pytest.mark.parametrize("action,name", [("start", "off"), ("stop", "web")])
def test_a_maintenance_stop_is_audited_even_when_the_reply_edit_fails(setup, action, name):
    bot, commands = setup

    async def audit(*_args):
        bot.maintenance = Mode("work", None, 7)
        return True

    bot.audit.side_effect = audit
    caller = ctx(OPER)
    caller.edit.side_effect = discord.HTTPException(SimpleNamespace(status=404, reason="gone"), "expired")
    with pytest.raises(discord.HTTPException):
        asyncio.run(commands["docker " + action].callback(caller, name))
    assert bot.audit.await_args.args[1] == f"{action} of `{name}` stopped: maintenance mode"
    getattr(bot.docker, action).assert_not_awaited()


@pytest.mark.parametrize("action,name", [("start", "off"), ("stop", "web")])
def test_container_renamed_during_audit_is_not_changed(setup, action, name):
    bot, commands = setup

    async def audit(*_args):
        bot.docker.list.return_value = [replace(row, name="renamed") if row.name == name else row
                                        for row in bot.containers]
        return True

    bot.audit.side_effect = audit
    assert "could not be confirmed" in edited(call(commands, action, name))
    getattr(bot.docker, action).assert_not_awaited()


@pytest.mark.parametrize(("action", "name"), [("start", "off"), ("stop", "web")])
def test_inventory_failure_after_audit_refuses_the_confirmed_docker_write(setup, action, name, caplog):
    bot, commands = setup
    bot.docker.list.side_effect = [bot.containers, TimeoutError("private inventory detail")]
    caller = call(commands, action, name)
    getattr(bot.docker, action).assert_not_awaited()
    assert bot.docker.list.await_count == 2
    assert edited(caller) == f"`{name}` could not be confirmed. Nothing changed."
    assert bot.audit.await_args.args[1] == f"{action} of `{name}` stopped: container changed or could not be read"
    assert f"docker {action} inventory failed: TimeoutError" in caplog.text
    assert "private inventory detail" not in caplog.text
