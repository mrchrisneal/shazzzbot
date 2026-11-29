import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLAN = "a" * 64


@pytest.mark.parametrize("helper_only", [False, True], ids=["full", "helper-only"])
@pytest.mark.parametrize("custom", [False, True], ids=["defaults", "custom"])
def test_recover_command_quotes_only_nondefault_helper_paths(tmp_path, helper_only, custom):
    home = tmp_path / "installer dir"
    home.mkdir()
    (home / "setup.sh").write_text(
        'printf "%s|" "$@" "$SHAZZZBOT_HELPER_DIR" "$SHAZZZBOT_HELPER_HOOK_DIR" "$SHAZZZBOT_BACKUP_DIR"\n')
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    script = r'''
set -eu
source "$1/tools/setup_journal.sh"
HELPER_ONLY="$2" ROLE=bot APP_DIR=/app BACKUP_ROOT=/backup BACKUP_REQUEST=/backup SETUP_HOME="$4"
DEFAULT_HELPER_DIR=/mnt/user/appdata/shazzzbot-helper
DEFAULT_HOOK_DIR=/boot/config/plugins/user.scripts/scripts/shazzzbot-helper
HELPER_DIR="$DEFAULT_HELPER_DIR" HOOK_DIR="$DEFAULT_HOOK_DIR"
if [ "$3" = 1 ]; then HELPER_DIR='/mnt/cache/appdata/my helper' HOOK_DIR='/flash/scripts/helper $test'; fi
export SHAZZZBOT_HELPER_HOOK_DIR="$HOOK_DIR"
recover_command
'''
    argv = [str(ROOT), str(int(helper_only)), str(int(custom)), str(home)]
    result = subprocess.run(["bash", "-c", script, "recover-command", *argv],
                            capture_output=True, text=True, check=True, timeout=10)
    prefix = (r"SHAZZZBOT_HELPER_DIR=/mnt/cache/appdata/my\ helper "
              r"SHAZZZBOT_HELPER_HOOK_DIR=/flash/scripts/helper\ \$test ") if custom else ""
    setup = str(home / "setup.sh").replace(" ", r"\ ")
    command = (f"bash {setup} --helper-only --recover" if helper_only
               else f"SHAZZZBOT_BACKUP_DIR=/backup bash {setup} --recover --role bot --dir /app")
    assert result.stdout == prefix + command
    assert result.stderr == ""
    env = {key: value for key, value in os.environ.items() if not key.startswith("SHAZZZBOT_")}
    ran = subprocess.run(["bash", "-c", result.stdout], cwd=elsewhere, env=env, capture_output=True, text=True,
                         check=True, timeout=10)
    args = "--helper-only|--recover|" if helper_only else "--recover|--role|bot|--dir|/app|"
    helper = "/mnt/cache/appdata/my helper|/flash/scripts/helper $test" if custom else "|"
    assert ran.stdout == args + helper + "|" + ("" if helper_only else "/backup") + "|"


