from __future__ import annotations

import json
import re

V1_KEYS = ("role", "method", "app_dir", "backup_root", "helper_dir", "hook_dir", "install_id", "docker_sock", "st_ref",
           "old_bot_image", "old_proxy_image", "helper_was_running", "service_changed", "helper_changed",
           "parking_started", "committed", "rolled_back")
RESTORE_KEYS = ("app_restore", "helper_restore")
V2_KEYS = V1_KEYS + RESTORE_KEYS + ("legacy",)
LAUNCH_KEYS = ("launch_sha", "compose_restore_sha", "build_started")
APPROVAL = "legacy_app_approval"
V4_KEYS = V2_KEYS + (APPROVAL,)
KEYS = V2_KEYS + LAUNCH_KEYS + (APPROVAL,)
V3_KEYS = V2_KEYS + LAUNCH_KEYS
FORMATS = {"format 1": V1_KEYS, "format 2": V2_KEYS, "format 3": V3_KEYS, "format 4": V4_KEYS}
SLOT_STATES = ("absent", "created", "exited", "running")
FLAGS = ("helper_was_running", "service_changed", "helper_changed", "parking_started", "committed", "rolled_back",
         "legacy", "build_started")
TXN = re.compile(r"[0-9]{8}-[0-9]{6}\.[0-9a-f]{12}")
SAFE = re.compile(rb"[A-Za-z0-9._/:@-]")
VALUE = re.compile(r"(?:[A-Za-z0-9._/:@-]|%[0-9A-F]{2})*")
MAX = 16384
RESTORE = re.compile(r"(?:done:)?[0-9a-f]{64}")
SHA = re.compile(r"[0-9a-f]{64}")
IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
LAUNCH_DEFAULTS = {"launch_sha": "", "compose_restore_sha": "", "build_started": "0", APPROVAL: ""}


def launch_slots(role: str, method: str) -> tuple[str, tuple[str, ...]]:
    if method in {"compose-image", "compose-build"}:
        return (("shazzzbot", ("shazzzbot", "docker-proxy")) if role == "bot"
                else ("shazzzbot_relay", ("relay",)))
    if method == "bot-only":
        return "", ("shazzzbot",)
    return "", ("shazzzbot", "shazzzbot-proxy") if role == "bot" else ("shazzzbot-relay",)


def approval_rows(values: dict[str, str]) -> list[list[str]]:
    parts = values[APPROVAL].split("|")
    answer, spec, rows = parts if len(parts) == 3 else ("", "", "")
    app_restore = values["app_restore"]
    if answer != "yes" or SHA.fullmatch(spec) is None or values["legacy"] != "1" or not values["st_ref"] \
            or RESTORE.fullmatch(app_restore) is None or values["launch_sha"] or values["committed"] != "0" \
            or (values["rolled_back"] == "1" and not app_restore.startswith("done:")):
        raise ValueError("invalid legacy app approval")
    role, method = values["role"], values["method"]
    if role not in {"bot", "relay"} or method not in {"docker-run", "bot-only", "compose-image", "compose-build"} \
            or (role, method) == ("relay", "bot-only"):
        raise ValueError("invalid legacy app approval deployment")
    slots = launch_slots(role, method)[1]
    parsed = [row.split(",") for row in rows.split(";")]
    images = (values["old_bot_image"], values["old_proxy_image"])
    ids = []
    if len(parsed) != len(slots):
        raise ValueError("legacy app approval differs from the deployment slots")
    for slot, image, row in zip(slots, images, parsed, strict=False):
        if len(row) != 5 or row[0] != slot or row[1] not in SLOT_STATES:
            raise ValueError("invalid legacy app approval slot")
        no_recorded_image = not image and method.startswith("compose-")
        if no_recorded_image and row[1:] == ["absent", "", "-", "-"]:
            continue
        if IMAGE.fullmatch(row[2]) is None or (row[3] == "-") != (row[1] == "absent") \
                or row[3] != "-" and row[4] != "-" \
                or app_restore.startswith("done:") and row[1] == "absent" and row[4] == "-":
            raise ValueError("invalid legacy app approval slot")
        keep_stopped = no_recorded_image and row[1] in {"created", "exited"}
        if row[2] != image and not keep_stopped:
            raise ValueError("invalid legacy app approval slot")
        ids += [item for item in row[3:] if item != "-"]
    if any(SHA.fullmatch(item) is None for item in ids) or len(set(ids)) != len(ids):
        raise ValueError("invalid legacy app approval container")
    return parsed


