import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from shazzzbot import cleanup, discordauth, rateevents

GUILD = 10
NOW = datetime.now(UTC)


def message(mid, *, pinned=False, age=48, author_id=8, author_bot=False):
    return SimpleNamespace(id=mid, pinned=pinned, created_at=NOW - timedelta(hours=age),
                           author=SimpleNamespace(id=author_id, bot=author_bot))


def channel(cid, messages=(), *, guild=GUILD, permissions=None):
    ch = MagicMock(spec=discord.TextChannel)
    ch.id, ch.name, ch.mention = cid, f"channel-{cid}", f"<#{cid}>"
    ch.guild = SimpleNamespace(id=guild, me=SimpleNamespace(id=7))
    ch.permissions_for.return_value = SimpleNamespace(**{
        "view_channel": True, "read_message_history": True, "manage_messages": True, **(permissions or {})})
    ch.stored = list(messages)

    async def purge(**options):
        after = options.get("after")
        ordered = sorted((item for item in ch.stored if item.created_at < options["before"]
                          and (after is None or item.id > after.id)),
                         key=lambda item: item.created_at, reverse=not options["oldest_first"])
        found = [item for item in ordered[:options["limit"]] if options["check"](item)]
        ids = {item.id for item in found}
        ch.stored = [item for item in ch.stored if item.id not in ids]
        return found
    ch.purge = AsyncMock(side_effect=purge)
    return ch


def bot(channels, *, boards=None, commands=None, audit=30, hours=24):
    live = boards if boards is not None else [(20, [101, 102, None])]
    b = SimpleNamespace(
        cfg=SimpleNamespace(guild_id=GUILD, commands_channel_id=commands,
                            audit_channel_id=audit, cleanup_hours=hours),
        boards=[SimpleNamespace(channel_id=cid, messages=[SimpleNamespace(message_id=mid, msg=None, post_nonce=None)
                                                          for mid in ids])
                for cid, ids in live], user=SimpleNamespace(id=7), audit=AsyncMock(return_value=True),
        get_channel=MagicMock(side_effect=lambda cid: channels.get(cid)),
        rate_budget=SimpleNamespace(auth=SimpleNamespace(blocked=lambda _cid: False), events=rateevents.History()),
        rate_channel=lambda cid: "audit" if cid == audit else "o1")
    return b


def error(kind=discord.HTTPException, status=500):
    return kind(SimpleNamespace(status=status, reason="fixture response"), "fixture failure")


def sweep(worker):
    asyncio.run(worker.sweep())


def test_sweep_protects_restored_panels_pins_and_newer_messages_and_logs_counts(caplog):
    ch = channel(20, [message(101), message(102), message(103), message(104, pinned=True), message(105, age=1)])
    worker = cleanup.Cleanup(bot({20: ch}))
    with caplog.at_level(logging.DEBUG, logger="shazzzbot"):
        sweep(worker)
    assert [item.id for item in ch.stored] == [101, 102, 104, 105]
    options = ch.purge.await_args.kwargs
    assert options["limit"] == 500 and options["oldest_first"] is True and options["bulk"] is True
    assert NOW - timedelta(hours=25) < options["before"] < NOW - timedelta(hours=23)
    assert options["before"].tzinfo is not None and options["reason"]
    assert not options["check"](message(101)) and not options["check"](message(104, pinned=True))
    assert not options["check"](message(105, age=1))
    assert options["check"](message(106))
    summary = next(record.getMessage() for record in caplog.records if "deleted=" in record.getMessage())
    assert "deleted=1" in summary and "kept=3" in summary and "inspected=4" in summary and "elapsed=" in summary


def test_cleanup_visits_each_board_and_commands_channel_once():
    first, second, commands = channel(20), channel(21), channel(40)
    b = bot({20: first, 21: second, 40: commands}, boards=[(20, []), (21, [])], commands=40)
    sweep(cleanup.Cleanup(b))
    for ch in (first, second, commands):
        ch.purge.assert_awaited_once()
    b.cfg.commands_channel_id = 20
    first.purge.reset_mock()
    second.purge.reset_mock()
    sweep(cleanup.Cleanup(b))
    first.purge.assert_awaited_once()
    second.purge.assert_awaited_once()
    assert commands.purge.await_count == 1


