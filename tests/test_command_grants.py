import asyncio
import copy
import inspect
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from shazzzbot import commands as C
from shazzzbot import dockercmd, helperclient, maintenance, netcmd, paritycmd, perms
from shazzzbot.docker import Container
from shazzzbot.unraid import Array, Parity
from tests.botkit import GUILD, cmd_bot, ctx
from tests.command_context import bind

USER, ROOT = 720, 721
WEB = Container("c1", "web", "running", "Up", project="apps")
DB = Container("c2", "db", "running", "Up", project="apps")
OWN = Container("c3", "bot", "running", "Up", project="shazzzbot")


@pytest.fixture
def ready(tmp_path, monkeypatch):
    bot, commands = cmd_bot(tmp_path)
    bot.cfg.perms = {"admin": {"users": [ROOT]}}
    bot.cfg.restart_allow = ["web", "db"]
    bot.cfg.restart_groups = {"apps": ["web", "db"]}
    bot.cfg.helper = helperclient.Settings("/socket/helper.sock", "TEST_HELPER_KEY")
    bot.containers = [WEB, DB, OWN]
    bot.docker.list = AsyncMock(return_value=bot.containers)
    bot.docker.start, bot.docker.stop = AsyncMock(), AsyncMock()
    bot.parity_log.begin, bot.parity_log.notice = AsyncMock(return_value=True), AsyncMock()
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=True))
    monkeypatch.setattr(C.restarts, "confirm", AsyncMock(return_value=True))
    monkeypatch.setattr(dockercmd.socket, "gethostname", lambda: OWN.id)
    monkeypatch.setattr(paritycmd, "array", AsyncMock(return_value=Array(
        "array", "7.3.4", "STARTED", False, Parity("check P", False, False, 0, 0, 0, 0, 0, 0,
                                                 resync_pos=0, resync=0))))
    monkeypatch.setattr(helperclient, "act", AsyncMock(return_value=helperclient.Result(0, [], False, 0.1)))
    monkeypatch.setattr(netcmd, "resolve", AsyncMock())
    return bot, commands


def grant(bot, key, option=None, value=None):
    row = {"command": key}
    if option is not None:
        row.update(option=option, value=value)
    bot.perm_groups = {"team": {"tier": None, "users": [USER], "roles": [], "grants": [row]}}


def required(command):
    options = {option.name: option.input_type.value for option in command.options}
    return [({4: 1, 5: False, 9: SimpleNamespace(id=722)}.get(options[name], "x"))
            for name, parameter in inspect.signature(command.callback).parameters.items()
            if name != "ctx" and parameter.default is inspect.Parameter.empty]


def test_every_privileged_leaf_reaches_the_real_gate_and_denies_empty_groups_and_wrong_guild(ready):
    bot, commands = ready
    for groups in ({}, None, {"empty": {"tier": None, "users": [USER], "roles": [], "grants": []}}):
        bot.perm_groups = groups
        for key, command in commands.items():
            if bot.floors[key] is None:
                continue
            for context in (ctx(USER), ctx(ROOT, guild=GUILD + 1)):
                asyncio.run(command.callback(context, *required(command)))
                assert context.respond.await_args.args[0] == "Not allowed.", key
    bot.audit.assert_not_awaited()
    bot.docker.restart.assert_not_awaited()
    helperclient.act.assert_not_awaited()


def test_missing_context_never_gets_a_file_admin_fallback_and_about_is_guild_bound(ready):
    bot, commands = ready
    context = ctx(ROOT)
    context.command = None
    bot.floors["unknown"] = None
    assert not C.can(bot, context)
    context.command = SimpleNamespace(qualified_name="not a command")
    assert not C.can(bot, context)
    context = bind(ctx(USER), commands["about"])
    assert C.can(bot, context)
    context.guild_id += 1
    assert not C.can(bot, context)


def test_one_real_admin_floor_grant_does_not_allow_other_keys_perms_or_maintenance_bypass(ready):
    bot, commands = ready
    grant(bot, "parity start")
    asyncio.run(commands["parity start"].callback(ctx(USER)))
    helperclient.act.assert_awaited_once_with(bot.cfg.helper, "parity.nocorrect", {})
    for key in ("parity cancel", "perms show"):
        context = ctx(USER)
        asyncio.run(commands[key].callback(context))
        assert context.respond.await_args.args[0] == "Not allowed."
    bot.maintenance = maintenance.Mode("work", None, ROOT)
    context = ctx(USER)
    asyncio.run(commands["parity start"].callback(context))
    assert context.respond.await_args.args[0] == maintenance.LOCKED
    assert not C.is_root(bot, context) and not C.tier_allowed(bot, context, "admin")
    assert helperclient.act.await_count == 1


