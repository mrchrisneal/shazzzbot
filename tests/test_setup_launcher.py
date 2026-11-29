import errno
import hashlib
import importlib.util
import io
import json
import os
import runpy
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from shazzzbot.helper import generation_handoff, generations
from tests.test_helper_support import OWNER, archive_bytes, hook_bytes, write_generation_identity
from tools import build_helper, setup_schedule

spec = importlib.util.spec_from_file_location("shazzzbot-helper-unraid", Path(__file__).resolve().parents[1]
                                             / "shazzzbot-helper-unraid.py")
launcher = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = launcher
spec.loader.exec_module(launcher)


def private(path, data):
    path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
    path.chmod(0o600)
    return path


def platform_entry(root):
    source = build_helper.entry_source(Path(launcher.__file__))
    private(root / launcher.ENTRY, source)
    private(root / "helper-unraid.json", {"format": 1, "platform": "unraid", "version": "v1.0.0",
        "revision": "a" * 40, "files": {launcher.ENTRY: {"sha256": hashlib.sha256(source).hexdigest(),
                                                        "size": len(source)}}})


def make_home(tmp_path):
    root = tmp_path / "home"
    root.mkdir(mode=0o700)
    hook = tmp_path / "user.scripts/scripts/shazzzbot-helper/script"
    hook.parent.mkdir(parents=True)
    private(hook, b"verified hook")
    private(hook.parent.parent.parent / "schedule.json",
            {"shazzzbot-helper": {"frequency": "boot", "script": str(hook)}})
    private(root / ".identity.json", {"format": 1, "install_id": "a" * 32, "hook": str(hook),
                                      "hook_sha256": hashlib.sha256(hook.read_bytes()).hexdigest(), "active": True})
    private(root / "config.json", {"format": 1, "key_file": str(root / "api.key"),
                                   "socket": str(launcher.WORK / "socket/helper.sock"),
                                   "installation_policy": str(root / "policy.json")})
    private(root / "api.key", b"a" * 32)
    private(root / "helper.pyz", archive_bytes())
    platform_entry(root)
    private(root / "policy.json", {"format": 1, "artifact": str(root / "helper.pyz"),
                                   "config": str(root / "config.json"),
                                   "sha256": hashlib.sha256((root / "helper.pyz").read_bytes()).hexdigest()})
    private(hook, hook_bytes(root, hook, (root / "config.json").read_bytes(),
                             [hashlib.sha256((root / "helper.pyz").read_bytes()).hexdigest()]))
    identity = json.loads((root / ".identity.json").read_bytes())
    identity["hook_sha256"] = hashlib.sha256(hook.read_bytes()).hexdigest()
    private(root / ".identity.json", identity)
    return root, hook


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "WORK", tmp_path / "work")
    return make_home(tmp_path)


def test_active_refuses_a_malformed_hook_digest(home):
    root, hook = home
    identity = json.loads((root / ".identity.json").read_bytes())
    identity["hook_sha256"] = "bad"
    private(root / ".identity.json", identity)
    fd = launcher.directory(root, home=True)
    try:
        with pytest.raises(ValueError, match="invalid helper hook identity"):
            launcher.active(fd, root, hook)
    finally:
        os.close(fd)


@pytest.mark.parametrize("predecessor", ["enabled", "disabled", "missing"])
def test_boot_replay_passes_only_the_sealed_predecessor_to_bash(home, monkeypatch, predecessor):
    root, hook = home
    body = b"printf '%s\\n' \"verified $1\"\n"
    monkeypatch.setattr(launcher, "mounted", lambda _: True)
    monkeypatch.setattr(launcher, "TRUST_FORMAT", 2)
    if predecessor == "disabled":
        private(hook.parent.parent.parent / "schedule.json", {})

    def replay(_, __, target, *, on_predecessor, **kwargs):
        if predecessor != "missing":
            target.write_bytes(body)
            on_predecessor(body)
        else:
            target.unlink()
        return False

    executed = []

    def execute(program, argv, env):
        hook.write_bytes(b"exit 99\n")
        fd = int(argv[1].rsplit("/", 1)[1])
        with pytest.raises(PermissionError):
            os.write(fd, b"replace script")
        lock = launcher.update_lock(str(launcher.WORK / "socket"), timeout=0)
        os.close(lock)
        assert program == "/bin/bash" and env == launcher.ENV
        result = subprocess.run(argv, env=env, pass_fds=(fd,), capture_output=True, check=True, timeout=5)
        executed.append(result.stdout)

    monkeypatch.setattr(launcher, "replay_generation", replay)
    monkeypatch.setattr(launcher.os, "execve", execute)
    assert launcher.launch(root, hook, options=["--check"]) == (predecessor == "enabled")
    assert executed == ([b"verified --check\n"] if predecessor == "enabled" else [])


