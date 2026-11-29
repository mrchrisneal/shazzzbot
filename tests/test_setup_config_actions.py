import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.setup_shkit import needs_api
from tools.setup_schema import audit

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HELPER_DIR = "/mnt/user/appdata/shazzzbot-helper"
DEFAULT_HOOK_DIR = "/boot/config/plugins/user.scripts/scripts/shazzzbot-helper"
BOT_ID, PROXY_ID = "1" * 64, "2" * 64
BASE = b'config_format = 1\nguild_id = 1\n[[outputs]]\nchannel = 2\n'
API_CONFIG = BASE + b'[host]\nsource = "api"\n[unraid_api]\nurl = "https://unraid.example"\n'


@pytest.fixture
def home(tmp_path):
    tmp_path.chmod(0o700)
    app = tmp_path / "app"
    app.mkdir(mode=0o700)
    (app / "config.toml").write_bytes(BASE)
    (app / "config.toml").chmod(0o600)
    (app / ".env").write_text("DISCORD_TOKEN=example-placeholder\n")
    (app / ".env").chmod(0o600)
    return app


@needs_api
@pytest.mark.parametrize(("missing", "probe"), [
    ("supplied", "activate"), ("supplied", "helper"), ("supplied", "bad-helper"), ("supplied", "fail"),
    ("supplied", "pinned"), ("supplied", "unpinned"), ("supplied", "changed"),
    (".env", "fail"), ("config.toml", "fail"), ("config.toml", "helper"),
])
def test_setup_stages_api_pairs_but_does_not_publish_them_before_preflight(home, missing, probe):
    staging = home.parent / "staging"
    staging.mkdir(mode=0o700)
    key = "fixture-private-value"
    env_doc = f"DISCORD_TOKEN=example-placeholder\nUNRAID_API_KEY={key}\n".encode()
    submitted = staging / "submitted"
    submitted.mkdir(mode=0o700)
    if missing != "supplied":
        (home / missing).unlink()
    for name, content in ((".env", env_doc), ("config.toml", API_CONFIG)):
        if probe in {"pinned", "unpinned"}:
            content += (b'\n[helper]\nsocket = "/run/shazzzbot-helper/helper.sock"\n'
                        b'key_env = "SHAZZZBOT_HELPER_KEY"\n' if name == "config.toml"
                        else b"SHAZZZBOT_HELPER_KEY=" + b"a" * 32 + b"\n")
        folder = submitted if missing in ("supplied", name) else home
        path = folder / name
        path.write_bytes(content)
        path.chmod(0o600)
    before = {file.name: file.read_bytes() for file in home.iterdir()}
    helper = home.parent / "helper"
    journal_tool = home.parent / "journal.py"
    if probe == "bad-helper":
        from tools import setup_transaction as transaction

        helper.mkdir(mode=0o700)
        baseline = helper / "config.json"
        baseline.write_bytes(b"original helper config")
        baseline.chmod(0o600)
        folder = transaction.snapshot(home, helper, home.parent / "backup", 1)
        manifest = transaction.manifest(folder)
        info = helper.stat()
        manifest["helper_inode"] = [info.st_dev, info.st_ino]
        transaction.save(folder, manifest)
        journal_tool.write_text("""
import sys

sys.path.insert(0, sys.argv[1])
from shazzzbot.helper import footprint
from tools import setup_files, setup_manage

footprint.open_home = lambda path: setup_files.opened(path, directory=True)
setup_manage.manage(sys.argv[2:])
""")
    else:
        folder = home.parent / "unused"
    script = r'''
set -euo pipefail
umask 077
source "$SETUP_HOME/tools/setup_prereqs.sh"
source "$SETUP_HOME/tools/setup_configure.sh"
source "$SETUP_HOME/tools/setup_source.sh"
bounded() { "$@"; }
docker() { echo "unexpected Docker call"; exit 90; }
dry() { return 1; }
temp_in() { TMPF="$(mktemp "$@")"; }
ensure_image() { :; }
mark_mutation() { :; }
say() { :; }
die() { echo "$*" >&2; exit 1; }
stop_helper() { :; }
HELPER_CHANGED=0 HELPER_WAS_RUNNING=0 SERVICE_CHANGED=0 ST_REF="" OLD_BOT_IMAGE="" PREV_READY=0
if [ "$PROBE_RESULT" = bad-helper ]; then
  trap 'rc=$?; if [ "$rc" != 0 ]; then rollback; fi; exit "$rc"' EXIT
fi
replace_file() {
  case "$PROBE_RESULT" in
    activate|helper|pinned|changed) cat > "$1" ;;
    *) echo "unexpected publication"; exit 91 ;;
  esac
}
watch_file() { :; }
seal_file() { :; }
probe_api_candidate() {
  [ -f "$1/config.toml" ] && [ -f "$1/.env" ] || exit 92
  echo "staged API probe ran"
  [ "$PROBE_RESULT" != fail ]
}
install_helper() {
  [[ "$PROBE_RESULT" = *helper ]] && [ "$1" = api ] && [ -f "$2" ] || exit 93
  if [ "$PROBE_RESULT" = bad-helper ]; then
    fs replace "$BACKUP_PATH" helper config.json <<< 'candidate helper config'
    HELPER_CHANGED=1
  fi
  echo 'installed API helper'
}
helper_wire_env() {
  [[ "$PROBE_RESULT" = *helper ]] && [ "$2" = attach ] || exit 94
  printf '%s\n' '' '[helper]' 'socket = "/run/shazzzbot-helper/helper.sock"' \
    'key_env = "SHAZZZBOT_HELPER_KEY"' >> "$1/config.toml"
  if [ "$PROBE_RESULT" = bad-helper ]; then printf '\nSHAZZZBOT_HELPER_KEY=short\n' >> "$1/.env"
  else printf '\nSHAZZZBOT_HELPER_KEY=%032d\n' 0 >> "$1/.env"; fi
}
helper_inspect() {
  [ "$1" = profile ] && [ "$3" = api ] && [ "$4" = pinned ] || exit 95
  echo "checking existing helper pin"
  [ "$PROBE_RESULT" != unpinned ]
}
fs() {
  case "$1" in
    restore-answers) cp -- "$CONFIG_SOURCE/$OPERATION" "$3/$OPERATION" ;;
    resolve-helper) printf '%s\n' "$2" ;;
    replace|restore) bounded "$SHAZZZBOT_WIZARD_PYTHON" -I -B "$JOURNAL_TOOL" "$SETUP_HOME" "$@" ;;
    *) bounded "$SHAZZZBOT_WIZARD_PYTHON" -I -B "$SETUP_HOME/tools/setup_manage.py" "$@" ;;
  esac
}
validate_runtime_paths() { :; }
if [ "$OPERATION" = supplied ]; then
  ship_configs
  printf 'preflight-only=%s\n' "$API_PREFLIGHT_ONLY"
  if [ "$PROBE_RESULT" = changed ]; then printf '\n' >> "$APP_DIR/config.toml"; fi
  validate_configs
else
  create_configs
  validate_configs
fi
'''
    env = {**os.environ, "SETUP_HOME": str(ROOT), "SRC": str(ROOT), "APP_DIR": str(home),
           "WORK_ROOT": str(staging), "BACKUP_ROOT": str(home.parent / "backup"),
           "HELPER_DIR": str(helper), "BACKUP_PATH": str(folder), "JOURNAL_TOOL": str(journal_tool),
           "CONFIG_SOURCE": str(submitted), "OPERATION": missing, "ROLE": "bot", "MODE": "setup",
           "METHOD": "compose-image", "ACTION": "repair",
           "HELPER": "no" if probe in {"activate", "pinned", "unpinned", "changed"} else "yes",
           "PROBE_RESULT": probe, "UNATTENDED": "1", "REQUIRE_ROOT": "0",
           "SHAZZZBOT_INSTALL_ROLE": "bot", "SHAZZZBOT_INSTALL_ID": "a" * 32,
           "SHAZZZBOT_WIZARD_PYTHON": sys.executable}
    result = subprocess.run(["bash", "-c", script], env=env, capture_output=True,
                            text=True, timeout=20, check=False)
    assert "staged API probe ran" in result.stdout
    assert key not in result.stdout + result.stderr
    assert result.stdout.count("staged API probe ran") == 1
    if probe in {"activate", "helper", "pinned"}:
        assert result.returncode == 0, result.stderr
        if missing == "supplied":
            assert "preflight-only=0" in result.stdout
        installed = (home / "config.toml").read_bytes()
        if probe == "helper":
            assert result.stdout.index("staged API probe ran") < result.stdout.index("installed API helper")
            assert installed.startswith(API_CONFIG) and b"[helper]" in installed
        elif probe == "pinned":
            assert "checking existing helper pin" in result.stdout and "installed API helper" not in result.stdout
            assert installed == (submitted / "config.toml").read_bytes()
        else:
            assert installed == API_CONFIG
        assert key.encode() in (home / ".env").read_bytes()
        return
    assert result.returncode == 1
    if probe == "changed":
        assert "API candidate changed during setup" in result.stderr
        return
    if probe == "bad-helper":
        assert "config validation failed" in result.stderr and "installed API helper" in result.stdout
        assert (helper / "config.json").read_bytes() == b"original helper config"
    elif probe == "unpinned":
        assert "missing pin" in result.stderr and "installed API helper" not in result.stdout
    else:
        assert "preflight refused the candidate" in result.stderr and "installed API helper" not in result.stdout
    assert {file.name: file.read_bytes() for file in home.iterdir()} == before