@pytest.mark.parametrize(("failure", "data_mode"), [
    ("app-plan", "0"), ("app-runtime", "0"), ("helper-plan", "0"), ("helper-drain", "0"), ("helper-start", "0"),
    ("app-data", "1"), ("helper-start", "1"),
])
def test_recovery_attempts_the_other_set_and_rechecks_completed_sets(tmp_path, failure, data_mode):
    script = r'''
set -eu
source "$ROOT/tools/setup_journal.sh"
BACKUP_PATH=/backup/20000101-000000.0123456789ab APP_DIR=/app HELPER_DIR=/helper HOOK_DIR=/hook HELPER_ONLY=0
BACKUP_ROOT=/backup INSTALL_ID=one ST_REF=''
HELPER_CHANGED=1 HELPER_WAS_RUNNING=1
trace() { printf '%s\n' "$*" >> "$TRACE"; }
warn() { trace "$*"; }
fs() {
  trace "fs $1 ${5:-}"
  case "$1:${5:-}" in
    hook-active:) printf '1\n' ;;
    restore-plan:app) [ "$FAIL" != app-plan ] && printf '%s\n' "$PLAN" ;;
    restore-plan:helper) [ "$FAIL" != helper-plan ] && printf '%s\n' "$PLAN" ;;
    restore-verify:helper) [ -f "$TRACE.restored" ] ;;
    restore-apply:helper) touch "$TRACE.restored" ;;
  esac
}
journal_save() { printf '%s|%s\n' "$APP_RESTORE" "$HELPER_RESTORE" > "$TRACE.state"; trace journal; }
rollback_app() { trace restore-app; [ "$FAIL" != app-runtime ]; }
data_check_rollback() { trace verify-prior-bind; }
data_finish_rollback() { trace clean-clone; [ "$FAIL" != app-data ]; }
app_recovered() { trace verify-app; }
helper_update_lock() { trace lock-helper; }
stop_helper() { trace drain-helper; [ "$FAIL" != helper-drain ]; }
resume_helper() { trace start-helper; [ "$FAIL" != helper-start ] && touch "$TRACE.running"; }
helper_recovered() { trace verify-helper; [ -f "$TRACE.running" ]; }
if recover_sets; then exit 9; fi
IFS='|' read -r APP_RESTORE HELPER_RESTORE < "$TRACE.state"
trace replay
FAIL=''
recover_sets
'''
    trace = tmp_path / "trace"
    result = subprocess.run(["bash", "-c", script], check=False, capture_output=True, text=True, timeout=10,
                            env={**os.environ, "ROOT": str(ROOT), "TRACE": str(trace), "FAIL": failure, "PLAN": PLAN,
                                 "DATA_REPLACEMENT": data_mode})
    assert result.returncode == 0, result.stderr
    rows = trace.read_text().splitlines()
    replay = rows.index("replay")
    first, second = rows[:replay], rows[replay:]
    if failure.startswith("app-"):
        assert "start-helper" in first
        assert "fs restore-verify helper" in second and "start-helper" not in second
        assert "restore-app" in second
    else:
        assert "restore-app" in first
        assert "verify-app" in second and "restore-app" not in second
        assert "start-helper" in second
    if data_mode == "1":
        assert first.index("verify-prior-bind") < first.index("restore-app") < first.index("clean-clone")
        assert ("clean-clone" in second) is (failure == "app-data")
    assert trace.with_suffix(".state").read_text() == f"done:{PLAN}|done:{PLAN}\n"


def test_fresh_recovery_drops_only_transaction_candidates_when_the_name_is_taken(tmp_path):
    script = r'''
set -eu
source "$ROOT/tools/setup_deploy.sh"
source "$ROOT/tools/setup_prereqs.sh"
source "$ROOT/tools/setup_journal.sh"
ROLE=bot METHOD=docker-run ST_REF='' SERVICE_CHANGED=1
BACKUP_PATH=/backup/20000101-000000.0123456789ab APP_DIR=/app HELPER_DIR=/helper
INSTALL_ID=one APP_RESTORE="$PLAN"
trace() { printf '%s\n' "$*" >> "$TRACE"; }
warn() { trace "$*"; }
held_docker() {
  trace "$*"
  [[ "$*" != 'run -d --name shazzzbot '* ]]
}
guarded_docker() { held_docker "$@"; }
docker() {
  trace "$*"
  if [[ "$*" = *'label=org.shazzzbot.txn=20000101-000000.0123456789ab'*'label=org.shazzzbot.install=one'* ]]; then
    printf '%s\n' "$PLAN"
  elif [[ "$*" = *'name=^/shazzzbot$'* ]]; then
    printf '%s running\n' "$FOREIGN"
  else
    return 99
  fi
}
fs() { trace "unexpected file operation $1"; return 90; }
launch shazzzbot-proxy proxy-image
if launch shazzzbot bot-image; then exit 9; fi
if rollback_app; then exit 8; fi
'''
    trace = tmp_path / "trace"
    env = {**os.environ, "ROOT": str(ROOT), "TRACE": str(trace), "PLAN": PLAN, "FOREIGN": "b" * 64}
    result = subprocess.run(["bash", "-c", script], check=False, capture_output=True, text=True, timeout=10,
                            env=env)
    assert result.returncode == 0, result.stderr
    rows = trace.read_text().splitlines()
    assert rows[:2] == [
        "run -d --name shazzzbot-proxy --label org.shazzzbot.txn=20000101-000000.0123456789ab proxy-image",
        "run -d --name shazzzbot --label org.shazzzbot.txn=20000101-000000.0123456789ab bot-image",
    ]
    assert [row for row in rows if row.startswith("rm ")] == [f"rm -f {PLAN}"]
    assert not any("file operation" in row for row in rows)


