import asyncio
import hashlib
import json
import os
import re
import signal
import stat
import sys
import time
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from shazzzbot.helper import artifact, constants, footprint, installation, updates
from shazzzbot.helper import audit as audit_log
from shazzzbot.helper import config as configuration
from shazzzbot.helper import files as storage
from shazzzbot.helper.platforms import unraid
from tests.test_helper_support import archive_bytes, update_fixture, verified_generation

__all__ = ["verified_generation"]

NEXT_VERSION = f"{constants.version_number(constants.VERSION)[0] + 1}.0.0"
LATER_VERSION = f"{constants.version_number(constants.VERSION)[0] + 2}.0.0"

FETCH = updates.latest_release
RELEASE = updates.release


@pytest.mark.parametrize("pinned", [True, False])
def test_release_check_requires_the_running_archive_to_match_the_generation_pin(
    verified_generation, tmp_path, monkeypatch, pinned,
):
    cfg, archived = verified_generation
    loaded = archived if pinned else tmp_path / "unselected.pyz"
    if not pinned:
        storage.write_private(loaded, archived.read_bytes())
        with zipfile.ZipFile(loaded, "a") as archive:
            archive.comment = b"unpinned archive"
    child = Mock(returncode=0, communicate=AsyncMock(return_value=((NEXT_VERSION + "\n").encode(), b"")))
    launch = AsyncMock(return_value=child)
    monkeypatch.setattr(updates.asyncio, "create_subprocess_exec", launch)
    runtime = footprint.WORK / "runtime/helper.pyz"
    assert not runtime.exists()
    with loaded.open("rb") as stream:
        runtime_config = {**cfg, "_loaded_archive_fd": stream.fileno()}
        if pinned:
            assert asyncio.run(RELEASE(runtime_config)) == NEXT_VERSION
            launch.assert_awaited_once()
            child.communicate.assert_awaited_once_with(cfg["release_url"].encode())
            assert runtime.read_bytes() == archived.read_bytes()
        else:
            with pytest.raises(ValueError, match=r"^helper archive is not pinned by flash$"):
                asyncio.run(RELEASE(runtime_config))
            launch.assert_not_awaited()
            assert not runtime.exists()


@pytest.mark.parametrize("value", [None, 5, "http://example.invalid/releases", ""])
def test_startup_release_url_must_use_https(setup, value):
    _, _, _, path = setup
    storage.write_private(path, json.dumps({"format": 1, "release_url": value}).encode())
    with pytest.raises(ValueError, match="release_url"):
        configuration.load_config(path, unraid.Unraid(), checking=True)



@pytest.mark.parametrize(("body", "url", "expected"), [
    (b'{"tag_name":"v0.2.0"}', "https://example.invalid/latest", "0.2.0"),
    (b'{"tag_name":"0.1.0"}', "https://example.invalid/latest", "0.1.0"),
    (b'{"tag_name":"v0.2.0"}', "http://example.invalid/latest", None),
    (b"x" * 65537, "https://example.invalid/latest", None),
    (b"not json", "https://example.invalid/latest", None),
    (b"[]", "https://example.invalid/latest", None),
    (b"{}", "https://example.invalid/latest", None),
    (b'{"tag_name":5}', "https://example.invalid/latest", None),
    (b'{"tag_name":"1.2.3;bad"}', "https://example.invalid/latest", None)])
def test_startup_release_fetch_is_bounded_verified_https(monkeypatch, body, url, expected):
    response = MagicMock()
    response.__enter__.return_value = response
    response.geturl.return_value = url
    response.read.return_value = body
    opener = MagicMock()
    opener.open.return_value = response
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: opener)
    if expected:
        assert FETCH("https://example.invalid/latest") == expected
    else:
        with pytest.raises(ValueError):
            FETCH("https://example.invalid/latest")
    request = opener.open.call_args.args[0]
    assert request.full_url == "https://example.invalid/latest"
    assert opener.open.call_args.kwargs == {"timeout": 5}
    if url.startswith("https:"):
        response.read.assert_called_once_with(65537)



@pytest.mark.parametrize(("latest", "pin", "bound", "notice"), [
    (NEXT_VERSION, "b" * 64, NEXT_VERSION, True), (NEXT_VERSION, "b" * 64, LATER_VERSION, True),
    (NEXT_VERSION, "b" * 64, "", True), (NEXT_VERSION, "", NEXT_VERSION, True),
    (NEXT_VERSION, "current", NEXT_VERSION, True),
    (constants.VERSION, "", "", False), ("0.0.1", "", "", False)])
