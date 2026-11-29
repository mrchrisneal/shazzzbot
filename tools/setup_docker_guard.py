from __future__ import annotations

import ctypes
import os
import signal
import stat
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

_SUBREAPER = 36
_GRACE = 5


def _adopt_children() -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_SUBREAPER, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "cannot guard Docker workers")


def _children(pid: int, proc: Path = Path("/proc")) -> list[int]:
    # Scans parent IDs: Unraid kernels lack /proc/<pid>/task/<pid>/children.
    found = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_bytes().rsplit(b")", 1)[1].split()
        except (OSError, IndexError):
            continue
        if len(fields) > 1 and fields[1] == str(pid).encode():
            found.append(int(entry.name))
    return found


def supervise(argv: list[str], seconds: int) -> int:
    if not argv or not 1 <= seconds <= 86400 or not stat.S_ISREG(os.fstat(9).st_mode):
        raise ValueError("invalid Docker guard invocation")
    command = argv if argv[0] == "docker" else argv[5:] if argv[:5] == ["nice", "-n", "19", "ionice", "-c3"] else []
    if not command or command[0] != "docker":
        raise ValueError("Docker guard accepts only Docker commands")
    if os.getpgrp() != os.getpid():
        os.setsid()
    _adopt_children()
    stopped = False

    def stop(_signum: int, _frame: object) -> None:
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    pid = os.getpid()
    child = subprocess.Popen(argv, start_new_session=True, close_fds=True)
    deadline = time.monotonic() + seconds
    sent_term = False
    rc: int | None = None

    while True:
        # Keep the leader unreaped so the process group ID cannot be reused during termination.
        state = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) if rc is None else None
        workers = [worker for worker in _children(pid) if worker != child.pid]
        live = [worker for worker in workers if os.waitpid(worker, os.WNOHANG)[0] == 0]
        if rc is None and state is not None and not workers:
            rc = child.wait()
        if rc is not None:
            try:
                os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return 124 if sent_term else 128 - rc if rc < 0 else rc
        now = time.monotonic()
        if not sent_term and (stopped or now >= deadline):
            if rc is None:
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGTERM)
            sent_term = True
            deadline = now + _GRACE
        if sent_term and now >= deadline:
            if rc is None:
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
            for worker in live:
                with suppress(ProcessLookupError):
                    os.kill(worker, signal.SIGKILL)
        time.sleep(0.05)


def main(argv: list[str]) -> int:
    try:
        return supervise(argv[1:], int(argv[0]))
    except (OSError, ValueError, IndexError):
        print("Docker operation guard failed", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