def _encode(value: str) -> str:
    return "".join(chr(b) if SAFE.fullmatch(bytes([b])) else f"%{b:02X}" for b in value.encode())


def _decode(value: str) -> str:
    return re.sub(r"%([0-9A-F]{2})", lambda m: chr(int(m[1], 16)), value).encode("latin-1").decode()


def render(txn: str, values: dict[str, str]) -> bytes:
    if TXN.fullmatch(txn) is None or set(values) not in (set(V2_KEYS), set(V3_KEYS), set(KEYS)):
        raise ValueError("invalid journal record")
    values = {**LAUNCH_DEFAULTS, **values}
    if values[APPROVAL]:
        approval_rows(values)
    for flag in FLAGS:
        if values[flag] not in {"0", "1"}:
            raise ValueError(f"invalid journal flag {flag}")
    for name in RESTORE_KEYS:
        if values[name] and RESTORE.fullmatch(values[name]) is None:
            raise ValueError(f"invalid journal restore state {name}")
    for name in ("launch_sha", "compose_restore_sha"):
        if values[name] and SHA.fullmatch(values[name]) is None:
            raise ValueError(f"invalid journal {name}")
    if not values["launch_sha"] and (values["compose_restore_sha"] or values["build_started"] == "1"):
        raise ValueError("journal effect lacks a launch record")
    if values["compose_restore_sha"] and values["method"] not in ("compose-image", "compose-build") \
            or values["build_started"] == "1" and values["method"] != "compose-build":
        raise ValueError("journal effect differs from its deployment method")
    head = f"format {4 if values[APPROVAL] else 3 if values['launch_sha'] else 2}"
    lines = [head, f"txn {txn}", *(f"{key} {_encode(values[key])}" for key in FORMATS[head])]
    data = ("\n".join(lines) + "\n").encode()
    if len(data) > MAX:
        raise ValueError("journal exceeds its size limit")
    return data


def parse(data: bytes, txn: str) -> dict[str, str]:
    if len(data) > MAX or not data.endswith(b"\n") or b"\0" in data or re.fullmatch(rb"[ -~\n]*", data) is None:
        raise ValueError("malformed journal")
    lines = data.decode().split("\n")[:-1]
    keys = FORMATS.get(lines[0], ())
    if not keys or lines[1:2] != [f"txn {txn}"] or len(lines) != len(keys) + 2:
        raise ValueError("journal does not belong to this transaction")
    values = {**dict.fromkeys(RESTORE_KEYS, ""), "legacy": "0", **LAUNCH_DEFAULTS}
    for key, line in zip(keys, lines[2:], strict=True):
        name, sep, value = line.partition(" ")
        if name != key or not sep or VALUE.fullmatch(value) is None:
            raise ValueError("malformed journal")
        values[key] = _decode(value)
    render(txn, values)
    if keys == V3_KEYS and not values["launch_sha"]:
        raise ValueError("journal format 3 lacks a launch record")
    if keys == V4_KEYS and not values[APPROVAL]:
        raise ValueError("journal format 4 lacks an app approval")
    return values


def helper_recovery_fields(fields: object) -> list[str]:
    if not isinstance(fields, list) or len(fields) != 4 or any(v not in ("0", "1") for v in fields[:3]) \
            or not isinstance(fields[3], str) or fields[3] and RESTORE.fullmatch(fields[3]) is None:
        raise ValueError("invalid helper recovery state")
    return fields


def parse_helper_recovery(raw: bytes, snapshot: str, install_id: str) -> list[str]:
    state = json.loads(raw)
    if not isinstance(state, dict) or type(state.get("format")) is not int or state["format"] != 1 \
            or state.get("snapshot") != snapshot or state.get("install_id") != install_id:
        raise ValueError("helper recovery record belongs to another install")
    return helper_recovery_fields(state.get("state"))