@pytest.mark.parametrize("key", ["key_file", "socket", "installation_policy"])
def test_active_refuses_pinned_config_that_leaves_the_private_home(home, key):
    root, hook = home
    cfg = json.loads((root / "config.json").read_bytes())
    cfg[key] = "/outside/value"
    raw = json.dumps(cfg).encode()
    private(root / "config.pinned.json", raw)
    body = hook_bytes(root, hook, raw, [hashlib.sha256((root / "helper.pyz").read_bytes()).hexdigest()])
    private(hook, body)
    identity = json.loads((root / ".identity.json").read_bytes())
    identity["hook_sha256"] = hashlib.sha256(body).hexdigest()
    private(root / ".identity.json", identity)
    fd = launcher.directory(root, home=True)
    try:
        with pytest.raises(ValueError, match="leaves its private home"):
            launcher.active(fd, root, hook)
    finally:
        os.close(fd)


@pytest.mark.parametrize("changed", ["hook", "config"])
def test_reconciliation_never_overwrites_a_generation_changed_after_validation(home, changed):
    root, hook = home
    if changed == "config":
        private(root / "config.pinned.json", (root / "config.json").read_bytes())
        with (root / "config.json").open("ab") as stream:
            stream.write(b"\n")
    fd = launcher.directory(root, home=True)
    try:
        cfg = launcher.active(fd, root, hook)
        target = hook if changed == "hook" else root / "config.json"
        with target.open("ab") as stream:
            stream.write(b"\n")
        expected = target.read_bytes()
        with pytest.raises(ValueError, match="changed during startup"):
            launcher.reconcile(fd, root, hook, cfg, "a" * 64)
        assert target.read_bytes() == expected
    finally:
        os.close(fd)


@pytest.mark.parametrize("changed", ["home", "identity"])
def test_launch_rechecks_home_inode_and_install_identity_after_waiting_for_the_lock(home, monkeypatch, changed):
    root, hook = home
    original = launcher.workdir

    def swapped(gid):
        original(gid)
        if changed == "home":
            root.rename(root.with_name("old"))
            root.mkdir(mode=0o700)
        else:
            identity = json.loads((root / ".identity.json").read_bytes())
            identity["install_id"] = "b" * 32
            private(root / ".identity.json", identity)

    monkeypatch.setattr(launcher, "mounted", lambda _: True)
    monkeypatch.setattr(launcher, "workdir", swapped)
    monkeypatch.setattr(launcher.os, "execve", lambda *args: pytest.fail("changed startup must not execute"))
    with pytest.raises(ValueError, match="changed during startup"):
        launcher.launch(root, hook)


def test_mount_check_only_accepts_a_mounted_writable_real_pool(tmp_path, monkeypatch):
    path = tmp_path / "mountinfo"
    monkeypatch.setattr(launcher, "MOUNTINFO", path)
    path.write_text("bad\n1 0 0:1 / /mnt/cache rw - tmpfs source rw\n"
                    "2 0 0:2 / /mnt/cache ro - xfs source rw\n"
                    "3 0 0:3 / /mnt/cache rw - xfs source ro\n")
    assert not launcher.mounted(Path("/mnt/cache/appdata/helper"))
    path.write_text("1 0 0:1 / /mnt/cache rw - xfs /dev/disk rw\n")
    assert launcher.mounted(Path("/mnt/cache/appdata/helper"))
    path.write_text("x" * (launcher.MAX_BYTES + 1))
    with pytest.raises(ValueError, match="size limit"):
        launcher.mounted(Path("/mnt/cache/appdata/helper"))


@pytest.mark.parametrize("path", ["relative", "/mnt/user/appdata/helper", "/mnt/user0/appdata/helper",
                                      "/mnt/disk1/appdata/helper", "/mnt/cache/other/helper",
                                      "/mnt/cache/appdata/helper/extra", "/mnt/cache/appdata/../helper"])
def test_mount_check_refuses_uncertain_locations(path):
    with pytest.raises(ValueError, match="real pool"):
        launcher.mounted(Path(path))


def test_directory_walk_rejects_symlinks_wrong_owner_and_permissions(home, tmp_path):
    root, _ = home
    with pytest.raises(ValueError, match="invalid helper path"):
        launcher.directory(Path("relative"))
    with pytest.raises(ValueError, match="invalid helper path"):
        launcher.directory(Path("/a/../b"))
    alias = tmp_path / "link"
    alias.symlink_to(root, target_is_directory=True)
    with pytest.raises(OSError):
        launcher.directory(alias, home=True)
    root.chmod(0o750)
    with pytest.raises(ValueError, match="permissions"):
        launcher.directory(root, home=True)
    root.chmod(0o700)
    os.chown(root, 1000, -1)
    with pytest.raises(ValueError, match="ownership"):
        launcher.directory(root, home=True)


def test_directory_ignores_only_pool_and_appdata_ancestor_permissions(monkeypatch, tmp_path):
    root = tmp_path / "a/b/c"
    root.mkdir(parents=True, mode=0o700)
    fd = launcher.directory(root, home=True)
    assert stat.S_IMODE(os.fstat(fd).st_mode) == 0o700
    os.close(fd)
    first = tmp_path / "unsafe"
    first.mkdir(mode=0o777)
    first.chmod(0o777)
    with pytest.raises(ValueError):
        launcher.directory(first)


