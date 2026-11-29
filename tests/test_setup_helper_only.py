import errno
import hashlib
import io
import json
import runpy
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from shazzzbot.helper import footprint
from tests.test_helper_support import (
    archive_bytes,
    homes,
    hook_bytes,
    installed,
    stage_signed_bundle,
    write_generation_identity,
)
from tools import setup_files
from tools import setup_helper_only as helper

__all__ = ["homes"]


def test_shell_inspector_preserves_the_piped_hook_bytes_and_arguments(tmp_path):
    import subprocess
    from pathlib import Path

    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "__init__.py").touch()
    (tools / "setup_helper_only.py").write_text(
        "import sys\n\ndef main(args):\n"
        "    assert args == ['publish-hook', 'home', 'stage', 'backup']\n"
        "    sys.stdout.buffer.write(sys.stdin.buffer.read())\n")
    source = Path(__file__).resolve().parents[1] / "tools/setup_helper_only.sh"
    script = 'source "$1"; SETUP_HOME="$2"; bounded() { "$@"; }; helper_inspect publish-hook home stage backup'
    body = b"TRUST_FORMAT = 1\nPINS = []\n" * 100
    result = subprocess.run(["bash", "-c", script, "inspect", str(source), str(tmp_path)], input=body,
                            capture_output=True, check=False, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout == body


def test_missing_and_empty_helper_preflight_do_not_write(homes):
    home, _ = homes
    missing = home / "absent"
    value = helper.preflight(missing)
    assert value["fresh"] and value["inode"] is None and value["fingerprint"] == "missing"
    assert len(value["install_id"]) == 32 and not missing.exists()
    value = helper.preflight(home)
    assert value["fresh"] and value["inode"] == [home.stat().st_dev, home.stat().st_ino]
    assert list(home.iterdir()) == []


def test_unidentified_helper_files_are_never_adopted(homes):
    home, _ = homes
    setup_files.write_safe(home / "helper.pyz", b"unknown")
    with pytest.raises(ValueError, match="unidentified"):
        helper.preflight(home)


def test_preflight_preserves_identity_and_detects_content_drift(homes):
    home, stage = homes
    installed(home, stage)
    first = helper.preflight(home)
    assert first["install_id"] == "a" * 32 and not first["fresh"]
    setup_files.write_safe(home / "config.json", b'{"changed": true}')
    second = helper.preflight(home)
    assert first["inode"] == second["inode"]
    assert first["fingerprint"] != second["fingerprint"]


def test_current_matches_verified_artifacts_and_required_private_files(homes):
    home, stage = homes
    installed(home, stage)
    assert helper.current(home, stage)
    (home / "api.key").unlink()
    assert not helper.current(home, stage)
    setup_files.write_safe(home / "api.key", b"a" * 32)
    setup_files.write_safe(stage / "helper.pyz", b"new bundle")
    assert not helper.current(home, stage)


def test_current_requires_the_config_to_match_its_flash_pin(homes):
    home, stage = homes
    installed(home, stage)
    setup_files.write_safe(home / "config.pinned.json", (home / "config.json").read_bytes())
    setup_files.write_safe(home / "config.json", b'{"format":1,"enabled":["tasks"]}')
    assert not helper.current(home, stage)


@pytest.mark.parametrize("state", ["empty", "fallback", "untrusted", "version"])
def test_release_version_requires_an_available_flash_pinned_canonical_archive(homes, state):
    home, stage = homes
    if state == "empty":
        helper.release_version(home, "v999.0.0", "")
        return
    installed(home, stage)
    original = (home / "helper.pyz").read_bytes()
    if state == "version":
        malformed = archive_bytes(version="v0.2.0")
        setup_files.write_safe(home / "helper.pyz", malformed)
        setup_files.write_safe(footprint.HOOK, hook_bytes(home, footprint.HOOK,
            (home / "config.json").read_bytes(), [hashlib.sha256(malformed).hexdigest()]))
        identity_path = home / ".identity.json"
        identity = json.loads(identity_path.read_bytes())
        identity["hook_sha256"] = hashlib.sha256(footprint.HOOK.read_bytes()).hexdigest()
        setup_files.write_safe(identity_path, json.dumps(identity).encode())
    else:
        setup_files.write_safe(home / "helper.pyz", b"untrusted")
        setup_files.write_safe(home / "helper.pyz.prev", original if state == "fallback" else b"also untrusted")
    if state in {"version", "untrusted"}:
        with pytest.raises(ValueError, match="installed helper version|flash-pinned"):
            helper.release_version(home, "v999.0.0", "")
    else:
        helper.release_version(home, "v999.0.0", "")


@pytest.mark.parametrize("missing", ["hook", "config"])
def test_capture_refuses_an_active_install_missing_its_hook_or_config(homes, missing):
    home, stage = homes
    installed(home, stage)
    (footprint.HOOK if missing == "hook" else home / "config.json").unlink()
    with pytest.raises(FileNotFoundError if missing == "hook" else ValueError):
        helper.capture(home, stage)
    assert not (stage / "config.capture.json").exists()


@pytest.mark.parametrize("candidate,baseline", [(b"[]", None), (b"{}", b"[]")])
def test_config_approval_display_refuses_nonobjects(candidate, baseline):
    with pytest.raises(TypeError, match="must be an object"):
        helper._show(candidate, baseline)


@pytest.mark.parametrize("state", ["unchanged", "missing", "changed", "transaction", "pin-race"])
def test_config_backups_require_a_verified_baseline_and_matching_transaction(homes, monkeypatch, state):
    from tools import setup_transaction as transaction

    home, stage = homes
    installed(home, stage)
    baseline = (home / "config.json").read_bytes()
    if state != "unchanged":
        setup_files.write_safe(home / "config.json", b'{"format":1,"enabled":["tasks"]}')
    if state in {"changed", "transaction", "pin-race"}:
        setup_files.write_safe(home / "config.pinned.json", baseline)
    helper.capture(home, stage)
    folder = home.parent / "transactions"
    if state == "changed":
        setup_files.write_safe(stage / "config.previous.json", b'{"format":1,"changed":true}')
        with pytest.raises(ValueError, match="baseline changed"):
            helper.backup_config(home, stage, folder)
    elif state == "pin-race":
        revalidate = helper.revalidate

        def change_pin(*args):
            revalidate(*args)
            archive = hashlib.sha256((home / "helper.pyz").read_bytes()).hexdigest()
            write_generation_identity(home, footprint.HOOK, hook_bytes(home, footprint.HOOK, b"new pin", [archive]))

        monkeypatch.setattr(helper, "revalidate", change_pin)
        with pytest.raises(ValueError) as refused:
            helper.backup_config(home, stage, folder)
        assert str(refused.value) == "helper config baseline changed"
        assert not folder.exists()
    elif state == "transaction":
        other = home.parent / "other"
        shutil.copytree(home, other)
        monkeypatch.setenv("SHAZZZBOT_HELPER_INSTALLING", "1")
        monkeypatch.setenv("SHAZZZBOT_INSTALL_ID", "a" * 32)
        app = home.parent / "app"
        app.mkdir(mode=0o700)
        folder = transaction.snapshot(app, other, folder, 5)
        with pytest.raises(ValueError, match="another home"):
            helper.backup_config(home, stage, folder)
    else:
        helper.backup_config(home, stage, folder)
        assert not folder.exists()


def test_hook_publication_rejects_a_capture_from_another_home(homes):
    home, stage = homes
    installed(home, stage)
    helper.capture(home, stage)
    with pytest.raises(ValueError, match="another home"):
        helper.publish_hook(home.with_name("other"), stage, stage / "backup", b"script")


@pytest.mark.parametrize("action", ["current", "release-version", "capture", "revalidate", "backup-config",
                                     "approved-data", "publish-hook"])
def test_helper_cli_passes_paths_and_bounded_data_to_the_verified_operations(homes, monkeypatch, capsys, action):
    home, stage = homes
    folder = stage / "backup"
    arguments = {"current": [str(stage)], "release-version": ["v1.2.3", ""], "capture": [str(stage)],
                 "revalidate": [str(stage)], "backup-config": [str(stage), str(folder)],
                 "approved-data": [str(stage)], "publish-hook": [str(stage), str(folder)]}
    names = {"release-version": "release_version", "backup-config": "backup_config",
             "approved-data": "approved", "publish-hook": "publish_hook"}
    function = Mock(return_value=b"approved" if action == "approved-data" else True)
    monkeypatch.setattr(helper, names.get(action, action), function)
    raw = b"x" * (helper.hooktrust.HOOK_LIMIT + 2)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))
    helper.main([action, str(home), *arguments[action]])
    expected = [home, *(arguments[action] if action == "release-version" else
                         map(Path, arguments[action]))]
    if action == "publish-hook":
        expected.append(raw[:helper.hooktrust.HOOK_LIMIT + 1])
    if action == "current":
        function.assert_called_once_with(*expected, unattended=False)
    else:
        function.assert_called_once_with(*expected)
    output = capsys.readouterr().out
    assert output == ("approved" if action == "approved-data" else "1\n" if action == "current" else "")


