import json
import os
import shlex
import socket
import sys
from pathlib import Path

import pytest

from tests.setup_shkit import (
    backups,
    bot,
    calls,
    checkout,
    env,
    installed_docker_run,
    needs_api,
    run,
    runtime_app,
    seed_app,
    source_tar,
)
from tests.setup_shkit_docker import compose_runtime
from tests.test_setup_data import APP_ID, layout, stop
from tests.test_setup_runtime_layout import shell
from tools import setup_data, setup_data_launch

__all__ = ["env", "installed_docker_run", "layout", "shell"]


def test_rollback_refuses_to_reattach_an_old_container_with_a_different_data_bind(layout):
    original = layout.data / "state.json"
    original.write_bytes(b"prior data")
    setup_data.begin(layout.folder, *layout.args)
    stop(layout)
    setup_data.clone(layout.folder)
    layout.old["mounts"][0]["Source"] = str(layout.dst / "data")
    with pytest.raises(ValueError, match="not the expected bind"):
        setup_data_launch.verify_restore(layout.folder, APP_ID, before=True)
    assert original.read_bytes() == b"prior data" and layout.dst.is_dir()
    layout.old["mounts"][0]["Source"] = str(layout.data)
    setup_data_launch.verify_restore(layout.folder, APP_ID, before=True)


def test_api_mount_check_uses_the_provided_id_and_ignores_stale_trial_state_on_rollback(shell):
    result, trace = shell(r'''
ROLE=bot METHOD=bot-only INSTALL_ID=expected APP_DIR="$STATE_ROOT"
DATA_GENERATION=data.20000101-000000.123456789abc
runtime_data_matches() { trace "verify $1"; }
docker() {
  printf '%s\n' "$INSTALL_ID" '/config/config.toml bind false' '/data bind true'
  if [ -f "$APP_DIR/.setup-data" ]; then printf '%s\n' '/run/shazzzbot-upgrade bind false'; fi
}
runtime_mounts_match exact-old-id api previous || exit 1
touch "$APP_DIR/.setup-data"
runtime_mounts_match exact-active-id api normal
''')
    assert result.returncode == 0, result.stderr
    assert trace == ["verify exact-active-id"]


def test_first_clone_failing_health_leaves_no_broken_checkout_and_can_retry(env):
    root = Path(env["STUB_ROOT"])
    template = checkout(env)
    (root / "not_ready").touch()
    result = bot(env, "compose-build", "--unattended", stdin="")
    assert result.returncode != 0, result.stdout
    assert "no previous deployment" in result.stderr, result.stderr
    assert not (runtime_app(env) / ".env").exists()
    assert not (runtime_app(env) / ".git").exists()
    assert not (runtime_app(env) / "source").exists()
    assert (template / "compose.yaml").is_file()
    assert not (Path(env["SHAZZZBOT_BACKUP_DIR"]) / "pending").exists()
    (root / "not_ready").unlink()
    result = bot(env, "compose-build", "--unattended", stdin="")
    assert result.returncode == 0, result.stderr
    assert "local changes" not in result.stderr


@pytest.mark.parametrize("after_recreate", [False, True])
def test_failed_source_upgrade_restores_the_running_image_without_persisting_a_checkout(
        env, monkeypatch, after_recreate):
    template = checkout(env)
    root, _ = seed_app(env, monkeypatch, "compose-build", ref="a" * 40)
    app = runtime_app(env)
    original = (app / "compose.yaml").read_bytes()
    (template / ".git/HEAD_SHA").write_text("c" * 40)
    (root / "build-image").write_text("sha256:" + "b" * 64 + "\n")
    if after_recreate:
        (root / "fail_after").write_text("compose * up --no-start --no-build --no-recreate --pull never")
    else:
        (root / "fail_up").touch()
    previous = calls(env)
    result = run(env, "--upgrade", "--unattended")
    assert result.returncode != 0, result.stderr
    assert "recovery health verified" in result.stderr
    app = runtime_app(env)
    assert json.loads((app / ".setup-state").read_text()) == {
        "format": 1, "method": "compose-build", "role": "bot", "ref": "a" * 40}
    assert (app / "compose.yaml").read_bytes() == original
    trace = calls(env)[len(previous):]
    if after_recreate:
        assert " up --no-start --no-build --no-deps --no-recreate --pull never shazzzbot" in trace
        assert " up --no-start --no-build --no-deps --no-recreate --pull never docker-proxy" in trace
    assert not (root / "backups/pending").exists()
    assert (root / "run_shazzzbot").exists() and (root / "run_docker-proxy").exists()
    for entry in (root / "ids").iterdir():
        assert (root / f"image_{entry.name}").read_text().strip() == "sha256:" + "a" * 64
    assert not (app / ".git").exists() and not (app / "source").exists()
    assert "reset --hard" not in calls(env) and "fetch --quiet" not in calls(env)
    assert (template / ".git/HEAD_SHA").read_text() == "c" * 40