@pytest.mark.parametrize("problem", ["mode", "owner", "directory", "oversize"])
def test_private_reads_are_bounded_and_fail_closed(home, monkeypatch, problem):
    root, _ = home
    path = root / "sample"
    private(path, b"secret")
    if problem == "mode":
        path.chmod(0o644)
    elif problem == "owner":
        os.chown(path, 1000, -1)
    elif problem == "directory":
        path.unlink()
        path.mkdir()
    else:
        monkeypatch.setattr(launcher, "MAX_BYTES", 1)
    fd = launcher.directory(root, home=True)
    try:
        with pytest.raises(ValueError):
            launcher.read(fd, path.name)
    finally:
        os.close(fd)


def test_document_requires_an_object(home):
    root, _ = home
    private(root / "document.json", [])
    fd = launcher.directory(root, home=True)
    try:
        with pytest.raises(TypeError, match="object"):
            launcher.document(fd, "document.json")
    finally:
        os.close(fd)


@pytest.mark.parametrize("problem", ["identity", "hash", "schedule", "config"])
def test_active_hook_requires_matching_identity_schedule_and_config(home, problem):
    root, hook = home
    if problem == "identity":
        value = json.loads((root / ".identity.json").read_bytes())
        value["active"] = False
        private(root / ".identity.json", value)
    elif problem == "hash":
        private(hook, b"changed hook")
    elif problem == "schedule":
        private(hook.parent.parent.parent / "schedule.json", {})
    else:
        private(root / "config.json", {"format": 1})
    fd = launcher.directory(root, home=True)
    try:
        with pytest.raises(ValueError):
            launcher.active(fd, root, hook)
    finally:
        os.close(fd)


@pytest.mark.parametrize("problem", ["schema", "bad-pin", "mismatch", "missing", "unsafe"])
def test_archive_requires_a_current_or_previous_pin(home, problem):
    root, hook = home
    policy = json.loads((root / "policy.json").read_bytes())
    if problem == "schema":
        policy["unexpected"] = "value"
    elif problem == "bad-pin":
        policy["sha256"] = "bad"
    elif problem == "mismatch":
        private(root / "helper.pyz", b"changed")
    elif problem == "missing":
        (root / "helper.pyz").unlink()
    else:
        (root / "helper.pyz").chmod(0o644)
    private(root / "policy.json", policy)
    fd = launcher.directory(root, home=True)
    try:
        with pytest.raises(ValueError):
            launcher.archive(fd, root, json.loads(hook.read_text().split("PINS = ")[1].splitlines()[0]))
    finally:
        os.close(fd)


def test_verified_previous_archive_is_pinned_not_copied(home):
    root, hook = home
    private(root / "helper.pyz.prev", archive_bytes(version="0.0.9"))
    policy = json.loads((root / "policy.json").read_bytes())
    policy["previous_sha256"] = hashlib.sha256((root / "helper.pyz.prev").read_bytes()).hexdigest()
    private(root / "policy.json", policy)
    private(root / "helper.pyz", b"damaged")
    private(hook, hook_bytes(root, hook, (root / "config.json").read_bytes(), [policy["previous_sha256"]]))
    fd = launcher.directory(root, home=True)
    try:
        code = launcher.archive(fd, root, json.loads(hook.read_text().split("PINS = ")[1].splitlines()[0]))
        try:
            assert os.read(code, launcher.MAX_BYTES) == (root / "helper.pyz.prev").read_bytes()
        finally:
            os.close(code)
    finally:
        os.close(fd)
    assert (root / "helper.pyz").read_bytes() == b"damaged"


@pytest.mark.parametrize("options", [[], ["--check"], ["--update", "b" * 64]])
def test_launch_executes_only_the_verified_descriptor_with_clean_environment(home, monkeypatch, options):
    root, hook = home
    monkeypatch.setattr(launcher, "mounted", lambda _: True)
    calls = []

    def execute(binary, args, env):
        archive = int(env["SHAZZZBOT_HELPER_ARCHIVE_FD"])
        assert os.get_inheritable(archive)
        assert os.read(archive, launcher.MAX_BYTES) == (root / "helper.pyz").read_bytes()
        assert os.fstat(archive).st_ino == (launcher.WORK / "runtime/helper.pyz").stat().st_ino
        for item in Path("/proc/self/fd").iterdir():
            try:
                target = item.readlink()
            except FileNotFoundError:
                continue
            assert target != root and root not in target.parents
        calls.append((binary, args, env))

    monkeypatch.setattr(launcher.os, "execve", execute)
    directories = []
    monkeypatch.setattr(launcher.os, "chdir", directories.append)
    assert launcher.launch(root, hook, options=options)
    binary, args, env = calls[0]
    assert binary == "/usr/bin/python3" and args[:3] == [binary, "-I", "-B"]
    assert args[3].startswith("/proc/self/fd/")
    assert args[4:] == ["--config", str(root / "config.json"), *options]
    assert set(env) == {"PATH", "LANG", "HOME", "TMPDIR", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                        "SHAZZZBOT_HELPER_ARCHIVE_FD", "SHAZZZBOT_HELPER_CONFIG_SHA256"}
    assert env["HOME"] == env["TMPDIR"] == str(launcher.WORK)
    assert directories == [launcher.WORK]
    assert sorted(path.name for path in root.iterdir()) == [".identity.json", "api.key", "config.json",
        "helper-unraid.json", "helper.pyz", "policy.json", "shazzzbot-helper-unraid.py"]


