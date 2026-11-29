import asyncio
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from shazzzbot.helper import config as configuration
from shazzzbot.helper import constants, footprint, formats, hooktrust, installation
from shazzzbot.helper import files as storage
from shazzzbot.helper.platforms import unraid
from tests.test_helper_support import FLASH_CHECK, archive_bytes, verified_generation

__all__ = ["verified_generation"]


def test_generation_policy_uses_the_selected_archive_after_canonical_policy_is_removed(verified_generation):
    cfg, archived = verified_generation
    root = footprint.home(cfg)
    original = root / "policy.json"
    original.unlink()
    assert installation.policy(cfg, root / "helper.pyz") == {
        "format": 1, "artifact": str(root / "helper.pyz"), "config": str(root / "config.json"),
        "sha256": hashlib.sha256(archived.read_bytes()).hexdigest(),
    }
    assert not original.exists()


def test_policy_stays_persistent_while_socket_uses_ram(setup):
    cfg, _, path, config = setup
    assert installation.socket_root(cfg) == footprint.WORK
    assert installation.policy(cfg, path) == json.loads((config.parent / "policy.json").read_text())
    socket, lock = storage.runtime(cfg)
    try:
        assert socket == footprint.WORK / "socket/helper.sock"
        assert socket.parent.stat().st_mode & 0o777 == 0o750
    finally:
        import os
        os.close(lock)
    storage.write_private(socket.parent / "update.json", b"update")
    storage.clear_update(socket.parent, root=installation.socket_root(cfg))
    assert not (socket.parent / "update.json").exists()
    assert socket.parent.exists()


@pytest.mark.parametrize("changes,error", [({"accept_flash_share": 1}, TypeError),
    ({"installation_policy": 1}, TypeError), ({"installation_policy": ""}, ValueError),
    ({"key_file": "/outside/api.key"}, ValueError), ({"log_file": "/outside/helper.log"}, ValueError)])
def test_installation_settings_fail_closed(setup, changes, error):
    config = setup[3]
    storage.write_private(config, json.dumps({"format": 1, **changes}).encode())
    with pytest.raises(error):
        configuration.load_config(config, unraid.Unraid(), checking=True)


def test_explicit_flash_opt_in_remains_a_valid_checked_setting(setup):
    config = setup[3]
    storage.write_private(config, b'{"format":1,"accept_flash_share":true}')
    assert configuration.load_config(config, unraid.Unraid(), checking=True)[0]["accept_flash_share"] is True


@pytest.mark.parametrize("change", ["object", "keys", "value", "hash", "previous-hash", "artifact", "config", "extra"])
def test_invalid_launch_policy_is_refused(setup, change):
    cfg, _, path, config = setup
    pin = config.parent / "policy.json"
    value = json.loads(pin.read_text())
    if change == "object":
        value = []
    elif change == "keys":
        value.pop("artifact")
    elif change == "value":
        value["artifact"] = 1
    elif change == "hash":
        value["sha256"] = "bad"
    elif change == "previous-hash":
        value["previous_sha256"] = "bad"
    elif change == "artifact":
        value["artifact"] = "/outside/helper.pyz"
    elif change == "config":
        value["config"] = "/outside/config.json"
    else:
        value["extra"] = "bad"
    storage.write_private(pin, json.dumps(value).encode())
    with pytest.raises(ValueError):
        installation.policy(cfg, path)


def test_policy_rejects_an_execution_path_outside_the_home(setup):
    cfg, _, _, _ = setup
    with pytest.raises(ValueError, match="H/helper.pyz"):
        installation.policy(cfg, Path("/outside/helper.pyz"))


@pytest.mark.parametrize("name", ["config.json", "policy.json", ".identity.json"])
def test_newer_helper_metadata_is_refused_without_rewriting(setup, name):
    cfg, _, program, config = setup
    path = config.parent / name
    value = json.loads(path.read_bytes())
    value["format"] = 2
    source = json.dumps(value).encode()
    storage.write_private(path, source)
    with pytest.raises(formats.FormatError, match="written by a newer Shazzzbot"):
        if name == "config.json":
            configuration.load_config(path, unraid.Unraid(), checking=True)
        elif name == "policy.json":
            installation.policy(cfg, program)
        else:
            with footprint.open_home(config.parent) as fd:
                footprint.identity(fd)
    assert path.read_bytes() == source


def generation(setup):
    from tests.test_helper_support import repin_config

    cfg, _, path, _ = setup
    (footprint.HOOK.parent.parent.parent / "schedule.json").chmod(0o600)
    data = archive_bytes()
    repin_config(cfg, update_sha256=hashlib.sha256(data).hexdigest(), update_version="0.2.0",
                 update_url="https://example.invalid/helper")
    snapshot = installation.capture(cfg, path)
    snapshot["archive"] = path.read_bytes()
    return cfg, path, data, snapshot


