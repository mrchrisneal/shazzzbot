import asyncio
import logging
import math
from collections import Counter
from types import SimpleNamespace

import pytest

from shazzzbot import collectors


def test_switches_last_run_and_safe_error_logs(monkeypatch, caplog):
    runs = collectors.Runs(["ups"])
    assert not runs.on("ups") and not runs.on("unknown") and runs.on("docker")
    monkeypatch.setattr(collectors, "time", SimpleNamespace(time=lambda: 123, monotonic=lambda: 15))
    with caplog.at_level(logging.DEBUG, "shazzzbot.docker"):
        runs.done("docker", 10)
        assert runs.latest["docker"] == collectors.Run(123, 5, None)
        runs.done("docker", 12, "ClientConnectorError")
        assert runs.latest["docker"] == collectors.Run(123, 3, "ClientConnectorError")
        runs.done("docker", 14, "https://private.example/key")
    assert "private" not in caplog.text and "collector docker 1.00s failed" in caplog.text
    runs.done("ups", 10, "failed")
    runs.done("unknown", 10)
    assert set(runs.latest) == {"docker"}


def test_forges_aggregate_tracks_fetch_failures_and_recovers(monkeypatch):
    runs = collectors.Runs()
    monkeypatch.setattr(collectors, "time", SimpleNamespace(time=lambda: 123, monotonic=lambda: 15))
    runs.done("forges 1", 10, "Problem")
    runs.done("forges 2", 13)
    assert runs.latest["forges"] == collectors.Run(123, 7, "Problem")
    runs.done("forges 1", 14)
    assert runs.latest["forges"] == collectors.Run(123, 3, None)


@pytest.mark.parametrize("start", [math.inf, math.nan, 100])
def test_duration_stays_finite_and_nonnegative(start):
    runs = collectors.Runs()
    runs.done("release", start)
    assert math.isfinite(runs.latest["release"].seconds) and runs.latest["release"].seconds >= 0


