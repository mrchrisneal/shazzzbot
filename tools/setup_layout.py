from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import tomllib
from pathlib import Path

from shazzzbot.helper import formats
from tools.setup_config import bot_source, dotenv
from tools.setup_files import read_safe, write_safe

NOTIFY_SOURCE = "${NOTIFY_DIR:-/tmp/notifications}"
NOTIFY_BIND = """      - type: bind
        source: {}
        target: /host/notifications
        read_only: true
        bind:
          create_host_path: false
"""
HOST_BINDS = """      - /proc:/host/proc:ro
      - /sys:/host/sys:ro
      - ${EMHTTP_DIR:-/var/local/emhttp}:/host/emhttp:ro
"""
HELPER_BIND = """      - type: bind
        source: ${HELPER_SOCKET_DIR:?set the helper work socket directory}
        target: /run/shazzzbot-helper
        read_only: true
        bind:
          create_host_path: true
"""
UPGRADE_TARGET = "/run/shazzzbot-upgrade"
LEGACY_DATA_BIND = "      - ./data:/data\n"
GENERATION_ENV = '      SHAZZZBOT_DATA_GENERATION: ""\n'


def literal_bind(source: str, target: str, *, readonly: bool = False) -> str:
    line = "        read_only: true\n" if readonly else ""
    return (f"      - type: bind\n        source: {source}\n        target: {target}\n"
            f"{line}        bind:\n          create_host_path: false\n")


def generation_name(app: Path, data: Path) -> str:
    if data == app / "data":
        return ""
    from tools.setup_journal import TXN

    if data.name != "data" or data.parent.parent != app \
            or not data.parent.name.startswith("data.") or TXN.fullmatch(data.parent.name[5:]) is None:
        raise ValueError("data bind is outside its installation generations")
    return data.parent.name


def render_data_bind(text: str, app: Path, data: Path) -> str:
    generation = generation_name(app, data)
    template = literal_bind("./data", "/data")
    if text.count(template) != 1:
        template = LEGACY_DATA_BIND
    if text.count(template) != 1:
        raise ValueError("Compose template is missing its unique data bind")
    binds = literal_bind(json.dumps(str(data)).replace("$", "$$"), "/data")
    if generation:
        root = json.dumps(str(data.parent)).replace("$", "$$")
        binds += literal_bind(root, UPGRADE_TARGET, readonly=True)
    if text.count(GENERATION_ENV) != 1:
        if GENERATION_ENV.strip().split(":", 1)[0] in text:
            raise ValueError("invalid Compose template data generation setting")
        role = re.search(r"^      SHAZZZBOT_ROLE: (?:bot|relay)\n", text, flags=re.MULTILINE)
        if role is None:
            raise ValueError("Compose template has no application role")
        text = text[:role.end()] + GENERATION_ENV + text[role.end():]
    return text.replace(template, binds, 1).replace(
        GENERATION_ENV, f"      SHAZZZBOT_DATA_GENERATION: {json.dumps(generation)}\n", 1)


def restore_data_binds(text: str, binds: dict[str, str]) -> str:
    for target, path in binds.items():
        destination = re.escape(target)
        source = json.dumps(path).replace("$", "$$")
        long = (r"^      - type: bind\n        source: [^\n]+\n        target: " + destination
                + r"\n(?:        read_only: true\n)?        bind:\n          create_host_path: false\n")
        short = r"^      - [^\n:]+:" + destination + r"(?::ro)?\n"
        replacement = literal_bind(source, target, readonly=target != "/data")
        text, count = re.subn(long + "|" + short, lambda _, bind=replacement: bind, text, flags=re.MULTILINE)
        if count != 1:
            raise ValueError("previous Compose file lacks its recorded " + target + " bind")
    return text


def bot_mounts(path: Path) -> str:
    text = read_safe(path, private=True).decode()
    if bot_source(text) == "files":
        return "files"
    helper = tomllib.loads(text).get("helper")
    if helper is None:
        return "api"
    if not isinstance(helper, dict):
        raise TypeError("invalid helper table in the bot config")
    return "api-helper"


