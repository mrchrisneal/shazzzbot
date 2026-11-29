import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.setup_shkit import needs_api

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "sha256:" + "c" * 64


@pytest.fixture
def shell(tmp_path):
    definitions = tmp_path / "definitions.sh"
    source = (ROOT / "setup.sh").read_text()
    assert source.endswith('main "$@"\n')
    definitions.write_text(source.removesuffix('main "$@"\n'))
    prefix = "\n".join("source " + shlex.quote(str(path)) for path in (
        definitions, ROOT / "tools/setup_runtime.sh", ROOT / "tools/setup_prereqs.sh",
        ROOT / "tools/setup_api.sh", ROOT / "tools/setup_layout.sh", ROOT / "tools/setup_source.sh",
        ROOT / "tools/setup_session.sh", ROOT / "tools/setup_detect.sh",
        ROOT / "tools/setup_configure.sh", ROOT / "tools/setup_deploy.sh"))
    trace = tmp_path / "trace"

    def run(body):
        stubs = ('\ntrace() { printf "%s\\n" "$*" >> "$TRACE"; }\n'
                 'save_launch_record() { :; }\ncompose_rollback_ready() { :; }\nrecord_build_intent() { :; }\n'
                 'LAUNCH_SHA=\n')
        result = subprocess.run(["bash", "-c", prefix + stubs + body],
                                env={**os.environ, "STATE_ROOT": str(tmp_path), "TRACE": str(trace)},
                                capture_output=True, text=True, timeout=15, check=False)
        return result, trace.read_text().splitlines() if trace.exists() else []

    return run


@pytest.mark.parametrize("result", ["success", "decline", "build-failed", "health-failed"])
def test_deploy_builds_before_start_and_decline_never_starts(shell, result):
    script = r'''
ROLE=bot METHOD=compose-build MODE=setup ST_METHOD=compose-build ST_ROLE=bot ST_REF=old REF=new
APP_DIR="$STATE_ROOT/app" BACKUP_ROOT="$STATE_ROOT/backups"
CODE_CHANGED=1
mkdir -p "$APP_DIR" "$BACKUP_ROOT"
prepared_identity() { trace prepared; }
confirm() { trace confirm; CONTINUE; }
mark_mutation() { trace backup; }
ensure_image() { trace build; BUILD; }
ensure_dirs() { trace directories; }
start() { trace start; }
healthy() { trace healthy; HEALTH; }
watch_file() { trace watch; }
state_file() { printf '%s\n' "$APP_DIR/.setup-state"; }
replace_file() { cat >/dev/null; trace replace; }
seal_file() { trace seal; }
commit_install() { COMMITTED=1; }
fs() { [ "$1" != drift ] || return 1; printf '{}\n'; }
logs_since() { printf 'safe log\n'; }
deploy
printf 'COMMITTED:%s\n' "$COMMITTED"
'''
    script = script.replace("CONTINUE", "false" if result == "decline" else "true")
    script = script.replace("BUILD;", "return 1;" if result == "build-failed" else "true;")
    script = script.replace("HEALTH;", "return 1;" if result == "health-failed" else "true;")
    response, trace = shell(script)
    if result == "decline":
        assert response.returncode == 0 and "COMMITTED:0" in response.stdout
        assert trace == ["prepared", "confirm"]
    elif result == "build-failed":
        assert response.returncode != 0
        assert trace == ["prepared", "confirm", "backup", "build"]
    elif result == "health-failed":
        assert response.returncode != 0 and "COMMITTED:1" not in response.stdout
        assert trace == ["prepared", "confirm", "backup", "build", "directories", "start", "healthy"]
    else:
        assert response.returncode == 0, response.stderr
        assert "COMMITTED:1" in response.stdout
        assert trace[:7] == ["prepared", "confirm", "backup", "build", "directories", "start", "healthy"]
        assert trace.count("replace") == 2


