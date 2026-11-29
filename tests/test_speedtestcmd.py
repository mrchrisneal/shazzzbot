import asyncio
import copy
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

from shazzzbot import commands as C
from shazzzbot import forge, maintenance, speedtest, speedtestcmd
from tests.botkit import OPER, STRANGER, VIEW_ROLE, VIEWER, cmd_bot, commands
from tests.botkit import ctx as raw_ctx

URL = "http://tracker.example:8765"
RUN_KEY = "fixture-" + "manual-run-token"
READ_KEY = "fixture-" + "results-token"
ADMIN = 7


def ctx(bot, *args, **kwargs):
    from tests.command_context import bind

    return bind(raw_ctx(*args, **kwargs), commands(bot)["speedtest run"])


@pytest.fixture
def ready(tmp_path, monkeypatch):
    bot, _ = cmd_bot(tmp_path)
    bot.cfg.perms = copy.deepcopy(bot.cfg.perms)
    bot.cfg.speedtest_url, bot.cfg.speedtest_run_key, bot.cfg.speedtest_key = URL, RUN_KEY, READ_KEY
    bot.http_session = Mock()
    clock = [1000.0]
    monkeypatch.setattr(speedtestcmd, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(C, "_refusal_logged", {})
    post = AsyncMock()
    monkeypatch.setattr(speedtestcmd.speedtest, "run", post)
    return bot, speedtestcmd.Runner(bot), post, clock


def reply(context):
    return context.respond.await_args.args[0]


def test_registration_and_success_use_the_run_key_and_audit_before_reply(ready, tmp_path, caplog):
    bot, _, post, _ = ready
    from tests.botkit import commands

    callback = commands(bot)["speedtest run"]
    assert bot.floors["speedtest run"] == "operate" and bot.permission_options["speedtest run"] == {}
    bot.speedtest._at = 999.0
    c = ctx(bot, OPER)

    async def audit(*args):
        c.defer.assert_awaited_once_with(ephemeral=True)
        c.respond.assert_not_awaited()
        if args[1] == "requested speedtest run":
            post.assert_not_awaited()
        else:
            post.assert_awaited_once_with(bot.http_session, URL, RUN_KEY)
            assert "speedtest run queued; HTTP 201" in caplog.text
        return True

    bot.audit.side_effect = audit
    with caplog.at_level(logging.INFO, logger="shazzzbot.speedtestcmd"):
        asyncio.run(callback.callback(c))
    assert reply(c) == speedtestcmd.QUEUED
    assert bot.speedtest._at == -float("inf") and bot.audit.await_count == 2
    assert c.respond.await_args.kwargs["ephemeral"] is True
    assert not c.respond.await_args.kwargs["allowed_mentions"].everyone
    assert RUN_KEY not in caplog.text and READ_KEY not in caplog.text


@pytest.mark.parametrize("who,roles,guild", [(STRANGER, (), None), (VIEWER, (VIEW_ROLE,), None), (OPER, (), 666)])
def test_run_denies_without_audit_or_network(ready, who, roles, guild):
    bot, runner, post, _ = ready
    c = ctx(bot, who, roles) if guild is None else ctx(bot, who, roles, guild)
    asyncio.run(runner.handle(c))
    assert reply(c) == "Not allowed."
    c.defer.assert_not_awaited()
    post.assert_not_awaited()
    bot.audit.assert_not_awaited()
    assert not runner.busy


def test_without_a_run_key_the_read_key_queues_the_run(ready):
    bot, runner, post, _ = ready
    bot.cfg.speedtest_run_key = ""
    bot.audit.return_value = True
    c = ctx(bot, OPER)
    asyncio.run(runner.handle(c))
    post.assert_awaited_once_with(bot.http_session, URL, READ_KEY)
    assert reply(c) == speedtestcmd.QUEUED


@pytest.mark.parametrize("reason", ["url", "keys", "session", *sorted(speedtest.RUNNING)])
def test_local_refusals_never_audit_post_or_reserve_cooldown(ready, reason):
    bot, runner, post, _ = ready
    if reason == "url":
        bot.cfg.speedtest_url = ""
    elif reason == "keys":
        bot.cfg.speedtest_run_key = bot.cfg.speedtest_key = ""
    elif reason == "session":
        bot.http_session = None
    else:
        bot.speedtest.state = speedtest.State(speedtest.Result(None, None, None, reason, 1.0))
    c = ctx(bot, OPER)
    asyncio.run(runner.handle(c))
    text = reply(c)
    assert text == (speedtestcmd.NOT_CONFIGURED if reason in ("url", "keys") else
                    "Speedtest failed: unreachable." if reason == "session" else "A speedtest is already running.")
    post.assert_not_awaited()
    bot.audit.assert_not_awaited()
    assert runner.until == -float("inf") and not runner.busy


@pytest.mark.parametrize("audit_result", [False, TimeoutError("private"), aiohttp.ClientError("private"),
                                        OSError("private")])
def test_start_audit_failure_never_posts_and_frees_the_reservation(ready, audit_result, caplog):
    bot, runner, post, _ = ready
    bot.audit.side_effect = audit_result if isinstance(audit_result, Exception) else None
    bot.audit.return_value = audit_result
    c = ctx(bot, OPER)
    asyncio.run(runner.handle(c))
    assert reply(c) == C.NO_AUDIT and "private" not in caplog.text
    post.assert_not_awaited()
    assert not runner.busy and runner.until == -float("inf")


def test_cooldown_expires_exactly_at_ten_minutes(ready):
    bot, runner, post, clock = ready
    asyncio.run(runner.handle(ctx(bot, OPER)))
    assert runner.until == 1600.0
    clock[0] = 1599.1
    c = ctx(bot, OPER)
    asyncio.run(runner.handle(c))
    assert reply(c) == "Speedtest is on cooldown for 1 second."
    assert post.await_count == 1 and bot.audit.await_count == 2
    clock[0] = 1600.0
    asyncio.run(runner.handle(ctx(bot, OPER)))
    assert post.await_count == 2 and runner.until == 2200.0


def test_separate_bots_have_independent_admission_and_cooldown(ready, tmp_path):
    first, runner, post, _ = ready
    other, _ = cmd_bot(tmp_path / "other")
    other.cfg.speedtest_url, other.cfg.speedtest_run_key = URL, RUN_KEY
    other.http_session = Mock()
    second = speedtestcmd.Runner(other)
    asyncio.run(runner.handle(ctx(first, OPER)))
    asyncio.run(second.handle(ctx(other, OPER)))
    assert post.await_count == 2 and runner.until == second.until == 1600.0
    assert first.audit.await_count == other.audit.await_count == 2


def test_a_failed_poll_does_not_erase_a_known_running_test(ready):
    bot, runner, post, _ = ready
    bot.speedtest.state = speedtest.State(speedtest.Result(None, None, None, "running", 1.0), "unreachable")
    c = ctx(bot, OPER)
    asyncio.run(runner.handle(c))
    assert reply(c) == "A speedtest is already running."
    bot.audit.assert_not_awaited()
    post.assert_not_awaited()


@pytest.mark.parametrize("change", ["maintenance", "permissions", "url", "key", "session", "running"])
def test_revocation_or_config_change_during_the_audit_stops_the_request(ready, change):
    bot, runner, post, _ = ready

    async def audit(*_):
        if change == "maintenance":
            bot.maintenance = maintenance.Mode("work", None, ADMIN)
        elif change == "permissions":
            bot.cfg.perms["operate"]["users"] = []
        elif change == "url":
            bot.cfg.speedtest_url = "http://other.example"
        elif change == "key":
            bot.cfg.speedtest_run_key = ""
        elif change == "session":
            bot.http_session = None
        else:
            bot.speedtest.state = speedtest.State(speedtest.Result(None, None, None, "running", 1.0))
        return True

    bot.audit.side_effect = audit
    c = ctx(bot, OPER)
    asyncio.run(runner.handle(c))
    assert reply(c) == {"maintenance": maintenance.LOCKED, "permissions": "Not allowed.",
                        "url": "Speedtest settings changed. Run the command again.",
                        "key": "Speedtest settings changed. Run the command again.",
                        "session": "Speedtest failed: unreachable.",
                        "running": "A speedtest is already running."}[change]
    post.assert_not_awaited()
    assert bot.audit.await_count == 2 and not runner.busy and runner.until == -float("inf")


def test_concurrent_calls_do_not_wait_or_send_a_second_audit(ready):
    bot, runner, post, _ = ready

    async def go():
        entered, release = asyncio.Event(), asyncio.Event()

        async def audit(*args):
            if args[1] == "requested speedtest run":
                entered.set()
                await release.wait()
            return True

        bot.audit.side_effect = audit
        first = asyncio.create_task(runner.handle(ctx(bot, OPER)))
        await entered.wait()
        assert runner.busy
        second = ctx(bot, OPER)
        await runner.handle(second)
        assert reply(second) == "A manual speedtest request is already in progress."
        assert bot.audit.await_count == 1
        post.assert_not_awaited()
        release.set()
        await first

    asyncio.run(go())
    assert not runner.busy and post.await_count == 1


@pytest.mark.parametrize("when", ["audit", "post"])
def test_cancellation_frees_admission_without_cooldown(ready, when):
    bot, runner, post, _ = ready

    async def go():
        entered = asyncio.Event()

        async def wait(*_):
            entered.set()
            await asyncio.Event().wait()

        if when == "audit":
            bot.audit.side_effect = wait
        else:
            post.side_effect = wait
        task = asyncio.create_task(runner.handle(ctx(bot, OPER)))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not runner.busy
        assert runner.until == -float("inf")
        post.side_effect = None
        bot.audit.side_effect = None
        c = ctx(bot, OPER)
        await runner.handle(c)
        assert reply(c) == speedtestcmd.QUEUED

    asyncio.run(go())


@pytest.mark.parametrize("error,reason", [
    (forge.Problem("unreachable"), "unreachable"),
    (forge.Problem("response too large", 201), "response too large"),
    (forge.Problem("token rejected", 403), "token rejected"),
    (forge.Problem("HTTP 429", 429), "HTTP 429"),
    (forge.Problem(RUN_KEY), "unreachable"),
])
def test_sent_failures_allow_retry_and_log_and_audit_before_reply(ready, error, reason, caplog):
    bot, runner, post, _ = ready
    post.side_effect = error
    c = ctx(bot, OPER)

    async def audit(*args):
        c.respond.assert_not_awaited()
        if args[1] != "requested speedtest run":
            assert f"speedtest run failed: {reason}; HTTP {error.status}" in caplog.text
            assert args[1] == f"speedtest run failed: {reason}"
        return True

    bot.audit.side_effect = audit
    with caplog.at_level(logging.INFO, logger="shazzzbot.speedtestcmd"):
        asyncio.run(runner.handle(c))
    assert reply(c) == f"Speedtest failed: {reason}."
    assert runner.until == -float("inf") and not runner.busy and post.await_count == 1
    post.side_effect = None
    bot.audit.side_effect = None
    retry = ctx(bot, OPER)
    asyncio.run(runner.handle(retry))
    assert reply(retry) == speedtestcmd.QUEUED
    assert RUN_KEY not in caplog.text and RUN_KEY not in reply(c)


def test_failed_outcome_audit_or_reply_never_retries_or_clears_cooldown(ready):
    bot, runner, post, _ = ready
    bot.audit.side_effect = [True, False]
    c = ctx(bot, OPER)
    c.respond.side_effect = OSError("private")
    with pytest.raises(OSError, match="private"):
        asyncio.run(runner.handle(c))
    assert reply(c) == speedtestcmd.QUEUED + " Audit logging failed."
    assert not runner.busy and runner.until == 1600.0 and post.await_count == 1
    bot.audit.side_effect = None
    c = ctx(bot, OPER)
    asyncio.run(runner.handle(c))
    assert "cooldown" in reply(c) and post.await_count == 1


def test_failed_deferral_never_audits_or_sends_and_releases_admission(ready):
    bot, runner, post, _ = ready
    c = ctx(bot, OPER)
    c.defer.side_effect = OSError("private")
    with pytest.raises(OSError):
        asyncio.run(runner.handle(c))
    assert not runner.busy and runner.until == -float("inf")
    bot.audit.assert_not_awaited()
    post.assert_not_awaited()


@pytest.mark.parametrize("locked", [False, True])
def test_first_fresh_speedtest_check_refuses_before_audit_or_post(ready, locked, caplog):
    bot, runner, post, _ = ready
    caller = ctx(bot, OPER)

    async def defer(**_):
        if locked:
            bot.maintenance = maintenance.Mode("work", None, ADMIN)
        else:
            bot.cfg.perms["operate"]["users"] = []

    caller.defer.side_effect = defer
    with caplog.at_level(logging.INFO, logger="shazzzbot.speedtestcmd"):
        asyncio.run(runner.handle(caller))
    assert reply(caller) == (maintenance.LOCKED if locked else "Not allowed.")
    assert f"speedtest run refused: {'maintenance' if locked else 'not allowed'}; HTTP 0" in caplog.text
    bot.audit.assert_not_awaited()
    post.assert_not_awaited()
