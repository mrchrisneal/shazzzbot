"""Settings from a TOML file. Secrets come only from the environment."""
import ipaddress
import logging
import math
import os
import re
import tomllib
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any, cast
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import forges as forge_config
from . import helperclient, migrate, schema, taskstyle, unraidapi, ups
from .relay import Relay
from .services import Service, validate

log = logging.getLogger(__name__)
SECTIONS = schema.SECTIONS
MODES = schema.MODES
DEFAULT_THRESHOLDS = schema.threshold_defaults()
# Attachment edits have shown shared-scope cooldowns; the body retry delay can exceed the header's delay.
# IMAGE_FLOOR is a per-process minimum; learned request budgets and observed retries can defer it further.
IMAGE_FLOOR = 75
MAX_IMAGE_SPACING = 600.0
# Flat Config attributes and where each lives in the TOML tables.
PATHS = {
    "vms_allow": ("vms", "allow"), "vms_states": ("vms", "states"),
    "events_enabled": ("events", "enabled"), "events_shown": ("events", "shown"),
    "events_notifications": ("events", "notifications"),
    "collectors_disabled": ("collectors", "disabled"), "collectors_log_levels": ("collectors", "log_levels"),
    "history_days": ("history", "days"), "title": ("system", "title"), "subtitle": ("system", "subtitle"),
    "host_source": ("host", "source"),
    "host_root": ("host", "root"), "emhttp": ("host", "emhttp"), "docker_proxy": ("host", "docker_proxy"),
    "unraid_api_url": ("unraid_api", "url"), "unraid_api_tls_name": ("unraid_api", "tls_name"),
    "unraid_api_tls_sha256": ("unraid_api", "tls_sha256"),
    "jellyfin_url": ("jellyfin", "url"), "ups": ("ups", "target"),
    "jellyfin_allow_http": ("jellyfin", "allow_http"), "speedtest_allow_http": ("speedtest", "allow_http"),
    "speedtest_url": ("speedtest", "url"), "speedtest_stale_hours": ("speedtest", "stale_hours"),
    "netdata_url": ("netdata", "url"), "netdata_ignore": ("netdata", "ignore"),
    "tasks_shown": ("tasks", "shown"), "tasks_ignore": ("tasks", "ignore"), "tasks_rename": ("tasks", "rename"),
    "service_columns": ("services", "columns"), "services_ignore": ("services", "ignore"),
    "public_host": ("services", "public_host"), "services": ("services", "checks"),
    "restart_allow": ("restarts", "allow"), "restart_groups": ("restarts", "groups"),
}


@dataclass
class Output:
    channel: int
    render: dict[str, str] = field(default_factory=lambda: schema.default("outputs", "render"))
    sections: list[str] | None = field(default_factory=lambda: schema.default("outputs", "sections"))
    image_every: int | None = schema.default("outputs", "image_every")
    edit_every: int | None = schema.default("outputs", "edit_every")


@dataclass(frozen=True)
class Preview:
    bind: str = schema.default("preview", "bind")
    port: int = schema.default("preview", "port")
    user: str = schema.default("preview", "user")
    password_hash: str = schema.default("preview", "password_hash")


def _preview(raw: object) -> Preview | None:
    if raw is None:
        return None
    schema.validate("preview", raw, "[preview]")
    values = cast(dict[str, Any], raw)
    p = Preview(**{k: v for k, v in values.items() if k != "enabled"})
    if bool(p.user) != bool(p.password_hash):
        raise SystemExit("preview.user and preview.password_hash go together; make the hash with "
                         "python -m shazzzbot.preview hash")
    return p if values.get("enabled", False) else None


