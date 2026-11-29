import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from tests.setup_data_support import (
    SHELL,
    TXN,
    container,
    interrupt_data_cutover,
    legacy_marker,
    mount,
    record_v100_launch,
    replay_marker,
    values,
)
from tests.setup_data_support import seeded_containers as _containers
from tests.setup_data_support import upgrade_seeded_install as _upgrade
from tests.setup_shkit import calls, env, installed_docker_run, run, seed_app
from tests.test_helper_support import make_legacy_install, released
from tools import setup_data, setup_detect, setup_files, setup_layout, setup_ledger, setup_transaction
from tools import setup_journal as journal
from tools import setup_manage as manage

__all__ = ["env", "installed_docker_run", "released"]


def test_legacy_marker_matches_the_tagged_backup_and_independent_owner(tmp_path, monkeypatch):
    app, helper, backups, folder, install_id = legacy_marker(tmp_path, monkeypatch)
    pending = backups / "pending"
    assert b"J_METHOD=docker-run\0" in manage.legacy_context(folder, app, helper, install_id)
    setup_files.write_safe(backups / f"parked.{TXN}", b"corrupt")
    with pytest.raises(ValueError, match="modern recovery metadata"):
        manage.legacy_context(folder, app, helper, install_id)
    (backups / f"parked.{TXN}").unlink()
    setup_files.write_safe(pending, f"{folder}\n\n".encode())
    with pytest.raises(ValueError, match="invalid legacy recovery marker"):
        manage.legacy_context(folder, app, helper, install_id)


@pytest.mark.parametrize("method", ["docker-run", "compose-image"])
@pytest.mark.transition("app-recovery-journal", "absent", (2, 3, 4),"forward")
def test_v100_marker_replays_a_verified_previous_service(tmp_path, monkeypatch, method):
    app, helper, backups, folder, _ = legacy_marker(tmp_path, monkeypatch, method)
    original_manifest = record_v100_launch(app, folder, method, "bot")
    manifest_path = folder / "manifest.json"
    result = replay_marker(app, helper, backups)
    assert result.returncode == 0, result.stderr
    assert "verified existing service" in result.stdout and "recovered an interrupted install" in result.stdout
    assert "checked socket" not in result.stdout + result.stderr
    assert not (backups / "pending").exists()
    assert manifest_path.read_bytes() == original_manifest


@pytest.mark.parametrize(("method", "role"), [("docker-run", "bot"), ("docker-run", "relay"),
                                             ("compose-image", "bot"), ("compose-build", "bot")])
@pytest.mark.parametrize("fault", [
    pytest.param("missing", marks=pytest.mark.transition("app-recovery-journal", "absent", (2, 3, 4),"refusal")),
    pytest.param("stopped", marks=pytest.mark.transition("legacy-stopped-app", "absent", (2, 3, 4),"refusal")),
])
def test_v100_replay_keeps_backup_when_prior_service_is_missing_or_stopped(tmp_path, monkeypatch, method, role, fault):
    app, helper, backups, folder, _ = legacy_marker(tmp_path, monkeypatch, method, role)
    record_v100_launch(app, folder, method, role)
    marker = backups / "pending"
    files = [marker, *app.iterdir(), *(path for path in folder.rglob("*") if path.is_file())]
    before = {path: path.read_bytes() for path in files}

    result = replay_marker(app, helper, backups, role, fault=fault)

    assert result.returncode == 1
    if fault == "stopped":
        assert result.stderr.splitlines() == [
            ("The previous containers are stopped. To verify and restore them, run in a terminal: "
             f"SHAZZZBOT_HELPER_DIR={helper} bash {SHELL.parents[1]}/setup.sh --recover --role {role} --dir {app}"),
            "App recovery is pending. The backup and pending marker were kept.",
        ]
    else:
        assert result.stderr.splitlines() == [
            ("A previous container is missing. To verify and restore them, run in a terminal: "
             f"SHAZZZBOT_HELPER_DIR={helper} bash {SHELL.parents[1]}/setup.sh --recover --role {role} --dir {app}"),
            "App recovery is pending. The backup and pending marker were kept.",
        ]
        assert not (backups / f"journal.{folder.name}").exists()
        assert not (folder / "restore-app.json").exists()
    assert {path: path.read_bytes() for path in files} == before
    assert "recovered an interrupted install" not in result.stdout


@pytest.mark.transition("legacy-combined-helper", "absent", (2, 3, 4),"refusal")
def test_v100_full_recovery_keeps_changed_helper_pending_after_app_recovery(tmp_path, monkeypatch):
    app, helper, backups, folder, _ = legacy_marker(tmp_path, monkeypatch)
    manifest = folder / "manifest.json"
    saved = json.loads(record_v100_launch(app, folder, "docker-run", "bot"))
    info = helper.stat()
    saved["helper_inode"] = [info.st_dev, info.st_ino]
    setup_files.write_safe(manifest, json.dumps(saved).encode())
    setup_files.write_safe(helper / "config.json", b'{"format": 1}')
    marker = backups / "pending"
    files = [marker, *app.iterdir(), *helper.iterdir(), *(path for path in folder.rglob("*") if path.is_file())]
    before = {path: path.read_bytes() for path in files}

    result = replay_marker(app, helper, backups)

    assert result.returncode == 1
    assert "verified existing service" in result.stdout
    assert result.stderr.splitlines() == [
        ("This interrupted setup changed the host helper before it recorded whether the helper was running. "
         "The helper and its backup were left unchanged. To verify the backup and restore it, run: "
         f"SHAZZZBOT_HELPER_DIR={helper} bash {SHELL.parents[1]}/setup.sh --recover --role bot --dir {app}"),
        "Previous bot deployment restored.",
        f"recovery of the interrupted install could not be verified; inspect {folder} before retrying",
    ]
    assert {path: path.read_bytes() for path in files} == before

    monkeypatch.setenv("RECOVER", "1")
    files.extend(path for path in backups.iterdir() if path.is_file() and path not in files)
    before = {path: path.read_bytes() for path in files}
    result = replay_marker(app, helper, backups, extra="interactive() { :; }\nhelper_update_lock() { :; }")

    assert result.returncode == 1
    assert f"Cannot verify the helper backup {folder} as this install's. Nothing was changed." in result.stderr
    assert {path: path.read_bytes() for path in files} == before


