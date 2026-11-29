import errno
import hashlib
import hmac
import io
import json
import os
import runpy
import signal
import socket
import struct
import sys
import time
import zipfile
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call

import pytest

from shazzzbot.helper import auth, cli, constants, footprint, generation_ready, generations
from shazzzbot.helper import files as storage
from tests.test_helper_support import archive_bytes, hook_bytes
from tools import build_helper, setup_schedule

TRIAL_PARENT = 42
TRIAL_START = "1234"


@pytest.fixture
def clean_cli_environment(monkeypatch):
    for name in ("CONFIG_SHA256", "PREPARE_FD", "GENERATION", "PROVISIONAL_SHA256", "COMMITTED_HOOK_SHA256"):
        monkeypatch.delenv(f"SHAZZZBOT_HELPER_{name}", raising=False)


@contextmanager
def duplicated_handoff(source):
    fd = os.dup(source)
    try:
        yield fd
    finally:
        try:
            os.close(fd)
        except OSError as error:
            if error.errno != errno.EBADF:
                raise


@pytest.fixture
def trial_launch(setup, monkeypatch):
    cfg, key, program, path = setup
    home = path.parent
    with io.BytesIO() as buffer:
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("TRUST_FORMAT", "2\n")
        raw = buffer.getvalue()
    entry = build_helper.entry_source(Path(__file__).resolve().parents[1] / "shazzzbot-helper-unraid.py")
    with footprint.open_home(home) as fd:
        generation = generations.stage(fd, raw, path.read_bytes(), hashlib.sha256(raw).hexdigest(),
                                       archive_format=2, bundle=(entry, b"{}"))
    hook = setup_schedule.generation_hook(home, footprint.HOOK, entry, cfg["_install_id"], generation, None)
    identity = json.loads((home / ".identity.json").read_bytes())
    assert identity["install_id"] == cfg["_install_id"]
    footprint.HOOK.write_bytes(hook)
    storage.write_private(home / ".identity.json", json.dumps({
        **identity, "hook_sha256": hashlib.sha256(hook).hexdigest(), "active": True,
    }).encode())
    runtime = footprint.ensure_workdir() / "runtime/helper.pyz"
    storage.write_private(runtime, raw, 0o700)
    handoff = {"install_id": cfg["_install_id"], "inode": cfg["_home_inode"], "generation": generation,
               "parent": TRIAL_PARENT, "parent_start": TRIAL_START}
    with runtime.open("rb") as archive:
        monkeypatch.setattr(cli, "__loader__", SimpleNamespace(archive=f"/proc/self/fd/{archive.fileno()}"))
        yield SimpleNamespace(path=path, program=program, key=key, runtime=runtime, handoff=handoff)


@pytest.fixture
def trial_socket(setup, monkeypatch):
    _, key, _, _ = setup
    directory = footprint.ensure_socket()
    path = directory / "trial.sock"
    client, server = MagicMock(), MagicMock()
    client.__enter__.return_value = client
    server.__enter__.return_value = server
    client.getsockopt.return_value = struct.pack("3i", TRIAL_PARENT, 0, 0)
    server.accept.return_value = (client, None)
    server.bind.side_effect = lambda name: Path(name).touch(exist_ok=False)
    factory = Mock(return_value=server)
    monkeypatch.setattr(generation_ready, "socket", SimpleNamespace(
        socket=factory, AF_UNIX=socket.AF_UNIX, SOCK_STREAM=socket.SOCK_STREAM,
        SOL_SOCKET=socket.SOL_SOCKET, SO_PEERCRED=socket.SO_PEERCRED,
    ))
    monkeypatch.setattr(generation_ready, "os", SimpleNamespace(
        geteuid=lambda: 0, getppid=lambda: TRIAL_PARENT, fstat=os.fstat,
        umask=Mock(side_effect=[0o022, 0o177]),
    ))
    monkeypatch.setattr(storage, "process_start", lambda _: TRIAL_START)
    handlers = Mock(return_value=signal.SIG_DFL)
    monkeypatch.setattr(generation_ready, "signal", SimpleNamespace(
        signal=handlers, SIGTERM=signal.SIGTERM, SIG_IGN=signal.SIG_IGN,
    ))
    return SimpleNamespace(client=client, server=server, factory=factory, handlers=handlers,
                           path=path, key=key, mask=generation_ready.os.umask)


