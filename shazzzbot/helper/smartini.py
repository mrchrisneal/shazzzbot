"""Unraid's SMART monitor flags from emhttp monitor.ini, shared by the bot and the helper."""
from __future__ import annotations

import configparser
import re

NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.~-]{0,127}")
LABELS = {"5": "realloc", "187": "reported unc", "188": "cmd timeout", "197": "pending", "198": "offline unc",
          "199": "crc"}
ATTR = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_ -]{0,31}")
RAW = re.compile(r"[0-9A-Za-z .()/%-]{1,24}")
FLAG = re.compile(r"[0-9A-Za-z_ .()/%?-]{1,64}")


class _CaseKept(configparser.ConfigParser):
    def optionxform(self, optionstr: str) -> str:
        return optionstr


def flags(text: str) -> dict[str, list[str]]:
    """Unacknowledged flags per disk as `["realloc 17", ...]`; an acknowledged disk maps to [] and an unmentioned
    one is absent. Raises configparser.Error when the text is malformed."""
    ini = _CaseKept(interpolation=None, default_section="\0", strict=False)
    ini.read_string(text)
    found: dict[str, list[tuple[str, str]]] = {}
    acked = set()
    for key, value in (ini["smart"].items() if ini.has_section("smart") else ()):
        disk, _, attr = key.rpartition(".")
        if not NAME.fullmatch(disk):
            continue
        if attr.lower() == "ack":
            acked.add(disk)
            continue
        value = value.strip().strip('"')
        shown = attr if ATTR.fullmatch(attr) else "?", value if RAW.fullmatch(value) else "?"
        found.setdefault(disk, []).append(shown)
    out = {disk: [f"{LABELS.get(attr, 'attr ' + attr)} {raw}"
                  for attr, raw in sorted(attrs, key=lambda item: (not item[0].isdigit(), item[0].zfill(32)))]
           for disk, attrs in found.items() if disk not in acked}
    out.update({disk: [] for disk in acked})
    return out


def warnings(flagged: dict[str, list[str]]) -> list[str]:
    """The legacy Tasks `smart` list: one disk name per unacknowledged flag."""
    return sorted(disk for disk, found in flagged.items() for _ in found)