@pytest.mark.parametrize("entry", ["directory", "symlink"])
@pytest.mark.parametrize("function", ["sync_repo", "ship_source"])
def test_source_refuses_an_existing_staging_entry(shell, entry, function):
    response, trace = shell(r'''
SOURCE_DIR="$STATE_ROOT/source" SHIP_PACK="$STATE_ROOT/git.pack" SHIP_REVISION=revision
ENTRY
fs() { trace "$*"; }
git() { trace forbidden-git; return 1; }
FUNCTION
'''.replace("ENTRY", 'mkdir "$SOURCE_DIR"' if entry == "directory" else 'ln -s missing "$SOURCE_DIR"')
       .replace("FUNCTION", function))
    assert response.returncode == 1
    assert "already exists; left unchanged" in response.stderr
    assert not any(row.startswith("source-pack ") for row in trace)
    assert "forbidden-git" not in trace


@pytest.mark.parametrize("function", ["sync_repo", "ship_source"])
def test_source_allows_a_missing_staging_entry(shell, function):
    response, trace = shell(r'''
SOURCE_DIR="$STATE_ROOT/source" SHIP_PACK="$STATE_ROOT/git.pack" SHIP_REVISION=revision
REPO_URL=https://forge.example/repo.git BRANCH=main
umask 077
fs() { trace "$* umask=$(umask)"; }
git() { trace "$* umask=$(umask)"; }
FUNCTION
'''.replace("FUNCTION", function))
    assert response.returncode == 0, response.stderr
    assert any(row.startswith("mkdir ") and row.endswith(" umask=0077") for row in trace)
    operation = "clone " if function == "sync_repo" else "source-pack "
    assert any(row.startswith(operation) and row.endswith(" umask=0022") for row in trace), trace


def test_cloned_build_context_is_readable_by_the_image_user_inside_a_private_root(shell, tmp_path):
    repo = tmp_path / "repo"
    (repo / "shazzzbot").mkdir(parents=True)
    (repo / "shazzzbot/__init__.py").write_text("")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "x"], check=True)
    response, _ = shell(f'''
umask 077
SOURCE_DIR="$STATE_ROOT/source" REPO_URL={shlex.quote(str(repo))} BRANCH=main
fs() {{ mkdir -m 0700 "$2"; }}
sync_repo
''')
    assert response.returncode == 0, response.stderr
    source = tmp_path / "source"
    assert source.stat().st_mode & 0o777 == 0o700
    assert (source / "shazzzbot").stat().st_mode & 0o005 == 0o005
    assert (source / "shazzzbot/__init__.py").stat().st_mode & 0o004


@pytest.mark.parametrize("previous,changed", [("revision", "0"), ("older", "1")])
def test_disposable_source_does_not_force_a_rebuild_of_the_same_revision(shell, previous, changed):
    response, _ = shell('ST_REF=' + shlex.quote(previous) + r'''
METHOD=compose-build SHIP_PACK="" SOURCE_DIR="$STATE_ROOT/source"
sync_repo() { CODE_CHANGED=1; }
git_app() { printf 'revision\n'; }
prepare_source
printf 'CHANGED:%s\n' "$CODE_CHANGED"
''')
    assert response.returncode == 0, response.stderr
    assert response.stdout.strip() == "CHANGED:" + changed


def test_unattended_values_can_come_from_private_candidates(shell):
    response, _trace = shell(r'''
ROLE=bot UNATTENDED=1 APP_DIR="$STATE_ROOT/missing"
CONFIG_SOURCE="$STATE_ROOT/candidates"
mkdir -p "$CONFIG_SOURCE"
touch "$CONFIG_SOURCE/.env" "$CONFIG_SOURCE/config.toml"
probe values
''')
    assert response.returncode == 0, response.stderr


