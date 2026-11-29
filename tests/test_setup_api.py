import asyncio
import os
import ssl
import subprocess
import sys
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from shazzzbot import hostsource, unraidapi
from shazzzbot.unraidapi import DOCUMENTS, Operation
from tests.test_unraidapi_client import KEY, serve, tls
from tests.test_unraidapi_integration import fixture_response
from tools import setup_config

__all__ = ["tls"]
pytestmark = pytest.mark.usefixtures("api_mode")

ROOT = Path(__file__).resolve().parents[1]
NETWORK = "a" * 64
PROBE_NETWORK = "b" * 64
PROBE_CONTAINER = "c" * 64
IMAGE = "sha256:" + "d" * 64
INSTALL = "e" * 32


def write_candidate(folder, url, overrides="", *, events=False, key=KEY):
    (folder / ".env").write_text(f"DISCORD_TOKEN=example-placeholder\nUNRAID_API_KEY={key}\n")
    (folder / "config.toml").write_text(
        'config_format = 1\nguild_id = 1\n[[outputs]]\nchannel = 2\n'
        f'[events]\nenabled = {str(events).lower()}\n[host]\nsource = "api"\n'
        f'[unraid_api]\nurl = "{url}"\n{overrides}'
    )


@pytest.mark.parametrize(("trust", "mode", "allowed"), [
    (False, "default", False),
    (True, "wrong name", False),
    (True, "name", True),
    (False, "wrong pin", False),
    (False, "pin", True),
])
def test_setup_peer_identity_is_verified_before_sending_http(tmp_path, tls, monkeypatch, capsys, trust, mode, allowed):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if trust:
        ctx.load_verify_locations(cafile=tls[1])
    monkeypatch.setattr(aiohttp.connector, "_SSL_CONTEXT_VERIFIED", ctx)
    monkeypatch.setenv("UNRAID_API_KEY", "fixture-ambient-value")
    seen = []
    responses = fixture_response()

    async def handler(request):
        body = await request.json()
        op = Operation(body["operationName"])
        root, document = DOCUMENTS[op]
        assert body == {"operationName": op.value, "query": document}
        seen.append(request.headers["x-api-key"])
        return web.json_response({"data": {root: responses[op]}})

    async def exercise():
        async with serve(tls, handler) as url:
            overrides = {
                "name": 'tls_name = "unraid.example"\n',
                "wrong name": 'tls_name = "wrong.example"\n',
                "pin": f'tls_sha256 = "{tls[2]}"\n',
                "wrong pin": f'tls_sha256 = "{"0" * 64}"\n',
            }
            write_candidate(tmp_path, url, overrides.get(mode, ""))
            assert await setup_config.probe_api_candidate(tmp_path) == int(not allowed)

    asyncio.run(exercise())
    assert seen == ([KEY] * (len(responses) - 1) if allowed else [])
    assert os.environ["UNRAID_API_KEY"] == "fixture-ambient-value"
    output = capsys.readouterr().out
    assert KEY not in output and "127.0.0.1" not in output
    assert ("TLS verification failed" in output) is (not allowed)
    assert ("Unraid 7.3.3, API 4.37.5-2" in output) is allowed


