import fcntl
import os
import runpy
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from tools import setup_docker_guard as guard

GUARD = Path(__file__).resolve().parents[1] / "tools/setup_docker_guard.py"
SESSION = GUARD.with_name("setup_session.sh")


def _spawn(tmp_path, script, seconds):
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/bash\n" + script)
    docker.chmod(0o755)
    command = 'exec 9>"$1"; flock -n 9 || exit 2; shift; "$@"; exit $?'
    return subprocess.Popen(
        ["bash", "-c", command, "installer", str(tmp_path / "lock"), sys.executable,
         str(GUARD), str(seconds), "docker", "compose", "up"],
        cwd=tmp_path, env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )


def _wait_for(path):
    end = time.monotonic() + 5
    while not path.exists() and time.monotonic() < end:
        time.sleep(0.01)
    assert path.exists()


def test_a_worker_keeps_the_guard_lease_after_the_installer_and_cli_exit(tmp_path):
    with _spawn(tmp_path, '(touch working; until [ -f release ]; do sleep .02; done; touch done) &\nexit 0\n', 10) as p:
        try:
            _wait_for(tmp_path / "working")
            os.killpg(p.pid, signal.SIGKILL)
            assert p.wait(timeout=5) == -signal.SIGKILL
            with (tmp_path / "lock").open("rb") as lease:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                (tmp_path / "release").touch()
                _wait_for(tmp_path / "done")
                result = subprocess.run(["flock", "-w", "2", str(tmp_path / "lock"), "true"],
                                        timeout=5, check=False)
                assert result.returncode == 0
        finally:
            (tmp_path / "release").touch()
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)