def test_helper_cli_update_lock_creates_only_the_fixed_socket_directory(homes, monkeypatch):
    _home, stage = homes
    monkeypatch.setattr(footprint, "WORK", stage / "work")
    with pytest.raises(ValueError, match="leaves its work directory"):
        helper.main(["update-lock", str(stage)])
    socket = footprint.WORK / "socket"
    helper.main(["update-lock", str(socket)])
    inode = socket.stat().st_ino
    helper.main(["update-lock", str(socket)])
    assert socket.stat().st_ino == inode and (socket / "update.lock").is_file()


@pytest.mark.parametrize("change", [[], {"sha256": "0" * 64}, {"format": 1, "artifact": "/outside"},
                                     {"config": "/outside"}])
def test_current_rejects_invalid_policy_instead_of_claiming_noop(homes, change):
    home, stage = homes
    installed(home, stage)
    value = json.loads((home / "policy.json").read_bytes())
    value = {**value, **change} if isinstance(change, dict) else change
    setup_files.write_safe(home / "policy.json", json.dumps(value).encode())
    with pytest.raises(ValueError):
        helper.current(home, stage)


def test_current_requires_active_helper_and_enabled_owned_hook(homes, monkeypatch):
    home, stage = homes
    installed(home, stage)
    value = json.loads((home / ".identity.json").read_bytes())
    value["active"] = False
    setup_files.write_safe(home / ".identity.json", json.dumps(value).encode())
    assert not helper.current(home, stage)
    value["active"] = True
    setup_files.write_safe(home / ".identity.json", json.dumps(value).encode())
    monkeypatch.setattr(helper, "active", lambda _: False)
    assert not helper.current(home, stage)
    monkeypatch.setattr(helper, "active", lambda _: True)

    def bad_hook(*_):
        raise ValueError("hook disabled or not owned")

    monkeypatch.setattr(footprint, "read_hook_trust", bad_hook)
    with pytest.raises(ValueError, match="hook disabled"):
        helper.current(home, stage)


