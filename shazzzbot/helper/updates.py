from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import select
import signal
import socket
import ssl
import stat
import struct
import subprocess  # fixed isolated Python launcher, never a shell; reviewed 2026-11  # nosec B404
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import files, footprint, hooktrust, installation
from .artifact import source_version
from .auth import canonical
from .constants import ENV, MAX_ACTION_TIMEOUT, MAX_UPDATE, PROTOCOL, VERSION, version_number


def environment(cfg: dict[str, Any]) -> dict[str, str]:
    root = footprint.ensure_workdir()
    return {**ENV, "HOME": str(root), "TMPDIR": str(root),
            "XDG_CACHE_HOME": str(root / "cache"), "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_DATA_HOME": str(root / "data"), "SHAZZZBOT_HELPER_CONFIG_SHA256": cfg["_config_sha256"]}


@contextlib.contextmanager
def deadline(seconds: float):
    def expired(signum: int, frame: object) -> None:
        raise TimeoutError("HTTP total deadline exceeded")

    previous = signal.signal(signal.SIGALRM, expired)
    timer = signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, *timer)
        signal.signal(signal.SIGALRM, previous)


async def release(cfg: dict[str, Any]) -> str:
    installation.guard(cfg)
    installation.policy(cfg, footprint.home(cfg) / "helper.pyz")
    data = _loaded_bytes(cfg, footprint.home(cfg) / "helper.pyz")
    if "_generation" in cfg:
        descriptor = cfg["_generation"]
        hooktrust.trust_archive(data, [descriptor["archive_sha256"]], expected_format=descriptor["archive_format"])
    else:
        trust = hooktrust.parse_hook(installation.hook_bytes(), str(footprint.home(cfg)), str(footprint.HOOK))
        hooktrust.trust_archive(data, trust["PINS"])
    runtime = footprint.ensure_workdir() / "runtime/helper.pyz"
    files.write_private(runtime, data, 0o700)
    with files.trusted_open(runtime) as fd:
        code = "import runpy,sys;sys.path.insert(0,sys.argv[1]);runpy.run_module(sys.argv[2],run_name='__main__')"
        child = await asyncio.create_subprocess_exec(sys.executable, "-I", "-B", "-c", code,
                        str(footprint.fd_path(fd)), "helper.updates", stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                        env=environment(cfg), close_fds=True, pass_fds=(fd,))
        try:
            output, _ = await asyncio.wait_for(child.communicate(cfg["release_url"].encode()), 6)
            if child.returncode or len(output) > 128:
                raise ValueError("release check failed")
            return output.decode().strip()
        finally:
            if child.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    child.kill()
                await asyncio.wait_for(child.wait(), 2)


class HTTPSRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise ValueError("update redirect must use https")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def latest_release(url: str) -> str:
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl.create_default_context()),
                                         HTTPSRedirect())
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                                 "User-Agent": "shazzzbot-helper/" + VERSION})
    with deadline(5), opener.open(request, timeout=5) as response:
        if urllib.parse.urlsplit(response.geturl()).scheme != "https":
            raise ValueError("release reply must use https")
        data = response.read(65537)
    if len(data) > 65536:
        raise ValueError("release reply too large")
    body = json.loads(data)
    version = body.get("tag_name") if isinstance(body, dict) else None
    version = version if isinstance(version, str) else ""
    version_number(version)
    return version.removeprefix("v")


HANDSHAKE_TIMEOUT = 30


class ParentLost(OSError):
    pass


def _send(channel: socket.socket, value: dict, timeout: float = HANDSHAKE_TIMEOUT) -> None:
    channel.settimeout(timeout)
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    if len(raw) > 4096:
        raise ValueError("helper preparation message too large")
    channel.sendall(raw)


def _receive(channel: socket.socket, timeout: float = HANDSHAKE_TIMEOUT, *, first_only: bool = False) -> dict:
    channel.settimeout(timeout)
    end = time.monotonic() + timeout
    raw = bytearray()
    while b"\n" not in raw:
        channel.settimeout(max(0.001, end - time.monotonic()))
        part = channel.recv(4097 - len(raw))
        if not part:
            raise ParentLost("helper preparation peer disconnected")
        raw.extend(part)
        if len(raw) > 4096 or time.monotonic() > end:
            raise TimeoutError("helper preparation timed out")
    if first_only:
        raw = raw.partition(b"\n")[0] + b"\n"
    if not raw.endswith(b"\n") or raw.count(b"\n") != 1:
        raise ValueError("invalid helper preparation message")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise TypeError("invalid helper preparation message")
    return value


