import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.test_setup_platform_bundle import bundle, run

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "tools/setup_source.sh"

HARNESS = r'''
set -euo pipefail
source "$1"
say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
dry() { [ "$DRY_RUN" = 1 ]; }
plan() { printf '[dry-run] %s\n' "$*"; }
bounded() { command timeout 5 "$@"; }
temp_in() { TMPF="$(mktemp "$@")"; }
curl() {
  printf '%s\n' "$*" >> "$REQUESTS"
  case "${*: -1}" in
    */release.json)
      if [ "$RESPONSE" = oversize ]; then printf 'Maximum file size exceeded\n' >&2; return 63; fi
      if [ "$RESPONSE" = failed ]; then return 22; fi ;;
  esac
  local previous='' argument output=''
  for argument in "$@"; do
    if [ "$previous" = -o ]; then output="$argument"; fi
    previous="$argument"
  done
  printf 'fixture asset\n' > "$output"
}
fs() {
  case "$1" in
    mkdir) mkdir -m 700 -- "$2" ;;
    release-signed) printf '{"version":"%s"}\n' "$3" ;;
    release-data)
      case "$3" in image) printf 'pinned-image\n' ;; source_sha256) printf '%s\n' "$SIGNED_SHA" ;; esac ;;
    extract) printf 'verified extraction\n' ;;
    *) die 'unexpected filesystem command' ;;
  esac
}
stage_release
stage_release
printf 'SELECTED=%s\n' "$REF"
'''
SIGNED = "b" * 64


def fetch(tmp_path, *, own="v1.2.3", installed="", explicit="", response="ok", dry=False, git=False, handoff=""):
    app, work = tmp_path / "app", tmp_path / "work"
    app.mkdir(mode=0o700)
    work.mkdir(mode=0o700)
    config = app / "config.toml"
    config.write_bytes(b"operator config retained exactly\n")
    if git:
        (app / ".git").mkdir()
    requests = tmp_path / "requests"
    env = {**os.environ, "APP_DIR": str(app), "WORK_ROOT": str(work), "SETUP_HOME": str(ROOT),
           "VERSION_TAG": explicit, "OWN_TAG": own, "SOURCE_SHA256": handoff, "SIGNED_SHA": SIGNED,
           "RELEASE_STAGED": "0", "ST_REF": installed, "DRY_RUN": str(int(dry)), "RESPONSE": response,
           "SOURCE_URL": "https://release.example.com/download", "REQUESTS": str(requests)}
    result = subprocess.run(["bash", "-c", HARNESS, "setup-source", str(SOURCE)], env=env, input="", text=True,
                            capture_output=True, timeout=10, check=False)
    assert config.read_bytes() == b"operator config retained exactly\n"
    assert set(app.iterdir()) == {config, *((app / ".git",) if git else ())}
    calls = requests.read_text().splitlines() if requests.exists() else []
    return result, calls, work


def test_an_older_setup_cannot_downgrade_a_newer_installed_release(tmp_path):
    result, calls, work = fetch(tmp_path, installed="v1.10.0", own="v1.9.0")
    assert result.returncode == 1
    assert "this setup.sh is release v1.9.0, older than installed v1.10.0" in result.stderr
    assert "--version" in result.stderr
    assert calls == [] and list(work.iterdir()) == []


@pytest.mark.parametrize("installed,own", [("v1.9.0", "v1.9.0"), ("v1.9.0", "v1.10.0"),
                                          ("", "v1.0.0"), ("a" * 40, "v1.0.0")])
def test_equal_newer_fresh_and_commit_based_installs_stage_this_setups_release_once(tmp_path, installed, own):
    result, calls, work = fetch(tmp_path, installed=installed, own=own)
    assert result.returncode == 0, result.stderr
    assert f"SELECTED={own}" in result.stdout and f"release {own} (this setup.sh)" in result.stdout
    assert len(calls) == 2
    assert calls[0].endswith(f"/{own}/release.json")
    assert calls[1].endswith(f"/{own}/source.tar.gz")
    assert len(list(work.iterdir())) == 2


