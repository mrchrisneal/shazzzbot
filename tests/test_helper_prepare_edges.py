import hashlib
import io
import json
import os
import socket
import struct
import subprocess
import zipfile
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from shazzzbot.helper import artifact, constants, footprint, installation, updates
from shazzzbot.helper import files as storage
from tests.test_helper_support import update_fixture


def preparation(helper):
    digest = hashlib.sha256(helper.path.read_bytes()).hexdigest()
    cfg = {**helper.cfg, "_loaded_sha256": digest, "update_sha256": digest}
    body = installation.hook_bytes()
    message = {"event": "PREPARE", "nonce": "a" * 64, "sha256": digest,
               "hook_sha256": hashlib.sha256(body).hexdigest(),
               "old_hook_sha256": hashlib.sha256(body).hexdigest(), "previous_sha256": digest,
               "parent": os.getppid(), "parent_start": storage.process_start(os.getppid())}
    binding = updates._binding(message["nonce"], digest, message["hook_sha256"],
                               os.getpid(), storage.process_start(os.getpid()))
    return cfg, message, binding


@pytest.mark.parametrize("failure", [None, "parent", "timeout", "disabled", "commit", "serving"])
def test_candidate_readiness_commit_and_serving_close_the_private_channel(helper, monkeypatch, failure):
    cfg, message, binding = preparation(helper)
    if failure == "parent":
        message["parent"] = 0
    if failure == "disabled":
        path = helper.path.parent / ".identity.json"
        identity = json.loads(path.read_bytes())
        identity["active"] = False
        storage.write_private(path, json.dumps(identity).encode())
    received = Mock(side_effect=TimeoutError if failure == "timeout" else
                    [message, {"event": "wrong"} if failure == "commit" else {"event": "COMMIT", **binding}])
    sent = Mock()
    monkeypatch.setattr(updates, "_receive", received)
    monkeypatch.setattr(updates, "_send", sent)
    channel, peer = socket.socketpair()
    fd = channel.detach()
    try:
        if failure in {"parent", "timeout", "disabled", "commit"}:
            with pytest.raises((ValueError, updates.ParentLost)):
                updates.prepare(cfg, fd)
        else:
            updates.prepare(cfg, fd)
            assert sent.call_args.args[1] == {"event": "READY", **binding}
            if failure == "serving":
                sent.side_effect = BrokenPipeError
                with pytest.raises(updates.ParentLost):
                    updates.serving(cfg)
            else:
                updates.serving(cfg)
                assert sent.call_args.args[1] == {"event": "SERVING", **binding}
            assert "_preparation" not in cfg
        with pytest.raises(OSError):
            os.fstat(fd)
    finally:
        peer.close()


def test_handshake_size_bound_and_first_frame_only():
    channel, peer = socket.socketpair()
    with channel, peer:
        with pytest.raises(ValueError, match="too large"):
            updates._send(channel, {"padding": "x" * 4096})
        peer.sendall(b'{}\n{"ignored":true}\n')
        assert updates._receive(channel, first_only=True) == {}


def test_recovery_refuses_a_changed_config_digest(helper):
    with pytest.raises(ValueError, match="config digest changed"):
        updates.restart_hook({**helper.cfg, "_config_sha256": "0" * 64})


@pytest.mark.parametrize("failure", ["uid", "timeout", "exit", "output"])
def test_peer_health_refusals_are_bounded(helper, monkeypatch, failure):
    cfg = helper.cfg.copy()
    cfg["peer_uids"] = [] if failure == "uid" else [10001]
    _, lock = storage.runtime(cfg)
    result = SimpleNamespace(returncode=int(failure == "exit"), stdout=b"bad" if failure == "output" else b"ok\n")
    run = Mock(return_value=result, side_effect=subprocess.TimeoutExpired("health", 1)
               if failure == "timeout" else None)
    monkeypatch.setattr(updates.subprocess, "run", run)
    try:
        with pytest.raises(TimeoutError if failure == "timeout" else ValueError):
            updates._peer_health(cfg, os.getpid(), "a" * 64, b"request\n", 1)
        if failure != "uid":
            assert run.call_args.kwargs["timeout"] == 1
    finally:
        os.close(lock)