def _binding(nonce: str, digest: str, hook: str, pid: int, start: str) -> dict:
    return {"nonce": nonce, "sha256": digest, "hook_sha256": hook, "pid": pid, "start": start}


def prepare(cfg: dict, fd: int) -> None:
    channel = socket.socket(fileno=fd)
    channel.set_inheritable(False)
    try:
        message = _receive(channel)
        body = installation.hook_bytes()
        trust = hooktrust.parse_hook(body, str(footprint.home(cfg)), str(footprint.HOOK))
        digest = cfg["_loaded_sha256"]
        if message.get("parent") != os.getppid():
            raise ParentLost("helper preparation parent changed")
        if set(message) != {"event", "nonce", "sha256", "hook_sha256", "parent", "parent_start", "old_hook_sha256",
                            "previous_sha256"} \
                or message["event"] != "PREPARE" \
                or not isinstance(message["nonce"], str) or re.fullmatch(r"[0-9a-f]{64}", message["nonce"]) is None \
                or message["parent"] != os.getppid() or files.process_start(os.getppid()) != message["parent_start"] \
                or message["old_hook_sha256"] != hashlib.sha256(body).hexdigest() \
                or message["sha256"] != digest or digest != cfg["update_sha256"] \
                or trust["CONFIG_SHA256"] != cfg["_config_sha256"] \
                or message["previous_sha256"] not in trust["PINS"]:
            raise ValueError("helper preparation binding changed")
        old = message["previous_sha256"]
        replacement = hooktrust.replace_hook(body, str(footprint.home(cfg)), str(footprint.HOOK),
                                             list(dict.fromkeys([digest, old])), cfg["_config_sha256"])
        if hashlib.sha256(replacement).hexdigest() != message["hook_sha256"]:
            raise ValueError("helper prepared hook digest changed")
        with footprint.open_home(cfg) as home:
            if not footprint.identity(home)["active"]:
                raise ValueError("helper installation was disabled")
        binding = _binding(message["nonce"], digest, message["hook_sha256"], os.getpid(),
                           files.process_start(os.getpid()))
        _send(channel, {"event": "READY", **binding})
        commit = _receive(channel)
        if commit != {"event": "COMMIT", **binding}:
            raise ValueError("helper commit binding changed")
        cfg["_hook_sha256"] = binding["hook_sha256"]
        installation.guard(cfg)
        cfg["_preparation"] = (channel, binding)
    except (EOFError, TimeoutError, ConnectionError):
        channel.close()
        raise ParentLost("helper preparation parent unavailable") from None
    except BaseException:
        channel.close()
        raise


def serving(cfg: dict) -> None:
    prepared = cfg.pop("_preparation", None)
    if prepared is None:
        return
    channel, binding = prepared
    try:
        installation.guard(cfg)
        _send(channel, {"event": "SERVING", **binding})
    except OSError:
        raise ParentLost("helper preparation parent unavailable") from None
    finally:
        channel.close()


def restart_hook(cfg: dict) -> None:
    body = installation.hook_bytes()
    trust = hooktrust.parse_hook(body, str(footprint.home(cfg)), str(footprint.HOOK))
    if trust["CONFIG_SHA256"] != cfg["_config_sha256"]:
        raise ValueError("helper recovery config digest changed")
    # Fixed hook path, argv list, no shell interpolation; env from the root-only pinned config. reviewed 2026-11
    # bearer:disable python_lang_code_injection
    os.execve("/bin/bash", ["/bin/bash", str(footprint.HOOK)], environment(cfg))  # nosec B606


def _stop(pidfd: int, timeout: float) -> None:
    with contextlib.suppress(ProcessLookupError):
        signal.pidfd_send_signal(pidfd, signal.SIGTERM)
    poller = select.poll()
    poller.register(pidfd, select.POLLIN)
    if not poller.poll(int(timeout * 1000)):
        raise ValueError("helper did not drain; manual recovery required")