def test_helper_checks_release_at_startup_without_installing(helper, monkeypatch, capsys, latest, pin, bound, notice):
    pin = helper.sha256 if pin == "current" else pin
    helper.cfg["update_sha256"] = pin
    helper.cfg["update_version"] = bound
    monkeypatch.setattr(updates, "release", AsyncMock(return_value=latest))
    original = helper.path.read_bytes()
    asyncio.run(helper.check_release())
    output = capsys.readouterr()
    assert "update available" not in output.out
    assert ("update available" in output.err) == notice
    if notice:
        if pin and bound == latest and pin != helper.sha256:
            assert f"bash {footprint.HOOK} --update {pin}" in output.err
        else:
            assert "pin update_version and update_sha256" in output.err and "--update" not in output.err
        assert helper.audit.latest == (latest, pin)
        assert "full helper bundle update required" in output.err and "--upgrade --helper" in output.err
        assert "runtime only" in output.err
    assert helper.path.read_bytes() == original



@pytest.mark.parametrize("runtime,bundle,latest,bundle_old,runtime_old", [
    ("0.2.0", "0.1.0", "0.2.0", True, False),
    ("0.1.0", "0.2.0", "0.2.0", False, True),
    ("0.2.0", "0.2.0", "0.2.0", False, False),
    ("0.3.0", "0.1.0", "0.2.0", True, False),
    ("0.3.0", "0.3.0", "0.2.0", False, False),
    ("0.1.0", "0.1.0", "0.2.0", True, True),
])
def test_startup_and_notice_track_runtime_and_bundle_independently_until_both_current(
        helper, monkeypatch, capsys, runtime, bundle, latest, bundle_old, runtime_old):
    monkeypatch.setattr(audit_log, "VERSION", runtime)
    manifest_path = helper.path.parent / footprint.BUNDLE_FILES[1]
    manifest = json.loads(manifest_path.read_bytes())
    manifest["version"] = "v" + bundle
    storage.write_private(manifest_path, json.dumps(manifest).encode())
    helper.cfg.update(update_version=latest, update_sha256="b" * 64)
    monkeypatch.setattr(updates, "release", AsyncMock(return_value=latest))
    now = [1.0]
    monkeypatch.setattr(audit_log.time, "monotonic", lambda: now[0])
    asyncio.run(helper.check_release())
    output = capsys.readouterr()
    outdated = bundle_old or runtime_old
    assert ("update available" in output.err) is outdated
    assert ("full helper bundle update required" in output.err) is bundle_old
    assert ("runtime only; run: bash " in output.err) is runtime_old
    assert ("--upgrade --helper" in output.err) is outdated
    assert helper.audit.latest == ((latest, "b" * 64) if outdated else None)
    helper.audit.notice(latest, "b" * 64, helper.sha256, helper.path)
    repeated = capsys.readouterr()
    assert repeated.out == repeated.err == ""
    if outdated:
        now[0] += 60 * helper.cfg["flush_minutes"]
        helper.audit.notice(latest, "b" * 64, helper.sha256, helper.path)
        assert "update available" in capsys.readouterr().err
    monkeypatch.setattr(audit_log, "VERSION", latest)
    manifest["version"] = "v" + latest
    storage.write_private(manifest_path, json.dumps(manifest).encode())
    helper.audit.notice(latest, "b" * 64, helper.sha256, helper.path)
    assert helper.audit.latest is None
    cleared = capsys.readouterr()
    assert cleared.out == cleared.err == ""



@pytest.mark.parametrize("error", [OSError("offline"), ValueError("invalid release"), TimeoutError("timeout")])
def test_failed_startup_check_is_logged_without_stopping(helper, monkeypatch, capsys, error):
    monkeypatch.setattr(updates, "release", AsyncMock(side_effect=error))
    asyncio.run(helper.check_release())
    assert "startup update check unavailable" in capsys.readouterr().out
    assert not helper.stopping and helper.audit.latest is None



def test_https_redirect_rejects_downgrades():
    redirect, req = updates.HTTPSRedirect(), urllib.request.Request("https://example.invalid/old")
    with pytest.raises(ValueError, match="https"):
        redirect.redirect_request(req, None, 302, "found", {}, "http://example.invalid/new")
    new = redirect.redirect_request(req, None, 302, "found", {}, "https://example.invalid/new")
    assert new.full_url == "https://example.invalid/new"



