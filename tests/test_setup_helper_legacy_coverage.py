import hashlib
import json
import os
from pathlib import Path

import pytest

from shazzzbot.helper import footprint
from tests.test_helper_support import OWNER, legacy_install, released
from tools import setup_files, setup_schedule
from tools import setup_helper_legacy as legacy

__all__ = ["legacy_install", "released"]

BODY = b"fixture hook\n"


def _identity(hook):
    return {"active": True, "hook": str(hook), "hook_sha256": hashlib.sha256(BODY).hexdigest()}


@pytest.mark.parametrize("case", ["enabled", "inactive", "different-hook", "missing", "long-schedule",
                                  "long-hook", "wrong-digest", "non-object", "wrong-row"])
def test_released_startable_requires_pinned_hook_and_exact_boot_row(tmp_path, case):
    hook = tmp_path / "script"
    identity = _identity(hook)
    body = BODY
    schedule = json.dumps({setup_schedule.LEGACY: setup_schedule.legacy_row(tmp_path)}).encode()
    if case == "inactive":
        identity["active"] = False
    elif case == "different-hook":
        identity["hook"] = str(hook.with_name("other"))
    elif case == "missing":
        schedule = None
    elif case == "long-schedule":
        schedule = schedule.ljust(footprint.MAX_BYTES + 1)
    elif case == "long-hook":
        body = body.ljust(footprint.MAX_BYTES + 1)
        identity["hook_sha256"] = hashlib.sha256(body).hexdigest()
    elif case == "wrong-digest":
        identity["hook_sha256"] = "0" * 64
    elif case == "non-object":
        schedule = b"[]"
    elif case == "wrong-row":
        schedule = b"{}"
    assert legacy.released_startable(identity, body, schedule, hook) is (case == "enabled")


@pytest.mark.parametrize("case", ["enabled", "missing-hook", "missing-schedule", "foreign-hook",
                                  "public-hook", "foreign-schedule", "public-schedule"])
def test_released_active_checks_both_files_without_writing(tmp_path, monkeypatch, case):
    hook_dir = tmp_path / "scripts" / "helper"
    hook_dir.mkdir(parents=True, mode=0o700)
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    hook, schedule = hook_dir / "script", tmp_path / "schedule.json"
    values = {hook: BODY, schedule: json.dumps({setup_schedule.LEGACY: setup_schedule.legacy_row(hook_dir)}).encode()}
    for path, raw in values.items():
        if (case, path) not in {("missing-hook", hook), ("missing-schedule", schedule)}:
            path.write_bytes(raw)
            path.chmod(0o600)
    monkeypatch.setattr(footprint, "open_home", lambda path: setup_files.opened(path, directory=True))
    monkeypatch.setattr(footprint, "identity", lambda _fd: _identity(hook))
    read = setup_files.read_with_info

    def ownership(path: Path):
        data, info = read(path)
        name = "hook" if path == hook else "schedule"
        fields = list(info)
        fields[4] = 10001 if case == f"foreign-{name}" else 0
        if case == f"public-{name}":
            fields[0] |= 0o044
        return data, os.stat_result(fields)

    monkeypatch.setattr(setup_files, "read_with_info", ownership)
    before = {path: path.read_bytes() for path in values if path.exists()}
    assert legacy.released_active(home, hook_dir) is (case == "enabled")
    assert {path: path.read_bytes() for path in values if path.exists()} == before


def test_read_released_returns_exact_verified_hook_from_open_home(legacy_install):
    _, home, hook = legacy_install
    raw = hook.read_bytes()
    with footprint.open_home(home) as descriptor:
        assert legacy.read_released(descriptor, home, hook, OWNER) == raw
        with pytest.raises(ValueError, match="^legacy helper identity does not match this install$"):
            legacy.read_released(descriptor, home, hook, "b" * 32)
    assert hook.read_bytes() == raw