def test_no_helper_install_does_not_inspect_unused_fuse_helper_path(shell):
    response, trace = shell(r'''
APP_DIR="$STATE_ROOT/app" BACKUP_ROOT="$STATE_ROOT/backups" HELPER_DIR=/mnt/user/appdata/shazzzbot-helper
HELPER=no
existing_parent() { printf '%s\n' "$1"; }
fs() { trace "$*"; [[ "$*" != *"/mnt/user/"* ]]; }
trust_install
''')
    assert response.returncode == 0, response.stderr
    assert len(trace) == 2
    assert all("/mnt/user/" not in row for row in trace)


@pytest.mark.parametrize(("socket", "gid", "okay"), [("", "", True),
                                                       ("/tmp/shazzzbot-helper/socket", "10001", True),
                                                       ("/tmp/shazzzbot-helper/socket", "4294967295", False),
                                                       ("/tmp/shazzzbot-helper/socket", "invalid", False),
                                                       ("/private/socket", "10001", False),
                                                       ("/run/helper", "10001", False),
                                                       ("//run/helper", "10001", False),
                                                       ("/", "10001", False),
                                                       ("relative", "10001", False),
                                                       ("/private/socket", "9999999999", False),
                                                       ("/private/socket", "99999999999", False),
                                                       ("/private/socket", "invalid", False)])
def test_helper_socket_path_requires_the_fixed_work_directory(shell, socket, gid, okay):
    body = r'''
ROLE=bot APP_DIR="$STATE_ROOT/app"
installed_mounts() { printf 'files\n'; }
env_value() { if [ "$2" = HELPER_SOCKET_DIR ]; then printf '%s\n' "$SOCKET"; else printf '%s\n' "$GROUP"; fi; }
existing_parent() { printf '%s\n' "$1"; }
fs() { trace "$*"; }
validate_runtime_paths
trace validation-passed
'''
    response, trace = shell("SOCKET=" + shlex.quote(socket) + "\nGROUP=" + shlex.quote(gid) + "\n" + body)
    assert response.returncode == int(not okay), response.stderr
    assert ("validation-passed" in trace) == okay
    if not okay:
        assert "invalid helper socket path or group" in response.stderr


@pytest.mark.parametrize("function", ["ship_source", "ship_configs"])
def test_private_shipping_dry_run_does_not_touch_files_or_docker(shell, function):
    response, trace = shell(r'''
DRY_RUN=1 SOURCE_DIR=/private/source SHIP_REVISION=revision CONFIG_SOURCE=/run/candidates
fs() { trace forbidden-fs; return 1; }
docker() { trace forbidden-docker; return 1; }
FUNCTION
'''.replace("FUNCTION", function))
    assert response.returncode == 0 and "[dry-run]" in response.stdout, response.stderr
    assert trace == []


@pytest.mark.parametrize("same", [False, True])
@pytest.mark.parametrize("rollback_pin", [False, True])
def test_idempotency_checks_the_actual_image_behind_a_mutable_tag(shell, same, rollback_pin):
    response, _trace = shell(r'''
METHOD=compose-build DEV_IMAGE=private:dev
compose() { printf 'owned-container\n'; }
docker() {
  if [[ "$*" == *Config.Image* ]]; then printf 'RUNTIME_REF\n'
  elif [ "$1" = image ]; then printf 'EXPECTED\n'
  else printf 'ACTUAL\n'; fi
}
runtime_matches
'''.replace("EXPECTED", IMAGE).replace("RUNTIME_REF", IMAGE if rollback_pin else "private:dev")
        .replace("ACTUAL", IMAGE if same else "sha256:" + "d" * 64))
    assert response.returncode == int(not same), response.stderr


def test_fresh_relay_private_data_is_writable_by_the_image_uid(shell, tmp_path):
    response, trace = shell(r'''
ROLE=relay REQUIRE_ROOT=1 APP_DIR="$STATE_ROOT/app" LEDGER="$STATE_ROOT/ledger.json"
fs() { trace "$*"; [ "$1" != mkdir ] || mkdir -p -- "$2"; }
docker() { trace forbidden-docker; return 1; }
ensure_dirs
''')
    assert response.returncode == 0, response.stderr
    data = tmp_path / "app/data"
    assert data.stat().st_uid == 10001 and data.stat().st_mode & 0o777 == 0o700
    assert data.parent.stat().st_uid == 0
    assert not any("forbidden-docker" in row for row in trace)


