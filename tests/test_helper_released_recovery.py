import hashlib
import json
import shutil
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.test_helper_released_generations import (
    BOOT_ROW,
    _released_helper_snapshot,
    _replay_setup,
    _row,
    _scheduled_install,
)
from tests.test_helper_support import hook_bytes, released, write_generation_identity
from tools import setup_files, setup_helper_transaction, setup_transaction

__all__ = ["released"]

CUT_EXIT = 73
RECOVER = r'''
RECOVER=1 UNATTENDED=0
trace() { printf '%s\n' "$*" >> "$WORK_ROOT/trace"; }
interactive() { return 0; }
confirm() {
  trace prompt
  [ "$ANSWER" != trap ] || exit 96
  [ "$ANSWER" = y ]
}
start_helper() {
  trace start
  if [ -n "$START_CONFIG" ]; then
    cmp "$START_CONFIG" "$HELPER_DIR/config.json" && cmp "$START_HOOK" "$HOOK_DIR/script" || return 1
  fi
  touch "$WORK_ROOT/started"
}
stop_helper() { trace stop; rm -f -- "$WORK_ROOT/started"; }
helper_running() { [ -f "$WORK_ROOT/started" ]; }
helper_transaction() {
  trace "$1"
  case "$CUT:$1" in
    before-approval:save-recovery|before-commit:commit)
      trace "cut $CUT"
      exit 73 ;;
  esac
  [ "$TRAP_RESTORE:$1" != 1:restore-apply ] || exit 97
  "$PYTHON" -I -B "$DRIVER" transaction "$@" || return $?
  case "$CUT:$1" in
    after-approval:save-recovery|after-restore:restore-apply)
      trace "cut $CUT"
      exit 73 ;;
  esac
}
'''


@dataclass(frozen=True)
class InterruptedHelper:
    base: Path
    home: Path
    hook: Path
    snapshot: Path

    @property
    def schedule(self):
        return self.hook.parents[2] / "schedule.json"

    @property
    def pending(self):
        return self.snapshot.parent / "pending"

    @property
    def plan(self):
        return self.snapshot / "restore-helper-only.json"

    @property
    def config(self):
        return self.home / "config.json"

    def trace(self):
        return (self.base / "work/trace").read_text().splitlines()

    def state(self):
        result = {}
        paths = [self.hook, self.schedule, *self.home.rglob("*")]
        for path in paths:
            if path.is_file():
                info = path.stat()
                result[path] = path.read_bytes(), stat.S_IMODE(info.st_mode), info.st_ino, info.st_mtime_ns
        return result


@pytest.fixture
def interrupted_helper(released, tmp_path, monkeypatch):
    home, hook = _scheduled_install(released, tmp_path, monkeypatch, row=_row(tmp_path, BOOT_ROW))
    snapshot = _released_helper_snapshot(home, hook, monkeypatch)
    (tmp_path / "work/socket").mkdir(parents=True)
    manifest = setup_transaction.manifest(snapshot)
    manifest["schedule"] = str(hook.parents[2])
    setup_transaction.save(snapshot, manifest)
    return InterruptedHelper(tmp_path, home, hook, snapshot)


def _recover(install, monkeypatch, *, answer="trap", cut="", trap_restore=False, verify_start=False):
    with monkeypatch.context() as patch:
        patch.setenv("ANSWER", answer)
        patch.setenv("CUT", cut)
        patch.setenv("TRAP_RESTORE", str(int(trap_restore)))
        patch.setenv("START_CONFIG", str(install.base / "prior-config") if verify_start else "")
        patch.setenv("START_HOOK", str(install.base / "prior-hook") if verify_start else "")
        return _replay_setup(install.base, None, install.home, install.hook, install.snapshot,
                             committed=False, extra=RECOVER)


def _replace_config(install):
    previous = install.config.read_bytes()
    updated = {**json.loads(previous), "log_level": "debug"}
    setup_transaction.replace(install.snapshot, "helper", "config.json", json.dumps(updated).encode())
    return previous


def _native_schedule(hook):
    return {str(hook): {"frequency": "boot", "script": str(hook), "id": "scheduleshazzzbot-helper", "custom": ""},
            "/other/script": {"frequency": "daily", "script": "/other/script"}}


def _assert_complete(result, install):
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Helper recovery complete." in result.stdout
    assert not install.pending.exists()


def _assert_stopped(result, install):
    _assert_complete(result, install)
    assert "The helper will be restored but not started: its startup schedule entry is off or changed." in result.stdout
    assert "prompt" not in install.trace()
    assert "start" not in install.trace()