def test_missing_pool_waits_briefly_then_creates_nothing(home, monkeypatch):
    root, hook = home
    times = iter([0, 0, 31])
    sleeps = []
    monkeypatch.setattr(launcher.time, "monotonic", lambda: next(times))
    monkeypatch.setattr(launcher.time, "sleep", sleeps.append)
    monkeypatch.setattr(launcher, "mounted", lambda _: False)
    before = list(root.iterdir())
    assert not launcher.launch(root, hook)
    assert sleeps == [1] and list(root.iterdir()) == before
    assert not launcher.WORK.exists()


@pytest.mark.parametrize("kind", ["new", "permissions", "owner", "symlink"])
def test_workdir_is_the_only_root_private_temporary_directory(home, kind):
    root, _ = home
    work = launcher.WORK
    if kind != "new":
        if kind == "symlink":
            work.symlink_to(root, target_is_directory=True)
        else:
            work.mkdir(mode=0o700)
            if kind == "permissions":
                work.chmod(0o777)
            else:
                os.chown(work, 1000, -1)
        with pytest.raises((OSError, ValueError)):
            launcher.workdir()
    else:
        launcher.workdir()
        launcher.workdir()
        assert stat.S_IMODE(work.stat().st_mode) == 0o700 and work.stat().st_uid == 0


def test_docker_precreated_work_and_socket_are_normalized_without_replacing_inodes(home):
    launcher.WORK.mkdir(mode=0o755)
    socket = launcher.WORK / "socket"
    socket.mkdir(mode=0o755)
    original = launcher.WORK.stat().st_ino, socket.stat().st_ino
    launcher.workdir(1234)
    assert (launcher.WORK.stat().st_ino, socket.stat().st_ino) == original
    assert stat.S_IMODE(launcher.WORK.stat().st_mode) == 0o700
    assert stat.S_IMODE(socket.stat().st_mode) == 0o750 and socket.stat().st_gid == 1234


@pytest.mark.parametrize("kind", ["runtime-mode", "socket-owner", "runtime-link", "group"])
def test_work_subdirectories_and_group_fail_closed(home, kind):
    root, _ = home
    if kind == "group":
        with pytest.raises(ValueError, match="group"):
            launcher.workdir(True)
        return
    launcher.WORK.mkdir(mode=0o700)
    if kind == "runtime-link":
        (launcher.WORK / "runtime").symlink_to(root, target_is_directory=True)
    elif kind == "runtime-mode":
        (launcher.WORK / "runtime").mkdir(mode=0o777)
        (launcher.WORK / "runtime").chmod(0o777)
    else:
        (launcher.WORK / "socket").mkdir(mode=0o750)
        os.chown(launcher.WORK / "socket", 1000, -1)
    with pytest.raises((OSError, ValueError)):
        launcher.workdir()


def test_failed_runtime_publication_keeps_the_previous_bytes_and_removes_only_its_temp(home, monkeypatch):
    launcher.workdir()
    target = launcher.WORK / "runtime/helper.pyz"
    target.write_bytes(b"previous")
    monkeypatch.setattr(launcher.os, "replace", lambda *_args, **_kwargs:
                        (_ for _ in ()).throw(OSError("replace failed")))
    with pytest.raises(OSError, match="replace failed"):
        launcher.publish(b"new")
    assert target.read_bytes() == b"previous"
    assert list(target.parent.iterdir()) == [target]


def test_launch_requires_root_and_fixed_options(home, monkeypatch):
    root, hook = home
    monkeypatch.setattr(launcher.os, "geteuid", lambda: 1)
    with pytest.raises(ValueError, match="requires root"):
        launcher.launch(root, hook)
    monkeypatch.setattr(launcher.os, "geteuid", lambda: 0)
    with pytest.raises(ValueError, match="option"):
        launcher.launch(root, hook, options=["--config", "/untrusted"])


def test_main_handles_missing_home_and_missing_mount_without_actions(home, monkeypatch, capsys):
    with pytest.raises(SystemExit, match="hook refused"):
        launcher.main()
    with pytest.raises(SystemExit, match="hook refused"):
        runpy.run_path(launcher.__file__, run_name="__main__")
    root, hook = home
    monkeypatch.setattr(launcher, "HOME", root)
    monkeypatch.setattr(launcher, "HOOK", hook)
    monkeypatch.setattr(launcher, "launch", lambda *_args, **_kwargs: False)
    assert launcher.main() is None
    assert "not mounted" in capsys.readouterr().err
    monkeypatch.setattr(launcher, "launch", lambda *_args, **_kwargs: True)
    assert launcher.main() is None
    assert capsys.readouterr().err == ""