def test_source_upgrade_refuses_a_hand_edited_compose_before_touching_any_container(env, monkeypatch):
    checkout(env)
    root, before = seed_app(env, monkeypatch, "compose-build", ref="a" * 40)
    app = runtime_app(env)
    compose = app / "compose.yaml"
    for name, ident in before.items():
        value, _ = compose_runtime(app, compose, "", name)
        (root / f"runtime_{ident}").write_text(json.dumps(value))
    (root / "state").write_text("running\n")
    text = compose.read_text()
    line = next(row for row in text.splitlines() if row.endswith(":/host/emhttp:ro"))
    compose.write_text(text.replace(line, "      - /var/local/elsewhere:/host/emhttp:ro"))
    previous = calls(env)
    result = run(env, "--upgrade", "--unattended")
    assert result.returncode != 0
    assert "do not match the containers they launched" in result.stderr, result.stderr
    assert "Compose rollback mounts differ from the previous container" in result.stderr
    assert not (root / "backups/pending").exists(), result.stderr
    trace = calls(env)[len(previous):]
    assert not any(line.startswith(("stop ", "rm ", "rename ", "create ")) or " up " in line
                   for line in trace.splitlines()), trace
    assert (root / "run_shazzzbot").exists() and (root / "run_docker-proxy").exists()


@pytest.mark.parametrize(("method", "change", "fail_trial"), [
    ("compose-image", "unchanged", False),
    ("compose-image", "bind", False),
    ("compose-image", "bind", True),
    ("compose-build", "bind", False),
    ("compose-build", "bind", True),
    ("compose-build", "published", False),
], ids=["unchanged", "image-bind", "image-rollback", "build-bind", "build-rollback", "published"])
def test_relay_replacement_pins_old_ports_only_for_rollback(env, monkeypatch, method, change, fail_trial):
    from tests.setup_shkit import RELAY_LOG

    monkeypatch.delenv("HEARTBEAT")
    env.pop("HEARTBEAT", None)
    build = method == "compose-build"
    ref = "a" * 40 if build else "v1.2.3"
    root, before = seed_app(env, monkeypatch, method, "relay", ref=ref)
    source = checkout(env) if build else None
    (root / "logs").write_text(RELAY_LOG)
    app = runtime_app(env)
    compose = app / ("compose.relay.yaml" if build else "compose.yaml")
    old_id = before["relay"]
    runtime, _ = compose_runtime(app, compose, "", "relay")
    old_ports = {"8443/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8443"}]}
    assert runtime["ports"] == old_ports
    runtime_record = root / f"runtime_{old_id}"
    runtime_record.write_text(json.dumps(runtime))
    (root / "state").write_text("running\n")

    if change == "bind":
        settings = app / ".env"
        settings.write_bytes(settings.read_bytes() + b"RELAY_BIND=127.0.0.1\n")
    elif change == "published":
        assert source is not None
        for path in (compose, source / "compose.relay.yaml"):
            original = path.read_bytes()
            assert original.count(b":8443:8443") == 1
            path.write_bytes(original.replace(b":8443:8443", b":18443:8443"))
    if fail_trial:
        (root / "not_ready").touch()
    files = {path: path.read_bytes() for path in (app / ".env", compose, app / ".setup-state")}
    log_start = len(calls(env))
    result = run(env, "--role", "relay", "--action", "reinstall", "--unattended")
    trace = calls(env)[log_start:].splitlines()
    assert any(".HostConfig.PortBindings" in line and old_id in line for line in trace), result.stderr
    assert any(line.startswith(f"stop {old_id}") for line in trace)
    assert not (Path(env["SHAZZZBOT_BACKUP_DIR"]) / "pending").exists(), result.stderr
    assert result.returncode == int(fail_trial), result.stdout + result.stderr
    assert not (root / "ids" / old_id).exists()
    assert (root / "run_relay").is_file()
    identifier, = (root / "ids").iterdir()
    active = json.loads((root / f"runtime_{identifier.name}").read_bytes())
    expected_host = "127.0.0.1" if change == "bind" else "0.0.0.0"
    expected_port = "18443" if change == "published" else "8443"
    expected = {"8443/tcp": [{"HostIp": expected_host, "HostPort": expected_port}]}
    if fail_trial:
        assert "previous version runs again" in result.stderr
        assert active["ports"] == old_ports
        assert {path: path.read_bytes() for path in files} == files
        assert any(json.loads(path.read_bytes()).get("ports") == expected for path in root.glob("runtime_*"))
    else:
        assert active["ports"] == expected


