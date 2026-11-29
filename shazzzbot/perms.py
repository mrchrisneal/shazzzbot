"""Permission tiers, exact command grants, and the private group store."""
from __future__ import annotations

import copy
import json
import logging
import re
from collections.abc import Mapping
from typing import Any

from . import schema, stateio
from .helper import formats

TIERS = ("view", "operate", "admin")
FORMAT = 1
UncertainSave = stateio.UncertainSave
MAX_BYTES = 2 * 1024 * 1024
GROUP_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
Groups = dict[str, dict[str, Any]]
Floors = Mapping[str, str | None]
Options = Mapping[str, Mapping[str, int]]
log = logging.getLogger(__name__)


def _member(group: Mapping[str, Any], user_id: int, role_ids: set[int]) -> bool:
    return user_id in group.get("users", ()) or bool(role_ids.intersection(group.get("roles", ())))


def root(perms: dict, user_id: int, role_ids: set[int]) -> bool:
    return _member(perms.get("admin", {}), user_id, role_ids)


def tier_allowed(perms: dict, groups: Groups | None, tier: str, user_id: int, role_ids: set[int]) -> bool:
    if tier not in TIERS:
        return False
    wanted = TIERS.index(tier)
    if any(_member(perms.get(t, {}), user_id, role_ids) for t in TIERS[wanted:]):
        return True
    return any(_member(group, user_id, role_ids) and group.get("tier") in TIERS[wanted:]
               for group in (groups or {}).values())


def allowed(perms: dict, groups: Groups | None, floors: Floors, key: str, args: dict[str, str],
            user_id: int, role_ids: set[int], options: Options, *, any_arguments: bool = False) -> bool:
    if key not in floors:
        return False
    tier = floors[key]
    if tier is None:
        return True
    if tier not in TIERS:
        return False
    if tier_allowed(perms, groups, tier, user_id, role_ids):
        return True
    if key == "perms" or key.startswith("perms "):
        return False
    return any(_member(group, user_id, role_ids) and any(
        row["command"] == key and not check_row(floors, options, row) and
        (any_arguments or "option" not in row or args.get(row["option"]) == row["value"])
        for row in group.get("grants", ())) for group in (groups or {}).values())


def admin_level(group: dict, floors: Floors) -> bool:
    return group.get("tier") == "admin" or any(row["command"] not in floors or floors[row["command"]] == "admin"
                                              for row in group.get("grants", ()))


def check_row(floors: Floors, options: Options, row: dict) -> str:
    key = row.get("command")
    if not isinstance(key, str) or key not in floors:
        return "That is not a command."
    if floors[key] is None or key == "perms" or key.startswith("perms "):
        return "That command cannot be granted."
    if set(row) - {"command", "option", "value"} or ("option" in row) != ("value" in row):
        return "Give both option and value, or neither."
    if "option" in row:
        option = row["option"]
        if not isinstance(option, str) or option not in options.get(key, {}):
            return "That option does not exist."
        if options[key][option] not in (3, 4, 5):
            return "That option type cannot be granted."
        if not isinstance(row["value"], str) or len(row["value"]) > 128:
            return "Give a value of at most 128 characters."
        kind = options[key][option]
        if kind == 4 and not re.fullmatch(r"0|-?[1-9][0-9]*", row["value"]):
            return "Give an integer in decimal."
        if kind == 5 and row["value"] not in ("true", "false"):
            return "Give true or false."
    return ""


def invocation(data: object, key: str, options: Options) -> dict[str, str]:
    if not isinstance(data, dict) or key not in options:
        return {}
    parts = key.split()
    path = parts if data.get("name") == parts[0] else parts[-1:]
    current = data
    for i, name in enumerate(path):
        if current.get("name") != name or not isinstance(current.get("options", []), list):
            return {}
        values = current.get("options", [])
        if i < len(path) - 1:
            if len(values) != 1 or not isinstance(values[0], dict) or type(values[0].get("type")) is not int \
                    or values[0]["type"] != (2 if i < len(path) - 2 else 1):
                return {}
            current = values[0]
    out: dict[str, str] = {}
    for row in current.get("options", []):
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            return {}
        name, kind, value = row["name"], row.get("type"), row.get("value")
        if name in out or name not in options[key] or type(kind) is not int or kind != options[key][name]:
            return {}
        if kind == 3 and isinstance(value, str):
            out[name] = value
        elif kind == 4 and type(value) is int:
            out[name] = str(value)
        elif kind == 5 and type(value) is bool:
            out[name] = "true" if value else "false"
        else:
            return {}
    return out


def validate(groups: object, guild_id: int) -> Groups:
    if not isinstance(groups, dict) or len(groups) > 20:
        raise ValueError("invalid groups")
    try:
        for name, group in groups.items():
            if not isinstance(name, str) or not GROUP_NAME.fullmatch(name):
                raise ValueError("invalid group name")
            schema.validate("perm_group", group, "permission group")
            if guild_id in group["roles"]:
                raise ValueError("everyone role")
            seen = set()
            for row in group["grants"]:
                if ("option" in row) != ("value" in row):
                    raise ValueError("unpaired option")
                identity = (row["command"], row.get("option"), row.get("value"))
                if identity in seen:
                    raise ValueError("duplicate grant")
                seen.add(identity)
    except SystemExit:
        raise ValueError("invalid group shape") from None
    return copy.deepcopy(groups)


def _pairs(pairs: list[tuple[str, Any]]) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate JSON key")
        out[key] = value
    return out


def load(path: str, guild_id: int) -> Groups | None:
    try:
        raw = stateio.read(path, MAX_BYTES)
        if raw is None:
            return {}
        data = formats.load(json.loads(raw, object_pairs_hook=_pairs), "permission groups", FORMAT)
        if set(data) != {"format", "groups"}:
            raise ValueError("invalid envelope")
        return validate(data["groups"], guild_id)
    except (OSError, ValueError, TypeError, RecursionError) as error:
        log.warning("permission group state unreadable (%s); only file permissions apply", type(error).__name__)
        return None


def save(path: str, groups: Groups, guild_id: int) -> None:
    data = json.dumps(formats.dump({"groups": validate(groups, guild_id)}, FORMAT),
                      ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")
    stateio.write(path, data, MAX_BYTES, ".perms-")