def trial_request(key, action="generation-ready", args=None):
    row = {"action": action, "args": {} if args is None else args, "ts": time.time(),
           "nonce": "n" * 16, "protocol": constants.PROTOCOL}
    row["sig"] = hmac.new(key, auth.canonical(row), hashlib.sha256).hexdigest()
    return auth.canonical(row) + b"\n"


@pytest.mark.parametrize(("uid", "pid", "start"), [(10001, TRIAL_PARENT, TRIAL_START),
                                                  (0, 43, TRIAL_START), (0, TRIAL_PARENT, "stale")])
def test_trial_peer_requires_root_and_the_expected_process(monkeypatch, uid, pid, start):
    client = Mock()
    client.getsockopt.return_value = struct.pack("3i", pid, uid, 0)
    monkeypatch.setattr(storage, "process_start", lambda _: start)
    with pytest.raises(ValueError) as refused:
        generation_ready.peer(client, TRIAL_PARENT, TRIAL_START)
    assert str(refused.value) == "helper readiness peer changed"
    client.getsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)


@pytest.mark.parametrize(("parent", "start"), [(43, TRIAL_START), (TRIAL_PARENT, "stale")])
def test_trial_refuses_a_changed_parent_before_opening_the_socket(trial_socket, parent, start):
    with pytest.raises(ValueError) as refused:
        generation_ready.serve_trial({}, trial_socket.key, parent, start)
    assert str(refused.value) == "helper trial parent changed"
    trial_socket.factory.assert_not_called()
    assert not trial_socket.path.exists()


@pytest.mark.parametrize(("fault", "message"), [
    ("directory", "unsafe helper trial directory"),
    ("action", "invalid helper trial request"),
    ("arguments", "invalid helper trial request"),
    ("signal", "helper trial interrupted"),
])
def test_trial_refuses_unsafe_requests_and_cleans_up_its_socket(trial_socket, fault, message):
    channel = trial_socket
    if fault == "directory":
        channel.path.parent.chmod(0o700)
    elif fault == "signal":
        def accept():
            interrupt = channel.handlers.call_args.args[1]
            interrupt(signal.SIGTERM, None)
            pytest.fail("the trial signal handler did not interrupt accept")

        channel.server.accept.side_effect = accept
    else:
        channel.client.recv.return_value = trial_request(
            channel.key, action="hello" if fault == "action" else "generation-ready",
            args={"unexpected": True} if fault == "arguments" else {},
        )
    with pytest.raises(InterruptedError if fault == "signal" else ValueError) as refused:
        generation_ready.serve_trial({}, channel.key, TRIAL_PARENT, TRIAL_START)
    assert str(refused.value) == message
    channel.client.sendall.assert_not_called()
    assert not channel.path.exists()
    if fault == "directory":
        channel.server.bind.assert_not_called()
        channel.mask.assert_not_called()
    else:
        channel.server.bind.assert_called_once()
        assert channel.mask.call_args_list == [call(0o177), call(0o022)]
        assert channel.handlers.call_args_list[-2:] == [
            call(signal.SIGTERM, signal.SIG_IGN), call(signal.SIGTERM, signal.SIG_DFL),
        ]