@pytest.mark.transition("legacy-combined-helper", "absent", (2, 3, 4),"forward")
def test_v100_full_recover_restores_app_and_a_verified_helper(released, tmp_path, monkeypatch):
    app, helper, backups, folder, _ = legacy_marker(tmp_path, monkeypatch)
    helper.rmdir()
    hook_dir = tmp_path / "user.scripts/scripts/shazzzbot-helper"
    make_legacy_install(released, tmp_path, monkeypatch, hook_dir / "script", active=True)
    saved = json.loads(record_v100_launch(app, folder, "docker-run", "bot"))
    info = helper.stat()
    setup_files.write_safe(folder / "manifest.json", json.dumps({
        **saved, "helper_inode": [info.st_dev, info.st_ino], "hook": str(hook_dir)}).encode())
    monkeypatch.setenv("SHAZZZBOT_HELPER_HOOK_DIR", str(hook_dir))
    monkeypatch.setenv("RECOVER", "1")
    driver = tmp_path / "fs-driver.py"
    driver.write_text(f"""\
import sys
from pathlib import Path
sys.path.insert(0, {str(SHELL.parents[1])!r})
from shazzzbot.helper import footprint
from tools import setup_files, setup_manage
footprint.HOOK = Path({str(hook_dir / "script")!r})
footprint.open_home = lambda path: setup_files.opened(path, directory=True)
setup_manage.manage(sys.argv[1:])
""")
    stubs = f"HOOK_DIR={hook_dir}\nDRIVER={driver}\n" + r'''
fs() { [ "$1" = work-root ] || "$PYTHON" -I -B "$DRIVER" "$@"; }
helper_update_lock() { :; }
interactive() { :; }
confirm() { :; }
stop_helper() { :; }
helper_running() { [ -e "$BACKUP_ROOT/started" ]; }
resume_helper() { : > "$BACKUP_ROOT/started"; }
'''

    result = replay_marker(app, helper, backups, extra=stubs)

    assert result.returncode == 0, result.stderr
    assert "verified existing service" in result.stdout
    assert "Helper recovery complete." in result.stderr
    assert not (backups / "pending").exists()


@pytest.mark.parametrize(("method", "role"), [("bot-only", "bot"), ("docker-run", "relay")])
def test_replay_refuses_an_unusable_recorded_socket_before_commit_cleanup(tmp_path, monkeypatch, method, role):
    app, helper, backups, _, install_id = legacy_marker(tmp_path, monkeypatch, method, role)
    record = values(app_dir=str(app), backup_root=str(backups), helper_dir=str(helper), method=method, role=role,
                    install_id=install_id, docker_sock="/recorded.sock", st_ref="v1.0.0", committed="1",
                    hook_dir="/boot/config/plugins/user.scripts/scripts/shazzzbot-helper")
    setup_files.write_safe(backups / f"journal.{TXN}", journal.render(TXN, record))
    result = replay_marker(app, helper, backups, role=role, socket_status="1")
    assert result.returncode == 1
    assert "checked socket /recorded.sock" in result.stderr
    assert "recorded Docker socket is unusable" in result.stderr
    assert (backups / "pending").exists()


@pytest.mark.parametrize(("method", "role"), [("docker-run", "bot"), ("bot-only", "bot"), ("docker-run", "relay")])
def test_rollback_replay_refreshes_the_identity_before_removing_pending(tmp_path, monkeypatch, method, role):
    app, helper, backups, _, install_id = legacy_marker(tmp_path, monkeypatch, method, role)
    setup_files.write_safe(app / ".setup-state", json.dumps({
        "format": 1, "method": method, "role": role, "ref": "v1.0.0",
    }).encode())
    setup_files.write_safe(app / ".env", b"# saved settings\n")
    if role == "bot":
        setup_files.write_safe(app / "config.toml", b"config_format = 1\n")
        if method == "docker-run":
            (app / "docker-proxy").mkdir(mode=0o700)
            setup_files.write_safe(app / "docker-proxy/haproxy.cfg", b"global\n")
    record = values(app_dir=str(app), backup_root=str(backups), helper_dir=str(helper), method=method, role=role,
                    install_id=install_id, docker_sock="/recorded.sock", st_ref="v1.0.0", rolled_back="1",
                    hook_dir="/boot/config/plugins/user.scripts/scripts/shazzzbot-helper")
    setup_files.write_safe(backups / f"journal.{TXN}", journal.render(TXN, record))
    result = replay_marker(app, helper, backups, role=role)
    assert result.returncode == 0, result.stderr
    assert not (backups / "pending").exists()
    managed = json.loads((app / ".setup-identity").read_bytes())
    assert setup_detect._unchanged({"app": str(app), "identity": managed})
    manage.manage(["drift", str(app), role, method, "v1.0.0"])


