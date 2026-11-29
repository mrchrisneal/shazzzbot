import errno
import hashlib
import io
import json
import os
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from shazzzbot.helper import footprint, generations
from tests.test_helper_support import (
    OWNER,
    archive_bytes,
    hook_bytes,
    legacy_install,
    make_legacy_install,
    released,
    write_generation_identity,
)
from tools import build_helper, setup_files, setup_helper, setup_helper_generation, setup_helper_only, setup_schedule

__all__ = ["legacy_install", "released"]


def _files(home, hook):
    return {path: path.read_bytes() for path in (hook, *home.rglob("*")) if path.is_file()}


def _install_flat(home, hook):
    raw = archive_bytes()
    setup_files.write_safe(home / "helper.pyz", raw)
    body = hook_bytes(home, hook, (home / "config.json").read_bytes(), [hashlib.sha256(raw).hexdigest()])
    write_generation_identity(home, hook, body)


def _install_generation(home, hook):
    binary = io.BytesIO()
    with zipfile.ZipFile(binary, "w") as archive:
        archive.writestr("TRUST_FORMAT", "2\n")
    raw = binary.getvalue()
    source = build_helper.entry_source(Path(__file__).resolve().parents[1] / "shazzzbot-helper-unraid.py")
    with footprint.open_home(home) as fd:
        descriptor = generations.stage(fd, raw, (home / "config.json").read_bytes(), hashlib.sha256(raw).hexdigest(),
                                       archive_format=2, bundle=(source, b"{}"))
    body = setup_schedule.generation_hook(home, hook, source, OWNER, descriptor, None)
    write_generation_identity(home, hook, body, active=True)


@pytest.mark.parametrize("selector", ["format-2", "markerless-with-config", "format-1-without-config"])
def test_recovery_process_delegates_without_a_cutover_override(legacy_install, monkeypatch, selector):
    _, home, hook = legacy_install
    config = home / "config.json"
    if selector == "format-2":
        _install_generation(home, hook)
        config.unlink()
    elif selector == "format-1-without-config":
        _install_flat(home, hook)
        config.unlink()
    process = Mock()
    monkeypatch.setattr(setup_helper, "process", process)
    before = _files(home, hook)

    assert setup_helper_generation.recovery_process(home, home / "absent-snapshot", None, "signal") is None

    process.assert_called_once_with(config, home / "helper.pyz", "signal", generation=None)
    assert _files(home, hook) == before


def test_finish_leaves_a_flat_selector_untouched_without_a_handoff(legacy_install, caplog):
    _, home, hook = legacy_install
    _install_flat(home, hook)
    before = _files(home, hook)
    with caplog.at_level("DEBUG", logger=setup_helper_generation.__name__):
        assert setup_helper_generation.finish(home, hook) is None
    assert not caplog.records
    assert _files(home, hook) == before


def test_installed_format_reports_none_for_an_empty_home(tmp_path, monkeypatch):
    home = tmp_path / "empty"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(footprint, "open_home", lambda path: setup_files.opened(path, directory=True))
    assert setup_helper_only.installed_format(home, tmp_path / "script") == "none"
    assert not list(home.iterdir())


@pytest.mark.parametrize("state", ["inactive-no-pin", "inactive-pinned", "active"])
def test_installed_format_requires_a_hook_when_identity_has_cutover_evidence(
    released, tmp_path, monkeypatch, state,
):
    _, home, hook = make_legacy_install(released, tmp_path, monkeypatch, tmp_path / "script",
                                        active=state == "active")
    hook.unlink()
    if state == "inactive-no-pin":
        identity = home / ".identity.json"
        value = json.loads(identity.read_bytes())
        value["hook_sha256"] = ""
        setup_files.write_safe(identity, json.dumps(value).encode())
    before = _files(home, hook)
    if state == "inactive-no-pin":
        assert setup_helper_only.installed_format(home, hook) == "none"
    else:
        with pytest.raises(FileNotFoundError) as refused:
            setup_helper_only.installed_format(home, hook)
        expected = FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), hook.name)
        assert str(refused.value) == str(expected)
    assert _files(home, hook) == before


def test_installed_trust_format_dispatch_reports_verified_flat_hook(legacy_install, capsys):
    _, home, hook = legacy_install
    _install_flat(home, hook)
    before = _files(home, hook)
    assert setup_helper_only.installed_format(home, hook) == "1"
    setup_helper_only.main(["installed-trust-format", str(home), str(hook)])
    assert capsys.readouterr() == ("1\n", "")
    assert _files(home, hook) == before


def test_installed_flat_helper_requires_its_pinned_archive(legacy_install, monkeypatch):
    _, home, hook = legacy_install
    monkeypatch.setattr(footprint, "resolve_home", lambda path: path)
    _install_flat(home, hook)
    before = _files(home, hook)
    assert setup_helper_only.installed(home) is True
    assert _files(home, hook) == before

    setup_files.write_safe(home / "helper.pyz", archive_bytes(version="1.2.3"))
    before = _files(home, hook)
    with pytest.raises(ValueError, match=r"^no flash-pinned installed helper version is available$"):
        setup_helper_only.installed(home)
    assert _files(home, hook) == before