def test_recover_restores_a_tracked_public_schedule_without_starting(interrupted_helper, monkeypatch):
    install = interrupted_helper
    previous = install.schedule.read_bytes()
    install.schedule.chmod(0o644)
    replacement = {"shazzzbot-helper": {"frequency": "daily", "script": str(install.hook)}}
    setup_transaction.replace(install.snapshot, "schedule", "schedule.json", json.dumps(replacement).encode())
    assert stat.S_IMODE(install.schedule.stat().st_mode) == 0o600

    result = _recover(install, monkeypatch)

    _assert_stopped(result, install)
    assert install.schedule.read_bytes() == previous
    assert stat.S_IMODE(install.schedule.stat().st_mode) == 0o644
    assert install.trace().count("restore-apply") == 1


def test_flat_helper_recovery_resumes_with_a_native_schedule(interrupted_helper, monkeypatch):
    install = interrupted_helper
    config = install.config.read_bytes()
    archive = install.home / "helper.pyz"
    with zipfile.ZipFile(archive, "a") as binary:
        binary.writestr("TRUST_FORMAT", "1\n")
    body = hook_bytes(install.home, install.hook, config, [hashlib.sha256(archive.read_bytes()).hexdigest()])
    write_generation_identity(install.home, install.hook, body, active=True)
    setup_files.write_safe(install.home / "config.pinned.json", config)
    schedule = json.dumps(_native_schedule(install.hook)).encode()
    setup_files.write_safe(install.schedule, schedule)
    digest = setup_transaction.save_restore_plan(install.snapshot, None, install.home, "helper-only")
    setup_helper_transaction.recovery(install.snapshot, ["1", "1", "0", digest])

    result = _recover(install, monkeypatch, trap_restore=True)

    _assert_complete(result, install)
    assert install.trace().count("start") == 1
    assert "prompt" not in install.trace()
    assert install.schedule.read_bytes() == schedule
    assert setup_helper_transaction.recovery(install.snapshot) == ["1", "1", "0", f"done:{digest}"]


@pytest.mark.parametrize("durable", [False, True], ids=["plan-only", "approved"])
def test_legacy_helper_retries_after_approval_save(interrupted_helper, monkeypatch, durable):
    install = interrupted_helper
    prior = _replace_config(install)
    live = install.config.read_bytes()
    cut = "after-approval" if durable else "before-approval"

    interrupted = _recover(install, monkeypatch, answer="y", cut=cut)

    assert interrupted.returncode == CUT_EXIT, interrupted.stdout + interrupted.stderr
    assert install.trace()[-1] == f"cut {cut}"
    assert install.config.read_bytes() == live and live != prior
    assert install.pending.is_file()
    assert "restore-apply" not in install.trace() and "start" not in install.trace()
    plan = install.plan.read_bytes()
    digest = setup_transaction.digest(plan)
    state = setup_helper_transaction.recovery(install.snapshot)
    assert state == (["1", "1", "0", digest] if durable else None)

    result = _recover(install, monkeypatch, answer="trap" if durable else "y")

    _assert_complete(result, install)
    assert install.trace().count("prompt") == (1 if durable else 2)
    assert install.trace().count("restore-apply") == install.trace().count("start") == 1
    assert install.config.read_bytes() == prior
    assert install.plan.read_bytes() == plan
    assert setup_helper_transaction.recovery(install.snapshot) == ["1", "1", "0", f"done:{digest}"]


def test_legacy_helper_retries_after_restore_apply(interrupted_helper, monkeypatch):
    install = interrupted_helper
    prior = _replace_config(install)

    interrupted = _recover(install, monkeypatch, answer="y", cut="after-restore")

    assert interrupted.returncode == CUT_EXIT, interrupted.stdout + interrupted.stderr
    assert install.trace()[-2:] == ["restore-apply", "cut after-restore"]
    assert "start" not in install.trace()
    assert install.pending.is_file() and install.config.read_bytes() == prior
    digest = setup_transaction.digest(install.plan.read_bytes())
    assert setup_helper_transaction.recovery(install.snapshot) == ["1", "1", "0", digest]

    result = _recover(install, monkeypatch, trap_restore=True)

    _assert_complete(result, install)
    assert install.trace().count("prompt") == 1
    assert install.trace().count("restore-apply") == install.trace().count("start") == 1
    assert install.config.read_bytes() == prior
    assert setup_helper_transaction.recovery(install.snapshot) == ["1", "1", "0", f"done:{digest}"]