@dataclass
class Config:
    token: str
    guild_id: int
    outputs: list[Output]
    config_format: int = schema.default("config", "config_format")
    audit_channel_id: int | None = schema.default("config", "audit_channel_id")
    commands_channel_id: int | None = schema.default("config", "commands_channel_id")
    cleanup_hours: int = schema.default("config", "cleanup_hours")
    blowup_user_id: int = schema.default("config", "blowup_user_id")
    interval: int = schema.default("config", "interval")
    edit_every: int = schema.default("config", "edit_every")
    image_every: int = schema.default("config", "image_every")
    log_level: str = schema.default("config", "log_level")
    debug_hours: int = schema.default("config", "debug_hours")
    vms_allow: list[str] = field(default_factory=lambda: schema.default("vms", "allow"))
    vms_states: list[str] = field(default_factory=lambda: schema.default("vms", "states"))
    events_enabled: bool = schema.default("events", "enabled")
    events_shown: int = schema.default("events", "shown")
    events_notifications: str = schema.default("events", "notifications")
    collectors_disabled: list[str] = field(default_factory=lambda: schema.default("collectors", "disabled"))
    collectors_log_levels: dict[str, str] = field(default_factory=lambda: schema.default("collectors", "log_levels"))
    burst_commands: int = schema.default("config", "burst_commands")
    burst_seconds: int = schema.default("config", "burst_seconds")
    history_days: int = schema.default("history", "days")
    title: str = schema.default("system", "title")
    subtitle: str = schema.default("system", "subtitle")
    host_source: str = schema.default("host", "source")
    host_root: str = schema.default("host", "root")
    emhttp: str = schema.default("host", "emhttp")
    docker_proxy: str | None = schema.default("host", "docker_proxy")
    unraid_api_url: str = schema.default("unraid_api", "url")
    unraid_api_tls_name: str = schema.default("unraid_api", "tls_name")
    unraid_api_tls_sha256: str = schema.default("unraid_api", "tls_sha256")
    state_file: str = schema.default("config", "state_file")
    timezone: str = schema.default("config", "timezone")
    green_ok: bool = schema.default("config", "green_ok")
    netdata_url: str = schema.default("netdata", "url")
    netdata_ignore: list[str] = field(default_factory=lambda: schema.default("netdata", "ignore"))
    jellyfin_url: str = schema.default("jellyfin", "url")
    jellyfin_allow_http: bool = schema.default("jellyfin", "allow_http")
    jellyfin_key: str = ""
    speedtest_url: str = schema.default("speedtest", "url")
    speedtest_allow_http: bool = schema.default("speedtest", "allow_http")
    speedtest_stale_hours: int = schema.default("speedtest", "stale_hours")
    speedtest_key: str = ""
    speedtest_run_key: str = ""
    ups: str = schema.default("ups", "target")
    forges: list[forge_config.Settings] = field(default_factory=lambda: schema.default("config", "forges"))
    helper: helperclient.Settings | None = field(default_factory=lambda: schema.default("config", "helper"))
    tasks_ignore: list[str] = field(default_factory=lambda: schema.default("tasks", "ignore"))
    tasks_rename: dict[str, str] = field(default_factory=lambda: schema.default("tasks", "rename"))
    tasks_shown: int = schema.default("tasks", "shown")
    tasks: taskstyle.Settings = field(default_factory=taskstyle.Settings)
    order: list[str] = field(default_factory=lambda: schema.default("config", "order"))
    render: dict[str, str] = field(default_factory=lambda: schema.default("config", "render"))
    thresholds: dict[str, tuple[float, float]] = field(default_factory=schema.threshold_defaults)
    perms: dict[str, dict[str, list[int]]] = field(default_factory=lambda: schema.default("config", "perms"))
    services: list[Service] = field(default_factory=list)
    services_ignore: list[str] = field(default_factory=lambda: schema.default("services", "ignore"))
    service_columns: list[str] = field(default_factory=lambda: schema.default("services", "columns"))
    restart_allow: list[str] = field(default_factory=lambda: schema.default("restarts", "allow"))
    restart_groups: dict[str, list[str]] = field(default_factory=lambda: schema.default("restarts", "groups"))
    public_host: str = schema.default("services", "public_host")
    relays: list[Relay] = field(default_factory=list)
    node_updates: dict[str, dict[str, str]] = field(default_factory=lambda: schema.default("config", "node_updates"))
    preview: Preview | None = field(default_factory=lambda: schema.default("config", "preview"))


