from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import footprint, formats
from .config import _parse_config
from .platforms.unraid import BIN, Unraid

LEGACY_ACTIONS: dict[str, dict[str, Any]] = {
    "vm": {"start": "start", "shutdown": "shutdown", "restart": "reboot", "pause": "suspend",
           "resume": "resume", "force-stop": "destroy"},
    "stack": {op: op for op in ("up", "down", "pull", "restart")},
    "container": {op: op for op in ("start", "stop", "restart")},
    "parity": {"check": ("check", "CORRECT"), "nocorrect": ("check", "NOCORRECT"),
               "pause": ("nocheck", "PAUSE"), "resume": ("check", "RESUME"), "cancel": ("nocheck",)},
    "smart": {"short": "short", "long": "long"},
    "script": {"run": "run"},
    "userscript": {"run": "run"},
}
LEGACY_BIN = {"vm": "/usr/bin/virsh", "stack": "/usr/bin/docker", "container": "/usr/bin/docker",
              "parity": "/usr/local/sbin/mdcmd", "smart": "/usr/sbin/smartctl"}
LEGACY_DEFAULTS: dict[str, Any] = {
    "profile": "full", "socket_uid": 0, "socket_gid": 10001, "peer_uids": [], "enabled": [],
    "scripts": {}, "script_binaries": [], "userscript_allow": [], "accept_flash_share": False,
    "read_timeout": 5, "action_timeout": 300, "output_bytes": 65536, "update_url": "", "update_sha256": "",
    "update_version": "", "release_url": "https://api.github.com/repos/mrchrisneal/shazzzbot/releases/latest",
}
SETTINGS = ("profile", "key_file", "socket", "socket_uid", "socket_gid", "installation_policy", "log_file",
            "scripts", "accept_flash_share", "update_url", "update_sha256", "update_version", "release_url",
            "read_timeout", "action_timeout", "output_bytes")


class LegacyUnraid(Unraid):
    operations = LEGACY_ACTIONS
    readonly = frozenset({"tasks", "ups_shutdown"})


def migrate(data: bytes, *, legacy: bool) -> bytes:
    if not legacy:
        return data
    raw = formats.load(json.loads(data), "helper config", 1)
    if "profile" in raw:
        raise ValueError("released helper config unexpectedly declares a profile")
    raw["profile"] = "full"
    return (json.dumps(raw, ensure_ascii=True, sort_keys=True, indent=2) + "\n").encode()


def authority(home: Path, data: bytes, *, legacy: bool) -> dict[str, Any]:
    platform = LegacyUnraid() if legacy else Unraid()
    binaries = LEGACY_BIN if legacy else BIN
    if legacy:
        raw = formats.load(json.loads(data), "helper config", 1)
        if "profile" in raw:
            raise ValueError("released helper config unexpectedly declares a profile")
        defaults = {**LEGACY_DEFAULTS, "key_file": str(home / "api.key"), "log_file": str(home / "helper.log"),
                    "socket": str(footprint.WORK / "socket/helper.sock"),
                    "installation_policy": str(home / "policy.json")}
        data = json.dumps({**defaults, **raw}).encode()
    cfg = _parse_config(home / "config.json", platform, data)
    result = {name: cfg[name] for name in SETTINGS}
    for name in ("peer_uids", "script_binaries", "userscript_allow"):
        result[name] = sorted(set(cfg[name]))
    result["actions"] = {
        family: ("read",) if family in platform.readonly else
        ("execute", binaries.get(family), dict(platform.operations[family]))
        for family in cfg["enabled"]
    }
    return result