def test_inspection_cli_known_actions_and_unknown_refusal(homes, monkeypatch, capsys):
    home, stage = homes
    helper.main(["preflight", str(home)])
    assert json.loads(capsys.readouterr().out)["fresh"]
    installed(home, stage)
    helper.main(["current", str(home), str(stage)])
    assert capsys.readouterr().out == "1\n"
    from tools import setup_helper_env

    monkeypatch.setattr(setup_helper_env, "managed_env", lambda _: False)
    helper.main(["managed", str(home)])
    assert capsys.readouterr().out == "\n"
    monkeypatch.setattr(setup_helper_env, "managed_env", lambda _: True)
    monkeypatch.setattr(setup_files, "host_identity", lambda _: "b" * 32)
    monkeypatch.setattr(setup_files, "install_identity", lambda *_: "c" * 32)
    helper.main(["managed", str(home)])
    assert capsys.readouterr().out == "c" * 32 + "\n"
    monkeypatch.setattr(setup_helper_env, "needs_sync", lambda *_: True)
    helper.main(["env-needed", str(home), str(home)])
    assert capsys.readouterr().out == "1\n"
    with pytest.raises(ValueError, match="unknown helper-only"):
        helper.main(["invalid", str(home)])


def test_inspection_module_entry_runs_real_preflight(homes, monkeypatch, capsys):
    home, _ = homes
    monkeypatch.setattr(sys, "argv", ["setup_helper_only", "preflight", str(home)])
    runpy.run_path(helper.__file__, run_name="__main__")
    assert json.loads(capsys.readouterr().out)["fresh"]


def test_config_capture_is_exact_and_unchanged_configs_need_no_repin(homes, capsys):
    home, stage = homes
    installed(home, stage)
    assert helper.capture(home, stage) is False
    assert capsys.readouterr().out == ""
    assert helper.approved(home, stage) == (home / "config.json").read_bytes()
    helper.revalidate(home, stage)
    helper.main(["repin-needed", str(stage)])
    assert capsys.readouterr().out == "0\n"


def test_missing_live_config_selects_the_flash_baseline_and_revalidates_absence(homes, caplog):
    home, stage = homes
    installed(home, stage)
    live = home / "config.json"
    baseline = live.read_bytes()
    setup_files.write_safe(home / "config.pinned.json", baseline)
    live.unlink()
    with caplog.at_level("DEBUG"):
        helper.require_profile(home, "full", pinned=True)
        assert not helper.capture(home, stage)
    record = helper.captured(stage)
    assert record["config"] is None
    assert record["candidate"] == record["baseline"] == hashlib.sha256(baseline).hexdigest()
    assert helper.approved(home, stage) == baseline
    assert "Selected config.pinned.json because it matches the flash pin" in caplog.text
    helper.revalidate(home, stage)
    setup_files.write_safe(live, baseline)
    with pytest.raises(ValueError, match="changed during approval"):
        helper.revalidate(home, stage)