# Path comes from the operator's config, not from a Discord user or the network. reviewed 2026-11
# bearer:disable python_lang_path_traversal
def read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (FileNotFoundError, IsADirectoryError):
        raise SystemExit(f"{path} is missing (Docker makes an empty folder in its place). Copy config.example.toml "
                         "to config.toml beside compose.yaml, delete any config.toml folder, and start again") from None


def load(path: str) -> Config:
    return loads(read(path), path)


def loads(text: str, path: str = "config.toml") -> Config:
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise SystemExit(f"{path}: {e}") from None
    raw, notes = migrate.config(raw)
    for note in notes:
        log.warning("%s: %s; edit config.toml to match", path, note)
    if "node_updates" in raw:
        raw["node_updates"] = migrate.update_keys(raw["node_updates"])
    token = os.environ.get("DISCORD_TOKEN", "")
    if not token:
        raise SystemExit("DISCORD_TOKEN is not set")
    renamed = raw.get("tasks", {}).get("rename", {}) if isinstance(raw.get("tasks"), dict) else {}
    if isinstance(renamed, dict) and (misplaced := {k for k, v in renamed.items()
                                                    if k in schema.names("tasks") and not isinstance(v, str)}):
        raise SystemExit(f"{sorted(misplaced)} sit under [tasks.rename]; move them above it, into [tasks]")
    schema.unknown("config", raw, path)
    missing = [key for key, spec in schema.SCHEMAS["config"].items() if spec.required and key not in raw]
    if missing:
        raise SystemExit(f"{path}: missing required setting(s) {missing}")
    for name in {table for table, _ in PATHS.values()}:
        if name in raw:
            schema.validate(name, raw[name], f"{path}: [{name}]")
    raw = flatten(raw)
    output_raw = raw.pop("outputs")
    th = _thresholds(raw.pop("thresholds", {}), path)
    cfg = Config(token=token, outputs=[], jellyfin_key=os.environ.get("JELLYFIN_KEY", "").strip(),
                 speedtest_key=os.environ.get("SPEEDTEST_KEY", "").strip(),
                 speedtest_run_key=os.environ.get("SPEEDTEST_RUN_KEY", "").strip(),
                 relays=_relays(), thresholds=th,
                 services=validate(raw.pop("services", [])), forges=forge_config.validate(raw.pop("forges", [])),
                 helper=helperclient.validate(raw.pop("helper", None)),
                 tasks=taskstyle.validate(raw.pop("tasks", {})), preview=_preview(raw.pop("preview", None)), **raw)
    schema.validate_field("config", "order", cfg.order, f"{path}: order")
    cfg.outputs = _outputs(output_raw, cfg, path)
    _check(cfg, path)
    cfg.services = [s for s in cfg.services if not any(fnmatchcase(s.name, g) for g in cfg.services_ignore)]
    return cfg


def flatten(raw: dict) -> dict:
    """raw with every PATHS leaf moved from its table to its flat name; [tasks] keeps the running-task keys."""
    out = {key: dict(value) if key in schema.SCHEMAS and isinstance(value, dict) else value
           for key, value in raw.items()}
    for attr, (table, key) in PATHS.items():  # services.checks is last of its table: it replaces it
        if key in out.get(table, {}):
            out[attr] = out[table].pop(key)
    empty = {table for table, _ in PATHS.values()} - {"tasks"}
    return {key: value for key, value in out.items() if not (key in empty and value == {})}


def nested(values: dict) -> dict:
    """The TOML layout of flat values: the inverse of flatten."""
    out = {key: value for key, value in values.items() if key not in PATHS}
    for attr, (table, key) in PATHS.items():
        if attr in values:
            out.setdefault(table, {})[key] = values[attr]
    return out


def model(c: Config) -> dict:
    """c in its TOML layout, without runtime-only fields."""
    return cast(dict, schema.model_values(nested(schema.model_values(c, root=False))))


def _thresholds(raw: object, path: str) -> dict[str, tuple[float, float]]:
    schema.validate("thresholds", raw, f"{path}: thresholds")
    values = schema.default("config", "thresholds")
    values.update(cast(dict[str, Any], raw))
    out = {}
    for name, value in values.items():
        if isinstance(value, (int, float)):
            out[name] = (float(value), math.inf)
        else:
            out[name] = (float(value[0]), float(value[1]))
    return out