def test_api_without_helper_does_not_check_or_create_the_socket_directory(shell, tmp_path):
    result, lines = shell(r'''
ROLE=bot APP_DIR="$STATE_ROOT/app" REQUIRE_ROOT=0 LEDGER="$STATE_ROOT/ledger.json"
installed_mounts() { printf 'api\n'; }
env_value() { exit 90; }
fs() { trace "$*"; [ "$1" != mkdir ] || mkdir -p -- "$2"; }
validate_runtime_paths
ensure_dirs
''')
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "app/data").is_dir()
    assert [line.split()[0] for line in lines] == ["mkdir", "ledger", "data-directory"]


@needs_api
@pytest.mark.parametrize("method", ["compose-build", "compose-image"])
def test_compose_install_writes_the_api_mount_layout_for_both_image_sources(shell, method, tmp_path):
    app = tmp_path / "app"
    app.mkdir(mode=0o700)
    config = app / "config.toml"
    config.touch(mode=0o600)
    config.write_text('[host]\nsource = "api"\n')
    (tmp_path / "source/docker-proxy").mkdir(parents=True, mode=0o700)
    for file in ("compose.yaml", "docker-proxy/haproxy.cfg"):
        (tmp_path / "source" / file).write_bytes((ROOT / file).read_bytes())
    result, _ = shell(
        f'METHOD={method} REPO={shlex.quote(str(ROOT))} PYTHON={shlex.quote(sys.executable)}\n' +
        r'''
ROLE=bot APP_DIR="$STATE_ROOT/app" SOURCE_DIR="$STATE_ROOT/source" PINNED_IMAGE=test-image
SRC="$SOURCE_DIR"
export SHAZZZBOT_INSTALL_ID=0123456789abcdef0123456789abcdef SHAZZZBOT_INSTALL_ROLE=bot
fs() { "$PYTHON" -I -B "$REPO/tools/setup_manage.py" "$@"; }
install_file() { mkdir -p "$(dirname "$2")"; printf '%s\n' "$1" > "$2"; }
install_files
''')
    assert result.returncode == 0, result.stderr
    service = yaml.safe_load((app / "compose.yaml").read_text())["services"]["shazzzbot"]
    assert service["volumes"] == ["./config.toml:/config/config.toml:ro",
                                  {"type": "bind", "source": str(app / "data"), "target": "/data",
                                   "bind": {"create_host_path": False}}]
    assert "build" not in service
    if method == "compose-image":
        assert service["image"] == "test-image"
    else:
        assert service["image"].endswith(":dev")