def test_other_bots_messages_are_protected_but_own_old_posts_and_humans_are_deleted():
    ch = channel(20, [message(201, author_id=9, author_bot=True),
                      message(202, author_id=7, author_bot=True), message(203), message(204, author_id=9)])
    sweep(cleanup.Cleanup(bot({20: ch})))
    assert [item.id for item in ch.stored] == [201]
    check = ch.purge.await_args.kwargs["check"]
    assert not check(message(205, author_id=9, author_bot=True))
    assert check(message(206, author_id=7, author_bot=True))


def test_unknown_own_user_protects_all_bot_messages_and_keeps_human_cleanup_enabled():
    ch = channel(20, [message(201, author_id=9, author_bot=True),
                      message(202, author_id=7, author_bot=True), message(203)])
    b = bot({20: ch})
    b.user = None
    sweep(cleanup.Cleanup(b))
    assert [item.id for item in ch.stored] == [201, 202]


def test_shared_audit_channel_is_never_cleaned():
    audit, other = channel(20, [message(101)]), channel(21, [message(202)])
    b = bot({20: audit, 21: other}, boards=[(20, [101]), (21, [])], commands=20, audit=20)
    sweep(cleanup.Cleanup(b))
    audit.purge.assert_not_awaited()
    other.purge.assert_awaited_once()
    assert other.stored == []


@pytest.mark.parametrize("audit", [None, 0])
def test_no_audit_channel_does_not_exclude_a_board_channel(audit):
    ch = channel(20, [message(103)])
    sweep(cleanup.Cleanup(bot({20: ch}, audit=audit)))
    assert ch.stored == []
    ch.purge.assert_awaited_once()


def test_cleanup_ignores_missing_channels_foreign_guilds_and_threads():
    foreign = channel(21, guild=999)
    thread = MagicMock(spec=discord.Thread)
    thread.guild = SimpleNamespace(id=GUILD)
    thread.purge = AsyncMock()
    b = bot({21: foreign, 22: thread}, boards=[(20, []), (21, []), (22, [])])
    sweep(cleanup.Cleanup(b))
    foreign.purge.assert_not_awaited()
    thread.purge.assert_not_awaited()
    b.audit.assert_not_awaited()


@pytest.mark.parametrize("permission", ["view_channel", "read_message_history", "manage_messages"])
def test_missing_permissions_warn_and_audit_only_once_per_channel(permission, caplog):
    ch = channel(20)
    setattr(ch.permissions_for.return_value, permission, False)
    b = bot({20: ch})
    worker = cleanup.Cleanup(b)
    with caplog.at_level(logging.WARNING):
        sweep(worker)
        sweep(worker)
    ch.purge.assert_not_awaited()
    b.audit.assert_awaited_once()
    assert "Manage Messages" in str(b.audit.await_args)
    assert sum("Manage Messages" in record.getMessage() for record in caplog.records) == 1


def test_forbidden_warns_and_audits_once_without_stopping_other_channels(caplog):
    bad, good = channel(20), channel(21, [message(202)])
    bad.purge.side_effect = error(discord.Forbidden, 403)
    b = bot({20: bad, 21: good}, boards=[(20, []), (21, [])])
    worker = cleanup.Cleanup(b)
    with caplog.at_level(logging.WARNING):
        sweep(worker)
        sweep(worker)
    b.audit.assert_awaited_once()
    assert good.purge.await_count == 2 and good.stored == []
    assert sum("Manage Messages" in record.getMessage() for record in caplog.records) == 1


@pytest.mark.parametrize("failure", [error(), discordauth.Blocked(), OSError("fixture read failure"),
                                   RuntimeError("fixture failure")])
def test_channel_errors_are_isolated_and_retried_on_the_next_sweep(failure):
    bad, good = channel(20), channel(21, [message(202)])
    bad.purge.side_effect = failure
    b = bot({20: bad, 21: good}, boards=[(20, []), (21, [])])
    worker = cleanup.Cleanup(b)
    sweep(worker)
    sweep(worker)
    assert bad.purge.await_count == good.purge.await_count == 2 and good.stored == []


@pytest.mark.parametrize("failure", [False, error(), discordauth.Blocked(), RuntimeError("fixture failure")])
def test_failed_permission_audit_never_stops_the_sweep(failure):
    bad, good = channel(20), channel(21, [message(202)])
    bad.permissions_for.return_value.manage_messages = False
    b = bot({20: bad, 21: good}, boards=[(20, []), (21, [])])
    if failure is False:
        b.audit.return_value = False
    else:
        b.audit.side_effect = failure
    sweep(cleanup.Cleanup(b))
    assert good.stored == []
    good.purge.assert_awaited_once()