def test_group_tiers_are_composed_but_never_become_root(ready):
    bot, commands = ready
    bot.perm_groups = {"team": {"tier": "admin", "users": [USER], "roles": [], "grants": []}}
    for command in commands.values():
        assert C.can(bot, bind(ctx(USER), command, *required(command)))
    assert C.tier_allowed(bot, ctx(USER), "admin") and not C.is_root(bot, ctx(USER))


def test_exact_strings_and_canonical_numbers_and_booleans_use_only_present_registered_options(ready):
    bot, commands = ready
    grant(bot, "docker restart", "container", "Web")
    assert C.can(bot, bind(ctx(USER), commands["docker restart"], "Web"))
    assert not C.can(bot, bind(ctx(USER), commands["docker restart"], "web"))
    grant(bot, "net port", "port", "443")
    context = bind(ctx(USER), commands["net port"], "example.invalid", 443)
    assert C.can(bot, context)
    valid = copy.deepcopy(context.interaction.data)
    for options in ([], [{"name": "port", "type": 4, "value": True}],
                    [*valid["options"], {"name": "unknown", "type": 3, "value": "x"}],
                    [*valid["options"], valid["options"][-1]],
                    [{"name": "port", "type": 3, "value": "443"}]):
        context.interaction.data = {"name": "port", "options": options}
        assert not C.can(bot, context)
    context.interaction.data = {"name": "net", "options": [{"name": "port", "type": 1,
                                                               "options": valid["options"]}]}
    assert C.can(bot, context)
    grant(bot, "parity start", "correct", "false")
    assert C.can(bot, bind(ctx(USER), commands["parity start"], False))
    assert not C.can(bot, bind(ctx(USER), commands["parity start"]))
    assert not C.can(bot, bind(ctx(USER), commands["parity start"], True))


def test_real_sdk_dispatch_keeps_the_leaf_and_does_not_turn_an_omitted_default_into_a_grant(ready):
    bot, commands = ready
    grant(bot, "parity start", "correct", "false")
    command = commands["parity start"]
    command.callback = command.callback.__wrapped__
    parent = next(item for item in bot.pending_application_commands if item.name == "parity")

    async def invoke(options):
        context = ctx(USER)
        context.bot = bot
        context.interaction.data = {"name": "parity", "options": [{"name": "start", "type": 1,
                                                                     "options": options}]}
        await parent._invoke(context)
        assert context.command is command and context.interaction.data["name"] == "start"
        return context

    asyncio.run(invoke([{"name": "correct", "type": 5, "value": False}]))
    helperclient.act.assert_awaited_once()
    refused = asyncio.run(invoke([]))
    assert refused.respond.await_args.args[0] == "Not allowed."
    assert helperclient.act.await_count == 1


@pytest.mark.parametrize("key", ["docker restart", "docker start", "docker stop"])
@pytest.mark.parametrize("phase", ["confirm", "inventory", "audit"])
def test_single_docker_actions_stop_when_an_exact_grant_is_revoked_during_a_wait(ready, key, phase):
    bot, commands = ready
    if key == "docker start":
        bot.containers = [Container("c1", "web", "exited", "Exited", project="apps"), OWN]
    grant(bot, key, "container", "web")
    context = ctx(USER)

    async def revoke(*args, **_kwargs):
        bot.perm_groups["team"]["grants"].clear()
        return True

    async def listed():
        if phase == "inventory":
            await revoke()
        return bot.containers

    bot.docker.list.side_effect = listed
    if phase == "confirm":
        if key == "docker start":
            context.defer.side_effect = revoke
        else:
            C.confirm.side_effect = revoke
    elif phase == "audit":
        bot.audit.side_effect = revoke
    asyncio.run(commands[key].callback(context, "web"))
    bot.docker.start.assert_not_awaited()
    bot.docker.stop.assert_not_awaited()
    bot.docker.restart.assert_not_awaited()
    assert "Not allowed." in context.edit.await_args.kwargs["content"]