@pytest.mark.parametrize(("method", "kill_at"), [
    ("compose-image", "* up *"),
    ("compose-build", "build *"),
    ("compose-image", ""),
])
def test_launch_record_precedes_compose_start_or_image_build(env, method, kill_at):
    root = Path(env["STUB_ROOT"])
    app = Path(env["SHAZZZBOT_APP_DIR"])
    app.mkdir(mode=0o700)
    secrets = f"DISCORD_TOKEN={env['SHAZZZBOT_DISCORD_TOKEN']}\nHELPER_SOCKET_DIR=/tmp/shazzzbot-helper/socket\n"
    setup_files.write_safe(app / ".env", secrets.encode())
    setup_files.write_safe(app / "config.toml", b"config_format = 2\nguild_id = 1\noutputs = [{channel = 2}]\n")
    if kill_at:
        (root / "kill_at").write_text(kill_at)
    else:
        env["SHAZZZBOT_HEALTH_TIMEOUT"] = "30"
    result = run(env, "--role", "bot", "--method", method, "--no-helper", "--unattended", timeout=360)
    backup = Path(env["SHAZZZBOT_BACKUP_DIR"])
    if not kill_at:
        assert result.returncode == 0, result.stderr
        assert (app / ".setup-state").is_file()
        assert not (backup / "pending").exists() and not list(backup.glob("launch.*.json"))
        return
    assert result.returncode != 0, result.stdout
    assert (backup / "pending").exists(), result.stderr
    entry, = backup.glob("journal.*")
    txn = entry.name.removeprefix("journal.")
    saved = journal.parse(entry.read_bytes(), txn)
    data = (backup / f"launch.{txn}.json").read_bytes()
    assert journal.launch_digest(data) == saved["launch_sha"]
    assert journal.read_launch(data, txn, saved)["services"] == {"shazzzbot": None, "docker-proxy": None}
    assert saved["build_started"] == ("1" if method == "compose-build" else "0")
    assert saved["service_changed"] == ("0" if method == "compose-build" else "1")


@pytest.fixture
def parking_replay(env, installed_docker_run):
    env["SHAZZZBOT_REPLAY_SETTLE"] = "0"
    return installed_docker_run


@pytest.mark.parametrize("pattern", ["stop *", "rename * shazzzbot-proxy-prev-*", "create --name shazzzbot-new-*",
                                     "start *"])
def test_a_killed_upgrade_is_recovered_by_the_next_run(env, parking_replay, pattern):
    root, before = parking_replay
    (root / "kill_at").write_text(pattern)
    assert _upgrade(env).returncode != 0
    assert any(root.glob("*/journal.*")) and any(root.glob("*/pending"))
    again = _upgrade(env)
    assert again.returncode == 0, again.stderr
    assert "recovered an interrupted install" in again.stdout + again.stderr
    after = _containers(root)
    assert set(after) == {"shazzzbot", "shazzzbot-proxy"} and not set(after.values()) & set(before.values())
    assert not [p for p in root.rglob("*") if p.name.startswith(("journal.", "commit.", "parked.", "pending"))]


def test_a_kill_after_commit_finishes_without_rolling_back(env, parking_replay):
    root, _ = parking_replay
    (root / "kill_at").write_text("rm *")
    assert _upgrade(env).returncode != 0
    assert any(root.glob("*/commit.*"))
    again = _upgrade(env)
    assert again.returncode == 0, again.stderr
    assert "previous version runs again" not in again.stderr
    assert not any("-prev-" in name for name in _containers(root))
    assert not [p for p in root.rglob("*") if p.name.startswith(("journal.", "commit.", "parked.", "pending"))]


@pytest.mark.parametrize(("method", "role", "phase"), [
    ("docker-run", "bot", "copy"),
    ("bot-only", "bot", "pointer"),
    ("compose-image", "bot", "stopped"),
    ("compose-build", "bot", "commit"),
    ("docker-run", "relay", "cleanup"),
])
def test_app_data_interruption_replays_with_the_correct_mount_and_original_bytes(env, monkeypatch, method, role, phase):
    before_ref = "b" * 40 if method == "compose-build" else "v1.0.0"
    root, previous = seed_app(env, monkeypatch, method, role, before_ref)
    app = Path(env["SHAZZZBOT_APP_DIR"])
    backup = Path(env["SHAZZZBOT_BACKUP_DIR"])
    primary = "shazzzbot" if role == "bot" else "shazzzbot-relay"
    if method == "bot-only":
        (root / f"run_{primary}").rename(root / f"stopped_{primary}")
    data = app / "data"
    legacy = data / "state.json"
    original = b"original bytes\n" * (100000 if phase == "copy" else 1)
    legacy.write_bytes(original)
    original_files = {path.name: path.read_bytes() for path in data.iterdir()}
    interrupt_data_cutover(root, phase)
    env["SHAZZZBOT_REPLAY_SETTLE"] = "0"
    result = run(env, "--upgrade", "--role", role, "--unattended")
    assert result.returncode == -9, result.stdout + result.stderr
    assert (backup / "pending").is_file()
    snapshot = Path((backup / "pending").read_text().strip())
    progress = json.loads((backup / f"app-data.{snapshot.name}.json").read_bytes())
    candidate = app / f"data.{snapshot.name}"
    pointer = app / ".setup-data"
    committed = phase in {"commit", "cleanup"}
    assert progress["phase"] == {"copy": "copying", "stopped": "absent"}.get(phase, "ready")
    if phase == "copy":
        copied = candidate / "data/state.json"
        assert 0 < copied.stat().st_size < legacy.stat().st_size
    assert pointer.exists() is (phase in {"pointer", "commit", "cleanup"})
    assert (candidate / "committed").exists() is (phase == "cleanup")

    replay = {**env, "STUB_REPLAY_ONLY": "1"}
    result = run(replay, "--role", role, "--unattended")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "recovered an interrupted install" in result.stdout
    assert not (backup / "pending").exists()
    assert {path.name: path.read_bytes() for path in data.iterdir()} == original_files
    if committed:
        selection = json.loads(pointer.read_bytes())
        assert selection["active"]["name"] == candidate.name and selection["prior"]["name"] == "data"
        assert (candidate / "committed").is_file()
        assert {path.name: path.read_bytes() for path in (candidate / "data").iterdir()} == original_files
        current = _containers(root)
        assert set(current) == set(previous) and set(current.values()).isdisjoint(previous.values())
        record = json.loads((root / f"runtime_{current[primary]}").read_bytes())
        assert [m["Source"] for m in record["mounts"] if m["Destination"] == "/data"] == [str(candidate / "data")]
    else:
        assert not pointer.exists() and not candidate.exists()
        if method.startswith("compose-"):
            current = _containers(root)
            assert set(current) == set(previous)
            record = json.loads((root / f"runtime_{current[primary]}").read_bytes())
            assert [m["Source"] for m in record["mounts"] if m["Destination"] == "/data"] == [str(data)]
        else:
            assert _containers(root) == previous
        assert (root / f"{'stopped' if method == 'bot-only' else 'run'}_{primary}").is_file()
    trace = calls(env)
    assert run(replay, "--role", role, "--unattended").returncode == 0
    replay_calls = calls(env)[len(trace):].splitlines()
    assert not any(line.startswith(("stop ", "rm ", "start ", "rename ")) for line in replay_calls)