@pytest.mark.parametrize("fault", ["recorded-image-mismatch", "missing-rollback-image", "restore-plan-failure"])
def test_compose_prelaunch_refuses_unverifiable_rollback_before_service_change(env, monkeypatch, fault):
    template = checkout(env)
    root, before = seed_app(env, monkeypatch, "compose-build", ref="a" * 40)
    app = runtime_app(env)
    compose = app / "compose.yaml"
    for name, ident in before.items():
        value, _ = compose_runtime(app, compose, "", name)
        (root / f"runtime_{ident}").write_text(json.dumps(value))
    (root / "state").write_text("running\n")
    (template / ".git/HEAD_SHA").write_text("c" * 40)
    (root / "build-image").write_text("sha256:" + "b" * 64 + "\n")

    hooks = (
        ("setup_compose_recovery.sh", '  mapfile -t launch_services <<< "$services"\n', r'''
  if [ "${mode:-}" = check ]; then
    printf 'check\n' >> "$STUB_ROOT/prelaunch-trace"
    case "$PRELAUNCH_FAULT" in
      recorded-image-mismatch)
        launch_services[0]="${launch_services[0]/"$OLD_BOT_IMAGE"/$PRELAUNCH_OTHER_IMAGE}" ;;
      missing-rollback-image)
        printf '%s\n' "$OLD_BOT_IMAGE" > "$STUB_ROOT/missing-image" ;;
    esac
  fi
'''),
        ("setup_compose_recovery.sh", "missing_compose_refusal() {\n", r'''
  printf 'refusal %s %s\n' "${2:-}" "$SERVICE_CHANGED" >> "$STUB_ROOT/prelaunch-trace"
'''),
        ("setup_prereqs.sh", "fs() {\n", r'''
  if [ "$1" = journal-save ]; then
    printf '%s\n' "$SERVICE_CHANGED" >> "$STUB_ROOT/prelaunch-journal-flags"
  fi
  if [ "$1" = restore-plan ] && [ "${mode:-}" = check ]; then
    printf 'restore-plan\n' >> "$STUB_ROOT/prelaunch-trace"
    if [ "$PRELAUNCH_FAULT" = restore-plan-failure ]; then
      printf 'injected prelaunch restore-plan failure\n' >&2
      return 1
    fi
  fi
'''),
    )
    for filename, anchor, hook in hooks:
        path = root / "bundle/tools" / filename
        text = path.read_text()
        assert text.count(anchor) == 1
        path.write_text(text.replace(anchor, anchor + hook))

    log_start = len(calls(env))
    result = run({**env, "PRELAUNCH_FAULT": fault, "PRELAUNCH_OTHER_IMAGE": "sha256:" + "d" * 64},
                 "--upgrade", "--unattended")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "do not match the containers they launched" in result.stderr
    check_steps = ["check", "refusal mismatch 0"]
    if fault != "recorded-image-mismatch":
        check_steps.insert(1, "restore-plan")
    assert (root / "prelaunch-trace").read_text().splitlines() == check_steps
    assert set((root / "prelaunch-journal-flags").read_text().splitlines()) == {"0"}
    if fault == "missing-rollback-image":
        assert f"Missing recorded image sha256:{'a' * 64}." in result.stderr
    if fault == "restore-plan-failure":
        assert "injected prelaunch restore-plan failure" in result.stderr

    trace = calls(env)[log_start:].splitlines()
    mutating = {"create", "down", "kill", "pause", "rename", "restart", "rm", "run", "start", "stop", "unpause", "up"}
    for line in trace:
        command, *args = line.split()
        if command == "run" and line.startswith("run --rm ") and "from shazzzbot.upgradegate import capability" in line:
            continue
        assert command not in mutating, line
        if command in {"compose", "container"}:
            assert not mutating.intersection(args), line
    assert {entry.read_text().strip(): entry.name for entry in (root / "ids").iterdir()} == before
    assert all((root / f"run_{service}").is_file() for service in before)
    assert not (root / "backups/pending").exists(), result.stderr


