import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

from shazzzbot import burst, schema


def test_flags_once_per_burst_and_again_after_it_ends():
    w = burst.Watch(3, 10)
    assert [w.seen(1, t) for t in (0, 1, 2, 3, 4)] == [None, None, 3, None, None]
    assert w.seen(1, 30) is None
    assert [w.seen(1, t) for t in (31, 32)] == [None, 3]


def test_window_boundary_drops_the_time_exactly_window_ago():
    w = burst.Watch(2, 10)
    assert (w.seen(1, 0), w.seen(1, 10)) == (None, None)
    assert w.seen(1, 19.9) == 2


def test_sustained_traffic_flags_once():
    w = burst.Watch(3, 10)
    assert sum(w.seen(1, t) is not None for t in range(200)) == 1


def test_limit_one_flags_each_command_after_a_quiet_window():
    w = burst.Watch(1, 10)
    assert [w.seen(1, t) for t in (0, 5, 20)] == [1, None, 1]


def test_spread_out_commands_never_flag():
    w = burst.Watch(3, 10)
    assert all(w.seen(1, t * 10) is None for t in range(20))


def test_users_counted_apart_and_oldest_evicted_then_re_armed():
    w = burst.Watch(2, 10)
    assert (w.seen(1, 0), w.seen(2, 0), w.seen(1, 1)) == (None, None, 2)
    for user in range(100, 100 + burst.USERS):
        w.seen(user, 2)
    assert 1 not in w.seen_at and 1 not in w.flagged
    assert len(w.seen_at) == burst.USERS
    assert (w.seen(1, 3), w.seen(1, 4)) == (None, 2)


def test_gate_one_in_flight_one_per_gap_and_counts_held():
    g = burst.Gate()
    assert g.take(0) == 0
    g.busy = False
    assert (g.take(1), g.take(burst.GAP - 1)) == (None, None)
    assert g.take(burst.GAP) == 2
    assert g.take(burst.GAP * 3) is None


def make(limit=3, audit=None):
    listeners = {}
    bot = SimpleNamespace(cfg=SimpleNamespace(burst_commands=limit, burst_seconds=60),
                          audit=audit or AsyncMock(return_value=True),
                          add_listener=lambda fn, name: listeners.setdefault(name, fn))
    burst.register(bot)
    return bot, listeners.get("on_application_command")


def ctx(user, name="restart all"):
    return SimpleNamespace(author=SimpleNamespace(id=user), command=SimpleNamespace(qualified_name=name))


def test_disabled_registers_nothing():
    assert make(limit=0)[1] is None


def test_listener_posts_one_flag_with_top_level_name():
    bot, check = make()
    c = ctx(7)
    for _ in range(5):
        asyncio.run(check(c))
    bot.audit.assert_awaited_once_with(c.author, "flag: 3 commands in 60s (latest /restart)")


def test_many_accounts_flooding_post_once_then_report_held(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(burst, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    bot, check = make(limit=1)
    for user in range(50):
        asyncio.run(check(ctx(user)))
    assert bot.audit.await_count == 1
    clock[0] = burst.GAP + 61
    asyncio.run(check(ctx(999, "ping")))
    assert bot.audit.await_args.args[1] == "flag: 1 commands in 60s (latest /ping) (+49 more flags since the last post)"


def test_unknown_command_name():
    bot, check = make(limit=1)
    asyncio.run(check(SimpleNamespace(author=SimpleNamespace(id=1), command=None)))
    assert bot.audit.await_args.args[1].endswith("(latest /unknown)")


@pytest.mark.parametrize("audit", [AsyncMock(return_value=False), AsyncMock(side_effect=TimeoutError),
                                   AsyncMock(side_effect=aiohttp.ClientError), AsyncMock(side_effect=OSError)])
def test_failed_post_logs_and_reopens_gate(audit, caplog, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(burst, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    _, check = make(limit=1, audit=audit)
    with caplog.at_level(logging.ERROR, logger="shazzzbot.burst"):
        asyncio.run(check(ctx(1)))
    assert "not posted" in caplog.text
    clock[0] = burst.GAP
    asyncio.run(check(ctx(2)))
    assert audit.await_count == 2


def test_slow_post_times_out(monkeypatch, caplog):
    monkeypatch.setattr(burst, "POST_TIMEOUT", 0.01)

    async def slow(user, text):
        await asyncio.sleep(1)

    _, check = make(limit=1, audit=slow)
    with caplog.at_level(logging.ERROR, logger="shazzzbot.burst"):
        asyncio.run(check(ctx(1)))
    assert "not posted" in caplog.text


def test_concurrent_flags_one_post_in_flight(monkeypatch, caplog):
    clock = [0.0]
    monkeypatch.setattr(burst, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    release = asyncio.Event()
    calls = []

    async def audit(user, text):
        calls.append(text)
        await release.wait()
        return True

    _, check = make(limit=1, audit=audit)

    async def run():
        first = asyncio.create_task(check(ctx(0)))
        await asyncio.sleep(0)
        clock[0] = burst.GAP
        await asyncio.gather(*(check(ctx(u)) for u in range(1, 20)))
        assert len(calls) == 1
        release.set()
        await first
        assert "not posted" not in caplog.text
        clock[0] = burst.GAP * 2
        await check(ctx(99))

    asyncio.run(run())
    assert calls[-1].endswith("(+19 more flags since the last post)")


def test_cancelled_post_reopens_gate(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(burst, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    calls = []

    async def audit(user, text):
        calls.append(text)
        await asyncio.sleep(10)

    _, check = make(limit=1, audit=audit)

    async def run():
        task = asyncio.create_task(check(ctx(0)))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        clock[0] = burst.GAP
        second = asyncio.create_task(check(ctx(1)))
        await asyncio.sleep(0)
        second.cancel()

    asyncio.run(run())
    assert len(calls) == 2


def test_config_defaults():
    assert (schema.default("config", "burst_commands"), schema.default("config", "burst_seconds")) == (10, 60)


@pytest.mark.parametrize(("key", "value"), [("burst_commands", -1), ("burst_commands", 101), ("burst_seconds", 0),
                                            ("burst_seconds", 3601), ("burst_commands", True)])
def test_schema_rejects(key, value):
    with pytest.raises(SystemExit):
        schema.validate_field("config", key, value, key)


@pytest.mark.parametrize(("key", "value"), [("burst_commands", 0), ("burst_commands", 100), ("burst_seconds", 1),
                                            ("burst_seconds", 3600)])
def test_schema_accepts(key, value):
    schema.validate_field("config", key, value, key)
