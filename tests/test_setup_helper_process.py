import errno
import hashlib
import io
import json
import os
import signal
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call

import pytest

from shazzzbot.helper import footprint, generations, hooktrust
from tests.test_helper_support import OWNER, archive_bytes, directory_mount_id, hook_bytes, write_generation_identity
from tools import setup_helper as helper
from tools import setup_helper_legacy
from tools.setup_files import write_safe


def bind_config(config, binary, value):
    write_safe(config, json.dumps(value).encode())
    hook = config.parent / "script"
    body = hook_bytes(config.parent, hook, config.read_bytes(), [hashlib.sha256(binary.read_bytes()).hexdigest()])
    write_safe(hook, body)
    write_safe(config.parent / ".identity.json", json.dumps({
        "format": 1, "install_id": "a" * 32, "hook": str(hook),
        "hook_sha256": hashlib.sha256(body).hexdigest(), "active": True,
    }).encode())


@pytest.fixture
def config(tmp_path, monkeypatch):
    mount_root = tmp_path / "mnt"
    pool = mount_root / "cache"
    home = pool / "appdata" / "helper"
    home.mkdir(mode=0o700, parents=True)
    mount = directory_mount_id(pool)
    monkeypatch.setattr(footprint, "MNT", mount_root)
    monkeypatch.setattr(footprint, "mounted_pools", lambda: {"cache": mount})
    monkeypatch.setattr(footprint, "HOOK", home / "script")
    path, binary = home / "config.json", home / "helper.pyz"
    write_safe(binary, archive_bytes())
    bind_config(path, binary, {"format": 1, "socket": str(home / "helper.sock"), "action_timeout": 7200})
    return path, binary, home / "helper.pid"


class Child:
    pid = 12345

    def __init__(self, code=None, timeout=False):
        self.code, self.timeout, self.waits = code, timeout, []

    def poll(self):
        return self.code

    def wait(self, timeout):
        self.waits.append(timeout)
        if self.timeout:
            self.timeout = False
            raise subprocess.TimeoutExpired("helper", timeout)
        return 0