@pytest.mark.parametrize("method", ["compose-image", "docker-run"])
@pytest.mark.parametrize(("previous", "admitted"), [
    ("files", True), pytest.param("api", True, marks=needs_api), pytest.param("api", False, marks=needs_api)])
def test_failed_source_switch_rolls_back_with_the_saved_mount_policy(shell, tmp_path, method, previous, admitted):
    root = Path(__file__).resolve().parents[1]
    candidate = "api" if previous == "files" else "files"
    image = "sha256:" + "a" * 64
    app = tmp_path / "app"
    app.mkdir(mode=0o700)
    config = app / "config.toml"
    config.touch(mode=0o600)
    config.write_text(f'[host]\nsource = "{candidate}"\n')
    previous_config = tmp_path / "previous.toml"
    previous_config.touch(mode=0o600)
    previous_config.write_text(f'[host]\nsource = "{previous}"\n')
    previous_compose = tmp_path / "previous.yaml"
    file_mount = "      - /proc:/host/proc:ro\n" if previous == "files" else ""
    previous_compose.write_text(
        "services:\n  shazzzbot:\n    image: saved-image\n    volumes:\n"
        f"      - ./data:/data\n{file_mount}"
        'networks:\n  default:\n    name: "saved-network"\n'
    )
    result, trace = shell(
        f'METHOD={method} OLD_BOT_IMAGE={image} PYTHON={shlex.quote(sys.executable)} '
        f'ROOT={shlex.quote(str(root))} ADMITTED={int(admitted)}\n' +
        r'''
ROLE=bot APP_DIR="$STATE_ROOT/app" BACKUP_PATH="$STATE_ROOT/backup" INSTALL_ID=0123456789abcdef0123456789abcdef
SERVICE_CHANGED=1 ST_REF=v1.0.0 SHAZZZBOT_INSTALL_ROLE=bot SHAZZZBOT_INSTALL_ID="$INSTALL_ID"
export SHAZZZBOT_INSTALL_ROLE SHAZZZBOT_INSTALL_ID
fs() {
  case "$1" in
    restore)
      cp "$STATE_ROOT/previous.toml" "$APP_DIR/config.toml"
      if [ "$METHOD" = compose-image ]; then cp "$STATE_ROOT/previous.yaml" "$APP_DIR/compose.yaml"; fi ;;
    proxy-readable|env-file) : ;;
    *) "$PYTHON" -I -B "$ROOT/tools/setup_manage.py" "$@" ;;
  esac
}
temp_in() { TMPF="$STATE_ROOT"; }
env_value() {
  if [ "$2" = HELPER_SOCKET_DIR ]; then printf '/tmp/shazzzbot-helper/socket\n'; fi
}
docker_socket_gid() { printf '10001\n'; }
replace_container() { :; }
docker() {
  if [[ "$*" = *'network inspect --format'* ]]; then printf '%s\n' "$INSTALL_ID"; fi
  trace "$*"
}
compose() {
  trace "$*"
  if [ "$1" = config ]; then
    cat <<'JSON'
{"services":{"shazzzbot":{"volumes":[{"target":"/config/config.toml","type":"bind","read_only":true},
{"target":"/data","type":"bind"}]}}}
JSON
  fi
}
healthy() {
  local profile
  profile="$(installed_mounts)"
  trace "health $profile"
  [ "$profile" = files ] || [ "$ADMITTED" = 1 ]
}
DOCKER_SOCK=/tmp/test.sock
[ "$METHOD" != docker-run ] || OLD_PROXY_IMAGE=proxy-image
rollback
''')
    assert result.returncode == int(not admitted), result.stderr
    assert config.read_bytes() == previous_config.read_bytes()
    assert f"health {previous}" in trace
    if method == "compose-image":
        assert (app / "compose.yaml").read_text() == previous_compose.read_text().replace("saved-image", image)
        assert "up -d --no-build --force-recreate" in trace
    else:
        bot_run, = (line for line in trace if line.startswith("run -d --name shazzzbot "))
        assert bot_run.endswith(image)
        assert ("/host/" in bot_run) == (previous == "files")
        assert (":/run/shazzzbot-helper:ro" in bot_run) == (previous == "files")


def test_setup_does_not_accept_an_inherited_api_pair(shell, monkeypatch):
    monkeypatch.setenv("API_PAIR", "inherited")
    result, _ = shell('[ -z "${API_PAIR:-}" ]')
    assert result.returncode == 0, result.stderr