HEALTH_PROBE = r"""
import json, socket, struct, sys
fd, pid, digest, protocol = sys.argv[1:]
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
    client.settimeout(2)
    client.connect("/proc/self/fd/" + fd + "/helper.sock")
    actual, uid, _ = struct.unpack("3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if actual != int(pid) or uid != 0:
        raise ValueError("wrong recovered helper peer")
    request = sys.stdin.buffer.read(16385)
    if len(request) > 16384:
        raise ValueError("oversized health request")
    client.sendall(request)
    raw = bytearray()
    while b"\n" not in raw:
        part = client.recv(4097 - len(raw))
        if not part:
            raise ValueError("missing health reply")
        raw.extend(part)
        if len(raw) > 4096:
            raise ValueError("oversized health reply")
    value = json.loads(raw.partition(b"\n")[0])
    if value.get("sha256") != digest or value.get("protocol") != int(protocol):
        raise ValueError("recovered helper health failed")
    print("ok")
"""


def _peer_health(cfg: dict, pid: int, digest: str, request: bytes, timeout: float) -> None:
    permitted = [uid for uid in cfg["peer_uids"] if type(uid) is int and 0 <= uid < 2**32 - 1]
    if not permitted:
        raise ValueError("no allowed peer for recovered helper health")
    with files.trusted_open(Path(cfg["socket"]).parent, directory=True) as fd:
        try:
            # Constant probe source, argv list, no shell; uid, gid and env come from the root-only pinned
            # config. reviewed 2026-11
            # bearer:disable python_lang_os_command_injection
            # nosemgrep: python.django.security.injection.command.subprocess-injection.subprocess-injection
            result = subprocess.run([sys.executable, "-I", "-B", "-c", HEALTH_PROBE, str(fd), str(pid),  # nosec B603
                                     digest, str(PROTOCOL)], input=request, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=timeout, check=False, close_fds=True,
                                    pass_fds=(fd,), user=permitted[0], group=cfg["socket_gid"], extra_groups=[],
                                    env=environment(cfg))
        except subprocess.TimeoutExpired:
            raise TimeoutError("recovered helper health timed out") from None
    if result.returncode or result.stdout != b"ok\n":
        raise ValueError("recovered helper health check failed")


