import hashlib
import json
import re
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path

from shazzzbot import __version__
from tests import setup_shkit as installer
from tests.test_setup_runtime_layout import shell

__all__ = ["shell"]

env = installer.env
DISCOVER_PY = re.search(r"^DISCOVER_PY='([^']*)'$",
                        (Path(__file__).resolve().parents[1] / "tools/setup_prereqs.sh").read_text(),
                        re.MULTILINE).group(1)


def tree(values):
    files = {}
    for name in ("SHAZZZBOT_APP_DIR", "SHAZZZBOT_BACKUP_DIR", "SHAZZZBOT_LOCK_FILE"):
        root = Path(values[name])
        for path in [root, *root.rglob("*")] if root.is_dir() else [root]:
            if path.exists():
                info = path.stat()
                files[str(path)] = (stat.S_IMODE(info.st_mode), info.st_mtime_ns,
                                    path.read_bytes() if path.is_file() else None)
    return files


def installed(values):
    result = installer.bot(values, "compose-image")
    assert result.returncode == 0, result.stderr
    return installer.runtime_app(values)


def assert_no_deploy(log):
    assert not re.search(r"^(?:run|pull|build|rm|network create|compose .*\b(?:up|pull|rm)\b)", log, re.MULTILINE)


def test_stale_plain_compose_label_gets_read_only_recovery_instructions(env):
    app = installer.runtime_app(env)
    app.mkdir(mode=0o700)
    env_path, identity_path = app / ".env", app / ".setup-identity"
    trusted_id, stale = "a" * 32, "b" * 32
    recorded = {"method": "compose-image", "role": "bot", "ref": "v1.2.3"}
    compose = shutil.copyfile(Path(__file__).resolve().parents[1] / "compose.yaml", app / "compose.yaml")
    files = {"compose.yaml": hashlib.sha256(Path(compose).read_bytes()).hexdigest()}
    for path, content in {
        app / ".setup-state": json.dumps({"format": 1, **recorded}),
        identity_path: json.dumps({"format": 2, **recorded, "app": str(app), "host": "1" * 32,
                                   "install_id": trusted_id, "files": files}),
        env_path: f"DISCORD_TOKEN={installer.TOKEN}\nexport SHAZZZBOT_INSTALL_ID='{stale}'\n",
    }.items():
        path.write_text(content)
        path.chmod(0o600)
    root = Path(env["STUB_ROOT"])
    (root / "owner").write_text(stale)
    (root / "run_shazzzbot").touch()
    (root / "run_docker-proxy").touch()
    docker = root / "bin/docker"
    project_list = '''
  ps)
    if [ "$*" = "ps -aq --filter label=com.docker.compose.project=shazzzbot" ]; then
      register shazzzbot
      register docker-proxy
      exit 0
    fi
'''
    inspect = '''
  container)
    if [ "$2" = inspect ] && [ -f "$s/ids/$last" ]; then exit 0; fi
'''
    docker.write_text(docker.read_text().replace("  ps)\n", project_list, 1).replace("  container)\n", inspect, 1))
    before = env_path.read_bytes(), identity_path.read_bytes()
    for flags in (("--dry-run",), ()):
        previous = installer.calls(env)
        result = installer.bot(env, "compose-image", "--action", "repair", "--yes", *flags)
        assert result.returncode != 0
        assert "not owned by this install" in result.stderr
        assert f"Set SHAZZZBOT_INSTALL_ID in {env_path} to the install_id in {identity_path}" in result.stderr
        assert f"from {app}/compose.yaml with project shazzzbot" in result.stderr
        assert stale not in result.stderr and trusted_id not in result.stderr
        assert (env_path.read_bytes(), identity_path.read_bytes()) == before
        assert (root / "owner").read_text() == stale
        calls = installer.calls(env)[len(previous):]
        assert_no_deploy(calls)
        assert not re.search(r"^(?:create|rename|start|stop|tag|network rm|compose .*\b(?:create|start|stop)\b)",
                             calls, re.MULTILINE)


