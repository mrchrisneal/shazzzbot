"""Signed read-only and fixed parity and VM requests to the root helper over its Unix socket."""
import asyncio
import contextlib
import errno
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import socket
import struct
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, NoReturn, cast, overload

from . import schema
from .helper import smartini
from .helper.auth import canonical
from .helper.constants import PROTOCOL, version_number
from .helper.platforms.integrity import DISK
from .helper.platforms.task_durations import _number
from .helper.platforms.task_kinds import HEAVY_KINDS
from .helper.security import target_name
from .jobs import STALE, _cron
from .unraidapi_models import Telemetry, parse_telemetry

log = logging.getLogger("shazzzbot")

TIMEOUT = 15.0
MAX_RESPONSE = 1024 * 1024 + 4096
TELEMETRY_TIMEOUT = 10.0
MAX_TELEMETRY = 65536
TASK_FIELDS = {"generated", "jobs", "smart", "os_update", "running", "finished", "durations", "integrity"}
HELLO_FIELDS = ("protocol", "version", "sha256", "bundle_version", "entry_sha256")
ACTION_TIMEOUT = 330.0
ACTION_LINES = 200
ACTION_LINE = 4096
PARITY_ACTIONS = frozenset({"parity.check", "parity.nocorrect", "parity.pause", "parity.resume", "parity.cancel"})
VM_ACTIONS = frozenset({"vm.start", "vm.shutdown", "vm.restart", "vm.pause", "vm.resume", "vm.force-stop"})


@dataclass(frozen=True)
class Result:
    rc: int
    lines: list[str]
    truncated: bool
    secs: float


class Error(Exception):
    def __init__(self, message: str, *, reason: str = "other", detail: str = ""):
        super().__init__(message)
        self.reason = reason
        self.detail = detail


class ProtocolMismatch(Error):
    def __init__(self, expected: int, received: int):
        self.expected = expected
        self.received = received
        super().__init__(f"helper protocol mismatch: expected {expected}, received {received}; "
                         "rerun setup.sh --helper", detail="protocol mismatch")


@dataclass(frozen=True)
class Settings:
    socket: str
    key_env: str


def _key(settings: Settings) -> bytes:
    key = os.environ.get(settings.key_env, "").strip()
    if len(key) > 4096 or re.fullmatch(r"[A-Za-z0-9_-]{32,}", key) is None:
        raise Error("helper key is unavailable or invalid", reason="other", detail="key")
    return key.encode("ascii")


def validate(value: object) -> Settings | None:
    if value is None:
        return None
    schema.validate("helper", value, "helper")
    raw = cast(dict, value)
    path, env = raw["socket"], raw["key_env"]
    if env == schema.UNRAID_KEY_ENV:
        raise SystemExit(f"helper.key_env cannot reference {schema.UNRAID_KEY_ENV}")
    if not path.startswith("/") or not path.isprintable() or "\0" in path \
            or len(os.fsencode(path)) > 107 or any(part in ("", ".", "..") for part in path.split("/")[1:]):
        raise SystemExit("helper.socket must be an absolute Unix socket path of at most 107 bytes")
    settings = Settings(path, env)
    try:
        _key(settings)
    except Error:
        raise SystemExit("helper.key_env must name a set environment variable containing a valid helper key") from None
    return settings


def _name(value: object, *, empty: bool = False) -> bool:
    return isinstance(value, str) and (empty or bool(value)) and len(value) <= 256 and value.isprintable()


def _times(value: object) -> bool:
    return isinstance(value, dict) and all(_name(name) and _number(at) for name, at in value.items())


def integrity_data(value: object) -> dict:
    if not isinstance(value, dict):
        raise Error("helper returned invalid integrity progress", reason="malformed")
    valid = set(value) == {"complete", "disks"} \
        and type(value["complete"]) is bool and isinstance(value["disks"], list) and len(value["disks"]) <= 40
    seen: set[str] = set()
    for disk in value["disks"] if valid else []:
        if not isinstance(disk, dict) or set(disk) != {"disk", "state", "percent", "eta"} \
                or not isinstance(disk["disk"], str) or re.fullmatch(DISK, disk["disk"]) is None \
                or disk["disk"] in seen or disk["state"] not in ("running", "done") \
                or not _number(disk["percent"]) or not 0 <= disk["percent"] <= 100 \
                or disk["eta"] is not None and (type(disk["eta"]) is not int or not 0 <= disk["eta"] <= 35999999) \
                or disk["state"] == "done" and (disk["percent"] != 100 or disk["eta"] is not None):
            valid = False
            break
        seen.add(disk["disk"])
    if not valid or value["complete"] and value["disks"] \
            and not any(disk["state"] == "running" for disk in value["disks"]):
        raise Error("helper returned invalid integrity progress", reason="malformed")
    return {"complete": value["complete"], "disks": [dict(disk) for disk in value["disks"]]}