def _outputs(raw: object, c: Config, path: str) -> list[Output]:
    if not isinstance(raw, list) or not raw:
        raise SystemExit(f"{path}: [[outputs]] must contain at least one channel block")
    out = []
    seen: set[int] = set()
    order = list(dict.fromkeys([*c.order, *SECTIONS]))
    for i, entry in enumerate(raw, 1):
        prefix = f"{path}: [[outputs]] entry {i}"
        if not isinstance(entry, dict):
            raise SystemExit(f"{prefix} must be a channel block")
        schema.validate("outputs", entry, prefix)
        channel = entry["channel"]
        if channel in seen:
            raise SystemExit(f"{prefix}: duplicate channel {channel}")
        seen.add(channel)
        render = entry.get("render", {})
        selected = entry.get("sections")
        periods = {name: entry.get(name, getattr(c, name)) for name in ("image_every", "edit_every")}
        out.append(Output(channel, dict(render), None if selected is None else [s for s in order if s in selected],
                          periods["image_every"], periods["edit_every"]))
    return out


RELAY_NAME = re.compile(r"RELAY(?:_([1-9][0-9]*))?")


def relay_pair(value: str, name: str = "RELAY") -> Relay:
    if not value.isascii() or any(ord(char) < 33 or ord(char) > 126 for char in value):
        raise SystemExit(f"{name} must be one ASCII pairing value without spaces or control characters")
    fields = value.split(",")
    if len(fields) != 3 or not all(fields):
        raise SystemExit(f"{name} needs exactly three nonempty comma-separated fields: URL,key,fingerprint")
    url, key, fp = fields
    return _relay_fields(url, key, fp, name)


def _relay_fields(url: str, key: str, fp: str, name: str, *, suffix: str | None = None) -> Relay:
    try:
        parts = urlsplit(url)
        if url != "https://" + parts.netloc or re.fullmatch(
                r"(?:\[[0-9a-fA-F:.]+\]|[A-Za-z0-9.-]+):[0-9]{1,5}", parts.netloc) is None:
            raise ValueError
        host, port = parts.hostname or "", parts.port
        if port is None or not 1 <= port <= 65535:
            raise ValueError
        if ":" in host or re.fullmatch(r"[0-9.]+", host):
            ipaddress.ip_address(host)
        elif len(host) > 253 or not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                                        for label in host.removesuffix(".").split(".")):
            raise ValueError
    except ValueError:
        if suffix is not None:
            raise SystemExit(f"RELAY_URL{suffix} must use an HTTPS host and valid port with no path, query, fragment "
                             "or credentials. Expose the relay at an HTTPS origin, then update the pairing and its "
                             "node_updates key if configured.") from None
        raise SystemExit(
            f"{name} URL must be HTTPS with a valid host and port 1-65535, without other URL parts") from None
    if re.fullmatch(r"[A-Za-z0-9_-]{32,}", key) is None:
        if suffix is not None:
            raise SystemExit(f"RELAY_KEY{suffix} needs at least 32 letters, digits, underscores or hyphens. "
                             "Configure a replacement key on the relay first, then update the bot pairing.")
        raise SystemExit(f"{name} key needs at least 32 letters, digits, underscores or hyphens")
    if re.fullmatch(r"[0-9a-fA-F]{64}", fp) is None:
        if suffix is not None:
            raise SystemExit(f"RELAY_FINGERPRINT{suffix} is invalid. "
                             "Copy the SHA-256 fingerprint from the relay setup output.")
        raise SystemExit(f"{name} fingerprint must be 64 hex digits")
    return Relay(url, key, fp.lower())