def test_stalled_purge_is_cancelled_at_the_bound_and_other_channels_continue(monkeypatch, caplog):
    original_timeout = asyncio.timeout
    limits, cancelled = [], []
    def immediate_timeout(seconds):
        limits.append(seconds)
        return original_timeout(0)
    monkeypatch.setattr(cleanup.asyncio, "timeout", immediate_timeout)
    bad, good = channel(20), channel(21, [message(202)])
    async def hang(**_options):
        try:
            await asyncio.Future()
        finally:
            cancelled.append(True)
    bad.purge = AsyncMock(side_effect=hang)
    b = bot({20: bad, 21: good}, boards=[(20, []), (21, [])])
    with caplog.at_level(logging.WARNING):
        asyncio.run(asyncio.wait_for(cleanup.Cleanup(b).sweep(), 1))
    assert cancelled == [True] and limits == [600, 600]
    assert good.stored == []
    good.purge.assert_awaited_once()
    assert any("channel 20" in record.message and "timed out" in record.message for record in caplog.records)


def test_stalled_permission_audit_is_cancelled_once_and_never_blocks_other_channels(monkeypatch, caplog):
    original_timeout = asyncio.timeout
    limits, cancelled = [], []
    def immediate_timeout(seconds):
        limits.append(seconds)
        return original_timeout(0)
    monkeypatch.setattr(cleanup.asyncio, "timeout", immediate_timeout)
    bad, good = channel(20), channel(21, [message(202)])
    bad.permissions_for.return_value.manage_messages = False
    async def hang(*_args):
        try:
            await asyncio.Future()
        finally:
            cancelled.append(True)
    b = bot({20: bad, 21: good}, boards=[(20, []), (21, [])])
    b.audit.side_effect = hang
    worker = cleanup.Cleanup(b)
    with caplog.at_level(logging.WARNING):
        asyncio.run(asyncio.wait_for(worker.sweep(), 1))
        asyncio.run(asyncio.wait_for(worker.sweep(), 1))
    assert cancelled == [True] and limits == [600, 600, 600]
    b.audit.assert_awaited_once()
    bad.purge.assert_not_awaited()
    assert good.stored == [] and good.purge.await_count == 2
    assert sum("Manage Messages" in record.message for record in caplog.records) == 1
    assert any("channel 20" in record.message and "timed out" in record.message for record in caplog.records)


def test_shutdown_cancellation_propagates_through_the_purge_bound(caplog):
    bad, good = channel(20), channel(21)
    b = bot({20: bad, 21: good}, boards=[(20, []), (21, [])])
    cancelled = []
    async def run():
        entered = asyncio.Event()
        async def hang(**_options):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.append(True)
        bad.purge = AsyncMock(side_effect=hang)
        task = asyncio.create_task(cleanup.Cleanup(b).sweep())
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    with caplog.at_level(logging.WARNING):
        asyncio.run(run())
    assert cancelled == [True]
    good.purge.assert_not_awaited()
    assert "cleanup delayed" not in caplog.text


def test_an_unavailable_guild_member_warns_instead_of_attempting_purge():
    ch = channel(20)
    ch.guild.me = None
    b = bot({20: ch})
    sweep(cleanup.Cleanup(b))
    ch.permissions_for.assert_not_called()
    ch.purge.assert_not_awaited()
    b.audit.assert_awaited_once()


def test_an_unavailable_bot_user_does_not_attempt_to_post_the_permission_warning():
    ch = channel(20)
    ch.permissions_for.return_value.manage_messages = False
    b = bot({20: ch})
    b.user = None
    sweep(cleanup.Cleanup(b))
    ch.purge.assert_not_awaited()
    b.audit.assert_not_awaited()


def test_oldest_first_sweeps_drain_backlogs_larger_than_the_search_limit():
    messages = [message(1000 + i, age=1000 - i) for i in range(600)]
    ch = channel(20, list(reversed(messages)))
    worker = cleanup.Cleanup(bot({20: ch}, boards=[(20, [])]))
    assert asyncio.run(worker.sweep()) is True
    assert [item.id for item in ch.stored] == [item.id for item in reversed(messages[500:])]
    assert asyncio.run(worker.sweep()) is False
    assert ch.stored == []
    assert ch.purge.await_count == 2


