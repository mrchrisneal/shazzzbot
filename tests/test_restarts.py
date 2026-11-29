import asyncio
import logging
import re
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import discord
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from shazzzbot import commands as C
from shazzzbot import restarts as R
from shazzzbot.docker import PROJECT, Container, Docker
from tests.botkit import OPER, STRANGER, VIEWER, cmd_bot, ctx, named, wire
from tests.command_context import completion

WEB = Container("c1", "web", "running", "Up", project="apps")
DB = Container("c2", "db", "running", "Up", project="apps")
OTHER = Container("c3", "other", "running", "Up", project="apps-other")


@pytest.fixture
def batch(tmp_path, monkeypatch):
    bot, commands = cmd_bot(tmp_path)
    bot.cfg.restart_allow = ["web*", "db"]
    bot.cfg.restart_groups = {"apps": ["web*", "db", "web*"]}
    bot.containers = [WEB, DB, OTHER, Container("c4", "plain", "running", "Up")]
    bot.docker.list = AsyncMock(return_value=list(bot.containers))
    bot.docker.restart = AsyncMock()
    monkeypatch.setattr(R, "confirm", AsyncMock(return_value=True))
    return bot, commands


def test_single_restart_rechecks_the_allowlist_after_fresh_inventory(tmp_path, monkeypatch):
    bot, commands = cmd_bot(tmp_path)
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=True))

    async def inventory():
        bot.cfg.restart_allow = []
        return [WEB]

    bot.docker.list.side_effect = inventory
    caller = ctx(OPER)
    asyncio.run(commands["docker restart"].callback(caller, "web"))
    assert "not in restarts.allow" in caller.edit.await_args.kwargs["content"]
    bot.docker.restart.assert_not_awaited()
    bot.audit.assert_not_awaited()


def test_batch_reports_an_allowlist_change_after_a_successful_restart(batch):
    bot, commands = batch

    async def restarted(_cid):
        bot.cfg.restart_allow = ["web*"]

    bot.docker.restart.side_effect = restarted
    caller = ctx(OPER)
    asyncio.run(commands["docker restart-stack"].callback(caller, "apps"))
    bot.docker.restart.assert_awaited_once_with("c1")
    text = caller.edit.await_args.kwargs["content"]
    assert "Not attempted: `db`" in text
    assert bot.audit.await_args_list[-2].args[1].endswith("no longer in restarts.allow")


def test_batch_skips_a_container_renamed_while_an_earlier_target_restarts(batch):
    bot, commands = batch

    async def restarted(_cid):
        bot.docker.list.return_value = [WEB, Container(DB.id, "renamed", "running", "Up", project="apps")]

    bot.docker.restart.side_effect = restarted
    caller = ctx(OPER)
    asyncio.run(commands["docker restart-stack"].callback(caller, "apps"))
    bot.docker.restart.assert_awaited_once_with(WEB.id)
    assert "Not attempted: `db`" in caller.edit.await_args.kwargs["content"]
    assert bot.audit.await_args_list[-2].args[1].endswith("no longer present in the confirmed selection")


@pytest.mark.parametrize("command", ["docker restart-stack", "docker restart-group"])
def test_selected_containers_restart_once_in_sequence_with_audit(batch, command):
    bot, commands = batch
    bot.containers.append(WEB)
    caller = ctx(OPER)
    active = 0
    events = []
    async def restart(cid):
        nonlocal active
        active += 1
        assert active == 1
        events.append(cid)
        await asyncio.sleep(0)
        active -= 1
    bot.docker.restart.side_effect = restart
    asyncio.run(commands[command].callback(caller, "apps"))
    R.confirm.assert_awaited_once_with(caller, ["web", "db"])
    assert bot.docker.list.await_count == 2
    assert events == ["c1", "c2"]
    caller.edit.assert_awaited_once()
    assert caller.edit.await_args.kwargs["content"] == "Restarted: `web`, `db`\nFailed: none\nNot attempted: none"
    audits = [call.args[1] for call in bot.audit.await_args_list]
    assert audits == [f"starting {command.removeprefix('docker ')} apps (2 containers)",
                      "restarted `web`", "restarted `db`",
                      (f"ended {command.removeprefix('docker ')} apps (2 containers): 2 restarted, 0 failed, "
                       "0 not attempted")]
    assert all(call.args[0] is caller.author for call in bot.audit.await_args_list)
    assert caller.edit.await_args.kwargs["allowed_mentions"].to_dict()["parse"] == []


