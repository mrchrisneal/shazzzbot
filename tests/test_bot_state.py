import asyncio
import json
import logging
import time
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest

from shazzzbot import bot as B
from shazzzbot import charts, doctor, health, jellyfin, netdata, panel, services
from shazzzbot.config import Output
from shazzzbot.docker import Engine
from shazzzbot.glyphs import GREEN
from shazzzbot.host import Snapshot
from shazzzbot.services import Result, Service
from tests.botkit import GUILD, PANEL, WEB, make_bot, release_reply, sampled, titles, with_array


def test_state_missing_corrupt_and_valid(tmp_path):
    b = make_bot(tmp_path)
    assert b.main.message_id is None and b.window == charts.DEFAULT_WINDOW
    state = tmp_path / "data" / "state.json"
    state.write_text("{not json")
    assert make_bot(tmp_path).main.message_id is None
    state.write_text(json.dumps({"format": 1, "messages": {"20": 42, "21": 43}, "window": "6h"}))
    b = make_bot(tmp_path)
    assert (b.main.message_id, b.window) == (42, 6 * 3600)
    state.write_text(json.dumps({"format": 1, "messages": {"20": 42}, "window": "99d"}))
    assert make_bot(tmp_path).window == charts.DEFAULT_WINDOW
    for junk in ({"format": 1, "messages": {"20": "42", "x": 1}, "window": 7},
                 {"format": 1, "messages": [20]}):
        state.write_text(json.dumps(junk))
        b = make_bot(tmp_path)
        assert (b.main.message_id, b.window) == (None, charts.DEFAULT_WINDOW)


def test_save_state_round_trips_and_creates_dir(tmp_path):
    b = make_bot(tmp_path)
    b.main.message_id, b.window = 5, 1800
    b._save_state()
    assert json.loads((tmp_path / "data" / "state.json").read_text()) == {
        "format": 1, "messages": {"20": 5}, "window": "30m", "upload_at": None, "task_times": {}}
    assert not (tmp_path / "data" / "state.json.tmp").exists()
    b = make_bot(tmp_path)
    assert (b.main.message_id, b.window) == (5, 1800)


@pytest.mark.parametrize("value", [[], {}, {"format": True}, {"format": 0}, {"format": 2}])
def test_unsupported_state_format_refuses_without_replacing_state(tmp_path, value):
    from shazzzbot.helper.formats import FormatError

    make_bot(tmp_path)
    state = tmp_path / "data" / "state.json"
    state.write_text(json.dumps(value))
    before = state.read_bytes()
    with pytest.raises(FormatError):
        make_bot(tmp_path)
    assert state.read_bytes() == before


def test_init_cadences_and_green(tmp_path):
    b = make_bot(tmp_path, interval=30, edit_every=90)
    assert (b.sample_loop.seconds, b.panel_loop.seconds) == (30, 2)
    assert b._loads.maxlen == 3 and not b.cfg.green_ok
    assert make_bot(tmp_path, green_ok=True).cfg.green_ok and panel.slot(panel.FINE) != GREEN


def test_start_begins_sampling_before_login(tmp_path, monkeypatch):
    order = []

    async def login(self, token, *, reconnect=True):
        order.append(("login", token, reconnect))
    monkeypatch.setattr(discord.Bot, "start", login)
    for proxy, docker in (("http://proxy:2375/", True), (None, False)):
        b = make_bot(tmp_path, docker_proxy=proxy)
        b.sample_loop = MagicMock(start=lambda: order.append("sample"))  # type: ignore[method-assign]

        async def go(b=b):
            await b.start("tok")
            await b.http_session.close()
        asyncio.run(go())
        assert (b.docker is not None) == docker
        assert order == ["sample", ("login", "tok", True)]
        order.clear()
    assert make_bot(tmp_path, docker_proxy="http://proxy:2375/").docker is None  # made in start, not __init__


def test_on_ready_leaves_foreign_guilds_and_starts_once(tmp_path, monkeypatch):
    home, other = SimpleNamespace(id=GUILD, leave=AsyncMock()), SimpleNamespace(id=666, leave=AsyncMock())
    monkeypatch.setattr(B.Bot, "guilds", [home, other])
    b = make_bot(tmp_path)
    b.panel_loop = MagicMock(is_running=MagicMock(side_effect=[False, True]))  # type: ignore[method-assign]
    startup = AsyncMock()
    monkeypatch.setattr(doctor, "startup", startup)
    b.cleanup.start = MagicMock()

    async def go():
        await b.on_ready()
        await b.on_ready()
    asyncio.run(go())
    other.leave.assert_awaited()
    home.leave.assert_not_awaited()
    b.panel_loop.start.assert_called_once_with()
    startup.assert_awaited_once_with(b)
    b.cleanup.start.assert_called_once_with()