def _health(cfg: dict, child: subprocess.Popen, digest: str, timeout: float = 30) -> None:
    with footprint.open_home(cfg) as home:
        key = footprint.read_at(home, "api.key", 4096).strip()
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if child.poll() is not None:
            raise ValueError("recovered helper exited before readiness")
        try:
            identity = json.loads(files.private_read(Path(cfg["socket"]).parent / "helper.pid"))
            if identity.get("pid") != child.pid or identity.get("start") != files.process_start(child.pid) \
                    or identity.get("path") != str(footprint.home(cfg) / "helper.pyz"):
                raise ValueError("recovered helper process identity changed")
            request = {"action": "hello", "args": {}, "ts": time.time(), "nonce": secrets.token_hex(16),
                       "protocol": PROTOCOL}
            request["sig"] = hmac.new(key, canonical(request), hashlib.sha256).hexdigest()
            if 0 not in cfg["peer_uids"]:
                _peer_health(cfg, child.pid, digest, canonical(request) + b"\n", max(0.001, end - time.monotonic()))
                return
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(min(1, max(0.001, end - time.monotonic())))
                client.connect(cfg["socket"])
                peer, uid, _ = struct.unpack("3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if peer != child.pid or uid != 0:
                    raise ValueError("recovered helper peer identity changed")
                client.sendall(canonical(request) + b"\n")
                reply = _receive(client, min(1, max(0.001, end - time.monotonic())), first_only=True)
                if reply.get("sha256") != digest or reply.get("protocol") != PROTOCOL:
                    raise ValueError("recovered helper health check failed")
                return
        except (FileNotFoundError, ConnectionError, TimeoutError):
            time.sleep(0.05)
    raise ValueError("recovered helper readiness timed out")


def restore_running(cfg: dict, path: Path, snapshot: dict, data: bytes, lock: int) -> None:
    installation.restore(cfg, snapshot, data)
    env = {**environment(cfg), "SHAZZZBOT_HELPER_UPDATE_LOCK_FD": str(lock)}
    # Fixed hook path, argv list, no shell; env from the root-only pinned config. reviewed 2026-11
    child = subprocess.Popen(["/bin/bash", str(footprint.HOOK)], stdin=subprocess.DEVNULL,  # nosec B603
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
                             close_fds=True, pass_fds=(lock,), start_new_session=True)
    handle = os.pidfd_open(child.pid, 0)
    try:
        _health(cfg, child, hashlib.sha256(snapshot["archive"]).hexdigest())
    except BaseException:
        _stop(handle, cfg["action_timeout"] + 30)
        raise
    finally:
        os.close(handle)


def update(cfg: dict[str, Any], path: Path, digest: str) -> None:
    directory = footprint.ensure_socket(cfg["socket_gid"])
    lock = hooktrust.update_lock(str(directory))
    try:
        _update(cfg, path, digest, lock)
    finally:
        os.close(lock)


def _loaded_bytes(cfg: dict[str, Any], path: Path) -> bytes:
    if "_loaded_archive_fd" not in cfg:
        with footprint.open_home(cfg) as home:
            return files.private_read(footprint.fd_path(home) / "helper.pyz", MAX_UPDATE)
    fd = cfg["_loaded_archive_fd"]
    info = os.fstat(fd)
    if info.st_uid != 0 or info.st_mode & 0o077 or not stat.S_ISREG(info.st_mode):
        raise ValueError("unsafe loaded helper archive")
    data = os.pread(fd, MAX_UPDATE + 1, 0)
    if len(data) > MAX_UPDATE:
        raise ValueError("loaded helper archive exceeds its size limit")
    return data


def _clear_staging() -> None:
    with files.trusted_open(footprint.WORK, directory=True) as work:
        try:
            staging = os.open("update", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=work)
        except FileNotFoundError:
            return
        try:
            for name in ("hook", "policy", "identity", "config", "archive"):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=staging)
        finally:
            os.close(staging)
        os.rmdir("update", dir_fd=work)


def _make_staging() -> Path:
    _clear_staging()
    with files.trusted_open(footprint.WORK, directory=True) as work:
        os.mkdir("update", 0o700, dir_fd=work)
    return footprint.WORK / "update"


def _remove_staging(folder: Path | None) -> None:
    if folder is not None:
        failed = sys.exc_info()[0] is not None
        try:
            _clear_staging()
        except (OSError, ValueError) as error:
            if not failed:
                raise
            print(f"update staging cleanup failed ({type(error).__name__})", file=sys.stderr, flush=True)