def test_malformed_live_config_does_not_become_the_baseline_or_contaminate_diagnostics(homes, caplog, capsys):
    home, stage = homes
    installed(home, stage)
    live = home / "config.json"
    baseline = live.read_bytes()
    setup_files.write_safe(home / "config.pinned.json", baseline)
    draft = b"internal-placeholder \xff"
    setup_files.write_safe(live, draft)
    with caplog.at_level("DEBUG"):
        helper.require_profile(home, "full", pinned=True)
        with pytest.raises(ValueError, match="unapproved helper config is invalid"):
            helper.capture(home, stage)
    assert (stage / "config.previous.json").read_bytes() == baseline
    assert not (stage / "config.approved.json").exists()
    assert live.read_bytes() == draft
    assert "config.json failed the flash digest check" in caplog.text
    output = capsys.readouterr()
    assert "internal-placeholder" not in caplog.text + output.out + output.err


def test_unsafe_live_config_is_refused_even_with_a_good_baseline(homes, caplog):
    home, stage = homes
    installed(home, stage)
    live = home / "config.json"
    mirror = home / "config.pinned.json"
    setup_files.write_safe(mirror, live.read_bytes())
    live.unlink()
    live.symlink_to(mirror)
    with caplog.at_level("DEBUG"), pytest.raises(OSError):
        helper.capture(home, stage)
    assert "config.json failed the private read" in caplog.text
    assert not (stage / "config.capture.json").exists()


@pytest.mark.parametrize("baseline", ["known", "missing", "untrusted"])
def test_changed_config_shows_a_safe_diff_bound_to_the_candidate_digest(homes, capsys, baseline):
    home, stage = homes
    installed(home, stage)
    old = (home / "config.json").read_bytes()
    if baseline != "missing":
        setup_files.write_safe(home / "config.pinned.json", old if baseline == "known" else b"not trusted")
    raw = json.dumps({"format": 1, "_comment": "line\nnext\u001b[31m", "scripts": {"backup": ["/bin/echo", "private"]},
                      "update_url": "https://secret@private.invalid/path?token=private"}).encode()
    setup_files.write_safe(home / "config.json", raw)
    assert not helper.current(home, stage)
    assert helper.capture(home, stage) is True
    out = capsys.readouterr().out
    assert "private" not in out and "secret@" not in out and "\x1b" not in out
    assert "redacted fields may have changed" in out and "[redacted change]" in out
    assert hashlib.sha256(raw).hexdigest() in out
    assert ("no verified config baseline" in out) == (baseline != "known")
    assert helper.approved(home, stage) == raw
    helper.revalidate(home, stage)
    previous = stage / "config.previous.json"
    if baseline == "known":
        assert previous.read_bytes() == old
    else:
        assert helper.captured(stage)["baseline"] is None and not previous.exists()
        helper.main(["repin-needed", str(stage)])
        assert capsys.readouterr().out == "1\n"
        with pytest.raises(ValueError, match="no verified helper config baseline"):
            helper.require_profile(home, "full", pinned=True)


def test_url_credentials_embedded_in_a_comment_are_redacted(homes, capsys):
    home, stage = homes
    installed(home, stage)
    setup_files.write_safe(home / "config.pinned.json", (home / "config.json").read_bytes())
    raw = {"format": 1, "_comment": "Use https://secret@private.invalid/path?private here"}
    setup_files.write_safe(home / "config.json", json.dumps(raw).encode())
    assert helper.capture(home, stage)
    text = capsys.readouterr().out
    assert "secret" not in text and "private" not in text
    assert "[redacted change]" in text


@pytest.mark.parametrize("change", ["config", "candidate", "identity", "hook", "home"])
def test_approval_refuses_every_captured_identity_or_byte_race(homes, change):
    home, stage = homes
    installed(home, stage)
    helper.capture(home, stage)
    if change == "config":
        setup_files.write_safe(home / "config.json", b'{"format":1,"enabled":["tasks"]}')
    elif change == "candidate":
        setup_files.write_safe(stage / "config.approved.json", b"changed")
        with pytest.raises(ValueError, match="approved helper config changed"):
            helper.approved(home, stage)
    elif change == "identity":
        identity = json.loads((home / ".identity.json").read_bytes())
        identity["install_id"] = "b" * 32
        setup_files.write_safe(home / ".identity.json", json.dumps(identity).encode())
    elif change == "hook":
        setup_files.write_safe(footprint.HOOK, b"changed")
    else:
        home.rename(home.with_name("old"))
        home.mkdir(mode=0o700)
    with pytest.raises(ValueError):
        helper.revalidate(home, stage)


def test_fresh_capture_does_not_adopt_missing_or_changed_install_identity(homes):
    home, stage = homes
    identity = {"format": 1, "install_id": "a" * 32, "hook": str(footprint.HOOK), "hook_sha256": "", "active": False}
    setup_files.write_safe(home / ".identity.json", json.dumps(identity).encode())
    assert helper.capture(home, stage) is False
    helper.revalidate(home, stage)
    setup_files.write_safe(home / "config.json", b'{"format":1}')
    assert helper.approved(home, stage) == b'{"format":1}'
    identity["install_id"] = "b" * 32
    setup_files.write_safe(home / ".identity.json", json.dumps(identity).encode())
    with pytest.raises(ValueError, match="identity changed"):
        helper.approved(home, stage)