def invoke(home, operation, **extra):
    bin_dir = home.parent / "bin"
    bin_dir.mkdir(mode=0o700, exist_ok=True)
    docker = bin_dir / "docker"
    docker.write_text('''#!/usr/bin/env python3
import json
import os
import subprocess
import sys

with open(os.environ["EVENTS"], "a") as stream:
    stream.write("docker" + "".join(" <" + arg + ">" for arg in sys.argv[1:]) + "\\n")
if os.environ.get("DOCKER_RUN_FAIL") == "1":
    raise SystemExit(1)
data = json.load(sys.stdin)
with open(os.environ["PAYLOAD"], "w") as stream:
    json.dump(data, stream)
code = sys.argv[-1].replace('"/setup"', repr(os.environ["SETUP_HOME"]))
subprocess.run([sys.executable, "-I", "-B", "-c", code], input=json.dumps(data).encode(), check=True, timeout=10)
''')
    docker.chmod(0o700)
    env = {**os.environ, "APP_DIR": str(home), "SETUP_HOME": str(ROOT), "ROLE": "bot", "METHOD": "compose-image",
           "DRY_RUN": "0", "BACKUP_ROOT": str(home.parent / "backups"), "COMMITTED": "0", "CONFIG_CURRENT": "0",
           "ST_REF": "v1.0.0", "OLD_BOT_IMAGE": "sha256:" + "a" * 64,
           "PROJECT": "shazzzbot", "INSTALL_ID": "a" * 32, "BOT_ID": BOT_ID, "PROXY_ID": PROXY_ID,
           "SHAZZZBOT_WIZARD_PYTHON": sys.executable, "EVENTS": str(home.parent / "events"),
           "SHAZZZBOT_HELPER_INSTALLING": "0", "HELPER_ONLY": "0",
           "HELPER_DIR": DEFAULT_HELPER_DIR, "DEFAULT_HELPER_DIR": DEFAULT_HELPER_DIR,
           "HOOK_DIR": DEFAULT_HOOK_DIR, "DEFAULT_HOOK_DIR": DEFAULT_HOOK_DIR,
           "PAYLOAD": str(home.parent / "payload.json"), "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
           **extra}
    script = r'''
set -euo pipefail
source "$SETUP_HOME/tools/setup_journal.sh"
source "$SETUP_HOME/tools/setup_prereqs.sh"
source "$SETUP_HOME/tools/setup_deploy.sh"
source "$SETUP_HOME/tools/setup_compose_recovery.sh"
say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
dry() { [ "$DRY_RUN" = 1 ]; }
plan() { printf '[dry-run] %s\n' "$*"; }
bounded() { "$@"; }
journal_fs() {
  python3 -I -B - "$SETUP_HOME" "$@" <<'PYTHON'
import sys
sys.path.insert(0, sys.argv[1])
from tools.setup_manage import manage
manage(sys.argv[2:])
PYTHON
}
mark_mutation() {
  echo backup >> "$EVENTS"
  BACKUP_PATH="$(journal_fs backup "$APP_DIR" "$APP_DIR/helper" "$BACKUP_ROOT" 2)"
  printf '%s\n' "$BACKUP_PATH" > "$BACKUP_ROOT/pending"
}
watch_file() {
  printf 'watch %s\n' "${1##*/}" >> "$EVENTS"
  journal_fs watch "$BACKUP_PATH" app "${1##*/}"
}
if [ -n "${LAUNCH_ROWS:-}" ]; then
  load_recorded_launch() { mapfile -t launch_services <<< "$LAUNCH_ROWS"; launch_tags=(); }
fi
launch_guard() {
  mark_mutation
  if [ -n "${CANDIDATE:-}" ]; then
    watch_file "$APP_DIR/compose.yaml"
    printf '%s\n' "$CANDIDATE" > "$APP_DIR/compose.yaml"
  fi
  [ -z "${TAMPER:-}" ] || printf 'tampered\n' > "$BACKUP_PATH/app/compose.yaml"
  compose_rollback_ready
}
stage_compose_rollback() { printf 'stage %s\n' "$1" >> "$EVENTS"; [ -z "${SPEC_MISMATCH:-}" ]; }
seal_file() {
  printf 'seal %s\n' "${1##*/}" >> "$EVENTS"
  journal_fs seal "$BACKUP_PATH" app "${1##*/}"
}
replace_file() { cat > "$1"; }
fs() {
  printf 'fs %s\n' "$*" >> "$EVENTS"
  if [ "$1" = prior-file ]; then journal_fs "$@"; return; fi
  printf 'current identity\n'
}
docker() {
  printf 'docker' >> "$EVENTS"
  printf ' <%s>' "$@" >> "$EVENTS"
  printf '\n' >> "$EVENTS"
  [ "${DOCKER_FAIL:-0}" != 1 ] || return 1
  if [ "$1" = run ]; then [ "${DOCKER_RUN_FAIL:-0}" != 1 ]; return; fi
  if [ "$1" = ps ]; then
    case "$*" in
      *name=*) [ -z "${NAME_ROW:-}" ] || printf '%s\n' "$NAME_ROW" ;;
      *service=docker-proxy*) [ -z "${PROXY_IDS-$PROXY_ID}" ] || printf '%s\n' "${PROXY_IDS-$PROXY_ID}" ;;
      *) [ -z "${BOT_IDS-$BOT_ID}" ] || printf '%s\n' "${BOT_IDS-$BOT_ID}" ;;
    esac
  elif [ "$1" = inspect ]; then
    case "$*" in
      *org.shazzzbot.install*) printf '%s\n' "${DOCKER_OWNER:-$INSTALL_ID}" ;;
      *) printf 'sha256:%s\n' aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa ;;
    esac
  fi
}
container() { echo shazzzbot; }
service() { echo shazzzbot; }
compose_file() { echo compose.yaml; }
compose() { printf 'compose %s\n' "$*" >> "$EVENTS"; return 1; }
"$1"
printf 'committed=%s current=%s\n' "$COMMITTED" "$CONFIG_CURRENT"
'''
    return subprocess.run(["bash", "-c", script, "test", operation], env=env, capture_output=True,
                          text=True, check=False, timeout=15)


