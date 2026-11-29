from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from shazzzbot.helper import footprint, hooktrust
from tools import setup_transaction as transaction
from tools.setup_files import opened, read_at, read_safe, write_at

LEGACY = "shazzzbot-helper"


def _render_hook(home: Path, hook: Path, source: bytes, fields: dict, *, install_id: str | None = None) -> bytes:
    if not home.is_absolute() or not hook.is_absolute() or ".." in home.parts or ".." in hook.parts:
        raise ValueError("helper home and hook paths must be absolute")
    source = source.decode()
    if "from shazzzbot.helper.hooktrust import " in source \
            or source.count("def parse_hook(") != 1 or source.count("def trust_archive(") != 1:
        raise ValueError("helper entry has no trust parser")
    values = {"HOME": str(home), "HOOK": str(hook), **fields}
    for name, value in values.items():
        if source.count(name + " = None\n") != 1:
            raise ValueError("helper entry has no trust field")
        source = source.replace(name + " = None\n", name + " = " + json.dumps(value, separators=(",", ":")) + "\n", 1)
    result = ("#!/bin/bash\nHOME=/tmp/shazzzbot-helper TMPDIR=/tmp/shazzzbot-helper "
            "XDG_CACHE_HOME=/tmp/shazzzbot-helper/cache XDG_CONFIG_HOME=/tmp/shazzzbot-helper/config "
            "XDG_DATA_HOME=/tmp/shazzzbot-helper/data "
            "exec /usr/bin/python3 -I -B - \"$@\" <<'SHAZZZBOT_HELPER_PY'\n" + source
            + "SHAZZZBOT_HELPER_PY\n").encode()
    hooktrust.parse_hook(result, str(home), str(hook), install_id=install_id)
    return result


def hook_text(home: Path, hook: Path, source: bytes, pins: list[str], config_sha256: str) -> bytes:
    return _render_hook(home, hook, source, {"TRUST_FORMAT": 1, "PINS": pins, "CONFIG_SHA256": config_sha256})


def generation_hook(home: Path, hook: Path, source: bytes, install_id: str, active: dict, prior: dict | None,
                    *, pending: bool = False, recovery: str | None = None) -> bytes:
    fields = {"INSTALL_ID": install_id, "ENTRY_SHA256": hashlib.sha256(source).hexdigest(),
              "ACTIVE": active, "PRIOR": prior, "PENDING": pending}
    if recovery is not None:
        fields[hooktrust.RECOVERY_FIELD] = recovery
    block = "".join(f"{key} = {json.dumps(value, separators=(',', ':'))}\n" for key, value in fields.items())
    metadata = f"_GENERATION_METADATA = '''\n{block}'''\n".encode()
    entry = source.replace(b"PINS = None\nCONFIG_SHA256 = None\n", metadata, 1)
    return _render_hook(home, hook, entry, {"TRUST_FORMAT": 2}, install_id=install_id)


def active(helper: Path) -> bool:
    try:
        value = json.loads(read_safe(helper.parent.parent / "schedule.json"))
    except FileNotFoundError:
        return False
    if not isinstance(value, dict):
        raise TypeError("invalid User Scripts schedule")
    return footprint.boot_enabled(value, helper / "script")


def _ours(value: dict, helper: Path) -> list[str]:
    script = str(helper / "script")
    for key in (LEGACY, script):
        if key in value and (not isinstance(value[key], dict) or value[key].get("script") != script):
            raise ValueError("User Scripts schedule name belongs to another script")
    return [key for key, row in value.items() if key == script or isinstance(row, dict) and row.get("script") == script]


def owned(helper: Path) -> None:
    try:
        value = json.loads(read_safe(helper.parent.parent / "schedule.json"))
    except FileNotFoundError:
        return
    if not isinstance(value, dict):
        raise TypeError("invalid User Scripts schedule")
    _ours(value, helper)


def legacy_row(helper: Path) -> dict:
    """The exact row helpers older than the row-scanning reader accept; User Scripts runs it at boot."""
    return {"frequency": "boot", "script": str(helper / "script")}


def schedule(helper: Path, backup: Path, *, preserve: bool = False) -> bool:
    """Returns whether the hook is enabled; `preserve` never enables a row someone disabled during setup."""
    if helper.parent.name != "scripts" or helper.parent.parent.name != "user.scripts":
        raise ValueError("startup scheduling requires the User Scripts plugin directory")
    root = helper.parent.parent
    original: bytes | None
    try:
        original = read_safe(root / "schedule.json")
    except FileNotFoundError:
        original = None
    value = json.loads(original) if original is not None else {}
    if not isinstance(value, dict):
        raise TypeError("invalid User Scripts schedule")
    keys = _ours(value, helper)
    if footprint.boot_enabled(value, helper / "script"):
        return True
    if preserve:
        return False
    for key in keys:
        del value[key]
    value[LEGACY] = legacy_row(helper)
    state = transaction.manifest(backup)
    state["schedule"] = str(root)
    transaction.save(backup, state)
    transaction.replace(backup, "schedule", "schedule.json", json.dumps(value, sort_keys=True).encode(),
                        expected=(original,))
    return True


def unschedule(helper: Path) -> bool:
    """Drops only this hook's boot entry, after a timestamped copy of the shared file beside it."""
    if helper.parent.name != "scripts" or helper.parent.parent.name != "user.scripts":
        raise ValueError("startup scheduling requires the User Scripts plugin directory")
    with opened(helper.parent.parent, directory=True) as parent:
        try:
            data = read_at(parent, "schedule.json")[0]
        except FileNotFoundError:
            return False
        value = json.loads(data)
        if not isinstance(value, dict):
            raise TypeError("invalid User Scripts schedule")
        keys = _ours(value, helper)
        if not keys:
            return False
        backup = "schedule.json.bak-" + time.strftime("%Y%m%dT%H%MZ", time.gmtime())
        try:
            read_at(parent, backup)
        except FileNotFoundError:
            write_at(parent, backup, data)
        else:
            raise FileExistsError(backup + " already exists; retry in a minute")
        for key in keys:
            del value[key]
        if read_at(parent, "schedule.json")[0] != data:
            raise ValueError("User Scripts schedule changed during uninstall; retry")
        write_at(parent, "schedule.json", json.dumps(value, sort_keys=True).encode())
    return True