def test_a_capture_cannot_be_used_for_another_home(homes):
    home, stage = homes
    installed(home, stage)
    helper.capture(home, stage)
    for call in [helper.approved, helper.revalidate]:
        with pytest.raises(ValueError, match="another home"):
            call(home.with_name("other"), stage)


def test_implicit_helper_own_version_cannot_downgrade_but_explicit_version_can(homes):
    from shazzzbot.helper.constants import VERSION

    home, stage = homes
    installed(home, stage)
    helper.release_version(home, "v999.0.0", "")
    helper.release_version(home, "v0.0.0", "v0.0.0")
    with pytest.raises(ValueError, match="older than installed"):
        helper.release_version(home, "v0.0.0", "")
    with pytest.raises(SystemExit) as refused:
        helper.main(["release-version", str(home), "v0.0.0", ""])
    assert refused.value.code == 2
    with pytest.raises(ValueError, match="explicit helper release differs"):
        helper.release_version(home, "v0.0.0", "v0.0.1")
    with pytest.raises(ValueError, match="invalid helper release version"):
        helper.release_version(home, VERSION, "")
    helper.release_version(home / "absent", "v999.0.0", "")
    footprint.HOOK.unlink()
    with pytest.raises(FileNotFoundError):
        helper.release_version(home, "v999.0.0", "")
    with pytest.raises(SystemExit) as refused:
        helper.main(["release-version", str(home), "v999.0.0", ""])
    assert refused.value.code == 1 and (home / "helper.pyz").exists()


@pytest.mark.parametrize(("candidate_format", "message"), [
    ("1", "Rerun setup in a TTY without --unattended or --yes."),
    ("2", "Restore config.pinned.json to the bytes matching the installed flash pin, then rerun setup."),
])
def test_unattended_repin_refuses_before_stopping_or_replacing(homes, candidate_format, message):
    import os
    import subprocess
    from pathlib import Path

    home, stage = homes
    installed(home, stage)
    source = Path(__file__).resolve().parents[1] / "tools/setup_install_helper.sh"
    script = r'''
set -euo pipefail
source "$SCRIPT"
HELPER=yes HELPER_DONE=0 HELPER_DIR="$H" HELPER_STAGE="$S/helper.pyz" HELPER_EXPECTED=unused
SRC=unused UNATTENDED=1
dry() { return 1; }
prepare_helper_bundle() { :; }
helper_private_dir() { :; }
check_helper_launcher() { :; }
bounded() { return 0; }
helper_inspect() {
  case "$1" in generation-format) echo "$CANDIDATE_FORMAT" ;; current) echo 0 ;; repin-needed) echo 1 ;; esac
}
die() { echo "$*" >&2; exit 1; }
confirm() { echo PROMPTED; }
stop_helper() { echo STOPPED; }
replace_file() { echo REPLACED; }
install_helper
'''
    result = subprocess.run(["bash", "-c", script], env={**os.environ, "SCRIPT": str(source), "H": str(home),
                                                       "S": str(stage), "CANDIDATE_FORMAT": candidate_format},
                            capture_output=True, text=True, timeout=5, check=False)
    assert result.returncode != 0 and message in result.stderr
    assert not result.stdout