@pytest.mark.parametrize("user,guild", [(STRANGER, 10), (VIEWER, 10), (OPER, 666)])
@pytest.mark.parametrize("command", ["docker restart-stack", "docker restart-group"])
def test_batch_restarts_require_operate_in_the_configured_guild(batch, command, user, guild):
    bot, commands = batch
    caller = ctx(user, guild=guild)
    asyncio.run(commands[command].callback(caller, "apps"))
    caller.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
    R.confirm.assert_not_awaited()
    bot.docker.list.assert_not_awaited()
    bot.docker.restart.assert_not_awaited()
    bot.audit.assert_not_awaited()


@pytest.mark.parametrize("command", ["docker restart-stack", "docker restart-group"])
def test_any_disallowed_member_refuses_the_whole_selection(batch, command):
    bot, commands = batch
    bot.cfg.restart_allow = ["web*"]
    caller = ctx(OPER)
    asyncio.run(commands[command].callback(caller, "apps"))
    assert caller.respond.await_args.args[0] == "Not in restarts.allow: `db`. Nothing changed."
    mentions = caller.respond.await_args.kwargs["allowed_mentions"]
    assert not mentions.users and not mentions.roles and not mentions.everyone
    R.confirm.assert_not_awaited()
    bot.docker.list.assert_not_awaited()
    bot.docker.restart.assert_not_awaited()
    bot.audit.assert_not_awaited()


@pytest.mark.parametrize("command", ["docker restart-stack", "docker restart-group"])
@pytest.mark.parametrize("name", ["missing", ""])
def test_empty_matches_do_not_change_anything(batch, command, name):
    bot, commands = batch
    caller = ctx(OPER)
    asyncio.run(commands[command].callback(caller, name))
    assert caller.respond.await_args.args[0] == "No containers match."
    R.confirm.assert_not_awaited()
    bot.docker.list.assert_not_awaited()
    bot.docker.restart.assert_not_awaited()
    bot.audit.assert_not_awaited()


@pytest.mark.parametrize("configured", [False, True])
def test_batch_requires_docker_and_an_audit_channel(batch, configured):
    bot, commands = batch
    docker = bot.docker
    if configured:
        wire(bot)
    else:
        bot.docker = None
    caller = ctx(OPER)
    asyncio.run(commands["docker restart-stack"].callback(caller, "apps"))
    assert caller.respond.await_args.args[0] == (C.NO_AUDIT if configured else "Docker is not configured.")
    R.confirm.assert_not_awaited()
    docker.list.assert_not_awaited()
    docker.restart.assert_not_awaited()
    bot.audit.assert_not_awaited()


def test_cancelled_confirmation_does_not_restart_or_audit(batch):
    bot, commands = batch
    R.confirm.return_value = False
    asyncio.run(commands["docker restart-stack"].callback(ctx(OPER), "apps"))
    bot.docker.list.assert_not_awaited()
    bot.docker.restart.assert_not_awaited()
    bot.audit.assert_not_awaited()


@pytest.mark.parametrize("fresh,expected", [
    ([WEB], ["c1"]), ([WEB, Container("new", "db", "running", "Up", project="apps")], ["c1"]),
    ([WEB, Container("c2", "renamed", "running", "Up", project="apps")], ["c1"]),
    ([WEB, Container("c2", "db", "running", "Up", project="elsewhere")], ["c1"]),
    ([WEB, DB, Container("new", "new-app", "running", "Up", project="apps")], ["c1", "c2"])])
def test_confirmation_binds_ids_names_and_stack_membership(batch, fresh, expected):
    bot, commands = batch
    bot.docker.list.return_value = fresh
    caller = ctx(OPER)
    asyncio.run(commands["docker restart-stack"].callback(caller, "apps"))
    assert [call.args[0] for call in bot.docker.restart.await_args_list] == expected
    not_attempted = "none" if len(expected) == 2 else "`db`"
    assert caller.edit.await_args.kwargs["content"].endswith("Failed: none\nNot attempted: " + not_attempted)