def test_direct_entry_uses_its_own_absolute_parent_and_the_unraid_hook(monkeypatch):
    calls = []
    monkeypatch.setattr(launcher, "launch", lambda home, hook, **kwargs: calls.append((home, hook, kwargs)) or True)
    monkeypatch.setattr(launcher.sys, "argv", [launcher.__file__, "--check"])
    launcher.main()
    assert calls == [(Path(launcher.__file__).absolute().parent,
                      Path("/boot/config/plugins/user.scripts/scripts/shazzzbot-helper/script"),
                      {"options": ["--check"]})]
    monkeypatch.setattr(launcher, "HOME", "invalid")
    with pytest.raises(SystemExit, match="hook refused"):
        launcher.main()


def test_hook_is_one_bash_entry_with_a_fixed_stdlib_loader(home):
    root, hook = home
    source = build_helper.entry_source(Path(launcher.__file__))
    body = setup_schedule.hook_text(root, hook, source, ["a" * 64], "b" * 64)
    assert body.startswith(b"#!/bin/bash\nHOME=")
    assert body.splitlines()[1] == (
        b"HOME=/tmp/shazzzbot-helper TMPDIR=/tmp/shazzzbot-helper "
        b"XDG_CACHE_HOME=/tmp/shazzzbot-helper/cache XDG_CONFIG_HOME=/tmp/shazzzbot-helper/config "
        b'XDG_DATA_HOME=/tmp/shazzzbot-helper/data exec /usr/bin/python3 -I -B - "$@" <<\'SHAZZZBOT_HELPER_PY\'')
    assert str(root).encode() in body and str(hook).encode() in body
    assert b"sys.path" not in body and b"from setup_files" not in body
    compile(body.decode().split("\n", 2)[2].rsplit("SHAZZZBOT_HELPER_PY\n", 1)[0], "hook", "exec")
    with pytest.raises(ValueError, match="absolute"):
        setup_schedule.hook_text(Path("relative"), hook, source, ["a" * 64], "b" * 64)


def test_hook_generator_never_reopens_the_helper_home(home, monkeypatch):
    root, hook = home
    source = build_helper.entry_source(Path(launcher.__file__))
    expected = setup_schedule.hook_text(root, hook, source, ["a" * 64], "b" * 64)
    (root / launcher.ENTRY).unlink()
    root.rename(root.with_name("renamed"))
    monkeypatch.setattr(setup_schedule, "read_safe", lambda *_args, **_kwargs:
                        (_ for _ in ()).throw(AssertionError("helper home must not be reopened")))
    assert setup_schedule.hook_text(root, hook, source, ["a" * 64], "b" * 64) == expected


def test_launch_still_requires_the_installed_platform_entry(home):
    root, hook = home
    (root / launcher.ENTRY).unlink()
    fd = launcher.directory(root, home=True)
    try:
        with pytest.raises(FileNotFoundError):
            launcher.active(fd, root, hook)
    finally:
        os.close(fd)


@pytest.mark.parametrize("problem", ["format", "format-version", "platform", "files", "record", "keys", "hash-type",
                                     "hash", "size-type", "size-zero", "size-cap", "entry-size", "entry-hash"])
def test_platform_manifest_rejects_invalid_metadata_or_changed_entry(home, problem):
    root, hook = home
    manifest = json.loads((root / "helper-unraid.json").read_bytes())
    record = manifest["files"][launcher.ENTRY]
    if problem == "format":
        manifest["format"] = True
    elif problem == "format-version":
        manifest["format"] = 2
    elif problem == "platform":
        manifest["platform"] = "unsupported"
    elif problem == "files":
        manifest["files"] = []
    elif problem == "record":
        manifest["files"][launcher.ENTRY] = []
    elif problem == "keys":
        record["unexpected"] = 1
    elif problem == "hash-type":
        record["sha256"] = 1
    elif problem == "hash":
        record["sha256"] = "invalid"
    elif problem == "size-type":
        record["size"] = True
    elif problem == "size-zero":
        record["size"] = 0
    elif problem == "size-cap":
        record["size"] = launcher.MAX_BYTES + 1
    elif problem == "entry-size":
        record["size"] += 1
    else:
        record["sha256"] = "0" * 64
    private(root / "helper-unraid.json", manifest)
    fd = launcher.directory(root, home=True)
    try:
        with pytest.raises(ValueError, match="manifest"):
            launcher.active(fd, root, hook)
    finally:
        os.close(fd)


def test_schedule_state_is_explicit_and_malformed_data_fails_closed(home):
    _, hook = home
    path = hook.parent.parent.parent / "schedule.json"
    assert setup_schedule.active(hook.parent)
    path.unlink()
    assert not setup_schedule.active(hook.parent)
    private(path, [])
    with pytest.raises(TypeError, match="schedule"):
        setup_schedule.active(hook.parent)


def test_builder_entry_point_can_show_help_without_writing_an_artifact(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["build_helper.py", "--help"])
    with pytest.raises(SystemExit) as caught:
        runpy.run_path(build_helper.__file__, run_name="__main__")
    assert caught.value.code == 0 and "--source" in capsys.readouterr().out


