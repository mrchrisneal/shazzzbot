"""Guided configuration, schema checks, and confirmed config updates for setup.sh."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import sys
import tempfile
import tomllib
import warnings
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

sys.path.insert(0, os.environ.get("SHAZZZBOT_APP", "/app"))
from shazzzbot.helper.constants import REPO

if TYPE_CHECKING:
    from shazzzbot.config import Config

SNOWFLAKE = re.compile(r"[0-9]{17,20}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{20,}")
NAME = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?|[0-9a-fA-F:]+")
API_KEY = "UNRAID_API_KEY"


APPS = "https://discord.com/developers/applications"
INVITE = "https://discord.com/oauth2/authorize?client_id={}&scope=bot+applications.commands&permissions=125952"
ICON_URL = f"https://raw.githubusercontent.com/{REPO}/main/assets/icon.png"
COPY_ID = ("Turn on User Settings > Advanced > Developer Mode in Discord, then right-click the server or channel "
           "and click Copy ID.")


def say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


class Missing(Exception):
    pass


class Wizard:
    def __init__(self, prompt: bool) -> None:
        self.prompt = prompt

    def ask(self, env: str, question: str, check: Callable[[str], str | None], *, required: bool = True,
            secret: bool = False, default: str = "") -> str:
        value = os.environ.get(env, "").strip()
        if value:
            if (error := check(value)) is not None:
                raise SystemExit(f"{env}: {error}")
            return value
        if not self.prompt:
            if required and not default:
                raise Missing(env)
            return default
        for _ in range(3):
            error = None
            label = f"{question} [{default}]: " if default else f"{question}: "
            answer = (getpass.getpass(label) if secret and sys.stdin.isatty() else input_line(label)).strip() or default
            if not answer and not required:
                return ""
            if answer and (error := check(answer)) is None:
                return answer
            print(f"  {error or 'a value is needed'}", file=sys.stderr)
        raise SystemExit(f"no valid answer for: {question}")

    def yes(self, question: str, default: bool = False) -> bool:
        if not self.prompt:
            return False
        answer = input_line(f"{question} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
        return answer in {"y", "yes"} or (default and not answer)


def input_line(label: str) -> str:
    print(label, end="", file=sys.stderr, flush=True)
    # One byte at a time: setup.sh reads the same stdin after this process ends, so nothing past the line is taken.
    data = b""
    while not data.endswith(b"\n") and (byte := os.read(0, 1)):
        data += byte
    if not data:
        raise SystemExit("no input")
    return data.decode(errors="replace")


def pattern(regex: re.Pattern[str], message: str) -> Callable[[str], str | None]:
    return lambda v: None if regex.fullmatch(v) else message


def validator(fn: Callable[[], object]) -> str | None:
    try:
        fn()
    except (SystemExit, ValueError, TypeError) as e:
        return str(e) or type(e).__name__
    return None


def timezone(value: str) -> str | None:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        ZoneInfo(value)
    except (ValueError, ZoneInfoNotFoundError):
        return 'use a name like "America/Los_Angeles"'
    return None


def set_line(lines: list[str], prefix: str, new: str, section: str = "") -> None:
    start = lines.index(section) + 1 if section in lines else 0 if not section else len(lines)
    for i in range(start, len(lines)):
        if section and lines[i].startswith("["):
            break
        if lines[i].startswith(prefix):
            lines[i] = new
            return
    raise SystemExit(f"example file has no line starting with {prefix!r}" + (f" in {section}" if section else ""))


def activate_helper(lines: list[str]) -> None:
    set_line(lines, "# [helper]", "[helper]")
    set_line(lines, "# socket = ", 'socket = "/run/shazzzbot-helper/helper.sock"')
    set_line(lines, "# key_env = ", 'key_env = "SHAZZZBOT_HELPER_KEY"')


def toml_block(table: str, entry: dict[str, object]) -> str:
    return f"\n[[{table}]]\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in entry.items())


def services(w: Wizard) -> list[dict[str, object]]:
    from shazzzbot import services as checks
    out: list[dict[str, object]] = []
    while w.yes("Add a service check?"):
        entry: dict[str, object] = {"name": w.ask("", "  Name", lambda v: None)}
        container = w.ask("", "  Container name (empty for none)", lambda v: None, required=False)
        if container:
            entry["container"] = container
        url = w.ask("", "  Local URL, or empty for a TCP target", lambda v: None, required=False)
        if url:
            entry["url"] = url
        elif tcp := w.ask("", "  TCP target host:port (empty for none)", lambda v: None, required=False):
            entry["tcp"] = tcp
        if (error := validator(partial(checks.validate, [dict(entry)]))) is not None:
            print(f"  skipped: {error}", file=sys.stderr)
            continue
        out.append(entry)
    return out


def forges(w: Wizard, secrets: dict[str, str]) -> list[dict[str, object]]:
    from shazzzbot import forges as forge_config
    out: list[dict[str, object]] = []
    while len(out) < 3 and w.yes("Add a forge (Forgejo or GitHub)?"):
        kind = w.ask("", "  Type: forgejo or github", lambda v: None if v in {"forgejo", "github"} else
                     "type forgejo or github")
        entry: dict[str, object] = {"type": kind}
        if kind == "forgejo":
            url = w.ask("", "  Server URL, without /api/v1", lambda v: None)
            entry["url"] = url
            if url.lstrip().lower().startswith("http:"):
                if not w.yes("Send the forge token over unencrypted HTTP?"):
                    say("  Forge skipped: HTTPS is required unless you allow HTTP.")
                    continue
                entry["allow_http"] = True
        env = f"{kind.upper()}_TOKEN" + (f"_{len(out) + 1}" if len(out) else "")
        entry["token_env"] = env
        token = w.ask("", "  Access token (input is hidden)", lambda v: None, secret=True)
        entry["repos"] = [r.strip() for r in w.ask("", "  Repositories, owner/name, separated by commas",
                                                   lambda v: None).split(",") if r.strip()]
        os.environ[env] = token
        if (error := validator(partial(forge_config.validate, [dict(entry)]))) is not None:
            print(f"  skipped: {error}", file=sys.stderr)
            continue
        secrets[env] = token
        out.append(entry)
    return out


def relay(w: Wizard, env: list[str]) -> None:
    from shazzzbot import config

    def check(value: str) -> str | None:
        return validator(partial(config.relay_pair, value.removeprefix("RELAY="), "SHAZZZBOT_RELAY"))

    value = w.ask("SHAZZZBOT_RELAY", "Relay pairing line from setup (empty for none; input is hidden)",
                  check, required=False, secret=True).removeprefix("RELAY=")
    if not value:
        return
    parsed = config.relay_pair(value, "SHAZZZBOT_RELAY")
    value = f"{parsed.url},{parsed.key},{parsed.fingerprint}"
    os.environ["RELAY"] = value
    set_line(env, "# RELAY=", f"RELAY={value}")


def lookup(token: str, argv: list[str]) -> list[dict[str, str]] | None:
    import asyncio

    import aiohttp

    from shazzzbot import discover
    try:
        return asyncio.run(discover.run(argv, token))
    except (discover.DiscoverError, aiohttp.ClientError, OSError) as e:
        say(f"  cannot ask Discord: {str(e) or type(e).__name__}")
        return None


def menu(title: str, rows: list[dict[str, str]], *, many: bool = False,
         optional: bool = False, manual: bool = True) -> list[str] | None:
    say(title)
    for i, row in enumerate(rows, 1):
        say(f"  {i}) {row['category'] + ' / ' if row.get('category') else ''}{row['name']}")
    extra = (", m to type an id" if manual else "") + (", or empty for none" if optional else "")
    for _ in range(3):
        answer = input_line(f"Choose {'numbers separated by commas' if many else 'a number'}{extra}: ").strip()
        if not answer and optional:
            return []
        if manual and answer.lower() == "m":
            return None
        picks = [p.strip() for p in answer.split(",")] if many else [answer]
        if picks and all(p.isdigit() and 1 <= int(p) <= len(rows) for p in picks):
            return [rows[int(p) - 1]["id"] for p in dict.fromkeys(picks)]
        say("  not a choice")
    raise SystemExit("no valid choice")


def pick_guild(w: Wizard, token: str, app_id: str) -> str:
    snowflake = pattern(SNOWFLAKE, "a Discord id has 17 to 20 digits")
    while w.prompt and not os.environ.get("SHAZZZBOT_GUILD_ID") and token:
        rows = lookup(token, ["guilds"])
        if rows is None:
            break
        if rows:
            picked = menu("Servers the bot is in:", rows)
            if picked:
                return picked[0]
            break
        say("The bot is in no server yet." + (f" Invite it: {INVITE.format(app_id)}" if app_id else ""))
        answer = input_line("r to recheck, m to type an id, or c to cancel: ").strip().lower()
        if answer == "c":
            raise SystemExit("setup cancelled")
        if answer == "m":
            break
    if w.prompt and not os.environ.get("SHAZZZBOT_GUILD_ID"):
        say(COPY_ID)
    return w.ask("SHAZZZBOT_GUILD_ID", "Server (guild) id", snowflake)


def pick_channels(w: Wizard, token: str, guild: str) -> tuple[list[str], str, str]:
    snowflake = pattern(SNOWFLAKE, "a Discord id has 17 to 20 digits")

    def ids(value: str) -> str | None:
        parts = [p.strip() for p in value.split(",")]
        return None if all(SNOWFLAKE.fullmatch(p) for p in parts) else "Discord ids have 17 to 20 digits"

    rows = None
    if w.prompt and token and not os.environ.get("SHAZZZBOT_STATUS_CHANNEL_ID"):
        rows = lookup(token, ["channels", guild])
    if rows:
        status = menu("Text channels:", rows, many=True)
        commands = menu("Commands channel (slash commands also answer here):", rows, optional=True) \
            if status is not None else None
        audit = menu("Audit channel (a private channel for the change log):", rows, optional=True) \
            if commands is not None else None
        if status is not None and commands is not None and audit is not None:
            return status, (commands or [""])[0], (audit or [""])[0]
    if w.prompt and not os.environ.get("SHAZZZBOT_STATUS_CHANNEL_ID"):
        say(COPY_ID)
    status_ids = w.ask("SHAZZZBOT_STATUS_CHANNEL_ID", "Status channel id (more than one: separate with commas)", ids)
    commands_id = w.ask("SHAZZZBOT_COMMANDS_CHANNEL_ID", "Commands channel id (empty for none)", snowflake,
                        required=False)
    audit_id = w.ask("SHAZZZBOT_AUDIT_CHANNEL_ID", "Audit channel id (empty for none)", snowflake, required=False)
    return [p.strip() for p in status_ids.split(",")], commands_id, audit_id


def set_icon(w: Wizard, token: str, app_id: str) -> None:
    if not (os.environ.get("SHAZZZBOT_SET_ICON") == "1" or w.yes("Set the shazzzbot icon on the app and bot?", False)):
        return
    icon = os.path.join(os.environ.get("SHAZZZBOT_APP", "/app"), "assets", "icon.png")
    rows = lookup(token, ["icon", icon]) or []
    for row in rows:
        say(f"  icon for the {row['target']}: {row['result']}")
    if any(row["result"] != "ok" for row in rows) or not rows:
        say(f"  Upload it by hand: download {ICON_URL}" + (f" and add it on {APPS}/{app_id}/information"
                                                          if app_id else ""))


def api_mode() -> bool:
    from shazzzbot import schema

    return "api" in schema.HOST_SOURCES


def refuse_api() -> None:
    if not api_mode():
        raise SystemExit('host.source "api" is not available in this release')


def unraid_api(w: Wizard, cfg: list[str]) -> str:
    if not api_mode() or not w.prompt or not sys.stdin.isatty():
        return ""
    from shazzzbot import unraidapi

    mode = w.ask("", "Unraid host source (files or api)",
                 pattern(re.compile(r"files|api"), "choose files or api"), default="files")
    if mode == "files":
        return ""
    url = w.ask("", "Unraid HTTPS origin", lambda value: validator(lambda: unraidapi.settings(value)))
    override = w.ask("", "TLS verification (system, name, or pin)",
                     pattern(re.compile(r"system|name|pin"), "choose system, name, or pin"), default="system")
    fields = {"url": url}
    if override == "name":
        fields["tls_name"] = w.ask("", "TLS certificate name",
                                   lambda value: validator(lambda: unraidapi.settings(url, tls_name=value)))
    if override == "pin":
        fields["tls_sha256"] = w.ask("", "TLS certificate SHA-256",
                                     lambda value: validator(lambda: unraidapi.settings(url, tls_sha256=value)))
    set_line(cfg, "source = ", 'source = "api"', "[host]")
    return "\n[unraid_api]\n" + "".join(f"{key} = {json.dumps(value)}\n" for key, value in fields.items())


def bot(w: Wizard, examples: Path, create: set[str], bot_only: bool) -> dict[str, str]:
    from shazzzbot import config
    files: dict[str, str] = {}
    env = (examples / ".env.example").read_text().splitlines()
    secrets: dict[str, str] = {}
    snowflake = pattern(SNOWFLAKE, "a Discord id has 17 to 20 digits")
    token = os.environ.get("DISCORD_TOKEN", "")
    if w.prompt and not os.environ.get("SHAZZZBOT_APP_ID"):
        say(f"Create the Discord application: open {APPS} and click New Application.")
    app_id = w.ask("SHAZZZBOT_APP_ID", "Application ID, from the General Information page", snowflake,
                   required=False)
    if app_id:
        say(f"General Information: {APPS}/{app_id}/information")
        say(f"Bot page, where Reset Token shows the token: {APPS}/{app_id}/bot")
        say("Leave all three privileged intents off: the bot needs none of them.")
    if ".env" in create:
        token = w.ask("SHAZZZBOT_DISCORD_TOKEN", "Bot token (input is hidden)",
                      pattern(TOKEN, "a bot token has three parts with dots between them"), secret=True)
        set_line(env, "DISCORD_TOKEN=", f"DISCORD_TOKEN={token}")
        if key := os.environ.get("SHAZZZBOT_HELPER_KEY", ""):
            set_line(env, "# SHAZZZBOT_HELPER_KEY=", f"SHAZZZBOT_HELPER_KEY={key}")
        if socket_dir := os.environ.get("SHAZZZBOT_HELPER_SOCKET_DIR", ""):
            set_line(env, "HELPER_SOCKET_DIR=", f"HELPER_SOCKET_DIR={socket_dir}")
        relay(w, env)
    if app_id:
        say(f"Invite the bot to your server: {INVITE.format(app_id)}")
    if token:
        set_icon(w, token, app_id)
    if "config.toml" in create:
        cfg = (examples / "config.example.toml").read_text().splitlines()
        guild = pick_guild(w, token, app_id)
        status, commands, audit = pick_channels(w, token, guild)
        if len(set(status)) != len(status) or audit and audit in status:
            raise SystemExit("each status channel and the audit channel must be different")
        for channel in [*status, commands, audit]:
            if channel:
                say(f"  check: https://discord.com/channels/{guild}/{channel}")
        sys.path.append(str(Path(__file__).resolve().parent))
        import setup_steps
        detected = setup_steps.run(sys.modules[__name__], w, cfg, env, create, token, guild)
        set_line(cfg, "guild_id = ", f"guild_id = {guild}")
        set_line(cfg, "audit_channel_id = ", f"audit_channel_id = {audit or 0}")
        set_line(cfg, "commands_channel_id = ", f"commands_channel_id = {commands or 0}")
        set_line(cfg, "channel = ", f"channel = {status[0]}")
        if bot_only:
            set_line(cfg, "docker_proxy = ", "# docker_proxy = \"http://docker-proxy:2375\"")
        if os.environ.get("SHAZZZBOT_HELPER_KEY"):
            activate_helper(cfg)
        host_api = unraid_api(w, cfg)
        text = "\n".join(cfg) + "\n" + host_api
        text += "".join(toml_block("outputs", {"channel": int(c)}) for c in status[1:])
        text += "".join(toml_block("services.checks", s) for s in [*detected, *services(w)])
        if ".env" in create:
            text += "".join(toml_block("forges", f) for f in forges(w, secrets))
        elif w.prompt:
            say("Add forges after repair: put their token environment variables in the existing .env first.")
        env.extend(f"{name}={value}" for name, value in secrets.items())
        os.environ["DISCORD_TOKEN"] = token or "unset"
        for line in env:
            name, sep, value = line.partition("=")
            if sep and not name.startswith("#") and value:
                os.environ.setdefault(name, value)
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
            f.write(text)
        try:
            config.load(f.name)
        finally:
            os.unlink(f.name)
        files["config.toml"] = text
    if ".env" in create:
        files[".env"] = "\n".join(env) + "\n"
    return files


def relay_node(w: Wizard) -> dict[str, str]:
    from shazzzbot import relay as relay_mod

    def names(value: str) -> str | None:
        allow = relay_mod.allowlist(value)
        return None if allow and all(NAME.fullmatch(a) for a in allow) else "list host names or IPs"

    allow = w.ask("SHAZZZBOT_RELAY_ALLOW", "Names this relay may check, separated by spaces", names)
    lines = ["# Relay settings. Never commit this file.", f"RELAY_ALLOW={' '.join(relay_mod.allowlist(allow))}"]

    def extra(value: str) -> str | None:
        os.environ["RELAY_KEYS"] = value
        return validator(lambda: relay_mod.accepted_keys("k" * 32))

    keys = w.ask("SHAZZZBOT_RELAY_KEYS", "Extra bot keys, separated by spaces (empty for none)", extra,
                 required=False, secret=True)
    if keys:
        lines.append(f"RELAY_KEYS={keys}")
    return {".env": "\n".join(lines) + "\n"}


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] in {"--audit-config", "--migrate-config"}:
        return schema_command(argv)
    if argv and argv[0] == "--validate":
        validate_candidate(Path(argv[1]), argv[2])
        return 0
    if argv and argv[0] in ("--prepare-api", "--probe-api"):
        refuse_api()
    if argv and argv[0] == "--prepare-api":
        prepare_api_candidate(Path(argv[1]), unattended="--no-prompt" in argv[2:])
        return 0
    if argv and argv[0] == "--probe-api":
        import asyncio

        return asyncio.run(probe_api_candidate(Path(argv[1])))
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--examples", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--role", choices=("bot", "relay"), default="bot")
    parser.add_argument("--create", action="append", choices=(".env", "config.toml"), default=[])
    parser.add_argument("--bot-only", action="store_true")
    parser.add_argument("--no-prompt", action="store_true")
    args = parser.parse_args(argv)
    wizard = Wizard(prompt=not args.no_prompt)
    try:
        files = (relay_node(wizard) if args.role == "relay" else
                 bot(wizard, args.examples, set(args.create), args.bot_only))
    except Missing as e:
        print(f"missing required value: set {e} or run without --unattended", file=sys.stderr)
        return 1
    for name, text in files.items():
        if name in args.create:
            fd = os.open(args.out / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(text)
    return 0


def schema_command(argv: list[str]) -> int:
    from tools.setup_files import read_safe
    from tools.setup_schema import audit
    from tools.setup_transaction import migrate_config

    parser = argparse.ArgumentParser(description="Check config settings against the current schema.",
                                     allow_abbrev=False)
    parser.add_argument("action", choices=("audit-config", "migrate-config"))
    parser.add_argument("config", type=Path)
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--transaction", type=Path)
    args = parser.parse_args([argv[0].removeprefix("--"), *argv[1:]])
    if args.action == "migrate-config" and not args.dry_run and args.transaction is None:
        parser.error("--migrate-config needs --transaction for a real migration")
    try:
        if args.config.name != "config.toml":
            raise ValueError("select the installation's config.toml")
        original = read_safe(args.config, private=True)
        report = audit(original)
        print(report.summary())
        if report.errors:
            return 1
        validate_config_bytes(report.candidate, read_safe(args.config.parent / ".env", private=True))
        if args.action == "audit-config" or args.dry_run or report.candidate == original:
            return 0
        if not args.confirm:
            say("Config migration needs explicit confirmation; use --confirm after reviewing the summary.")
            return 1
        from shazzzbot import __version__

        migrate_config(args.config.parent, original, report.candidate, __version__, args.transaction)
        return 0
    except (OSError, ValueError, SystemExit) as error:
        say("! " + str(error))
        return 1


@contextmanager
def candidate_environment(values: dict[str, str]) -> Iterator[None]:
    previous = dict(os.environ)
    try:
        os.environ.clear()
        os.environ.update(values)
        yield
    finally:
        os.environ.clear()
        os.environ.update(previous)


def validate_config_bytes(data: bytes, env: bytes) -> Config:
    from shazzzbot import config

    if not hasattr(os, "memfd_create"):
        raise ValueError("config validation requires os.memfd_create; no files were changed")
    values = dotenv(env.decode("utf-8"))
    if values.get("SHAZZZBOT_ROLE", "bot") != "bot":
        raise ValueError("SHAZZZBOT_ROLE in .env must be bot")
    with candidate_environment(values), \
            os.fdopen(os.memfd_create("shazzzbot-config", flags=os.MFD_CLOEXEC), "w+b") as stream:
        stream.write(data)
        stream.flush()
        return config.load(f"/proc/self/fd/{stream.fileno()}")


async def probe_api_candidate(folder: Path) -> int:
    from shazzzbot import hostsource, unraidapi
    from shazzzbot.doctor import HOST_CHECKS, HOST_FIXES
    from shazzzbot.unraidapi import Operation

    try:
        env = (folder / ".env").read_bytes()
        key = dotenv(env.decode()).get(API_KEY, "")
        if not valid_api_key(key):
            raise ValueError
        cfg = validate_config_bytes((folder / "config.toml").read_bytes(), env)
        if cfg.host_source != "api":
            raise ValueError
        settings = unraidapi.settings(cfg.unraid_api_url, cfg.unraid_api_tls_name, cfg.unraid_api_tls_sha256)
    except (OSError, ValueError, SystemExit):
        say("Invalid API candidate. Check config.toml and the Unraid API key in .env.")
        return 1

    try:
        with candidate_environment({API_KEY: key}):
            source = await hostsource.ApiSource.start(settings, events=cfg.events_enabled)
        try:
            report = source.report()
        finally:
            await source.close()
    except (OSError, unraidapi.Error, TimeoutError):
        say("Unraid API probe failed. Check the connection and the server log.")
        return 1

    print("Host source: Unraid API")
    print(f"Unraid {report.unraid_version or '-'}, API {report.api_version or '-'}")
    print("API mode uses no host-data binds. If enabled, the helper uses its API read profile.")
    required = {Operation.INFO.value, Operation.METRICS.value, Operation.ARRAY.value}
    if cfg.events_enabled:
        required.add(Operation.ARCHIVE.value)
    checks = dict(report.checks)
    allowed = report.admitted and all(checks.get(operation) == "ok" for operation in required)
    for operation, status in report.checks:
        if operation == "Telemetry":
            continue
        label, _ = HOST_CHECKS[operation]
        if status in {"ok", "disabled"}:
            print(f"  {label}: {status}")
            continue
        blocked = operation in required or status in {"tls", "refused", "redirect"}
        allowed = allowed and not blocked
        _, fix = HOST_FIXES.get(status, HOST_FIXES["unavailable"])
        print(f"  {label}: {'FAIL' if blocked else 'WARNING'}. {fix}")
    print("Unraid API preflight passed." if allowed else "Unraid API preflight failed.")
    return 0 if allowed else 1


def bot_source(text: str) -> str:
    host = tomllib.loads(text).get("host", {})
    source = host.get("source", "files") if isinstance(host, dict) else None
    from shazzzbot import schema

    if source not in schema.HOST_SOURCES:
        raise ValueError("host.source must be one of: " + ", ".join(schema.HOST_SOURCES))
    return source


def api_key_line(line: str) -> bool:
    name, sep, _ = line.strip().removeprefix("export ").partition("=")
    return bool(sep and name.strip() == API_KEY)


def has_api_key(data: bytes) -> bool:
    return any(api_key_line(line) for line in data.decode(errors="surrogateescape").splitlines())


def valid_api_key(value: str) -> bool:
    return 6 <= len(value) <= 512 and "$" not in value and all(33 <= ord(c) <= 126 for c in value)


def prompt_api_key(unattended: bool) -> str:
    if unattended or not sys.stdin.isatty():
        raise SystemExit(f"{API_KEY} is required in .env (a terminal is needed for hidden input)")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            key = getpass.getpass("Unraid API key (input is hidden): ")
    except (getpass.GetPassWarning, EOFError):
        raise SystemExit("Cannot read the Unraid API key without echo") from None
    if not valid_api_key(key):
        raise SystemExit("Invalid Unraid API key")
    return key


def prepare_api_candidate(folder: Path, *, unattended: bool) -> None:
    data = (folder / "config.toml").read_bytes()
    if bot_source(data.decode()) != "api":
        raise SystemExit("API candidate requires host.source = api")
    env = folder / ".env"
    original = env.read_bytes().decode()
    values = dotenv(original)
    if values.get(API_KEY):
        validate_candidate(folder, "bot")
        return
    key = prompt_api_key(unattended)
    content = "".join(line for line in original.splitlines(keepends=True) if not api_key_line(line))
    if content and not content.endswith("\n"):
        content += "\n"
    content += f"{API_KEY}={json.dumps(key)}\n"
    validate_config_bytes(data, content.encode())
    with tempfile.TemporaryDirectory(dir=folder) as temporary:
        pending = Path(temporary) / ".env"
        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(content)
        os.replace(pending, env)


def validate_candidate(folder: Path, role: str) -> None:
    env = (folder / ".env").read_bytes()
    values = dotenv(env.decode())
    if values.get("SHAZZZBOT_ROLE", role) != role:
        raise ValueError("SHAZZZBOT_ROLE in .env must match the selected role")
    if role == "bot":
        from shazzzbot import config

        path = folder / "config.toml"
        data = path.read_bytes()
        if bot_source(data.decode()) == "api":
            if not valid_api_key(values.get(API_KEY, "")):
                raise SystemExit(f"{API_KEY} needs a valid value in .env")
            validate_config_bytes(data, env)
            return
        os.environ.pop(API_KEY, None)
        os.environ.update(values)
        config.load(str(path))
    else:
        from shazzzbot import relay as relay_mod
        if API_KEY in values:
            raise SystemExit(f"{API_KEY} is only for bot installs")
        os.environ.pop(API_KEY, None)
        os.environ.update(values)
        if not relay_mod.allowlist(os.environ.get("RELAY_ALLOW", "")):
            raise SystemExit("RELAY_ALLOW is required")
        relay_mod.accepted_keys("k" * 32)


def dotenv(text: str) -> dict[str, str]:
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.removeprefix("export ").partition("=")
        name, value = name.strip(), value.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or name in values:
            raise ValueError("invalid or duplicate environment variable name")
        if value.startswith(("'", '"')):
            quote = value[0]
            found = re.fullmatch(r"'([^']*)'\s*(?:#.*)?", value) if quote == "'" else \
                re.fullmatch(r'"((?:[^"\\]|\\[\\"nrt])*)"\s*(?:#.*)?', value)
            if found is None:
                raise ValueError("invalid quoted environment value")
            value = found[1]
            if quote == '"':
                value = re.sub(r'\\([\\"nrt])', lambda m: {"n": "\n", "r": "\r", "t": "\t"}.get(m[1], m[1]), value)
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
        if "$" in value or any(c in value for c in "\n\r\0"):
            raise ValueError("environment interpolation and multiline values are not supported by every install method")
        values[name] = value
    return values


if __name__ == "__main__":
    sys.exit(main())