@needs_api
def test_rollback_never_launches_a_restored_api_compose_with_host_mounts(shell, tmp_path):
    root = Path(__file__).resolve().parents[1]
    app = tmp_path / "app"
    app.mkdir(mode=0o700)
    config = app / "config.toml"
    config.touch(mode=0o600)
    config.write_text('[host]\nsource = "api"\n')
    result, trace = shell(f'ROOT={shlex.quote(str(root))} PYTHON={shlex.quote(sys.executable)}\n' + r'''
ROLE=bot METHOD=compose-image APP_DIR="$STATE_ROOT/app" BACKUP_PATH="$STATE_ROOT/backup"
ST_REF=v1.0.0 SERVICE_CHANGED=1
fs() {
  if [ "$1" != restore ]; then
    bounded "$PYTHON" -I -B "$ROOT/tools/setup_manage.py" "$@"
  fi
}
compose() {
  trace "$*"
  [ "$1" = config ] || return 88
  cat <<'JSON'
{"services":{"shazzzbot":{"volumes":[{"target":"/config/config.toml","type":"bind","read_only":true},
{"target":"/data","type":"bind"},{"target":"/host/proc","type":"bind","read_only":true}]}}}
JSON
}
rollback
''')
    assert result.returncode == 1
    assert "recovery refused the restored Compose mount policy" in result.stderr
    assert trace == ["config --no-env-resolution --format json shazzzbot"]


@pytest.mark.parametrize("method", ["compose-image", "docker-run"])
@pytest.mark.parametrize("launch", ["start", "rollback"])
def test_relay_launch_refuses_an_api_key_even_from_a_restored_env(shell, tmp_path, method, launch):
    root = Path(__file__).resolve().parents[1]
    app = tmp_path / "app"
    app.mkdir(mode=0o700)
    env = app / ".env"
    env.touch(mode=0o600)
    env.write_text("RELAY_ALLOW=example\n")
    if launch == "start":
        env.write_text("RELAY_ALLOW=example\nexport UNRAID_API_KEY=''\n")
    result, trace = shell(
        f"METHOD={method} LAUNCH={launch} ROOT={shlex.quote(str(root))} PYTHON={shlex.quote(sys.executable)}\n" + r'''
ROLE=relay APP_DIR="$STATE_ROOT/app" BACKUP_PATH="$STATE_ROOT/backup"
ST_REF=v1.0.0 SERVICE_CHANGED=1
fs() {
  if [ "$1" = restore ]; then
    printf "%s\n" 'UNRAID_API_KEY=' >>"$APP_DIR/.env"
  else
    bounded "$PYTHON" -I -B "$ROOT/tools/setup_manage.py" "$@"
  fi
}
compose() { trace "$*"; }
docker() { trace "$*"; }
"$LAUNCH"
''')
    assert result.returncode == 1
    assert "UNRAID_API_KEY is only for bot installs" in result.stderr
    assert not trace


@pytest.mark.parametrize("method", ["compose-image", "docker-run"])
@pytest.mark.parametrize("previous_gid", [None, 9876])
def test_proxy_rollback_uses_the_socket_group_after_restoring_an_old_env(env, method, previous_gid):
    initial = bot(env, method, "--unattended", stdin="")
    assert initial.returncode == 0, initial.stderr
    app, root = runtime_app(env), Path(env["STUB_ROOT"])
    dotenv = app / ".env"
    previous = "".join(line for line in dotenv.read_text().splitlines(keepends=True)
                       if not line.startswith("DOCKER_GID="))
    if previous_gid is not None:
        previous += f"export DOCKER_GID = '{previous_gid}' # old group\n"
    dotenv.write_text(previous)
    cfg = app / "docker-proxy/haproxy.cfg"
    sock = Path(env["SHAZZZBOT_DOCKER_SOCK"])
    gid = sock.stat().st_gid
    (root / "fail_up").touch()
    result = run({**env, "DOCKER_GID": "9877"}, "--upgrade", "--unattended")
    assert result.returncode != 0 and "recovery health verified" in result.stderr, result.stderr
    assert dotenv.read_text() == previous
    if method == "compose-image":
        assert (root / "compose-gids").read_text().splitlines()[-2:] == [str(gid)] * 2
    else:
        proxies = [line for line in calls(env).splitlines() if "--name shazzzbot-proxy" in line]
        assert len(proxies) == 2 and all(f"--user 99:99 --group-add {gid}" in line for line in proxies)
        assert "restored shazzzbot-proxy" in result.stdout
        assert cfg.stat().st_mode & 0o777 == 0o644