def events(home):
    path = home.parent / "events"
    return path.read_text() if path.exists() else ""


def test_audit_is_read_only_and_reports_schema_errors(home):
    original = (home / "config.toml").read_bytes()
    result = invoke(home, "audit_configuration")
    assert result.returncode == 0, result.stderr
    assert "+ interval = 10 (commented)" in result.stdout and "current=0" in result.stdout
    assert (home / "config.toml").read_bytes() == original
    assert events(home) == ""
    (home / "config.toml").write_bytes(b'config_format = 1\nguild_id = 1\nintervl = 10\n')
    result = invoke(home, "audit_configuration")
    assert result.returncode == 1 and "did you mean" in result.stdout
    assert events(home) == ""


@pytest.mark.parametrize("case", ["relay", "missing", "untrusted"])
def test_audit_handles_nonbot_missing_and_untrusted_configs(home, case):
    extra = {}
    if case == "relay":
        extra["ROLE"] = "relay"
    elif case == "missing":
        (home / "config.toml").unlink()
    else:
        (home / "config.toml").chmod(0o666)
    result = invoke(home, "audit_configuration", **extra)
    assert result.returncode == (1 if case == "untrusted" else 0)
    assert events(home) == ""


def test_host_migration_uses_backup_then_seals_config_and_identity(home):
    result = invoke(home, "migrate_configuration")
    assert result.returncode == 0, result.stderr
    assert (home / "config.toml").read_bytes() == audit(BASE).candidate
    assert next(home.glob("config.toml.bak-*")).read_bytes() == BASE
    assert (home / ".env").read_text() == "DISCORD_TOKEN=example-placeholder\n"
    logged = events(home)
    assert logged.startswith("backup\nwatch config.toml\nseal config.toml\nwatch .setup-identity\n")
    assert "fs identity-data " in logged and " bot compose-image v1.0.0\n" in logged
    assert logged.endswith("seal .setup-identity\n")
    assert "committed=1" in result.stdout
    assert not (home.parent / "backups" / "pending").exists()
    assert "containers were left unchanged" in result.stdout