def _update(cfg: dict, path: Path, digest: str, lock: int) -> None:
    installation.guard(cfg)
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-fA-F]{64}", digest) is None \
            or urllib.parse.urlsplit(cfg["update_url"]).scheme != "https" \
            or not hmac.compare_digest(cfg["update_sha256"], digest.lower()) or not cfg["update_version"]:
        raise ValueError("update requires its VERSION and SHA-256 pinned in config and an HTTPS update_url")
    digest = digest.lower()
    snapshot = installation.capture(cfg, path)
    original = _loaded_bytes(cfg, path)
    hooktrust.trust_archive(original, snapshot["trust"]["PINS"])
    snapshot["archive"] = original
    old = source_version(original, path)
    identity = json.loads(files.private_read(Path(cfg["socket"]).parent / "helper.pid"))
    pid, start = identity.get("pid"), identity.get("start")
    timeout = identity.get("action_timeout", cfg["action_timeout"])
    if type(timeout) is not int or not 1 <= timeout <= MAX_ACTION_TIMEOUT \
            or type(pid) is not int or pid <= 1 or identity.get("path") != str(path) \
            or files.process_start(pid) != start:
        raise ValueError("running helper identity does not match")
    old_handle = os.pidfd_open(pid, 0)
    folder = None
    channel = None
    candidate = None
    candidate_handle = None
    peer = None
    stopped = False
    data = b""
    try:
        folder = _make_staging()
        if files.process_start(pid) != start:
            raise ValueError("running helper changed before download")
        for name, raw in (("hook", snapshot["hook"]), ("policy", json.dumps(snapshot["policy"]).encode()),
                          ("identity", json.dumps(snapshot["identity"]).encode()), ("config", snapshot["config"]),
                          ("archive", original)):
            files.write_private(folder / name, raw)
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl.create_default_context()),
                                             HTTPSRedirect())
        with deadline(30), opener.open(cfg["update_url"], timeout=30) as response:
            if urllib.parse.urlsplit(response.geturl()).scheme != "https":
                raise ValueError("update response must use https")
            data = response.read(MAX_UPDATE + 1)
        if len(data) > MAX_UPDATE or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("update size or SHA-256 mismatch")
        new = source_version(data, path)
        if new != cfg["update_version"] or version_number(new) <= version_number(old):
            raise ValueError("update VERSION must match its pin and be newer")
        hooktrust.trust_archive(data, [digest])
        if files.process_start(pid) != start or installation.hook_bytes() != snapshot["hook"]:
            raise ValueError("running helper changed during download")
        installation.guard(cfg)
        _stop(old_handle, timeout + 30)
        stopped = True
        runtime = footprint.ensure_workdir() / "runtime/helper.pyz"
        files.write_private(runtime, data, 0o700)
        channel, peer = socket.socketpair()
        nonce = secrets.token_hex(32)
        body = installation.planned(cfg, snapshot, data)
        hook_digest = hashlib.sha256(body).hexdigest()
        with files.trusted_open(runtime) as archive:
            env = {**environment(cfg), "SHAZZZBOT_HELPER_ARCHIVE_FD": str(archive),
                   "SHAZZZBOT_HELPER_PREPARE_FD": str(peer.fileno())}
            # Argv list, no shell; the archive is the verified fd and the config path is pinned. reviewed 2026-11
            # bearer:disable python_lang_os_command_injection
            candidate = subprocess.Popen([sys.executable, "-I", "-B", str(footprint.fd_path(archive)),  # nosec B603
                        "--config", cfg["_config"]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, env=env, close_fds=True,
                        pass_fds=(archive, peer.fileno()), start_new_session=True)
        peer.close()
        peer = None
        candidate_handle = os.pidfd_open(candidate.pid, 0)
        candidate_start = files.process_start(candidate.pid)
        _send(channel, {"event": "PREPARE", "nonce": nonce, "sha256": digest, "hook_sha256": hook_digest,
                       "old_hook_sha256": hashlib.sha256(snapshot["hook"]).hexdigest(),
                       "previous_sha256": hashlib.sha256(original).hexdigest(),
                       "parent": os.getpid(), "parent_start": files.process_start(os.getpid())})
        binding = _binding(nonce, digest, hook_digest, candidate.pid, candidate_start)
        if _receive(channel) != {"event": "READY", **binding}:
            raise ValueError("helper READY binding changed")
        installation.commit(cfg, path, data, snapshot)
        installation.verify_commit(cfg, snapshot, data)
        _send(channel, {"event": "COMMIT", **binding})
        if _receive(channel) != {"event": "SERVING", **binding}:
            raise ValueError("helper SERVING binding changed")
        with footprint.open_home(cfg) as home:
            files.write_private(footprint.fd_path(home) / "config.pinned.json", snapshot["config"])
        print(f"manual update {old} -> {new}", flush=True)
    except BaseException:
        if channel is not None:
            channel.close()
            channel = None
        if candidate_handle is not None:
            _stop(candidate_handle, timeout + 30)
        elif candidate is not None:
            candidate.wait(timeout=65)
        if stopped:
            restore_running(cfg, path, snapshot, data, lock)
            print("update failed; previous helper health verified", file=sys.stderr, flush=True)
        raise
    finally:
        if channel is not None:
            channel.close()
        if peer is not None:
            peer.close()
        for handle in (candidate_handle, old_handle):
            if handle is not None:
                os.close(handle)
        _remove_staging(folder)


def main() -> None:
    print(latest_release(sys.stdin.read(4096)), flush=True)


if __name__ == "__main__":
    main()