@pytest.mark.parametrize("path_state", ["owned", "missing", "replaced"])
@pytest.mark.usefixtures("clean_cli_environment")
def test_trial_cli_replies_with_the_generation_and_only_unlinks_its_socket(
    trial_launch, trial_socket, tmp_path, monkeypatch, capsys, path_state,
):
    channel, launch = trial_socket, trial_launch

    def receive(_count):
        if path_state == "missing":
            channel.path.unlink()
        elif path_state == "replaced":
            replacement = channel.path.with_name("replacement.sock")
            replacement.write_bytes(b"new socket owner")
            replacement.replace(channel.path)
        return trial_request(channel.key)

    channel.client.recv.side_effect = receive
    payload = tmp_path / "handoff.json"
    payload.write_text(json.dumps(launch.handoff))
    with payload.open("rb") as handoff, duplicated_handoff(handoff.fileno()) as fd:
        monkeypatch.setattr(sys, "argv", ["helper.pyz", "--config", str(launch.path), "--trial-fd", str(fd)])
        assert cli.main() is None
        with pytest.raises(OSError) as closed:
            os.fstat(fd)
        assert closed.value.errno == errno.EBADF
    generation = launch.handoff["generation"]
    assert json.loads(channel.client.sendall.call_args.args[0]) == {
        "generation": generation["id"], "sha256": generation["archive_sha256"],
        "config_sha256": generation["config_sha256"], "protocol": constants.PROTOCOL,
    }
    channel.client.sendall.assert_called_once()
    channel.server.listen.assert_called_once_with(1)
    channel.server.settimeout.assert_called_once_with(15)
    assert channel.mask.call_args_list == [call(0o177), call(0o022)]
    if path_state == "replaced":
        assert channel.path.read_bytes() == b"new socket owner"
    else:
        assert not channel.path.exists()
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(("fault", "message"), [
    ("not-root", "invalid helper trial configuration"),
    ("path", "invalid helper trial configuration"),
    ("descriptor", "helper trial archive descriptor is missing"),
    ("standard-input", "helper trial archive descriptor is missing"),
    ("inode", "helper trial installation changed"),
    ("owner", "helper trial installation changed"),
    ("archive", "helper trial archive changed"),
    ("key", "invalid helper trial key"),
])
def test_trial_cli_refuses_unbound_inputs_before_opening_the_socket(
    trial_launch, trial_socket, monkeypatch, fault, message,
):
    path, handoff = trial_launch.path, trial_launch.handoff
    if fault == "not-root":
        monkeypatch.setattr(cli, "os", SimpleNamespace(geteuid=lambda: 10001))
    elif fault == "path":
        path = path.with_name("other.json")
    elif fault in {"descriptor", "standard-input"}:
        loaded = path if fault == "descriptor" else "/proc/self/fd/0"
        monkeypatch.setattr(cli, "__loader__", SimpleNamespace(archive=loaded))
    elif fault == "inode":
        handoff["inode"] = [0, 0]
    elif fault == "owner":
        handoff["install_id"] = "d" * 32
    elif fault == "archive":
        trial_launch.runtime.write_bytes(b"changed archive")
    elif fault == "key":
        storage.write_private(path.with_name("api.key"), b"short")
    with pytest.raises(ValueError) as refused:
        cli.trial(path, handoff)
    assert str(refused.value) == message
    trial_socket.factory.assert_not_called()
    assert not trial_socket.path.exists()


@pytest.mark.parametrize("fault", ["low-fd", "missing-config", "oversized", "generation", "preparation"])
@pytest.mark.usefixtures("clean_cli_environment")
def test_trial_cli_rejects_invalid_handoff_options(tmp_path, monkeypatch, capsys, fault):
    path = tmp_path / "handoff.json"
    path.write_bytes(b" " * 4097 if fault == "oversized" else b"{}")
    if fault == "generation":
        monkeypatch.setenv("SHAZZZBOT_HELPER_GENERATION", "a" * 32)
    elif fault == "preparation":
        monkeypatch.setenv("SHAZZZBOT_HELPER_PREPARE_FD", "9")
    if fault != "oversized":
        open_fd = Mock(side_effect=AssertionError("invalid trial arguments reached the handoff descriptor"))
        monkeypatch.setattr(cli, "os", SimpleNamespace(environ=os.environ, fdopen=open_fd))
    with path.open("rb") as channel:
        descriptor = duplicated_handoff(channel.fileno()) if fault == "oversized" else nullcontext(channel.fileno())
        with descriptor as fd:
            argv = ["helper.pyz", "--trial-fd", str(2 if fault == "low-fd" else fd)]
            if fault != "missing-config":
                argv += ["--config", str(tmp_path / "config.json")]
            monkeypatch.setattr(sys, "argv", argv)
            with pytest.raises(SystemExit) as refused:
                cli.main()
            if fault == "oversized":
                with pytest.raises(OSError) as closed:
                    os.fstat(fd)
                assert closed.value.errno == errno.EBADF
    assert refused.value.code == 1
    assert capsys.readouterr() == ("", "helper failed: phase=trial ValueError\n")
    if fault != "oversized":
        open_fd.assert_not_called()