@pytest.mark.parametrize("dry", ["0", "1"])
def test_current_or_dry_migration_does_not_touch_files(home, dry):
    if dry == "0":
        (home / "config.toml").write_bytes(audit(BASE).candidate)
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in home.iterdir()}
    result = invoke(home, "migrate_configuration", DRY_RUN=dry)
    assert result.returncode == 0, result.stderr
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in home.iterdir()} == before
    assert events(home) == ""
    assert not (home.parent / "backups").exists()
    assert "[dry-run]" in result.stdout if dry == "1" else "nothing to change" in result.stdout


@pytest.mark.parametrize("case, message", [
    ("relay", "only available for bot"),
    ("missing", "needs existing"),
    ("invalid", "config errors"),
    ("image", "installed bot image locally"),
    ("no-image", "installed bot image locally"),
])
def test_refused_migration_never_starts_a_transaction(home, case, message):
    extra = {}
    if case == "relay":
        extra["ROLE"] = "relay"
    elif case == "missing":
        (home / ".env").unlink()
    elif case == "invalid":
        (home / "config.toml").write_bytes(b"intervl = 10\n")
    else:
        extra.update(SHAZZZBOT_WIZARD_PYTHON="", DOCKER_FAIL="1")
        if case == "no-image":
            extra["OLD_BOT_IMAGE"] = ""
    result = invoke(home, "migrate_configuration", **extra)
    assert result.returncode != 0 and message in result.stderr
    assert "backup" not in events(home)


