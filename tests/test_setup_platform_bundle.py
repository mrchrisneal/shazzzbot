import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from tools import build_helper

ROOT = Path(__file__).resolve().parent.parent
TAG = "v1.2.3"


def sign_release(root, remote):
    key = root / "signing-key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                   capture_output=True, check=True, timeout=10)
    (root / "signers").write_text("shazzzbot-release " + key.with_suffix(".pub").read_text())
    release = json.loads((root / "release.json").read_bytes())
    files = {"format": 1, "project": "shazzzbot", "version": TAG, "revision": release["revision"],
             "image": release["image"], "files": sorted([
                 {"path": "helper/" + name, "sha256": hashlib.sha256((remote / name).read_bytes()).hexdigest(),
                  "bytes": (remote / name).stat().st_size}
                 for name in ("helper.pyz", "helper-unraid.json", "shazzzbot-helper-unraid.py")],
                 key=lambda row: row["path"])}
    (remote / "files.json").write_text(json.dumps(files))
    hashes = {name: hashlib.sha256((remote / name).read_bytes()).hexdigest() for name in (
        "files.json", "helper.pyz", "helper-unraid.json", "shazzzbot-helper-unraid.py")}
    hashes.update({"release.json": hashlib.sha256((root / "release.json").read_bytes()).hexdigest(),
                   "source.tar.gz": release["source_sha256"]})
    (remote / "SHA256SUMS").write_text("".join(f"{digest}  {name}\n" for name, digest in hashes.items()))
    for name in ("files.json", "SHA256SUMS"):
        subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(key), "-n", "shazzzbot-release",
                        str(remote / name)], capture_output=True, check=True, timeout=10)