@pytest.mark.parametrize(("state", "selected", "explicit", "refusal"), [
    ("installed", "v0.0.0", "", "downgrade"),
    ("installed", "v0.0.0", "v0.0.0", ""),
    ("installed", "v0.2.0", "", ""),
    ("installed", "v0.3.0", "", ""),
    ("missing", "v0.0.0", "", ""),
    ("untrusted", "v0.3.0", "", "unverified"),
    ("untrusted", "v0.0.0", "v0.0.0", "unverified"),
])
def test_authenticated_helper_release_checks_the_installed_version_before_home_mutation(
        homes, state, selected, explicit, refusal):
    import os
    import subprocess
    from pathlib import Path

    home, stage = homes
    if state == "missing":
        home.rmdir()
    else:
        installed(home, stage)
        if state == "untrusted":
            setup_files.write_safe(home / "helper.pyz", b"untrusted")
    before = {p.name: p.read_bytes() for p in home.glob("*")}
    hook = footprint.HOOK.read_bytes() if footprint.HOOK.exists() else None
    download = stage / "download.pyz"
    download.write_bytes(archive_bytes(version=selected.removeprefix("v")))
    root = Path(__file__).resolve().parents[1]
    script = r'''
set -euo pipefail
umask 077
source "$ROOT/tools/setup_install_helper.sh"
DETECTED_PLATFORM=unraid HELPER_DIR="$H" METHOD=compose-image VERSION_TAG="$EXPLICIT" OWN_TAG="$SELECTED"
RELEASE_DATA=verified RELEASE_VERIFIED_TAG="$SELECTED"
HELPER_BUNDLE="" HELPER_STAGE="" HELPER_PREFLIGHT_DONE=1 WORK_ROOT="$STAGE" HOOK_DIR="${FLASH%/*}"
helper_inspect() {
  python3 -I -B - "$ROOT" "$FLASH" "$@" <<'PYTHON'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from shazzzbot.helper import footprint
from tools import setup_files, setup_helper_only
footprint.HOOK = Path(sys.argv[2])
footprint.open_home = lambda path: setup_files.opened(path, directory=True)
setup_helper_only.main(sys.argv[3:])
PYTHON
}
die() { echo "$*" >&2; exit 1; }
dry() { return 1; }
temp_in() { TMPF="$(mktemp "$@")"; }
release_field() { [ "$1" = "$SELECTED" ] && [ "$2" = helper_sha256 ] && printf '%s\n' "$DIGEST"; }
helper_platform_bundle() { cp "$DOWNLOAD" "$1/helper.pyz"; }
helper_update_lock() { echo LOCKED; }
fs() {
  [ "$1" = verify ] || { echo MUTATED; exit 99; }
  printf '%s  %s\n' "$3" "$2" | sha256sum -c --status || return 1
  echo VERIFIED
}
stop_helper() { echo STOPPED; exit 99; }
HELPER=yes HELPER_DONE=0 HELPER_ONLY=1 SHAZZZBOT_HELPER_HOME="$H" SRC=unused
helper_transaction() { [ "$1" = check-pending ]; }
check_helper_launcher() { echo ADMITTED; exit 0; }
install_helper
'''
    result = subprocess.run(["bash", "-c", script], env={**os.environ, "ROOT": str(root), "H": str(home),
                            "FLASH": str(footprint.HOOK), "EXPLICIT": explicit, "SELECTED": selected,
                            "STAGE": str(stage), "DOWNLOAD": str(download),
                            "DIGEST": hashlib.sha256(download.read_bytes()).hexdigest()},
                            capture_output=True, text=True, timeout=10, check=False)
    assert (result.returncode == 0) is (not refusal), result.stderr
    assert result.stdout.splitlines() == ["VERIFIED", "LOCKED"] + ([] if refusal else ["ADMITTED"])
    if refusal == "downgrade":
        assert result.stderr.strip() == (
            "The selected helper release is older than the installed helper. "
            "Download a newer installer or use --version for an explicit rollback."
        )
    elif refusal:
        assert result.stderr.strip() == (
            "helper release version validation failed; use --version for an explicit rollback"
        )
    assert {p.name: p.read_bytes() for p in home.glob("*")} == before
    assert home.exists() is (state != "missing")
    assert (footprint.HOOK.read_bytes() if footprint.HOOK.exists() else None) == hook