def test_missing_proxy_source_fails_before_any_start(env):
    source_tar(Path(env["STUB_ROOT"]), "v1.2.3", skip=("docker-proxy/haproxy.cfg",))
    result = bot(env, "compose-image", "--unattended", stdin="")
    assert result.returncode != 0 and "integrity" in result.stderr
    assert " up " not in calls(env) and "run --rm" not in calls(env)
    assert not (runtime_app(env) / "config.toml").exists()
    assert not (runtime_app(env) / "compose.yaml").exists()


def test_dry_run_does_not_refresh_a_checkout_index_or_create_a_lock(env):
    app = checkout(env)
    index = app / ".git/index"
    index.write_bytes(b"unchanged index")
    before = index.stat()
    result = bot(env, "compose-build", "--dry-run", "--unattended", stdin="")
    assert result.returncode == 0, result.stderr
    assert index.read_bytes() == b"unchanged index" and index.stat().st_mtime_ns == before.st_mtime_ns
    assert not Path(env["SHAZZZBOT_LOCK_FILE"]).exists()
    assert "merge" not in calls(env)


def test_unidentified_plain_container_is_never_removed(env):
    root = Path(env["STUB_ROOT"])
    (root / "run_shazzzbot").touch()
    (root / "owner").write_text("")
    result = bot(env, "docker-run", "--unattended", stdin="")
    assert result.returncode != 0
    assert "Cannot replace shazzzbot without .setup-state" in result.stderr
    assert not any(line.startswith("rm ") for line in calls(env).splitlines())


@pytest.mark.parametrize("method", ["compose-image", "docker-run"])
def test_failed_fresh_image_install_cleans_its_files_and_can_retry(env, method):
    root = Path(env["STUB_ROOT"])
    docker = root / "bin/docker"
    original = docker.read_text()
    docker.write_text(original.replace('rm "$s/not_ready"', ':'))
    (root / "not_ready").touch()
    result = bot(env, method, "--unattended", stdin="")
    assert result.returncode != 0
    app = runtime_app(env)
    assert not (app / "compose.yaml").exists() and not (app / ".env").exists()
    assert list((app / "docker-proxy").iterdir()) == []
    docker.write_text(original)
    (root / "not_ready").unlink()
    retry = bot(env, method, "--unattended", stdin="")
    assert retry.returncode == 0, retry.stderr


def test_operator_changes_to_managed_compose_are_not_overwritten(env):
    assert bot(env, "compose-image", "--unattended", stdin="").returncode == 0
    app = runtime_app(env)
    (app / "compose.yaml").write_text("unrelated application configuration")
    before = calls(env)
    result = bot(env, "compose-image", "--unattended", stdin="")
    assert result.returncode != 0 and "left unchanged" in result.stderr
    assert (app / "compose.yaml").read_text() == "unrelated application configuration"
    assert " up " not in calls(env)[len(before):]


@pytest.fixture
def parked_proxy(env, installed_docker_run):
    root, before = installed_docker_run
    sock = Path(env["SHAZZZBOT_DOCKER_SOCK"])
    (root / "running-image").write_text("ghcr.io/mrchrisneal/shazzzbot:v1.0.0\n")
    return root, sock, before


def _unchanged(env, root, before):
    after = {(root / "ids" / f).read_text().strip(): f for f in (p.name for p in (root / "ids").iterdir())}
    assert after == before and (root / "run_shazzzbot-proxy").exists()
    assert not any(line.split()[:1] in (["rename"], ["stop"]) for line in calls(env).splitlines())


def test_rollback_restores_same_proxy_config_bytes_at_the_released_mode(env, parked_proxy):
    root, sock, before = parked_proxy
    app = runtime_app(env)
    cfg = app / "docker-proxy/haproxy.cfg"
    cfg.chmod(0o600)
    original = cfg.read_bytes()
    (root / "access_shazzzbot-proxy").write_text(f"0|{sock};|\n")
    (root / "fail_up").touch()

    result = run({**env, "SHAZZZBOT_SETUP_DEBUG": "1"}, "--upgrade", "--unattended")

    assert result.returncode != 0 and "recovery health verified" in result.stderr, result.stderr
    assert "Previous Docker proxy UID 0, preimage mode 0600, read access granted" in result.stderr
    assert cfg.read_bytes() == original and cfg.stat().st_mode & 0o777 == 0o600
    assert (root / "ids" / before["shazzzbot-proxy"]).read_text().strip() == "shazzzbot-proxy"
    assert (root / "run_shazzzbot-proxy").exists()
    assert not (root / "backups/pending").exists()
    snapshot = backups(env)[-1]
    recorded = json.loads((snapshot / "manifest.json").read_bytes())["files"]["app/docker-proxy/haproxy.cfg"]
    assert recorded["before"]["mode"] == 0o600 and recorded["before"]["sha256"] == recorded["after"]