@pytest.mark.parametrize(("method", "phase"), [
    ("docker-run", "cloned"),
    ("compose-image", "pointer"),
    ("docker-run", "launch-error"),
    ("compose-image", "commit"),
])
def test_absent_launch_replay_restores_data_without_starting_a_previous_container(env, monkeypatch, method, phase):
    root, _ = seed_app(env, monkeypatch, method, ref="v1.0.0")
    app = Path(env["SHAZZZBOT_APP_DIR"])
    backup = Path(env["SHAZZZBOT_BACKUP_DIR"])
    backup.mkdir(mode=0o700)
    owner = json.loads((app / ".setup-identity").read_bytes())["install_id"]
    setup_ledger.record(backup / setup_ledger.NAME, owner, str(app), "created")
    uninstalled = run(env, "--uninstall", "--role", "bot", "--yes")
    assert uninstalled.returncode == 0, uninstalled.stderr
    assert not _containers(root)
    assert not (app / "compose.yaml").exists()
    files = (".env", "config.toml", ".setup-state", ".setup-identity")
    original = {name: (app / name).read_bytes() for name in files}
    payload = app / "data/state.json"
    payload.write_bytes(b"retained original")
    if phase == "launch-error":
        interrupt_data_cutover(root, "pointer")
        (root / "interrupt-data").unlink()
        (root / "fail_at").write_text("create --name shazzzbot-new-*")
    else:
        interrupt_data_cutover(root, phase)
    env["SHAZZZBOT_REPLAY_SETTLE"] = "0"
    flags = ("--role", "bot", "--unattended", "--no-helper")
    result = run(env, "--action", "repair", *flags)
    assert result.returncode == (1 if phase == "launch-error" else -9), result.stdout + result.stderr
    if phase == "launch-error":
        assert "Restored the retained data." in result.stdout
        assert "recovery health verified" not in result.stderr
    clones = list(app.glob("data.*"))
    candidate = _containers(root)
    if phase == "commit":
        assert len(clones) == 1 and candidate
    replay = {**env, "STUB_REPLAY_ONLY": "1"}
    before = calls(env)
    for _ in range(2):
        result = run(replay, *flags)
        assert result.returncode == 0, result.stderr
    assert not (backup / "pending").exists()
    assert payload.read_bytes() == b"retained original"
    assert not any(line.startswith(("start ", "create ", "rename ", "stop "))
                   for line in calls(env)[len(before):].splitlines())
    if phase == "commit":
        assert _containers(root) == candidate and list(app.glob("data.*")) == clones
        assert (clones[0] / "committed").is_file()
        assert (clones[0] / "data/state.json").read_bytes() == payload.read_bytes()
    else:
        assert not _containers(root) and not list(app.glob("data.*"))
        assert not (app / ".setup-data").exists()
        assert not (app / "docker-proxy/haproxy.cfg").exists()
        assert {name: (app / name).read_bytes() for name in files} == original


def test_a_kept_original_without_a_commit_record_blocks_the_sweep(env, parking_replay):
    root, before = parking_replay
    (root / "kill_at").write_text("create --name shazzzbot-new-*")
    assert _upgrade(env).returncode != 0
    for path in root.glob("*/pending"):
        path.unlink()
    trace = calls(env)
    result = _upgrade(env)
    assert result.returncode != 0 and "Container slot shazzzbot-proxy is occupied; left unchanged." in result.stderr
    assert set(before.values()) <= set(_containers(root).values())
    assert not any(line.startswith(("stop ", "rm ", "rename ", "create "))
                   for line in calls(env)[len(trace):].splitlines())


def test_an_unreadable_journal_stops_before_anything_changes(env, parking_replay):
    root, _ = parking_replay
    (root / "kill_at").write_text("stop *")
    assert _upgrade(env).returncode != 0
    held = _containers(root)
    for path in root.glob("*/journal.*"):
        path.write_bytes(path.read_bytes()[:-1])
    result = _upgrade(env)
    assert result.returncode != 0 and "recovery journal" in result.stderr and "is unreadable" in result.stderr
    assert _containers(root) == held