@pytest.mark.parametrize("explicit", ["", "v1.1.0"])
def test_legacy_100_launcher_is_refused_before_the_release_guard(homes, explicit):
    import os
    import subprocess

    home, stage = homes
    installed(home, stage)
    hook = footprint.HOOK
    legacy = (
        "#!/bin/bash\nHOME=/tmp/shazzzbot-helper TMPDIR=/tmp/shazzzbot-helper "
        "XDG_CACHE_HOME=/tmp/shazzzbot-helper/cache XDG_CONFIG_HOME=/tmp/shazzzbot-helper/config "
        "XDG_DATA_HOME=/tmp/shazzzbot-helper/data "
        "exec /usr/bin/python3 -I -B - \"$@\" <<'SHAZZZBOT_HELPER_PY'\n"
        "#!/usr/bin/env python3\nfrom __future__ import annotations\n\n"
        "import hashlib\nimport hmac\nimport json\nimport os\nimport re\nimport stat\n"
        "import sys\nimport time\nfrom pathlib import Path\n\n"
        f"HOME = Path({str(home)!r})\nHOOK = Path({str(hook)!r})\nSHAZZZBOT_HELPER_PY\n"
    ).encode()
    setup_files.write_safe(hook, legacy)
    identity = json.loads((home / ".identity.json").read_bytes())
    identity["hook_sha256"] = hashlib.sha256(legacy).hexdigest()
    setup_files.write_safe(home / ".identity.json", json.dumps(identity).encode())
    before = {p.name: p.read_bytes() for p in home.iterdir()}
    script = r'''
set -euo pipefail
source "$ROOT/tools/setup_install_helper.sh"
source "$ROOT/tools/setup_helper_only.sh"
HELPER_DIR="$H" HOOK_DIR="$HOOK_PARENT"
probe() { [ "$1" = hostpython ]; }
die() { echo "$*" >&2; exit 1; }
fs() {
  case "$1" in
    lock-parent) : ;;
    resolve-helper) printf '%s\n' "$2" ;;
    helper-policy|check-launcher) python3 -I -B "$ROOT/tools/setup_manage.py" "$@" ;;
    *) exit 99 ;;
  esac
}
helper_inspect() { [ "$1" = preflight ]; }
helper_preflight
check_helper_release_version
'''
    result = subprocess.run(["bash", "-c", script], env={
        **os.environ, "ROOT": str(Path(__file__).resolve().parents[1]), "H": str(home),
        "HOOK_PARENT": str(hook.parent), "VERSION_TAG": explicit, "HELPER_RELEASE_TAG": "v1.1.0",
    }, capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode == 1
    assert result.stderr.splitlines()[-1] == "existing helper hook does not match its identity"
    assert "release version validation failed" not in result.stderr
    assert {p.name: p.read_bytes() for p in home.iterdir()} == before
    assert hook.read_bytes() == legacy


def test_stale_manifest_path_is_never_used_without_authenticated_release_data(homes):
    import os
    import subprocess
    from pathlib import Path

    home, stage = homes
    root = Path(__file__).resolve().parents[1]
    script = r'''
set -euo pipefail
source "$ROOT/tools/setup_install_helper.sh"
DETECTED_PLATFORM=unraid HELPER_DIR="$H" METHOD=compose-image VERSION_TAG=v9.8.7
RELEASE_DATA="" RELEASE_MANIFEST="$STAGE/stale" WORK_ROOT="$STAGE" SOURCE_URL=https://example.invalid
helper_inspect() { :; }
die() { echo "$*" >&2; exit 1; }
temp_in() { TMPF="$STAGE/new"; mkdir -m 700 "$TMPF"; }
curl() { while [ "$1" != -o ]; do shift; done; printf verified > "$2"; }
authenticate_release() { [ "$(cat "$RELEASE_MANIFEST")" = verified ]; }
check_source_handoff() { :; }
release_field() { echo digest; }
helper_release_manifest
printf '%s\n' "$RELEASE_MANIFEST"
'''
    result = subprocess.run(["bash", "-c", script], env={**os.environ, "ROOT": str(root), "H": str(home),
                            "STAGE": str(stage)}, capture_output=True, text=True, timeout=5, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(stage / "new/release.json")


def test_rollback_selection_uses_flash_not_either_policy_pin(homes, monkeypatch):
    home, stage = homes
    installed(home, stage)
    monkeypatch.setattr(footprint, "WORK", stage.parent)
    original = (home / "helper.pyz").read_bytes()
    attacker = archive_bytes(version="999.0.0")
    setup_files.write_safe(home / "helper.pyz", attacker)
    setup_files.write_safe(home / "helper.pyz.prev", original)
    policy = json.loads((home / "policy.json").read_bytes())
    policy["sha256"] = policy["previous_sha256"] = hashlib.sha256(attacker).hexdigest()
    setup_files.write_safe(home / "policy.json", json.dumps(policy).encode())
    item = home.stat()
    path = stage / "rollback.pyz"
    selected = setup_files.select_pinned_helper(home, path, [item.st_dev, item.st_ino])
    assert selected == hashlib.sha256(original).hexdigest()
    assert path.read_bytes() == original
    setup_files.write_safe(home / "helper.pyz.prev", attacker)
    with pytest.raises(ValueError, match="no pinned helper"):
        setup_files.select_pinned_helper(home, path, [item.st_dev, item.st_ino])
    assert path.read_bytes() == original


def test_a_pinned_predecessor_without_the_trust_marker_is_never_selected(homes, monkeypatch):
    import io
    import zipfile

    home, stage = homes
    installed(home, stage)
    monkeypatch.setattr(footprint, "WORK", stage.parent)
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("VERSION", "0.0.1\n")
    old = stream.getvalue()
    setup_files.write_safe(home / "helper.pyz", old)
    setup_files.write_safe(footprint.HOOK, hook_bytes(home, footprint.HOOK, (home / "config.json").read_bytes(),
                                                    [hashlib.sha256(old).hexdigest()]))
    item = home.stat()
    with pytest.raises(ValueError, match="no pinned helper"):
        setup_files.select_pinned_helper(home, stage / "rollback.pyz", [item.st_dev, item.st_ino])
    assert not (stage / "rollback.pyz").exists()


def test_required_profile_reads_the_installed_config_and_checks_its_pin(homes):
    home, stage = homes
    with pytest.raises(ValueError, match="invalid required helper profile"):
        helper.require_profile(home, "partial")
    installed(home, stage)
    helper.require_profile(home, "full")
    with pytest.raises(SystemExit, match="differs from the required profile"):
        helper.main(["profile", str(home), "api"])
    good = (home / ".identity.json").read_bytes()
    value = json.loads(good)
    value["hook_sha256"] = "1" * 64
    setup_files.write_safe(home / ".identity.json", json.dumps(value).encode())
    with pytest.raises(SystemExit, match="hook does not match"):
        helper.main(["profile", str(home), "full", "pinned"])
    setup_files.write_safe(home / ".identity.json", good)
    helper.main(["profile", str(home), "full", "pinned"])
    (home / "config.json").unlink()
    for profile_args in ([], ["pinned"]):
        with pytest.raises(SystemExit, match="no verified helper config baseline"):
            helper.main(["profile", str(home), "full", *profile_args])


def test_required_profile_checks_a_staged_config_only_when_one_was_approved(homes, capsys):
    home, stage = homes
    installed(home, stage)
    setup_files.write_safe(home / "config.pinned.json", (home / "config.json").read_bytes())
    setup_files.write_safe(home / "config.json", b'{"format":1,"profile":"api"}')
    assert helper.capture(home, stage) is True
    helper.main(["profile", str(home), "api", str(stage)])
    with pytest.raises(SystemExit, match="differs from the required profile"):
        helper.main(["profile", str(home), "full", str(stage)])
    (stage / "config.approved.json").unlink()
    with pytest.raises(SystemExit, match="configuration is missing"):
        helper.main(["profile", str(home), "api", str(stage)])
    (home / "config.json").unlink()
    footprint.HOOK.unlink()
    (home / ".identity.json").write_text(json.dumps({
        "format": 1, "install_id": "a" * 32, "hook": str(footprint.HOOK), "hook_sha256": "", "active": False}))
    (stage / "config.capture.json").unlink()
    assert helper.capture(home, stage) is False
    helper.require_profile(home, "full", stage=stage)


def test_stage_env_cli_passes_the_attach_choice_and_reports_refusals(homes, monkeypatch):
    from tools import setup_helper_env

    home, stage = homes
    calls = []
    monkeypatch.setattr(setup_helper_env, "stage_env", lambda *args, **kwargs: calls.append((args, kwargs)))
    helper.main(["stage-env", str(home), str(stage), "attach"])
    helper.main(["stage-env", str(home), str(stage), "keep"])
    assert calls == [((stage, home), {"attach": True}), ((stage, home), {"attach": False})]

    def refuse(*args, **kwargs):
        raise KeyError("helper")
    monkeypatch.setattr(setup_helper_env, "stage_env", refuse)
    with pytest.raises(SystemExit, match="helper"):
        helper.main(["stage-env", str(home), str(stage), "attach"])


def test_missing_hook_is_allowed_only_for_an_empty_inactive_helper(homes, monkeypatch, capsys):
    home, stage = homes
    monkeypatch.setattr(footprint, "resolve_home", lambda path: path)
    helper.main(["installed", str(home)])
    assert capsys.readouterr().out == "0\n"
    setup_files.write_safe(footprint.HOOK, b"orphan")
    with pytest.raises(ValueError, match=r"^startup hook has no verified helper home$"):
        helper.installed(home)
    installed(home, stage)
    footprint.HOOK.unlink()
    with pytest.raises(FileNotFoundError) as refused:
        helper.installed(home)
    assert refused.value.errno == errno.ENOENT
    identity = home / ".identity.json"
    saved = json.loads(identity.read_bytes())
    setup_files.write_safe(identity, json.dumps({**saved, "active": False, "hook_sha256": ""}).encode())
    with pytest.raises(ValueError, match=r"^installed helper hook is missing$"):
        helper.require_profile(home, "full")
    with pytest.raises(ValueError, match=r"^helper config has no verified startup hook$"):
        helper.capture(home, stage)
    assert not (stage / "config.capture.json").exists()
    (home / "config.json").unlink()
    assert not helper.installed(home)
    assert helper.require_profile(home, "full") is None
    stage_signed_bundle(stage)
    assert not helper.capture(home, stage)
    assert helper.captured(stage)["candidate"] is None


def test_released_baseline_refuses_hook_and_config_changed_after_read(homes, monkeypatch):
    home, stage = homes
    installed(home, stage)
    body = b"markerless hook"
    write_generation_identity(home, footprint.HOOK, body)
    monkeypatch.setattr(helper, "released_baseline", lambda *_: SimpleNamespace(hook=body + b"\n"))
    with footprint.open_home(home) as fd:
        with pytest.raises(ValueError, match=r"^released helper hook changed during validation$"):
            helper.installed_trust(home, fd, body)
        with pytest.raises(ValueError, match=r"^released helper config changed during verification$"):
            helper.verified_config(fd, {"TRUST_FORMAT": 0, "CONFIG_SHA256": "0" * 64}, b"changed")
    assert footprint.HOOK.read_bytes() == body
