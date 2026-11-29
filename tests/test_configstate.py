import asyncio
import copy
import json
import logging
import math
import os
import threading
from datetime import date, datetime, time
from types import SimpleNamespace

import pytest

from shazzzbot import configstate, discordlog, previewcfg, schemaview, stateio

BASE = ('config_format = 1\nguild_id = 1\norder = ["system", "disks"]\n'
        '[system]\ntitle = "File title"\n'
        '[services]\nignore = ["private service"]\n'
        '[[outputs]]\nchannel = 2\nsections = ["system", "disks"]\n[outputs.render]\ndisks = "text"\n')


def test_base_writes_require_the_shared_configuration_lock(tmp_path):
    state = configstate.State(BASE)
    path = tmp_path / "config.toml"
    with pytest.raises(RuntimeError, match="lock is required"):
        asyncio.run(state.write_base(None, str(path), BASE, None))
    assert not path.exists()


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "test")
    path = tmp_path / "config.toml"
    path.write_text(BASE.replace('guild_id = 1', f'guild_id = 1\nstate_file = "{tmp_path}/state.json"'))
    return path


def bot(cfg, state):
    child = SimpleNamespace(render={}, image_wanted=False, edit_slot=5, sections=[])
    board = SimpleNamespace(render={}, messages=[child], image_wanted=False, edit_slot=5, sections=[])
    return SimpleNamespace(cfg=cfg, settings=state, boards=[board], tz=None, rate_budget=discordlog.Budget())


def stored(path, values):
    path.write_text(json.dumps({"format": 1, "values": values}))
    path.chmod(0o600)


def test_exact_allowlist_is_derived_from_the_editor_schema():
    keys = configstate.keys()
    assert {k.partition(".")[0] for k in keys} == set(schemaview.editable())
    assert "services.columns" in keys and "services.ignore" not in keys and "services.checks" not in keys
    assert "tasks.rename" in keys and "tasks.rename.arbitrary" not in keys
    assert "perms.admin" not in keys and "outputs.render" not in keys
    assert {"timezone", "green_ok", "order", "system.title", "tasks.ignore",
            "thresholds.temp", "render.disks"} <= keys.keys()


@pytest.mark.parametrize("key", ["host.source", "unraid_api.url", "unraid_api.tls_name", "unraid_api.tls_sha256"])
def test_unraid_source_settings_cannot_be_overridden_live(key):
    with pytest.raises(ValueError, match="setting cannot be overridden"):
        configstate.validate({key: "api"})


@pytest.mark.parametrize("text, value", [('"UTC"', "UTC"), ("42", 42), ("false", False),
                                       ("[1, 2]", [1, 2]), ('{"task.name" = "Backup"}', {"task.name": "Backup"})])
def test_one_toml_value_is_parsed_without_normalizing_it(text, value):
    assert configstate.parse(text) == value


@pytest.mark.parametrize("text", ["1\nx = 2", "1\n[extra]", "nan", "inf", "-inf", "2000-01-01",
                                 "12:34:56", "2000-01-01T01:00:00Z", '"' + "a" * 32768 + '"'])
def test_unsupported_or_multiple_toml_values_are_refused(text):
    with pytest.raises(ValueError):
        configstate.parse(text)


@pytest.mark.parametrize("value", [None, (1, 2), {1: "value"}, math.inf, math.nan,
                                  date(2000, 1, 1), time(1), datetime(2000, 1, 1)])
def test_json_conversion_never_accepts_other_types(value):
    with pytest.raises(ValueError):
        configstate.validate({"tasks.rename": {"task": value}})


def test_depth_is_bounded():
    value = 1
    for _ in range(18):
        value = [value]
    with pytest.raises(ValueError, match="deeply nested"):
        configstate.validate({"tasks.ignore": value})


@pytest.mark.parametrize("values", [[], {"guild_id": 3}, {"services.ignore": []}, {"tasks.shown": 0},
                                   {"timezone": 3}, {"render.disks": "invalid"}])
def test_invalid_values_are_refused_before_saving(source, values):
    path = source.with_name("config-overrides.json")
    with pytest.raises((ValueError, TypeError)):
        configstate.save(str(path), values)
    assert not path.exists()