def test_policy_and_archive_substitution_cannot_replace_flash_trust(home):
    root, hook = home
    attacker = archive_bytes(version="999.0.0")
    private(root / "helper.pyz", attacker)
    policy = json.loads((root / "policy.json").read_bytes())
    policy["sha256"] = hashlib.sha256(attacker).hexdigest()
    policy["previous_sha256"] = policy["sha256"]
    private(root / "policy.json", policy)
    fd = launcher.directory(root, home=True)
    try:
        cfg = launcher.active(fd, root, hook)
        with pytest.raises(ValueError, match="no verified helper archive"):
            launcher.archive(fd, root, cfg["_trust"]["PINS"])
    finally:
        os.close(fd)


def test_valid_but_replaced_config_cannot_be_authorized_by_appdata(home):
    root, hook = home
    raw = json.loads((root / "config.json").read_bytes())
    raw["enabled"] = ["vm"]
    private(root / "config.json", raw)
    fd = launcher.directory(root, home=True)
    try:
        with pytest.raises(ValueError, match="flash pin"):
            launcher.active(fd, root, hook)
    finally:
        os.close(fd)


def test_hook_generation_requires_the_complete_trust_template(home):
    root, hook = home
    source = build_helper.entry_source(Path(launcher.__file__))
    for raw in [source.replace(b"PINS = None\n", b""), source.replace(b"HOME = None\n", b"HOME = None\n" * 2),
                source.replace(b"def parse_hook(", b"def removed_parse_hook(")]:
        with pytest.raises(ValueError, match="trust"):
            setup_schedule.hook_text(root, hook, raw, ["a" * 64], "b" * 64)


def test_bootstrap_restores_only_a_flash_authenticated_config_baseline(home, monkeypatch):
    root, hook = home
    original_hook = hook.read_bytes()
    original = (root / "config.json").read_bytes()
    private(root / "config.pinned.json", original)
    changed = json.loads(original)
    changed["enabled"] = ["vm"]
    private(root / "config.json", changed)
    mirror = json.loads((root / "policy.json").read_bytes())
    mirror["sha256"] = "b" * 64
    private(root / "policy.json", mirror)
    identity = json.loads((root / ".identity.json").read_bytes())
    identity["hook_sha256"] = "c" * 64
    private(root / ".identity.json", identity)
    monkeypatch.setattr(launcher, "mounted", lambda _: True)
    monkeypatch.setattr(launcher.os, "chdir", lambda _: None)
    execute = []
    monkeypatch.setattr(launcher.os, "execve", lambda *args: execute.append(args))
    assert launcher.launch(root, hook)
    assert len(execute) == 1
    assert (root / "config.json").read_bytes() == original
    assert json.loads((root / "policy.json").read_bytes())["sha256"] == hashlib.sha256(
        (root / "helper.pyz").read_bytes()).hexdigest()
    assert json.loads((root / ".identity.json").read_bytes())["hook_sha256"] == hashlib.sha256(
        hook.read_bytes()).hexdigest()
    assert hook.read_bytes() == original_hook


def test_bootstrap_does_not_repair_a_bad_baseline_or_enable_a_disabled_identity(home, monkeypatch):
    root, hook = home
    original = (root / "config.json").read_bytes()
    changed = json.loads(original)
    changed["enabled"] = ["vm"]
    private(root / "config.json", changed)
    private(root / "config.pinned.json", changed)
    monkeypatch.setattr(launcher, "mounted", lambda _: True)
    with pytest.raises(ValueError, match="flash pin"):
        launcher.launch(root, hook)
    assert (root / "config.json").read_bytes() != original
    private(root / "config.pinned.json", original)
    identity = json.loads((root / ".identity.json").read_bytes())
    identity["active"] = False
    private(root / ".identity.json", identity)
    with pytest.raises(ValueError, match="not active"):
        launcher.launch(root, hook)
    assert (root / "config.json").read_bytes() != original


@pytest.mark.parametrize("value", [[], None, "config", 42])
def test_bootstrap_refuses_unpinned_non_object_config_at_the_pin_check(home, monkeypatch, value):
    root, hook = home
    private(root / "config.json", value)
    monkeypatch.setattr(launcher, "mounted", lambda _: True)
    before = (root / "policy.json").read_bytes()
    with pytest.raises(ValueError, match="no verified helper config baseline matching the flash pin"):
        launcher.launch(root, hook)
    assert (root / "policy.json").read_bytes() == before


@pytest.mark.parametrize("value", [[], None, "config", 42])
def test_bootstrap_refuses_pinned_non_object_config_before_reconciliation(home, monkeypatch, value):
    root, hook = home
    config = private(root / "config.json", value).read_bytes()
    archive_pin = hashlib.sha256((root / "helper.pyz").read_bytes()).hexdigest()
    body = hook_bytes(root, hook, config, [archive_pin])
    private(hook, body)
    identity = json.loads((root / ".identity.json").read_bytes())
    identity["hook_sha256"] = hashlib.sha256(body).hexdigest()
    private(root / ".identity.json", identity)
    monkeypatch.setattr(launcher, "mounted", lambda _: True)
    before = (root / "policy.json").read_bytes()
    with pytest.raises(TypeError, match="must be an object"):
        launcher.launch(root, hook)
    assert (root / "policy.json").read_bytes() == before