B1B_FILE_WORKER = r'''
import os
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(os.environ["TOOLS"]).parent))
from tools.setup_manage import manage

requests = sys.stdin
for request in requests:
    base = Path(request.strip())
    argv = base.with_suffix(".args").read_text().split("\0")[:-1]
    with (base.with_suffix(".in").open() as stream,
          base.with_suffix(".out").open("w") as out,
          base.with_suffix(".err").open("w") as err,
          redirect_stdout(out), redirect_stderr(err)):
        sys.stdin = stream
        result = 0
        try:
            manage(argv)
        except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
            print(f"installer file operation failed: {exc}", file=sys.stderr)
            result = 1
        finally:
            sys.stdin = requests
    print(result, flush=True)
'''


B1B_REPLAY = r'''
set -Eeuo pipefail
umask 077
source "$TOOLS/setup_journal.sh"
source "$TOOLS/setup_prereqs.sh"
source "$TOOLS/setup_deploy.sh"
source "$TOOLS/setup_session.sh"
source "$TOOLS/setup_compose_recovery.sh"
ROLE="$REPLAY_ROLE" HELPER_ONLY=0 DOCKER_SOCK="$SHAZZZBOT_DOCKER_SOCK"
APP_DIR="$SHAZZZBOT_APP_DIR" HELPER_DIR="$SHAZZZBOT_HELPER_DIR" BACKUP_ROOT="$SHAZZZBOT_BACKUP_DIR"
HOOK_DIR=/boot/config/plugins/user.scripts/scripts/shazzzbot-helper
INSTALL_ID="$SHAZZZBOT_INSTALL_ID" WORK_ROOT="$STUB_ROOT/work" SETUP_HOME="${TOOLS%/tools}"
DEFAULT_HELPER_DIR=/mnt/user/appdata/shazzzbot-helper
DEFAULT_HOOK_DIR=/boot/config/plugins/user.scripts/scripts/shazzzbot-helper
resolve_paths() {
  PROJECT=shazzzbot
  if [ "$ROLE" = relay ]; then PROJECT=shazzzbot_relay; fi
  export SHAZZZBOT_INSTALL_ROLE="$ROLE"
}
take_lock() { :; }
docker_socket_gid() { printf '10001\n'; }
sleep() {
  if [ "$BREAK_AT" = late ]; then
    local id slot
    id="$(printf '%064d' 99)" slot="$(container)"
    printf '%s\n' "$slot" > "$STUB_ROOT/ids/$id"
    printf '%s\n' "${BACKUP_PATH##*/}" > "$STUB_ROOT/txn_$id"
    : > "$STUB_ROOT/run_$slot"
  fi
  command sleep "$@"
}
coproc FILE_OP { "$PYTHON" -I -B -c "$FILE_WORKER"; }
exec 7>&"${FILE_OP[1]}" 8<&"${FILE_OP[0]}"
fs() {
  local request="$STUB_ROOT/fs-$BASHPID" status
  if [ "$1" = work-root ]; then [ -d "$2" ]; return; fi
  printf '%s\0' "$@" > "$request.args"
  case "$1" in
    compose-mounts|write) cat > "$request.in" ;;
    *) : > "$request.in" ;;
  esac
  printf '%s\n' "$request" >&7
  read -r status <&8 || return 1
  cat "$request.out"
  cat "$request.err" >&2
  rm -f -- "$request.args" "$request.in" "$request.out" "$request.err"
  [ "$status" = 0 ] || return 1
  if [ "$BREAK_AT" = stage ] && [ "$1" = compose-rollback-save ]; then kill -KILL "$$"; fi
}
die() { printf '%s\n' "$*" >&2; exit 1; }
warn() { printf '%s\n' "$*" >&2; }
say() { printf '%s\n' "$*"; }
docker() {
  command docker "$@" || return 1
  if [ "$BREAK_AT" = rollback ] && [[ "$*" = *' up --no-start --no-build --no-deps --no-recreate '* ]]; then
    kill -KILL "$$"
  fi
}
guarded_docker() { docker "$@"; }
healthy() { [ -e "$STUB_ROOT/run_$(service)" ]; }
replay_root "$ROLE"
'''


def b1b_replay(env, role, *, interrupt=""):
    return subprocess.run(["bash", "-c", B1B_REPLAY], check=False, capture_output=True, text=True, timeout=30,
                          env={**env, "TOOLS": str(SHELL.parent), "PYTHON": sys.executable,
                               "REPLAY_ROLE": role, "BREAK_AT": interrupt, "SHAZZZBOT_INSTALL_ROLE": role,
                               "FILE_WORKER": B1B_FILE_WORKER, "SHAZZZBOT_REPLAY_SETTLE": "0"})


