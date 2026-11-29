from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from shazzzbot.helper import files, footprint, formats, generation_ready, generations, hooktrust, updates
from tools.setup_files import opened, read_at, read_safe

PUBLIC_START_TIMEOUT = 30
PROVISIONAL_STOP_TIMEOUT = 5
KILL_WAIT = 5
TRIAL_EXIT_GRACE = 1
CUTOVER_IO_GRACE = 15


def action_limit() -> int:
    from shazzzbot.helper.constants import MAX_ACTION_TIMEOUT

    return MAX_ACTION_TIMEOUT


def _generation_trust(home: Path, body: bytes) -> dict | None:
    if not hooktrust.declares_format(body, 2):
        return None
    with footprint.open_home(home) as fd:
        identity = footprint.identity(fd)
    if hashlib.sha256(body).hexdigest() != identity["hook_sha256"]:
        raise ValueError("helper generation launcher changed")
    return hooktrust.parse_hook(body, str(home), str(footprint.HOOK), install_id=identity["install_id"])


def loaded_matches(pid: int, argument: bytes, binary: Path, config: Path, generation: dict | None = None) -> bool:
    match = re.fullmatch(rb"/proc/self/fd/([0-9]{1,7})", argument)
    if match is None:
        return False
    if config != binary.parent / "config.json":
        return False
    if generation is not None:
        pins, version = [generation["archive_sha256"]], generation["archive_format"]
    else:
        body = read_safe(footprint.HOOK)
        trust = _generation_trust(binary.parent, body)
        if trust is not None:
            descriptor = trust["ACTIVE"]
            pins, version = [descriptor["archive_sha256"]], descriptor["archive_format"]
        else:
            if hooktrust.declares_format(body):
                trust = hooktrust.parse_hook(body, str(binary.parent), str(footprint.HOOK))
            else:
                from tools.setup_helper_only import installed_trust

                try:
                    with footprint.open_home(binary.parent) as home:
                        trust = installed_trust(binary.parent, home, body)
                except (OSError, ValueError) as error:
                    raise ValueError("helper trust format could not be verified") from error
            pins, version = trust["PINS"], trust["TRUST_FORMAT"]
    fd = os.open(f"/proc/{pid}/fd/{int(match[1])}", os.O_RDONLY | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if info.st_uid != 0 or info.st_mode & 0o077 or not stat.S_ISREG(info.st_mode):
            return False
        with os.fdopen(os.dup(fd), "rb") as stream:
            data = stream.read(1024**2 + 1)
        if len(data) > 1024**2:
            return False
        try:
            hooktrust.trust_archive(data, pins, expected_format=version)
        except ValueError:
            return False
        return True
    finally:
        os.close(fd)


def command_matches(argv: list[bytes], binary: Path, config: Path, pid: int | None = None,
                    generation: dict | None = None) -> bool:
    if not argv or re.fullmatch(rb"python[0-9.]*", os.path.basename(argv[0])) is None:
        return False
    index = 1
    while index < len(argv) and argv[index] in {b"-I", b"-B", b"-u"}:
        index += 1
    args = [part for part in argv[index:] if part]
    if args and pid is not None and args[1:] == [b"--config", os.fsencode(config)]:
        return loaded_matches(pid, args[0], binary, config, generation)
    return False


def check_unregistered(binary: Path, config: Path, operation: str, generation: dict | None = None) -> int | None:
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or entry.name == str(os.getpid()):
            continue
        try:
            cmd = (entry / "cmdline").read_bytes().split(b"\0")
            root = entry.stat().st_uid == 0
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if entry.name == str(os.getppid()) and os.path.basename(cmd[0]) == b"timeout":
            continue
        if root and (os.fsencode(binary) in cmd or command_matches(cmd, binary, config, int(entry.name), generation)):
            if operation == "signal":
                raise ValueError("helper is running without its trusted pidfile; refusing to signal it")
            if operation == "start":
                raise ValueError("helper is already running without its trusted pidfile")
            return 1
    return None


def launch_config(config: Path, generation: dict | None = None) -> dict:
    try:
        body = read_safe(footprint.HOOK) if generation is None else None
    except FileNotFoundError:
        body = None
    if body is not None:
        trust = _generation_trust(config.parent, body)
        if trust is not None:
            generation = trust["ACTIVE"]
        elif hooktrust.declares_format(body, 1):
            from tools.setup_helper_only import installed_trust

            with footprint.open_home(config.parent) as fd:
                trust = installed_trust(config.parent, fd, body)
                live = hooktrust.read_live_config(fd, footprint.read_at)
                raw = hooktrust.pinned_config(fd, trust["CONFIG_SHA256"], live, footprint.read_at)
            return formats.load(json.loads(raw), "helper config", 1)
    if generation is None:
        raw = read_safe(config, private=True)
    else:
        with footprint.open_home(config.parent) as fd:
            raw = generations.select(fd, generation)[1]
    return formats.load(json.loads(raw), "helper config", 1)


def _process(config: Path, binary: Path, operation: str, *, expected_pid: int | None = None,
             generation: dict | None = None) -> int | None:
    cfg = launch_config(config, generation)
    if not isinstance(cfg.get("socket"), str) or not Path(cfg["socket"]).is_absolute():
        raise ValueError("invalid helper socket identity")
    runtime = Path(cfg["socket"]).parent
    def missing() -> int | None:
        return check_unregistered(binary, config, operation, generation) if expected_pid is None else None

    with ExitStack() as stack:
        try:
            parent = stack.enter_context(opened(runtime, directory=True))
            data, original = read_at(parent, "helper.pid", private=True)
        except FileNotFoundError:
            return missing()
        item = json.loads(data)
        if not isinstance(item, dict):
            raise TypeError("invalid helper pidfile")
        pid, timeout = item.get("pid"), item.get("action_timeout")
        if expected_pid is not None and (pid != expected_pid or item.get("path") != str(binary)):
            raise ValueError("unexpected helper process during startup")
        if type(pid) is not int or not 1 < pid < 2**31 \
                or type(timeout) is not int or not 1 <= timeout <= action_limit():
            raise ValueError("invalid active helper pidfile or drain timeout")
        if operation == "start" and (item.get("path") != str(binary) or not isinstance(item.get("start"), str)
                                      or not item["start"]):
            raise ValueError("helper process identity mismatch")

        def stale() -> int | None:
            if operation == "start":
                current, info = read_at(parent, "helper.pid", private=True)
                if current != data or (info.st_dev, info.st_ino) != (original.st_dev, original.st_ino):
                    raise ValueError("helper pidfile changed before stale removal")
                os.unlink("helper.pid", dir_fd=parent)
            return missing()

        try:
            handle = os.pidfd_open(pid)
        except ProcessLookupError:
            return stale()
        try:
            try:
                info = Path(f"/proc/{pid}").stat()
                start = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19]
                cmd = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            except (FileNotFoundError, ProcessLookupError):
                return stale()
            if start != item.get("start") and operation == "start":
                return stale()
            if info.st_uid != 0 or start != item.get("start") or item.get("path") != str(binary) \
                    or not command_matches(cmd, binary, config, pid, generation):
                raise ValueError("helper process identity mismatch")
            if operation == "start":
                raise ValueError("helper is already running")
            if operation == "signal":
                signal.pidfd_send_signal(handle, signal.SIGTERM)
            return timeout + 30
        finally:
            os.close(handle)