@pytest.mark.parametrize("fault", ["provisional-without-generation", "update-with-generation",
                                  "prepare-with-generation"])
@pytest.mark.usefixtures("clean_cli_environment")
def test_cli_refuses_incompatible_generation_options(setup, monkeypatch, capsys, fault):
    missing = setup[3].parent.with_name("absent-helper") / "config.json"
    argv = ["helper.pyz", "--config", str(missing)]
    if fault == "provisional-without-generation":
        monkeypatch.setenv("SHAZZZBOT_HELPER_PROVISIONAL_SHA256", "a" * 64)
    else:
        monkeypatch.setenv("SHAZZZBOT_HELPER_GENERATION", "a" * 32)
        if fault == "update-with-generation":
            argv += ["--update", "b" * 64]
        else:
            monkeypatch.setenv("SHAZZZBOT_HELPER_PREPARE_FD", "9")
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as refused:
        cli.main()
    assert refused.value.code == 1
    assert capsys.readouterr() == ("", "helper failed: phase=config ValueError\n")


@pytest.mark.parametrize("archive_changed", [False, True], ids=["pinned-archive", "changed-archive"])
@pytest.mark.usefixtures("clean_cli_environment")
def test_generation_cli_requires_the_verified_archive_before_opening_the_public_socket(
    trial_launch, monkeypatch, capsys, archive_changed,
):
    generation = trial_launch.handoff["generation"]
    monkeypatch.setenv("SHAZZZBOT_HELPER_GENERATION", generation["id"])
    monkeypatch.setenv("SHAZZZBOT_HELPER_CONFIG_SHA256", generation["config_sha256"])
    monkeypatch.setattr(sys, "argv", ["helper.pyz", "--config", str(trial_launch.path)])
    monkeypatch.chdir(Path.cwd())
    bind = AsyncMock(side_effect=OSError(errno.EADDRINUSE, "private socket path"))
    monkeypatch.setattr(cli.asyncio, "start_unix_server", bind)
    if archive_changed:
        trial_launch.runtime.write_bytes(b"changed archive")
    with pytest.raises(SystemExit) as refused:
        cli.main()
    assert refused.value.code == 1
    if archive_changed:
        bind.assert_not_awaited()
        assert capsys.readouterr() == ("", "helper failed: phase=artifact ValueError\n")
        return
    bind.assert_awaited_once()
    helper = bind.call_args.args[0].__self__
    assert helper.path == trial_launch.program
    assert helper.sha256 == generation["archive_sha256"]
    assert bind.call_args.kwargs["path"].endswith("/helper.sock")
    out, err = capsys.readouterr()
    assert out.split(maxsplit=1)[1] == f"startup version={constants.VERSION} sha256={generation['archive_sha256']}\n"
    assert err == "helper failed: phase=serve OSError errno=EADDRINUSE\n"


@pytest.fixture
def descriptor(setup, monkeypatch):
    cfg, _, program, _ = setup
    monkeypatch.chdir(Path.cwd())
    runtime = footprint.ensure_workdir() / "runtime/helper.pyz"
    storage.write_private(runtime, program.read_bytes(), 0o700)
    archive = os.open(runtime, os.O_RDONLY | os.O_NOFOLLOW)
    os.set_inheritable(archive, True)
    monkeypatch.setenv("SHAZZZBOT_HELPER_ARCHIVE_FD", str(archive))
    try:
        yield cfg, Path(f"/proc/self/fd/{archive}"), program, None, archive
    finally:
        try:
            os.close(archive)
        except OSError as error:
            if error.errno != errno.EBADF:
                raise