def test_parking_refuses_a_non_root_proxy_with_an_unreadable_config_preimage(env, parked_proxy):
    root, _, before = parked_proxy
    cfg = runtime_app(env) / "docker-proxy/haproxy.cfg"
    cfg.chmod(0o600)
    original = cfg.read_bytes()

    result = run({**env, "SHAZZZBOT_SETUP_DEBUG": "1"}, "--upgrade", "--unattended")

    assert result.returncode != 0
    assert "The previous Docker proxy cannot read its restored configuration after a restart." in result.stderr
    assert "Previous Docker proxy UID 99, preimage mode 0600, read access refused" in result.stderr
    assert cfg.read_bytes() == original and cfg.stat().st_mode & 0o777 == 0o600
    assert not (root / "backups/pending").exists()
    _unchanged(env, root, before)


@pytest.mark.parametrize("override", [False, True])
def test_parking_refuses_a_kept_proxy_that_lost_the_socket_group(env, parked_proxy, override):
    root, sock, before = parked_proxy
    old = sock.stat().st_gid
    os.chown(sock, -1, old + 1)
    assert sock.stat().st_gid == old + 1
    extra = {}
    if override:
        dotenv = runtime_app(env) / ".env"
        lines = [line for line in dotenv.read_text().splitlines() if not line.startswith("DOCKER_GID=")]
        dotenv.write_text("\n".join([*lines, f"DOCKER_GID={old}"]) + "\n")
        extra = {"DOCKER_GID": str(old)}
    result = run({**env, **extra}, "--upgrade", "--unattended")
    assert result.returncode != 0
    assert "The previous Docker proxy cannot use the current Docker socket after a restart." in result.stderr
    _unchanged(env, root, before)


@pytest.mark.parametrize("mode", [0o660, 0o060])
def test_a_released_root_proxy_keeps_parking_only_with_owner_socket_access(env, parked_proxy, mode):
    root, sock, before = parked_proxy
    (root / "access_shazzzbot-proxy").write_text(f"0|{sock};|\n")
    os.chown(sock, -1, sock.stat().st_gid + 1)
    sock.chmod(mode)
    result = run(env, "--upgrade", "--unattended")
    if mode == 0o660:
        assert result.returncode == 0, result.stderr
        assert "kept shazzzbot-proxy as shazzzbot-proxy-prev-" in result.stdout + result.stderr
    else:
        assert result.returncode != 0 and "cannot use the current Docker socket" in result.stderr
        _unchanged(env, root, before)


def test_a_proxy_that_owns_the_socket_without_owner_access_is_refused(env, parked_proxy):
    root, sock, before = parked_proxy
    gid = sock.stat().st_gid
    (root / "access_shazzzbot-proxy").write_text(f"99:99|{sock};|{gid} \n")
    os.chown(sock, 99, gid)
    sock.chmod(0o060)
    result = run(env, "--upgrade", "--unattended")
    assert result.returncode != 0 and "cannot use the current Docker socket" in result.stderr
    _unchanged(env, root, before)


def test_a_kept_proxy_bound_to_an_unclean_socket_path_still_parks(env, parked_proxy):
    _, sock, _ = parked_proxy
    result = run({**env, "SHAZZZBOT_DOCKER_SOCK": str(sock.parent) + "//./" + sock.name}, "--upgrade", "--unattended")
    assert result.returncode == 0, result.stderr


def test_a_kept_proxy_bound_to_another_socket_through_a_symlink_is_refused(env, parked_proxy, tmp_path):
    root, sock, before = parked_proxy
    other = tmp_path / "pool" / "sub"
    other.mkdir(parents=True)
    decoy = socket.socket(socket.AF_UNIX)
    decoy.bind(str(other.parent / sock.name))
    decoy.close()
    decoy_path = other.parent / sock.name
    os.chown(decoy_path, -1, sock.stat().st_gid)
    decoy_path.chmod(0o660)
    (tmp_path / "link").symlink_to(other)
    result = run({**env, "SHAZZZBOT_DOCKER_SOCK": f"{tmp_path}/link/../{sock.name}"}, "--upgrade", "--unattended")
    assert result.returncode != 0
    assert "Cannot verify Docker socket access for the previous proxy." in result.stderr
    _unchanged(env, root, before)