@pytest.mark.parametrize("failure", ["helper", "app", ""])
def test_committed_data_and_helper_sets_finish_independently_before_retirement(failure):
    script = r'''
set -eu
source "$1/tools/setup_journal.sh"
DATA_REPLACEMENT=1 HELPER_CHANGED=1 HELPER_DIR=/helper BACKUP_PATH=/backup/snapshot FAIL="$2"
METHOD=bot-only ROLE=bot DOCKER_SOCK=/docker.sock
warn() { :; }
fs() { echo "$1"; }
commit_record() { echo record; }
remove_committed() { [ "$2" = keep-journal ] && echo retire; }
drop_marker() { echo drop; }
drop_launch_record() { :; }
journal_file() { echo unused; }
rm() { echo clear-journal; }
data_finish_commit() { echo app; [ "$FAIL" != app ]; }
finish_helper_generation() { echo helper; [ "$FAIL" != helper ]; }
finish_commit
'''
    result = subprocess.run(["bash", "-c", script, "recovery", str(ROOT), failure], check=False,
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == bool(failure), result.stderr
    expected = ["helper", "app"] if failure == "helper" else ["helper", "helper-recovery-clear", "app"]
    if not failure:
        expected += ["record", "retire", "data-retire", "drop", "clear-journal"]
    assert result.stdout.splitlines() == expected


def test_committed_retry_keeps_previous_data_until_activation_is_ready():
    script = r'''
set -eu
source "$1/tools/setup_journal.sh"
source "$1/tools/setup_data.sh"
DATA_REPLACEMENT=1 HELPER_CHANGED=0 BACKUP_PATH=/backup/snapshot READY=0
METHOD=bot-only ROLE=bot DOCKER_SOCK=/docker.sock
warn() { echo "warn $1"; }
data_debug() { :; }
fs() { case "$1" in data-publish-admission) printf '%064d\n' 0;; data-verify-committed) :;; *) echo "$1";; esac; }
docker() { echo running; }
held_docker() { echo start; }
healthy() { echo "probe $2"; [ "$READY" = 1 ]; }
commit_record() { echo record; }
remove_committed() { echo retire; }
drop_marker() { echo drop; }
drop_launch_record() { :; }
journal_file() { echo unused; }
rm() { echo clear-journal; }
finish_commit || echo refused
READY=1
finish_commit
'''
    result = subprocess.run(["bash", "-c", script, "recovery", str(ROOT)], check=False,
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "probe normal", "warn App data activation is pending. Run setup.sh again to retry it.", "refused",
        "probe normal", "record", "retire", "data-retire", "drop", "clear-journal",
    ]


@pytest.mark.parametrize(("phase", "expected"), [
    ("after-pointer", ["restore-check", "prior-bind", "restore-app", "restored-bind", "cleanup-clone"]),
    ("changed-bind", ["restore-check", "prior-bind"]),
    ("already-restored", ["restore-verify", "verify-runtime"]),
])
def test_uncommitted_data_replay_checks_the_prior_bind_before_restoring_and_cleaning(phase, expected):
    script = r'''
set -eu
source "$1/tools/setup_journal.sh"
LEGACY_RECOVERY=0 DATA_REPLACEMENT=1 APP_RESTORE=prepared
PHASE="$2"
[ "$PHASE" != already-restored ] || APP_RESTORE=done:prepared
app_restore_files() { echo "$1"; }
app_recovered() { echo verify-runtime; }
data_check_rollback() { echo prior-bind; [ "$PHASE" != changed-bind ]; }
rollback_app() { echo restore-app; }
data_finish_rollback() { echo restored-bind; echo cleanup-clone; }
run_app_recovery
'''
    result = subprocess.run(["bash", "-c", script, "recovery", str(ROOT), phase], check=False,
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == (phase == "changed-bind"), result.stderr
    assert result.stdout.splitlines() == expected


@pytest.mark.parametrize(("created", "accepted"), [("2000-01-01T00:00:00.1Z", True), ("2000-01-03T00:00:00Z", False)])
def test_legacy_recovery_requires_a_container_older_than_the_backup(created, accepted):
    script = r'''
set -eu
source "$ROOT/tools/setup_journal.sh"
ROLE=bot METHOD=bot-only ST_REF=v1.0.0 INSTALL_ID=one OLD_BOT_IMAGE=sha256:old
BACKUP_PATH=/backup/snapshot
app_restore_files() { [ "$1" = restore-verify ]; }
fs() { [ "$1" = backup-created ] && date -u -d 2000-01-02 +%s; }
service() { echo shazzzbot; }
container() { echo shazzzbot; }
container_row() { echo "$ID running"; }
docker() { printf 'sha256:old one %s\n' "$CREATED"; }
healthy() { echo checked; }
legacy_app_recovery
'''
    result = subprocess.run(["bash", "-c", script], check=False, capture_output=True, text=True, timeout=10,
                            env={**os.environ, "ROOT": str(ROOT), "CREATED": created, "ID": PLAN})
    assert (result.returncode == 0) is accepted, result.stderr
    assert result.stdout == ("checked\n" if accepted else "")


@pytest.mark.parametrize("attached", ["", "/attached app"])
def test_helper_only_replays_the_bound_marker_without_calling_docker(attached):
    script = r'''
set -eu
source "$ROOT/tools/setup_helper_only.sh"
source "$ROOT/tools/setup_journal.sh"
HELPER_ONLY=1 HELPER_DIR=/helper
SHAZZZBOT_HELPER_APP='' SHAZZZBOT_BOT_INSTALL_ID=''
helper_inspect() { [ "$1" = managed ] && [ "$2" = "$ATTACHED" ] && printf '%s\n' "$PLAN"; }
helper_update_lock() { :; }
helper_transaction() {
  case "$1" in
    pending-path) echo /helper/transactions/20000101-000000.0123456789ab ;;
    pending-app) printf '%s\n' "$ATTACHED" ;;
    read-recovery) printf '0 0 0 %s\n' "$PLAN" ;;
    restore-verify) return 1 ;;
    restore-check|restore-apply) [ "$3" = "$ATTACHED" ] && [ "$5" = "$PLAN" ] ;;
    save-recovery) [ "$6" = "done:$PLAN" ] ;;
    commit) echo committed ;;
    *) return 92 ;;
  esac
}
docker() { exit 91; }
say() { printf '%s\n' "$*"; }
helper_only_replay
'''
    result = subprocess.run(["bash", "-c", script], check=False, capture_output=True, text=True, timeout=10,
                            env={**os.environ, "ROOT": str(ROOT), "ATTACHED": attached, "PLAN": PLAN})
    assert result.returncode == 0, result.stderr
    assert result.stdout == "committed\nHelper recovery complete.\n"


@pytest.mark.parametrize(("app_dir", "marker", "fail", "rc", "out"), [
    ("", "", "", 0, "No interrupted setup was found; nothing to recover.\n"),
    ("", "", "relay", 0, "No interrupted setup was found; nothing to recover.\n"),
    ("/app", "", "relay", 1, ""),
    ("", "relay", "", 0, "resume\n"),
    ("/app", "bot", "", 0, "resume\n"),
], ids=["no-marker", "auto-skips-unresolvable", "explicit-dir-refuses", "found", "explicit-found"])
def test_recover_only_reports_absence_and_refuses_an_unresolvable_explicit_dir(tmp_path, app_dir, marker, fail, rc,
                                                                                out):
    script = r'''
set -euo pipefail
source "$ROOT/tools/setup_journal.sh"
say() { printf '%s\n' "$*"; }
die() { printf '%s\n' "$*" >&2; exit 1; }
resolve_paths() {
  [ "$ROLE" != "$FAIL" ] || die "cannot resolve the $ROLE install"
  BACKUP_ROOT="$T/$ROLE"
}
resume_interrupted() { say resume; }
ROLE=''
recover_only
'''
    for role in ("bot", "relay"):
        (tmp_path / role).mkdir()
    if marker:
        (tmp_path / marker / "pending").write_text("")
    result = subprocess.run(["bash", "-c", script], check=False, capture_output=True, text=True, timeout=10,
                            env={**os.environ, "ROOT": str(ROOT), "T": str(tmp_path), "APP_DIR": app_dir,
                                 "FAIL": fail})
    assert (result.returncode, result.stdout) == (rc, out), result.stderr
    if rc:
        assert "cannot resolve the relay install" in result.stderr


@pytest.mark.parametrize("failure", ["", "proof", "restore-verify", "liveness"], ids=[
    "verified", "changed-proof", "changed-files", "helper-stopped",
])
def test_rolled_back_legacy_helper_rechecks_before_clearing_pending(tmp_path, failure):
    from shazzzbot.helper import recovery_journal

    txn = "20000101-000000.0123456789ab"
    snapshot = tmp_path / txn
    snapshot.mkdir()
    pending = tmp_path / "pending"
    pending_bytes = f"{snapshot}\n".encode()
    pending.write_bytes(pending_bytes)
    journal = tmp_path / f"journal.{txn}"
    values = dict.fromkeys(recovery_journal.KEYS, "")
    values.update(dict.fromkeys(recovery_journal.FLAGS, "0"))
    values.update(role="bot", method="docker-run", app_dir=str(tmp_path / "app"), backup_root=str(tmp_path),
                  helper_dir=str(tmp_path / "helper"), hook_dir=str(tmp_path / "hook"), install_id="b" * 32,
                  docker_sock=str(tmp_path / "docker.sock"), legacy="1", rolled_back="1",
                  app_restore=f"done:{PLAN}", helper_restore=f"done:{PLAN}", helper_changed="1", helper_was_running="1")
    record = recovery_journal.render(txn, values)
    journal.write_bytes(record)
    journal.chmod(0o600)
    script = r'''
set -Eeuo pipefail
source "$ROOT/tools/setup_journal.sh"
HELPER_ONLY=0
trace() { printf '%s\n' "$1" >> "$TRACE"; }
say() { printf '%s\n' "$*"; }
warn() { say "$*" >&2; }
die() { warn "$*"; exit 1; }
resolve_paths() { :; }
take_lock() { :; }
parked_file() { printf '%s/parked.%s\n' "$BACKUP_ROOT" "${BACKUP_PATH##*/}"; }
helper_update_lock() { trace lock-helper; }
helper_running() { trace liveness; [ "$FAIL" != liveness ]; }
resume_helper() { exit 91; }
start_helper() { exit 92; }
stop_helper() { exit 93; }
fs() {
  case "$1" in
    work-root|trust) ;;
    journal-check|journal-save) "$PYTHON" -I -B "$ROOT/tools/setup_manage.py" "$@" ;;
    data-intent) printf '0\n' ;;
    legacy-helper-recovery)
      [ "$#" = 8 ] && [ "$2" = "$BACKUP_PATH" ] && [ "$3" = "$APP_DIR" ] \
        && [ "$4" = "$HELPER_DIR" ] && [ "$5" = "$BACKUP_ROOT" ] && [ "$6" = "$INSTALL_ID" ] \
        && [ "$7:$8" = "verify:done:$PLAN" ] || exit 94
      trace proof
      [ "$FAIL" != proof ] ;;
    restore-verify)
      [ "$5:$6" = "helper:$PLAN" ] || exit 95
      trace restore-verify
      [ "$FAIL" != restore-verify ] ;;
    hook-active)
      [ "$2:$3" = "$HOOK_DIR:$HELPER_DIR" ] || exit 96
      trace hook-active
      printf '1\n' ;;
    helper-recovery-clear)
      [ "$2:$3" = "$HELPER_DIR:$BACKUP_PATH" ] || exit 97
      trace clear-helper ;;
    *) exit 98 ;;
  esac
}
replay_root bot
'''
    trace = tmp_path / "trace"
    env = {**os.environ, "PYTHON": sys.executable, "ROOT": str(ROOT), "PLAN": PLAN,
           "TRACE": str(trace), "FAIL": failure, "WORK_ROOT": str(tmp_path),
           **{key.upper(): values[key] for key in ("app_dir", "helper_dir", "hook_dir", "backup_root", "install_id")}}
    result = subprocess.run(["bash", "-c", script], env=env, check=False, capture_output=True, text=True, timeout=10)

    checks = ["lock-helper", "proof", "restore-verify", "hook-active", "liveness"]
    if not failure:
        assert result.returncode == 0, result.stderr
        assert trace.read_text().splitlines() == [*checks, "clear-helper"]
        assert not pending.exists() and not journal.exists()
    else:
        assert result.returncode == 1, result.stderr
        assert "the recovered helper could not be verified" in result.stderr
        assert trace.read_text().splitlines() == checks[:checks.index(failure) + 1]
        assert pending.read_bytes() == pending_bytes and journal.read_bytes() == record