def test_loaded_archive_is_fd_bound_but_has_one_canonical_identity(descriptor):
    cfg, loaded, program, _home, archive = descriptor
    assert cli.bind_artifact(cfg, loaded) == program
    assert cfg["_loaded_sha256"] == hashlib.sha256(program.read_bytes()).hexdigest()
    assert cfg["_loaded_archive_fd"] == archive and not os.get_inheritable(archive)
    assert "SHAZZZBOT_HELPER_ARCHIVE_FD" not in os.environ


def test_running_archive_keeps_only_a_ram_descriptor_and_no_pool_cwd(descriptor, monkeypatch):
    cfg, loaded, program, _, _ = descriptor
    cli.bind_artifact(cfg, loaded)
    monkeypatch.chdir(footprint.WORK)
    assert Path.cwd() == footprint.WORK
    targets = []
    for entry in Path("/proc/self/fd").iterdir():
        try:
            targets.append(os.readlink(entry))
        except FileNotFoundError:
            continue
    assert not any(target.startswith(str(program.parent)) for target in targets)
    assert str(footprint.WORK / "runtime/helper.pyz") in targets


def test_reexec_archive_fd_without_hook_environment_is_accepted(descriptor, monkeypatch):
    cfg, loaded, program, _, _ = descriptor
    monkeypatch.delenv("SHAZZZBOT_HELPER_ARCHIVE_FD")
    assert cli.bind_artifact(cfg, loaded) == program


def test_verified_previous_archive_can_supply_the_running_version(descriptor, monkeypatch):
    cfg, _, program, _, _ = descriptor
    previous = Path(str(program) + ".prev")
    data = archive_bytes(version="0.0.9")
    storage.write_private(previous, data, 0o700)
    policy = program.parent / "policy.json"
    value = json.loads(policy.read_text())
    value["previous_sha256"] = hashlib.sha256(data).hexdigest()
    storage.write_private(policy, json.dumps(value).encode())
    storage.write_private(footprint.HOOK, hook_bytes(program.parent, footprint.HOOK,
                          Path(cfg["_config"]).read_bytes(), [value["sha256"], value["previous_sha256"]]))
    footprint.record_identity(program.parent, cfg["_install_id"])
    runtime = footprint.WORK / "runtime/helper.pyz"
    storage.write_private(runtime, data, 0o700)
    archive = os.open(runtime, os.O_RDONLY | os.O_NOFOLLOW)
    monkeypatch.setenv("SHAZZZBOT_HELPER_ARCHIVE_FD", str(archive))
    try:
        assert cli.bind_artifact(cfg, Path(f"/proc/self/fd/{archive}")) == program
        assert cfg["_loaded_sha256"] == hashlib.sha256(data).hexdigest()
    finally:
        os.close(archive)


@pytest.mark.parametrize("change", ["archive-text", "archive-other", "stdin"])
def test_invalid_inherited_descriptors_are_refused(descriptor, monkeypatch, change):
    cfg, loaded, _program, _home, archive = descriptor
    if change == "archive-text":
        monkeypatch.setenv("SHAZZZBOT_HELPER_ARCHIVE_FD", "bad")
    elif change == "archive-other":
        monkeypatch.setenv("SHAZZZBOT_HELPER_ARCHIVE_FD", str(archive + 1))
    else:
        monkeypatch.delenv("SHAZZZBOT_HELPER_ARCHIVE_FD")
        loaded = Path("/proc/self/fd/0")
    with pytest.raises(ValueError):
        cli.bind_artifact(cfg, loaded)