def test_explicit_release_still_allows_an_operator_selected_rollback(tmp_path):
    result, calls, _ = fetch(tmp_path, installed="v1.10.0", own="v1.10.0", explicit="v1.9.0")
    assert result.returncode == 0, result.stderr
    assert "SELECTED=v1.9.0" in result.stdout and "release v1.9.0 (--version)" in result.stdout
    assert calls[0].endswith("/v1.9.0/release.json")


@pytest.mark.parametrize("tag", ["v1.2", "1.2.3", "v01.2.3", "v1.02.3", "v1.2.03",
                                 "v1000000000.0.0", "v1.2.3-rc.1", "v1.2.3\nextra"])
@pytest.mark.parametrize("explicit", [False, True])
def test_malformed_selected_tags_are_refused_before_staging_or_asset_requests(tmp_path, tag, explicit):
    result, calls, work = fetch(tmp_path, own="v1.2.3" if explicit else tag, explicit=tag if explicit else "")
    assert result.returncode == 1
    assert "release tag must be canonical vX.Y.Z" in result.stderr
    assert calls == [] and list(work.iterdir()) == []


@pytest.mark.parametrize("response", ["oversize", "failed"])
def test_manifest_failure_or_oversize_downloads_no_source_and_changes_no_install(tmp_path, response):
    result, calls, _ = fetch(tmp_path, response=response)
    assert result.returncode == 1 and "cannot download the release digest manifest" in result.stderr
    assert len(calls) == 1 and calls[0].endswith("/v1.2.3/release.json")
    assert "--max-filesize 65536" in calls[0]
    assert "--proto =https" in calls[0] and "--max-time 30" in calls[0]


def test_dry_run_selects_the_release_once_and_stages_nothing(tmp_path):
    result, calls, work = fetch(tmp_path, installed="v1.9.0", own="v1.10.0", dry=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("release v1.10.0 (this setup.sh)") == 1
    assert "[dry-run] download the v1.10.0 source files" in result.stdout and "SELECTED=v1.10.0" in result.stdout
    assert calls == [] and list(work.iterdir()) == []


def test_git_checkout_is_refused_without_any_release_request(tmp_path):
    result, calls, work = fetch(tmp_path, git=True)
    assert result.returncode == 1 and "git checkout" in result.stderr
    assert calls == [] and list(work.iterdir()) == []


def test_the_bootstrap_digest_must_match_the_signed_source_of_this_release(tmp_path):
    result, calls, _ = fetch(tmp_path, handoff=SIGNED)
    assert result.returncode == 0, result.stderr
    assert len(calls) == 2
    other = tmp_path / "other"
    other.mkdir()
    result, calls, _ = fetch(other, handoff="c" * 64)
    assert result.returncode == 1 and "not the signed source of release v1.2.3" in result.stderr
    assert not any(call.endswith("source.tar.gz") for call in calls)


def test_the_bootstrap_digest_refuses_a_different_release(tmp_path):
    result, calls, _ = fetch(tmp_path, explicit="v1.2.2", handoff=SIGNED)
    assert result.returncode == 1 and "belongs to release v1.2.3, not v1.2.2" in result.stderr
    assert not any(call.endswith("source.tar.gz") for call in calls)


@pytest.mark.parametrize("field", ["image", "source_sha256"])
def test_forged_release_cannot_reach_extraction_or_docker(tmp_path, field):
    remote, _, _ = bundle(tmp_path)
    value = json.loads((tmp_path / "release.json").read_bytes())
    value[field] = ("ghcr.io/example/other@sha256:" + "a" * 64) if field == "image" else "a" * 64
    (remote / "release.json").write_text(json.dumps(value))
    result = run(tmp_path, action="source")
    assert result.returncode != 0 and "release signature does not verify" in result.stderr
    assert not (tmp_path / "extracted").exists() and not (tmp_path / "docker-called").exists()
    assert "source.tar.gz" not in (tmp_path / "fetches").read_text()


def test_release_field_refuses_a_different_tag_before_reading_a_field():
    script = r'''
source "$1"
die() { printf '%s\n' "$*" >&2; exit 1; }
fs() { exit 99; }
RELEASE_VERIFIED_TAG=v1.0.0
release_field v2.0.0 image
'''
    result = subprocess.run(["bash", "-c", script, "release-field", str(SOURCE)], capture_output=True,
                            text=True, timeout=10, check=False)
    assert result.returncode == 1 and "not verified for this version" in result.stderr