def test_a_guard_timeout_ends_the_worker_before_releasing_the_lease(tmp_path):
    with _spawn(tmp_path, '[ ! -e /proc/self/fd/9 ] || exit 65\nsleep 20 &\necho $! > worker\nwait\n', 1) as p:
        assert p.wait(timeout=10) == 124
    worker = int((tmp_path / "worker").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(worker, 0)
    result = subprocess.run(["flock", "-n", str(tmp_path / "lock"), "true"], timeout=5, check=False)
    assert result.returncode == 0


def test_recovery_lock_uses_a_bounded_wait_and_keeps_pending(tmp_path):
    marker = tmp_path / "pending"
    marker.write_text("pending\n")
    command = '''
source "$1"
BACKUP_ROOT="$2"
LOCK_FILE="$2/lock"
dry() { return 1; }
fs() { :; }
say() { printf '%s\\n' "$*"; }
die() { say "$*"; exit 3; }
flock() { [ "$*" = "-w 120 9" ] && command flock -w 0.1 9; }
take_lock
'''
    with (tmp_path / "lock").open("wb") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = subprocess.run(["bash", "-c", command, "replay", str(SESSION), str(tmp_path)], timeout=5,
                                check=False, capture_output=True, text=True)
    assert result.returncode == 3 and "An earlier setup run is still working. Retry later." in result.stdout
    assert marker.read_text() == "pending\n"


def test_children_are_found_by_parent_id_without_the_children_file(tmp_path):
    for pid, stat_line in {"10": "10 (a) b) S 7 1", "11": "11 (docker) S 8 1", "12": "12 (x) S 7 1",
                           "13": "garbage"}.items():
        (tmp_path / pid).mkdir()
        (tmp_path / pid / "stat").write_text(stat_line)
    (tmp_path / "15").mkdir()
    (tmp_path / "15" / "stat").write_bytes(b"15 (\xff\xfe) S 7 1")
    (tmp_path / "self").mkdir()
    (tmp_path / "14").mkdir()
    assert sorted(guard._children(7, tmp_path)) == [10, 12, 15]


@pytest.fixture
def supervisor(monkeypatch):
    sent = Mock()
    kernel = SimpleNamespace(
        fstat=Mock(return_value=SimpleNamespace(st_mode=stat.S_IFREG | 0o600)),
        getpgrp=Mock(return_value=10), getpid=lambda: 10, setsid=Mock(),
        P_PID=os.P_PID, WEXITED=os.WEXITED, WNOWAIT=os.WNOWAIT, WNOHANG=os.WNOHANG,
        waitid=Mock(return_value=object()), waitpid=Mock(side_effect=ChildProcessError),
        killpg=sent.group, kill=sent.worker,
    )
    handlers = Mock()
    clock = SimpleNamespace(monotonic=Mock(side_effect=[0]), sleep=Mock())
    child = SimpleNamespace(pid=20, wait=Mock(return_value=0))
    spawn = Mock(return_value=child)
    adopt = Mock()
    children = Mock(return_value=[child.pid])
    monkeypatch.setattr(guard, "os", kernel)
    monkeypatch.setattr(guard, "signal", SimpleNamespace(
        SIGTERM=signal.SIGTERM, SIGINT=signal.SIGINT, SIGKILL=signal.SIGKILL, signal=handlers,
    ))
    monkeypatch.setattr(guard, "time", clock)
    monkeypatch.setattr(guard, "subprocess", SimpleNamespace(Popen=spawn))
    monkeypatch.setattr(guard, "_adopt_children", adopt)
    monkeypatch.setattr(guard, "_children", children)
    return SimpleNamespace(kernel=kernel, handlers=handlers, clock=clock, child=child,
                           spawn=spawn, adopt=adopt, children=children, sent=sent)


@pytest.mark.parametrize("result", [0, -1])
def test_guard_adopts_workers_or_reports_the_kernel_error(monkeypatch, result):
    prctl = Mock(return_value=result)
    libc = Mock(return_value=SimpleNamespace(prctl=prctl))
    monkeypatch.setattr(guard, "ctypes", SimpleNamespace(CDLL=libc, get_errno=lambda: 22))
    if result:
        with pytest.raises(OSError, match="cannot guard Docker workers") as refused:
            guard._adopt_children()
        assert refused.value.errno == 22
    else:
        assert guard._adopt_children() is None
    libc.assert_called_once_with(None, use_errno=True)
    prctl.assert_called_once_with(36, 1, 0, 0, 0)


@pytest.mark.parametrize(("argv", "seconds", "mode", "message"), [
    ([], 1, stat.S_IFREG, "invalid Docker guard invocation"),
    (["docker"], 0, stat.S_IFREG, "invalid Docker guard invocation"),
    (["docker"], 86401, stat.S_IFREG, "invalid Docker guard invocation"),
    (["docker"], 1, stat.S_IFIFO, "invalid Docker guard invocation"),
    (["other"], 1, stat.S_IFREG, "Docker guard accepts only Docker commands"),
    (["nice", "-n", "19", "ionice", "-c3", "other"], 1, stat.S_IFREG,
     "Docker guard accepts only Docker commands"),
])
def test_guard_rejects_invalid_lock_or_invocation_before_spawning(supervisor, argv, seconds, mode, message):
    supervisor.kernel.fstat.return_value.st_mode = mode
    with pytest.raises(ValueError) as refused:
        guard.supervise(argv, seconds)
    assert str(refused.value) == message
    if argv and 1 <= seconds <= 86400:
        supervisor.kernel.fstat.assert_called_once_with(9)
    supervisor.adopt.assert_not_called()
    supervisor.spawn.assert_not_called()
    assert supervisor.sent.mock_calls == []


@pytest.mark.parametrize(("status", "expected", "priority"), [(0, 0, False), (7, 7, True), (-15, 143, False)])
def test_guard_propagates_child_exit_status(supervisor, capsys, status, expected, priority):
    argv = ["docker", "compose", "up"]
    supervisor.child.wait.return_value = status
    if priority:
        argv = ["nice", "-n", "19", "ionice", "-c3", *argv]
        supervisor.kernel.getpgrp.return_value = 9
    assert guard.main(["1", *argv]) == expected
    assert capsys.readouterr() == ("", "")
    assert supervisor.kernel.setsid.call_count == int(priority)
    supervisor.adopt.assert_called_once_with()
    supervisor.spawn.assert_called_once_with(argv, start_new_session=True, close_fds=True)
    supervisor.kernel.waitid.assert_called_once_with(os.P_PID, 20, os.WEXITED | os.WNOWAIT | os.WNOHANG)
    supervisor.child.wait.assert_called_once_with()
    supervisor.kernel.waitpid.assert_called_once_with(-1, os.WNOHANG)
    supervisor.clock.sleep.assert_not_called()
    assert supervisor.sent.mock_calls == []


@pytest.mark.parametrize("interrupted", [False, True], ids=["deadline", "signal"])
def test_guard_escalates_after_grace_and_kills_only_live_workers(supervisor, interrupted):
    supervisor.children.side_effect = [[20, 30], [20, 30], [20, 30, 31], [20]]
    supervisor.kernel.waitid.side_effect = [None, object(), object(), object()]
    supervisor.kernel.waitpid.side_effect = [(0, 0), (0, 0), (0, 0), (31, 0), ChildProcessError]
    term_at = 0 if interrupted else 1
    deadline = term_at + 5
    ticks = iter([0, term_at, deadline - 0.01, deadline])

    def monotonic():
        now = next(ticks)
        if now == deadline:
            assert supervisor.sent.mock_calls == [call.group(20, signal.SIGTERM)]
        return now

    supervisor.clock.monotonic.side_effect = monotonic
    if interrupted:
        def spawn(*_args, **_kwargs):
            handlers = dict(entry.args for entry in supervisor.handlers.call_args_list)
            handlers[signal.SIGINT](signal.SIGINT, None)
            return supervisor.child

        supervisor.spawn.side_effect = spawn
        supervisor.sent.group.side_effect = [None, ProcessLookupError]
    assert guard.supervise(["docker"], 1) == 124
    assert [entry.args[0] for entry in supervisor.handlers.call_args_list] == [signal.SIGTERM, signal.SIGINT]
    assert supervisor.sent.mock_calls == [
        call.group(20, signal.SIGTERM), call.group(20, signal.SIGKILL), call.worker(30, signal.SIGKILL),
    ]
    assert supervisor.kernel.waitpid.call_args_list == [
        call(30, os.WNOHANG), call(30, os.WNOHANG), call(30, os.WNOHANG),
        call(31, os.WNOHANG), call(-1, os.WNOHANG),
    ]
    supervisor.child.wait.assert_called_once_with()
    assert supervisor.clock.sleep.call_args_list == [call(0.05)] * 3


def test_guard_does_not_signal_a_reaped_leaders_group(supervisor):
    supervisor.children.side_effect = [[20], [30], [30], []]
    supervisor.kernel.waitpid.side_effect = [(0, 0), (0, 0), (0, 0), (0, 0), (0, 0), ChildProcessError]
    supervisor.clock.monotonic.side_effect = [0, 0, 1, 6]
    assert guard.supervise(["docker"], 1) == 124
    assert supervisor.kernel.waitid.call_count == 1
    supervisor.child.wait.assert_called_once_with()
    assert supervisor.sent.mock_calls == [call.worker(30, signal.SIGKILL)]
    assert supervisor.clock.sleep.call_args_list == [call(0.05)] * 3


def test_guard_main_reports_an_unavailable_lock_without_details(supervisor, capsys):
    supervisor.kernel.fstat.side_effect = OSError("private detail")
    assert guard.main(["1", "docker"]) == 1
    supervisor.kernel.fstat.assert_called_once_with(9)
    supervisor.spawn.assert_not_called()
    assert capsys.readouterr() == ("", "Docker operation guard failed\n")


@pytest.mark.parametrize("args", [[], ["bad", "docker"]])
def test_guard_module_entry_exits_one_on_bad_arguments(monkeypatch, capsys, args):
    monkeypatch.setattr(sys, "argv", [str(GUARD), *args])
    with pytest.raises(SystemExit) as refused:
        runpy.run_path(str(GUARD), run_name="__main__")
    assert refused.value.code == 1
    assert capsys.readouterr() == ("", "Docker operation guard failed\n")