def tasks_data(value: object) -> dict:
    if not isinstance(value, dict) or not TASK_FIELDS <= value.keys():
        raise Error("helper returned invalid tasks", reason="malformed")
    at = value["generated"]
    if not _number(at) or not -30 <= time.time() - at <= STALE:
        raise Error("helper task data is not fresh", reason="malformed")
    jobs, smart, durations = value["jobs"], value["smart"], value["durations"]
    if not isinstance(jobs, list) or not all(isinstance(job, dict) and {"name", "cron"} <= job.keys()
            and _name(job["name"]) and isinstance(job["cron"], str) and len(job["cron"]) <= 256
            and len(job["cron"].split()) == 5 and _cron(job["cron"].split()) is not None for job in jobs):
        raise Error("helper returned invalid schedules", reason="malformed")
    if not isinstance(smart, list) or not all(_name(name) for name in smart) \
            or not _name(value["os_update"], empty=True) \
            or not _times(value["running"]) or not _times(value["finished"]):
        raise Error("helper returned invalid task state", reason="malformed")
    if not isinstance(durations, dict) or not all(_name(name) and isinstance(record, dict)
            and {"at", "seconds"} <= record.keys() and _number(record["at"])
            and (record["seconds"] is None or _number(record["seconds"])) for name, record in durations.items()):
        raise Error("helper returned invalid durations", reason="malformed")
    kinds = value.get("kinds", {})
    if not isinstance(kinds, dict) or not all(name in value["running"] and isinstance(kind, str)
                                            and kind in HEAVY_KINDS for name, kind in kinds.items()):
        raise Error("helper returned invalid task kinds", reason="malformed")
    result = {key: value[key] for key in TASK_FIELDS}
    result["jobs"] = [{"name": job["name"], "cron": job["cron"]} for job in jobs]
    result["durations"] = {name: {"at": record["at"], "seconds": record["seconds"]}
                           for name, record in durations.items()}
    if "kinds" in value:
        result["kinds"] = dict(kinds)
    result["integrity"] = integrity_data(value["integrity"])
    if "smart_flags" in value:
        if _flags(value["smart_flags"]):
            result["smart_flags"] = {disk: list(found) for disk, found in value["smart_flags"].items()}
        else:
            log.debug("helper SMART flags malformed; ignored")
    return result


def _flags(value: object) -> bool:
    return isinstance(value, dict) and len(value) <= 64 and all(
        isinstance(disk, str) and smartini.NAME.fullmatch(disk) is not None and isinstance(found, list)
        and len(found) <= 32 and all(isinstance(text, str) and smartini.FLAG.fullmatch(text) for text in found)
        for disk, found in value.items())


def shutdown_data(value: object) -> dict:
    if isinstance(value, dict) and not {"mode", "value"} & value.keys():
        return {}
    if not isinstance(value, dict) or not {"mode", "value"} <= value.keys() \
            or not isinstance(value["mode"], str) or value["mode"] not in {"batt_level", "batt_timer", "sec_timer"}:
        raise Error("helper returned invalid UPS shutdown data", reason="malformed")
    number = value["value"]
    if not isinstance(number, (int, float)) or isinstance(number, bool):
        raise Error("helper returned invalid UPS shutdown value", reason="malformed")
    try:
        valid = number >= 0 and math.isfinite(number)
    except OverflowError:
        valid = False
    if not valid:
        raise Error("helper returned invalid UPS shutdown value", reason="malformed")
    return {"mode": value["mode"], "value": number}


def _object(pairs: list[tuple[str, object]]) -> dict:
    value = {}
    for key, item in pairs:
        if key in value:
            raise Error("helper returned duplicate fields", reason="malformed")
        value[key] = item
    return value


def _constant(_: str) -> None:
    raise Error("helper returned a non-finite number", reason="malformed")