def test_first_poll_is_only_a_baseline(tmp_path):
    b = make_bot(tmp_path)
    asyncio.run(b.sample())
    assert b._snap is None and not b.history.samples and not b._loads
    asyncio.run(b.sample())
    assert b._snap is not None and len(b.history.samples) == len(b._loads) == 1


def test_ups_is_polled_by_the_sampler_and_failures_replace_stale_data(tmp_path, monkeypatch):
    from shazzzbot import ups

    b = make_bot(tmp_path, ups="unit@nut")
    with_array(tmp_path)
    reading = ups.Reading(("OB", "LB"), 12, 2520)
    poll = AsyncMock(side_effect=[reading, ups.Reading()])
    monkeypatch.setattr(B.ups, "read", poll)
    b.power.observe = MagicMock()

    async def go():
        await b.sample()
        b.power.observe.assert_called_once_with(b, reading)
        sections = await b.collect()
        system = next(s for s in sections if s.key == "system")
        assert any(lv == panel.CRITICAL and "On battery, Low battery" in reason for lv, reason in system.issues)
        assert sum(reason.startswith("UPS:") for _, reason in system.issues) == 1
        alerts = next(r for r in b._system if r.label == "Alerts")
        assert any(lv == panel.CRITICAL and reason.startswith("UPS:") for lv, reason in alerts.issues)
        labels = [r.label for r in b._system]
        assert labels[labels.index("Array") + 1] == "UPS"
        await b.sample()
        sections = await b.collect()
        system = next(s for s in sections if s.key == "system")
        assert (panel.WARNING, "UPS: no data") in system.issues
        assert not any("Low battery" in reason for _, reason in system.issues)
    asyncio.run(go())
    assert poll.await_count == 2 and b._ups == ups.Reading()
    poll.reset_mock()
    unconfigured = make_bot(tmp_path)
    asyncio.run(unconfigured.sample())
    poll.assert_not_awaited()
    assert unconfigured._ups is None


def test_apps_history_uses_samples_and_the_history_window_without_growing_on_collect(tmp_path, monkeypatch):
    from shazzzbot.glyphs import NO_DATA
    from shazzzbot.spark import TREND_WIDTH

    b = make_bot(tmp_path, interval=30)
    b.window = 300
    b.host.poll.return_value = Snapshot(top_cpu=[("app", 1)])
    now = [1000.0]
    monkeypatch.setattr(B.time, "time", lambda: now[0])

    async def go():
        await b.sample()
        assert b.app_history.samples == {"cpu": {}, "ram": {}}
        await b.sample()
        apps = next(s for s in await b.collect() if s.key == "apps")
        assert apps.parts[0].rows[0][1][-1] == NO_DATA * (TREND_WIDTH - 1) + chr(0x28c0)
        now[0] = 1030.0
        b.host.poll.return_value = Snapshot(top_cpu=[("app", 2)])
        await b.sample()
        apps = next(s for s in await b.collect() if s.key == "apps")
        assert len(apps.parts[0].trends[0].samples) == 2
        await b.collect()
        assert len(b.app_history.samples["cpu"]["app"]) == 2
        now[0] = 1060.0
        await b.sample()
        apps = next(s for s in await b.collect() if s.key == "apps")
        trend = apps.parts[0].trends[0]
        assert trend.start == 760 and trend.end == 1060 and trend.samples == ((1000, 1), (1030, 2), (1060, 2))
        await b.collect()
        assert len(b.app_history.samples["cpu"]["app"]) == 3
        b.window = 600
        now[0] = 1090.0
        await b.sample()
        apps = next(s for s in await b.collect() if s.key == "apps")
        assert apps.note == "Trends, last 10m (partial data)" and apps.parts[0].trends[0].start == 490
        assert b.app_history.samples["cpu"]["app"].maxlen == 21
    asyncio.run(go())


def test_app_history_retains_a_full_window_at_the_real_sampling_period(tmp_path):
    for period in (5, 10, 60):
        b = make_bot(tmp_path / str(period), interval=period)
        assert b.app_history.interval == b.sample_loop.seconds == period
        snapshot = Snapshot(top_cpu=[("app", 1)], top_ram=[("app", 64)])
        for t in range(0, 1801, period):
            b.app_history.add(snapshot, 1800, t)
        expected = [(t, 1) for t in range(0, 1801, period)]
        assert b.app_history.values("cpu", "app", 0, 1800) == expected
        assert len(b.app_history.values("ram", "app", 0, 1800)) == len(expected)
        b.app_history.add(snapshot, 1800, 1800 + period)
        retained = [(t, 1) for t in range(period, 1801 + period, period)]
        assert b.app_history.values("cpu", "app", 0, 1800 + period) == retained
        b.history.close()


