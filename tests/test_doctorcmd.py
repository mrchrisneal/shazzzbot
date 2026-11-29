import asyncio
import logging
from unittest.mock import AsyncMock

import pytest

from shazzzbot import doctor, helperclient, hostsource, unraidapi
from shazzzbot.unraidapi import Operation
from shazzzbot.unraidapi_models import parse_telemetry
from tests.botkit import GUILD, OPER, STRANGER, VIEW_ROLE, VIEWER, cmd_bot, ctx
from tests.test_unraidapi_client import KEY
from tests.test_unraidapi_integration import fixture_response
from tests.test_unraidapi_models import ORIGIN, clock, interface
from tests.test_unraidapi_telemetry import wire

__all__ = ["clock"]

ROOT = 710


@pytest.fixture
def ready(tmp_path, monkeypatch):
    bot, commands = cmd_bot(tmp_path)
    bot.cfg.perms["admin"] = {"users": [ROOT]}
    run = AsyncMock(return_value=[])
    monkeypatch.setattr(doctor, "run", run)
    return bot, commands["doctor"], run


def test_doctor_is_registered_at_admin_floor(ready):
    bot, command, _ = ready
    assert bot.floors["doctor"] == "admin"
    assert command.callback.__dict__["floor"] == "admin"
    assert not command.options


@pytest.mark.parametrize("user,roles,guild", [(STRANGER, [], GUILD), (OPER, [], GUILD),
                                            (VIEWER, [VIEW_ROLE], GUILD), (ROOT, [], 999)])
def test_unauthorized_commands_never_defer_or_read_discord(ready, user, roles, guild):
    _, command, run = ready
    context = ctx(user, roles, guild)
    asyncio.run(command.callback(context))
    context.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
    context.defer.assert_not_awaited()
    run.assert_not_awaited()


def test_clean_command_defers_first_and_responds_privately_without_mentions(ready):
    bot, command, run = ready
    context = ctx(ROOT)

    async def check(b):
        context.defer.assert_awaited_once_with(ephemeral=True)
        assert b is bot
        return []

    run.side_effect = check
    asyncio.run(command.callback(context))
    context.respond.assert_awaited_once()
    assert context.respond.await_args.args == ("No problems found.",)
    assert context.respond.await_args.kwargs["ephemeral"] is True
    assert context.respond.await_args.kwargs["allowed_mentions"].to_dict()["parse"] == []
    bot.audit.assert_not_awaited()


def test_doctor_reports_cached_api_failures_and_expired_telemetry_without_requesting_data(
        tmp_path, clock, monkeypatch, caplog):
    bot, commands = cmd_bot(tmp_path)
    bot.cfg.perms["admin"] = {"users": [ROOT]}
    bot.cfg.host_source = "api"
    monkeypatch.setattr(bot, "get_guild", lambda _gid: None)
    monkeypatch.setattr(hostsource, "time", unraidapi.time)
    responses = fixture_response()
    responses[Operation.NETWORK] = {"network": [interface(KEY)]}
    query = AsyncMock(side_effect=lambda operation: responses[operation])
    monkeypatch.setattr(unraidapi.Client, "_query", query)
    helper = AsyncMock(return_value=parse_telemetry(wire()))
    monkeypatch.setattr(helperclient, "request", helper)

    async def exercise():
        settings = helperclient.Settings("/tmp/fixture.sock", "TEST_HELPER_KEY")
        bot.api_source = await hostsource.ApiSource.start(ORIGIN, helper=settings)
        query.reset_mock()
        helper.reset_mock()
        clock.steady = 26
        context = ctx(ROOT)
        try:
            await commands["doctor"].callback(context)
        finally:
            await bot.close()
        context.defer.assert_awaited_once_with(ephemeral=True)
        for call in context.respond.await_args_list:
            assert call.kwargs["ephemeral"] and call.kwargs["allowed_mentions"].to_dict()["parse"] == []
        return "\n".join(call.args[0] for call in context.respond.await_args_list)

    with caplog.at_level(logging.DEBUG):
        rendered = asyncio.run(exercise())
    assert "Host source - Unraid API (read access ready)" in rendered
    assert "Host metrics - Host helper telemetry" in rendered
    assert "Network - The API returned invalid data." in rendered
    assert "Helper telemetry - No fresh telemetry." in rendered
    assert "Unraid 7.3.3, API 4.37.5-2" in rendered
    assert KEY not in rendered and KEY not in caplog.text and ORIGIN.url not in rendered
    query.assert_not_awaited()
    helper.assert_not_awaited()
    bot.audit.assert_not_awaited()


@pytest.mark.parametrize("phase", ["defer", "run", "page"])
def test_authority_is_rechecked_after_every_wait(ready, phase):
    bot, command, run = ready
    context = ctx(ROOT)

    async def revoke(*args, **kwargs):
        bot.cfg.perms = {}
        return [doctor.Finding("warning", "Role <@&50>", "Review access.")]

    if phase == "defer":
        context.defer.side_effect = revoke
    elif phase == "run":
        run.side_effect = revoke
    else:
        run.return_value = [doctor.Finding("warning", "Role <@&50>", "x" * 200) for _ in range(20)]
        context.respond.side_effect = revoke
    asyncio.run(command.callback(context))
    assert context.respond.await_args.args[0] == "Not allowed."
    if phase == "defer":
        run.assert_not_awaited()
    elif phase == "page":
        assert context.respond.await_count == 2


def test_findings_are_ordered_and_all_pages_are_private(ready):
    _, command, run = ready
    run.return_value = [doctor.Finding("unchecked", "Last", "Retry."),
                        doctor.Finding("warning", "Role <@&50>", "Review access."),
                        doctor.Finding("problem", "Channel <#20>", "Fix access.")]
    context = ctx(ROOT)
    asyncio.run(command.callback(context))
    text = "\n".join(call.args[0] for call in context.respond.await_args_list)
    assert text.index("Problems:") < text.index("Warnings:") < text.index("Unchecked:")
    assert "<#20>" in text and "<@&50>" in text
    assert all(call.kwargs["ephemeral"] and call.kwargs["allowed_mentions"].to_dict()["parse"] == []
               for call in context.respond.await_args_list)