def test_process_identity_and_atomic_write_cleanup(tmp_path, monkeypatch):
    assert storage.process_start(os.getpid()).isdigit()
    path = tmp_path / "script"
    path.write_bytes(b"old")
    monkeypatch.setattr(os, "replace", Mock(side_effect=OSError("cannot replace")))
    with pytest.raises(OSError):
        storage.write_private(path, b"new")
    assert path.read_bytes() == b"old" and not list(tmp_path.glob(".helper-*"))



def test_atomic_replacement_fsyncs_file_then_parent(tmp_path, monkeypatch):
    modes = []
    monkeypatch.setattr(os, "fsync", lambda fd: modes.append(stat.S_ISDIR(os.fstat(fd).st_mode)))
    storage.write_private(tmp_path / "data", b"safe")
    assert modes == [False, True]



def test_version_inspection_never_evaluates_expressions_or_calls(tmp_path):
    marker = tmp_path / "executed"
    for expression in ('"0.2." + "0"', '__import__("pathlib").Path(' + repr(str(marker)) + ').touch()'):
        with pytest.raises(ValueError, match="VERSION"):
            artifact.source_version(archive_bytes(version=expression), tmp_path / "helper.pyz")
    assert not marker.exists()
    source = '__import__("pathlib").Path(' + repr(str(marker)) + ').touch()\n'
    assert artifact.source_version(archive_bytes(source=source), tmp_path / "helper.pyz") == "0.2.0"
    assert not marker.exists()



@pytest.mark.parametrize("pid", [0, 1, -1, True, "../../etc/passwd"])
def test_process_identity_only_accepts_a_positive_numeric_pid(pid):
    with pytest.raises(ValueError, match="process id"):
        storage.process_start(pid)



def test_update_cleanup_is_confined_to_fixed_names_in_a_trusted_runtime_directory(helper, tmp_path):
    root = footprint.ensure_workdir()
    nested = Path(helper.cfg["socket"]).parent
    for name in ("update.result", "update.json", "keep"):
        (nested / name).write_text("keep")
    storage.clear_update(nested, result=True, root=root)
    storage.clear_update(nested, root=root)
    assert [p.name for p in nested.iterdir()] == ["keep"]
    with pytest.raises(FileNotFoundError):
        storage.clear_update(nested, root=root)
    with pytest.raises(ValueError, match="unsafe update directory"):
        storage.clear_update(root.parent, root=root)
    link = root / "link"
    link.symlink_to(nested, target_is_directory=True)
    with pytest.raises(ValueError, match="unsafe update directory"):
        storage.clear_update(link, root=root)
    nested.chmod(0o777)
    with pytest.raises(ValueError, match="untrusted"):
        storage.clear_update(nested, root=root)



@pytest.mark.parametrize("unsafe", ["mode", "owner", "fifo"])
def test_update_refuses_unsafe_locks_before_download(helper, monkeypatch, unsafe):
    _, digest, _ = update_fixture(helper, monkeypatch)
    path = Path(helper.cfg["socket"]).parent / "update.lock"
    if unsafe == "fifo":
        os.mkfifo(path, 0o600)
    else:
        storage.write_private(path, b"keep")
        if unsafe == "mode":
            path.chmod(0o644)
        else:
            os.chown(path, 1000, 1000)
    with pytest.raises(ValueError, match="unsafe helper update lock"):
        updates.update(helper.cfg, helper.path, digest)
    urllib.request.build_opener.assert_not_called()



def test_loaded_archive_descriptor_is_private_and_size_bounded(helper, monkeypatch):
    fd = os.open(helper.path, os.O_RDONLY)
    helper.cfg["_loaded_archive_fd"] = fd
    try:
        assert updates._loaded_bytes(helper.cfg, helper.path) == helper.path.read_bytes()
        helper.path.chmod(0o644)
        with pytest.raises(ValueError, match="unsafe loaded"):
            updates._loaded_bytes(helper.cfg, helper.path)
        helper.path.chmod(0o700)
        monkeypatch.setattr(updates, "MAX_UPDATE", 8)
        with pytest.raises(ValueError, match="size limit"):
            updates._loaded_bytes(helper.cfg, helper.path)
    finally:
        os.close(fd)