def test_confirmation_keeps_a_copy_of_mutable_cached_targets(batch):
    bot, commands = batch
    bot.containers[1] = Container("c2", "db", "running", "Up", project="apps")
    bot.docker.list.return_value = bot.containers
    async def confirmed(*args):
        bot.containers[1].name = "forbidden"
        return True
    R.confirm.side_effect = confirmed
    caller = ctx(OPER)
    asyncio.run(commands["docker restart-stack"].callback(caller, "apps"))
    bot.docker.restart.assert_awaited_once_with("c1")
    assert caller.edit.await_args.kwargs["content"] == "Restarted: `web`\nFailed: none\nNot attempted: `db`"


@pytest.mark.parametrize("error", [aiohttp.ClientError("unavailable"), TimeoutError()])
def test_fresh_list_failure_starts_no_containers_and_reports_not_attempted(batch, error):
    bot, commands = batch
    bot.docker.list.side_effect = error
    caller = ctx(OPER)
    asyncio.run(commands["docker restart-group"].callback(caller, "apps"))
    bot.docker.restart.assert_not_awaited()
    assert caller.edit.await_args.kwargs["content"] == (
        "Restarted: none\nFailed: none\nNot attempted: `web`, `db`"
        "\nThe Docker inventory could not be read; the remaining restarts were stopped."
        "\nNo further restarts were attempted.")
    assert len(bot.audit.await_args_list) == 3


@pytest.mark.parametrize("error", [aiohttp.ClientError("refused"), TimeoutError()])
def test_failed_restart_is_audited_and_the_next_container_is_attempted(batch, error):
    bot, commands = batch
    bot.docker.restart.side_effect = [error, None]
    caller = ctx(OPER)
    asyncio.run(commands["docker restart-group"].callback(caller, "apps"))
    assert [call.args[0] for call in bot.docker.restart.await_args_list] == ["c1", "c2"]
    assert caller.edit.await_args.kwargs["content"] == "Restarted: `db`\nFailed: `web`\nNot attempted: none"
    assert bot.audit.await_args_list[1].args[1] == "restart of `web` FAILED"


def test_failed_start_audit_refuses_all_actions(batch):
    bot, commands = batch
    bot.audit.return_value = False
    caller = ctx(OPER)
    asyncio.run(commands["docker restart-group"].callback(caller, "apps"))
    bot.docker.list.assert_not_awaited()
    bot.docker.restart.assert_not_awaited()
    assert caller.edit.await_args.kwargs["content"] == C.NO_AUDIT


@pytest.mark.parametrize("audits,restarted", [([True, False, True], ["c1"]),
                                           ([True, True, True, False], ["c1", "c2"])])
def test_failed_result_audit_stops_the_sequence_and_failed_end_audit_is_reported(batch, audits, restarted):
    bot, commands = batch
    bot.audit.side_effect = audits
    caller = ctx(OPER)
    asyncio.run(commands["docker restart-group"].callback(caller, "apps"))
    assert [call.args[0] for call in bot.docker.restart.await_args_list] == restarted
    assert "Audit logging failed" in caller.edit.await_args.kwargs["content"]
    if len(restarted) == 1:
        assert "Not attempted: `db`" in caller.edit.await_args.kwargs["content"]
        assert "No further restarts were attempted." in caller.edit.await_args.kwargs["content"]
    else:
        assert "Not attempted: none" in caller.edit.await_args.kwargs["content"]
        assert "No further restarts were attempted." not in caller.edit.await_args.kwargs["content"]


def test_allowlist_is_checked_again_after_confirmation(batch):
    bot, commands = batch
    async def confirmed(*args):
        bot.cfg.restart_allow = ["web"]
        return True
    R.confirm.side_effect = confirmed
    caller = ctx(OPER)
    asyncio.run(commands["docker restart-group"].callback(caller, "apps"))
    bot.docker.restart.assert_awaited_once_with(WEB.id)
    assert "Not attempted: `db`" in caller.edit.await_args.kwargs["content"]


def test_batch_timeout_reports_unconfirmed_names(batch, monkeypatch):
    bot, commands = batch
    monkeypatch.setattr(R, "BATCH_TIMEOUT", 0)
    caller = ctx(OPER)
    asyncio.run(commands["docker restart-group"].callback(caller, "apps"))
    bot.docker.restart.assert_not_awaited()
    assert "Failed: none\nNot attempted: `web`, `db`" in caller.edit.await_args.kwargs["content"]
    assert "timed out" in caller.edit.await_args.kwargs["content"]
    assert bot.audit.await_args_list[-1].args[1].startswith("ended restart-group")


