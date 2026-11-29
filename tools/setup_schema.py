"""Inspect config settings and append an inactive catalogue of available defaults."""
from __future__ import annotations

import json
import math
import re
import tomllib
from dataclasses import dataclass
from typing import Any

from shazzzbot import migrate, schema

HEADER = "# Available defaults (commented; existing settings are unchanged)"
PREFIX = "# default "


@dataclass(frozen=True)
class Addition:
    path: str
    value: str

    def line(self) -> str:
        return PREFIX + self.path + " = " + self.value


@dataclass(frozen=True)
class Report:
    errors: tuple[str, ...]
    additions: tuple[Addition, ...]
    candidate: bytes
    notes: tuple[str, ...] = ()

    def summary(self) -> str:
        lines = ["! " + error for error in self.errors]
        lines += ["~ " + note + " (read automatically; edit config.toml to match)" for note in self.notes]
        lines +=["+ " + addition.path + " = " + addition.value + " (commented)" for addition in self.additions]
        return "\n".join(lines) if lines else "Config is current."


def _key(value: str) -> str:
    return value if re.fullmatch(r"[A-Za-z0-9_-]+", value) else json.dumps(value, ensure_ascii=True)


def _toml(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=True)
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("default numbers must be finite")
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(_key(key) + " = " + _toml(item) for key, item in value.items()) + "}"
    raise TypeError("unsupported default value")


def _catalogue(text: str) -> set[str]:
    lines = []
    for line in reversed(text.splitlines()):
        if line and line != HEADER and not line.startswith(PREFIX):
            break
        lines.append(line)
    return {line for line in lines if line.startswith(PREFIX)} if HEADER in lines else set()


def _issue(errors: list[str], function, *args, **kwargs) -> None:
    try:
        function(*args, **kwargs)
    except SystemExit as error:
        errors.append(str(error))


def _field(spec: schema.Field, value: Any, path: str, errors: list[str], additions: list[Addition]) -> None:
    if value is None and spec.nullable:
        return
    if spec.kind == "table" and isinstance(value, dict):
        _table(spec.ref, value, path, errors, additions)
    elif spec.kind == "list" and isinstance(value, list) and spec.item is not None:
        from dataclasses import replace

        before = len(errors)
        for index, item in enumerate(value):
            _field(spec.item, item, f"{path}[{index}]", errors, additions)
        checked = replace(spec, item=None, unique=spec.unique and len(errors) == before)
        _issue(errors, schema._value, checked, value, path)
    else:
        _issue(errors, schema._value, spec, value, path)


def _table(section: str, raw: dict, path: str, errors: list[str], additions: list[Addition]) -> None:
    if section in schema.DYNAMIC:
        for key, value in raw.items():
            if not key.strip():
                errors.append(f"{path}: names must be non-empty text")
            else:
                _field(schema.DYNAMIC[section], value, path + "." + _key(key), errors, additions)
        return
    fields = schema.SCHEMAS[section]
    for key, value in raw.items():
        if key not in fields:
            _issue(errors, schema.unknown, section, {key: value}, path or "config")
    discriminator = raw.get("type")
    for key, spec in fields.items():
        full = path + "." + key if path else key
        if key in raw:
            _field(spec, raw[key], full, errors, additions)
        elif spec.required:
            errors.append(f"{path or 'config'}: missing required setting {key}")
        elif not spec.sensitive and spec.default is not schema.MISSING and spec.default is not None:
            provider = discriminator if isinstance(discriminator, str) else None
            value = schema.default(section, key, discriminator=provider)
            additions.append(Addition(full, _toml(value)))


def audit(data: bytes) -> Report:
    try:
        text = data.decode("utf-8")
        raw = tomllib.loads(text)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return Report(("config: invalid TOML",), (), data)
    raw, notes = migrate.config(raw)
    errors: list[str] = []
    available: list[Addition] = []
    _table("config", raw, "", errors, available)
    known = _catalogue(text)
    additions = tuple(item for item in available if item.line() not in known)
    if errors or not additions:
        return Report(tuple(errors), additions, data, tuple(notes))
    newline = "\r\n" if "\r\n" in text else "\n"
    separator = newline if text.endswith("\n") else newline + newline
    candidate = data + (separator + HEADER + newline + newline.join(item.line() for item in additions)
                        + newline).encode("utf-8")
    return Report((), additions, candidate, tuple(notes))