@pytest.mark.parametrize(("case", "operation", "events", "allowed", "notice"), [
    ("unauthorized", Operation.INFO, False, False, "Access denied"),
    ("forbidden", Operation.VMS, False, False, "Access denied"),
    ("version", Operation.INFO, False, False, "Use Unraid 7.2.8"),
    ("malformed", Operation.METRICS, False, False, "API returned invalid data"),
    ("malformed", Operation.ARRAY, False, False, "API returned invalid data"),
    ("malformed", Operation.ARCHIVE, True, False, "API returned invalid data"),
    ("malformed", Operation.ARCHIVE, False, True, "Event archive: disabled"),
    ("malformed", Operation.NETWORK, False, True, "Network: WARNING"),
    ("missing", Operation.VMS, False, True, "VM inventory: WARNING"),
    ("timeout", Operation.METRICS, False, False, "The read timed out"),
])
def test_setup_uses_fixed_failure_categories_and_requires_core_reads(
        tmp_path, tls, monkeypatch, capsys, case, operation, events, allowed, notice):
    responses = fixture_response()
    seen = []
    closed = []
    original_close = hostsource.ApiSource.close

    async def close(source):
        await original_close(source)
        closed.append(source)

    monkeypatch.setattr(hostsource.ApiSource, "close", close)
    if case == "timeout":
        monkeypatch.setattr(unraidapi, "REQUEST_TIMEOUT", 0.2)

    async def handler(request):
        op = Operation((await request.json())["operationName"])
        seen.append(op)
        root, _ = DOCUMENTS[op]
        data = responses[op]
        if op is operation:
            if case in {"unauthorized", "forbidden"}:
                status = 401 if case == "unauthorized" else 403
                return web.Response(text="reflected " + KEY, status=status)
            if case == "version":
                data["versions"]["core"]["unraid"] = "7.2.7"
            if case == "timeout":
                await asyncio.sleep(1)
            if case in {"malformed", "missing"}:
                data = ["reflected " + KEY] if case == "malformed" else None
        return web.json_response({"data": {root: data}})

    async def exercise():
        async with serve(tls, handler) as url:
            write_candidate(tmp_path, url, f'tls_sha256 = "{tls[2]}"\n', events=events)
            assert await setup_config.probe_api_candidate(tmp_path) == int(not allowed)

    asyncio.run(exercise())
    streams = capsys.readouterr()
    assert notice in streams.out
    assert KEY not in streams.out + streams.err
    assert len(closed) == 1 and not closed[0].report().admitted
    if operation is Operation.INFO:
        assert seen == [operation]
    if not events:
        assert Operation.ARCHIVE not in seen