def test_manual_update_prepares_then_commits_then_verifies_serving(helper, monkeypatch, capsys):
    data, digest, _ = update_fixture(helper, monkeypatch)
    original = helper.path.read_bytes()
    updates.update(helper.cfg, helper.path, digest.upper())
    assert helper.path.read_bytes() == data
    assert helper.path.with_name("helper.pyz.prev").read_bytes() == original
    calls = updates._send.call_args_list
    assert [call.args[1]["event"] for call in calls] == ["PREPARE", "COMMIT"]
    prepare, commit = (call.args[1] for call in calls)
    assert prepare["nonce"] == commit["nonce"] and prepare["sha256"] == commit["sha256"] == digest
    assert json.loads((helper.path.parent / "policy.json").read_bytes())["sha256"] == digest
    assert helper.cfg["_config_sha256"] == hashlib.sha256(Path(helper.cfg["_config"]).read_bytes()).hexdigest()
    assert updates._stop.call_count == 1
    assert "manual update 0.1.0 -> 0.2.0" in capsys.readouterr().out
    assert not list(footprint.WORK.glob("update-*"))
    args, kwargs = updates.subprocess.Popen.call_args
    assert args[0][:3] == [sys.executable, "-I", "-B"]
    assert kwargs["close_fds"] and len(kwargs["pass_fds"]) == 2
    assert kwargs["env"]["SHAZZZBOT_HELPER_CONFIG_SHA256"] == helper.cfg["_config_sha256"]


@pytest.mark.parametrize("stage", ["ready", "commit", "serving", "baseline"])
def test_failed_update_stops_its_candidate_before_verified_rollback(helper, monkeypatch, capsys, stage):
    _data, digest, _ = update_fixture(helper, monkeypatch)
    original = helper.path.read_bytes()
    receive = updates._receive.side_effect
    count = 0

    def reply(channel):
        nonlocal count
        count += 1
        if stage == "ready" or stage == "serving" and count == 2:
            return {"event": "bad"}
        return receive(channel)
    monkeypatch.setattr(updates._receive, "side_effect", reply)
    if stage == "commit":
        write = installation.commit

        def fail(*args):
            write(*args)
            raise OSError("commit failure")
        monkeypatch.setattr(installation, "commit", fail)
    elif stage == "baseline":
        write = storage.write_private

        def fail(path, data, mode=0o600):
            if path.name == "config.pinned.json":
                raise OSError("baseline failure")
            return write(path, data, mode)
        monkeypatch.setattr(storage, "write_private", fail)
    with pytest.raises((ValueError, OSError)):
        updates.update(helper.cfg, helper.path, digest)
    assert helper.path.read_bytes() == original
    assert hashlib.sha256(original).hexdigest() in footprint.HOOK.read_text()
    assert updates._stop.call_count == 2
    updates._health.assert_called_once()
    captured = capsys.readouterr()
    assert "manual update" not in captured.out and "previous helper health verified" in captured.err
    assert not list(footprint.WORK.glob("update-*"))


def test_rollback_does_not_claim_health_when_the_restored_daemon_fails(helper, monkeypatch, capsys):
    _, digest, _ = update_fixture(helper, monkeypatch)
    updates._receive.side_effect = ValueError("READY failed")
    updates._health.side_effect = ValueError("health failed")
    with pytest.raises(ValueError, match="health failed"):
        updates.update(helper.cfg, helper.path, digest)
    assert "health verified" not in capsys.readouterr().err
    assert updates._stop.call_count == 3


@pytest.mark.parametrize("change", ["digest", "missing-version", "version", "http", "size", "bytes", "syntax", "pid"])
def test_refusals_happen_before_daemon_drain_or_publication(helper, monkeypatch, change):
    data, digest, response = update_fixture(helper, monkeypatch)
    old, hook = helper.path.read_bytes(), footprint.HOOK.read_bytes()
    if change == "digest":
        digest = "0" * 64
    elif change == "missing-version":
        helper.cfg["update_version"] = ""
    elif change == "version":
        helper.cfg["update_version"] = "0.1.0"
    elif change == "http":
        response.geturl = lambda: "http://example.invalid/helper"
    elif change == "size":
        response.read = lambda n: b"x" * (constants.MAX_UPDATE + 1)
    elif change == "bytes":
        response.read = lambda n: b"wrong"
    elif change == "syntax":
        data = archive_bytes(source="invalid Python !")
        digest = hashlib.sha256(data).hexdigest()
        helper.cfg["update_sha256"] = digest
        response.read = lambda n: data
    else:
        monkeypatch.setattr(storage, "process_start", lambda _: "other")
    with pytest.raises((ValueError, SyntaxError)):
        updates.update(helper.cfg, helper.path, digest)
    assert helper.path.read_bytes() == old and footprint.HOOK.read_bytes() == hook
    updates._stop.assert_not_called()
    updates.subprocess.Popen.assert_not_called()