@pytest.mark.parametrize("mode", ["ok", "retry", "timeout", "exit", "pid", "peer", "hash"])
def test_root_recovery_health_checks_process_peer_and_reply(helper, monkeypatch, mode):
    cfg = {**helper.cfg, "peer_uids": [0]}
    pid = os.getpid()
    identity = {"pid": pid + (mode == "pid"), "start": storage.process_start(pid), "path": str(helper.path)}
    monkeypatch.setattr(storage, "private_read", lambda *args: json.dumps(identity).encode())
    client = MagicMock()
    client.__enter__.return_value = client
    client.getsockopt.return_value = struct.pack("3i", pid + (mode == "peer"), 0, 0)
    if mode == "retry":
        client.connect.side_effect = [FileNotFoundError, None]
    elif mode == "timeout":
        client.connect.side_effect = FileNotFoundError
        ticks = count()
        monkeypatch.setattr(updates.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(updates.socket, "socket", Mock(return_value=client))
    monkeypatch.setattr(updates.time, "sleep", Mock())
    monkeypatch.setattr(updates, "_receive", Mock(return_value={
        "sha256": "b" * 64 if mode == "hash" else "a" * 64, "protocol": constants.PROTOCOL}))
    child = SimpleNamespace(pid=pid, poll=Mock(return_value=0 if mode == "exit" else None))
    if mode in {"ok", "retry"}:
        updates._health(cfg, child, "a" * 64, 3)
        assert client.connect.call_count == (2 if mode == "retry" else 1)
    else:
        with pytest.raises(ValueError):
            updates._health(cfg, child, "a" * 64, 3)


@pytest.mark.parametrize("stage", ["folder", "identity", "pidfd", "spawn"])
def test_update_cleans_up_failures_before_candidate_identity_is_available(helper, monkeypatch, stage):
    _, digest, _ = update_fixture(helper, monkeypatch)
    original = helper.path.read_bytes()
    if stage == "folder":
        monkeypatch.setattr(updates, "_make_staging", Mock(side_effect=OSError("staging unavailable")))
    elif stage == "identity":
        monkeypatch.setattr(storage, "process_start", Mock(side_effect=["100", "changed"]))
    elif stage == "pidfd":
        first = os.open("/dev/null", os.O_RDONLY)
        monkeypatch.setattr(updates.os, "pidfd_open", Mock(side_effect=[first, OSError("process exited"),
                                                                      os.open("/dev/null", os.O_RDONLY)]))
    else:
        updates.subprocess.Popen.side_effect = OSError("spawn refused")
    with pytest.raises((OSError, ValueError)):
        updates.update(helper.cfg, helper.path, digest)
    assert helper.path.read_bytes() == original
    assert not (footprint.WORK / "update").exists()
    if stage == "folder":
        updates._make_staging.assert_called_once_with()
        updates._stop.assert_not_called()
    if stage == "pidfd":
        updates.subprocess.Popen.return_value.wait.assert_called_once_with(timeout=65)


@pytest.mark.parametrize("failure", ["not-zip", "marker", "crc"])
def test_artifact_inspection_refuses_bad_container_marker_and_crc(tmp_path, failure):
    if failure == "not-zip":
        data = b"not an archive"
    else:
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            for name, body in {"VERSION": b"1.2.3\n", "TRUST_FORMAT": b"2\n" if failure == "marker" else b"1\n",
                               "__main__.py": b"pass\n", "helper/constants.py": b"pass\n"}.items():
                archive.writestr(name, body)
        data = stream.getvalue()
        if failure == "crc":
            data = data.replace(b"1.2.3\n", b"1.2.4\n", 1)
    with pytest.raises(ValueError):
        artifact.source_version(data, Path(tmp_path / "helper.pyz"))


@pytest.fixture
def staging_folder(setup):
    folder = footprint.ensure_workdir() / "update"
    folder.mkdir()
    return folder


def test_staging_cleanup_keeps_the_original_failure_and_reports_its_own(staging_folder, monkeypatch, capsys):
    original = ValueError("original failure")
    remove = Mock(side_effect=OSError("private staging path"))
    monkeypatch.setattr(updates, "_clear_staging", remove)
    with pytest.raises(ValueError) as caught:
        try:
            raise original
        finally:
            updates._remove_staging(staging_folder)
    assert caught.value is original
    assert capsys.readouterr().err == "update staging cleanup failed (OSError)\n"
    remove.assert_called_once_with()


def test_staging_cleanup_failure_without_an_original_error_is_not_hidden(staging_folder, monkeypatch):
    error = OSError("cleanup refused")
    remove = Mock(side_effect=error)
    monkeypatch.setattr(updates, "_clear_staging", remove)
    with pytest.raises(OSError) as caught:
        updates._remove_staging(staging_folder)
    assert caught.value is error
    remove.assert_called_once_with()


def test_staging_cleanup_removes_the_directory_without_following_a_symlink(staging_folder, tmp_path):
    outside = tmp_path / "outside"
    outside.write_text("keep")
    (staging_folder / "config").write_text("remove")
    (staging_folder / "archive").symlink_to(outside)

    updates._remove_staging(staging_folder)

    assert not staging_folder.exists()
    assert outside.read_text() == "keep"


def test_staging_cleanup_refuses_unknown_entries(staging_folder):
    marker = staging_folder / "unexpected"
    marker.write_text("keep")

    with pytest.raises(OSError):
        updates._remove_staging(staging_folder)

    assert marker.read_text() == "keep"
    assert staging_folder.is_dir()


def test_make_staging_clears_known_crash_leftovers(staging_folder):
    for name in ("hook", "policy", "identity", "config", "archive"):
        (staging_folder / name).touch()

    assert updates._make_staging() == staging_folder
    assert list(staging_folder.iterdir()) == []
    assert staging_folder.stat().st_mode & 0o777 == 0o700