@pytest.mark.parametrize("case", ["inspect", "source", "user", "group"])
def test_parking_refuses_when_the_kept_proxy_access_cannot_be_verified(env, parked_proxy, case):
    root, sock, before = parked_proxy
    record = root / "access_shazzzbot-proxy"
    gid = sock.stat().st_gid
    if case == "inspect":
        (root / "fail_at").write_text("inspect --format {{.Config.User}}|*")
    else:
        record.write_text({"source": f"99:99|{sock}.other;|{gid} \n", "user": f"proxy|{sock};|{gid} \n",
                           "group": f"99:99|{sock};|docker \n"}[case])
    result = run(env, "--upgrade", "--unattended")
    assert result.returncode != 0
    assert "Cannot verify Docker socket access for the previous proxy." in result.stderr
    _unchanged(env, root, before)


@pytest.mark.parametrize("when", ["before-remove", "before-create"])
def test_compose_launch_refuses_a_foreign_slot_and_recovery_leaves_it_alone(shell, when):
    tools = Path(__file__).resolve().parents[1] / "tools"
    result, trace = shell(f'WHEN={when} TOOLS={shlex.quote(str(tools))}\n' + r'''
source "$TOOLS/setup_compose_recovery.sh"
ROLE=relay METHOD=compose-image INSTALL_ID="$(printf '%032x' 1)" PROJECT=shazzzbot_relay
BACKUP_ROOT="$STATE_ROOT/backups" BACKUP_PATH="$BACKUP_ROOT/20000101-000000.0123456789ab"
OLD="$(printf '%064x' 1)" FOREIGN="$(printf '%064x' 2)" IMAGE="sha256:$(printf '%064x' 3)"
BUILD_STARTED=0 SERVICE_CHANGED=1
printf '%s\n' "$OLD" > "$STATE_ROOT/id"
printf 'running\n' > "$STATE_ROOT/state"
load_recorded_launch() { launch_services=("relay $OLD $IMAGE running"); launch_tags=(); }
fs() { [ "$1" = compose-override ]; }
container_row() { :; }
foreign() {
  printf '%s\n' "$FOREIGN" > "$STATE_ROOT/id"
  printf 'running\n' > "$STATE_ROOT/state"
}
docker() {
  local current owner
  current="$(< "$STATE_ROOT/id")"
  owner="$INSTALL_ID"
  if [ "$current" = "$FOREIGN" ]; then owner="$(printf '%032x' 2)"; fi
  case "$1" in
    image) printf '%s\n' "$IMAGE" ;;
    ps)
      if [[ "$*" != *org.shazzzbot.txn=* ]] && [ -n "$current" ]; then printf '%s\n' "$current"; fi ;;
    container) [ "$current" = "${*: -1}" ] ;;
    inspect)
      [ "$current" = "${*: -1}" ] || return 1
      if [[ "$*" = *'{{.Id}}|'* ]]; then
        printf '%s|/relay|%s|%s|%s|%s|relay||\n' \
          "$current" "$IMAGE" "$(< "$STATE_ROOT/state")" "$owner" "$PROJECT"
      else printf '%s\n' "$owner"; fi ;;
    *) return 119 ;;
  esac
}
guarded_docker() {
  trace "$*"
  case "$1 $2" in
    "stop $OLD") printf 'exited\n' > "$STATE_ROOT/state" ;;
    "rm $OLD")
      if [ "$WHEN" = before-remove ]; then foreign; return 1; fi
      : > "$STATE_ROOT/id" ;;
    *) return 120 ;;
  esac
}
compose() {
  shift 2
  trace "compose $*"
  [ "$*" = "up --no-start --no-build --no-recreate" ] || return 1
  [ "$WHEN" = before-create ] || return 1
  foreign
}
app_restore_files() { trace "unexpected file recovery"; return 1; }
if start_compose_candidate; then exit 88; fi
if rollback_recorded_launch; then exit 89; fi
[ "$(< "$STATE_ROOT/id")" = "$FOREIGN" ]
[ "$(< "$STATE_ROOT/state")" = running ]
''')
    assert result.returncode == 0, result.stderr
    expected = [f"stop {1:064x}", f"rm {1:064x}"]
    if when == "before-create":
        expected.append("compose up --no-start --no-build --no-recreate")
    assert trace == expected
    assert result.stderr.count("Setup refused to replace or start an unverified container.") == 1