def test_samples_persist_across_a_restart(tmp_path):
    b = make_bot(tmp_path)
    asyncio.run(sampled(b, 3))
    b.history.close()
    assert len(make_bot(tmp_path).history.samples) == 3


def test_sample_loop_beats_and_swallows_errors(tmp_path, caplog):
    b = make_bot(tmp_path)
    caplog.clear()
    b.sample = AsyncMock(side_effect=[None, RuntimeError("x")])  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR, "shazzzbot"):
        asyncio.run(b.sample_loop.coro(b))
        assert not caplog.records and health.ok()
        asyncio.run(b.sample_loop.coro(b))
    assert "sampling failed" in caplog.text and b.sample.await_count == 2
    assert all(record.exc_info is None for record in caplog.records)


def test_on_guild_join(tmp_path):
    b = make_bot(tmp_path)
    home, other = SimpleNamespace(id=GUILD, leave=AsyncMock()), SimpleNamespace(id=666, leave=AsyncMock())
    asyncio.run(b.on_guild_join(home))
    asyncio.run(b.on_guild_join(other))
    home.leave.assert_not_awaited()
    other.leave.assert_awaited_once()


def test_build_minimal(tmp_path):
    b = make_bot(tmp_path)
    assert titles(asyncio.run(b.build()))[0] == "Unraid System Info"  # before the first sample
    asyncio.run(sampled(b))
    embeds = asyncio.run(b.build())
    assert titles(embeds) == ["Unraid System Info", "History, last 30m", "Top Apps", "Tasks"]
    assert [e.image.url for e in embeds] == ["attachment://system.png", "attachment://history.png",
                                             "attachment://apps.png", "attachment://tasks.png"]
    assert b.array is None and len(b.history.samples) == 1
    b.host.poll.reset_mock()
    asyncio.run(b.build())
    b.host.poll.assert_not_called()
    assert [r.label for r in b._system][-2:] == ["Alerts", "Tasks"]


def test_build_full(tmp_path, monkeypatch):
    with_array(tmp_path)
    svc = [Service("Site", url="http://site")]
    b = make_bot(tmp_path, netdata_url="http://nd", jellyfin_url="http://jf",
                 jellyfin_key="k", services=svc, outputs=[Output(PANEL, {"disks": "text", "docker": "embed"})])
    b._read_tasks = AsyncMock(return_value={"generated": time.time(), "smart": ["disk1"], "os_update": "7.3.5",
                                            "integrity": {"complete": True, "disks": []}})
    b.http_session = MagicMock(get=MagicMock(return_value=release_reply(404, {})))
    b.docker = MagicMock(list=AsyncMock(return_value=[WEB]), info=AsyncMock(return_value=Engine("27", "overlay2", 3)))
    b.svc_results = [Result(panel.WARNING, "", "HTTP 502", "N/A", "N/A", "local HTTP 502")]
    monkeypatch.setattr(netdata, "alarms", AsyncMock(return_value=[(panel.CRITICAL, "cpu hot")]))
    monkeypatch.setattr(jellyfin, "streams", AsyncMock(return_value=Counter({"transcode": 2})))
    monkeypatch.setattr(services, "check_all", AsyncMock(return_value=b.svc_results))

    async def go():
        await sampled(b)
        embeds = await b.build()
        await b._svc_task
        return embeds
    embeds = asyncio.run(go())
    assert titles(embeds)[3:] == ["Services", "Docker Containers", "Top Apps", "Tasks"]
    assert b.containers == [WEB] and b.engine == Engine("27", "overlay2", 3) and b.array.version == "7.3.4"
    b.host.poll.assert_called_with({"c1": "web"})
    jellyfin.streams.assert_awaited_once_with(b.http_session, "http://jf", "k")
    rows = {r.label: r for r in b._system}
    assert rows["Alerts"].text == "3 critical    3 warnings"
    assert (panel.WARNING, "Site local HTTP 502") in rows["Alerts"].issues
    assert rows["Jellyfin"].text == "2 transcoding (2 total)"
    assert rows["OS"].note == "(update available!)"
    by = {e.title: e for e in embeds}
    assert "1 issue" in by["Disks"].description  # smart flag from the helper reaches the array embed
    assert by["Docker Containers"].fields[0].name == "Engine" and not by["Services"].description
    assert b.image_keys() == ("system", "history", "services", "apps", "tasks")


