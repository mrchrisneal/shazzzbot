from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from . import constants as C
from . import files, footprint, formats, hooktrust


def guard(cfg: dict[str, Any], *, active: bool = True) -> None:
    footprint.guard(cfg, active=active)


def readiness_guard(cfg: dict[str, Any]) -> None:
    if "_provisional" in cfg:
        footprint.guard(cfg, readiness=True)
    else:
        guard(cfg)


def socket_root(cfg: dict[str, Any]) -> Path:
    footprint.validate_paths(cfg)
    return footprint.WORK


def policy(cfg: dict[str, Any], runtime: Path, *, active: bool = True) -> dict[str, Any]:
    guard(cfg, active=active)
    root = footprint.home(cfg)
    if runtime != root / "helper.pyz":
        raise ValueError("helper must run from H/helper.pyz")
    if "_generation" in cfg:
        return {"format": 1, "artifact": str(runtime), "config": cfg["_config"],
                "sha256": cfg["_generation"]["archive_sha256"]}
    with footprint.open_home(cfg) as fd:
        value = formats.load(json.loads(footprint.read_at(fd, "policy.json", 65536)), "helper policy", 1)
    required = {"format", "artifact", "sha256", "config"}
    if set(value) not in (required, required | {"previous_sha256"}) \
            or not all(isinstance(item, str) for key, item in value.items() if key != "format") \
            or any(re.fullmatch(r"[0-9a-f]{64}", value[name]) is None
                   for name in ("sha256", "previous_sha256") if name in value):
        raise ValueError("invalid installation policy")
    if value["artifact"] != str(runtime) or value["config"] != cfg["_config"]:
        raise ValueError("installation policy must stay inside the helper home")
    return value


def hook_bytes() -> bytes:
    return footprint._read(footprint.HOOK, hooktrust.HOOK_LIMIT)


def capture(cfg: dict[str, Any], runtime: Path) -> dict:
    value = policy(cfg, runtime)
    body = hook_bytes()
    trust = hooktrust.parse_hook(body, str(footprint.home(cfg)), str(footprint.HOOK))
    with footprint.open_home(cfg) as fd:
        identity = footprint.identity(fd)
        config = footprint.read_at(fd, "config.json")
        primary = footprint.read_at(fd, "helper.pyz", C.MAX_UPDATE)
        if identity["hook_sha256"] != hashlib.sha256(body).hexdigest() or not identity["active"] \
                or cfg["_config_sha256"] != trust["CONFIG_SHA256"] \
                or hashlib.sha256(config).hexdigest() != trust["CONFIG_SHA256"]:
            raise ValueError("helper generation changed before update")
        previous = None
        try:
            candidate = footprint.read_at(fd, "helper.pyz.prev", C.MAX_UPDATE)
            hooktrust.trust_archive(candidate, trust["PINS"])
            previous = candidate
        except (FileNotFoundError, ValueError):
            pass
    return {"hook": body, "trust": trust, "identity": identity, "config": config,
            "policy": value, "primary_sha256": hashlib.sha256(primary).hexdigest(), "previous": previous}


def planned(cfg: dict, snapshot: dict, data: bytes) -> bytes:
    if len(data) > C.MAX_UPDATE:
        raise ValueError("helper update exceeds its size limit")
    old = hooktrust.trust_archive(snapshot["archive"], snapshot["trust"]["PINS"])
    new = hooktrust.trust_archive(data, [cfg["update_sha256"]])
    pins = list(dict.fromkeys([new, old]))
    return hooktrust.replace_hook(snapshot["hook"], str(footprint.home(cfg)), str(footprint.HOOK),
                                  pins, cfg["_config_sha256"])


def _hook_replace(expected: bytes, data: bytes) -> None:
    with files.trusted_open(footprint.HOOK.parent, directory=True) as fd:
        with files.trusted_open(footprint.HOOK) as source:
            current = os.pread(source, hooktrust.HOOK_LIMIT + 1, 0)
        if current != expected:
            raise ValueError("helper hook changed before publication")
        files.write_private(footprint.fd_path(fd) / footprint.HOOK.name, data)


