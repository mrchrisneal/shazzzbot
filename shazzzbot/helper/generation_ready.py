from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import signal
import socket
import stat
import struct
import time

from . import auth, files, footprint, updates
from .constants import PROTOCOL

TRIAL_SOCKET = "trial.sock"
ACTION = "generation-ready"
TIMEOUT = 15


def peer(channel: socket.socket, pid: int, start: str) -> None:
    other, uid, _ = struct.unpack("3i", channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != 0 or other != pid or files.process_start(pid) != start:
        raise ValueError("helper readiness peer changed")


def reply(descriptor: dict) -> dict:
    return {"generation": descriptor["id"], "sha256": descriptor["archive_sha256"],
            "config_sha256": descriptor["config_sha256"], "protocol": PROTOCOL}


def probe(channel: socket.socket, pid: int, start: str, descriptor: dict, key: bytes, timeout: float) -> None:
    end = time.monotonic() + timeout
    peer(channel, pid, start)
    request: dict[str, object] = {"action": ACTION, "args": {}, "ts": time.time(),
                                  "nonce": secrets.token_hex(16), "protocol": PROTOCOL}
    request["sig"] = hmac.new(key, auth.canonical(request), hashlib.sha256).hexdigest()
    updates._send(channel, request, max(0.001, end - time.monotonic()))
    if updates._receive(channel, max(0.001, end - time.monotonic())) != reply(descriptor):
        raise ValueError("helper readiness generation changed")


def serve_trial(descriptor: dict, key: bytes, parent: int, start: str) -> None:
    if os.geteuid() != 0 or parent != os.getppid() or files.process_start(parent) != start:
        raise ValueError("helper trial parent changed")
    verifier = auth.Verifier(key)
    def interrupt(_signum: int, _frame: object) -> None:
        raise InterruptedError("helper trial interrupted")

    with files.trusted_open(footprint.WORK / "socket", directory=True) as directory, \
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        if stat.S_IMODE(os.fstat(directory).st_mode) != 0o750:
            raise ValueError("unsafe helper trial directory")
        path = footprint.fd_path(directory) / TRIAL_SOCKET
        mask = os.umask(0o177)
        previous = signal.signal(signal.SIGTERM, interrupt)
        owned: tuple[int, int] | None = None
        try:
            server.bind(str(path))
            identity = path.lstat()
            owned = identity.st_dev, identity.st_ino
            server.listen(1)
            server.settimeout(TIMEOUT)
            client, _ = server.accept()
            with client:
                peer(client, parent, start)
                raw = auth.canonical(updates._receive(client, TIMEOUT)) + b"\n"
                if verifier.verify(raw) != (ACTION, {}):
                    raise ValueError("invalid helper trial request")
                updates._send(client, reply(descriptor))
        finally:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            try:
                if owned is not None:
                    try:
                        info = path.lstat()
                    except FileNotFoundError:
                        pass
                    else:
                        if (info.st_dev, info.st_ino) == owned:
                            path.unlink()
            finally:
                signal.signal(signal.SIGTERM, previous)
                os.umask(mask)