@pytest.mark.parametrize("key,option", [("docker restart-stack", "stack"), ("docker restart-group", "group")])
@pytest.mark.parametrize("phase", ["confirm", "audit", "inventory", "first result"])
def test_batch_restarts_keep_the_selection_grant_and_recheck_every_target(ready, key, option, phase):
    bot, commands = ready
    grant(bot, key, option, "apps")
    context = ctx(USER)

    async def confirm(*args):
        if phase == "confirm":
            bot.perm_groups["team"]["grants"].clear()
        return True

    async def audit(user, text):
        if phase == "audit" and text.startswith("starting ") or phase == "first result" and text == "restarted `web`":
            bot.perm_groups["team"]["grants"].clear()
        return True

    async def listed():
        if phase == "inventory":
            bot.perm_groups["team"]["grants"].clear()
        return bot.containers

    C.restarts.confirm.side_effect = confirm
    bot.audit.side_effect, bot.docker.list.side_effect = audit, listed
    asyncio.run(commands[key].callback(context, "apps"))
    expected = [WEB.id] if phase == "first result" else []
    assert [call.args[0] for call in bot.docker.restart.await_args_list] == expected
    assert "Not allowed." in context.edit.await_args.kwargs["content"] or "Permissions changed" in (
        context.edit.await_args.kwargs["content"])


@pytest.mark.parametrize("key,args", [("vm restart", ("guest",)), ("parity start", ())])
@pytest.mark.parametrize("phase", ["confirm", "audit"])
def test_helper_commands_repeat_command_grants_before_and_after_the_starting_audit(ready, key, args, phase):
    bot, commands = ready
    grant(bot, key)

    async def revoke(*args, **_kwargs):
        bot.perm_groups["team"]["grants"].clear()
        return True

    if phase == "confirm":
        C.confirm.side_effect = revoke
    else:
        bot.audit.side_effect = revoke
    context = ctx(USER)
    asyncio.run(commands[key].callback(context, *args))
    helperclient.act.assert_not_awaited()
    assert context.edit.await_args.kwargs["content"] == "Not allowed."


@pytest.mark.parametrize("key,args", [("net add", ("router.example",)), ("net remove", ("router.example",))])
@pytest.mark.parametrize("phase", ["defer", "audit"])
def test_host_list_changes_recheck_inside_the_lock_and_after_audit(ready, key, args, phase):
    bot, commands = ready
    bot.net_hosts = ["router.example"] if key == "net remove" else []
    old = list(bot.net_hosts)
    bot._save_state = MagicMock()
    grant(bot, key, "host", args[0])

    async def revoke(*args, **_kwargs):
        bot.perm_groups["team"]["grants"].clear()
        return True

    context = ctx(USER)
    if phase == "defer":
        context.defer.side_effect = revoke
    else:
        bot.audit.side_effect = revoke
    asyncio.run(commands[key].callback(context, *args))
    assert context.respond.await_args.args[0] == "Not allowed."
    assert bot.net_hosts == old
    bot._save_state.assert_not_called()


@pytest.mark.parametrize("key,args", [("maintenance on", ("work", 0)), ("maintenance off", ())])
def test_maintenance_writes_recheck_admin_tiers_after_audit(ready, key, args):
    bot, commands = ready
    bot.perm_groups = {"team": {"tier": "admin", "users": [USER], "roles": [], "grants": []}}
    previous = maintenance.Mode("work", None, ROOT) if key.endswith("off") else None
    bot.maintenance = previous
    bot._save_state = MagicMock()

    async def audit(*args):
        bot.perm_groups["team"]["tier"] = None
        return True

    bot.audit.side_effect = audit
    context = ctx(USER)
    asyncio.run(commands[key].callback(context, *args))
    assert bot.maintenance == previous and not bot.maintenance_lock.locked()
    assert context.respond.await_args.args[0] in ("Not allowed.", maintenance.LOCKED)
    bot._save_state.assert_not_called()


@pytest.mark.parametrize("key,args", [("panel refresh", ()), ("charts window", ("12h",))])
def test_deferred_panel_mutations_recheck_their_grant(ready, key, args):
    bot, commands = ready
    grant(bot, key)
    previous = bot.window

    async def revoke(*args, **_kwargs):
        bot.perm_groups["team"]["grants"].clear()

    context = ctx(USER)
    context.defer.side_effect = revoke
    asyncio.run(commands[key].callback(context, *args))
    assert context.respond.await_args.args[0] == "Not allowed."
    bot.refresh.assert_not_awaited()
    assert bot.window == previous