@pytest.fixture
def select_generation(home):
    root, hook = home

    def select(*, pending=False, **changes):
        source = (root / launcher.ENTRY).read_bytes()
        config = {**json.loads((root / "config.json").read_bytes()), **changes}
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("TRUST_FORMAT", "2\n")
            archive.writestr("__main__.py", "pass\n")
        data = buffer.getvalue()
        fd = launcher.directory(root, home=True)
        try:
            bundle = source, (root / "helper-unraid.json").read_bytes()
            descriptor = generations.stage(fd, data, json.dumps(config).encode(), hashlib.sha256(data).hexdigest(),
                                           archive_format=2, bundle=bundle)
        finally:
            os.close(fd)
        body = setup_schedule.generation_hook(root, hook, source, OWNER, descriptor, None, pending=pending)
        write_generation_identity(root, hook, body, active=True)
        return descriptor, data, body

    return select


@pytest.mark.parametrize(("problem", "message"), [
    ("hook", "helper generation launcher changed"),
    ("pending", "helper generation recovery is pending"),
    ("config", "helper configuration leaves its private home"),
    ("format-one", "helper startup does not support provisional readiness"),
])
def test_active_refuses_an_unverified_selector_or_provisional_generation(home, select_generation, problem, message):
    root, hook = home
    if problem != "format-one":
        changes = {"key_file": str(root / "other.key")} if problem == "config" else {}
        _, _, body = select_generation(pending=problem == "pending", **changes)
        if problem == "hook":
            private(hook, body + b"\n")
    files = (hook, root / ".identity.json", root / "config.json", root / "policy.json")
    saved = [path.read_bytes() for path in files]
    provisional = "a" * 64 if problem == "format-one" else None
    fd = launcher.directory(root, home=True)
    try:
        with pytest.raises(ValueError, match=f"^{message}$"):
            launcher.active(fd, root, hook, provisional=provisional)
    finally:
        os.close(fd)
    assert [path.read_bytes() for path in files] == saved


def test_reconcile_recreates_a_missing_live_config_from_the_verified_pin(home):
    root, hook = home
    config = root / "config.json"
    original = config.read_bytes()
    private(root / "config.pinned.json", original)
    config.unlink()
    fd = launcher.directory(root, home=True)
    try:
        observed = launcher.active(fd, root, hook)
        launcher.reconcile(fd, root, hook, observed, observed["_trust"]["PINS"][0])
    finally:
        os.close(fd)
    assert config.read_bytes() == original
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert list(root.glob("config.draft.*.json")) == []


def test_reconcile_refuses_an_edit_after_capturing_the_draft(home, monkeypatch):
    root, hook = home
    config = root / "config.json"
    original = json.loads(config.read_bytes())
    private(root / "config.pinned.json", config.read_bytes())
    draft = {**original, "action_timeout": 10}
    later = {**original, "action_timeout": 20}
    private(config, draft)
    preserve = launcher.preserve_draft

    def preserve_then_edit(*args):
        preserve(*args)
        private(config, later)

    monkeypatch.setattr(launcher, "preserve_draft", preserve_then_edit)
    policy = (root / "policy.json").read_bytes()
    identity = (root / ".identity.json").read_bytes()
    fd = launcher.directory(root, home=True)
    try:
        observed = launcher.active(fd, root, hook)
        with pytest.raises(ValueError, match=r"^helper config changed during startup$"):
            launcher.reconcile(fd, root, hook, observed, observed["_trust"]["PINS"][0])
    finally:
        os.close(fd)
    assert json.loads(config.read_bytes()) == later
    assert [json.loads(path.read_bytes()) for path in root.glob("config.draft.*.json")] == [draft]
    assert (root / "policy.json").read_bytes() == policy
    assert (root / ".identity.json").read_bytes() == identity


def test_seal_hook_closes_its_descriptor_when_sealing_fails(monkeypatch):
    allocate = os.memfd_create
    allocated = []

    def remember(*args):
        fd = allocate(*args)
        allocated.append(fd)
        return fd

    monkeypatch.setattr(launcher.os, "memfd_create", remember)
    monkeypatch.setattr(launcher.fcntl, "fcntl", Mock(side_effect=PermissionError("sealing refused")))
    with pytest.raises(PermissionError, match=r"^sealing refused$"):
        launcher.seal_hook(b"#!/bin/bash\n")
    assert len(allocated) == 1
    with pytest.raises(OSError) as caught:
        os.fstat(allocated[0])
    assert caught.value.errno == errno.EBADF