def test_pid_reuse_during_download_is_refused_before_any_signal(helper, monkeypatch):
    _, digest, response = update_fixture(helper, monkeypatch)
    read = response.read

    def swapped(n):
        monkeypatch.setattr(storage, "process_start", lambda _: "other")
        return read(n)
    response.read = swapped
    with pytest.raises(ValueError, match="changed during download"):
        updates.update(helper.cfg, helper.path, digest)
    updates._stop.assert_not_called()


def test_environment_uses_the_immutable_config_digest_after_disk_changes(helper):
    expected = helper.cfg["_config_sha256"]
    storage.write_private(Path(helper.cfg["_config"]), b"changed")
    env = updates.environment(helper.cfg)
    assert env["SHAZZZBOT_HELPER_CONFIG_SHA256"] == expected
    assert set(env) == set(constants.ENV) | {"HOME", "TMPDIR", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                                             "SHAZZZBOT_HELPER_CONFIG_SHA256"}


@pytest.mark.parametrize("raw,exception", [(b"", updates.ParentLost), (b"[]\n", TypeError),
    (b'{}\n{}\n', ValueError), (b'x' * 4097, TimeoutError), (b'{broken}\n', ValueError)])
def test_private_handshake_rejects_disconnected_oversized_or_malformed_frames(raw, exception):
    import socket

    channel, peer = socket.socketpair()
    try:
        peer.sendall(raw)
        peer.close()
        with pytest.raises(exception):
            updates._receive(channel, 1)
    finally:
        channel.close()
        peer.close()


@pytest.mark.parametrize("field", ["nonce", "sha256", "hook_sha256", "old_hook_sha256",
                                  "previous_sha256", "parent_start", "event", "extra"])
def test_candidate_rejects_changed_prepare_bindings_before_ready(helper, monkeypatch, field):
    import socket

    digest = hashlib.sha256(helper.path.read_bytes()).hexdigest()
    cfg = {**helper.cfg, "_loaded_sha256": digest, "update_sha256": digest}
    body = installation.hook_bytes()
    message = {"event": "PREPARE", "nonce": "a" * 64, "sha256": digest,
               "hook_sha256": hashlib.sha256(body).hexdigest(),
               "old_hook_sha256": hashlib.sha256(body).hexdigest(), "previous_sha256": digest,
               "parent": os.getppid(), "parent_start": storage.process_start(os.getppid())}
    message[field] = "changed"
    monkeypatch.setattr(updates, "_receive", Mock(return_value=message))
    ready = Mock()
    monkeypatch.setattr(updates, "_send", ready)
    channel, peer = socket.socketpair()
    fd = channel.detach()
    try:
        with pytest.raises(ValueError):
            updates.prepare(cfg, fd)
        ready.assert_not_called()
        with pytest.raises(OSError):
            os.fstat(fd)
    finally:
        peer.close()