def bundle(tmp_path):
    remote = tmp_path / "remote"
    stage = tmp_path / "stage"
    remote.mkdir(mode=0o700)
    stage.mkdir(mode=0o700)
    binary = remote / "helper.pyz"
    build_helper.build(binary, trust_format=2)
    entry = remote / "shazzzbot-helper-unraid.py"
    entry.write_bytes(b"print('fixture')\n")
    assets = {path.name: path.read_bytes() for path in (binary, entry)}
    platform = {"format": 1, "platform": "unraid", "version": TAG, "revision": "a" * 40,
                "files": {name: {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
                          for name, data in assets.items()}}
    (remote / "helper-unraid.json").write_text(json.dumps(platform))
    release = {"format": 1, "version": TAG, "revision": "a" * 40, "source_sha256": "b" * 64,
               "helper_sha256": platform["files"]["helper.pyz"]["sha256"],
               "image": "ghcr.io/example/shazzzbot:v1.2.3@sha256:" + "c" * 64,
               "platforms": {"unraid": hashlib.sha256((remote / "helper-unraid.json").read_bytes()).hexdigest()}}
    (tmp_path / "release.json").write_text(json.dumps(release))
    (remote / "release.json").write_bytes((tmp_path / "release.json").read_bytes())
    sign_release(tmp_path, remote)
    return remote, stage, assets


def run(tmp_path, action="bundle", platform="unraid", version=TAG):
    binary = tmp_path / "bin"
    binary.mkdir()
    (tmp_path / "work").mkdir(mode=0o700)
    curl = binary / "curl"
    curl.write_text(r'''#!/bin/bash
set -eu
previous= output= status= url="${*: -1}"
for argument in "$@"; do
  [ "$previous" != -o ] || output="$argument"
  [ "$argument" != -w ] || status=1
  previous="$argument"
done
printf '%s\n' "$url" >> "$TEST_ROOT/fetches"
if [ ! -f "$TEST_ROOT/remote/${url##*/}" ]; then
  if [ -n "$status" ]; then printf 404; exit; fi
  exit 22
fi
cp -- "$TEST_ROOT/remote/${url##*/}" "$output"
[ -z "$status" ] || printf 200
''')
    curl.chmod(0o755)
    script = r'''
set -eu
umask 077
source "$ROOT/tools/setup_source.sh"
source "$ROOT/tools/setup_helper_only.sh"
source "$ROOT/tools/setup_install_helper.sh"
SETUP_HOME="$ROOT" SOURCE_URL=https://example.com/releases/download
HELPER_RELEASE_TAG=v1.2.3 VERSION_TAG="$REQUESTED_VERSION" DETECTED_PLATFORM="$PLATFORM"
HELPER_BUNDLE="" OWN_TAG=v1.2.3 SOURCE_SHA256="" RELEASE_STAGED=0
RELEASE_MANIFEST="$TEST_ROOT/release.json" METHOD=compose-image
WORK_ROOT="$TEST_ROOT/work" REF="$HELPER_RELEASE_TAG"
die() { printf '%s\n' "$*" >&2; exit 1; }
bounded() { "$@"; }
temp_in() { TMPF="$(mktemp "$@")"; }
fs() {
  if [ "$1" = extract ]; then touch "$TEST_ROOT/extracted"; fi
  if [ "$1" = release-signed ]; then
    python3 -I -B "$ROOT/tools/setup_manage.py" "$1" "$2" "$3" "$4" "$TEST_ROOT/signers" "$6" || return
    if [ "${TAMPER_RELEASE_AFTER_VERIFY:-0}" = 1 ]; then
      printf '{}' > "$2"
      printf '%s\n' "$2" > "$TEST_ROOT/tampered-manifest-path"
    fi
  else python3 -I -B "$ROOT/tools/setup_manage.py" "$@"; fi
}
if [ "$ACTION" = source ]; then
  APP_DIR="$TEST_ROOT/app" ST_REF=""
  mkdir -m 700 "$APP_DIR"
  dry() { return 1; }
  say() { :; }
  docker() { touch "$TEST_ROOT/docker-called"; }
  stage_release
elif [ "$ACTION" = release ]; then helper_release_manifest
elif [ "$ACTION" = prepare ]; then
  HELPER_PREFLIGHT_DONE=1 HELPER_STAGE=""
  prepare_helper_bundle
elif [ "$ACTION" = unsigned ]; then helper_platform_bundle "$TEST_ROOT/stage"
else RELEASE_DATA="$(cat "$RELEASE_MANIFEST")"; helper_platform_bundle "$TEST_ROOT/stage"; fi
'''
    return subprocess.run(["bash", "-c", script], env={**os.environ, "ROOT": str(ROOT), "TEST_ROOT": str(tmp_path),
                          "PATH": f"{binary}:{os.environ['PATH']}", "ACTION": action, "PLATFORM": platform,
                          "REQUESTED_VERSION": version},
                          capture_output=True, text=True, timeout=20, check=False)


def fetches(tmp_path):
    path = tmp_path / "fetches"
    return path.read_text().splitlines() if path.exists() else []


def test_downloads_only_the_pinned_unraid_manifest_and_its_verified_files(tmp_path):
    _remote, stage, assets = bundle(tmp_path)
    result = run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert fetches(tmp_path) == ["https://example.com/releases/download/v1.2.3/" + name
                                for name in ("helper-unraid.json", *assets)]
    assert {path.name for path in stage.iterdir()} == {"helper-unraid.json", *assets}
    for name, data in assets.items():
        assert (stage / name).read_bytes() == data


@pytest.mark.parametrize("problem", ["sha", "path"])
def test_bad_manifest_digest_or_asset_path_refuses_before_asset_fetch(tmp_path, problem):
    remote, stage, _assets = bundle(tmp_path)
    manifest = remote / "helper-unraid.json"
    if problem == "sha":
        manifest.write_bytes(manifest.read_bytes() + b" ")
    else:
        value = json.loads(manifest.read_bytes())
        value["files"]["../outside"] = value["files"].pop("shazzzbot-helper-unraid.py")
        manifest.write_text(json.dumps(value))
        release = json.loads((tmp_path / "release.json").read_bytes())
        release["platforms"]["unraid"] = hashlib.sha256(manifest.read_bytes()).hexdigest()
        (tmp_path / "release.json").write_text(json.dumps(release))
    result = run(tmp_path)
    assert result.returncode != 0 and "invalid platform helper manifest" in result.stderr
    assert fetches(tmp_path) == ["https://example.com/releases/download/v1.2.3/helper-unraid.json"]
    assert [path.name for path in stage.iterdir()] == ["helper-unraid.json"]
    assert not (tmp_path / "outside").exists()


def test_asset_hash_mismatch_stops_before_fetching_or_running_the_entry(tmp_path):
    remote, stage, _assets = bundle(tmp_path)
    (remote / "helper.pyz").write_bytes(b"corrupted archive")
    result = run(tmp_path)
    assert result.returncode != 0 and "differs from its released digest" in result.stderr
    assert fetches(tmp_path) == ["https://example.com/releases/download/v1.2.3/" + name
                                for name in ("helper-unraid.json", "helper.pyz")]
    assert not (stage / "shazzzbot-helper-unraid.py").exists()


def test_unsupported_helper_platform_refuses_before_any_fetch(tmp_path):
    bundle(tmp_path)
    result = run(tmp_path, action="release", platform="debian")
    assert result.returncode != 0 and "not supported yet: helper platform debian" in result.stderr
    assert fetches(tmp_path) == []


def test_invalid_requested_release_tag_is_rejected_before_any_fetch(tmp_path):
    bundle(tmp_path)
    result = run(tmp_path, action="release", version="../outside")
    assert result.returncode != 0 and "invalid helper release version" in result.stderr and not fetches(tmp_path)


@pytest.mark.parametrize("name", ["files.json", "files.json.sig", "SHA256SUMS", "SHA256SUMS.sig"])
def test_signature_failure_stops_before_any_helper_asset_or_home_write(tmp_path, name):
    remote, stage, _ = bundle(tmp_path)
    (remote / name).unlink()
    home = tmp_path / "home"
    home.mkdir()
    sentinel = home / "keep"
    sentinel.write_bytes(b"unchanged")
    result = run(tmp_path, action="prepare")
    assert result.returncode != 0 and "release signature does not verify" in result.stderr
    allowed = {"release.json", "files.json", "files.json.sig", "SHA256SUMS", "SHA256SUMS.sig"}
    assert all(url.rsplit("/", 1)[-1] in allowed for url in fetches(tmp_path))
    assert list(stage.iterdir()) == [] and list(home.iterdir()) == [sentinel]
    assert sentinel.read_bytes() == b"unchanged"


def test_verified_release_fetches_the_helper_only_after_both_signatures(tmp_path):
    _remote, _, _ = bundle(tmp_path)
    result = run(tmp_path, action="prepare")
    assert result.returncode == 0, result.stderr
    assert [url.rsplit("/", 1)[-1] for url in fetches(tmp_path)] == [
        "release.json", "files.json", "files.json.sig", "SHA256SUMS", "SHA256SUMS.sig",
        "helper-unraid.json", "helper.pyz", "shazzzbot-helper-unraid.py"]


def test_preparation_never_reopens_the_release_after_signature_verification(tmp_path, monkeypatch):
    bundle(tmp_path)
    monkeypatch.setenv("TAMPER_RELEASE_AFTER_VERIFY", "1")
    result = run(tmp_path, action="prepare")
    assert result.returncode == 0, result.stderr
    changed = Path((tmp_path / "tampered-manifest-path").read_text().strip())
    assert changed.read_text() == "{}"
    assert fetches(tmp_path)[-1].endswith("/shazzzbot-helper-unraid.py")


def test_inherited_release_cache_cannot_bypass_signature_verification(tmp_path, monkeypatch):
    remote, _, _ = bundle(tmp_path)
    monkeypatch.setenv("RELEASE_DATA", (tmp_path / "release.json").read_text())
    monkeypatch.setenv("RELEASE_VERIFIED_TAG", TAG)
    (remote / "files.json.sig").unlink()
    result = run(tmp_path, action="prepare")
    assert result.returncode != 0 and "release signature does not verify" in result.stderr
    assert all(not url.endswith("/helper-unraid.json") for url in fetches(tmp_path))


def test_helper_assets_refuse_an_unverified_release_before_fetch(tmp_path):
    _, stage, _ = bundle(tmp_path)
    result = run(tmp_path, action="unsigned")
    assert result.returncode != 0 and "release signature was not verified" in result.stderr
    assert fetches(tmp_path) == [] and list(stage.iterdir()) == []
