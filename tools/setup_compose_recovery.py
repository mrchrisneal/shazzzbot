from __future__ import annotations

import json
import os
import re
import sys
from ipaddress import ip_address
from pathlib import Path

from tools.setup_files import read_safe, write_safe
from tools.setup_journal import IMAGE, SHA, TXN, launch_digest, launch_slots
from tools.setup_layout import UPGRADE_TARGET, check_api_mounts, generation_name

LIMIT = 1024 * 1024
CANDIDATE = "org.shazzzbot.txn"
ROLLBACK = "org.shazzzbot.rollback"
PORT = re.compile(r"[1-9][0-9]{0,4}")
PORT_KEY = re.compile(r"([1-9][0-9]{0,4})/(tcp|udp|sctp)")
PORT_RECORD_LIMIT = 4096
Port = tuple[str, str, int, str]


def _debug(message: str) -> None:
    if os.environ.get("SHAZZZBOT_SETUP_DEBUG") == "1":
        print(f"DEBUG: {message}", file=sys.stderr)


def override(txn: str, role: str, image: str = "", proxy: str = "") -> bytes:
    if TXN.fullmatch(txn) is None or role not in {"bot", "relay"}:
        raise ValueError("invalid Compose transaction")
    _, services = launch_slots(role, "compose-image")
    pins = {service: proxy if service == "docker-proxy" else image for service in services}
    if any(pins.values()) and any(IMAGE.fullmatch(pin) is None for pin in pins.values()):
        raise ValueError("invalid exact candidate image IDs")
    config = {service: {"labels": {CANDIDATE: txn}, **({"image": pin} if pin else {})}
              for service, pin in pins.items()}
    return (json.dumps({"services": config}) + "\n").encode()


def _mounts(rows: list[dict], docker: bool, app: Path) -> list[tuple[str, str, str, bool]]:
    from tools.setup_data import resolve_deployed_bind

    result = []
    for row in rows:
        kind = row["Type" if docker else "type"]
        if kind == "tmpfs":
            continue
        source = row["Source" if docker else "source"]
        target = row["Destination" if docker else "target"]
        readonly = not row["RW"] if docker else row.get("read_only", False)
        if kind != "bind" or not isinstance(source, str) or not Path(source).is_absolute() \
                or not isinstance(target, str) or not target.startswith("/") or type(readonly) is not bool:
            raise ValueError("unexpected Compose mount")
        result.append((kind, str(Path(source)), target, readonly))
    paths = [target for _, _, target, _ in result]
    if len(paths) != len(set(paths)):
        raise ValueError("duplicate Compose mount")
    known = {target: (resolve_deployed_bind(app, Path(source)), readonly)
             for _, source, target, readonly in result
             if target in {"/data", "/config/config.toml", UPGRADE_TARGET}}
    selected, readonly = known.get("/data", (app / "data", False))
    name = generation_name(app, selected)
    if readonly or known.get("/config/config.toml", (app / "config.toml", True)) != (app / "config.toml", True) \
            or known.get(UPGRADE_TARGET) != ((selected.parent, True) if name else None):
        raise ValueError("Compose mount does not match its install data or config paths")
    return sorted(result)


def _ports(value: object, docker: bool, *, recorded: bool = False) -> list[Port]:
    result = []
    if docker:
        if value is None:
            return []
        if not isinstance(value, dict):
            raise ValueError("unexpected Docker port binding")
        for key, bindings in value.items():
            match = PORT_KEY.fullmatch(key)
            if match is None or not isinstance(bindings, list):
                raise ValueError("unexpected Docker port binding")
            for binding in bindings:
                if not isinstance(binding, dict) or set(binding) != {"HostIp", "HostPort"}:
                    raise ValueError("unexpected Docker port binding")
                result.append((binding["HostIp"], binding["HostPort"], int(match[1]), match[2]))
    else:
        if not isinstance(value, list):
            raise ValueError("unexpected Compose port")
        for row in value:
            if not isinstance(row, dict) or not set(row) <= {"mode", "host_ip", "target", "published", "protocol"} \
                    or row.get("mode", "ingress") != "ingress":
                raise ValueError("unexpected Compose port")
            result.append((row.get("host_ip", ""), row.get("published", ""), row["target"], row.get("protocol", "tcp")))
    return _port_rows(result, recorded=recorded)


def _port_rows(rows: list, *, recorded: bool) -> list[Port]:
    result = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 4:
            raise ValueError("unexpected published port")
        host, published, target, protocol = row
        if not isinstance(host, str) or type(target) is not int or not 0 < target < 65536 \
                or not isinstance(protocol, str) or protocol not in {"tcp", "udp", "sctp"} \
                or not isinstance(published, str):
            raise ValueError("unexpected published port")
        if recorded and host:
            try:
                if "%" in host:
                    raise ValueError
                ip_address(host)
            except ValueError:
                raise ValueError("invalid published port host address") from None
        if PORT.fullmatch(published) is None or int(published) > 65535:
            raise ValueError(f"Published port {target}/{protocol} has no fixed host port. Set one in the Compose "
                             "file, then rerun setup.sh.")
        result.append((host, published, target, protocol))
    if recorded and len(result) != len(set(result)):
        raise ValueError("duplicate published port")
    return sorted(result)