def test_container_migration_has_no_network_or_pulls_and_uses_existing_image(home):
    os.chown(home / "config.toml", 10001, 10001)
    result = invoke(home, "migrate_configuration", SHAZZZBOT_WIZARD_PYTHON="")
    assert result.returncode == 0, result.stderr
    logged = events(home)
    assert "<image> <inspect> <sha256:" in logged
    assert "<run> <--rm> <-i> <--read-only> <--network> <none>" in logged
    assert "<--cap-drop> <ALL> <--security-opt> <no-new-privileges:true> <--user> <0>" in logged
    assert f"<{ROOT}:/setup:ro>" in logged and f"<{home}:" not in logged
    assert "<--cap-add>" not in logged and "/candidate" not in logged
    assert "example-placeholder" not in logged
    assert (home / "config.toml").read_bytes() == audit(BASE).candidate
    assert (home / "config.toml").stat().st_uid == 10001
    assert next(home.glob("config.toml.bak-*")).read_bytes() == BASE
    assert next(home.glob("config.toml.bak-*")).stat().st_uid == 0
    import json

    payload = json.loads((home.parent / "payload.json").read_text())
    assert payload == {"config": audit(BASE).candidate.decode(), "env": "DISCORD_TOKEN=example-placeholder\n"}
    assert "<pull>" not in logged and "<stop>" not in logged and "<restart>" not in logged