def process(config: Path, binary: Path, operation: str, *, generation: dict | None = None) -> None:
    if (drain := _process(config, binary, operation, generation=generation)) is not None:
        print(drain)


def drain(home: Path) -> None:
    config, binary = home / "config.json", home / "helper.pyz"
    timeout = _process(config, binary, "signal")
    if timeout is None:
        return
    end = time.monotonic() + timeout
    while _process(config, binary, "helper") is not None:
        if time.monotonic() >= end:
            raise ValueError("helper did not drain before cutover")
        time.sleep(0.2)


def cutover_timeout(home: Path, *, was_running: bool, start_now: bool) -> int:
    drain_wait = _process(home / "config.json", home / "helper.pyz", "helper") if was_running else None
    trial_wait = generation_ready.TIMEOUT + 2 * TRIAL_EXIT_GRACE + KILL_WAIT
    start_wait = PUBLIC_START_TIMEOUT + PROVISIONAL_STOP_TIMEOUT + KILL_WAIT if start_now else 0
    return (drain_wait or 0) + trial_wait + start_wait + CUTOVER_IO_GRACE


def _sealed(stack: ExitStack, name: str, data: bytes) -> int:
    fd = os.memfd_create(name, os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    stack.callback(os.close, fd)
    with os.fdopen(os.dup(fd), "wb") as stream:
        stream.write(data)
    os.lseek(fd, 0, os.SEEK_SET)
    fcntl.fcntl(fd, fcntl.F_ADD_SEALS, fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
    return fd


def trial(home: Path, descriptor: dict, install_id: str, timeout: float = generation_ready.TIMEOUT) -> None:
    work = footprint.WORK / "socket"
    with footprint.open_home(home) as fd:
        info = os.fstat(fd)
        if footprint.identity(fd)["install_id"] != install_id:
            raise ValueError("helper trial installation changed")
        archive, config = generations.select(fd, descriptor)
        key = footprint.read_at(fd, "api.key", 4096).strip()
    try:
        with files.trusted_open(work, directory=True):
            pass
    except FileNotFoundError:
        raw = formats.load(json.loads(config), "helper config", 1)
        footprint.ensure_socket(raw.get("socket_gid", 10001))
    with ExitStack() as stack:
        directory = stack.enter_context(files.trusted_open(work, directory=True))
        path = footprint.fd_path(directory) / generation_ready.TRIAL_SOCKET
        if path.exists() or path.is_symlink():
            raise ValueError("helper trial socket is occupied")
        parent = os.getpid()
        handoff = {"parent": parent, "parent_start": files.process_start(parent), "install_id": install_id,
                   "generation": descriptor, "inode": [info.st_dev, info.st_ino]}
        executable = _sealed(stack, "helper-trial", archive)
        binding = _sealed(stack, "helper-trial-binding", json.dumps(handoff).encode())
        cfg = {"_config_sha256": descriptor["config_sha256"]}
        child = subprocess.Popen(
            [sys.executable, "-I", "-B", f"/proc/self/fd/{executable}", "--config", str(home / "config.json"),
             "--trial-fd", str(binding)], env=updates.environment(cfg), pass_fds=(executable, binding),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            start_time = files.process_start(child.pid)
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if child.poll() is not None:
                    raise ValueError("helper exited before trial readiness")
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
                    channel.settimeout(max(0.001, end - time.monotonic()))
                    try:
                        channel.connect(str(path))
                    except (FileNotFoundError, ConnectionRefusedError):
                        time.sleep(0.05)
                        continue
                    generation_ready.probe(channel, child.pid, start_time, descriptor, key,
                                           max(0.001, end - time.monotonic()))
                if child.wait(timeout=max(0.001, end - time.monotonic())) != 0:
                    raise ValueError("helper trial did not exit cleanly")
                return
            raise TimeoutError("helper trial readiness timed out")
        finally:
            if child.poll() is None:
                try:
                    child.wait(timeout=TRIAL_EXIT_GRACE)
                except subprocess.TimeoutExpired:
                    child.terminate()
                    try:
                        child.wait(timeout=TRIAL_EXIT_GRACE)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=KILL_WAIT)


def confirm_generation(home: Path, descriptor: dict, pid: int, start_time: str, timeout: float) -> None:
    with footprint.open_home(home) as fd:
        key = footprint.read_at(fd, "api.key", 4096).strip()
    with files.trusted_open(footprint.WORK / "socket", directory=True) as directory, \
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
        end = time.monotonic() + timeout
        channel.settimeout(timeout)
        channel.connect(str(footprint.fd_path(directory) / "helper.sock"))
        generation_ready.probe(channel, pid, start_time, descriptor, key, max(0.001, end - time.monotonic()))


def start(hook: Path, config: Path, binary: Path, timeout: float = PUBLIC_START_TIMEOUT,
          *, provisional: str | None = None, committed_hook: str | None = None,
          generation: dict | None = None) -> tuple[int, str] | None:
    cfg = launch_config(config)
    drain = cfg.get("action_timeout", 300)
    if type(drain) is not int or not 1 <= drain <= action_limit():
        raise ValueError("invalid helper drain timeout")
    def interrupted(signum: int, frame: object) -> None:
        raise InterruptedError("helper startup interrupted")

    previous = signal.signal(signal.SIGTERM, interrupted)
    child = None
    ready = False
    inherited = os.environ.get("SHAZZZBOT_HELPER_UPDATE_LOCK_FD")
    passed: tuple[int, ...] = ()
    extra = {}
    try:
        if provisional is not None:
            if inherited is None or generation is None:
                raise ValueError("provisional helper startup requires the installer lock and generation")
            extra["SHAZZZBOT_HELPER_PROVISIONAL_SHA256"] = hooktrust.trust_digest(provisional)
            extra["SHAZZZBOT_HELPER_COMMITTED_HOOK_SHA256"] = hooktrust.trust_digest(committed_hook)
        if inherited is not None:
            lock = hooktrust.update_lock(str(Path(cfg["socket"]).parent), inherited)
            os.close(lock)
            body = read_safe(hook)
            if hooktrust.declares_format(body):
                passed = (int(inherited),)
                extra["SHAZZZBOT_HELPER_UPDATE_LOCK_FD"] = inherited
            else:
                from tools.setup_helper_legacy import read_released

                with footprint.open_home(binary.parent) as fd:
                    if read_released(fd, binary.parent, hook, footprint.identity(fd)["install_id"]) != body:
                        raise ValueError("released helper hook changed before startup")
        _process(config, binary, "start")
        child = subprocess.Popen(["/bin/bash", str(hook)],
                                 env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8",
                                      "HOME": "/tmp/shazzzbot-helper", "TMPDIR": "/tmp/shazzzbot-helper",
                                      "XDG_CACHE_HOME": "/tmp/shazzzbot-helper/cache",
                                      "XDG_CONFIG_HOME": "/tmp/shazzzbot-helper/config",
                                      "XDG_DATA_HOME": "/tmp/shazzzbot-helper/data", **extra},
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True, close_fds=True, pass_fds=passed)
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            if child.poll() is not None:
                raise ValueError("helper exited before readiness")
            if _process(config, binary, "helper", expected_pid=child.pid) is None:
                time.sleep(0.1)
                continue
            if generation is not None:
                start_time = files.process_start(child.pid)
                confirm_generation(binary.parent, generation, child.pid, start_time,
                                   max(0.001, until - time.monotonic()))
                ready = True
                return child.pid, start_time
            ready = True
            return
        raise ValueError("helper startup timed out")
    finally:
        signal.signal(signal.SIGTERM, previous)
        if not ready and child is not None and child.poll() is None:
            os.killpg(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=PROVISIONAL_STOP_TIMEOUT if provisional is not None else drain + 30)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=KILL_WAIT)