def test_unrelated_open_file_cannot_impersonate_the_archive(descriptor, monkeypatch, tmp_path):
    cfg, _, _program, _, _ = descriptor
    file = tmp_path / "unrelated"
    file.write_bytes(b"x")
    fd = os.open(file, os.O_RDONLY)
    monkeypatch.setenv("SHAZZZBOT_HELPER_ARCHIVE_FD", str(fd))
    try:
        with pytest.raises(ValueError, match="RAM runtime"):
            cli.bind_artifact(cfg, Path(f"/proc/self/fd/{fd}"))
    finally:
        os.close(fd)


@pytest.mark.parametrize("change", ["public", "size", "pin"])
def test_loaded_code_must_be_private_bounded_and_pinned(descriptor, change):
    cfg, loaded, _program, _, _ = descriptor
    program = footprint.WORK / "runtime/helper.pyz"
    if change == "public":
        program.chmod(0o644)
    elif change == "size":
        with program.open("wb") as stream:
            stream.write(b"x" * (constants.MAX_UPDATE + 1))
    else:
        with program.open("wb") as stream:
            stream.write(b"not the pinned bytes")
    with pytest.raises(ValueError):
        cli.bind_artifact(cfg, loaded)


def test_checks_accept_only_a_private_work_candidate(setup):
    cfg, _, program, _ = setup
    work = footprint.ensure_workdir()
    stage = work / "candidate.pyz"
    storage.write_private(stage, program.read_bytes(), 0o700)
    assert cli.bind_artifact(cfg, stage, checking=True) == program
    os.close(cfg["_loaded_archive_fd"])
    with pytest.raises(ValueError, match="startup hook"):
        cli.bind_artifact(cfg, program)
    with pytest.raises(ValueError, match="startup hook"):
        cli.bind_artifact(cfg, Path("/boot/helper.pyz"), checking=True)


def test_archive_path_preserves_the_loaded_descriptor(monkeypatch):
    monkeypatch.setattr(cli, "__loader__", SimpleNamespace(archive="/proc/self/fd/42"))
    assert cli.artifact_path() == Path("/proc/self/fd/42")
    monkeypatch.setattr(cli, "__loader__", None)
    assert cli.artifact_path() == Path(cli.__file__)


@pytest.mark.parametrize("preparation,args", [("bad", []), ("2", []), ("9", ["--check"]),
                                              ("9", ["--update", "b" * 64])])
def test_cli_refuses_invalid_preparation_descriptors_before_binding_code(setup, monkeypatch, capsys,
                                                                      preparation, args):
    cfg, key, _program, config = setup
    monkeypatch.setattr(sys, "argv", ["helper.pyz", "--config", str(config), *args])
    monkeypatch.setenv("SHAZZZBOT_HELPER_PREPARE_FD", preparation)
    monkeypatch.setattr(cli.platforms, "detect", lambda: object())
    monkeypatch.setattr(cli.config, "load_config", lambda *a, **kw: (cfg, key))
    bind = Mock()
    monkeypatch.setattr(cli, "bind_artifact", bind)
    with pytest.raises(SystemExit, match="1"):
        cli.main()
    bind.assert_not_called()
    assert "phase=artifact ValueError" in capsys.readouterr().err