def seed_b1b(env, monkeypatch, role, method, phase):
    from tools import setup_compose_recovery

    root = Path(env["STUB_ROOT"])
    app, helper, backups = (Path(env[key]) for key in (
        "SHAZZZBOT_APP_DIR", "SHAZZZBOT_HELPER_DIR", "SHAZZZBOT_BACKUP_DIR"))
    for path in (app, helper, backups, root / "work", root / "ids"):
        path.mkdir(mode=0o700)
    install_id = "a" * 32
    env["SHAZZZBOT_INSTALL_ID"] = install_id
    monkeypatch.setenv("SHAZZZBOT_MACHINE_ID", env["SHAZZZBOT_MACHINE_ID"])
    (root / "owner").write_text(install_id)
    (root / "image").touch()
    (root / "net").touch()
    prior = phase in {"file", "build", "partial-upgrade", "ready", "stage", "rollback"}
    committed = phase == "commit"
    service_changed = phase not in {"pending", "file", "build"}
    project, slots = journal.launch_slots(role, method)
    compose = "compose.relay.yaml" if role == "relay" and method == "compose-build" else "compose.yaml"
    pins = {slot: f"sha256:{i:064x}" for i, slot in enumerate(slots, 1)}
    old = {slot: f"{i:064x}" for i, slot in enumerate(slots, 16)}
    current = {slot: f"{i:064x}" for i, slot in enumerate(slots, 32)}
    labels = '    labels: {org.shazzzbot.install: "${SHAZZZBOT_INSTALL_ID}"}\n'
    rows = []
    content = "services:\n"
    relay_ports = role == "relay" and phase in {"stage", "rollback"}
    for slot in slots:
        volumes = ["      - ./data:/data"] if slot != "docker-proxy" else []
        if slot == "shazzzbot":
            volumes.append("      - ./config.toml:/config/config.toml:ro")
        content += f"  {slot}:\n    image: {pins[slot]}\n{labels}"
        if volumes:
            content += "    volumes:\n" + "\n".join(volumes) + "\n"
        if relay_ports:
            content += '    ports:\n      - "${RELAY_BIND}:8443:8443"\n'
        if prior:
            state = "exited" if phase == "partial-upgrade" and slot == "docker-proxy" else "running"
            row = f"service {slot} {old[slot]} {pins[slot]} {state}"
            if project:
                binds = [] if slot == "docker-proxy" else [mount(app / "data", "/data")]
                if slot == "shazzzbot":
                    binds.append(mount(app / "config.toml", "/config/config.toml", rw=False))
                ports = {"8443/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8443"}]} if relay_ports else None
                launch = json.dumps({"mounts": binds, "ports": ports}).encode()
                row += " " + " ".join(setup_compose_recovery.fingerprints(launch, app))
            rows.append(row)
        else:
            rows.append(f"service {slot} absent")
    old_files = {".env": b"RELAY_BIND=127.0.0.1\n" if relay_ports else b"# original settings\n"}
    if role == "bot":
        old_files["config.toml"] = b'config_format = 2\n[host]\nsource = "files"\n'
    if project:
        old_files[compose] = content.encode()
    if prior:
        old_files[".setup-state"] = setup_layout.state_data(method, role, "v1.0.0")
    else:
        old_files = {}
    for name, content_bytes in old_files.items():
        setup_files.write_safe(app / name, content_bytes)
    tags = {}
    if method == "compose-build":
        repo = setup_layout.image_repository(install_id)
        tags = {repo + ":dev": f"sha256:{40:064x}", repo + ":prev": f"sha256:{41:064x}"}
        for tag, image in tags.items():
            (root / f"tag_{tag}").write_text(f"sha256:{42:064x}")
            rows.append(f"tag {tag} {image}")
    image, proxy = (list(pins.values()) + [""])[:2] if prior else ("", "")
    folder = setup_transaction.snapshot(app, helper, backups, 2, image, proxy)
    for name in old_files.keys() - {".setup-state"} | {".env"} if phase != "pending" else ():
        setup_transaction.replace(folder, "app", name, old_files.get(name, b"") + b"# candidate\n")
    if phase in {"ready", "commit"}:
        setup_transaction.replace(folder, "app", ".setup-state", setup_layout.state_data(method, role, "v1.1.0"))
    state = values(role=role, method=method, app_dir=str(app), helper_dir=str(helper), backup_root=str(backups),
                   hook_dir="/boot/config/plugins/user.scripts/scripts/shazzzbot-helper", install_id=install_id,
                   docker_sock=env["SHAZZZBOT_DOCKER_SOCK"], st_ref="v1.0.0" if prior else "",
                   old_bot_image=image, old_proxy_image=proxy, build_started=str(int(method == "compose-build")),
                   service_changed=str(int(service_changed)), committed=str(int(committed)))
    txn = folder.name
    if phase not in {"pending", "file"}:
        ctx = {key: state[key] for key in journal.LAUNCH_CONTEXT}
        ctx.update(project=project, compose_file=compose if project else "")
        raw = journal.launch_bytes(txn, ctx, "\n".join(rows))
        setup_files.write_safe(backups / f"launch.{txn}.json", raw)
        state["launch_sha"] = journal.launch_digest(raw)
    setup_files.write_safe(backups / f"journal.{txn}", journal.render(txn, state))
    setup_files.write_safe(backups / "pending", f"{folder}\n".encode())
    machine = setup_files.host_identity()
    setup_files.write_safe(backups / "install-identity.json", json.dumps(
        {"format": 1, "host": machine, "install_id": install_id, "app": str(app)}).encode())
    present = slots if phase in {"commit", "ready", "file", "build"} else slots[:1] if service_changed else ()
    for slot in present:
        identifier = old[slot] if phase in {"file", "build"} else current[slot]
        (root / f"ids/{identifier}").write_text(slot)
        (root / f"image_{identifier}").write_text(pins[slot] if identifier == old[slot] else f"sha256:{43:064x}")
        (root / f"run_{slot}").touch()
        if identifier == current[slot]:
            (root / f"txn_{identifier}").write_text(txn)
        if project:
            (root / f"compose_{slot}").write_text(str(app / compose))
    return root, app, backups, slots, pins, old, current, old_files, tags


