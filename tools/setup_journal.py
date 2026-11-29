from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from shazzzbot.helper.recovery_journal import FLAGS, IMAGE, KEYS, MAX, SHA, TXN, V1_KEYS, launch_slots, parse, render

__all__ = ["FLAGS", "IMAGE", "KEYS", "MAX", "SHA", "TXN", "V1_KEYS", "launch_slots", "parse", "render"]

LEGACY_KEYS = ("method", "role", "st_ref", "helper_dir", "helper_changed", "old_bot_image", "old_proxy_image")
LAUNCH_CONTEXT = ("role", "method", "app_dir", "backup_root", "helper_dir", "hook_dir", "install_id", "docker_sock",
                  "st_ref")
FINGERPRINTS = ("mounts", "without_notify", "ports")


def shell(values: dict[str, str], *, legacy: bool = False) -> bytes:
    keys = LEGACY_KEYS if legacy else KEYS
    if set(values) != set(keys) or any("\0" in value for value in values.values()):
        raise ValueError("invalid recovery shell fields")
    return b"".join(f"J_{key.upper()}={values[key]}\0".encode() for key in keys)


def launch_bytes(txn: str, context: dict[str, str], lines: str) -> bytes:
    value: dict[str, Any] = {"format": 1, "txn": txn, **context}
    services: dict[str, Any] = {}
    tags: dict[str, Any] = {}
    for line in lines.splitlines():
        kind, name, *fields = line.split()
        output = {"service": services, "tag": tags}.get(kind)
        if output is None or name in output:
            raise ValueError("invalid duplicate or unknown launch slot")
        if fields == ["absent"]:
            output[name] = None
        elif kind == "service" and len(fields) in (3, 6):
            keys = ("id", "image", "state")
            if len(fields) == 6:
                keys += FINGERPRINTS
            output[name] = dict(zip(keys, fields, strict=True))
        elif kind == "tag" and len(fields) == 1:
            output[name] = fields[0]
        else:
            raise ValueError("invalid launch slot")
    value.update(services=services, tags=tags)
    data = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
    read_launch(data, txn, context)
    return data


def read_launch(data: bytes, txn: str, context: dict[str, str]) -> dict:
    from tools.setup_compose_recovery import read_ports
    from tools.setup_layout import image_repository

    if len(data) > MAX or not data.endswith(b"\n") or TXN.fullmatch(txn) is None:
        raise ValueError("invalid launch record")
    try:
        value = json.loads(data)
    except RecursionError:
        raise ValueError("invalid launch record") from None
    context_keys = {*LAUNCH_CONTEXT, "project", "compose_file"}
    if type(value) is not dict or set(value) != context_keys | {"format", "txn", "services", "tags"} \
            or not set(LAUNCH_CONTEXT) <= set(context) <= context_keys | set(KEYS) \
            or value["txn"] != txn or type(value["format"]) is not int or value["format"] != 1 \
            or any(value[key] != context[key] for key in context.keys() & context_keys):
        raise ValueError("launch record belongs to another transaction")
    canonical = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
    if canonical != data:
        raise ValueError("launch record is not canonical")
    role, method = value["role"], value["method"]
    if role not in ("bot", "relay") or method not in ("compose-image", "compose-build", "docker-run", "bot-only") \
            or method == "bot-only" and role != "bot" or re.fullmatch(r"[0-9a-f]{32}", value["install_id"]) is None:
        raise ValueError("invalid launch method or owner")
    project, slots = launch_slots(role, method)
    filename = ""
    if project:
        filename = "compose.relay.yaml" if method == "compose-build" and role == "relay" else "compose.yaml"
    if (value["project"], value["compose_file"]) != (project, filename):
        raise ValueError("invalid launch project or Compose filename")
    rows, tags = value["services"], value["tags"]
    names = {image_repository(value["install_id"]) + ":" + suffix for suffix in ("dev", "prev")} \
        if method == "compose-build" else set()
    if type(rows) is not dict or set(rows) != set(slots) or type(tags) is not dict or set(tags) != names:
        raise ValueError("invalid launch slot inventory")
    ids = set()
    for row in rows.values():
        if row is None:
            continue
        base = {"id", "image", "state"}
        if not value["st_ref"] or type(row) is not dict or set(row) != (base | set(FINGERPRINTS) if project else base) \
                or type(row["id"]) is not str or SHA.fullmatch(row["id"]) is None or row["id"] in ids \
                or type(row["image"]) is not str or IMAGE.fullmatch(row["image"]) is None \
                or row["state"] not in ("running", "exited", "created"):
            raise ValueError("invalid previous launch service")
        if project:
            if any(not isinstance(row[key], str) or SHA.fullmatch(row[key]) is None
                   for key in ("mounts", "without_notify")):
                raise ValueError("invalid previous launch mounts")
            read_ports(row["ports"])
        ids.add(row["id"])
    for slot, key in zip(slots, ("old_bot_image", "old_proxy_image"), strict=False):
        row = rows[slot]
        if key in context and context[key] != (row["image"] if row is not None else ""):
            raise ValueError("launch record differs from the captured previous image")
    if any(tag is not None and (type(tag) is not str or IMAGE.fullmatch(tag) is None) for tag in tags.values()):
        raise ValueError("invalid previous launch tag")
    return value


def launch_digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