def project(role: str) -> str:
    if role not in {"bot", "relay"}:
        raise ValueError("invalid runtime role")
    return "shazzzbot" if role == "bot" else "shazzzbot_relay"


def image_repository(identifier: str) -> str:
    return "shazzzbot-" + hashlib.sha256(identifier.encode()).hexdigest()[:16]


def context() -> dict:
    identifier = os.environ.get("SHAZZZBOT_INSTALL_ID", "")
    role = os.environ.get("SHAZZZBOT_INSTALL_ROLE", "")
    if re.fullmatch(r"[0-9a-f]{32}", identifier) is None:
        raise ValueError("invalid install id")
    repository = image_repository(identifier)
    return {"install_id": identifier, "project": project(role), "role": role,
            "dev_image": repository + ":dev", "prev_image": repository + ":prev"}


def state(app: Path) -> str:
    try:
        value = formats.load(json.loads(read_safe(app / ".setup-state", private=True)), "deployment state", 1)
    except FileNotFoundError:
        return ""
    return " ".join(state_values(value))


def state_values(value: dict) -> tuple[str, str, str]:
    if set(value) != {"format", "method", "role", "ref"} \
            or value.get("method") not in {"compose-build", "compose-image", "docker-run", "bot-only"} \
            or value.get("role") not in {"bot", "relay"} \
            or value["role"] == "relay" and value["method"] == "bot-only" \
            or not isinstance(value.get("ref"), str) \
            or re.fullmatch(r"(?:v[0-9]+\.[0-9]+\.[0-9]+|[0-9a-f]{40})", value["ref"]) is None:
        raise ValueError("invalid deployment state")
    return value["method"], value["role"], value["ref"]


def state_data(method: str, role: str, ref: str) -> bytes:
    value = formats.dump({"method": method, "role": role, "ref": ref}, 1)
    state_values(value)
    return json.dumps(value).encode()


def normalize_environment(root: Path, folder: Path, role: str) -> None:
    from shazzzbot.helper.footprint import WORK

    if role != "bot":
        return
    try:
        env = dotenv(read_safe(folder / ".env", private=True).decode())
    except FileNotFoundError:
        return
    env["HELPER_SOCKET_DIR"] = str(WORK / "socket")
    write_safe(folder / ".env", "".join(f"{key}={json.dumps(item, ensure_ascii=False)}\n"
                                       for key, item in env.items()).encode())


def compose(text: str, value: dict) -> str:
    lines, section = [], ""
    for line in text.splitlines():
        if line and not line.startswith((" ", "#")):
            section = line.split(":", 1)[0]
        if line == "    build: .":
            continue
        if line == "    image: shazzzbot:dev":
            line = "    image: " + value["dev_image"]
        if section == "networks":
            if line.startswith("    name:"):
                line = "    name: " + json.dumps(value["project"] + "_default")
            if "org.shazzzbot.install:" in line:
                line = "    labels: " + json.dumps({"org.shazzzbot.install": value["install_id"]})
        lines.append(line)
    return "\n".join(lines) + "\n"


def notify_dir(app: Path) -> str:
    try:
        env = dotenv(read_safe(app / ".env", private=True).decode())
    except FileNotFoundError:
        env = {}
    return (env.get("NOTIFY_DIR") or "/tmp/notifications").rstrip("/") or "/"


def real_folder(path: object) -> bool:
    if isinstance(path, str) and os.path.isabs(path) and not {".", ".."} & set(path.split("/")) \
            and os.path.isdir(path) and not os.path.islink(path):
        return True
    print(time.strftime("[%H:%M:%S]"), f"notifications folder {path!r} is not a real folder; "
          "starting without Unraid notifications", file=sys.stderr)
    return False


def notify_bind(app: Path) -> tuple[str, bool]:
    path = notify_dir(app)
    return NOTIFY_BIND.format(json.dumps(path).replace("$", "$$")), real_folder(path)