@pytest.fixture
def absent_replay(env, monkeypatch):
    _, app, backups, slots, *_ = seed_b1b(env, monkeypatch, "bot", "docker-run", "pending")
    folder = Path((backups / "pending").read_text().strip())
    state = journal.parse((backups / f"journal.{folder.name}").read_bytes(), folder.name)
    state["st_ref"] = "v1.0.0"
    (app / "data").mkdir(mode=0o700)
    setup_files.write_safe(app / "data/state.json", b"retained original")
    setup_files.write_safe(app / ".env", b"# retained settings\n")
    setup_files.write_safe(app / "config.toml", b"config_format = 2\n")
    setup_files.write_safe(app / ".setup-state", setup_layout.state_data("docker-run", "bot", state["st_ref"]))
    monkeypatch.setenv("SHAZZZBOT_INSTALL_ID", state["install_id"])
    setup_files.write_safe(app / ".setup-identity", manage.identity(app, "bot", "docker-run", state["st_ref"]))
    return app, folder, state, slots


def write_absent_replay_launch(folder, state, rows):
    context = {key: state[key] for key in journal.LAUNCH_CONTEXT}
    raw = journal.launch_bytes(folder.name, {**context, "project": "", "compose_file": ""}, "\n".join(rows))
    setup_files.write_safe(folder.parent / f"launch.{folder.name}.json", raw)
    state["launch_sha"] = journal.launch_digest(raw)
    setup_files.write_safe(folder.parent / f"journal.{folder.name}", journal.render(folder.name, state))


def absent_replay_state(app, folder, env):
    files = {path: path.read_bytes() if path.is_file() else None
             for root in (app, folder.parent) for path in root.rglob("*")}
    return files, calls(env)


@pytest.mark.parametrize("fault", ["wrong-app", "wrong-backup-root", "wrong-owner", "wrong-role", "no-previous-ref",
                                   "changed-launch-digest", "occupied-slot"])
def test_data_begin_refuses_invalid_absent_launch_before_staging(env, monkeypatch, absent_replay, fault):
    app, folder, state, slots = absent_replay
    backups = folder.parent
    owner = state["install_id"]
    rows = [f"service {slot} absent" for slot in slots]
    if fault == "occupied-slot":
        image = "sha256:" + "b" * 64
        rows[0] = f"service {slots[0]} {'c' * 64} {image} exited"
        state["old_bot_image"] = image
    write_absent_replay_launch(folder, state, rows)
    binding_changes = {
        "wrong-app": {"app_dir": str(app.with_name("other-app"))},
        "wrong-backup-root": {"backup_root": str(backups.with_name("other-backups"))},
        "wrong-owner": {"install_id": "d" * 32},
        "wrong-role": {"role": "relay"},
        "no-previous-ref": {"st_ref": ""},
        "changed-launch-digest": {"launch_sha": "0" * 64},
    }
    if fault in binding_changes:
        record = journal.render(folder.name, {**state, **binding_changes[fault]})
        setup_files.write_safe(backups / f"journal.{folder.name}", record)
    expected = {
        "changed-launch-digest": "absent launch record digest changed",
        "occupied-slot": "the recorded launch has an occupied slot",
    }.get(fault, "absent launch does not match the retained installation")
    before = absent_replay_state(app, folder, env)
    monkeypatch.setattr(setup_data, "preflight", lambda *_args: pytest.fail("staging began after refusing the launch"))

    with pytest.raises(ValueError) as refused:
        manage.manage(["data-begin", str(folder), str(app), str(backups), state["helper_dir"], owner, "absent",
                       "bot", str(app / ".env"), str(app / "config.toml"), str(os.geteuid())])
    assert str(refused.value) == expected
    assert absent_replay_state(app, folder, env) == before


def test_absent_launch_restore_dispatch_checks_writers_and_the_restored_path(env, monkeypatch, absent_replay, capsys):
    from tools import setup_data_consumer

    app, folder, state, slots = absent_replay
    owner, uid, store = state["install_id"], os.geteuid(), app / "data"
    write_absent_replay_launch(folder, state, [f"service {slot} absent" for slot in slots])
    rows = []
    monkeypatch.setattr(setup_detect, "data_inventory", lambda: rows)
    assert manage.manage(["data-begin", str(folder), str(app), str(folder.parent), state["helper_dir"], owner,
                          "absent", "bot", str(app / ".env"), str(app / "config.toml"), str(uid)]) is None
    intent = setup_transaction.manifest(folder)["app_data"]
    assert (intent["uid"], intent["binds"]["/data"], intent["omit"]) == (uid, str(store), [])
    before = absent_replay_state(app, folder, env)
    for action in ("data-check-restore", "data-restored"):
        assert manage.manage([action, str(folder), "absent"]) is None
    rows.append({**container("b" * 64, [mount(store, rw=False)], install="c" * 32, state="exited"),
                 "name": "/shazzzbot-proxy"})
    with pytest.raises(ValueError) as refused:
        manage.manage(["data-check-restore", str(folder), "absent"])
    assert str(refused.value) == f"Docker container {'b' * 12} can access {store}; data operation refused"
    rows.clear()
    retained = setup_data_consumer.selected(app, owner, uid)
    monkeypatch.setattr(setup_data_consumer, "retained", lambda *_args: replace(retained, name=f"data.{TXN}"))
    with pytest.raises(ValueError, match=r"^restored data differs from the retained launch$"):
        manage.manage(["data-restored", str(folder), "absent"])
    assert capsys.readouterr() == ("", "")
    assert absent_replay_state(app, folder, env) == before