def test_commit_publishes_the_verified_flash_body_last_and_checks_all_mirrors(setup, monkeypatch):
    cfg, path, data, snapshot = generation(setup)
    writes = []
    original = storage.write_private

    def write(target, raw, mode=0o600):
        writes.append(target.name)
        if target.name != footprint.HOOK.name:
            assert footprint.HOOK.read_bytes() == snapshot["hook"]
        original(target, raw, mode)
    monkeypatch.setattr(storage, "write_private", write)
    installation.commit(cfg, path, data, snapshot)
    installation.verify_commit(cfg, snapshot, data)
    assert writes == ["helper.pyz.prev", "helper.pyz", "policy.json", ".identity.json", "script"]
    assert path.read_bytes() == data and path.with_name("helper.pyz.prev").read_bytes() == snapshot["archive"]
    body = footprint.HOOK.read_bytes()
    ignored = (b"PINS = ", b"CONFIG_SHA256 = ")
    assert [row for row in body.splitlines() if not row.startswith(ignored)] == [
        row for row in snapshot["hook"].splitlines() if not row.startswith(ignored)]
    with pytest.raises(ValueError, match="hook changed"):
        installation.guard(cfg)


@pytest.mark.parametrize("change", ["hook", "config", "identity", "primary", "hash", "marker"])
def test_commit_refuses_any_changed_binding_before_publication(setup, change):
    cfg, path, data, snapshot = generation(setup)
    if change == "hook":
        storage.write_private(footprint.HOOK, b"owner changed the hook")
    elif change == "config":
        storage.write_private(Path(cfg["_config"]), b'{"format":1}')
    elif change == "identity":
        record = json.loads((path.parent / ".identity.json").read_bytes())
        record["install_id"] = "c" * 32
        storage.write_private(path.parent / ".identity.json", json.dumps(record).encode())
    elif change == "primary":
        storage.write_private(path, b"changed")
    elif change == "hash":
        data = archive_bytes(version="0.3.0")
    else:
        data = b"not an eligible zip"
        cfg["update_sha256"] = hashlib.sha256(data).hexdigest()
    before = {name: (path.parent / name).read_bytes() for name in ("helper.pyz", "policy.json", ".identity.json")}
    with pytest.raises(ValueError):
        installation.commit(cfg, path, data, snapshot)
    assert before == {name: (path.parent / name).read_bytes() for name in before}


@pytest.mark.parametrize("point", range(1, 11))
def test_every_commit_fsync_crash_boots_only_the_flash_authorized_generation(setup, monkeypatch, point):
    from tests.test_setup_launcher import launcher

    cfg, path, data, snapshot = generation(setup)
    count = 0
    real = storage.os.fsync

    class PowerLoss(BaseException):
        pass

    def fsync(fd):
        nonlocal count
        real(fd)
        count += 1
        if count == point:
            raise PowerLoss
    with monkeypatch.context() as patch:
        patch.setattr(storage.os, "fsync", fsync)
        with pytest.raises(PowerLoss):
            installation.commit(cfg, path, data, snapshot)
    monkeypatch.setattr(launcher, "WORK", footprint.WORK)
    monkeypatch.setattr(launcher, "mounted", lambda _: True)
    monkeypatch.setattr(launcher.os, "chdir", lambda _: None)
    loaded = []
    monkeypatch.setattr(launcher.os, "execve", lambda _binary, _args, env:
                        loaded.append(os.pread(int(env["SHAZZZBOT_HELPER_ARCHIVE_FD"]), constants.MAX_UPDATE, 0)))
    assert launcher.launch(path.parent, footprint.HOOK)
    expected = data if footprint.HOOK.read_bytes() == installation.planned(cfg, snapshot, data) else snapshot["archive"]
    assert loaded == [expected]
    trust = hooktrust.parse_hook(footprint.HOOK.read_bytes(), str(path.parent), str(footprint.HOOK))
    mirror = json.loads((path.parent / "policy.json").read_bytes())
    assert mirror["sha256"] == hashlib.sha256(expected).hexdigest() and mirror["sha256"] in trust["PINS"]
    assert json.loads((path.parent / ".identity.json").read_bytes())["hook_sha256"] == hashlib.sha256(
        footprint.HOOK.read_bytes()).hexdigest()


@pytest.mark.parametrize("point", range(1, 13))
def test_interrupted_recovery_never_removes_the_flash_authorized_fallback(setup, monkeypatch, point):
    from tests.test_setup_launcher import launcher

    cfg, path, data, snapshot = generation(setup)
    installation.commit(cfg, path, data, snapshot)
    count = 0
    real = storage.os.fsync

    class PowerLoss(BaseException):
        pass

    def fsync(fd):
        nonlocal count
        real(fd)
        count += 1
        if count == point:
            raise PowerLoss
    with monkeypatch.context() as patch:
        patch.setattr(storage.os, "fsync", fsync)
        with pytest.raises(PowerLoss):
            installation.restore(cfg, snapshot, data)
    monkeypatch.setattr(launcher, "WORK", footprint.WORK)
    monkeypatch.setattr(launcher, "mounted", lambda _: True)
    monkeypatch.setattr(launcher.os, "chdir", lambda _: None)
    loaded = []
    monkeypatch.setattr(launcher.os, "execve", lambda _binary, _args, env:
                        loaded.append(os.pread(int(env["SHAZZZBOT_HELPER_ARCHIVE_FD"]), constants.MAX_UPDATE, 0)))
    assert launcher.launch(path.parent, footprint.HOOK)
    assert loaded[0] in (snapshot["archive"], data)
    trust = hooktrust.parse_hook(footprint.HOOK.read_bytes(), str(path.parent), str(footprint.HOOK))
    assert hashlib.sha256(loaded[0]).hexdigest() in trust["PINS"]