def _restored_notify(root: Path, match: re.Match[str]) -> str:
    source = match.group(1)
    if source == NOTIFY_SOURCE:
        bind, present = notify_bind(root)
        return bind if present else ""
    try:
        path = json.loads(source.replace("$$", "$"))
    except json.JSONDecodeError:
        return match.group(0)
    return match.group(0) if real_folder(path) else ""


def render_compose(text: str, value: dict, app: Path, data: Path | None = None) -> str:
    if value["role"] == "relay":
        return compose(render_data_bind(text, app, data or app / "data"), value)
    profile = bot_mounts(app / "config.toml")
    prefix, bot_header, services = text.partition("  shazzzbot:\n")
    bot, proxy_header, suffix = services.partition("  docker-proxy:\n")
    if not bot_header or not proxy_header:
        raise ValueError("Compose template is missing the bot or proxy service")
    notify = tuple(f"      # {edge} NOTIFY MOUNT\n" for edge in ("BEGIN", "END"))
    unmarked = NOTIFY_BIND.format(NOTIFY_SOURCE)
    notify_block = notify[0] + unmarked + notify[1]
    if not any(marker in text for marker in notify) and bot.count(unmarked) == 1:
        bot = bot.replace(unmarked, notify_block)
    elif any(text.count(marker) != 1 for marker in notify) or notify_block not in bot:
        raise ValueError("invalid Compose template block: NOTIFY MOUNT")
    data_anchor = literal_bind("./data", "/data") if literal_bind("./data", "/data") in bot else LEGACY_DATA_BIND
    for anchor, label, body, keep in (
        ("    volumes:\n", "FILE HOST MOUNTS", HOST_BINDS + notify_block, False),
        (data_anchor, "HELPER SOCKET MOUNT", HELPER_BIND, profile != "api"),
    ):
        begin, end = (f"      # {edge} {label}\n" for edge in ("BEGIN", "END"))
        block = begin + body + end
        if profile == "files":
            bot = bot.replace(begin, "").replace(end, "")
            if anchor + body not in bot:
                raise ValueError(f"invalid Compose template block: {label}")
            continue
        if text.count(begin) != 1 or text.count(end) != 1 or anchor + block not in bot:
            raise ValueError(f"invalid Compose template block: {label}")
        bot = bot.replace(block, body if keep else "")
    if profile == "files":
        bind, present = notify_bind(app)
        bot = bot.replace(notify_block, bind if present else "", 1)
    if profile == "api":
        bot = bot.replace('    group_add: ["${HELPER_GID:-10001}"]\n', "", 1)
    rendered = prefix + bot_header + bot + proxy_header + suffix
    if profile != "files" and ("/host/" in rendered
                               or rendered.count("/run/shazzzbot-helper") != (profile == "api-helper")):
        raise ValueError("Compose template contains an unexpected host bind")
    return compose(render_data_bind(rendered, app, data or app / "data"), value)


def check_api_mounts(data: bytes, profile: str, *, generation: bool = False) -> None:
    try:
        if len(data) > 1024 * 1024 or profile not in {"api", "api-helper"}:
            raise ValueError
        service = json.loads(data)["services"]["shazzzbot"]
        if service.get("volumes_from") or service.get("configs") or service.get("secrets"):
            raise ValueError
        volumes = service["volumes"]
        actual = sorted((v["target"], v["type"], v.get("read_only", False)) for v in volumes)
        expected = [("/config/config.toml", "bind", True), ("/data", "bind", False)]
        if profile == "api-helper":
            expected.append(("/run/shazzzbot-helper", "bind", True))
        if generation:
            expected.append((UPGRADE_TARGET, "bind", True))
        if actual == expected and all(type(v.get("read_only", False)) is bool for v in volumes):
            return
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    raise ValueError("restored API Compose mounts do not match the required profile")