@pytest.mark.parametrize(("role", "method", "phase"), [
    ("bot", "compose-image", "file"),
    ("bot", "compose-image", "partial-upgrade"),
    ("bot", "compose-image", "ready"),
    ("bot", "compose-build", "build"),
    ("relay", "compose-image", "stage"),
    ("relay", "compose-build", "rollback"),
    ("relay", "compose-image", "pending"),
    ("bot", "compose-image", "partial-fresh"),
    ("bot", "docker-run", "partial-fresh"),
    ("relay", "docker-run", "partial-fresh"),
    ("bot", "bot-only", "commit"),
])
def test_b1b_interruption_matrix(env, monkeypatch, role, method, phase):
    root, app, backups, slots, pins, old, current, old_files, tags = seed_b1b(env, monkeypatch, role, method, phase)
    if phase in {"stage", "rollback"}:
        interrupted = b1b_replay(env, role, interrupt=phase)
        assert interrupted.returncode == -9, interrupted.stdout + interrupted.stderr
        assert (backups / "pending").is_file()
        rollback_file, = backups.glob("rollback-compose.*.yaml")
        assert b'"host_ip": "0.0.0.0"' in rollback_file.read_bytes()
        folder = Path((backups / "pending").read_text().strip())
        saved_journal = journal.parse((backups / f"journal.{folder.name}").read_bytes(), folder.name)
        digest = journal.launch_digest(rollback_file.read_bytes()) if phase == "rollback" else ""
        assert saved_journal["compose_restore_sha"] == digest
    result = b1b_replay(env, role)
    assert result.returncode == 0, result.stdout + result.stderr
    saved = calls(env)
    assert b1b_replay(env, role).returncode == 0
    assert calls(env) == saved
    assert not any(p.name == "pending" or p.name.startswith(("journal.", "launch.", "rollback-compose."))
                   for p in backups.iterdir())
    assert not any(line.startswith(("pull ", "build ")) or " pull -q" in line for line in saved.splitlines())
    assert (root / "net").exists()
    if phase == "commit":
        assert (app / ".env").read_bytes() == b"# candidate\n"
        assert json.loads((app / ".setup-state").read_bytes())["ref"] == "v1.1.0"
        assert {p.name for p in (root / "ids").iterdir()} == set(current.values())
        assert "rm " not in saved
    elif not old_files:
        assert not (app / ".env").exists()
        assert not list((root / "ids").iterdir())
    else:
        assert {name: (app / name).read_bytes() for name in old_files} == old_files
        for path in (root / "ids").iterdir():
            slot = path.read_text().strip()
            assert (root / f"image_{path.name}").read_text().strip() == pins[slot]
            stopped = phase == "partial-upgrade" and slot == "docker-proxy"
            assert (root / f"stopped_{slot}" if stopped else root / f"run_{slot}").exists()
            if phase in {"stage", "rollback"}:
                active = json.loads((root / f"runtime_{path.name}").read_bytes())
                assert active["ports"] == {"8443/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8443"}]}
        assert {p.read_text().strip() for p in (root / "ids").iterdir()} == set(slots)
        if phase in {"file", "build"}:
            assert {p.name for p in (root / "ids").iterdir()} == set(old.values())
            assert "rm " not in saved and " up " not in saved
    for tag, image in tags.items():
        assert (root / f"tag_{tag}").read_text().strip() == image


@pytest.mark.parametrize("damage", ["rollback-yaml", "local-image", "local-tag"])
def test_b1b_refuses_unverifiable_rollback_before_touching_the_app(env, monkeypatch, damage):
    phase = {"rollback-yaml": "rollback", "local-image": "partial-upgrade", "local-tag": "build"}[damage]
    method = "compose-build" if phase != "partial-upgrade" else "compose-image"
    root, app, backups, slots, pins, _, _, old_files, tags = seed_b1b(env, monkeypatch, "bot", method, phase)
    if damage == "rollback-yaml":
        interrupted = b1b_replay(env, "bot", interrupt="rollback")
        assert interrupted.returncode == -9, interrupted.stdout + interrupted.stderr
        yaml, = backups.glob("rollback-compose.*.yaml")
        yaml.write_bytes(yaml.read_bytes() + b"# changed\n")
        expected = "Compose rollback file digest mismatch"
    elif damage == "local-image":
        (root / "missing-image").write_text(pins[slots[0]])
        expected = f"Missing recorded image {pins[slots[0]]}"
    else:
        tag = next(iter(tags))
        (root / f"tag_{tag}").unlink()
        expected = f"Missing recorded tag {tag}"
    originals = {key: (app / key).read_bytes() for key in old_files}
    before = calls(env)
    result = b1b_replay(env, "bot")
    assert result.returncode == 1 and expected in result.stderr, result.stdout + result.stderr
    assert (backups / "pending").exists()
    assert {key: (app / key).read_bytes() for key in old_files} == originals
    actions = calls(env)[len(before):].splitlines()
    assert not any(line.startswith(("rm ", "start ", "tag ")) or " up " in line for line in actions)


def test_b1b_settle_retains_pending_when_a_late_candidate_appears(env, monkeypatch):
    root, app, backups, _, _, _, _, _, _ = seed_b1b(env, monkeypatch, "relay", "docker-run", "partial-fresh")
    result = b1b_replay(env, "relay", interrupt="late")
    assert result.returncode == 1, result.stdout + result.stderr
    assert (backups / "pending").is_file()
    assert (app / ".env").read_bytes() == b"# candidate\n"
    assert {p.read_text().strip() for p in (root / "ids").iterdir()} == {"shazzzbot-relay"}
    complete = b1b_replay(env, "relay")
    assert complete.returncode == 0, complete.stdout + complete.stderr
    assert not (backups / "pending").exists()
    assert not (app / ".env").exists()
    assert not list((root / "ids").iterdir())