@pytest.mark.parametrize("mode", ["check", "update", "serve", "reexec"])
def test_cli_uses_pinned_code_and_the_canonical_config(descriptor, monkeypatch, capsys, mode):
    cfg, loaded, program, _, _ = descriptor
    monkeypatch.setattr(cli, "artifact_path", lambda: loaded)
    monkeypatch.setattr(cli.config, "load_config", lambda *_args, **_kwargs: (cfg, b"a" * 32))
    monkeypatch.setattr(cli.platforms, "detect", lambda: SimpleNamespace(readonly=frozenset({"telemetry"})))
    helper = object()
    monkeypatch.setattr(cli.server, "Helper", Mock(return_value=helper))
    monkeypatch.setattr(cli.server, "serve", AsyncMock(return_value=mode == "reexec"))
    monkeypatch.setattr(cli.updates, "update", Mock())
    monkeypatch.setattr(cli.os, "execve", Mock())
    args = ["helper.pyz", "--config", cfg["_config"]]
    if mode == "check":
        cfg["profile"] = "api"
        cfg["enabled"] = ["tasks"]
        args.append("--check")
    elif mode == "update":
        args.extend(["--update", "b" * 64])
    monkeypatch.setattr(sys, "argv", args)
    cli.main()
    if mode == "check":
        assert capsys.readouterr().out == "enabled: hello tasks (profile: api)\navailable read families: telemetry\n"
    elif mode == "update":
        cli.updates.update.assert_called_once_with(cfg, program, "b" * 64)
    else:
        cli.server.serve.assert_awaited_once_with(helper)
        if mode == "reexec":
            _, argv, environment = cli.os.execve.call_args.args
            assert argv == ["/bin/bash", str(footprint.HOOK)] and environment == cli.updates.environment(cfg)
        else:
            cli.os.execve.assert_not_called()


def test_cli_default_config_resolves_the_real_pool_home(descriptor, monkeypatch, capsys):
    cfg, loaded, _program, _, _ = descriptor
    logging_setup = Mock()
    monkeypatch.setattr(cli.logging, "basicConfig", logging_setup)
    monkeypatch.setattr(footprint, "DEFAULT_HOME", footprint.MNT / "user/appdata/shazzzbot-helper")
    monkeypatch.setattr(cli, "artifact_path", lambda: loaded)
    monkeypatch.setattr(sys, "argv", ["helper.pyz", "--check"])
    cli.main()
    logging_setup.assert_called_once_with(level=cli.logging.INFO)
    assert "enabled: hello" in capsys.readouterr().out
    assert cfg["_config"].startswith(str(footprint.MNT / "cache"))


def test_cli_errors_are_private_and_exit_nonzero(setup, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["helper.pyz", "--config", str(setup[3]), "--check"])
    monkeypatch.setattr(cli, "artifact_path", lambda: Path("/boot/helper.pyz"))
    with pytest.raises(SystemExit, match="1"):
        cli.main()
    assert capsys.readouterr().err == "helper failed: phase=artifact ValueError\n"


def test_newer_config_reports_a_safe_format_error_without_rewriting(setup, monkeypatch, capsys):
    config = setup[3]
    source = json.dumps({"format": 2, "_comment": "private-config-must-not-be-printed"}).encode()
    storage.write_private(config, source)
    monkeypatch.setattr(sys, "argv", ["helper.pyz", "--config", str(config), "--check"])
    with pytest.raises(SystemExit, match="1"):
        cli.main()
    error = capsys.readouterr().err
    assert error.startswith("helper failed: phase=config FormatError ")
    assert "written by a newer Shazzzbot" in error
    assert "private-config-must-not-be-printed" not in error
    assert config.read_bytes() == source


@pytest.mark.parametrize(("failure", "expected"), [
    (ValueError("private-config-data"), "phase=config ValueError"),
    (OSError(errno.EACCES, "private-workdir"), "phase=workdir PermissionError errno=EACCES"),
    (OSError(99999, "private-workdir"), "phase=workdir OSError errno=UNKNOWN"),
    (OSError("private-workdir"), "phase=workdir OSError"),
])
def test_cli_reports_phase_and_errno_without_private_exception_text(setup, monkeypatch, capsys, failure, expected):
    cfg, key, program, config = setup
    monkeypatch.setattr(sys, "argv", ["helper.pyz", "--config", str(config), "--check"])
    monkeypatch.setattr(cli.platforms, "detect", lambda: object())
    monkeypatch.setattr(cli.config, "load_config", Mock(return_value=(cfg, key)))
    monkeypatch.setattr(cli, "bind_artifact", Mock(return_value=program))
    if isinstance(failure, OSError):
        monkeypatch.setattr(cli.footprint, "ensure_workdir", Mock(side_effect=failure))
    else:
        cli.config.load_config.side_effect = failure
    with pytest.raises(SystemExit) as caught:
        cli.main()
    assert caught.value.code == 1
    assert capsys.readouterr().err == f"helper failed: {expected}\n"


