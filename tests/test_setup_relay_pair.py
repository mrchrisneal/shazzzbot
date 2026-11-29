import base64
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
KEY = "k" * 32
PAIR = f"https://relay.example:8443,{KEY},{'a' * 64}"


def shell(body, env, *, timeout=15):
    return subprocess.run(["/bin/bash", "-c", "set -Eeuo pipefail\n" + body], env={**os.environ, **env},
                          capture_output=True, text=True, timeout=timeout, check=False)


@pytest.mark.skipif(os.geteuid() != 0, reason="relay credential ownership needs root")
@pytest.mark.parametrize("result", ["ok", "missing", "failed", "empty", "multiple", "invalid", "ipv6", "timeout"])
def test_pairing_output_uses_one_ipv4_or_a_safe_optional_template(tmp_path, result):
    app = tmp_path / "app"
    data = app / "data"
    data.mkdir(parents=True, mode=0o700)
    key = data / "api.key"
    key.write_text(KEY + "\n")
    key.chmod(0o600)
    os.chown(key, 10001, 10001)
    certificate = b"relay certificate fixture"
    (data / "cert.pem").write_text("-----BEGIN CERTIFICATE-----\n" + base64.b64encode(certificate).decode() +
                                   "\n-----END CERTIFICATE-----\n")
    os.chown(data / "cert.pem", 10001, 10001)
    os.chown(data, 10001, 10001)
    binary = tmp_path / "bin"
    binary.mkdir()
    for name, target in (("python3", sys.executable), ("timeout", shutil.which("timeout")),
                         ("sleep", shutil.which("sleep"))):
        (binary / name).symlink_to(target)
    if result != "missing":
        commands = {"ok": "printf '198.51.100.7\\n'", "failed": "exit 1", "empty": "exit 0",
                    "multiple": "printf '198.51.100.7\\n198.51.100.8\\n'",
                    "invalid": "printf '198.51.100.7;command\\n'", "ipv6": "printf '2001:db8::1\\n'",
                    "timeout": "exec sleep 30"}
        stub = binary / "tailscale"
        stub.write_text("#!/bin/bash\n[ \"$*\" = 'ip -4' ] || exit 91\n" + commands[result] + "\n")
        stub.chmod(0o700)
    run = shell('''
source "$SETUP_HOME/tools/setup_deploy.sh"
bounded() { timeout --foreground "${COMMAND_TIMEOUT:-10}" "$@"; }
die() { printf '%s\n' "$*" >&2; exit 1; }
trap 'printf "unexpected ERR trap\\n" >&2; exit 90' ERR
RELAY_BIND=127.0.0.1
print_relay_lines
[ "$RELAY_BIND" = 127.0.0.1 ]
''', {"SETUP_HOME": str(ROOT), "APP_DIR": str(app), "RELAY_PORT": "8443", "PATH": str(binary)})
    assert run.returncode == 0, run.stderr
    assert run.stderr == "" and run.stdout.count(KEY) == 1
    address = "198.51.100.7" if result == "ok" else "<this machine's address>"
    pairing = f"RELAY=https://{address}:8443,{KEY},{hashlib.sha256(certificate).hexdigest()}"
    assert run.stdout.splitlines().count(pairing) == 1
    assert ("Using this machine's Tailscale" if result == "ok" else "Pairing template: replace") in run.stdout
    for expected in ("directly on TCP 8443", "Tailscale is recommended", "Set RELAY_BIND",
                     "bash setup.sh --role relay --action reinstall", "No port forward is needed with Tailscale",
                     "does not change RELAY_BIND", "open the host firewall"):
        assert expected in run.stdout


@pytest.mark.parametrize("name", ["SHAZZZBOT_RELAY_URL", "SHAZZZBOT_RELAY_KEY", "SHAZZZBOT_RELAY_FINGERPRINT_2"])
def test_old_unattended_connection_names_refuse_before_mutation(tmp_path, name):
    run = shell('''
source "$SETUP_HOME/tools/setup_configure.sh"
die() { printf '%s\n' "$*" >&2; exit 1; }
mark_mutation() { printf 'unexpected mutation\n'; exit 91; }
create_configs
''', {"SETUP_HOME": str(ROOT), "APP_DIR": str(tmp_path / "absent"), "ROLE": "bot", name: "",
      "SHAZZZBOT_RELAY": PAIR})
    assert run.returncode == 1 and "use SHAZZZBOT_RELAY" in run.stderr
    assert "unexpected" not in run.stdout and not (tmp_path / "absent").exists()


def test_real_container_wizard_passes_the_pair_by_name_not_by_value(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "config.toml").write_text("config_format = 1\n")
    out = tmp_path / "wizard"
    out.mkdir()
    run = shell('''
unset SHAZZZBOT_WIZARD_PYTHON
source "$SETUP_HOME/tools/setup_configure.sh"
die() { printf '%s\n' "$*" >&2; exit 1; }
dry() { return 1; }
mark_mutation() { :; }
ensure_image() { :; }
temp_in() { TMPF="$TEST_OUT"; }
fs() { :; }
wizard_image() { printf 'test-image'; }
docker() { printf '%s\n' "$@"; }
create_configs
''', {"SETUP_HOME": str(ROOT), "SRC": str(ROOT), "APP_DIR": str(app), "ROLE": "bot", "MODE": "setup",
      "ACTION": "repair", "HELPER": "no", "METHOD": "compose-image", "WORK_ROOT": str(tmp_path),
      "TEST_OUT": str(out), "BACKUP_ROOT": str(tmp_path / "backup"), "UNATTENDED": "1",
      "SHAZZZBOT_RELAY": PAIR})
    assert run.returncode == 0, run.stderr
    args = run.stdout.splitlines()
    assert args[args.index("SHAZZZBOT_RELAY") - 1] == "-e"
    assert "--read-only" in args and "--no-prompt" in args and "-I" in args
    assert KEY not in run.stdout and KEY not in run.stderr
    assert not any(name.startswith("SHAZZZBOT_RELAY_URL") for name in args)


def test_failed_deploy_never_replays_prefixed_pairing_assignments(tmp_path):
    run = shell('''
source "$SETUP_HOME/tools/setup_deploy.sh"
dry() { return 1; }
prepared_identity() { :; }
save_launch_record() { :; }
compose_rollback_ready() { :; }
LAUNCH_SHA=
mark_mutation() { :; }
ensure_image() { :; }
ensure_dirs() { :; }
start() { :; }
healthy() { return 1; }
say() { printf '%s\n' "$*"; }
die() { printf '%s\n' "$*" >&2; exit 1; }
logs_since() { printf 'safe diagnostic\n2026-11-16 INFO RELAY=%s\n[prefix] RELAY_2=%s\n' "$PAIR" "$PAIR"; }
deploy
''', {"SETUP_HOME": str(ROOT), "APP_DIR": str(tmp_path), "ST_METHOD": "", "CODE_CHANGED": "1",
      "MODE": "upgrade", "ROLE": "relay", "METHOD": "compose-image", "REF": "test-ref",
      "HEALTH_TIMEOUT": "0", "PAIR": PAIR})
    assert run.returncode == 1 and "safe diagnostic" in run.stderr
    assert KEY not in run.stdout + run.stderr and "RELAY=" not in run.stderr and "RELAY_2=" not in run.stderr