def test_keep_and_default_current_choice_are_read_only(env):
    installed(env)
    before = tree(env)
    for args, answers in ((["--action", "keep", "--yes"], ""), ([], "1\n"), ([], "")):
        previous = installer.calls(env)
        result = installer.bot(env, "compose-image", *args, stdin=answers)
        assert result.returncode == 0, result.stderr
        assert "nothing to change" in result.stdout or "installation unchanged" in result.stdout
        assert tree(env) == before
        assert_no_deploy(installer.calls(env)[len(previous):])


def test_reinstall_and_menu_upgrade_need_confirmation_before_changes(env):
    installed(env)
    before = tree(env)
    for args, answers in ((["--action", "reinstall"], "n\n"), ([], "2\nn\n")):
        previous = installer.calls(env)
        result = installer.bot(env, "compose-image", *args, stdin=answers)
        assert result.returncode == 0 and "installation unchanged" in result.stdout, result.stderr
        assert tree(env) == before
        assert_no_deploy(installer.calls(env)[len(previous):])


def test_explicit_keep_of_an_unready_install_never_repairs_it(env):
    installed(env)
    Path(env["STUB_ROOT"], "not_ready").touch()
    before = tree(env)
    previous = installer.calls(env)
    result = installer.bot(env, "compose-image", "--action", "keep", "--yes", stdin="")
    assert result.returncode == 0 and "installation unchanged" in result.stdout, result.stderr
    assert "readiness check failed" in result.stdout
    assert tree(env) == before
    assert_no_deploy(installer.calls(env)[len(previous):])


def api_readiness_shell(marker, connection="right", discord="pass"):
    return f'MARKER={marker} CONNECTION={connection} DISCORD={discord}\n' + r'''
ROLE=bot METHOD=bot-only HEALTH_TIMEOUT=0 INSTALL_ID=expected PINNED_IMAGE=fixture-image
installed_mounts() { : "$COMMAND_TIMEOUT"; printf 'api\n'; }
running() { :; }
docker() {
  trace "$*"
  case "$1 $2" in
    'image inspect') printf 'sha256:%064d\n' 1 ;;
    'inspect --format')
      if [[ "$*" == *Config.Image* ]]; then printf 'fixture-image\n'
      else printf 'sha256:%064d\n' 1; fi ;;
    'inspect --type') printf 'expected\n/config/config.toml bind false\n/data bind true\n' ;;
    'exec shazzzbot')
      if [ "${*: -1}" = ready-api ]; then
        case "$MARKER" in
          valid) printf '{"result": "api-ready"}\n' ;;
          wrong) printf '{"result": "ready"}\n' ;;
          multiline) printf '{"result": "api-ready"}\nextra\n' ;;
          blank) printf '{"result": "api-ready"}\n\n' ;;
          error) return 1 ;;
          silent) return 0 ;;
        esac
      else
        [ "$DISCORD" = pass ]
      fi ;;
  esac
}
logs_since() {
  trace "logs $*"
  case "$CONNECTION" in
    right) printf '%s\n' '2026-11-18 11:07:53,909 INFO shazzzbot.connection: Discord connected' ;;
    wrong) printf '%s\n' '2026-11-18 11:07:53,909 INFO shazzzbot.connection: Discord connected suffix' ;;
    file) printf '%s\n' 'logged in as fixture' ;;
    released) printf '%s\n' '2026-11-18 11:07:53,909 INFO shazzzbot: logged in as Shazzzbot#0001' ;;
  esac
}
'''


