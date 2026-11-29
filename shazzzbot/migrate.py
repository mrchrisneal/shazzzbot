"""Forward steps for every released config format. Readers apply them in memory; files are never rewritten."""
from __future__ import annotations

import copy
import re
from typing import Any
from urllib.parse import urlsplit

from . import schema
from .helper import formats

V1_UPDATE_COMMAND = ("d=$(mktemp -d) && curl -fsSL https://github.com/mrchrisneal/shazzzbot/releases/latest/download/"
                     "source.tar.gz | tar -xz -C $d --strip-components=1 && bash $d/setup.sh --upgrade")
V1_RELAY = re.compile(r"RELAY_(URL|KEY|FINGERPRINT)(_[0-9]+)?")


def _v2(raw: dict, notes: list[str]) -> dict:
    out = copy.deepcopy(raw)
    forges = out.get("forges")
    for index, forge in enumerate(forges if isinstance(forges, list) else []):
        show = forge.get("show") if isinstance(forge, dict) else None
        if isinstance(show, list) and "runners" in show:
            forge["show"] = [item for item in show if item != "runners"] if "vitals" in show \
                else ["vitals" if item == "runners" else item for item in show]
            notes.append(f"forges[{index}].show: \"runners\" is now \"vitals\"")
    updates = out.get("node_updates")
    for entry in (updates.values() if isinstance(updates, dict) else ()):
        if isinstance(entry, dict) and entry.get("command") == V1_UPDATE_COMMAND:
            entry["command"] = schema.SCHEMAS["config"]["node_updates"].example["bot"]["command"]
            notes.append("node_updates: the 1.0 example now uses shazzzbot.sh to verify and install the release source")
    out["config_format"] = 2
    return out


CONFIG_STEPS = {1: _v2}


def config(raw: dict) -> tuple[dict, list[str]]:
    notes: list[str] = []
    steps = {n: (lambda value, n=n, step=step: {"format": n + 1, "data": step(value["data"], notes)})
             for n, step in CONFIG_STEPS.items()}
    current = schema.default("config", "config_format")
    value = formats.load({"format": raw.get("config_format"), "data": raw}, "configuration", current, steps)
    return value["data"], notes


def relay_url(url: str) -> str:
    """1.0 accepted an origin with no port or a trailing slash; anything else is left for the validator."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return url
    if (parts.scheme == "https" and parts.netloc and parts.path in ("", "/")
            and url == f"https://{parts.netloc}{parts.path}" and "@" not in parts.netloc):
        return f"https://{parts.netloc}" + ("" if port is not None else ":443")
    return url


def v1_relays(environ: dict[str, str]) -> tuple[dict[str, tuple[str, str, str, str]], list[str]]:
    sets: dict[str, dict[str, str]] = {}
    names: dict[str, str] = {}
    for name, value in environ.items():
        match = V1_RELAY.fullmatch(name)
        if match is None or not value.strip():
            continue
        suffix = match[2] or ""
        number = suffix[1:].lstrip("0") if suffix else "1"
        if not number:
            raise SystemExit(f"Relay suffix {suffix} is invalid. Rename all three variables to the bare names "
                             "or an unused suffix of 2 or greater.")
        prior = names.setdefault(number, suffix)
        if prior != suffix:
            raise SystemExit(f"Relay suffixes {prior or 'bare'} and {suffix or 'bare'} map to the same number. "
                             "Remove the duplicate trio, or renumber one complete trio to an unused number "
                             "of 2 or greater.")
        sets.setdefault(number, {})[match[1]] = value.strip()
    out, notes = {}, []
    for number in sorted(sets, key=lambda value: (len(value), value)):
        suffix = names[number]
        url, key, fp = (sets[number].get(part, "") for part in ("URL", "KEY", "FINGERPRINT"))
        if not (url and key and fp):
            raise SystemExit(f"RELAY_URL{suffix}, RELAY_KEY{suffix} and RELAY_FINGERPRINT{suffix} go together")
        target = "RELAY" if number == "1" else f"RELAY_{number}"
        if environ.get(target):
            raise SystemExit(f"set {target} or RELAY_URL{suffix}, not both")
        out[target] = (suffix, relay_url(url), key, fp.replace(":", "").lower())
        notes.append(f"RELAY_URL{suffix}, RELAY_KEY{suffix} and RELAY_FINGERPRINT{suffix} are read as {target}; "
                     f"replace them with the RELAY line from the relay's setup")
    return out, notes


def update_keys(updates: Any) -> Any:
    if not isinstance(updates, dict):
        return updates
    out: dict[str, Any] = {}
    for key, entry in updates.items():
        canonical = relay_url(key) if isinstance(key, str) else key
        if canonical in out:
            raise SystemExit("Two node_updates entries resolve to the same relay. Keep one entry for that relay.")
        out[canonical] = entry
    return out