def test_cli_failure_keeps_transaction_pending_and_does_not_refresh_identity(home):
    (home / ".env").write_bytes(b"")
    result = invoke(home, "migrate_configuration")
    assert result.returncode != 0 and "config migration failed" in result.stderr
    assert events(home) == "backup\nwatch config.toml\n"
    assert (home.parent / "backups" / "pending").exists()
    assert not (home / ".setup-identity").exists()
    assert (home / "config.toml").read_bytes() == BASE


def test_container_cli_failure_does_not_report_committed(home):
    result = invoke(home, "migrate_configuration", SHAZZZBOT_WIZARD_PYTHON="", DOCKER_RUN_FAIL="1")
    assert result.returncode != 0 and "config migration failed" in result.stderr
    assert "seal config.toml" not in events(home)
    assert (home.parent / "backups" / "pending").exists()
    assert (home / "config.toml").read_bytes() == BASE


REPLACED = ("<stop>", "<rm>", "<rename>", "<create>", "<start>", "compose ")


@pytest.mark.parametrize("action", ["repair", "upgrade", "reinstall"])
def test_missing_compose_with_empty_slots_takes_the_absent_launch_path(home, action):
    result = invoke(home, "capture_images", ACTION=action, ST_METHOD="compose-image", BOT_IDS="", PROXY_IDS="")
    assert result.returncode == 0, result.stderr
    logged = events(home)
    assert ("<label=com.docker.compose.project=shazzzbot> <--filter> "
            "<label=com.docker.compose.service=shazzzbot>") in logged
    assert "<label=com.docker.compose.service=docker-proxy>" in logged
    assert "<{{.Image}}>" not in logged and not any(word in logged for word in REPLACED)


@pytest.mark.parametrize(("action", "occupied"), [
    ("repair", "both"), ("upgrade", "both"), ("reinstall", "both"), ("upgrade", "proxy"), ("reinstall", "app")])
def test_missing_compose_refuses_occupied_slots_it_cannot_roll_back(home, action, occupied):
    extra = {"ACTION": action, "ST_METHOD": "compose-image"}
    if occupied == "proxy":
        extra["BOT_IDS"] = ""
    elif occupied == "app":
        extra["PROXY_IDS"] = ""
    result = invoke(home, "capture_images", **extra)
    assert result.returncode != 0
    slot = "docker-proxy" if occupied != "app" else "shazzzbot"
    assert f"compose.yaml is missing and the recorded Compose slot {slot} is occupied" in result.stderr
    assert f"bash {ROOT}/setup.sh --uninstall --role bot --dir {home}" in result.stderr
    assert f"bash {ROOT}/setup.sh --action reinstall --role bot --dir {home}" in result.stderr
    logged = events(home)
    assert "<{{.Image}}>" not in logged and not any(word in logged for word in REPLACED)


def test_migrate_with_missing_compose_captures_owned_images_without_touching_the_deployment(home):
    result = invoke(home, "capture_images", ACTION="migrate", ST_METHOD="compose-image")
    assert result.returncode == 0, result.stderr
    logged = events(home)
    for name in (BOT_ID, PROXY_ID):
        ownership = f'<--format> <{{{{index .Config.Labels "org.shazzzbot.install"}}}}> <{name}>'
        image = f'<--format> <{{{{.Image}}}}> <{name}>'
        assert logged.index(ownership) < logged.index(image)
    assert not any(word in logged for word in REPLACED)