def test_package_entrypoint_calls_the_cli_once_and_propagates_its_exit(monkeypatch):
    main = Mock(side_effect=SystemExit(23))
    monkeypatch.setattr(cli, "main", main)
    with pytest.raises(SystemExit) as caught:
        runpy.run_module("shazzzbot.helper", run_name="__main__")
    assert caught.value.code == 23
    main.assert_called_once_with()


def test_normal_start_without_a_hook_config_digest_refuses_before_serving(descriptor, monkeypatch, capsys):
    cfg, loaded, _, _, _ = descriptor
    monkeypatch.delenv("SHAZZZBOT_HELPER_CONFIG_SHA256", raising=False)
    monkeypatch.setattr(sys, "argv", ["helper.pyz", "--config", cfg["_config"]])
    monkeypatch.setattr(cli, "artifact_path", lambda: loaded)
    factory = Mock()
    monkeypatch.setattr(cli.server, "Helper", factory)
    with pytest.raises(SystemExit) as caught:
        cli.main()
    assert caught.value.code == 1
    assert capsys.readouterr().err == "helper failed: phase=config ValueError\n"
    factory.assert_not_called()


def test_start_consumes_the_digest_and_the_reload_keeps_the_same_expected_bytes(descriptor, monkeypatch, capsys):
    cfg, loaded, _, _, _ = descriptor
    expected = cfg["_config_sha256"]
    monkeypatch.setenv("SHAZZZBOT_HELPER_CONFIG_SHA256", expected)
    monkeypatch.setattr(sys, "argv", ["helper.pyz", "--config", cfg["_config"]])
    monkeypatch.setattr(cli, "artifact_path", lambda: loaded)
    monkeypatch.setattr(cli.server, "Helper", Mock())

    async def changed(_):
        storage.write_private(Path(cfg["_config"]), b'{"format":1,"enabled":["tasks"]}')
        return True

    monkeypatch.setattr(cli.server, "serve", changed)
    execute = Mock()
    monkeypatch.setattr(cli.os, "execve", execute)
    with pytest.raises(SystemExit) as caught:
        cli.main()
    assert caught.value.code == 1
    assert capsys.readouterr().err == "helper failed: phase=reexec ValueError\n"
    assert "SHAZZZBOT_HELPER_CONFIG_SHA256" not in os.environ
    execute.assert_not_called()


@pytest.mark.parametrize("candidate", [False, True])
@pytest.mark.parametrize("recovery_fails", [False, True])
def test_parent_loss_restarts_only_a_prepared_candidate_once(setup, monkeypatch, capsys, candidate, recovery_fails):
    cfg, key, program, config = setup
    monkeypatch.chdir(Path.cwd())
    argv = ["helper.pyz", "--config", str(config)] + ([] if candidate else ["--update", "a" * 64])
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(cli.platforms, "detect", lambda: object())
    monkeypatch.setattr(cli.config, "load_config", Mock(return_value=(cfg, key)))
    monkeypatch.setattr(cli, "bind_artifact", Mock(return_value=program))
    monkeypatch.setattr(cli.updates, "prepare", Mock(side_effect=cli.updates.ParentLost()))
    monkeypatch.setattr(cli.updates, "update", Mock(side_effect=cli.updates.ParentLost()))
    recovery = Mock(side_effect=ValueError("private") if recovery_fails else None)
    monkeypatch.setattr(cli.updates, "restart_hook", recovery)
    if candidate:
        monkeypatch.setenv("SHAZZZBOT_HELPER_PREPARE_FD", "9")
    else:
        monkeypatch.delenv("SHAZZZBOT_HELPER_PREPARE_FD", raising=False)
    if not candidate or recovery_fails:
        with pytest.raises(SystemExit, match="1"):
            cli.main()
    else:
        cli.main()
    assert recovery.call_count == int(candidate)
    assert "private" not in capsys.readouterr().err