def test_autocomplete_uses_projects_and_configured_group_names(batch):
    bot, commands = batch
    bot.containers += [Container(str(i), str(i), "running", "Up", project=f"project{i}") for i in range(30)]
    bot.containers.append(Container("long", "long", "running", "Up", project="x" * 101))
    bot.cfg.restart_groups.update({f"group{i}": ["web"] for i in range(30)})
    bot.cfg.restart_groups["x" * 101] = ["web"]
    stack, group = commands["docker restart-stack"], commands["docker restart-group"]
    stacks, groups = stack.options[0].autocomplete, group.options[0].autocomplete
    assert asyncio.run(stacks(completion(stack, ctx(OPER), "APPS"))) == ["apps", "apps-other"]
    assert asyncio.run(groups(completion(group, ctx(OPER), "APPS"))) == ["apps"]
    for command in (stack, group):
        names = asyncio.run(command.options[0].autocomplete(completion(command, ctx(OPER), None)))
        assert len(names) == 25 and len(set(names)) == 25 and all(0 < len(name) <= 100 for name in names)


@pytest.mark.parametrize("timed_out,approved", [(False, True), (False, False), (True, None)])
def test_confirmation_is_one_view_with_names_and_no_mentions(monkeypatch, timed_out, approved):
    view = SimpleNamespace(ok=approved, wait=AsyncMock(return_value=timed_out), settled=Mock())
    make_view = Mock(return_value=view)
    monkeypatch.setattr(C, "Confirm", make_view)
    caller = ctx(OPER)
    assert asyncio.run(R.confirm(caller, ["web", "db"])) is bool(approved)
    make_view.assert_called_once_with(OPER, caller.command.qualified_name)
    view.settled.assert_called_once_with(timed_out)
    caller.respond.assert_awaited_once()
    assert caller.respond.await_args.args[0] == "Restart these containers?\n`web`, `db`"
    kwargs = caller.respond.await_args.kwargs
    assert kwargs["view"] is view and kwargs["ephemeral"]
    assert kwargs["allowed_mentions"].to_dict()["parse"] == []
    assert caller.edit.await_count == int(timed_out)


@pytest.mark.parametrize("edit", [False, True])
def test_long_messages_attach_all_details_without_clipping(edit):
    caller = ctx(OPER)
    text = "container\n" * 500
    asyncio.run(R.reply(caller, text, edit=edit))
    caller.respond.assert_awaited_once()
    options = caller.respond.await_args.kwargs
    assert options["ephemeral"] and options["allowed_mentions"].to_dict()["parse"] == []
    attached = options["file"]
    assert attached.fp.read() == text.encode() and attached.filename == "restart-details.txt"
    attached.close()
    assert caller.edit.await_count == int(edit)


def test_container_labels_do_not_allow_markdown_injection():
    assert R.labels(["a`b"]) == "`a'b`"


def test_a_hostile_group_name_audits_as_one_escaped_line(batch):
    bot, commands = batch
    name = "apps\n<@123456789012345678> restarted `everything` **now**"
    bot.cfg.restart_groups = {name: ["web"]}
    asyncio.run(commands["docker restart-group"].callback(ctx(OPER), name))
    audits = [call.args[1] for call in bot.audit.await_args_list]
    shown = "apps \\<@\u200b123456789012345678> restarted \\`everything\\` \\*\\*now\\*\\*"
    assert audits[0] == f"starting restart-group {shown} (1 containers)" and all("\n" not in a for a in audits)


def test_labels_keep_a_typed_name_on_one_line_inside_its_code_span():
    assert R.labels(["we`b\n<@1>", "x" * 150]) == "`we'b <@1>`, `" + "x" * 100 + "`"