@pytest.mark.parametrize("case", ["multiple", "malformed", "unmatched-name", "unowned", "has-compose"])
def test_partial_container_fallback_refuses_ambiguity_and_foreign_members(home, case):
    extra = {"ACTION": "migrate", "ST_METHOD": "compose-image"}
    if case == "multiple":
        extra["BOT_IDS"] = f"{BOT_ID}\n{'3' * 64}"
    elif case == "malformed":
        extra["BOT_IDS"] = "bot-id"
    elif case == "unmatched-name":
        extra["NAME_ROW"] = f"{'4' * 64} running"
    elif case == "unowned":
        extra["DOCKER_OWNER"] = "b" * 32
    else:
        (home / "compose.yaml").write_text("owned compose file\n")
    result = invoke(home, "capture_images", **extra)
    assert result.returncode != 0
    assert ("not owned by this install" if case == "unowned" else "cannot identify current service") in result.stderr
    assert "<{{.Image}}>" not in events(home)


def test_refusal_commands_quote_the_install_path(home):
    odd = home.parent / "my app;x"
    result = invoke(home, "capture_images", APP_DIR=str(odd), ACTION="upgrade", ST_METHOD="compose-image")
    quoted = str(odd).replace(" ", "\\ ").replace(";", "\\;")
    assert f"'bash {ROOT}/setup.sh --uninstall --role bot --dir {quoted}'" in result.stderr
    assert f"'bash {ROOT}/setup.sh --action reinstall --role bot --dir {quoted}'" in result.stderr


def test_refusal_commands_carry_nondefault_helper_and_backup_paths(home):
    backups = str(home.parent / "backups")
    result = invoke(home, "capture_images", ACTION="upgrade", ST_METHOD="compose-image",
                    HELPER_DIR="/mnt/cache/my helper", HOOK_DIR="/flash/hook $x", BACKUP_REQUEST=backups)
    prefix = (r"SHAZZZBOT_HELPER_DIR=/mnt/cache/my\ helper SHAZZZBOT_HELPER_HOOK_DIR=/flash/hook\ \$x "
              f"SHAZZZBOT_BACKUP_DIR={backups} bash {ROOT}/setup.sh")
    assert f"'{prefix} --uninstall --role bot --dir {home}'" in result.stderr
    assert f"'{prefix} --action reinstall --role bot --dir {home}'" in result.stderr


ABSENT = "shazzzbot absent - -\ndocker-proxy absent - -"
OCCUPIED = f"shazzzbot absent - -\ndocker-proxy {PROXY_ID} sha256:x running"


@pytest.mark.parametrize(("rows", "prior", "case", "refused"), [
    (ABSENT, None, "none", False),
    (OCCUPIED, "prior compose\n", "unchanged", False),
    (OCCUPIED, "prior compose\n", "replaced", False),
    (OCCUPIED, None, "replaced", True),
    (OCCUPIED, None, "unchanged", True),
    (OCCUPIED, "prior compose\n", "tampered", True),
    (OCCUPIED, "prior compose\n", "mismatch", True),
])
def test_launch_requires_a_verified_prior_compose_file_for_an_occupied_recorded_slot(home, rows, prior, case, refused):
    if prior is not None:
        (home / "compose.yaml").write_text(prior)
    extra = {"LAUNCH_ROWS": rows}
    if case in {"replaced", "tampered"}:
        extra["CANDIDATE"] = "candidate compose"
    if case == "tampered":
        extra["TAMPER"] = "1"
    if case == "mismatch":
        extra["SPEC_MISMATCH"] = "1"
    result = invoke(home, "launch_guard", **extra)
    assert (result.returncode != 0) == refused, result.stderr
    logged = events(home)
    assert ("fs prior-file" in logged) == (rows == OCCUPIED)
    assert ("stage check" in logged) == (rows == OCCUPIED and (not refused or case == "mismatch"))
    if case == "mismatch":
        assert "do not match the containers they launched" in result.stderr
    elif refused:
        assert "A verified prior copy of" in result.stderr
        assert "recorded Compose slot docker-proxy is occupied" in result.stderr
        assert "keep /" in result.stderr and "rerun setup to finish recovery" in result.stderr
    assert not any(word in logged for word in REPLACED)