def test_recovery_never_overwrites_an_owner_changed_hook_or_disabled_identity(setup):
    cfg, path, data, snapshot = generation(setup)
    installation.commit(cfg, path, data, snapshot)
    committed = footprint.HOOK.read_bytes()
    storage.write_private(footprint.HOOK, b"owner")
    with pytest.raises(ValueError, match="hook changed"):
        installation.restore(cfg, snapshot, data)
    assert path.read_bytes() == data
    storage.write_private(footprint.HOOK, committed)
    record = json.loads((path.parent / ".identity.json").read_bytes())
    record["active"] = False
    storage.write_private(path.parent / ".identity.json", json.dumps(record).encode())
    with pytest.raises(ValueError, match="disabled"):
        installation.restore(cfg, snapshot, data)
    assert path.read_bytes() == data


@pytest.mark.parametrize("accept,rc,truncated,writable,refused", [
    (True, 0, False, True, False), (False, 0, False, True, True),
    (True, 1, False, False, True), (True, 0, True, False, True),
    (True, 0, False, False, False), (False, 0, False, False, False),
])
def test_flash_opt_in_never_bypasses_unreadable_samba(monkeypatch, accept, rc, truncated, writable, refused):
    text = "[global]\n[flash]\nread only = " + ("no" if writable else "yes")
    monkeypatch.setattr(unraid.process, "execute", AsyncMock(return_value=(rc, text.splitlines(), truncated)))
    if refused:
        with pytest.raises(ValueError):
            asyncio.run(FLASH_CHECK(accept))
    else:
        asyncio.run(FLASH_CHECK(accept))


def test_guard_requires_active_hook_for_runtime_but_accepts_prepared_check(setup):
    cfg, _, path, config = setup
    footprint.record_identity(config.parent, cfg["_install_id"], active=False)
    assert installation.policy(cfg, path, active=False)["artifact"] == str(path)
    with pytest.raises(ValueError, match="not active"):
        installation.policy(cfg, path)


def test_capture_keeps_a_verified_previous_archive(setup):
    cfg, path, _data, snapshot = generation(setup)
    storage.write_private(path.with_name("helper.pyz.prev"), snapshot["archive"], 0o700)
    assert installation.capture(cfg, path)["previous"] == snapshot["archive"]


def test_capture_refuses_config_changed_after_its_initial_guard(setup, monkeypatch):
    cfg, path, _data, _snapshot = generation(setup)
    original = installation.hook_bytes

    def changed():
        body = original()
        storage.write_private(Path(cfg["_config"]), b'{"format":1}')
        return body

    monkeypatch.setattr(installation, "hook_bytes", changed)
    with pytest.raises(ValueError, match="generation changed before update"):
        installation.capture(cfg, path)


def test_planning_refuses_an_archive_over_the_size_bound(setup, monkeypatch):
    cfg, _path, data, snapshot = generation(setup)
    monkeypatch.setattr(constants, "MAX_UPDATE", len(data) - 1)
    with pytest.raises(ValueError, match="size limit"):
        installation.planned(cfg, snapshot, data)


def test_hook_publication_rechecks_the_opened_file(setup):
    _cfg, _path, _data, snapshot = generation(setup)
    storage.write_private(footprint.HOOK, b"changed")
    with pytest.raises(ValueError, match="changed before publication"):
        installation._hook_replace(snapshot["hook"], b"replacement")
    assert footprint.HOOK.read_bytes() == b"changed"


@pytest.mark.parametrize("changed", ["hook", "helper.pyz.prev", "config.json", "policy.json"])
def test_commit_verification_rejects_changed_mirrors(setup, changed):
    cfg, path, data, snapshot = generation(setup)
    installation.commit(cfg, path, data, snapshot)
    target = footprint.HOOK if changed == "hook" else path.parent / changed
    raw = target.read_bytes()
    if changed == "policy.json":
        value = json.loads(raw)
        value["sha256"] = "0" * 64
        raw = json.dumps(value).encode()
    else:
        raw += b"\n"
    storage.write_private(target, raw)
    with pytest.raises(ValueError, match="commit|mirrors"):
        installation.verify_commit(cfg, snapshot, data)


def test_recovery_never_overwrites_a_changed_config(setup):
    cfg, path, data, snapshot = generation(setup)
    installation.commit(cfg, path, data, snapshot)
    storage.write_private(Path(cfg["_config"]), b'{"format":1}')
    with pytest.raises(ValueError, match="config changed before recovery"):
        installation.restore(cfg, snapshot, data)
    assert path.read_bytes() == data