@pytest.mark.parametrize("method", ["docker-run", "bot-only"])
@pytest.mark.parametrize("profile", ["files", "api", "api-helper"])
def test_standalone_launch_uses_exact_mounts_for_the_configured_source(shell, method, profile):
    result, lines = shell(f'METHOD={method} PROFILE={profile}\n' + r'''
ROLE=bot APP_DIR="$STATE_ROOT/app" INSTALL_ID="example-owner" PINNED_IMAGE=image DOCKER_SOCK=/tmp/test.sock
installed_mounts() { printf '%s\n' "$PROFILE"; }
temp_in() { TMPF="$STATE_ROOT"; }
fs() { :; }
docker_socket_gid() { printf '99\n'; }
proxy_image() { printf 'proxy-image\n'; }
replace_container() { :; }
env_value() {
  case "$2" in
    HELPER_SOCKET_DIR) printf '/tmp/shazzzbot-helper/socket\n' ;;
    HELPER_GID) printf '10001\n' ;;
  esac
}
docker() {
  if [ "$1 $2" = "network inspect" ] && [ "$#" -gt 3 ]; then printf '%s\n' "$INSTALL_ID"; fi
  trace "$*"
}
run_containers test
''')
    assert result.returncode == 0, result.stderr
    bot_run, = (line for line in lines if line.startswith("run -d --name shazzzbot "))
    argv = shlex.split(bot_run)
    mounts = [argv[i + 1] for i, item in enumerate(argv[:-1]) if item in {"-v", "--mount"}]
    expected = []
    if profile == "files":
        expected.extend(["/proc:/host/proc:ro", "/sys:/host/sys:ro", "/var/local/emhttp:/host/emhttp:ro"])
        if Path("/tmp/notifications").is_dir():
            expected.append("type=bind,source=/tmp/notifications,target=/host/notifications,readonly")
    bind = next(item for item in mounts if item.endswith(",target=/data"))
    data = bind.removeprefix("type=bind,source=").removesuffix(",target=/data")
    expected.extend([f"{Path(data).parent}/config.toml:/config/config.toml:ro", bind])
    if profile != "api":
        expected.append("/tmp/shazzzbot-helper/socket:/run/shazzzbot-helper:ro")
    assert mounts == expected
    assert ("--group-add" in argv) is (profile != "api")
    assert any(line.startswith("run -d --name shazzzbot-proxy ") for line in lines) is (method == "docker-run")


@pytest.mark.parametrize(("profile", "fault"), [
    ("api", ""), ("api-helper", ""), ("api", "host-data"), ("api", "writable-config"),
    ("api", "extra-socket"), ("api-helper", "missing-socket"), ("api-helper", "writable-socket"),
    ("api", "foreign-container"), ("api", "anonymous-data"), ("api", "duplicate-data"),
])
def test_mount_check_gates_readiness_and_noop_for_owned_api_container(shell, profile, fault):
    result, lines = shell(f'PROFILE={profile} FAULT={shlex.quote(fault)}\n' + r'''
ROLE=bot METHOD=bot-only INSTALL_ID=expected PINNED_IMAGE=image
installed_mounts() { printf '%s\n' "$PROFILE"; }
docker() {
  trace "$*"
  case "$1 $2" in
    'image inspect') printf 'IMAGE\n' ;;
    'exec shazzzbot')
      if [ "${*: -1}" = ready-api ]; then printf '{"result": "api-ready"}\n'; fi
      return 0 ;;
    'inspect --format') if [[ "$*" == *Config.Image* ]]; then printf 'image\n'; else printf 'IMAGE\n'; fi ;;
    'inspect --type')
      if [ "$FAULT" = foreign-container ]; then printf 'unowned\n'; else printf 'expected\n'; fi
      if [ "$FAULT" = anonymous-data ]; then printf '/data volume true\n'; else printf '/data bind true\n'; fi
      if [ "$FAULT" = duplicate-data ]; then printf '/data bind true\n'; fi
      if [ "$FAULT" = writable-config ]; then printf '/config/config.toml bind true\n'
      else printf '/config/config.toml bind false\n'; fi
      if [ "$FAULT" = writable-socket ]; then printf '/run/shazzzbot-helper bind true\n'
      elif { [ "$PROFILE" = api-helper ] && [ "$FAULT" != missing-socket ]; } || [ "$FAULT" = extra-socket ]; then
        printf '/run/shazzzbot-helper bind false\n'
      fi
      if [ "$FAULT" = host-data ]; then printf '/host/proc bind false\n'; fi ;;
  esac
  return 0
}
if readiness; then printf 'ready\n'; fi
if runtime_matches; then printf 'match\n'; fi
'''.replace("printf 'IMAGE", f"printf '{IMAGE}"))
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ([] if fault else ["ready", "match"])
    assert any(line.startswith("exec ") for line in lines) is (not fault)
    mounts = [line for line in lines if line.startswith("inspect --type")]
    assert len(mounts) == 2
    assert all(".Mounts" in line and ".Destination" in line and ".RW" in line for line in mounts)
    assert all(".Source" not in line and ".Config.Env" not in line for line in mounts)