@pytest.mark.transition("display-overrides", "absent", 1, "forward")
def test_startup_and_restart_apply_all_supported_kinds_without_touching_the_file(source):
    original = source.read_bytes()
    values = {"system.title": "Override", "timezone": "America/Los_Angeles", "tasks.ignore": ["backup"],
              "tasks.rename": {"task.with.dots": "Nightly"}, "thresholds.temp": 50,
              "services.columns": ["Home", "VPN", "Web"], "render.disks": "embed", "green_ok": True}
    path = source.with_name("config-overrides.json")
    configstate.save(str(path), values)
    assert path.stat().st_mode & 0o777 == 0o600
    for _ in range(2):
        cfg, state = configstate.State.load(str(source))
        assert not state.error and state.values == values and state.base == source.read_text()
        assert cfg.title == "Override" and cfg.tasks_ignore == ["backup"]
        assert cfg.tasks_rename == {"task.with.dots": "Nightly"}
        assert cfg.thresholds["temp"] == (50, math.inf) and cfg.service_columns == ["Home", "VPN", "Web"]
        assert cfg.outputs[0].render == {"disks": "text"} and cfg.render["disks"] == "embed"
        assert cfg.services_ignore == ["private service"]
    assert source.read_bytes() == original
    assert json.loads(path.read_text())["values"]["thresholds.temp"] == 50


def test_missing_overrides_start_empty_without_a_log_or_write(source, caplog):
    cfg, state = configstate.State.load(str(source))
    assert cfg.title == "File title" and state.values == {} and not state.error
    assert not caplog.records and not source.with_name("config-overrides.json").exists()


@pytest.mark.parametrize("raw", ['not json', '{}', pytest.param('{"format": 2, "values": {}}',
                                             marks=pytest.mark.transition("display-overrides", "absent", 1, "refusal")),
                                '{"format": 1, "values": [], "extra": 1}',
                                '{"format": 1, "values": {"tasks.shown": 0}}',
                                '{"format": 1, "values": {"timezone": "Invalid/Timezone"}}',
                                '{"format": 1, "values": {"green_ok": true, "green_ok": false}}'])
def test_invalid_state_falls_back_and_refuses_writes_without_logging_contents(source, raw, caplog):
    path = source.with_name("config-overrides.json")
    path.write_text(raw)
    path.chmod(0o600)
    cfg, state = configstate.State.load(str(source))
    assert cfg.title == "File title" and state.error == configstate.UNREADABLE and not state.values
    assert len(caplog.records) == 1 and caplog.records[0].levelno == logging.ERROR
    assert str(source) not in caplog.text and raw not in caplog.text

    async def go():
        async with state.lock:
            with pytest.raises(ValueError, match="unreadable"):
                state.commit(bot(cfg, state), {"system.title": "New"})
    asyncio.run(go())
    assert path.read_text() == raw


def test_removed_keys_are_ignored_and_reported_without_logging_them(source, caplog):
    path = source.with_name("config-overrides.json")
    stored(path, {"private-key": "private-value", "system.title": "Active"})
    cfg, state = configstate.State.load(str(source))
    assert cfg.title == "Active" and state.values == {"system.title": "Active"} and state.ignored == 1
    assert "1 settings are no longer editable" in caplog.text
    assert "private" not in caplog.text and not state.error


@pytest.mark.parametrize("kind", ["symlink", "fifo", "directory", "mode", "owner", "size"])
def test_untrusted_override_files_fail_closed(source, monkeypatch, kind):
    path = source.with_name("config-overrides.json")
    if kind == "symlink":
        path.symlink_to(source)
    elif kind == "fifo":
        os.mkfifo(path, 0o600)
    elif kind == "directory":
        path.mkdir()
    else:
        stored(path, {})
        if kind == "mode":
            path.chmod(0o644)
        elif kind == "owner":
            monkeypatch.setattr(stateio, "os", SimpleNamespace(**(vars(os) | {"getuid": lambda: os.getuid() + 1})))
        else:
            monkeypatch.setattr(configstate, "MAX_BYTES", 4)
    cfg, state = configstate.State.load(str(source))
    assert cfg.title == "File title" and state.error