def setup_child(monkeypatch, child, ticks):
    calls, kills = [], []
    def spawn(*args, **kwargs):
        calls.append((args, kwargs))
        return child
    clock = iter(ticks)
    monkeypatch.setattr(helper.subprocess, "Popen", spawn)
    monkeypatch.setattr(helper.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(helper.os, "killpg", lambda *args: kills.append(args))
    return calls, kills


@pytest.mark.parametrize("inherit", [False, True])
def test_start_polls_for_its_own_pid_with_clean_environment_and_closed_fds(config, monkeypatch, inherit):
    cfg, binary, pidfile = config
    lock = hooktrust.update_lock(str(cfg.parent)) if inherit else None
    if inherit:
        monkeypatch.setenv("SHAZZZBOT_HELPER_UPDATE_LOCK_FD", str(lock))
    child = Child()
    calls, kills = setup_child(monkeypatch, child, [0, 0, 0, 0.1] if inherit else [0, 0, 0.1])
    sleeps, checked = [], []
    def ready(seconds):
        sleeps.append(seconds)
        pidfile.write_text(json.dumps({"pid": child.pid, "path": str(binary)}))
        pidfile.chmod(0o600)
    monkeypatch.setattr(helper.time, "sleep", ready)
    def inspect(*args, **kwargs):
        checked.append((args, kwargs))
        return 7230 if kwargs and pidfile.exists() else None
    monkeypatch.setattr(helper, "_process", inspect)
    try:
        helper.start(cfg.parent / "script", cfg, binary)
    finally:
        if lock is not None:
            os.close(lock)
    assert sleeps == [0.1] and checked == [((cfg, binary, "start"), {}),
                                         ((cfg, binary, "helper"), {"expected_pid": child.pid}),
                                         ((cfg, binary, "helper"), {"expected_pid": child.pid})]
    assert kills == [] and child.waits == []
    kwargs = calls[0][1]
    assert kwargs["close_fds"] is True and kwargs["start_new_session"] is True
    extra = {"SHAZZZBOT_HELPER_UPDATE_LOCK_FD": str(lock)} if inherit else {}
    assert kwargs["env"] == {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8",
                              "HOME": "/tmp/shazzzbot-helper", "TMPDIR": "/tmp/shazzzbot-helper",
                              "XDG_CACHE_HOME": "/tmp/shazzzbot-helper/cache",
                              "XDG_CONFIG_HOME": "/tmp/shazzzbot-helper/config",
                              "XDG_DATA_HOME": "/tmp/shazzzbot-helper/data", **extra}
    assert kwargs["pass_fds"] == ((lock,) if inherit else ())
    assert calls[0][0][0] == ["/bin/bash", str(cfg.parent / "script")]


def test_an_invalid_inherited_lock_restores_the_signal_handler_without_spawning(config, monkeypatch):
    cfg, binary, _ = config
    previous = signal.getsignal(signal.SIGTERM)
    monkeypatch.setenv("SHAZZZBOT_HELPER_UPDATE_LOCK_FD", "invalid")
    with pytest.raises(ValueError, match="inherited"):
        helper.start(cfg.parent / "script", cfg, binary)
    assert signal.getsignal(signal.SIGTERM) == previous


@pytest.mark.parametrize("wrong_pair", [False, True])
def test_provisional_start_requires_its_own_ready_pair_under_the_held_lock(config, monkeypatch, wrong_pair):
    cfg, binary, _ = config
    hook = cfg.parent / "script"
    pending, committed = "a" * 64, "b" * 64
    desired = {"id": "c" * 32}
    child = Child()

    def confirm(home, item, pid, start, timeout):
        assert (home, item, pid, start, timeout) == (cfg.parent, desired, child.pid, "123", 30)
        if wrong_pair:
            raise ValueError("wrong generation")

    with pytest.raises(ValueError, match="installer lock"):
        helper.start(hook, cfg, binary, provisional=pending, committed_hook=committed, generation=desired)
    lock = hooktrust.update_lock(str(cfg.parent))
    monkeypatch.setenv("SHAZZZBOT_HELPER_UPDATE_LOCK_FD", str(lock))
    calls, kills = setup_child(monkeypatch, child, [0, 0, 0, 0])
    monkeypatch.setattr(helper, "_process", lambda *_args, **kwargs: 30 if kwargs else None)
    monkeypatch.setattr(helper.files, "process_start", lambda _pid: "123")
    monkeypatch.setattr(helper, "confirm_generation", confirm)
    try:
        if wrong_pair:
            with pytest.raises(ValueError, match="wrong generation"):
                helper.start(hook, cfg, binary, provisional=pending, committed_hook=committed, generation=desired)
            assert kills == [(child.pid, signal.SIGTERM)]
        else:
            assert helper.start(hook, cfg, binary, provisional=pending, committed_hook=committed,
                                generation=desired) == (child.pid, "123")
            assert not kills
        kwargs = calls[0][1]
        assert kwargs["pass_fds"] == (lock,)
        assert kwargs["env"]["SHAZZZBOT_HELPER_PROVISIONAL_SHA256"] == pending
        assert kwargs["env"]["SHAZZZBOT_HELPER_COMMITTED_HOOK_SHA256"] == committed
    finally:
        os.close(lock)


@pytest.mark.parametrize("problem", ["timeout", "exited", "identity", "signal"])
def test_failed_start_cleans_only_its_own_group_after_the_full_drain(config, monkeypatch, problem):
    cfg, binary, pidfile = config
    child = Child(code=1 if problem == "exited" else None, timeout=problem == "timeout")
    ticks = [0, 31] if problem == "timeout" else [0, 0]
    _, kills = setup_child(monkeypatch, child, ticks)
    spawn = helper.subprocess.Popen
    def publish(*args, **kwargs):
        pidfile.write_text(json.dumps({"pid": child.pid + 1, "path": str(binary)}))
        pidfile.chmod(0o600)
        return spawn(*args, **kwargs)
    monkeypatch.setattr(helper.subprocess, "Popen", publish)
    if problem == "signal":
        def interrupt():
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        monkeypatch.setattr(helper.time, "monotonic", interrupt)
    previous = signal.getsignal(signal.SIGTERM)
    with pytest.raises((ValueError, InterruptedError)):
        helper.start(cfg.parent / "script", cfg, binary)
    assert signal.getsignal(signal.SIGTERM) is previous
    if problem == "exited":
        assert kills == []
    else:
        assert kills[0] == (child.pid, signal.SIGTERM) and child.waits[0] == 7230
        if problem == "timeout":
            assert kills[-1] == (child.pid, signal.SIGKILL) and child.waits == [7230, 5]


def test_spawn_failure_restores_the_signal_handler(config, monkeypatch):
    cfg, binary, _ = config
    def failed(*args, **kwargs):
        raise OSError("spawn failed")
    monkeypatch.setattr(helper.subprocess, "Popen", failed)
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(OSError, match="spawn failed"):
        helper.start(cfg, cfg, binary)
    assert signal.getsignal(signal.SIGTERM) is before


def test_invalid_drain_is_rejected_before_spawning(config, monkeypatch):
    cfg, binary, _ = config
    bind_config(cfg, binary, {"format": 1, "action_timeout": 0})
    monkeypatch.setattr(helper.subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn"))
    with pytest.raises(ValueError, match="drain"):
        helper.start(cfg, cfg, binary)


@pytest.mark.parametrize("value", [[], {"format": 1}, {"format": 1, "socket": 2},
                                  {"format": 1, "socket": "relative"}])
def test_bad_helper_socket_identity_is_rejected(config, value):
    cfg, binary, _ = config
    bind_config(cfg, binary, value)
    with pytest.raises(ValueError, match="object with a format" if value == [] else "socket identity"):
        helper.process(cfg, binary, "helper")


@pytest.mark.parametrize("item", [[], {"pid": 1, "action_timeout": 1}, {"pid": 2**80, "action_timeout": 1},
                                   {"pid": 50, "action_timeout": 0}, {"pid": 50, "action_timeout": "300"}])
def test_bad_pid_records_never_signal_any_process(config, monkeypatch, item):
    cfg, binary, pidfile = config
    pidfile.write_text(json.dumps(item))
    pidfile.chmod(0o600)
    monkeypatch.setattr(helper.os, "pidfd_open", lambda *a: pytest.fail("must not open a pid"))
    with pytest.raises((TypeError, ValueError), match="pidfile"):
        helper.process(cfg, binary, "signal")


def test_a_running_helper_without_a_pidfile_is_not_reported_stopped(config, monkeypatch, capsys):
    cfg, binary, _ = config
    real_bytes = Path.read_bytes
    monkeypatch.setattr(Path, "iterdir", lambda path: [Path("/proc/123"), Path("/proc/not-a-pid")])
    monkeypatch.setattr(Path, "read_bytes", lambda path: os.fsencode(binary) + b"\0"
                        if str(path) == "/proc/123/cmdline" else real_bytes(path))
    real_stat = Path.stat
    monkeypatch.setattr(Path, "stat", lambda path, **kwargs: SimpleNamespace(st_uid=0)
                        if str(path) == "/proc/123" else real_stat(path, **kwargs))
    helper.process(cfg, binary, "helper")
    assert capsys.readouterr().out == "1\n"
    with pytest.raises(ValueError, match="without its trusted pidfile"):
        helper.process(cfg, binary, "signal")
    monkeypatch.setattr(helper.subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn"))
    with pytest.raises(ValueError, match="already running without its trusted pidfile"):
        helper.start(cfg.parent / "script", cfg, binary)
    assert capsys.readouterr().out == ""


def test_inspector_and_its_timeout_wrapper_are_not_running_helpers(config, monkeypatch, capsys):
    cfg, binary, _ = config
    monkeypatch.setattr(helper, "os", SimpleNamespace(**(vars(os) | {"getpid": lambda: 111, "getppid": lambda: 222})))
    monkeypatch.setattr(Path, "iterdir", lambda path: [Path("/proc/111"), Path("/proc/222")])
    commands = {"111": [b"python3", b"setup_manage.py", b"signal", os.fsencode(cfg), os.fsencode(binary)],
                "222": [b"/usr/bin/timeout", b"--foreground", b"300", b"python3", b"setup_manage.py",
                        b"signal", os.fsencode(cfg), os.fsencode(binary)]}
    real_bytes, real_stat = Path.read_bytes, Path.stat
    monkeypatch.setattr(Path, "read_bytes", lambda path: b"\0".join(commands[path.parent.name])
                        if path.name == "cmdline" else real_bytes(path))
    monkeypatch.setattr(Path, "stat", lambda path, **kwargs: SimpleNamespace(st_uid=0)
                        if path.parent == Path("/proc") else real_stat(path, **kwargs))
    helper.process(cfg, binary, "signal")
    assert capsys.readouterr().out == ""
    commands["222"] = [b"python3", os.fsencode(binary), b"--config", os.fsencode(cfg)]
    with pytest.raises(ValueError, match="without its trusted pidfile"):
        helper.process(cfg, binary, "signal")


def test_a_missing_process_does_not_signal_a_reused_pid(config, monkeypatch):
    cfg, binary, pidfile = config
    pidfile.write_text(json.dumps({"pid": 123, "action_timeout": 7200}))
    pidfile.chmod(0o600)
    def vanished(pid):
        raise ProcessLookupError
    monkeypatch.setattr(helper.os, "pidfd_open", vanished)
    assert helper.process(cfg, binary, "signal") is None


def test_missing_pidfile_scans_skip_non_processes_gone_and_unrelated_processes(config, monkeypatch):
    cfg, binary, _ = config
    monkeypatch.setattr(Path, "iterdir", lambda path: [Path("/proc/not-a-pid"), Path("/proc/10"), Path("/proc/20")])
    real_bytes, real_stat = Path.read_bytes, Path.stat
    def read(path):
        if str(path) == "/proc/10/cmdline":
            raise ProcessLookupError
        return b"unrelated\0" if str(path) == "/proc/20/cmdline" else real_bytes(path)
    monkeypatch.setattr(Path, "read_bytes", read)
    monkeypatch.setattr(Path, "stat", lambda path, **kwargs: SimpleNamespace(st_uid=10001)
                        if str(path) == "/proc/20" else real_stat(path, **kwargs))
    assert helper.process(cfg, binary, "helper") is None


@pytest.mark.parametrize("prefix,suffix,accepted", [([], [], False), ([b"backup"], [], False),
                                                   ([b"python3"], [], False), ([b"python3", b"-I", b"-B"], [], False),
                                                   ([b"python3"], [b"--check"], False)])
def test_pid_identity_requires_the_helper_as_the_python_program(config, prefix, suffix, accepted):
    cfg, binary, _ = config
    argv = [*prefix, os.fsencode(binary), *suffix] if prefix else []
    assert helper.command_matches(argv, binary, cfg) is accepted
    assert not helper.command_matches([b"python3", b"unrelated.py", os.fsencode(binary)], binary, cfg)


def test_pid_identity_rejects_direct_pool_execution_and_inline_launchers(config):
    cfg, binary, _ = config
    assert not helper.command_matches([b"python3"], binary, cfg)
    assert not helper.command_matches([b"python3", os.fsencode(binary), b"--config", os.fsencode(cfg)], binary, cfg)
    assert not helper.command_matches([b"python3", b"-c", b"source", os.fsencode(binary), os.fsencode(cfg),
                                       b"digest", b"result"], binary, cfg)


@pytest.mark.parametrize("problem", ["none", "mode", "owner", "directory", "oversize", "digest"])
def test_fd_program_identity_uses_a_private_archive_and_flash_pins(config, problem):
    cfg, binary, _ = config
    binary.write_bytes(archive_bytes())
    binary.chmod(0o600)
    (binary.parent / "policy.json").write_text(json.dumps({
        "format": 1, "sha256": hashlib.sha256(b"verified").hexdigest()}))
    (binary.parent / "policy.json").chmod(0o600)
    if problem == "mode":
        binary.chmod(0o644)
    elif problem == "owner":
        os.chown(binary, 1000, -1)
    elif problem == "directory":
        binary.unlink()
        binary.mkdir(mode=0o700)
    elif problem == "oversize":
        binary.write_bytes(b"x" * (1024**2 + 1))
    elif problem == "digest":
        binary.write_bytes(b"different")
    fd = os.open(binary, os.O_RDONLY)
    try:
        argument = os.fsencode(f"/proc/self/fd/{fd}")
        assert helper.loaded_matches(os.getpid(), argument, binary, cfg) is (problem == "none")
        if problem == "none":
            args = [b"python3", b"-I", b"-B", argument, b"--config", os.fsencode(cfg)]
            assert helper.command_matches(args, binary, cfg, os.getpid())
            assert not helper.command_matches(args, binary, cfg)
    finally:
        os.close(fd)
    assert not helper.loaded_matches(os.getpid(), b"/unrelated", binary, cfg)


def test_fd_program_identity_does_not_adopt_a_malformed_flash_descriptor(config):
    cfg, binary, _ = config
    footprint.HOOK.write_text("malformed")
    with pytest.raises(ValueError, match="trust format"):
        helper.loaded_matches(os.getpid(), b"/proc/self/fd/99", binary, cfg)


@pytest.mark.parametrize("pin", ["match", "upper", "wrong", "short", "not-string"])
def test_loaded_update_cannot_use_an_appdata_config_pin_as_code_authority(config, pin):
    cfg, binary, _ = config
    loaded = binary.with_name("loaded.pyz")
    loaded.write_bytes(archive_bytes(version="0.3.0"))
    loaded.chmod(0o700)
    digest = hashlib.sha256(loaded.read_bytes()).hexdigest()
    values = {"match": digest, "upper": digest.upper(), "wrong": "f" * 64, "short": "bad", "not-string": 1}
    cfg.write_text(json.dumps({"format": 1, "update_sha256": values[pin]}))
    policy = binary.parent / "policy.json"
    policy.write_text(json.dumps({"format": 1, "sha256": "a" * 64}))
    policy.chmod(0o600)
    fd = os.open(loaded, os.O_RDONLY)
    try:
        argument = os.fsencode(f"/proc/self/fd/{fd}")
        assert helper.loaded_matches(os.getpid(), argument, binary, cfg) is False
        assert not helper.loaded_matches(os.getpid(), argument, binary, cfg.with_name("other.json"))
        args = [b"python3", b"-I", b"-B", argument, b"--config", os.fsencode(cfg)]
        assert helper.command_matches(args, binary, cfg, os.getpid()) is False
    finally:
        os.close(fd)



def test_flash_commit_authorizes_the_candidate_not_appdata_policy_or_config(config):
    cfg, binary, _ = config
    data = archive_bytes(version="0.3.0")
    loaded = binary.with_name("loaded.pyz")
    loaded.write_bytes(data)
    loaded.chmod(0o700)
    fd = os.open(loaded, os.O_RDONLY)
    try:
        argument = os.fsencode(f"/proc/self/fd/{fd}")
        assert not helper.loaded_matches(os.getpid(), argument, binary, cfg)
        footprint.HOOK.write_bytes(hook_bytes(binary.parent, footprint.HOOK, cfg.read_bytes(),
                                               [hashlib.sha256(data).hexdigest()]))
        assert helper.loaded_matches(os.getpid(), argument, binary, cfg)
    finally:
        os.close(fd)


def pid_record(binary, pid, start="100"):
    return {"pid": pid, "start": start, "path": str(binary), "action_timeout": 7200}


def proc_identity(monkeypatch, starts, *, uid=0, matches=True):
    real_stat, real_text, real_bytes = Path.stat, Path.read_text, Path.read_bytes
    def info(path, **kwargs):
        if path.parent == Path("/proc") and path.name.isdecimal():
            return SimpleNamespace(st_uid=uid)
        return real_stat(path, **kwargs)
    def text(path, **kwargs):
        if path.parent.parent == Path("/proc") and path.name == "stat":
            return "0 (helper) " + " ".join(["0"] * 19 + [starts[int(path.parent.name)]])
        return real_text(path, **kwargs)
    def data(path):
        if path.parent.parent == Path("/proc") and path.name == "cmdline":
            return b"python3\0-I\0-B\0/proc/self/fd/9\0--config\0fixture\0"
        return real_bytes(path)
    monkeypatch.setattr(Path, "stat", info)
    monkeypatch.setattr(Path, "read_text", text)
    monkeypatch.setattr(Path, "read_bytes", data)
    monkeypatch.setattr(helper, "command_matches", lambda *args: matches)
    monkeypatch.setattr(helper, "check_unregistered", lambda *args: None)


@pytest.mark.parametrize("old", ["dead", "reused", "absent"])
def test_start_removes_only_stale_pid_records_and_never_prints_the_drain(config, monkeypatch, capsys, old):
    cfg, binary, pidfile = config
    old_pid, child = 9000, Child()
    if old != "absent":
        pidfile.write_text(json.dumps(pid_record(binary, old_pid)))
        pidfile.chmod(0o600)
    proc_identity(monkeypatch, {old_pid: "200", child.pid: "100"})
    def pidfd(pid):
        if pid == old_pid and old == "dead":
            raise ProcessLookupError
        return os.open("/dev/null", os.O_RDONLY)
    monkeypatch.setattr(helper.os, "pidfd_open", pidfd)
    calls, kills = setup_child(monkeypatch, child, [0, 0])
    spawn = helper.subprocess.Popen
    def publish(*args, **kwargs):
        assert not pidfile.exists()
        pidfile.write_text(json.dumps(pid_record(binary, child.pid)))
        pidfile.chmod(0o600)
        return spawn(*args, **kwargs)
    monkeypatch.setattr(helper.subprocess, "Popen", publish)
    helper.start(cfg.parent / "script", cfg, binary)
    assert len(calls) == 1 and kills == [] and child.waits == []
    assert json.loads(pidfile.read_text())["pid"] == child.pid
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("problem", ["matching", "owner", "command"])
def test_start_refuses_a_live_record_without_removing_it_or_spawning(config, monkeypatch, problem):
    cfg, binary, pidfile = config
    pid = 9000
    pidfile.write_text(json.dumps(pid_record(binary, pid)))
    pidfile.chmod(0o600)
    original = pidfile.read_bytes()
    proc_identity(monkeypatch, {pid: "100"}, uid=10001 if problem == "owner" else 0, matches=problem != "command")
    monkeypatch.setattr(helper.os, "pidfd_open", lambda *_: os.open("/dev/null", os.O_RDONLY))
    monkeypatch.setattr(helper.subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn"))
    with pytest.raises(ValueError, match="already running" if problem == "matching" else "identity mismatch"):
        helper.start(cfg.parent / "script", cfg, binary)
    assert pidfile.read_bytes() == original


@pytest.mark.parametrize("problem", ["symlink", "fifo", "directory", "mode", "owner", "json", "list", "fields",
                                      "identity"])
def test_start_never_removes_an_unsafe_or_unparseable_pidfile(config, monkeypatch, problem):
    cfg, binary, pidfile = config
    if problem == "symlink":
        target = pidfile.with_name("target")
        target.write_text("untouched")
        pidfile.symlink_to(target)
    elif problem == "fifo":
        os.mkfifo(pidfile, 0o600)
    elif problem == "directory":
        pidfile.mkdir(mode=0o700)
    else:
        pidfile.write_text("invalid" if problem == "json" else "[]" if problem == "list" else
                           json.dumps({"pid": 9000} if problem == "fields" else pid_record(binary, 9000)))
        pidfile.chmod(0o644 if problem == "mode" else 0o600)
        if problem == "owner":
            os.chown(pidfile, 10001, -1)
        if problem == "identity":
            value = json.loads(pidfile.read_bytes())
            value["start"] = ""
            pidfile.write_text(json.dumps(value))
    before = pidfile.lstat()
    monkeypatch.setattr(helper.subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn"))
    with pytest.raises((OSError, ValueError, TypeError)):
        helper.start(cfg.parent / "script", cfg, binary)
    after = pidfile.lstat()
    assert (after.st_dev, after.st_ino, after.st_mode, after.st_uid, after.st_size, after.st_mtime_ns) == (
        before.st_dev, before.st_ino, before.st_mode, before.st_uid, before.st_size, before.st_mtime_ns)
    if problem == "symlink":
        assert target.read_text() == "untouched"


def test_process_disappearing_after_pidfd_open_is_not_signalled(config, monkeypatch):
    cfg, binary, pidfile = config
    pidfile.write_text(json.dumps(pid_record(binary, 9000)))
    pidfile.chmod(0o600)
    original = Path.stat

    def vanished(path, **kwargs):
        if path == Path("/proc/9000"):
            raise FileNotFoundError
        return original(path, **kwargs)

    monkeypatch.setattr(Path, "stat", vanished)
    monkeypatch.setattr(helper.os, "pidfd_open", lambda *_: os.open("/dev/null", os.O_RDONLY))
    signals = []
    monkeypatch.setattr(helper.signal, "pidfd_send_signal", lambda *args: signals.append(args))
    assert helper._process(cfg, binary, "signal") is None
    assert not signals and pidfile.exists()


@pytest.mark.parametrize("replacement", ["contents", "inode"])
def test_a_pidfile_replaced_during_inspection_is_never_unlinked(config, monkeypatch, replacement):
    cfg, binary, pidfile = config
    data = json.dumps(pid_record(binary, 9000))
    pidfile.write_text(data)
    pidfile.chmod(0o600)
    def vanished(pid):
        if replacement == "contents":
            pidfile.write_text(json.dumps(pid_record(binary, 9001)))
        else:
            other = pidfile.with_name("replacement")
            other.write_text(data)
            other.chmod(0o600)
            other.replace(pidfile)
        raise ProcessLookupError
    monkeypatch.setattr(helper.os, "pidfd_open", vanished)
    monkeypatch.setattr(helper.subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn"))
    with pytest.raises(ValueError, match="pidfile changed"):
        helper.start(cfg.parent / "script", cfg, binary)
    assert pidfile.exists()


def test_polling_a_dead_child_does_not_adopt_an_unregistered_helper(config, monkeypatch):
    cfg, binary, pidfile = config
    pidfile.write_text(json.dumps(pid_record(binary, 9000)))
    pidfile.chmod(0o600)
    def vanished(pid):
        raise ProcessLookupError
    monkeypatch.setattr(helper.os, "pidfd_open", vanished)
    monkeypatch.setattr(helper, "check_unregistered", lambda *a: pytest.fail("must not adopt another helper"))
    assert helper._process(cfg, binary, "helper", expected_pid=9000) is None
    assert pidfile.exists()


@pytest.fixture
def process_generation(config):
    cfg, _, _ = config
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("TRUST_FORMAT", "2\n")
        archive.writestr("__main__.py", "pass\n")
    data = buffer.getvalue()
    value = {**json.loads(cfg.read_bytes()), "action_timeout": 17}
    with footprint.open_home(cfg.parent) as fd:
        descriptor = generations.stage(fd, data, json.dumps(value).encode(), hashlib.sha256(data).hexdigest(),
                                       archive_format=2)
    archive = cfg.parent / "generations" / descriptor["id"] / "helper.pyz"
    return descriptor, archive, value


@pytest.mark.parametrize("source", ["explicit", "flash"])
def test_generation_process_binding_selects_the_pinned_archive_and_config(config, process_generation, source):
    cfg, binary, _ = config
    descriptor, archive, value = process_generation
    selected = descriptor
    if source == "flash":
        hook = footprint.HOOK
        fields = {"TRUST_FORMAT": 2, "HOME": str(cfg.parent), "HOOK": str(hook), "INSTALL_ID": OWNER,
                  "ENTRY_SHA256": "e" * 64, "ACTIVE": descriptor, "PRIOR": None, "PENDING": False}
        body = "".join(f"{name} = {json.dumps(field)}\n" for name, field in fields.items()).encode()
        write_generation_identity(cfg.parent, hook, body, active=True)
        selected = None
    with archive.open("rb") as loaded, binary.open("rb") as old:
        assert helper.loaded_matches(os.getpid(), f"/proc/self/fd/{loaded.fileno()}".encode(), binary, cfg, selected)
        assert not helper.loaded_matches(os.getpid(), f"/proc/self/fd/{old.fileno()}".encode(), binary, cfg, selected)
    assert helper.launch_config(cfg, selected) == value
    assert json.loads(cfg.read_bytes())["action_timeout"] == 7200


@pytest.mark.parametrize("hook_state", ["missing", "markerless"])
def test_launch_config_reads_private_live_config_without_a_versioned_hook(config, hook_state):
    cfg, _, _ = config
    if hook_state == "missing":
        footprint.HOOK.unlink()
    else:
        write_safe(footprint.HOOK, b"#!/bin/bash\n")
    assert helper.launch_config(cfg) == json.loads(cfg.read_bytes())


@pytest.mark.parametrize(("states", "ticks", "sleeps", "refused"), [
    ([None], [], [], False),
    ([1, 1, None], [0, 0], [call(0.2)], False),
    ([1, 1], [0, 1], [], True),
], ids=["already-stopped", "drained", "deadline"])
def test_drain_waits_only_for_the_signal_budget(config, monkeypatch, states, ticks, sleeps, refused):
    cfg, binary, _ = config
    process = Mock(side_effect=states)
    clock = SimpleNamespace(monotonic=Mock(side_effect=ticks), sleep=Mock())
    monkeypatch.setattr(helper, "_process", process)
    monkeypatch.setattr(helper, "time", clock)
    if refused:
        with pytest.raises(ValueError, match=r"^helper did not drain before cutover$"):
            helper.drain(cfg.parent)
    else:
        helper.drain(cfg.parent)
    assert process.call_args_list == [call(cfg, binary, "signal"), *[call(cfg, binary, "helper")] * (len(states) - 1)]
    assert clock.sleep.call_args_list == sleeps


@pytest.mark.parametrize(("case", "message"), [
    ("owner", "helper trial installation changed"),
    ("socket", "helper trial socket is occupied"),
])
def test_trial_refuses_before_spawning(config, process_generation, monkeypatch, tmp_path, case, message):
    cfg, _, _ = config
    descriptor, archive, _ = process_generation
    monkeypatch.setattr(footprint, "WORK", tmp_path / "work")
    spawn = Mock()
    monkeypatch.setattr(helper.subprocess, "Popen", spawn)
    key = cfg.parent / "api.key"
    write_safe(key, b"a" * 32)
    socket = footprint.WORK / "socket" / helper.generation_ready.TRIAL_SOCKET
    if case == "socket":
        footprint.ensure_socket()
        write_safe(socket, b"occupied")
    saved = {path: path.read_bytes() for path in (archive, cfg, footprint.HOOK, key)}
    with pytest.raises(ValueError, match=f"^{message}$"):
        helper.trial(cfg.parent, descriptor, OWNER if case == "socket" else "b" * 32)
    spawn.assert_not_called()
    assert all(path.read_bytes() == data for path, data in saved.items())
    if case == "socket":
        assert socket.read_bytes() == b"occupied"
    else:
        assert not footprint.WORK.exists()


@pytest.mark.parametrize("outcome", ["ready", "early-exit", "bad-exit", "drained", "terminated", "killed"])
def test_trial_readiness_and_exit_are_bounded(config, process_generation, monkeypatch, tmp_path, outcome):
    cfg, _, _ = config
    descriptor, archive, _ = process_generation
    key = b"a" * 32
    write_safe(cfg.parent / "api.key", key)
    monkeypatch.setattr(footprint, "WORK", tmp_path / "work")
    child = Mock(pid=12345)
    connected = outcome in {"ready", "bad-exit"}
    timed_out = outcome in {"drained", "terminated", "killed"}
    if timed_out:
        child.poll.return_value = None
        expires = subprocess.TimeoutExpired("trial", helper.TRIAL_EXIT_GRACE)
        child.wait.side_effect = [0] if outcome == "drained" else (
            [expires, 0] if outcome == "terminated" else [expires, expires, 0]
        )
    else:
        code = 0 if outcome == "ready" else 7
        child.poll.side_effect = [None if connected else code, code]
        child.wait.return_value = code
    clock = SimpleNamespace(monotonic=Mock(side_effect=[0, 1] if timed_out else [0] * 5), sleep=Mock())
    monkeypatch.setattr(helper, "time", clock)
    channel = MagicMock()
    endpoint = SimpleNamespace(socket=Mock(return_value=channel), AF_UNIX=helper.socket.AF_UNIX,
                               SOCK_STREAM=helper.socket.SOCK_STREAM)
    monkeypatch.setattr(helper, "socket", endpoint)
    probe = Mock()
    monkeypatch.setattr(helper.generation_ready, "probe", probe)
    monkeypatch.setattr(helper.files, "process_start", lambda _: "9")
    descriptors = []

    def spawn(argv, *, pass_fds, env, **kwargs):
        executable, binding = pass_fds
        descriptors.extend(pass_fds)
        assert argv[3:] == [f"/proc/self/fd/{executable}", "--config", str(cfg), "--trial-fd", str(binding)]
        assert env["SHAZZZBOT_HELPER_CONFIG_SHA256"] == descriptor["config_sha256"]
        assert os.pread(executable, 1024**2, 0) == archive.read_bytes()
        record = json.loads(os.pread(binding, 4096, 0))
        assert record["generation"] == descriptor and record["install_id"] == OWNER
        return child

    monkeypatch.setattr(helper.subprocess, "Popen", spawn)
    if timed_out:
        with pytest.raises(TimeoutError, match=r"^helper trial readiness timed out$"):
            helper.trial(cfg.parent, descriptor, OWNER, timeout=1)
        expected = [call.poll(), call.wait(timeout=helper.TRIAL_EXIT_GRACE)]
        if outcome != "drained":
            expected.extend([call.terminate(), call.wait(timeout=helper.TRIAL_EXIT_GRACE)])
        if outcome == "killed":
            expected.extend([call.kill(), call.wait(timeout=helper.KILL_WAIT)])
        assert child.method_calls == expected
    elif outcome == "ready":
        helper.trial(cfg.parent, descriptor, OWNER, timeout=1)
    else:
        message = "helper trial did not exit cleanly" if connected else "helper exited before trial readiness"
        with pytest.raises(ValueError, match=f"^{message}$"):
            helper.trial(cfg.parent, descriptor, OWNER, timeout=1)
    if connected:
        peer = channel.__enter__.return_value
        probe.assert_called_once_with(peer, child.pid, "9", descriptor, key, 1)
        assert Path(peer.connect.call_args.args[0]).name == helper.generation_ready.TRIAL_SOCKET
        child.wait.assert_called_once_with(timeout=1)
    else:
        endpoint.socket.assert_not_called()
        probe.assert_not_called()
    assert child.terminate.call_count == (outcome in {"terminated", "killed"})
    assert child.kill.call_count == (outcome == "killed")
    assert (footprint.WORK / "socket").is_dir()
    assert len(descriptors) == 2
    for fd in descriptors:
        with pytest.raises(OSError) as caught:
            os.fstat(fd)
        assert caught.value.errno == errno.EBADF


def test_start_refuses_when_the_released_hook_changes_under_the_inherited_lock(config, monkeypatch):
    cfg, binary, _ = config
    body = b"#!/bin/bash\n"
    write_safe(footprint.HOOK, body)
    lock = hooktrust.update_lock(str(cfg.parent))
    monkeypatch.setenv("SHAZZZBOT_HELPER_UPDATE_LOCK_FD", str(lock))
    monkeypatch.setattr(setup_helper_legacy, "read_released", lambda *args: body + b"\n")
    process, spawn = Mock(), Mock()
    monkeypatch.setattr(helper, "_process", process)
    monkeypatch.setattr(helper.subprocess, "Popen", spawn)
    try:
        with pytest.raises(ValueError, match=r"^released helper hook changed before startup$"):
            helper.start(footprint.HOOK, cfg, binary)
        assert footprint.HOOK.read_bytes() == body
        process.assert_not_called()
        spawn.assert_not_called()
    finally:
        os.close(lock)