def commit(cfg: dict[str, Any], runtime: Path, data: bytes, snapshot: dict) -> None:
    body = planned(cfg, snapshot, data)
    if hook_bytes() != snapshot["hook"]:
        raise ValueError("helper hook changed during update")
    with footprint.open_home(cfg) as fd:
        identity = footprint.identity(fd)
        if identity != snapshot["identity"] \
                or footprint.read_at(fd, "config.json") != snapshot["config"] \
                or hashlib.sha256(footprint.read_at(fd, "helper.pyz")).hexdigest() != snapshot["primary_sha256"]:
            raise ValueError("helper generation changed during update")
        policy(cfg, runtime)
        root = footprint.fd_path(fd)
        files.write_private(root / "helper.pyz.prev", snapshot["archive"], 0o700)
        files.write_private(root / "helper.pyz", data, 0o700)
        mirror = {"format": 1, "artifact": str(runtime), "config": cfg["_config"],
                  "sha256": hashlib.sha256(data).hexdigest(),
                  "previous_sha256": hashlib.sha256(snapshot["archive"]).hexdigest()}
        files.write_private(root / "policy.json", json.dumps(mirror).encode())
        identity["hook_sha256"] = hashlib.sha256(body).hexdigest()
        files.write_private(root / ".identity.json", json.dumps(identity).encode())
        _hook_replace(snapshot["hook"], body)


def verify_commit(cfg: dict, snapshot: dict, data: bytes) -> None:
    body = planned(cfg, snapshot, data)
    if hook_bytes() != body:
        raise ValueError("helper hook commit is unavailable")
    with footprint.open_home(cfg) as fd:
        identity = footprint.identity(fd)
        expected = {**snapshot["identity"], "hook_sha256": hashlib.sha256(body).hexdigest()}
        mirror = formats.load(json.loads(footprint.read_at(fd, "policy.json")), "helper policy", 1)
        if identity != expected or mirror != {"format": 1, "artifact": str(footprint.home(cfg) / "helper.pyz"),
                "config": cfg["_config"], "sha256": hashlib.sha256(data).hexdigest(),
                "previous_sha256": hashlib.sha256(snapshot["archive"]).hexdigest()} \
                or footprint.read_at(fd, "config.json") != snapshot["config"] \
                or footprint.read_at(fd, "helper.pyz") != data \
                or footprint.read_at(fd, "helper.pyz.prev") != snapshot["archive"]:
            raise ValueError("helper committed mirrors changed")


def restore(cfg: dict, snapshot: dict, data: bytes) -> None:
    current = hook_bytes()
    target = planned(cfg, snapshot, data)
    if current not in (snapshot["hook"], target):
        raise ValueError("helper hook changed before recovery")
    with footprint.open_home(cfg) as fd:
        identity = footprint.identity(fd)
        if identity["install_id"] != snapshot["identity"]["install_id"] or not identity["active"]:
            raise ValueError("helper installation was disabled before recovery")
        if footprint.read_at(fd, "config.json") != snapshot["config"]:
            raise ValueError("helper config changed before recovery")
        root = footprint.fd_path(fd)
        for name in footprint.CORE_FILES:
            footprint.read_at(fd, name)
        files.write_private(root / "helper.pyz", snapshot["archive"], 0o700)
        files.write_private(root / "helper.pyz.prev", snapshot["previous"] or snapshot["archive"], 0o700)
        files.write_private(root / "config.json", snapshot["config"])
        files.write_private(root / "policy.json", json.dumps(snapshot["policy"]).encode())
        files.write_private(root / ".identity.json", json.dumps(snapshot["identity"]).encode())
        _hook_replace(current, snapshot["hook"])