def test_legacy_helper_retries_before_pending_commit(interrupted_helper, monkeypatch):
    install = interrupted_helper
    prior = _replace_config(install)

    interrupted = _recover(install, monkeypatch, answer="y", cut="before-commit")

    assert interrupted.returncode == CUT_EXIT, interrupted.stdout + interrupted.stderr
    assert install.trace()[-2:] == ["commit", "cut before-commit"]
    assert install.pending.is_file() and install.config.read_bytes() == prior
    digest = setup_transaction.digest(install.plan.read_bytes())
    assert setup_helper_transaction.recovery(install.snapshot) == ["1", "1", "0", f"done:{digest}"]
    first = install.trace()
    restored = install.config.stat()

    result = _recover(install, monkeypatch, trap_restore=True)

    _assert_complete(result, install)
    retry = install.trace()[len(first):]
    assert "restore-verify" in retry
    assert retry[-1] == "commit"
    assert not {"prompt", "restore-apply", "start", "stop"}.intersection(retry)
    assert install.config.stat().st_ino == restored.st_ino


def test_legacy_helper_recovery_preserves_a_native_schedule_rekey(interrupted_helper, monkeypatch):
    install = interrupted_helper
    prior = _replace_config(install)
    setup_transaction.watch(install.snapshot, "schedule", "schedule.json")
    native = json.dumps(_native_schedule(install.hook), indent=2).encode() + b"\n"
    setup_files.write_safe(install.schedule, native)
    before = install.schedule.stat()

    result = _recover(install, monkeypatch)

    _assert_stopped(result, install)
    assert install.schedule.read_bytes() == native
    assert install.schedule.stat().st_ino == before.st_ino
    assert install.config.read_bytes() == prior
    assert install.trace().count("restore-apply") == 1


def test_legacy_helper_recovers_a_partially_replaced_predecessor(interrupted_helper, monkeypatch):
    install = interrupted_helper
    config = _replace_config(install)
    hook = install.hook.read_bytes()
    archive = install.home / "helper.pyz"
    original_archive = archive.read_bytes()
    setup_transaction.replace(install.snapshot, "hook", "script", b"#!/bin/bash\nexit 1\n",
                              expected_hook=setup_transaction.digest(hook))
    (install.base / "prior-config").write_bytes(config)
    (install.base / "prior-hook").write_bytes(hook)

    result = _recover(install, monkeypatch, answer="y", verify_start=True)

    _assert_complete(result, install)
    assert install.config.read_bytes() == config and install.hook.read_bytes() == hook
    assert archive.read_bytes() == original_archive
    log = install.trace()
    restored = log.index("restore-apply")
    assert log.count("prompt") == log.count("restore-apply") == log.count("start") == 1
    assert log.index("prompt") < restored < log.index("start")
    assert "legacy-helper-recovery" in log[restored + 1:log.index("start")]


@pytest.mark.parametrize(("fault", "message"), [
    ("corrupt-archive", "ValueError: backup verification failed"),
    ("absent-key", "FileNotFoundError: helper/api.key"),
])
def test_legacy_helper_refuses_a_bad_tracked_preimage(interrupted_helper, monkeypatch, fault, message):
    install = interrupted_helper
    if fault == "corrupt-archive":
        setup_transaction.watch(install.snapshot, "helper", "helper.pyz")
        member = install.home / "backups" / install.snapshot.name / "helper/helper.pyz"
        assert member.read_bytes() == (install.home / "helper.pyz").read_bytes()
        setup_files.write_safe(member, b"corrupt saved archive")
    else:
        key = install.home / "api.key"
        original = key.read_bytes()
        key.unlink()
        setup_transaction.replace(install.snapshot, "helper", "api.key", original)
    before = install.state()

    result = _recover(install, monkeypatch)

    assert result.returncode == 1 and message in result.stderr
    assert "Nothing was changed." in result.stderr
    assert install.pending.is_file() and install.state() == before
    assert not {"prompt", "start", "save-recovery", "restore-apply", "commit"}.intersection(install.trace())


@pytest.mark.parametrize(("rebound", "message"), [
    (False, "ValueError: helper home identity changed"),
    (True, "helper transaction does not match its independently recorded installation"),
], ids=["stale-binding", "replacement-binding"])
def test_legacy_helper_refuses_a_replaced_home_with_the_same_identity(
        interrupted_helper, monkeypatch, rebound, message):
    install = interrupted_helper
    moved = install.base / "original-home"
    install.home.rename(moved)
    shutil.copytree(moved, install.home)
    current = install.home.stat()
    old = moved.stat()
    assert current.st_ino != old.st_ino
    assert (install.home / ".identity.json").read_bytes() == (moved / ".identity.json").read_bytes()
    if rebound:
        monkeypatch.setenv("SHAZZZBOT_HELPER_INODE", json.dumps([current.st_dev, current.st_ino]))
    before = install.state()

    result = _recover(install, monkeypatch)

    assert result.returncode == 1 and message in result.stderr
    assert install.pending.is_file() and install.state() == before
    assert install.trace()[:1] == ["pending-path"]
    assert not {"prompt", "start", "save-recovery", "restore-apply", "commit"}.intersection(install.trace())