def test_all_disabled_collectors_make_no_calls_and_hide_cached_panels(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from shazzzbot import bot as runtime
    from shazzzbot import forges, jellyfin, netdata, panelwork, releases, schema, services, ups, view
    from shazzzbot.host import Snapshot
    from tests.botkit import make_bot
    from tests.forgeskit import setting

    bot = make_bot(tmp_path, collectors_disabled=list(schema.COLLECTORS), docker_proxy="http://proxy",
                   ups="ups@private", netdata_url="http://private", jellyfin_url="http://private",
                   speedtest_url="http://private", forges=[setting()], services=[services.Service("bad-service")])
    assert bot._ups is None and not bot.forges and bot.docker is None
    bot.svc_results = [services.Result(panelwork.panel.CRITICAL, "stopped", "-", "-", "-", "unreachable")]
    bot.exposed = [("private", 123)]
    bot._ups = ups.Reading()
    bot.http_session = MagicMock()
    bot._read_tasks = AsyncMock(return_value=None)
    bot._read_ups_shutdown = AsyncMock(return_value={})
    bot.speedtest.read = AsyncMock()
    monkeypatch.setattr(bot.host, "poll", MagicMock(return_value=Snapshot()))
    patches = [(ups, "read"), (netdata, "alarms"), (jellyfin, "streams"), (releases, "fetch"),
               (forges, "poll")]
    calls = []
    for module, name in patches:
        call = AsyncMock()
        monkeypatch.setattr(module, name, call)
        calls.append(call)
    docker = MagicMock()
    monkeypatch.setattr(runtime, "Docker", docker)

    async def go():
        await bot.sample()
        sections = await bot.collect()
        await bot._check_release("owner/repo")
        await bot._check_services(bot.http_session)
        return sections

    sections = asyncio.run(go())
    assert not {"docker", "services", "forges"} & {section.key for section in sections}
    assert not any(row.label in {"UPS", "Jellyfin", "Speedtest"} for row in bot._system)
    rendered = " ".join((view.text(s).description or "") + str(view.rich(s).to_dict()) for s in sections)
    assert "bad-service" not in rendered and "unreachable" not in rendered
    for call in [*calls, bot._read_ups_shutdown, bot.speedtest.read]:
        call.assert_not_called()
    docker.assert_not_called()
    assert bot.runs.latest == {}
    bot.history.close()


@pytest.mark.parametrize("fails", [False, True])
def test_docker_netdata_ups_and_release_record_actual_calls(tmp_path, monkeypatch, fails):
    from unittest.mock import AsyncMock, MagicMock

    from shazzzbot import netdata, releases, ups
    from shazzzbot.host import Snapshot
    from tests.botkit import make_bot

    bot = make_bot(tmp_path, ups="ups@private", netdata_url="http://private")
    bot.http_session = MagicMock()
    bot.docker = SimpleNamespace(list=AsyncMock(return_value=[]), info=AsyncMock(return_value=None))
    if fails:
        bot.docker.list.side_effect = TimeoutError("private")
        bot.docker.info.side_effect = TimeoutError("private")
    monkeypatch.setattr(netdata, "alarms", AsyncMock(return_value=[]))
    if fails:
        netdata.alarms.side_effect = TimeoutError("private")
    monkeypatch.setattr(ups, "read", AsyncMock(return_value=ups.Reading()))
    monkeypatch.setattr(ups, "_failure", "timeout" if fails else None)
    monkeypatch.setattr(releases, "fetch", AsyncMock(return_value=releases.Check(None, "timeout" if fails else None)))
    monkeypatch.setattr(bot.host, "poll", MagicMock(return_value=Snapshot()))

    async def go():
        await bot.sample()
        await bot._issues(Snapshot(), None, frozenset())
        await bot._check_release("owner/repo")
        previous = bot.runs.latest["release"]
        await bot._check_release("owner/repo")
        assert bot.runs.latest["release"] is previous

    asyncio.run(go())
    for name in ("docker", "netdata", "ups", "release"):
        assert (bot.runs.latest[name].error is not None) is fails
    assert bot.collector_why.get("release") == (["timeout"] if fails else None)
    releases.fetch.assert_awaited_once()
    bot.history.close()


@pytest.mark.parametrize("fails", [False, True])
def test_jellyfin_and_services_record_safe_failures(tmp_path, monkeypatch, fails):
    from unittest.mock import AsyncMock, MagicMock

    from shazzzbot import jellyfin, services
    from tests.botkit import make_bot

    bot = make_bot(tmp_path, jellyfin_url="http://private", services=[services.Service("private")])
    bot.http_session = MagicMock()
    bot._read_tasks = AsyncMock(return_value=None)
    bot._check_release = AsyncMock()
    monkeypatch.setattr(jellyfin, "streams", AsyncMock(return_value=Counter()))
    monkeypatch.setattr(services, "check_all", AsyncMock(return_value=[]))
    if fails:
        jellyfin.streams.side_effect = ValueError("private")
        services.check_all.side_effect = OSError("private")

    async def go():
        await bot.collect()
        if bot._svc_task:
            await bot._svc_task

    asyncio.run(go())
    assert bot.runs.latest["jellyfin"].error == ("ValueError" if fails else None)
    assert bot.runs.latest["services"].error == ("OSError" if fails else None)
    bot.history.close()


def test_failed_service_checks_record_why_and_a_clean_run_clears_it(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from shazzzbot import panel, relay, services
    from tests.botkit import make_bot

    bot = make_bot(tmp_path, services=[services.Service("web"), services.Service("db")])
    bot.http_session = MagicMock()
    bot._read_tasks = AsyncMock(return_value=None)
    bot._check_release = AsyncMock()
    bad = services.Result(panel.CRITICAL, "stopped", "-", "-", "-", "container stopped")
    good = services.Result(panel.FINE, "ok", "2ms", "-", "-")
    monkeypatch.setattr(services, "check_all", AsyncMock(return_value=[good, bad]))

    async def go():
        await bot.collect()
        if bot._svc_task:
            await bot._svc_task

    bot.cfg.relays = [SimpleNamespace(url="https://192.0.2.9:8443")]
    bot.cfg.public_host = "host.example"
    monkeypatch.setattr(bot, "_check_nodes", AsyncMock())
    bot.nodes = [(panel.WARNING, 0.0, "unreachable (ClientConnectorError: Cannot connect to host 192.0.2.9:8443)")]
    monkeypatch.setattr(relay, "open_ports_any", AsyncMock(return_value=None))
    asyncio.run(go())
    assert bot.runs.latest["services"].error == "failed"
    assert bot.collector_why["services"] == ["db: container stopped", "relay 1: unreachable",
                                             "open-port check: no result"]
    bot.nodes = []
    bot.cfg.relays = []
    services.check_all.return_value = [good, good]
    bot._svc_at = float("-inf")
    asyncio.run(go())
    assert bot.runs.latest["services"].error is None and "services" not in bot.collector_why
    bot.history.close()


@pytest.mark.parametrize("failure", [None, "Problem", "RuntimeError"])
def test_monitor_collector_health_is_fetch_health_not_ci_health(monkeypatch, failure):
    from unittest.mock import AsyncMock

    from shazzzbot import forge, forges, panel
    from shazzzbot.collectors import Runs
    from tests.forgeskit import setting
    from tests.test_forge import TOKEN, api

    monkeypatch.setenv("TEST_FORGE_TOKEN", TOKEN)
    monitor = forges.Monitor(setting(show=("ci",)), 0)
    method = AsyncMock(return_value=[forge.Entry("owner/repo", ("failed",), level=panel.CRITICAL)])
    failure = {None: None, "Problem": forge.Problem("unreachable"), "RuntimeError": RuntimeError("private")}[failure]
    if failure is not None:
        method.side_effect = failure
    monkeypatch.setattr(monitor.client, "ci", method)
    runs = Runs()
    session = api().session

    async def go():
        await monitor.refresh(session, runs)
        record = runs.latest["forges 1"]
        assert record.error == (type(failure).__name__ if failure else None)
        assert runs.latest["forges"].error == record.error
        await monitor.refresh(session, runs)
        assert runs.latest["forges 1"] is record
        assert monitor.start(session, runs) is None

    asyncio.run(go())
    assert "private" not in repr(runs.latest)


def test_unset_forge_token_records_failed_collection_without_network(monkeypatch):
    from shazzzbot import forges
    from shazzzbot.collectors import Runs
    from tests.forgeskit import setting
    from tests.test_forge import api

    monkeypatch.delenv("TEST_FORGE_TOKEN", raising=False)
    runs = Runs()
    monitor = forges.Monitor(setting(show=("ci",)), 0)
    session = api().session
    asyncio.run(forges.poll([monitor], session, 1, runs))
    assert runs.latest["forges 1"].error == "Problem"
    session.get.assert_not_called()


@pytest.mark.parametrize("disabled", [False, True])
def test_start_constructs_docker_only_when_enabled(tmp_path, monkeypatch, disabled):
    from unittest.mock import AsyncMock, MagicMock

    import discord

    from shazzzbot import panelwork, preview
    from tests.botkit import make_bot

    bot = make_bot(tmp_path, docker_proxy="http://proxy", collectors_disabled=["docker"] if disabled else [])
    monkeypatch.setattr(bot.sample_loop, "start", MagicMock())
    monkeypatch.setattr(preview, "start", AsyncMock())
    monkeypatch.setattr(discord.Bot, "start", AsyncMock())
    session = MagicMock()
    monkeypatch.setattr(panelwork.aiohttp, "ClientSession", MagicMock(return_value=session))
    create = MagicMock()
    monkeypatch.setattr(panelwork, "Docker", create)
    asyncio.run(bot.start("private"))
    assert create.call_count == (0 if disabled else 1)
    assert bot.docker is None if disabled else bot.docker is create.return_value
    bot.history.close()


@pytest.mark.parametrize("name", ["docker", "release", "ups", "netdata", "jellyfin"])
def test_unexpected_fetch_failure_is_recorded_and_reraised_unchanged(tmp_path, monkeypatch, name):
    from unittest.mock import AsyncMock, MagicMock

    from shazzzbot import jellyfin, netdata, releases, ups
    from shazzzbot.host import Snapshot
    from tests.botkit import make_bot

    bot = make_bot(tmp_path)
    bot.http_session = MagicMock()
    error = RuntimeError("private")
    if name == "docker":
        bot.docker = SimpleNamespace(list=AsyncMock(side_effect=error))
        call = bot._poll_docker()
    elif name == "release":
        monkeypatch.setattr(releases, "fetch", AsyncMock(side_effect=error))
        call = bot._check_release("owner/repo")
    elif name == "ups":
        bot.cfg.ups = "ups@private"
        monkeypatch.setattr(ups, "read", AsyncMock(side_effect=error))
        call = bot.sample()
    elif name == "netdata":
        bot.cfg.netdata_url = "http://private"
        monkeypatch.setattr(netdata, "alarms", AsyncMock(side_effect=error))
        call = bot._issues(Snapshot(), None, frozenset())
    else:
        bot.cfg.jellyfin_url = "http://private"
        bot._read_tasks = AsyncMock(return_value=None)
        monkeypatch.setattr(jellyfin, "streams", AsyncMock(side_effect=error))
        call = bot.collect()
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(call)
    assert caught.value is error
    assert bot.runs.latest[name].error == "RuntimeError"
    assert "private" not in repr(bot.runs.latest)
    bot.history.close()