def test_build_failures_log_and_continue(tmp_path, monkeypatch, caplog):
    b = make_bot(tmp_path, netdata_url="http://nd", jellyfin_url="http://jf")
    b.http_session = MagicMock(get=MagicMock(return_value=release_reply(404, {})))
    b.containers = [WEB]
    b.docker = MagicMock(list=AsyncMock(side_effect=aiohttp.ClientError("down")),
                         info=AsyncMock(side_effect=ValueError("bad")))
    monkeypatch.setattr(netdata, "alarms", AsyncMock(side_effect=TimeoutError()))
    monkeypatch.setattr(jellyfin, "streams", AsyncMock(side_effect=aiohttp.ClientError("jf")))
    async def go():
        await sampled(b)
        return await b.build()
    with caplog.at_level(logging.WARNING, "shazzzbot"):
        embeds = asyncio.run(go())
    msgs = " ".join(r.getMessage() for r in caplog.records)
    for part in ("docker list failed: ClientError", "docker info failed: ValueError",
                 "netdata alarms failed: TimeoutError", "jellyfin sessions failed: ClientError"):
        assert part in msgs
    assert not any(word in msgs.split() for word in ("down", "bad", "jf"))
    assert b.containers == [WEB] and b.engine is None and "Docker Containers" in titles(embeds)
    rows = {r.label: r for r in b._system}
    assert rows["Jellyfin"].text == "unreachable" and rows["Alerts"].level == panel.WARNING


def test_sampler_polls_engine_every_five_minutes(tmp_path):
    b = make_bot(tmp_path)
    b.docker = MagicMock(list=AsyncMock(return_value=[]), info=AsyncMock(return_value=Engine("27", "o", 0)))

    async def go():
        await b.sample()
        await b.sample()
        b._engine_at -= B.ENGINE_EVERY + 1
        await b.sample()
    asyncio.run(go())
    assert b.docker.info.await_count == 2 and b.docker.list.await_count == 3


def test_first_panel_waits_for_the_first_service_check(tmp_path, monkeypatch):
    b = make_bot(tmp_path, services=[Service("A", url="http://a")])
    b.http_session = MagicMock(get=MagicMock(return_value=release_reply(404, {})))

    async def check_all(svcs, cs, http, remote, **kwargs):
        await asyncio.sleep(0.05)
        return [Result(panel.FINE, "", "5ms", "N/A", "N/A")]
    monkeypatch.setattr(services, "check_all", check_all)
    assert "Services" in titles(asyncio.run(b.build()))


def test_service_checks_run_in_background_one_at_a_time(tmp_path, monkeypatch, caplog):
    b = make_bot(tmp_path, services=[Service("A", url="http://a")])
    b.http_session = MagicMock(get=MagicMock(return_value=release_reply(404, {})))
    gate = None
    ok = [Result(panel.FINE, "", "5ms", "N/A", "N/A")]

    async def check_all(svcs, cs, http, remote, **kwargs):
        await gate.wait()
        return ok
    monkeypatch.setattr(services, "check_all", check_all)
    monkeypatch.setattr(B, "FIRST_CHECK_WAIT", 0.01)

    async def go():
        nonlocal gate
        gate = asyncio.Event()
        await b.build()
        first = b._svc_task
        await b.build()
        assert b._svc_task is first  # throttled by SERVICES_EVERY
        b._svc_at -= B.SERVICES_EVERY
        await b.build()
        assert b._svc_task is first  # still running, not doubled
        gate.set()
        await first
        assert b.svc_results == ok
        assert "Services" in titles(await b.build())
        b._svc_at -= B.SERVICES_EVERY
        monkeypatch.setattr(services, "check_all", AsyncMock(side_effect=RuntimeError("boom")))
        await b.build()
        assert b._svc_task is not first
        await b._svc_task
    with caplog.at_level(logging.ERROR, "shazzzbot"):
        asyncio.run(go())
    assert b.svc_results == ok and "service checks failed" in caplog.text
    assert "boom" not in caplog.text and all(record.exc_info is None for record in caplog.records)


def test_build_loads_keep_a_minute(tmp_path):
    b = make_bot(tmp_path)

    asyncio.run(sampled(b, 10))
    assert len(b._loads) == 7 and len(b.history.samples) == 10
