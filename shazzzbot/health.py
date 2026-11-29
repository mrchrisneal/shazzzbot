"""Container healthcheck. Each loop writes the time it must beat again by; `python -m shazzzbot.health` checks it."""
import logging
import math
import os
import stat
import sys
import time
from contextlib import ExitStack, suppress
from pathlib import Path

from . import stateio, upgradegate

API_LIMIT = 128
log = logging.getLogger("shazzzbot")


def _lifetime(every: float) -> float:
    return 3 * every + 30


def _path() -> str:
    return os.environ.get("HEARTBEAT", "/data/heartbeat")


def beat(every: float, *, trial: bool = False) -> None:
    path = _path() + (".trial" if trial else "")
    tmp = path + ".tmp"
    deadline = str(time.time() + _lifetime(every))
    if trial or os.environ.get(upgradegate.ENV):
        pid = os.getpid()
        deadline = f"{pid} {_process_start(pid).decode()} {deadline}"
    with open(tmp, "w") as f:
        f.write(deadline)
    os.replace(tmp, path)


def ok(*, trial: bool = False) -> bool:
    try:
        with open(_path() + (".trial" if trial else "")) as f:
            raw = f.read(API_LIMIT + 1)
        if len(raw) > API_LIMIT:
            return False
        if trial or os.environ.get(upgradegate.ENV):
            pid, start, raw = raw.split(" ")
            if not pid.isdecimal() or _process_start(int(pid)) != start.encode():
                return False
        return time.time() < float(raw)
    except (OSError, ValueError, OverflowError):
        return False


def _admission_dir() -> Path:
    return Path(os.path.dirname(_path())) / "shazzzbot-api"


def _directory(directory: Path) -> os.stat_result:
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("untrusted admission directory")
    return info


def _process_start(pid: int) -> bytes:
    if type(pid) is not int or pid < 1:
        raise ValueError("invalid admission pid")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        proc = os.open("/proc", flags)
        stack.callback(os.close, proc)
        process = os.open(str(pid), flags, dir_fd=proc)
        stack.callback(os.close, process)
        fd = os.open("stat", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=process)
        with os.fdopen(fd, "rb") as stream:
            raw = stream.read(4097)
    fields = raw.rpartition(b")")[2].split()
    if len(raw) > 4096 or len(fields) <= 19 or fields[0] in {b"Z", b"X", b"x"} or not fields[19].isdigit():
        raise ValueError("invalid admission process")
    with open("/proc/sys/kernel/random/boot_id", "rb") as stream:
        boot = stream.read(38).strip()
    if len(boot) != 36:
        raise ValueError("invalid admission boot identity")
    return boot + b":" + fields[19]


def publish_api_admission(deadline: float | None, every: float = 0) -> None:
    marker = _admission_dir() / "admitted"
    now = time.monotonic()
    try:
        if deadline is None or not math.isfinite(deadline) or deadline <= now:
            _directory(marker.parent)
            marker.unlink(missing_ok=True)
            return
        marker.parent.mkdir(mode=0o700, exist_ok=True)
        _directory(marker.parent)
        pid = os.getpid()
        expiry = float(min(deadline, now + _lifetime(every)))
        data = b" ".join((str(pid).encode(), _process_start(pid), repr(expiry).encode()))
        stateio.write(str(marker), data, API_LIMIT, ".admission-")
    except FileNotFoundError:
        if deadline is not None:
            log.warning("API admission marker unavailable")
    except (OSError, ValueError):
        with suppress(OSError, ValueError):
            _directory(marker.parent)
            marker.unlink(missing_ok=True)
        log.warning("API admission marker unavailable")


def api_admitted() -> bool:
    marker = _admission_dir() / "admitted"
    try:
        directory = _directory(marker.parent)
        before = marker.lstat()
        if before.st_nlink != 1:
            return False
        raw = stateio.read(str(marker), API_LIMIT)
        if raw is None:
            return False
        pid, start, expires = raw.split(b" ")
        expiry = float(expires)
        if (not pid.isdigit() or pid.startswith(b"0") or not math.isfinite(expiry)
                or expires != repr(expiry).encode() or _process_start(int(pid)) != start):
            return False
        after = marker.lstat()
        current = _directory(marker.parent)
        return ((before.st_dev, before.st_ino, before.st_ctime_ns) == (after.st_dev, after.st_ino, after.st_ctime_ns)
                and (directory.st_dev, directory.st_ino) == (current.st_dev, current.st_ino)
                and time.monotonic() < expiry)
    except (OSError, ValueError):
        return False


if __name__ == "__main__":
    sys.exit(0 if ok() else 1)