def test_api_readiness_requires_the_exact_marker_as_well_as_discord_and_the_anchored_log(shell):
    script = api_readiness_shell("valid") + r'''
for entry in valid wrong multiline blank error silent; do
  MARKER="$entry"
  if healthy launch; then printf '%s READY\n' "$entry"; else printf '%s refused\n' "$entry"; fi
done
MARKER=valid
for entry in wrong file; do
  CONNECTION="$entry"
  if healthy launch; then printf 'log %s READY\n' "$entry"; else printf 'log %s refused\n' "$entry"; fi
done
CONNECTION=right DISCORD=fail
if healthy launch; then exit 92; fi
'''
    result, trace = shell(script)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "valid READY", "wrong refused", "multiline refused", "blank refused", "error refused", "silent refused",
        "log wrong refused", "log file refused",
    ]
    assert sum(line.endswith("ready-api") for line in trace) == 8
    assert sum(line.endswith("ready /config/config.toml") for line in trace) == 9
    assert sum(line == "logs launch" for line in trace) == 3
    launcher = f"python -I -B -c {DISCOVER_PY} "
    assert all(launcher in line for line in trace if line.endswith(("ready-api", "ready /config/config.toml")))


def test_the_readiness_launcher_imports_discover_under_isolated_mode():
    root = str(Path(__file__).resolve().parents[1])
    code = DISCOVER_PY.replace('"/app"', repr(root))
    assert code != DISCOVER_PY
    base = {"PATH": "/usr/bin:/bin"}
    for args, rc, message in ((["ready", "/config/config.toml"], 2, "DISCORD_TOKEN is not set"),
                              (["ready-api"], 1, "Unraid API admission is unavailable")):
        result = subprocess.run([sys.executable, "-I", "-B", "-c", code, *args], cwd="/", env=base,
                                capture_output=True, text=True, timeout=60, check=False)
        assert (result.returncode, result.stderr.strip().splitlines()[-1]) == (rc, message), result.stderr


def test_a_rollback_accepts_the_previous_release_line_that_a_new_install_refuses(shell):
    script = api_readiness_shell("valid") + r'''
for entry in released right wrong file; do
  CONNECTION="$entry"
  if healthy launch; then printf 'new %s READY\n' "$entry"; else printf 'new %s refused\n' "$entry"; fi
  if healthy launch previous; then printf 'old %s READY\n' "$entry"; else printf 'old %s refused\n' "$entry"; fi
done
'''
    result, _ = shell(script)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "new released refused", "old released READY", "new right READY", "old right READY",
        "new wrong refused", "old wrong refused", "new file refused", "old file refused",
    ]


def test_running_api_noop_requires_admission_without_replaying_the_startup_log(shell):
    result, trace = shell(api_readiness_shell("valid", connection="wrong") + r'''
ST_METHOD=bot-only ST_ROLE=bot REF=revision ST_REF=revision CODE_CHANGED=0 CONFIG_DRIFT=0
fs() { [ "$1" = drift ]; }
prepared_identity() { exit 91; }
deploy
''')
    assert result.returncode == 0, result.stderr
    assert "nothing to change" in result.stdout
    assert not any(line.startswith("logs ") for line in trace)


def test_api_start_failure_never_publishes_deployment_state_or_dumps_raw_logs(shell):
    secret = "fixture-private-response"
    script = api_readiness_shell("error") + f'TEST_LOG={shlex.quote(secret)}\n' + r'''
MODE=upgrade REF=revision CODE_CHANGED=1
prepared_identity() { :; }
mark_mutation() { :; }
ensure_image() { :; }
ensure_dirs() { :; }
start() { trace start; }
watch_file() { exit 91; }
logs_since() { printf '%s\n' "$TEST_LOG"; }
deploy
'''
    result, trace = shell(script)
    assert result.returncode == 1 and "API-mode readiness failed" in result.stderr
    assert secret not in result.stdout + result.stderr
    assert "start" in trace and any(line.endswith("ready-api") for line in trace)


def test_all_mutating_actions_dry_run_leave_the_existing_install_unchanged(env):
    installed(env)
    before = tree(env)
    for action in ("upgrade", "migrate", "repair", "reinstall"):
        previous = installer.calls(env)
        result = installer.bot(env, "compose-image", "--action", action, "--dry-run", stdin="")
        assert result.returncode == 0, result.stderr
        assert "dry-run" in result.stdout
        assert tree(env) == before
        assert_no_deploy(installer.calls(env)[len(previous):])


