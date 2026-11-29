"""Persistent display overrides layered on a captured configuration file."""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import tomllib
from pathlib import Path
from typing import Any

from . import config, previewcfg, schema, schemaview, stateio
from .helper import formats

MAX_BYTES = 2 * 1024 * 1024
UNREADABLE = "Display overrides are unreadable. Fix or delete config-overrides.json, then restart."
UNCERTAIN = "The override save could not be verified. Further changes need a restart."
log = logging.getLogger(__name__)


def keys() -> dict[str, tuple[str, str]]:
    out = {}
    partial = schemaview.leaves()
    for name in schemaview.editable():
        spec = schema.SCHEMAS["config"][name]
        if spec.kind == "table":
            for child in partial.get(name, tuple(schema.SCHEMAS[spec.ref])):
                out[name + "." + child] = (spec.ref, child)
        else:
            out[name] = ("config", name)
    return out


def _json(value: Any, depth: int = 0) -> None:
    if depth > 16:
        raise ValueError("override value is too deeply nested")
    if type(value) in (str, bool, int) or type(value) is float and math.isfinite(value):
        return
    if isinstance(value, list):
        for item in value:
            _json(item, depth + 1)
    elif isinstance(value, dict) and all(isinstance(k, str) for k in value):
        for item in value.values():
            _json(item, depth + 1)
    else:
        raise ValueError("override values must be finite TOML strings, numbers, booleans, lists or tables")


def validate(values: Any) -> dict[str, Any]:
    if not isinstance(values, dict):
        raise TypeError("overrides must be a table")
    allowed = keys()
    for key, value in values.items():
        if key not in allowed:
            raise ValueError("setting cannot be overridden")
        _json(value)
        section, name = allowed[key]
        try:
            schema.validate_field(section, name, value, key)
        except SystemExit as error:
            raise ValueError(str(error)) from None
    return values


def parse(text: str) -> Any:
    if len(text) > previewcfg.MAX_TEXT:
        raise ValueError("override value is too long")
    data = tomllib.loads("v = " + text)
    if set(data) != {"v"}:
        raise ValueError("provide exactly one TOML value")
    _json(data["v"])
    return data["v"]


def editable(base: str, values: dict[str, Any]) -> dict:
    out = tomllib.loads(previewcfg.subset(base))
    for key, value in validate(values).items():
        root, dot, leaf = key.partition(".")
        if dot:
            out.setdefault(root, {})[leaf] = copy.deepcopy(value)
        else:
            out[root] = copy.deepcopy(value)
    return out


def candidate(base: str, values: dict[str, Any]) -> config.Config:
    text = previewcfg.dumps(editable(base, values))
    diagnostics, cfg = previewcfg.check(text, base)
    if cfg is None:
        raise ValueError("\n".join(d["message"] for d in diagnostics))
    return cfg


def _pairs(pairs: list[tuple[str, Any]]) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate JSON key")
        out[key] = value
    return out


def read(path: str) -> tuple[dict[str, Any], int]:
    raw = stateio.read(path, MAX_BYTES)
    if raw is None:
        return {}, 0
    data = formats.load(json.loads(raw, object_pairs_hook=_pairs), "display overrides", 1)
    if set(data) != {"format", "values"} or not isinstance(data["values"], dict):
        raise ValueError("invalid override envelope")
    allowed = keys()
    values = {k: v for k, v in data["values"].items() if k in allowed}
    return validate(values), len(data["values"]) - len(values)


def save(path: str, values: dict[str, Any]) -> None:
    data = json.dumps(formats.dump({"values": validate(values)}, 1), allow_nan=False,
                      ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")
    stateio.write(path, data, MAX_BYTES, ".config-overrides-")


class State:
    def __init__(self, base: str, path: str = "") -> None:
        self.base, self.path = base, path
        self.values: dict[str, Any] = {}
        self.error = ""
        self.ignored = 0
        self.revision = 0
        self.lock = asyncio.Lock()

    @classmethod
    def load(cls, path: str) -> tuple[config.Config, State]:
        base = config.read(path)
        cfg = config.loads(base, path)
        state = cls(base, str(Path(cfg.state_file).with_name("config-overrides.json")))
        try:
            values, state.ignored = read(state.path)
            effective = candidate(base, values)
        except (OSError, ValueError, TypeError, RecursionError) as error:
            state.error = UNREADABLE
            log.error("display overrides unreadable (%s); only file settings apply", type(error).__name__)
        else:
            state.values, cfg = values, effective
            if state.ignored:
                log.warning("display overrides ignored: %d settings are no longer editable", state.ignored)
        return cfg, state

    def commit(self, bot: Any, values: dict[str, Any]) -> None:
        if not self.lock.locked():
            raise RuntimeError("configuration lock is required")
        if self.error:
            raise ValueError(self.error)
        cfg = candidate(self.base, values)
        try:
            save(self.path, values)
        except stateio.UncertainSave:
            self.error = UNCERTAIN
            self.revision += 1
            log.error("display override save uncertain; previous effective settings remain active")
            raise
        previewcfg.apply(bot, cfg)
        self.values = copy.deepcopy(values)
        self.ignored = 0
        self.revision += 1

    def preview(self, bot: Any, base: str, cfg: config.Config) -> None:
        if not self.lock.locked():
            raise RuntimeError("configuration lock is required")
        previewcfg.apply(bot, cfg)
        self.base = base
        self.revision += 1

    async def write_base(self, bot: Any, path: str, base: str, cfg: config.Config) -> None:
        if not self.lock.locked():
            raise RuntimeError("configuration lock is required")
        write = asyncio.create_task(asyncio.to_thread(previewcfg.write, path, base))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            await write
            self.preview(bot, base, cfg)
            raise
        self.preview(bot, base, cfg)
