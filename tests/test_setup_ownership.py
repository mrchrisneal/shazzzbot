import os
import subprocess
from pathlib import Path

import pytest

INSTALL_ID = "a" * 32


@pytest.mark.parametrize("label", [INSTALL_ID, "b" * 32, "", "<no value>", "manual", "invalid:identity"])
def test_container_requires_the_exact_current_install_label(tmp_path, label):
    script = Path("tools/setup_prereqs.sh").resolve()
    trace = tmp_path / "calls"
    command = '''
set -eu
source "$1"
PROJECT=shazzzbot ST_METHOD=""
die() { printf '%s\\n' "$*" >&2; exit 3; }
docker() {
  printf '%s\\n' "$*" >> "$TRACE"
  case "$*" in
    "container inspect candidate") return 0 ;;
    *org.shazzzbot.install*) printf '%s\\n' "$LABEL" ;;
    *) return 4 ;;
  esac
}
assert_container candidate
'''
    result = subprocess.run(["bash", "-c", command, "ownership", str(script)],
                            env={**os.environ, "INSTALL_ID": INSTALL_ID, "LABEL": label, "TRACE": str(trace)},
                            capture_output=True, text=True, check=False, timeout=5)
    assert result.returncode == (0 if label == INSTALL_ID else 3), result.stderr
    calls = trace.read_text().splitlines()
    assert len(calls) == 2 and calls[0] == "container inspect candidate"
    assert "org.shazzzbot.install" in calls[1]
    assert not any("com.docker.compose" in line for line in calls)
    assert not result.stdout
    if label != INSTALL_ID:
        assert "not owned by this install" in result.stderr or "belongs to another install" in result.stderr


def test_absent_container_needs_no_ownership_query(tmp_path):
    script = Path("tools/setup_prereqs.sh").resolve()
    trace = tmp_path / "calls"
    command = '''
set -eu
source "$1"
PROJECT=shazzzbot
docker() { printf '%s\\n' "$*" >> "$TRACE"; return 1; }
assert_container candidate
'''
    result = subprocess.run(["bash", "-c", command, "ownership", str(script)],
                            env={**os.environ, "INSTALL_ID": INSTALL_ID, "TRACE": str(trace)},
                            capture_output=True, text=True, check=False, timeout=5)
    assert result.returncode == 0, result.stderr
    assert trace.read_text().splitlines() == ["container inspect candidate"]


@pytest.mark.parametrize(("kind", "case"), [
    ("container", "stale"), ("network", "stale"), ("container", "unrelated"), ("network", "unrelated"),
    ("container", "missing"), ("network", "missing"), ("container", "unreadable"), ("network", "unreadable"),
    ("container", "replay"), ("network", "rollback"),
])
def test_compose_ownership_refusal_only_hints_on_a_proven_stale_label(tmp_path, kind, case):
    script = Path("tools/setup_prereqs.sh").resolve()
    trace = tmp_path / "calls"
    command = r'''
set -eu
source "$1"
ROLE=bot ST_ROLE=bot METHOD=compose-image ST_METHOD=compose-image ST_REF=v1.0.0
PROJECT=shazzzbot APP_DIR='/some app'
REPLAYING=0 ROLLING_BACK=0
if [ "$CASE" = replay ]; then REPLAYING=1; fi
if [ "$CASE" = rollback ]; then ROLLING_BACK=1; fi
warn() { printf '%s\n' "$*" >&2; }
die() { warn "$*"; exit 3; }
compose_file() { echo compose.yaml; }
fs() {
  printf '%s\n' "$*" >> "$TRACE"
  [ "$1" = compose-stale-id ] && [ "$2" = "$APP_DIR" ] && [ "$3" = "$STALE" ] || return 4
  echo 1
}
docker() {
  printf '%s\n' "$*" >> "$TRACE"
  case "$*" in
    "ps -aq --filter label=com.docker.compose.project=shazzzbot")
      if [ "$KIND" = container ]; then echo candidate; fi ;;
    "container inspect candidate"|"network inspect shazzzbot_default") return 0 ;;
    *org.shazzzbot.install*)
      case "$CASE" in
        unreadable) return 4 ;;
        missing) echo '' ;;
        unrelated) echo "$OTHER" ;;
        *) echo "$STALE" ;;
      esac ;;
    *) return 4 ;;
  esac
}
assert_resources
'''
    env = {**os.environ, "TRACE": str(trace), "INSTALL_ID": INSTALL_ID, "KIND": kind, "CASE": case,
           "STALE": "b" * 32, "OTHER": "c" * 32}
    result = subprocess.run(["bash", "-c", command, "ownership", str(script)], env=env, capture_output=True,
                            text=True, check=False, timeout=5)
    assert result.returncode != 0, result.stdout + result.stderr
    assert not result.stdout
    assert ("Set SHAZZZBOT_INSTALL_ID" in result.stderr) is (case == "stale")
    if case == "stale":
        assert "/some app/.setup-identity" in result.stderr and "/some app/compose.yaml" in result.stderr
        assert "belongs exclusively" in result.stderr
        assert ("Recreate only those services" in result.stderr) is (kind == "container")
    if case != "unreadable":
        assert "not owned by this install" in result.stderr
    calls = trace.read_text().splitlines()
    assert all(line.startswith(("ps ", "container inspect ", "network inspect ", "inspect ", "compose-stale-id "))
               for line in calls)