def test_single_restart_logs_reasons_and_timed_outcomes_without_names(tmp_path, monkeypatch, caplog):
    bot, commands = cmd_bot(tmp_path)
    confirm = AsyncMock(return_value=True)
    monkeypatch.setattr(C, "confirm", confirm)
    caplog.set_level(logging.INFO, "shazzzbot")
    caplog.clear()

    def run(name="web"):
        asyncio.run(commands["docker restart"].callback(named(OPER, "docker restart"), name))

    run("wolf")
    run("db")
    confirm.return_value = False
    run()
    confirm.return_value = True
    bot.docker.list.return_value = []
    run()
    bot.docker.list.return_value = [WEB]
    bot.audit.return_value = False
    run()
    bot.audit.return_value = True
    monkeypatch.setattr(C, "locked", Mock(side_effect=[False, True]))
    run()
    monkeypatch.setattr(C, "locked", Mock(return_value=False))
    bot.docker.restart.side_effect = TimeoutError()
    run()
    bot.docker.restart.side_effect = None
    run()
    bot.docker.restart.side_effect = ValueError("boom")
    with pytest.raises(ValueError):
        run()
    asyncio.run(commands["docker restart-stack"].callback(named(OPER, "docker restart-stack"), "nope"))
    wire(bot)
    run()
    bot.docker = None
    run()
    messages = [re.sub(r" in \d+ ms$", "", r.getMessage()) for r in caplog.records]
    assert messages == [
        "command docker restart refused: not found", "command docker restart refused: not in restarts.allow",
        "container restart not confirmed", "container restart not found", "container restart audit failed",
        "container restart stopped by maintenance", "container restart failed: TimeoutError",
        "container restart failed", "container restart done", "container restart raised",
        "command docker restart-stack refused: no match", "command docker restart refused: no audit channel",
        "command docker restart refused: docker not configured"]


@pytest.mark.parametrize("error", [aiohttp.ClientError("http://private-proxy.invalid"), TimeoutError()])
def test_batch_failures_log_class_names_only(batch, error, caplog):
    bot, commands = batch
    bot.docker.list.side_effect = error
    bot.docker.restart.side_effect = error
    asyncio.run(commands["docker restart-group"].callback(ctx(OPER), "apps"))
    bot.docker.list.side_effect = None
    asyncio.run(commands["docker restart-group"].callback(ctx(OPER), "apps"))
    assert caplog.text.count(f"failed: {type(error).__name__}") == 3
    assert "proxy" not in caplog.text and "web" not in caplog.text


@pytest.mark.parametrize("error,outcome", [(None, "done"), (TimeoutError(), "failed")])
def test_restart_outcome_precedes_a_failed_reply(tmp_path, monkeypatch, caplog, error, outcome):
    bot, commands = cmd_bot(tmp_path)
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=True))
    bot.docker.restart.side_effect = error
    caller = ctx(OPER)
    caller.edit.side_effect = discord.HTTPException(SimpleNamespace(status=404, reason="private"), "private")
    with caplog.at_level(logging.INFO, logger="shazzzbot"), pytest.raises(discord.HTTPException):
        asyncio.run(commands["docker restart"].callback(caller, "web"))
    bot.docker.restart.assert_awaited_once()
    assert bot.audit.await_count == 2
    assert ("FAILED" in bot.audit.await_args.args[1]) == (error is not None)
    assert f"container restart {outcome} in " in caplog.text
    assert "raised" not in caplog.text and "private" not in caplog.text


@pytest.mark.parametrize("reason", ["permissions", "maintenance"])
def test_a_change_during_the_last_outcome_audit_does_not_claim_restarts_were_stopped(batch, monkeypatch, reason):
    bot, commands = batch
    stopped = [False]
    if reason == "maintenance":
        monkeypatch.setattr(C, "locked", lambda *args: stopped[0])

    async def audit(user, message):
        if message == "restarted `db`":
            stopped[0] = True
            if reason == "permissions":
                bot.cfg.perms = {}
        return True

    bot.audit.side_effect = audit
    caller = ctx(OPER)
    asyncio.run(commands["docker restart-group"].callback(caller, "apps"))
    assert bot.docker.restart.await_count == 2
    assert caller.edit.await_args.kwargs["content"] == (
        "Restarted: `web`, `db`\nFailed: none\nNot attempted: none")


def test_a_cancelled_last_outcome_audit_is_reported_without_claiming_an_action_abort(batch, monkeypatch):
    bot, commands = batch
    monkeypatch.setattr(R, "BATCH_TIMEOUT", 0.02)

    async def audit(user, message):
        if message == "restarted `db`":
            await asyncio.sleep(10)
        return True

    bot.audit.side_effect = audit
    caller = ctx(OPER)
    asyncio.run(commands["docker restart-group"].callback(caller, "apps"))
    text = caller.edit.await_args.kwargs["content"]
    assert "Restarted: `web`, `db`\nFailed: none\nNot attempted: none" in text
    assert "Restart result audit timed out." in text and "Audit logging failed." in text
    assert "No further restarts" not in text and "remaining restarts" not in text
    assert bot.docker.restart.await_count == 2


