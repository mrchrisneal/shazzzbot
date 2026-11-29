import asyncio
import collections
import math
from types import SimpleNamespace

import discord
import pytest

from shazzzbot import botstats, glyphs
from tests.botkit import STRANGER, VIEW_ROLE, VIEWER, cmd_bot, ctx


@pytest.mark.parametrize("seconds,text", [(0.0421, "Gateway latency: 42 ms."), (0.0, "Gateway latency: 0 ms."),
                                          (math.nan, "Gateway latency: not measured yet."),
                                          (math.inf, "Gateway latency: not measured yet.")])
def test_latency_is_whole_milliseconds_or_not_measured(seconds, text):
    assert botstats.latency(seconds) == text


def test_stats_lists_uptime_total_and_the_top_five():
    runs = collections.Counter({"status": 9, "docker": 7, "ping": 5, "about": 3, "charts": 2, "blowup": 1})
    assert botstats.stats(3 * 3600 + 120, runs, 0.05) == (
        "Bot process uptime: 3h02m.\n"
        "Commands received since start: 27 (/status 9, /docker 7, /ping 5, /about 3, /charts 2).\n"
        "Gateway latency: 50 ms.")
    assert botstats.stats(5, collections.Counter(), math.nan).split("\n")[1] == "Commands received since start: 0."


def test_every_command_is_counted_before_its_callback_replies(tmp_path, monkeypatch):
    b, cmds = cmd_bot(tmp_path)
    monkeypatch.setattr(type(b), "latency", property(lambda self: 0.031))
    seen = []

    async def parent(self, c):
        seen.append(self.command_counts.total())
        if c.command.qualified_name == "botstats":
            await cmds["botstats"].callback(c)

    monkeypatch.setattr(discord.Bot, "invoke_application_command", parent)

    def invoke(name):
        c = ctx(VIEWER, [VIEW_ROLE])
        c.command = SimpleNamespace(qualified_name=name) if name else None
        c.interaction = SimpleNamespace(data={"name": name.split()[0] if name else ""}, channel_id=1)
        asyncio.run(b.invoke_application_command(c))
        return c

    for name in ("docker restart", "docker restart-group", "status"):
        invoke(name)
    c = invoke("botstats")
    assert seen == [1, 2, 3, 4]
    text = c.respond.await_args.args[0]
    assert text.startswith("Bot process uptime: ") and c.respond.await_args.kwargs == {"ephemeral": True}
    assert "Commands received since start: 4 (/docker 2, /status 1, /botstats 1)." in text
    assert "Gateway latency: 31 ms." in text and "Collectors:" in text and "release: waiting" in text
    c = ctx(VIEWER, [VIEW_ROLE])
    asyncio.run(cmds["ping"].callback(c))
    c.respond.assert_awaited_once_with("Gateway latency: 31 ms.", ephemeral=True)


@pytest.mark.parametrize("name", ["ping", "botstats"])
def test_both_need_the_view_tier(tmp_path, name):
    _, cmds = cmd_bot(tmp_path)
    c = ctx(STRANGER)
    asyncio.run(cmds[name].callback(c))
    c.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)


def test_botstats_uptime_counts_from_registration(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(botstats, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0]))
    _, cmds = cmd_bot(tmp_path)
    clock[0] += 2 * 3600 + 5 * 60
    c = ctx(VIEWER, [VIEW_ROLE])
    asyncio.run(cmds["botstats"].callback(c))
    assert c.respond.await_args.args[0].startswith("Bot process uptime: 2h05m.\n")


def test_collector_lines_cover_disabled_unconfigured_waiting_ok_and_failed(tmp_path):
    from shazzzbot import collectors

    bot, _ = cmd_bot(tmp_path)
    bot.runs = collectors.Runs(["ups"])
    bot.cfg.ups = "ups@private"
    bot.cfg.docker_proxy = "http://proxy"
    bot.cfg.speedtest_url = "http://private"
    bot.runs.latest = {"ups": collectors.Run(0, 9, "Problem"),
                       "docker": collectors.Run(90, 0.4, None),
                       "speedtest": collectors.Run(95, 10, "ClientConnectorError")}
    lines = botstats.collector_lines(bot, 100)
    assert "ups: disabled" in lines and "netdata: not configured" in lines
    assert "release: waiting" in lines and "docker: ok, 0.4 s, 10s ago" in lines
    assert glyphs.CRIT + " speedtest: failed, 10.0 s, 5s ago" in lines
    assert sum(glyphs.CRIT in line for line in lines) == 1
    assert lines[-3:] == ["", "Why:", "speedtest: ClientConnectorError"]


def test_only_failed_collectors_get_the_red_dot_and_failed_is_not_repeated(tmp_path):
    from shazzzbot import collectors

    bot, _ = cmd_bot(tmp_path)
    bot.cfg.docker_proxy = "http://proxy"
    bot.cfg.public_host = "host.example"
    bot.runs.latest = {"docker": collectors.Run(90, 0.4, None), "services": collectors.Run(90, 0.5, "failed")}
    bot.collector_why["services"] = [f"svc{i}: local timed out" for i in range(7)]
    lines = botstats.collector_lines(bot, 100)
    assert lines[lines.index("Why:"):] == ["Why:", *(f"services: svc{i}: local timed out" for i in range(5)),
                                          "services: 2 more"]
    assert glyphs.CRIT + " services: failed, 0.5 s, 10s ago" in lines
    assert "docker: ok, 0.4 s, 10s ago" in lines and "netdata: not configured" in lines
    assert "release: waiting" in lines
    assert [line for line in lines if glyphs.CRIT in line] == [glyphs.CRIT + " services: failed, 0.5 s, 10s ago"]
    assert "private" not in "\n".join(lines)


def test_worst_case_stats_with_three_forges_fit_one_discord_message(tmp_path):
    from shazzzbot import collectors, schema
    from tests.forgeskit import setting

    bot, _ = cmd_bot(tmp_path)
    bot.cfg.forges = [setting()] * 3
    bot.cfg.docker_proxy = bot.cfg.ups = bot.cfg.netdata_url = bot.cfg.jellyfin_url = "configured"
    bot.cfg.public_host = bot.cfg.speedtest_url = "configured"
    for name in (*schema.COLLECTORS, "forges 1", "forges 2", "forges 3"):
        bot.runs.latest[name] = collectors.Run(0, 10**100, "E" * 48)
    bot.runs.latest["services"] = collectors.Run(0, 10**100, "failed")
    bot.collector_why["services"] = ["W" * 80] * 9
    text = botstats.stats(99 * 86400, collections.Counter({"ratelimits": 999999999} ), 100)
    text += "\n\n" + "\n".join(botstats.collector_lines(bot, 10**100))
    assert len(text.encode("utf-16-le")) // 2 <= 2000
    assert all("forges " + str(i) + ": failed" in text for i in range(1, 4))
    assert "99d ago" in text