@pytest.mark.parametrize("key", ["status", "update", "blowup"])
def test_other_deferred_commands_stop_if_the_grant_was_removed(ready, key):
    bot, commands = ready
    grant(bot, key)
    bot.cfg.blowup_user_id = ROOT
    context = ctx(USER)
    context.channel = SimpleNamespace(send=AsyncMock())

    async def revoke(**kwargs):
        bot.perm_groups["team"]["grants"].clear()

    context.defer.side_effect = revoke
    asyncio.run(commands[key].callback(context))
    assert context.respond.await_args.args[0] == "Not allowed."
    bot.audit.assert_not_awaited()
    bot.status_reply.assert_not_awaited()
    context.channel.send.assert_not_awaited()


@pytest.mark.parametrize("key,args", [("update", ()), ("charts window", ("12h",)), ("blowup", ())])
def test_panel_commands_stop_when_authority_changes_during_starting_audit(ready, key, args):
    bot, commands = ready
    grant(bot, key)
    bot.cfg.blowup_user_id = ROOT
    bot._check_release = AsyncMock()
    context = ctx(USER)
    context.author.display_name = "Operator"
    context.channel = SimpleNamespace(send=AsyncMock())

    async def revoke(*args):
        bot.perm_groups["team"]["grants"].clear()
        return True

    bot.audit.side_effect = revoke
    asyncio.run(commands[key].callback(context, *args))
    assert context.respond.await_args.args[0] == "Not allowed."
    bot.refresh.assert_not_awaited()
    bot._check_release.assert_not_awaited()
    context.channel.send.assert_not_awaited()


def test_status_does_not_deliver_a_render_after_the_view_grant_is_removed(ready):
    bot, commands = ready
    grant(bot, "status")

    async def rendered():
        bot.perm_groups["team"]["grants"].clear()
        return [], []

    bot.status_reply.side_effect = rendered
    context = ctx(USER)
    asyncio.run(commands["status"].callback(context))
    context.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)


def test_host_autocomplete_uses_tiers_and_never_command_grants(ready):
    bot, commands = ready
    bot.net_hosts = ["router"]
    grant(bot, "net remove")
    complete = commands["net remove"].options[0].autocomplete
    who = SimpleNamespace(id=USER, roles=[])
    context = SimpleNamespace(value="", interaction=SimpleNamespace(user=who, guild_id=GUILD))
    assert asyncio.run(complete(context)) == []
    assert not C.tier_allowed(bot, ctx(USER), "admin")
    assert perms.admin_level(bot.perm_groups["team"], bot.floors)


@pytest.mark.parametrize("key,phase", [("docker start", "confirm"), ("docker stop", "confirm"),
                                      ("docker restart-stack", "confirm"), ("docker start", "inventory"),
                                      ("docker start", "audit")])
def test_a_refusal_is_logged_even_when_the_interaction_reply_has_expired(ready, monkeypatch, caplog, key, phase):
    bot, commands = ready
    monkeypatch.setattr(C, "_refusal_logged", {})
    grant(bot, key)
    context = ctx(USER)
    context.edit.side_effect = discord.HTTPException(SimpleNamespace(status=404, reason="private"), "private")
    if key == "docker start":
        bot.containers = [Container("c1", "web", "exited", "Exited", project="apps"), OWN]
        bot.docker.list.return_value = bot.containers

    async def revoke(*args, **kwargs):
        bot.perm_groups["team"]["grants"].clear()
        return True

    async def listed():
        await revoke()
        return bot.containers

    if phase == "inventory":
        bot.docker.list.side_effect = listed
    elif phase == "audit":
        bot.audit.side_effect = revoke
    elif key.endswith("restart-stack"):
        C.restarts.confirm.side_effect = revoke
    elif key.endswith("stop"):
        C.confirm.side_effect = revoke
    else:
        context.defer.side_effect = revoke
    with caplog.at_level(logging.INFO), pytest.raises(discord.HTTPException):
        asyncio.run(commands[key].callback(context, "apps" if key.endswith("restart-stack") else "web"))
    assert "permission changed" in caplog.text and "private" not in caplog.text