def test_external_cancellation_records_the_unconfirmed_outcome_audit(batch, monkeypatch):
    bot, _ = batch
    monkeypatch.setattr(C, "can", lambda *args: True)
    caller = ctx(OPER)
    result = R.RunResult()

    async def scenario():
        entered = asyncio.Event()

        async def audit(*args):
            entered.set()
            await asyncio.Event().wait()

        bot.audit.side_effect = audit
        task = asyncio.create_task(R.run(bot, caller, [WEB], "group", "apps", result))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert result.restarted == ["web"]
    assert result.audit_cancelled and result.audit_pending and not result.audit_ok
    assert not result.aborted


def test_batch_refuses_a_member_demoted_while_the_inventory_is_read(batch, monkeypatch):
    bot, commands = batch
    state = {"fetched": 0, "demoted": False}

    async def fetch(_bot, caller):
        state["fetched"] += 1
        return None if state["demoted"] else caller.author

    async def inventory():
        if state["fetched"]:
            state["demoted"] = True
        return list(bot.containers)

    monkeypatch.setattr(C, "fetch_member", fetch)
    bot.docker.list.side_effect = inventory
    caller = ctx(OPER)
    asyncio.run(commands["docker restart-stack"].callback(caller, "apps"))
    bot.docker.restart.assert_not_awaited()
    assert "Permissions changed" in caller.edit.await_args.kwargs["content"]


def test_batch_stops_with_a_reason_when_the_inventory_fails_midway(batch):
    bot, commands = batch
    first, second = replace(WEB, id="a" * 64), replace(DB, id="b" * 64)
    bot.containers = [first, second]
    rows = [{"Id": target.id, "Names": ["/" + target.name], "State": target.state, "Status": target.status,
             "Labels": {PROJECT: target.project}} for target in bot.containers]
    seen = []
    caller = ctx(OPER)

    async def inventory(req):
        seen.append(req.query["all"])
        return web.json_response(rows if len(seen) == 1 else [rows[0], {**rows[1], "Names": []}])

    async def go():
        app = web.Application()
        app.router.add_get("/containers/json", inventory)
        async with TestServer(app) as server, aiohttp.ClientSession() as http:
            client = Docker(str(server.make_url("/")), http)
            bot.docker.list.side_effect = client.list
            await commands["docker restart-stack"].callback(caller, "apps")

    asyncio.run(go())
    assert seen == ["1", "1"]
    bot.docker.restart.assert_awaited_once_with(first.id)
    text = caller.edit.await_args.kwargs["content"]
    assert "Not attempted: `db`" in text and "Docker inventory could not be read" in text
    assert any(call.args[1].startswith("remaining restarts stopped: Docker inventory unavailable")
               for call in bot.audit.await_args_list)


def test_single_restart_stops_when_the_container_is_renamed_during_audit(tmp_path, monkeypatch):
    bot, commands = cmd_bot(tmp_path)
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=True))
    bot.docker.list = AsyncMock(return_value=[WEB])

    async def audit(*_args):
        bot.docker.list.return_value = [Container(WEB.id, "renamed", "running", "Up", project="apps")]
        return True

    bot.audit.side_effect = audit
    caller = ctx(OPER)
    asyncio.run(commands["docker restart"].callback(caller, "web"))
    bot.docker.restart.assert_not_awaited()
    assert "could not be confirmed" in caller.edit.await_args.kwargs["content"]


def test_single_restart_refuses_an_inventory_failure_after_audit(tmp_path, monkeypatch, caplog):
    bot, commands = cmd_bot(tmp_path)
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=True))
    bot.docker.list.side_effect = [[WEB], TimeoutError("private inventory detail")]
    caller = ctx(OPER)
    asyncio.run(commands["docker restart"].callback(caller, "web"))
    assert bot.docker.list.await_count == 2
    bot.docker.restart.assert_not_awaited()
    caller.edit.assert_awaited_once_with(content="`web` could not be confirmed. Nothing changed.")
    assert bot.audit.await_args.args[1] == "restart of `web` stopped: container changed or could not be read"
    assert "docker list failed: TimeoutError" in caplog.text and "private inventory detail" not in caplog.text