def test_probe_cli_does_not_use_ambient_key_or_send_for_invalid_config(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("UNRAID_API_KEY", KEY)

    async def unexpected(*args, **kwargs):
        pytest.fail("invalid candidate reached the Unraid client")

    monkeypatch.setattr(hostsource.ApiSource, "start", unexpected)
    write_candidate(tmp_path, "https://unraid.example", key="")
    assert setup_config.main(["--probe-api", str(tmp_path)]) == 1
    write_candidate(tmp_path, "https://unraid.example")
    path = tmp_path / "config.toml"
    path.write_text(path.read_text().replace('source = "api"', 'source = "files"'))
    assert setup_config.main(["--probe-api", str(tmp_path)]) == 1
    assert KEY not in capsys.readouterr().err


@pytest.mark.parametrize(("mode", "method"), [
    ("owned", "compose-image"), ("fresh", "docker-run"), ("failure", "compose-image"),
    ("unowned", "compose-image"), ("dry", "compose-image"), ("build", "compose-build"),
])
def test_probe_runner_uses_only_the_verified_image_and_manages_only_its_resources(tmp_path, mode, method):
    script = r'''
set -euo pipefail
source "$ROOT/tools/setup_prereqs.sh"
source "$ROOT/tools/setup_api.sh"
dry() { [ "$MODE" = dry ]; }
die() { printf '%s\n' "$*" >&2; exit 1; }
warn() { printf '%s\n' "$*" >&2; }
wizard_image() { printf 'app-image\n'; }
bounded() { "$@"; }
docker() {
  printf '%s\n' "$*" >> "$TRACE"
  case "$1 $2" in
    'image inspect')
      if [[ "$*" = *Config.Labels* ]]; then printf '%s\n' "$INSTALL_ID"; else printf '%s\n' "$IMAGE"; fi ;;
    'network ls')
      if [[ "$*" = *label=* ]]; then
        if [ -f "$STATE/network" ]; then printf '%s\n' "$PROBE_NETWORK"; fi
      elif [[ "$MODE" = owned || "$MODE" = unowned || "$MODE" = build ]]; then printf '%s\n' "$NETWORK"; fi ;;
    'network inspect')
      if [ "$MODE" = unowned ]; then printf 'shazzzbot_default bridge other\n'
      else printf 'shazzzbot_default bridge %s\n' "$INSTALL_ID"; fi ;;
    'network create') touch "$STATE/network"; printf '%s\n' "$PROBE_NETWORK" ;;
    'container ls')
      if [ -f "$STATE/container" ]; then printf '%s\n' "$PROBE_CONTAINER"; fi ;;
    'container rm') rm "$STATE/container" ;;
    'network rm') rm "$STATE/network" ;;
    'run --rm')
      if [ "$MODE" = failure ]; then touch "$STATE/container"; return 124; fi ;;
    *) return 90 ;;
  esac
}
probe_api_candidate "$STATE/candidate"
'''
    env = {**os.environ, "ROOT": str(ROOT), "SRC": str(ROOT), "STATE": str(tmp_path), "MODE": mode,
           "METHOD": method, "PROJECT": "shazzzbot", "INSTALL_ID": INSTALL, "IMAGE": IMAGE,
           "NETWORK": NETWORK, "PROBE_NETWORK": PROBE_NETWORK, "PROBE_CONTAINER": PROBE_CONTAINER,
           "TRACE": str(tmp_path / "trace"), "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]}
    result = subprocess.run(["bash", "-c", script], env=env, text=True, capture_output=True,
                            timeout=20, check=False)
    assert result.returncode == {"failure": 124, "unowned": 1}.get(mode, 0), result.stderr
    trace = tmp_path / "trace"
    if mode == "dry":
        assert not trace.exists()
        return
    lines = trace.read_text().splitlines()
    runs = [line for line in lines if line.startswith("run ")]
    if mode == "unowned":
        assert "needs the owned bridge" in result.stderr
        assert not runs
        return
    assert len(runs) == 1
    target = NETWORK if mode in {"owned", "build"} else PROBE_NETWORK
    assert all(part in runs[0] for part in ("--pull never", f"--network {target}", "--cap-drop ALL",
                                           "--read-only", f"{tmp_path}/candidate:/candidate:ro",
                                           f"{IMAGE} python -I -B /setup/setup_config.py --probe-api /candidate"))
    assert not any(part in runs[0] for part in ("/host/", "docker.sock", "--env-file", KEY))
    assert any("Config.Labels" in line for line in lines) is (mode == "build")
    assert not (tmp_path / "network").exists() and not (tmp_path / "container").exists()
    assert f"network rm {NETWORK}" not in lines
    assert (f"network rm {PROBE_NETWORK}" in lines) is (mode in {"fresh", "failure"})
    assert (f"container rm -fv {PROBE_CONTAINER}" in lines) is (mode == "failure")


def test_probe_refusal_recovery_does_not_repin_or_start_previous_compose(tmp_path):
    script = r'''
set -euo pipefail
source "$ROOT/tools/setup_prereqs.sh"
ROLE=bot METHOD=compose-image ST_REF=v1.2.3 HELPER_CHANGED=0 SERVICE_CHANGED=0
OLD_BOT_IMAGE="$IMAGE" OLD_PROXY_IMAGE="" BACKUP_PATH="$STATE/backup" APP_DIR="$STATE/app" HELPER_DIR="$STATE/helper"
service() { printf 'shazzzbot\n'; }
candidate_mode() { printf 'api\n'; }
bounded() { :; }
probe_api_candidate() { return 1; }
die() {
  printf '%s\n' "$*" >&2
  rollback
  exit 1
}
fs() { printf 'fs %s\n' "$1"; [ "$1" = restore ]; }
healthy() { printf 'healthy %s\n' "$1"; [ "$1" = now ]; }
compose() { exit 92; }
validate_candidate "$STATE"
'''
    env = {**os.environ, "ROOT": str(ROOT), "SRC": str(ROOT), "STATE": str(tmp_path), "IMAGE": IMAGE,
           "SHAZZZBOT_WIZARD_PYTHON": sys.executable}
    result = subprocess.run(["bash", "-c", script], env=env, text=True, capture_output=True,
                            timeout=20, check=False)
    assert result.returncode == 1
    assert result.stdout.splitlines() == ["fs restore", "healthy now"], result.stderr
    assert "preflight refused the candidate" in result.stderr


@pytest.mark.parametrize("error", [OSError, unraidapi.Error, TimeoutError])
def test_probe_reports_an_unreachable_api_without_details(tmp_path, monkeypatch, capsys, error):
    detail = "fixture-private-detail"

    async def fail(*args, **kwargs):
        raise error(f"{KEY} {detail}")

    monkeypatch.setattr(hostsource.ApiSource, "start", fail)
    write_candidate(tmp_path, "https://unraid.example")
    assert setup_config.main(["--probe-api", str(tmp_path)]) == 1
    captured = capsys.readouterr()
    assert "Unraid API probe failed" in captured.err
    assert KEY not in captured.err + captured.out and detail not in captured.err + captured.out
