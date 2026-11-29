import asyncio
import logging
import math
import re
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from shazzzbot import (
    board_delivery,
    health,
    hostsource,
    looplag,
    panelwork,
    postcheck,
    prep,
    preview,
    unraidapi,
    upgradegate,
)
from shazzzbot import bot as runtime
from shazzzbot.config import Config, Output
from shazzzbot.host import Snapshot
from tests.test_unraidapi_integration import fixture_response
from tests.test_unraidapi_models import NOW, interface
from tests.test_upgradegate import GENERATION, proof


@pytest.fixture(autouse=True)
def isolate_admission(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTBEAT", str(tmp_path / "heartbeat"))


def settings(tmp_path, source):
    return Config("fixture-token", 10, [Output(20)], host_source=source, unraid_api_url="https://unraid.example",
                  state_file=str(tmp_path / "state.json"))


@pytest.mark.parametrize("optional", ["missing", "unreadable"])
def test_bot_trial_defers_external_work_and_resumes_once(tmp_path, monkeypatch, caplog, optional):
    root = tmp_path / "proof"
    root.mkdir(mode=0o711)
    if optional == "unreadable":
        (root / "admitted").symlink_to("committed")
    gate = upgradegate.Gate(GENERATION, root)
    bot = runtime.Bot(settings(tmp_path, "files"), upgrade=gate)
    workers, sync, doctor = AsyncMock(), AsyncMock(), AsyncMock()
    panel_start, cleanup, parity = Mock(), Mock(), Mock()
    monkeypatch.setattr(panelwork, "start_workers", workers)
    monkeypatch.setattr(discord.Bot, "on_connect", sync)
    monkeypatch.setattr(discord.Bot, "process_application_commands", AsyncMock())
    monkeypatch.setattr(bot, "is_ready", lambda: True)
    monkeypatch.setattr(bot.panel_loop, "start", panel_start)
    monkeypatch.setattr(bot.panel_loop, "is_running", lambda: panel_start.called)
    monkeypatch.setattr(bot.cleanup, "start", cleanup)
    monkeypatch.setattr(bot.parity_log, "start", parity)
    monkeypatch.setattr(panelwork.doctor, "startup", doctor)
    outsider = SimpleNamespace(id=99, leave=AsyncMock())
    interaction = SimpleNamespace(guild_id=bot.cfg.guild_id, channel_id=20)

    async def gateway(_self, token, *, reconnect):
        await bot.on_connect()
        await bot.on_ready()
        await bot.on_guild_join(outsider)
        await bot.process_application_commands(interaction)
        for operation in (workers, sync, doctor, panel_start, cleanup, parity, outsider.leave):
            operation.assert_not_called()
        discord.Bot.process_application_commands.assert_not_called()
        await asyncio.sleep(0)
        assert health.ok(trial=True)
        proof(root, "committed")
        await asyncio.wait_for(gate.task, 3)
        assert gate.active
        workers.assert_awaited_once()
        sync.assert_awaited_once()
        doctor.assert_awaited_once()
        panel_start.assert_called_once()
        cleanup.assert_called_once()
        parity.assert_called_once()
        await bot.on_connect()
        await bot.on_guild_join(outsider)
        await bot.process_application_commands(interaction)
        assert sync.await_count == 2 and workers.await_count == 1
        outsider.leave.assert_awaited_once()
        discord.Bot.process_application_commands.assert_awaited_once()

    monkeypatch.setattr(discord.Bot, "start", gateway)

    async def exercise():
        try:
            await bot.start("fixture")
        finally:
            await bot.close()
        assert gate.task is None

    asyncio.run(exercise())
    assert caplog.text.count("admission marker is unavailable") == 1


def test_bot_restarts_a_committed_generation_without_the_optional_marker(tmp_path, monkeypatch, caplog):
    tmp_path.chmod(0o711)
    proof(tmp_path, "committed")
    gate = upgradegate.Gate(GENERATION, tmp_path)
    bot = runtime.Bot(settings(tmp_path, "files"), upgrade=gate)
    workers, login = AsyncMock(), AsyncMock()
    monkeypatch.setattr(panelwork, "start_workers", workers)
    monkeypatch.setattr(discord.Bot, "start", login)

    async def exercise():
        try:
            await bot.start("fixture")
            assert gate.active and gate.task is None
            workers.assert_awaited_once()
            login.assert_awaited_once()
        finally:
            await bot.close()

    asyncio.run(exercise())
    assert caplog.text.count("admission marker is unavailable") == 1


def test_trial_sync_failure_never_publishes_normal_heartbeat_and_closes(tmp_path, monkeypatch, caplog):
    root = tmp_path / "proof"
    root.mkdir(mode=0o711)
    gate = upgradegate.Gate(GENERATION, root)
    bot = runtime.Bot(settings(tmp_path, "files"), upgrade=gate)
    response = SimpleNamespace(status=500, reason="Server Error")
    sync = AsyncMock(side_effect=discord.HTTPException(response, "private detail"))
    base_close = AsyncMock()
    monkeypatch.setattr(panelwork, "start_workers", AsyncMock())
    monkeypatch.setattr(discord.Bot, "on_connect", sync)
    monkeypatch.setattr(discord.Bot, "close", base_close)
    monkeypatch.setattr(bot, "is_ready", lambda: True)
    monkeypatch.setattr(bot, "sample", AsyncMock())

    async def gateway(_self, token, *, reconnect):
        await bot.on_connect()
        await bot.on_ready()
        task = gate.task
        await bot.sample_loop.coro(bot)
        assert not health.ok()
        proof(root, "committed")
        await asyncio.wait_for(task, 3)
        assert gate.task is None and bot.activation_failed
        base_close.assert_awaited_once()
        await bot.sample_loop.coro(bot)
        assert not health.ok()

    monkeypatch.setattr(discord.Bot, "start", gateway)
    asyncio.run(bot.start("fixture"))
    assert "Data generation activation failed (HTTPException)" in caplog.text
    assert "private detail" not in caplog.text


@pytest.mark.parametrize("order", ["connect-first", "ready-first"])
def test_committed_restart_publishes_heartbeat_only_after_sync_and_ready(tmp_path, monkeypatch, order):
    tmp_path.chmod(0o711)
    proof(tmp_path, "committed")
    proof(tmp_path, "admitted")
    bot = runtime.Bot(settings(tmp_path, "files"), upgrade=upgradegate.Gate(GENERATION, tmp_path))
    panel_start = Mock()
    monkeypatch.setattr(panelwork, "start_workers", AsyncMock())
    monkeypatch.setattr(discord.Bot, "start", AsyncMock())
    monkeypatch.setattr(discord.Bot, "on_connect", AsyncMock())
    monkeypatch.setattr(bot.panel_loop, "start", panel_start)
    monkeypatch.setattr(bot.panel_loop, "is_running", lambda: panel_start.called)
    monkeypatch.setattr(bot.cleanup, "start", Mock())
    monkeypatch.setattr(bot.parity_log, "start", Mock())
    monkeypatch.setattr(bot, "sample", AsyncMock())

    async def beat():
        await bot.sample_loop.coro(bot)
        return health.ok()

    async def ready_twice(released):
        first = asyncio.create_task(bot.on_ready())
        await asyncio.sleep(0)
        await bot.on_ready()
        assert not await beat()
        released.set()
        await first

    async def exercise():
        released = asyncio.Event()

        async def doctor(_bot):
            await released.wait()

        monkeypatch.setattr(panelwork.doctor, "startup", doctor)
        try:
            await bot.start("fixture")
            assert not await beat()
            if order == "connect-first":
                await bot.on_connect()
                assert not await beat()
                await ready_twice(released)
            else:
                await ready_twice(released)
                assert not await beat()
                await bot.on_connect()
            assert await beat()
        finally:
            await bot.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("failing", ["sync", "ready"])
def test_committed_startup_callback_failure_closes_once_and_later_failures_raise(tmp_path, monkeypatch, caplog,
                                                                                 failing):
    tmp_path.chmod(0o711)
    proof(tmp_path, "committed")
    proof(tmp_path, "admitted")
    bot = runtime.Bot(settings(tmp_path, "files"), upgrade=upgradegate.Gate(GENERATION, tmp_path))
    boom = RuntimeError("private detail")
    base_close = AsyncMock()
    monkeypatch.setattr(panelwork, "start_workers", AsyncMock())
    monkeypatch.setattr(discord.Bot, "start", AsyncMock())
    monkeypatch.setattr(discord.Bot, "close", base_close)
    monkeypatch.setattr(discord.Bot, "on_connect", AsyncMock(side_effect=boom if failing == "sync" else None))
    monkeypatch.setattr(panelwork.doctor, "startup", AsyncMock(side_effect=boom if failing == "ready" else None))
    monkeypatch.setattr(bot.panel_loop, "start", Mock())
    monkeypatch.setattr(bot.panel_loop, "is_running", lambda: True)
    monkeypatch.setattr(bot.cleanup, "start", Mock())
    monkeypatch.setattr(bot.parity_log, "start", Mock())

    async def exercise():
        await bot.start("fixture")
        await bot.on_connect()
        await bot.on_ready()
        await bot.on_connect()
        assert bot.activation_failed
        assert bot.commands_synced.is_set() == (failing == "ready")
        base_close.assert_awaited_once()

    asyncio.run(exercise())
    assert caplog.text.count("Data generation activation failed (RuntimeError)") == 1
    assert "private detail" not in caplog.text


def test_a_duplicate_ready_during_guild_departure_never_completes_startup(tmp_path, monkeypatch):
    tmp_path.chmod(0o711)
    proof(tmp_path, "committed")
    proof(tmp_path, "admitted")
    bot = runtime.Bot(settings(tmp_path, "files"), upgrade=upgradegate.Gate(GENERATION, tmp_path))
    monkeypatch.setattr(bot.panel_loop, "start", Mock())
    monkeypatch.setattr(bot.panel_loop, "is_running", lambda: True)
    monkeypatch.setattr(bot.cleanup, "start", Mock())
    monkeypatch.setattr(bot.parity_log, "start", Mock())
    doctor = AsyncMock()
    monkeypatch.setattr(panelwork.doctor, "startup", doctor)

    async def exercise():
        left = asyncio.Event()
        calls = []

        async def leave():
            calls.append(1)
            if len(calls) == 1:
                await left.wait()

        monkeypatch.setattr(runtime.Bot, "guilds", [SimpleNamespace(id=99, leave=leave)])
        assert bot.upgrade.committed()
        bot.upgrade.active = True
        bot.commands_synced.set()
        first = asyncio.create_task(bot.on_ready())
        await asyncio.sleep(0)
        await asyncio.wait_for(bot.on_ready(), 3)
        assert len(calls) == 2 and not bot._startup_complete()
        doctor.assert_not_awaited()
        left.set()
        await asyncio.wait_for(first, 3)
        assert bot._startup_complete()
        doctor.assert_awaited_once()

    asyncio.run(exercise())


def test_a_failed_first_guild_departure_lets_the_next_ready_retry_the_startup_checks(tmp_path, monkeypatch):
    bot = runtime.Bot(settings(tmp_path, "files"))
    monkeypatch.setattr(bot.panel_loop, "start", Mock())
    monkeypatch.setattr(bot.panel_loop, "is_running", lambda: True)
    monkeypatch.setattr(bot.cleanup, "start", Mock())
    monkeypatch.setattr(bot.parity_log, "start", Mock())
    doctor = AsyncMock()
    monkeypatch.setattr(panelwork.doctor, "startup", doctor)
    leave = AsyncMock(side_effect=[RuntimeError("transient"), None])
    monkeypatch.setattr(runtime.Bot, "guilds", [SimpleNamespace(id=99, leave=leave)])

    async def exercise():
        with pytest.raises(RuntimeError):
            await bot.on_ready()
        doctor.assert_not_awaited()
        await bot.on_ready()
        doctor.assert_awaited_once()
        bot.cleanup.start.assert_called_once()

    asyncio.run(exercise())


def test_file_mode_starts_without_an_api_session_and_keeps_the_file_warmup(tmp_path, monkeypatch):
    bot = runtime.Bot(settings(tmp_path, "files"))
    api_start = AsyncMock(side_effect=AssertionError("file mode cannot start an API session"))
    monkeypatch.setattr(hostsource.ApiSource, "start", api_start)
    monkeypatch.setattr(bot.sample_loop, "start", Mock())
    monkeypatch.setattr(preview, "start", AsyncMock())
    monkeypatch.setattr(discord.Bot, "start", AsyncMock())
    bot.host.poll = Mock(return_value=Snapshot(cpu_pct=17))

    async def go():
        try:
            await bot.start(bot.cfg.token)
            await bot.sample()
            assert bot._snap is None and not bot.history.samples
            await bot.sample()
            assert bot._snap.cpu_pct == 17 and len(bot.history.samples) == 1
            assert bot.api_source is None
        finally:
            await bot.close()

    asyncio.run(go())
    api_start.assert_not_awaited()
    assert bot.host.poll.call_count == 2


def test_switching_source_keeps_persisted_histories_and_task_baselines_separate(tmp_path, monkeypatch):
    cfg = settings(tmp_path, "files")
    original = runtime.Host
    files = runtime.Bot(cfg)
    files.host.poll = Mock(return_value=Snapshot(cpu_pct=17, top_cpu=[("file-app", 5)],
                                                app_instances={"file-app": frozenset({("100", "1")})}))

    async def go():
        await files.sample()
        await files.sample()
        files.tasks_watch.seen["procs"] = frozenset({"Mover"})
        await files.close()
        saved = {(tmp_path / name): (tmp_path / name).read_bytes() for name in ("history.db", "apps.json")}
        with monkeypatch.context() as patch:
            patch.setattr(runtime, "Host", Mock(side_effect=AssertionError("API mode cannot create Host")))
            api = runtime.Bot(replace(cfg, host_source="api"))
        healthy = Snapshot.unavailable()
        healthy.cpu_pct = 0
        healthy.ram_total_mb, healthy.ram_used_mb = 100, 50
        api.api_source = SimpleNamespace(sample=AsyncMock(side_effect=[healthy, Snapshot.unavailable()]),
                                         admission_deadline=lambda: None,
                                         close=AsyncMock())
        try:
            assert api.host is None and not api.history.samples and not api.tasks_watch.seen
            assert not api.app_history.instances["cpu"]
            await api.sample()
            await api.sample()
            rows = list(api.history.samples)
            assert len(rows) == 2 and rows[0][1:3].tolist() == [0, 50]
            assert all(math.isnan(value) for value in rows[1][1:])
        finally:
            await api.close()
        api.api_source.close.assert_awaited_once()
        assert all(path.read_bytes() == data for path, data in saved.items())
        assert (tmp_path / "history-api.db").is_file() and (tmp_path / "apps-api.json").is_file()
        assert runtime.Host is original
        restored = runtime.Bot(cfg)
        try:
            assert [row[1] for row in restored.history.samples] == [17]
            assert set(restored.app_history.instances["cpu"]["file-app"]) == {("100", "1")}
        finally:
            await restored.close()

    asyncio.run(go())


def test_api_mode_does_not_resume_a_file_parity_tracker(tmp_path, monkeypatch):
    bot = runtime.Bot(settings(tmp_path, "api"))
    tracker = Mock()
    monkeypatch.setattr(bot.parity_log, "start", tracker)
    monkeypatch.setattr(bot.panel_loop, "is_running", Mock(return_value=True))
    bot._channels_checked = True

    async def go():
        try:
            await bot.on_ready()
        finally:
            await bot.close()

    asyncio.run(go())
    tracker.assert_not_called()


def test_running_api_source_updates_and_revokes_admission_when_info_is_refused(tmp_path, monkeypatch):
    bot = runtime.Bot(settings(tmp_path, "api"))
    replies = fixture_response()
    permitted = True

    async def query(_client, operation):
        if operation is unraidapi.Operation.INFO and not permitted:
            raise unraidapi.Error("refused", 403)
        return replies[operation]

    monkeypatch.setenv("UNRAID_API_KEY", "fixture-key")
    monkeypatch.setattr(unraidapi.Client, "_query", query)

    async def exercise():
        nonlocal permitted
        try:
            source = bot.api_source = await panelwork._start_api(bot.cfg)
            marker = tmp_path / "shazzzbot-api" / "admitted"
            assert health.api_admitted()
            deadline = source.admission_deadline()
            assert deadline is not None and float(marker.read_bytes().split()[2]) <= deadline
            marker.unlink()
            await panelwork._sample_host(bot)
            assert health.api_admitted()
            permitted = False
            source._client._cache[unraidapi.Operation.INFO].next_poll = 0
            assert await source.array() is None
            assert not marker.exists() and source.admission_deadline() is None
        finally:
            await bot.close()

    asyncio.run(exercise())


def test_start_clears_an_old_marker_and_close_revokes_a_new_one(tmp_path, monkeypatch):
    cfg = settings(tmp_path, "api")
    health.publish_api_admission(time.monotonic() + 60, cfg.interval)
    assert health.api_admitted()

    async def query(_client, operation):
        assert not health.api_admitted()
        return responses[operation]

    responses = fixture_response()
    monkeypatch.setenv("UNRAID_API_KEY", "fixture-key")
    monkeypatch.setattr(unraidapi.Client, "_query", query)

    async def exercise():
        source = await panelwork._start_api(cfg)
        try:
            assert health.api_admitted()
        finally:
            await source.close()
        assert not health.api_admitted()

    asyncio.run(exercise())


def test_connected_record_matches_setup_readiness_with_error_only_logging(caplog):
    caplog.set_level(logging.ERROR, logger="shazzzbot")
    caplog.handler.setLevel(logging.INFO)
    panelwork.discord_connected()
    record, = caplog.records
    assert (record.name, record.levelno, record.message) == ("shazzzbot.connection", logging.INFO, "Discord connected")
    deploy = (Path(__file__).parents[1] / "tools/setup_deploy.sh").read_text()
    forward, previous = (re.search(r'grep -Eq "(\^[^"]+) \$connected', deploy).group(1) + " " + words
                         for words in re.findall(r"connected='([^']+)'", deploy))
    line = logging.Formatter(runtime.LOG_FORMAT).format(record)
    assert re.fullmatch(forward, line) and re.fullmatch(previous, line)
    released = "2026-11-18 11:07:53,909 INFO shazzzbot: logged in as Shazzzbot#0001"
    assert re.fullmatch(previous, released) and not re.fullmatch(forward, released)
    assert not re.fullmatch(previous, line + " suffix")


def test_invalid_local_api_key_fails_before_login_or_regular_session(tmp_path, monkeypatch):
    bot = runtime.Bot(settings(tmp_path, "api"))
    monkeypatch.delenv("UNRAID_API_KEY", raising=False)
    session = Mock(side_effect=AssertionError("no session without a key"))
    login = AsyncMock()
    monkeypatch.setattr(runtime.aiohttp, "ClientSession", session)
    monkeypatch.setattr(discord.Bot, "start", login)

    async def go():
        try:
            with pytest.raises(SystemExit, match=r"UNRAID_API_KEY .*\.env"):
                await bot.start(bot.cfg.token)
            assert bot.api_source is None
        finally:
            await bot.close()

    asyncio.run(go())
    session.assert_not_called()
    login.assert_not_awaited()


def test_startup_cancellation_closes_the_selected_source(tmp_path, monkeypatch):
    bot = runtime.Bot(settings(tmp_path, "api"))
    source = SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr(panelwork, "_start_api", AsyncMock(return_value=source))
    monkeypatch.setattr(bot.sample_loop, "start", Mock())

    async def go():
        waiting = asyncio.Event()

        async def blocked(_bot):
            waiting.set()
            await asyncio.Future()

        monkeypatch.setattr(preview, "start", blocked)
        started = asyncio.create_task(bot.start(bot.cfg.token))
        try:
            await asyncio.wait_for(waiting.wait(), 2)
            started.cancel()
            with pytest.raises(asyncio.CancelledError):
                await started
            source.close.assert_awaited_once()
            assert looplag._task is None
        finally:
            await bot.close()

    asyncio.run(go())


@pytest.fixture
def api_readings(monkeypatch):
    readings = SimpleNamespace(steady=0.0, admitted=True)
    clock = SimpleNamespace(monotonic=lambda: readings.steady, time=lambda: NOW + readings.steady)
    monkeypatch.setattr(hostsource, "time", clock)
    monkeypatch.setattr(unraidapi, "time", clock)
    monkeypatch.setenv("UNRAID_API_KEY", "fixture-key")
    responses = fixture_response()
    responses[unraidapi.Operation.NETWORK]["network"] = [interface(age=29)]

    async def query(_client, operation):
        if operation is unraidapi.Operation.INFO and not readings.admitted:
            raise unraidapi.Error("refused", 403)
        return responses[operation]

    monkeypatch.setattr(unraidapi.Client, "_query", query)
    return readings


def test_api_status_refreshes_expired_samples_and_drops_revoked_render(tmp_path, api_readings):
    cfg = replace(settings(tmp_path, "api"), outputs=[Output(20, {"system": "text"}, ["system"])])
    bot = runtime.Bot(cfg)

    async def go():
        try:
            bot.api_source = await panelwork._start_api(cfg, lambda: panelwork.invalidate_api_render(bot))
            await bot.sample()
            embeds, _ = await bot.status_reply()
            assert "fixture-unraid" in str([e.to_dict() for e in embeds])
            node = bot.node_inventory()[0]
            assert node.hostname == "fixture-unraid"
            assert next(row for row in bot._system if row.label == "CPU").text.startswith("0%")
            expired = bot._snapshot
            api_readings.steady = 2
            await bot.status_reply()
            assert bot._snapshot is not expired
            assert next(row for row in bot._system if row.label == "CPU").text.startswith("-")

            api_readings.admitted = False
            api_readings.steady = 61
            assert await bot._read_array() is None
            assert bot._sections == [] and bot._snapshot is None and bot.array is None
            assert bot.node_inventory()[0].hostname == "unknown"
            assert "fixture-unraid" not in bot.update_report(node)
            embeds, _ = await bot.status_reply()
            assert "fixture-unraid" not in str([e.to_dict() for e in embeds])
        finally:
            await bot.close()

    asyncio.run(go())


def test_api_panel_discards_expired_preparation_and_late_images(tmp_path, monkeypatch, api_readings):
    cfg = settings(tmp_path, "api")
    bot = runtime.Bot(cfg)
    discord_send = AsyncMock()
    channel = SimpleNamespace(send=discord_send)
    stale_files = []

    async def late_images(_message):
        api_readings.steady = 2
        return stale_files

    async def wait(_delay):
        api_readings.steady = 2

    async def go():
        try:
            bot.api_source = await panelwork._start_api(cfg)
            await bot.sample()
            sections = await bot.collect()
            snapshot = bot._snapshot
            assert snapshot.api_until == 1
            bot.main.snapshot = snapshot
            monkeypatch.setattr(bot, "image_files", late_images)
            assert await board_delivery._send(bot, channel, bot.main, True) is None
            discord_send.assert_not_awaited()

            api_readings.steady = 0
            monkeypatch.setattr(prep, "upcoming", lambda _bot, now: (now + 1, []))
            monkeypatch.setattr(prep, "hold", wait)
            assert await prep.ahead(bot) is None
            await bot.refresh(prepared=prep.Prepared(time.time(), sections, snapshot=snapshot))
            assert bot._snapshot is not snapshot
            assert next(row for row in bot._system if row.label == "CPU").text.startswith("-")
        finally:
            await bot.close()

    asyncio.run(go())


def test_api_collection_blanks_a_sample_that_expires_during_gather(tmp_path, monkeypatch, api_readings):
    cfg = settings(tmp_path, "api")
    bot = runtime.Bot(cfg)
    real_issues = bot._issues

    async def slow_issues(*args):
        api_readings.steady = 2
        return await real_issues(*args)

    monkeypatch.setattr(bot, "_issues", slow_issues)

    async def go():
        try:
            bot.api_source = await panelwork._start_api(cfg)
            await bot.sample()
            sections = {section.key: section for section in await bot.collect()}
            assert next(row for row in bot._system if row.label == "CPU").text.startswith("-")
            assert sections["disks"].parts[0].rows == [(0, ("-",))]
        finally:
            await bot.close()

    asyncio.run(go())


def test_api_status_reply_drops_a_render_that_expires_while_it_is_built(tmp_path, monkeypatch, api_readings):
    bot = runtime.Bot(settings(tmp_path, "api"))

    def blank(embeds):
        return [(e.title, e.description, e.image) for e in embeds] == [
            (bot.cfg.title, "Unraid API data: -", None)]

    async def go():
        try:
            assert await panelwork._sample_host(bot) == Snapshot.unavailable()
            bot.api_source = await panelwork._start_api(bot.cfg)
            await bot.sample()
            api_readings.steady = 2
            collect = bot.collect

            async def expiring_collect():
                sections = await collect()
                api_readings.steady += 60
                return sections

            monkeypatch.setattr(bot, "collect", expiring_collect)
            embeds, files = await bot.status_reply()
            assert blank(embeds) and files == []

            monkeypatch.setattr(bot, "collect", collect)

            async def late_images(_board):
                api_readings.steady += 60
                return [discord.File(__file__)]

            monkeypatch.setattr(bot, "image_files", late_images)
            embeds, files = await bot.status_reply()
            assert blank(embeds) and files == []
        finally:
            await bot.close()

    asyncio.run(go())


def test_api_delivery_refunds_its_permit_and_skips_recovery_for_an_expired_render(
        tmp_path, monkeypatch, api_readings):
    cfg = settings(tmp_path, "api")
    bot = runtime.Bot(cfg)
    channel = SimpleNamespace(send=AsyncMock())

    async def expiring_recover(*args):
        api_readings.steady = 2

    async def go():
        try:
            bot.api_source = await panelwork._start_api(cfg)
            await bot.sample()
            await bot.collect()
            bot.main.snapshot = bot._snapshot
            api_readings.steady = 2
            sends = list(bot.rate_budget.global_sends)
            assert await board_delivery.send(bot, channel, bot.main, True) is None
            assert list(bot.rate_budget.global_sends) == sends

            api_readings.steady = 0
            bot.main.post_nonce = "fixture-nonce"
            monkeypatch.setattr(postcheck, "recover", expiring_recover)
            assert await board_delivery._send(bot, channel, bot.main, False) is None
            channel.send.assert_not_awaited()
        finally:
            await bot.close()

    asyncio.run(go())


def test_a_file_mode_startup_failure_stops_the_lag_probe_and_raises(tmp_path, monkeypatch):
    bot = runtime.Bot(settings(tmp_path, "files"))
    monkeypatch.setattr(bot.sample_loop, "start", Mock())
    async def failing(_bot):
        assert looplag._task is not None
        raise RuntimeError("preview bind failed")

    monkeypatch.setattr(preview, "start", failing)

    async def go():
        try:
            with pytest.raises(RuntimeError, match="preview bind failed"):
                await bot.start(bot.cfg.token)
            assert looplag._task is None and bot.api_source is None
        finally:
            await bot.close()

    asyncio.run(go())


@pytest.mark.parametrize(("deferred", "ready", "expected"), [
    ({"ready"}, False, []),
    ({"connect"}, True, ["connect"]),
    ({"ready"}, True, ["ready"]),
])
def test_admitting_a_trial_replays_only_deferred_and_ready_events(tmp_path, monkeypatch, deferred, ready, expected):
    gate = upgradegate.Gate(GENERATION, tmp_path)
    bot = runtime.Bot(settings(tmp_path, "files"), upgrade=gate)
    gate.deferred.update(deferred)
    events = []

    async def wait(beat):
        events.append("wait")
        before = (tmp_path / "heartbeat.trial").exists()
        assert beat() is ready
        assert (tmp_path / "heartbeat.trial").exists() == (ready or before)

    async def start_workers(_bot):
        events.append("workers")

    async def replay(event):
        assert gate.active
        events.append(event)

    wait_for_commit = AsyncMock(side_effect=wait)
    workers = AsyncMock(side_effect=start_workers)
    monkeypatch.setattr(gate, "wait", wait_for_commit)
    monkeypatch.setattr(bot, "is_ready", lambda: ready)
    monkeypatch.setattr(panelwork, "start_workers", workers)
    monkeypatch.setattr(bot, "on_connect", lambda: replay("connect"))
    monkeypatch.setattr(bot, "on_ready", lambda: replay("ready"))
    asyncio.run(bot._admit_trial())
    wait_for_commit.assert_awaited_once_with(bot._trial_heartbeat)
    workers.assert_awaited_once_with(bot)
    assert events == ["wait", "workers", *expected] and not gate.deferred


def test_repeated_activation_failure_does_not_close_twice(tmp_path, monkeypatch, caplog):
    bot = runtime.Bot(settings(tmp_path, "files"))
    close = AsyncMock()
    monkeypatch.setattr(bot, "close", close)

    async def fail_twice():
        await bot._activation_failed(RuntimeError("private"))
        await bot._activation_failed(ValueError("second"))

    asyncio.run(fail_twice())
    close.assert_awaited_once()
    assert caplog.text.count("Data generation activation failed") == 1
    assert "private" not in caplog.text and "second" not in caplog.text