def _relays() -> list[Relay]:
    environ = dict(os.environ)
    legacy, notes = migrate.v1_relays(environ)
    names = []
    for name in dict.fromkeys((*environ, *legacy)):
        if name == "RELAY" or name.startswith("RELAY_") and name not in {
                "RELAY_ALLOW", "RELAY_BIND", "RELAY_DIR", "RELAY_KEYS"} and not migrate.V1_RELAY.fullmatch(name):
            match = RELAY_NAME.fullmatch(name)
            if match is None or match[1] == "1":
                raise SystemExit("Use RELAY or RELAY_N, with a decimal N >= 2 and no leading zeros")
            if name in legacy or environ[name]:
                suffix = match[1] or "1"
                names.append((len(suffix), suffix, name))
    relays = []
    for _, _, name in sorted(names):
        if name in legacy:
            suffix, url, key, fp = legacy[name]
            relays.append(_relay_fields(url, key, fp, name, suffix=suffix))
        else:
            relays.append(relay_pair(environ[name], name))
    for note in notes:
        log.warning("%s", note)
    return relays


def _check(c: Config, path: str) -> None:
    schema.validate("config", model(c), path)

    errors = []
    if c.guild_id in c.perms.get("admin", {}).get("roles", []):
        errors.append("perms.admin: everyone role is not allowed")
    try:
        for name in c.vms_allow:
            helperclient.target_name(name)
    except ValueError:
        errors.append("vms.allow needs valid exact VM names, with no leading minus, controls or slash")
    try:
        ZoneInfo(c.timezone)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        errors.append(f"timezone must be a name like \"America/Los_Angeles\", got {c.timezone!r}")
    if c.jellyfin_url and not c.jellyfin_key:
        errors.append("jellyfin.url needs JELLYFIN_KEY in .env (Jellyfin Dashboard, API Keys)")
    if c.speedtest_url and not c.speedtest_key:
        errors.append("speedtest.url needs SPEEDTEST_KEY in .env (Speedtest Tracker, API Tokens)")
    if c.speedtest_run_key and not c.speedtest_url:
        errors.append("SPEEDTEST_RUN_KEY needs a nonempty [speedtest] url")
    if c.unraid_api_url:
        try:
            unraidapi.settings(c.unraid_api_url, c.unraid_api_tls_name, c.unraid_api_tls_sha256)
        except ValueError as error:
            errors.append(str(error))
    elif c.host_source == "api":
        errors.append("host.source = api needs unraid_api.url")
    elif c.unraid_api_tls_name or c.unraid_api_tls_sha256:
        errors.append("Unraid API TLS overrides need unraid_api.url")
    for name, url, allowed in (("jellyfin", c.jellyfin_url, c.jellyfin_allow_http),
                               ("speedtest", c.speedtest_url, c.speedtest_allow_http)):
        if not url:
            continue
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError
        except ValueError:
            errors.append("Set jellyfin.url to an absolute HTTPS URL, or remove it to disable Jellyfin checks."
                          if name == "jellyfin" else f"{name}.url must be an absolute HTTP or HTTPS URL")
        else:
            if parsed.scheme == "http" and not allowed:
                errors.append("jellyfin.url uses HTTP. Set it to an HTTPS URL, or set allow_http = true under "
                              "[jellyfin] to send the key over HTTP." if name == "jellyfin" else
                              f"{name}.url needs HTTPS or an explicit allow_http = true")
    try:
        if c.ups != "":
            ups.target(c.ups)
    except ValueError:
        errors.append("ups.target must be name@host[:port], with a port from 1 to 65535; IPv6 hosts need brackets")
    if c.public_host and not c.relays:
        errors.append("services.public_host needs a relay: set RELAY in .env")
    if errors:
        raise SystemExit(f"{path}:\n  " + "\n  ".join(errors))
    _node_updates(c, path)


def _node_updates(c: Config, path: str) -> None:
    allowed = {"bot", "helper", *(r.url for r in c.relays)}
    if not isinstance(c.node_updates, dict) or set(c.node_updates) - allowed:
        raise SystemExit(f"{path}: node_updates keys must be bot, helper, or a configured relay URL")
    for key, entry in c.node_updates.items():
        prefix = f"{path}: node_updates.{key}"
        schema.validate("node_update", entry, prefix)
        command = entry["command"]
        if "```" in command or any(
                ord(ch) < 32 or ord(ch) > 126 for ch in command):
            raise SystemExit(f"{prefix}: command must be one ASCII line without code fences")