def _encode_ports(rows: list[Port]) -> str:
    raw = json.dumps(rows, separators=(",", ":"))
    if len(raw) > PORT_RECORD_LIMIT:
        raise ValueError("previous launch ports exceed their size limit")
    return raw


def read_ports(raw: str) -> list[Port]:
    if type(raw) is not str:
        raise ValueError("invalid previous launch ports")
    if len(raw) > PORT_RECORD_LIMIT:
        raise ValueError("previous launch ports exceed their size limit")
    try:
        rows = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("invalid previous launch ports") from None
    if type(rows) is not list:
        raise ValueError("invalid previous launch ports")
    result = _port_rows(rows, recorded=True)
    if _encode_ports(result) != raw:
        raise ValueError("previous launch ports are not canonical")
    return result


def _fingerprint(rows: list) -> str:
    return launch_digest(json.dumps(rows, separators=(",", ":")).encode())


def fingerprints(actual: bytes, app: Path) -> tuple[str, str, str]:
    try:
        value = json.loads(actual)
        rows = _mounts(value["mounts"], True, app)
        ports = _ports(value["ports"], True, recorded=True)
        _debug(f"Recorded {len(ports)} previous Compose port bindings")
        return (_fingerprint(rows), _fingerprint([row for row in rows if row[2] != "/host/notifications"]),
                _encode_ports(ports))
    except (AttributeError, KeyError, RecursionError, TypeError) as error:
        raise ValueError("invalid previous Docker mounts or ports") from error


def mounts(data: bytes, app: Path, service: str, owner: str, txn: str, image: str, profile: str,
           actual: bytes | None = None, saved: tuple[str, str, str] | None = None) -> None:
    if TXN.fullmatch(txn) is None or IMAGE.fullmatch(image) is None:
        raise ValueError("invalid previous Compose image or transaction")
    try:
        config = json.loads(data)["services"][service]
        labels = config["labels"]
        if config["image"] != image or labels["org.shazzzbot.install"] != owner or labels[ROLLBACK] != txn \
                or CANDIDATE in labels \
                or any(config.get(key) for key in ("build", "volumes_from", "configs", "secrets")):
            raise ValueError("Compose rollback settings do not match the recorded launch")
        expected = _mounts(config.get("volumes", []), False, app)
        targets = {target for _, _, target, _ in expected}
        if service != "docker-proxy" and "/data" not in targets or service == "shazzzbot" \
                and "/config/config.toml" not in targets:
            raise ValueError("Compose rollback lacks an application mount")
        if service == "shazzzbot" and profile != "files":
            check_api_mounts(data, profile, generation=UPGRADE_TARGET in targets)
        if saved is not None and _fingerprint(expected) != saved[0] and (
                "/host/notifications" in targets or _fingerprint(expected) != saved[1]):
            raise ValueError("Compose rollback mounts differ from the previous container")
        ports = _ports(config.get("ports", []), False, recorded=True)
        if saved is not None:
            if ports != read_ports(saved[2]):
                _debug("Staged rollback port bindings differ from the launch record")
                raise ValueError("Compose rollback ports differ from the previous container")
            _debug(f"Verified {len(ports)} staged rollback port bindings")
        if actual is not None:
            restored = json.loads(actual)
            if (_mounts(restored["mounts"], True, app) != expected
                    or _ports(restored["ports"], True, recorded=True) != ports):
                raise ValueError("restored Compose mounts or ports differ from the recorded launch")
            _debug(f"Verified {len(ports)} restored rollback port bindings")
    except (AttributeError, KeyError, RecursionError, TypeError) as error:
        raise ValueError("invalid restored Compose configuration") from error


def _read_input() -> bytes:
    data = sys.stdin.buffer.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("Compose input exceeds its size limit")
    return data


def manage(action: str, path: Path, args: list[str]) -> None:
    if action == "compose-override":
        write_safe(path, override(*args))
    elif action == "compose-rollback-save":
        data = read_safe(Path(args[0]), private=True)
        if len(data) > LIMIT:
            raise ValueError("Compose rollback file exceeds its size limit")
        write_safe(path, data)
        print(launch_digest(data))
    elif action == "compose-rollback-check":
        if SHA.fullmatch(args[0]) is None or launch_digest(read_safe(path, private=True)) != args[0]:
            raise ValueError("Compose rollback file digest mismatch")
    elif action == "compose-mount-fingerprints":
        print(*fingerprints(_read_input(), path))
    elif action == "compose-mounts":
        prior = (args[5], args[6], args[7]) if args[5] else None
        actual = read_safe(Path(args[8]), private=True) if len(args) == 9 else None
        mounts(_read_input(), path, *args[:5], actual=actual, saved=prior)