@pytest.mark.parametrize("outcome", ["serve", "parent-before", "parent-after", "wrong-nonce"])
def test_real_candidate_executes_only_from_ram_and_cannot_serve_before_commit(setup, tmp_path, outcome):
    import secrets
    import shutil
    import socket
    import subprocess

    from shazzzbot.helper import hooktrust
    from tests.test_helper_support import repin_config
    from tools import build_helper

    cfg, _key, path, _ = setup
    source = tmp_path / "source"
    shutil.copytree(Path(updates.__file__).parent, source)
    text = (source / "footprint.py").read_text()
    for name, value in (("MNT", footprint.MNT), ("MOUNTINFO", footprint.MOUNTINFO),
                        ("WORK", footprint.WORK), ("HOOK", footprint.HOOK)):
        text = re.sub(r"^" + name + r" = Path\([^\n]*?\)", name + " = Path(" + repr(str(value)) + ")", text,
                      count=1, flags=re.MULTILINE)
    (source / "footprint.py").write_text(text)
    marker = tmp_path / "unraid-marker"
    marker.touch()
    platform = source / "platforms/__init__.py"
    platform.write_text(platform.read_text().replace('Path("/etc/unraid-version")', "Path(" + repr(str(marker)) + ")"))
    with (source / "platforms/unraid.py").open("a") as stream:
        stream.write("\nasync def ensure_flash_safe(accept_flash_share=False):\n    return None\n")
    with (source / "updates.py").open("a") as stream:
        stream.write("\nasync def release(cfg):\n    (footprint.WORK / 'release-waiting').touch()\n"
                     "    os.kill(os.getpid(), signal.SIGSTOP)\n"
                     "    await asyncio.sleep(3600)\n    return VERSION\n")
    runtime = footprint.WORK / "runtime/helper.pyz"
    digest = build_helper.build(runtime, source)
    data = runtime.read_bytes()
    repin_config(cfg, update_sha256=digest, update_version=constants.VERSION,
                 update_url="https://example.invalid/helper", peer_uids=[10001])
    body = footprint.HOOK.read_bytes()
    recovery = footprint.WORK / "recovered"
    script = (b"#!/bin/bash\ncat >" + str(recovery).encode() + b" <<'TRUST'\n" + body + b"TRUST\nexit 23\n")
    storage.write_private(footprint.HOOK, script)
    footprint.record_identity(path.parent, cfg["_install_id"])
    snapshot = installation.capture(cfg, path)
    snapshot["archive"] = path.read_bytes()
    expected_hook = installation.planned(cfg, snapshot, data)
    hook_sha = hashlib.sha256(expected_hook).hexdigest()
    channel, peer = socket.socketpair()
    child = None
    with storage.trusted_open(runtime) as archive:
        env = {**updates.environment(cfg), "SHAZZZBOT_HELPER_ARCHIVE_FD": str(archive),
               "SHAZZZBOT_HELPER_PREPARE_FD": str(peer.fileno())}
        child = subprocess.Popen([sys.executable, "-I", "-B", str(footprint.fd_path(archive)),
                                  "--config", cfg["_config"]], env=env, pass_fds=(archive, peer.fileno()),
                                 close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.PIPE)
    peer.close()
    try:
        nonce = secrets.token_hex(32)
        updates._send(channel, {"event": "PREPARE", "nonce": nonce, "sha256": digest,
            "hook_sha256": hook_sha, "old_hook_sha256": hashlib.sha256(script).hexdigest(),
            "previous_sha256": hashlib.sha256(snapshot["archive"]).hexdigest(),
            "parent": os.getpid(), "parent_start": storage.process_start(os.getpid())})
        binding = updates._binding(nonce, digest, hook_sha, child.pid, storage.process_start(child.pid))
        assert updates._receive(channel, 5) == {"event": "READY", **binding}
        assert not Path(cfg["socket"]).exists() and not (Path(cfg["socket"]).parent / "helper.pid").exists()
        if outcome != "parent-before":
            installation.commit(cfg, path, data, snapshot)
            installation.verify_commit(cfg, snapshot, data)
        if outcome.startswith("parent-"):
            channel.close()
            assert child.wait(timeout=10) == 23
            recorded = hooktrust.parse_hook(recovery.read_bytes(), str(path.parent), str(footprint.HOOK))
            assert recorded["PINS"][0] == (digest if outcome == "parent-after"
                                          else hashlib.sha256(snapshot["archive"]).hexdigest())
            assert not Path(cfg["socket"]).exists()
        elif outcome == "wrong-nonce":
            updates._send(channel, {"event": "COMMIT", **binding, "nonce": "0" * 64})
            assert child.wait(timeout=10) == 1
            assert not Path(cfg["socket"]).exists() and not recovery.exists()
        else:
            updates._send(channel, {"event": "COMMIT", **binding})
            assert updates._receive(channel, 5) == {"event": "SERVING", **binding}
            assert Path(cfg["socket"]).is_socket()
            assert json.loads((Path(cfg["socket"]).parent / "helper.pid").read_bytes())["pid"] == child.pid
            deadline = time.monotonic() + 5
            while not (footprint.WORK / "release-waiting").exists() \
                    or Path(f"/proc/{child.pid}/stat").read_text().rpartition(")")[2].split()[0] != "T":
                assert time.monotonic() < deadline
                time.sleep(0.01)
            pool = str(path.parent)
            assert not os.readlink(f"/proc/{child.pid}/cwd").startswith(pool)
            for entry in Path(f"/proc/{child.pid}/fd").iterdir():
                try:
                    target = os.readlink(entry)
                except FileNotFoundError:
                    continue
                assert not target.startswith(pool), target
            child.send_signal(signal.SIGCONT)
            updates._health(cfg, child, digest, 5)
    finally:
        channel.close()
        if child.poll() is None:
            child.send_signal(signal.SIGCONT)
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
        if child.stderr is not None:
            child.stderr.close()
