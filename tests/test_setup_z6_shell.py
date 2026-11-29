import json
import subprocess
from pathlib import Path

import pytest

from tests.setup_shkit import bot, calls, env, run, runtime_app

__all__ = ["env"]


def test_declining_start_prepares_an_identity_that_can_resume(env):
    answers = "y\n\nn\n\n\n\n\n\n\nn\n"
    result = bot(env, "compose-image", stdin=answers)
    assert result.returncode == 0 and "not started" in result.stdout, result.stderr
    app = runtime_app(env)
    value = json.loads((app / ".setup-identity").read_text())
    assert len(value["install_id"]) == 32
    assert not (app / ".setup-state").exists()
    retry = bot(env, "compose-image", "--unattended", stdin="")
    assert retry.returncode == 0 and "already runs" not in retry.stdout, retry.stderr
    assert json.loads((app / ".setup-identity").read_text())["install_id"] == value["install_id"]


def test_dry_run_keeps_an_existing_pending_marker_and_never_creates_the_lock(env):
    backup = Path(env["SHAZZZBOT_BACKUP_DIR"])
    backup.mkdir()
    pending = backup / "pending"
    pending.write_text("manual recovery required")
    before = pending.stat()
    result = bot(env, "compose-image", "--dry-run", "--unattended", stdin="")
    assert result.returncode != 0 and "needs recovery" in result.stderr
    assert pending.read_text() == "manual recovery required" and pending.stat().st_mtime_ns == before.st_mtime_ns
    assert not Path(env["SHAZZZBOT_LOCK_FILE"]).exists()


@pytest.mark.parametrize("failure", ["assert", "remove"])
def test_failed_fresh_resource_cleanup_never_removes_files_needed_by_live_containers(tmp_path, failure):
    marker = tmp_path / "restored"
    script = '''
source tools/setup_prereqs.sh
HELPER_CHANGED=0 BACKUP_PATH=verified ST_REF= SERVICE_CHANGED=1 METHOD=compose-image ROLE=bot
APP_DIR="$1" HELPER_DIR="$1/helper"
root="$1"
touch "$APP_DIR/compose.yaml"
service() { echo shazzzbot; }
compose_file() { echo compose.yaml; }
failure="$2"
assert_resources() { [ "$failure" != assert ]; }
compose() { return 1; }
fs() { touch "$root/restored"; }
warn() { printf '%s\\n' "$1" >&2; }
rollback
'''
    result = subprocess.run(["bash", "-c", script, "rollback", str(tmp_path), failure],
                            check=False, capture_output=True, text=True)
    assert result.returncode == 1 and "before file restoration" in result.stderr
    assert not marker.exists() and (tmp_path / "compose.yaml").exists()


def test_selected_docker_socket_is_the_compose_proxy_bind_source():
    assert '${SHAZZZBOT_DOCKER_SOCK:-/var/run/docker.sock}:/var/run/docker.sock' in Path("compose.yaml").read_text()
    source = Path("tools/setup_prereqs.sh").read_text()
    assert 'docker info --format \'{{.ID}}\'' in source and 'http://docker-proxy:2375/info' in source


def test_a_missing_release_of_this_setup_stops_before_any_install_change(env):
    curl = Path(env["STUB_ROOT"]) / "bin/curl"
    curl.write_text(curl.read_text().replace('*code.test*)', '*v1.2.3/release.json*) exit 22 ;;\n  *code.test*)', 1))
    result = bot(env, "compose-image", "--unattended", stdin="")
    assert result.returncode != 0 and "release v1.2.3 (this setup.sh)" in result.stdout + result.stderr
    assert "cannot download the release digest manifest" in result.stderr
    assert " up " not in calls(env) and not Path(env["SHAZZZBOT_APP_DIR"]).exists()



def test_a_helper_that_fails_verification_stops_before_any_install_change(env):
    bundle = Path(env["STUB_ROOT"]) / "bundle"
    setup = bundle / "setup.sh"
    old = 'HELPER_DIR="$(fs resolve-helper "$HELPER_DIR")" || die'
    assert setup.read_text().count(old) == 1
    setup.write_text(setup.read_text().replace(old, 'HELPER_DIR="$HELPER_DIR" || die'))
    with (bundle / "tools/setup_helper_only.sh").open("a") as host:
        host.write("helper_preflight() { HELPER_PREFLIGHT_DONE=1; }\nhelper_flash_policy() { :; }\n"
                   "eval \"$(declare -f missing | sed '1s/missing/host_missing/')\"\n"
                   "missing() { [ \"$1\" = helper ] || host_missing \"$@\"; }\n")
    result = run(env, "--role", "bot", "--method", "compose-image", "--helper", "--unattended")
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "release v1.2.3 (this setup.sh)" in output
    assert "invalid platform helper manifest; nothing was executed" in output
    assert " up " not in calls(env)
    for path in (env["SHAZZZBOT_APP_DIR"], env["SHAZZZBOT_HELPER_DIR"]):
        assert not Path(path).exists()