def test_zero_hours_disables_start_and_all_sweep_requests():
    ch = channel(20, [message(103)])
    b = bot({20: ch}, hours=0)
    worker = cleanup.Cleanup(b)
    worker.loop = MagicMock()
    worker.start()
    sweep(worker)
    worker.loop.start.assert_not_called()
    b.get_channel.assert_not_called()
    ch.purge.assert_not_awaited()


def test_loop_starts_once_on_reconnect_and_cancel_stops_it():
    worker = cleanup.Cleanup(bot({}))
    worker.loop = MagicMock()
    worker.loop.is_running.return_value = False
    worker.loop.start.side_effect = lambda: setattr(worker.loop.is_running, "return_value", True)
    worker.start()
    worker.start()
    worker.loop.start.assert_called_once()
    worker.cancel()
    worker.loop.cancel.assert_called_once_with()


def test_hourly_loop_runs_the_sweep_and_shortens_its_interval_while_a_backlog_remains(caplog):
    worker = cleanup.Cleanup(bot({}))
    worker.sweep = AsyncMock(return_value=True)
    assert worker.loop.hours == 1
    with caplog.at_level(logging.INFO, "shazzzbot"):
        asyncio.run(worker.loop.coro(worker))
        assert (worker.loop.hours, worker.loop.minutes) == (0, cleanup.BACKLOG_MINUTES)
        asyncio.run(worker.loop.coro(worker))
        worker.sweep.return_value = False
        asyncio.run(worker.loop.coro(worker))
    assert (worker.loop.hours, worker.loop.minutes) == (0, 60)
    assert worker.sweep.await_count == 3
    assert caplog.text.count("cleanup: sweep interval now") == 2


def test_purge_activity_is_closed_and_resets_when_the_purge_fails():
    ch = channel(20)
    captured = []
    async def purge(**kwargs):
        captured.append(rateevents.current().activity)
        raise OSError("private")
    ch.purge.side_effect = purge
    sweep(cleanup.Cleanup(bot({20: ch})))
    assert len(captured) == 1 and captured[0].kind == "cleanup" and captured[0].channel == "o1"
    assert rateevents.current().history is None


def test_a_panel_adopted_during_the_purge_is_protected():
    ch = channel(20, [message(103), message(104)])
    b = bot({20: ch}, boards=[(20, [])])
    purge = ch.purge.side_effect

    async def adopt(**options):
        b.boards[0].messages.append(SimpleNamespace(message_id=104, msg=None, post_nonce=None))
        return await purge(**options)
    ch.purge.side_effect = adopt
    sweep(cleanup.Cleanup(b))
    assert [item.id for item in ch.stored] == [104]


def test_own_messages_are_kept_while_a_panel_post_in_that_channel_is_uncertain():
    ch = channel(20, [message(103, author_id=7, author_bot=True), message(104)])
    b = bot({20: ch}, boards=[(20, [None])])
    b.boards[0].messages[0].post_nonce = "pending"
    sweep(cleanup.Cleanup(b))
    assert [item.id for item in ch.stored] == [103]


def test_a_full_page_of_protected_messages_does_not_stall_later_expired_ones():
    pinned = [message(1000 + i, age=1000 - i, pinned=True) for i in range(500)]
    expired = [message(2000 + i, age=400 - i) for i in range(10)]
    ch = channel(20, pinned + expired)
    worker = cleanup.Cleanup(bot({20: ch}, boards=[(20, [])]))
    assert asyncio.run(worker.sweep()) is True
    assert len(ch.stored) == 510 and worker.resume == {20: 1499}
    assert asyncio.run(worker.sweep()) is False
    assert ch.stored == pinned and worker.resume == {}


def test_a_purge_that_fails_after_its_last_check_keeps_the_resume_cursor():
    ch = channel(20, [message(1000 + i, age=1000 - i, pinned=True) for i in range(500)])
    purge = ch.purge.side_effect

    async def fail(**options):
        await purge(**options)
        raise error()
    ch.purge.side_effect = fail
    worker = cleanup.Cleanup(bot({20: ch}, boards=[(20, [])]))
    worker.resume[20] = 900
    assert asyncio.run(worker.sweep()) is True
    assert worker.resume == {20: 900}