def _protocol(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 65535 else None


def _version(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return value == ".".join(map(str, version_number(value)))
    except ValueError:
        return False


def vms_data(value: object) -> dict[str, list[str]]:
    states = ("running", "paused", "stopped")
    try:
        if not isinstance(value, dict) or set(value) != set(states):
            raise ValueError("invalid VM inventory")
        out: dict[str, list[str]] = {}
        seen: set[str] = set()
        for state in states:
            names = value[state]
            if not isinstance(names, list) or len(names) > 200:
                raise ValueError("invalid VM inventory")
            checked = [target_name(name) for name in names]
            if len(set(checked)) != len(checked) or seen.intersection(checked):
                raise ValueError("duplicate VM names")
            seen.update(checked)
            out[state] = checked
        if len(seen) > 200:
            raise ValueError("VM inventory exceeds limit")
        return out
    except (ValueError, TypeError):
        raise Error("helper returned invalid VM inventory", reason="malformed") from None


async def _receive(reader: asyncio.StreamReader, action: str) -> dict | Telemetry:
    total = 0
    payload = None
    while True:
        line = await reader.readuntil(b"\n")
        if action == "telemetry" and len(line) - 1 > MAX_TELEMETRY:
            raise Error("helper telemetry is too large", reason="oversize")
        total += len(line)
        if total > MAX_RESPONSE:
            raise Error("helper response is too large", reason="oversize")
        value = json.loads(line, object_pairs_hook=_object, parse_constant=_constant)
        if not isinstance(value, dict):
            raise Error("helper returned invalid data", reason="malformed")
        if "error" in value:
            _refusal(value)
        if "done" in value:
            if not {"done", "secs"} <= value.keys() or type(value["done"]) is not int or not _number(value["secs"]):
                raise Error("helper returned an invalid completion", reason="malformed")
            if action == "telemetry" and value.keys() != {"done", "secs"}:
                raise Error("helper returned an invalid completion", reason="malformed")
            if value["done"] != 0:
                raise Error("helper action failed", reason="refused")
            if payload is None or await reader.read(1):
                raise Error("helper returned an incomplete or trailing response", reason="malformed")
            return parse_telemetry(payload) if action == "telemetry" else payload
        if payload is not None:
            raise Error("helper returned multiple payloads", reason="malformed")
        if action == "tasks":
            if "tasks" not in value:
                raise Error("helper returned an invalid tasks response", reason="malformed")
            payload = tasks_data(value["tasks"])
        elif action == "vms":
            if set(value) != {"vms"}:
                raise Error("helper returned an invalid VM response", reason="malformed")
            payload = vms_data(value["vms"])
        elif action == "ups_shutdown":
            if "ups_shutdown" not in value:
                raise Error("helper returned an invalid UPS shutdown response", reason="malformed")
            payload = shutdown_data(value["ups_shutdown"])
        elif action == "telemetry":
            if value.keys() != {"telemetry"} or not isinstance(value["telemetry"], dict):
                raise Error("helper returned an invalid telemetry response", reason="malformed")
            payload = value["telemetry"]
        else:
            received = _protocol(value.get("protocol"))
            if received is None:
                raise Error("helper returned invalid identity", reason="malformed")
            if received != PROTOCOL:
                raise ProtocolMismatch(PROTOCOL, received)
            if not set(HELLO_FIELDS) <= value.keys() \
                    or not all(_version(value[key]) for key in ("version", "bundle_version")) \
                    or not all(isinstance(value[key], str) and re.fullmatch(r"[0-9a-f]{64}", value[key]) is not None
                               for key in ("sha256", "entry_sha256")):
                raise Error("helper returned invalid identity", reason="malformed")
            payload = {key: value[key] for key in HELLO_FIELDS}


@overload
async def request(settings: Settings, action: Literal["telemetry"]) -> Telemetry: ...


@overload
async def request(settings: Settings, action: Literal["hello", "tasks", "ups_shutdown", "vms"]) -> dict: ...


@overload
async def request(settings: Settings, action: str) -> dict | Telemetry: ...


async def request(settings: Settings, action: str) -> dict | Telemetry:
    if not isinstance(action, str) or action not in {"hello", "tasks", "ups_shutdown", "vms", "telemetry"}:
        log.debug("helper request refused: invalid action")
        raise Error("helper client permits read-only actions only", reason="other")
    timeout = TELEMETRY_TIMEOUT if action == "telemetry" else TIMEOUT
    reply = await _exchange(settings, action, {}, lambda reader: _receive(reader, action), timeout)
    return cast(dict | Telemetry, reply)


def _refusal(value: dict, *, busy: bool = False) -> NoReturn:
    if value["error"] == "protocol mismatch":
        received = _protocol(value.get("expected"))
        claimed = _protocol(value.get("received"))
        if received is None or received == PROTOCOL or claimed != PROTOCOL:
            raise Error("helper returned an invalid protocol rejection", reason="malformed")
        raise ProtocolMismatch(PROTOCOL, received)
    if busy and value["error"] == "busy":
        raise Error("helper is busy", reason="busy")
    raise Error("helper refused the request", reason="refused")


async def _action_receive(reader: asyncio.StreamReader) -> Result:
    total, truncated = 0, False
    lines: list[str] = []
    while True:
        line = await reader.readuntil(b"\n")
        total += len(line)
        if total > MAX_RESPONSE:
            raise Error("helper response is too large", reason="oversize")
        value = json.loads(line, object_pairs_hook=_object, parse_constant=_constant)
        if not isinstance(value, dict):
            raise Error("helper returned invalid action data", reason="malformed")
        if "error" in value:
            _refusal(value, busy=True)
        if set(value) == {"out"} and isinstance(value["out"], str) and not truncated:
            if len(value["out"]) > ACTION_LINE or len(lines) >= ACTION_LINES:
                raise Error("helper action output is too large", reason="oversize")
            lines.append(value["out"])
        elif value == {"truncated": True} and type(value["truncated"]) is bool and not truncated:
            truncated = True
        elif set(value) == {"done", "secs"} and type(value["done"]) is int and _number(value["secs"]):
            if not -(2**31) <= value["done"] < 2**31 or await reader.read(1):
                raise Error("helper returned invalid action completion", reason="malformed")
            return Result(value["done"], lines, truncated, float(value["secs"]))
        else:
            raise Error("helper returned invalid action data", reason="malformed")


async def act(settings: Settings, action: str, args: dict) -> Result:
    valid = False
    if isinstance(action, str) and type(args) is dict:
        if action in PARITY_ACTIONS:
            valid = not args
        elif action in VM_ACTIONS and set(args) == {"name"}:
            try:
                target_name(args["name"])
                valid = True
            except ValueError:
                pass
    if not valid:
        log.debug("helper action refused: invalid action or arguments")
        raise Error("helper client refuses this action or arguments", reason="other")
    return cast(Result, await _exchange(settings, action, args, _action_receive, ACTION_TIMEOUT))


async def _exchange(settings: Settings, action: str, args: dict,
                    receive: Callable[[asyncio.StreamReader], Awaitable[dict | Result | Telemetry]],
                    timeout: float) -> dict | Result | Telemetry:
    started, outcome = time.monotonic(), "raised"
    try:
        async with asyncio.timeout(timeout if action == "telemetry" else None):
            data = await _attempt(settings, action, args, receive, timeout)
        outcome = "answered"
        return data
    except TimeoutError:
        outcome = "timeout"
        raise Error("helper timed out", reason="timeout") from None
    except Error as error:
        outcome = f"{error.reason} {error.detail}".strip()
        raise
    finally:
        log.debug("helper %s %s in %.0f ms", action, outcome, (time.monotonic() - started) * 1000)


async def _attempt(settings: Settings, action: str, args: dict,
                   receive: Callable[[asyncio.StreamReader], Awaitable[dict | Result | Telemetry]],
                   timeout: float) -> dict | Result | Telemetry:
    body = {"protocol": PROTOCOL, "action": action, "args": args, "ts": time.time(), "nonce": secrets.token_hex(16)}
    body["sig"] = hmac.new(_key(settings), canonical(body), hashlib.sha256).hexdigest()
    writer = None
    try:
        async with asyncio.timeout(None if action == "telemetry" else timeout):
            reader, writer = await asyncio.open_unix_connection(
                settings.socket, limit=MAX_TELEMETRY if action == "telemetry" else MAX_RESPONSE)
            peer = writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if struct.unpack("3i", peer)[1] != 0:
                raise Error("helper peer must be root", reason="refused", detail="peer not root")
            writer.write(canonical(body) + b"\n")
            await writer.drain()
            return await receive(reader)
    except TimeoutError:
        raise Error("helper timed out", reason="timeout") from None
    except OSError as e:
        raise Error("helper is unreachable", reason="unreachable",
                    detail=errno.errorcode.get(e.errno or 0, "")) from None
    except asyncio.LimitOverrunError:
        raise Error("helper response is too large", reason="oversize") from None
    except (ValueError, TypeError, RecursionError, asyncio.IncompleteReadError):
        raise Error("helper returned invalid data", reason="malformed") from None
    finally:
        if writer is not None:
            writer.close()
            task = asyncio.current_task()
            if action != "telemetry" or task is None or not task.cancelling():
                with contextlib.suppress(OSError, TimeoutError):
                    await asyncio.wait_for(writer.wait_closed(), 1)