def test_a_live_commit_uses_captured_base_and_updates_every_message_cache(source):
    cfg, state = configstate.State.load(str(source))
    b = bot(cfg, state)
    source.write_text('config_format = 1\nguild_id = 9\n[[outputs]]\nchannel = 8\n')
    values = {"system.title": "Live", "order": ["disks", "system"], "timezone": "America/Los_Angeles",
              "render.system": "text", "render.disks": "embed", "green_ok": True}

    async def go():
        async with state.lock:
            state.commit(b, values)
            values["order"].append("tasks")
            assert state.values["order"] == ["disks", "system"]
            assert b.cfg.guild_id == 1 and b.cfg.title == "Live" and b.cfg.services_ignore == ["private service"]
            assert str(b.tz) == "America/Los_Angeles" and b.cfg.green_ok
            for m in [b.boards[0], *b.boards[0].messages]:
                assert m.render["system"] == "text" and m.render["disks"] == "text"
                assert m.sections == ["disks", "system"] and m.image_wanted and m.edit_slot is None
            state.commit(b, {})
            assert not b.cfg.green_ok and b.cfg.title == "File title" and state.revision == 2
    asyncio.run(go())


@pytest.mark.parametrize("stage", ["before", "after", "close"])
def test_save_failure_keeps_effective_settings_and_uncertainty_blocks_until_restart(source, monkeypatch, stage):
    cfg, state = configstate.State.load(str(source))
    b = bot(cfg, state)
    old = copy.deepcopy(b.cfg)
    calls = 0

    def fsync(fd):
        nonlocal calls
        calls += 1
        if calls == (1 if stage == "before" else 2):
            raise OSError("private failure")
        return os.fsync(fd)

    def close(fd):
        os.close(fd)
        raise OSError("private failure")

    overrides = {"close": close} if stage == "close" else {"fsync": fsync}
    monkeypatch.setattr(stateio, "os", SimpleNamespace(**(vars(os) | overrides)))

    async def go():
        async with state.lock:
            with pytest.raises(OSError):
                state.commit(b, {"system.title": "New"})
            assert b.cfg == old and not state.values
            assert state.error == ("" if stage == "before" else configstate.UNCERTAIN)
            if state.error:
                with pytest.raises(ValueError, match="restart"):
                    state.commit(b, {})
    asyncio.run(go())
    assert not list(source.parent.glob(".config-overrides-*"))
    monkeypatch.setattr(stateio, "os", os)
    restarted, _ = configstate.State.load(str(source))
    assert restarted.title == ("File title" if stage == "before" else "New")


def test_commit_and_preview_require_the_shared_lock(source):
    cfg, state = configstate.State.load(str(source))
    for action in (lambda: state.commit(bot(cfg, state), {}), lambda: state.preview(bot(cfg, state), BASE, cfg)):
        with pytest.raises(RuntimeError, match="lock"):
            action()


def test_cancelled_preview_write_finishes_under_the_shared_lock(source, monkeypatch):
    cfg, state = configstate.State.load(str(source))
    b = bot(cfg, state)
    changed = source.read_text().replace("File title", "New file title")
    effective = configstate.candidate(changed, {})
    release = threading.Event()

    async def go():
        started = asyncio.Event()
        loop = asyncio.get_running_loop()

        def writer(path, text):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            source.write_text(text)

        monkeypatch.setattr(previewcfg, "write", writer)

        async def save():
            async with state.lock:
                await state.write_base(b, str(source), changed, effective)

        task = asyncio.create_task(save())
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert state.lock.locked() and not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not state.lock.locked() and b.cfg.title == "New file title"
        assert state.base == source.read_text() and state.revision == 1
    try:
        asyncio.run(go())
    finally:
        release.set()


def test_next_real_collection_uses_live_display_settings(source):
    from shazzzbot.bot import Bot

    cfg, state = configstate.State.load(str(source))
    b = Bot(cfg, state)

    async def go():
        async with state.lock:
            state.commit(b, {"system.title": "Live system", "order": ["tasks", "system"],
                             "tasks.shown": 4, "thresholds.temp": [40, 50]})
        sections = await b.collect()
        assert next(s for s in sections if s.key == "system").title == "Live system"
        keys = [s.key for s in sections]
        assert keys.index("tasks") < keys.index("system")
        assert b.cfg.tasks_shown == 4 and b.cfg.thresholds["temp"] == (40, 50)
    asyncio.run(go())


def test_main_loads_overrides_before_constructing_the_bot(source, monkeypatch):
    from shazzzbot import bot as runtime

    configstate.save(str(source.with_name("config-overrides.json")), {"system.title": "Startup override"})
    monkeypatch.setenv("SHAZZZBOT_CONFIG", str(source))
    seen = []
    monkeypatch.setattr(runtime.Bot, "run", lambda b, token: seen.append(b))
    runtime.main()
    assert len(seen) == 1 and seen[0].cfg.title == "Startup override"
    assert seen[0].settings.base == source.read_text()
    assert seen[0].settings.values == {"system.title": "Startup override"}