def rollback_compose(root: Path, file: Path, image: str, proxy: str = "", *, txn: str = "",
                     ports: dict[str, list[tuple[str, str, int, str]]] | None = None) -> None:
    value = context()
    app = "shazzzbot" if value["role"] == "bot" else "relay"
    pins = {name: pin for name, pin in ((app, image), ("docker-proxy", proxy if value["role"] == "bot" else ""))
            if pin}
    text = pin_rollback_images(read_safe(file).decode(), pins, app, txn=txn, ports=ports)
    if value["role"] == "bot":
        head, tail = NOTIFY_BIND.split("{}")
        text = re.sub(re.escape(head) + r"([^\n]+)" + re.escape(tail), lambda m: _restored_notify(root, m), text)
    write_safe(file, text.encode())


def _pin_service_ports(body: str, bindings: list[tuple[str, str, int, str]]) -> str:
    headers = list(re.finditer(r"""^    (?:ports|'ports'|"ports")[ \t]*:(.*)$""", body, re.MULTILINE))
    if len(headers) > 1 or headers and headers[0][1].partition("#")[0].strip() not in {"", "[]"}:
        raise ValueError("unsupported previous Compose ports block")
    replacement = ""
    if bindings:
        rows = [{"target": target, "published": published, "protocol": protocol,
                 **({"host_ip": host} if host else {})} for host, published, target, protocol in bindings]
        replacement = "    ports:\n" + "".join(f"      - {json.dumps(row)}\n" for row in rows)
    if not headers:
        return replacement + body
    header = headers[0]
    tail = body[header.end() + 1:]
    children = re.match(r"(?: {6}[^\n]*\n| {4}-[^\n]*\n|[ \t]*\n)*", tail)
    assert children is not None
    return body[:header.start()] + replacement + tail[children.end():]


def _pin_rollback_ports(text: str, ports: dict[str, list[tuple[str, str, int, str]]]) -> str:
    for slot, bindings in ports.items():
        pattern = rf"(^  {re.escape(slot)}:[ \t]*\n)((?:^(?: {{4}}.*| *#.*|[ \t]*)\n)*)"
        text, count = re.subn(pattern, lambda m, rows=bindings: m[1] + _pin_service_ports(m[2], rows), text,
                              flags=re.MULTILINE)
        if count != 1:
            raise ValueError("rollback template has no unique service for the recorded ports")
        if os.environ.get("SHAZZZBOT_SETUP_DEBUG") == "1":
            print(f"DEBUG: Pinned {len(bindings)} rollback port bindings for {slot}", file=sys.stderr)
    return text


def pin_rollback_images(text: str, pins: dict[str, str], app: str, *, txn: str = "",
                        ports: dict[str, list[tuple[str, str, int, str]]] | None = None) -> str:
    if not pins or any(re.fullmatch(r"sha256:[0-9a-f]{64}", pin) is None for pin in pins.values()):
        raise ValueError("invalid rollback image")
    if txn:
        from tools.setup_journal import TXN

        if TXN.fullmatch(txn) is None:
            raise ValueError("invalid rollback transaction")
    inside, changed, lines = "", set(), []
    for line in text.splitlines():
        if line.startswith("  ") and not line.startswith("   "):
            inside = line.strip().removesuffix(":") if line.endswith(":") else ""
        if inside in pins and line.startswith("    image:"):
            line = "    image: " + pins[inside]
            changed.add(inside)
        if txn and inside in pins and line.startswith("    labels: {"):
            line = line[:-1] + f', org.shazzzbot.rollback: "{txn}"' + "}"
        if inside == app and app in pins and line.startswith("    build:"):
            continue
        lines.append(line)
    if changed != set(pins):
        raise ValueError("rollback template has no image for " + ", ".join(sorted(set(pins) - changed)))
    rendered = "\n".join(lines) + "\n"
    if ports is None:
        return rendered
    if ports.keys() != pins.keys():
        raise ValueError("rollback port slots differ from the recorded images")
    return _pin_rollback_ports(rendered, ports)