def test_boot_recovery_uses_the_pool_ancestor_rule_only_for_pool_paths(home, monkeypatch):
    root, hook = home
    launcher.workdir()
    ordinary = hook.parent
    pool_home = Path("/mnt/cache/appdata/helper")
    pool_snapshot = pool_home / "transactions" / "snapshot"
    open_directory = launcher.directory
    opened = []

    def directory(path, *, home=False):
        fd = open_directory(root if path == pool_snapshot else path, home=home)
        opened.append((path, home, fd))
        return fd

    def replay(fd, helper_home, startup_hook, *, directory, **kwargs):
        assert (fd, helper_home, startup_hook) == (root_fd, root, hook)
        for path, expected in [(pool_snapshot, root), (ordinary, ordinary)]:
            recovered = directory(path)
            try:
                assert os.fstat(recovered).st_ino == expected.stat().st_ino
            finally:
                os.close(recovered)

    mounted = Mock(return_value=True)
    monkeypatch.setattr(launcher, "mounted", mounted)
    monkeypatch.setattr(launcher, "directory", directory)
    monkeypatch.setattr(launcher, "replay_generation", replay)
    root_fd = open_directory(root, home=True)
    try:
        assert launcher.recover_at_boot(root_fd, root, hook) == (None, None)
        assert [(path, trusted_home) for path, trusted_home, _ in opened] == [
            (launcher.WORK / "socket", False), (pool_snapshot, True), (ordinary, False),
        ]
        mounted.assert_called_once_with(pool_home)
        with pytest.raises(OSError) as caught:
            os.fstat(opened[0][2])
        assert caught.value.errno == errno.EBADF
    finally:
        os.close(root_fd)


@pytest.mark.parametrize(("inherited", "provisional", "committed", "message"), [
    (False, True, True, "provisional helper startup requires the installer lock"),
    (True, True, False, "provisional helper startup requires both digests"),
    (True, False, True, "provisional helper startup requires both digests"),
])
def test_launch_refuses_incomplete_provisional_handoff_before_opening_home(
    home, monkeypatch, inherited, provisional, committed, message,
):
    root, hook = home
    fields = {"SHAZZZBOT_HELPER_UPDATE_LOCK_FD": "9" if inherited else None,
              "SHAZZZBOT_HELPER_PROVISIONAL_SHA256": "a" * 64 if provisional else None,
              "SHAZZZBOT_HELPER_COMMITTED_HOOK_SHA256": "b" * 64 if committed else None}
    for name, value in fields.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    mounted, execute = Mock(), Mock()
    monkeypatch.setattr(launcher, "mounted", mounted)
    monkeypatch.setattr(launcher.os, "execve", execute)
    with pytest.raises(ValueError, match=f"^{message}$"):
        launcher.launch(root, hook)
    mounted.assert_not_called()
    execute.assert_not_called()
    assert not launcher.WORK.exists()


@pytest.mark.parametrize("mode", ["boot", "provisional", "old-update"])
def test_launch_uses_only_the_verified_generation_and_binds_provisional_digests(home, select_generation,
                                                                              monkeypatch, mode):
    root, hook = home
    for name in ("UPDATE_LOCK_FD", "PROVISIONAL_SHA256", "COMMITTED_HOOK_SHA256"):
        monkeypatch.delenv(f"SHAZZZBOT_HELPER_{name}", raising=False)
    provisional = mode == "provisional"
    descriptor, archive, body = select_generation(pending=provisional)
    monkeypatch.setattr(launcher, "TRUST_FORMAT", 2)
    monkeypatch.setattr(launcher, "mounted", lambda _: True)
    monkeypatch.setattr(launcher.os, "chdir", lambda _: None)
    lock = None
    binding = {"SHAZZZBOT_HELPER_GENERATION": descriptor["id"],
               "SHAZZZBOT_HELPER_CONFIG_SHA256": descriptor["config_sha256"]}
    if provisional:
        launcher.workdir()
        lock = launcher.update_lock(str(launcher.WORK / "socket"), timeout=0)
        marker = b"verified setup transaction\n"
        (root / "transactions").mkdir(mode=0o700)
        private(root / "transactions" / "pending", marker)
        binding["SHAZZZBOT_HELPER_PROVISIONAL_SHA256"] = hashlib.sha256(marker).hexdigest()
        committed = generation_handoff.selector_state(body, pending=False)
        binding["SHAZZZBOT_HELPER_COMMITTED_HOOK_SHA256"] = hashlib.sha256(committed).hexdigest()
        monkeypatch.setenv("SHAZZZBOT_HELPER_UPDATE_LOCK_FD", str(lock))
        for name in ("SHAZZZBOT_HELPER_PROVISIONAL_SHA256", "SHAZZZBOT_HELPER_COMMITTED_HOOK_SHA256"):
            monkeypatch.setenv(name, binding[name])
    calls = []

    def execute(program, argv, env):
        fd = int(env["SHAZZZBOT_HELPER_ARCHIVE_FD"])
        assert os.read(fd, launcher.MAX_BYTES) == archive
        assert argv == [program, "-I", "-B", f"/proc/self/fd/{fd}", "--config", str(root / "config.json")]
        calls.append((program, env))

    monkeypatch.setattr(launcher.os, "execve", execute)
    try:
        if mode == "old-update":
            with pytest.raises(ValueError, match=r"^update helper generations with setup\.sh --helper-only$"):
                launcher.launch(root, hook, options=["--update", "a" * 64])
            assert calls == []
            assert not (launcher.WORK / "runtime" / "helper.pyz").exists()
        else:
            assert launcher.launch(root, hook)
            [(program, env)] = calls
            assert program == "/usr/bin/python3"
            assert {name: value for name, value in env.items()
                    if name.startswith("SHAZZZBOT_HELPER_") and name != "SHAZZZBOT_HELPER_ARCHIVE_FD"} == binding
    finally:
        if lock is not None:
            os.close(lock)
    assert hook.read_bytes() == body