def test_confirmed_migration_keeps_existing_bytes_and_secrets_without_restarting(env):
    app = installed(env)
    config = app / "config.toml"
    original = config.read_bytes()
    secrets = (app / ".env").read_bytes()
    previous = installer.calls(env)
    result = installer.bot(env, "compose-image", "--action", "migrate", "--yes", stdin="")
    assert result.returncode == 0, result.stderr
    assert config.read_bytes().startswith(original)
    assert config.read_bytes() != original
    backup = app / f"config.toml.bak-{__version__}"
    assert backup.read_bytes() == original
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert (app / ".env").read_bytes() == secrets
    assert_no_deploy(installer.calls(env)[len(previous):])
    before = tree(env)
    result = installer.bot(env, "compose-image", "--action", "migrate", "--yes", stdin="")
    assert result.returncode == 0 and "current" in result.stdout, result.stderr
    assert tree(env) == before


def test_repair_recreates_a_missing_proxy_file_without_changing_user_data(env):
    app = installed(env)
    config = (app / "config.toml").read_bytes()
    secrets = (app / ".env").read_bytes()
    data = app / "data" / "keep.txt"
    data.write_text("operator data")
    proxy = app / "docker-proxy" / "haproxy.cfg"
    proxy.unlink()
    result = installer.bot(env, "compose-image", "--action", "repair", "--yes", stdin="")
    assert result.returncode == 0, result.stderr
    assert proxy.read_bytes() == (installer.ROOT / "docker-proxy/haproxy.cfg").read_bytes()
    assert (app / "config.toml").read_bytes() == config
    assert (app / ".env").read_bytes() == secrets
    assert data.read_text() == "operator data"


def test_reinstall_recreates_only_owned_services_and_preserves_settings_and_data(env):
    app = installed(env)
    config = (app / "config.toml").read_bytes()
    secrets = (app / ".env").read_bytes()
    data = app / "data" / "keep.txt"
    data.write_text("operator data")
    ids = Path(env["STUB_ROOT"]) / "ids"
    prior = {path.name for path in ids.iterdir() if path.read_text().strip() in {"shazzzbot", "docker-proxy"}}
    assert len(prior) == 2
    previous = installer.calls(env)
    result = installer.bot(env, "compose-image", "--action", "reinstall", "--yes", stdin="")
    assert result.returncode == 0, result.stderr
    log = installer.calls(env)[len(previous):]
    assert "up --no-start --no-build --no-recreate" in log
    assert {line for line in log.splitlines() if line.startswith("rm ")} == {f"rm {item}" for item in prior}
    assert not re.search(r"^(?:volume|network rm|system prune|image prune)\b", log, re.MULTILINE)
    assert (app / "config.toml").read_bytes() == config
    assert (app / ".env").read_bytes() == secrets
    assert data.read_text() == "operator data"


def test_an_unattended_build_over_a_bare_config_and_data_seed_repairs_and_keeps_both(env):
    app = installed(env)
    keep = {name: (app / name).read_bytes() for name in (".env", "config.toml")}
    (app / "data" / "keep.txt").write_text("operator data")
    for path in sorted(app.iterdir()):
        if path.name not in {".env", "config.toml", "data"}:
            shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
    shutil.rmtree(env["SHAZZZBOT_BACKUP_DIR"])
    stub = Path(env["STUB_ROOT"])
    for path in [stub / "owner", stub / "net", stub / "net-owner", *stub.glob("run_*")]:
        path.unlink(missing_ok=True)
    previous = installer.calls(env)
    result = installer.bot(env, "compose-build", "--yes", stdin="")
    assert result.returncode == 0, result.stderr
    assert "partial or broken install" in result.stdout
    assert "up --no-start --no-build --no-recreate" in installer.calls(env)[len(previous):]
    assert {name: (app / name).read_bytes() for name in keep} == keep
    assert (app / "data" / "keep.txt").read_text() == "operator data"
    assert (app / ".setup-identity").exists() and (app / "compose.yaml").exists()
