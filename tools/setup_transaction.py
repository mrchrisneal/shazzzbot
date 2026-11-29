from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import time
from contextlib import ExitStack, nullcontext
from pathlib import Path

from shazzzbot.helper import formats
from tools.setup_files import helper_home, opened, read_at, read_safe, trusted, unlink_at, vfat, write_at, write_safe

APP_FILES = (".env", "config.toml", "compose.yaml", "compose.relay.yaml", "docker-proxy/haproxy.cfg",
             ".setup-state", ".setup-identity", ".setup-data")
PRIVATE_FILES = {".env", "config.toml", "config.json", "api.key", ".setup-data"}
HELPER_FILES = ("helper.pyz", "helper.pyz.prev", "config.json", "config.pinned.json", "api.key", "policy.json",
                ".identity.json", "shazzzbot-helper-unraid.py", "helper-unraid.json")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def migrate_config(app: Path, original: bytes, candidate: bytes, version: str, folder: Path) -> bool:
    if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?", version) is None:
        raise ValueError("invalid config backup version")
    with opened(app, directory=True) as parent:
        info = os.stat("config.toml", dir_fd=parent, follow_symlinks=False)
        if info.st_uid not in {0, 10001}:
            raise ValueError("config.toml must be owned by root or uid 10001")
        current, info = read_at(parent, "config.toml", private=True, uid=info.st_uid)
        if current != original:
            raise ValueError("config.toml changed during setup; rerun")
        if candidate == original:
            return False
        value = manifest(folder)
        entries = value.get("files")
        watched = entries.get("app/config.toml") if isinstance(entries, dict) else None
        if value.get("app") != str(app) or not isinstance(watched, dict) \
                or not isinstance(watched.get("before"), dict) \
                or watched["before"].get("sha256") != digest(original) \
                or read_backup(folder, "app/config.toml", None) != original:
            raise ValueError("config migration needs its watched preimage in this installation's transaction")
        name = f"config.toml.bak-{version}"
        try:
            backup = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        except FileExistsError:
            saved, _ = read_at(parent, name, private=True)
            if saved != original:
                raise ValueError("config backup already exists with different contents") from None
        else:
            with os.fdopen(backup, "wb") as stream:
                stream.write(original)
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(parent)
        current, _ = read_at(parent, "config.toml", private=True, uid=info.st_uid)
        if current != original:
            raise ValueError("config.toml changed during setup; rerun")
        record_intent(folder, value, "app", "config.toml", candidate)
        current, _ = read_at(parent, "config.toml", private=True, uid=info.st_uid)
        if current != original:
            raise ValueError("config.toml changed during setup; rerun")
        write_at(parent, "config.toml", candidate, uid=info.st_uid)
        return True


def helper_binding():
    if not os.environ.get("SHAZZZBOT_HELPER_HOME"):
        return None
    from tools.setup_helper_transaction import binding

    return binding()


def metadata_root(path: Path, create: bool = False):
    if helper_binding() is not None:
        from tools.setup_helper_transaction import roots

        return roots(path, create=create)
    return opened(path, directory=True, create=create)


def manifest(folder: Path) -> dict:
    scope = helper_binding()
    if scope is not None:
        from tools.setup_helper_transaction import read_manifest

        data = read_manifest(folder)
    else:
        data = read_safe(folder / "manifest.json", private=True)
    value = formats.load(json.loads(data), "backup manifest", 2)
    if scope is not None:
        scope.validate(value)
    return value


def save(folder: Path, value: dict) -> None:
    data = json.dumps(formats.dump(value, 2), sort_keys=True).encode()
    if helper_binding() is not None:
        from tools.setup_helper_transaction import save_manifest

        save_manifest(folder, value, data)
    else:
        write_safe(folder / "manifest.json", data)


def snapshot(app: Path | None, helper: Path, backups: Path, keep: int, bot: str = "", proxy: str = "") -> Path:
    if not 1 <= keep <= 100:
        raise ValueError("backup retention must be 1 to 100")
    folder = backups / (time.strftime("%Y%m%d-%H%M%S") + "." + os.urandom(6).hex())
    scope = helper_binding()
    with metadata_root(backups, create=True) as parent:
        if scope is not None:
            os.mkdir(folder.name, 0o700, dir_fd=parent)
            os.fsync(parent)
        else:
            with opened(folder, directory=True, create=True):
                pass
    helper_inode = None
    if os.environ.get("SHAZZZBOT_HELPER_INSTALLING") == "1":
        from shazzzbot.helper.footprint import identity as helper_identity

        with scope.opened() if scope is not None else helper_home(helper) as fd:
            if helper_identity(fd)["install_id"] != os.environ.get("SHAZZZBOT_INSTALL_ID"):
                raise ValueError("helper directory belongs to another installation")
            info = os.fstat(fd)
            helper_inode = [info.st_dev, info.st_ino]
    save(folder, {"format": 2, "created_ns": time.time_ns(), "app": str(app) if app is not None else None,
                  "helper": str(helper),
                  "helper_inode": helper_inode,
                  "hook": os.environ.get("SHAZZZBOT_HELPER_HOOK_DIR",
                                         "/boot/config/plugins/user.scripts/scripts/shazzzbot-helper"),
                  "files": {},
                  "images": {"bot": bot, "proxy": proxy}})
    candidates = []
    with metadata_root(backups) as parent:
        for name in os.listdir(parent):
            if re.fullmatch(r"[0-9]{8}-[0-9]{6}\.[0-9a-f]{12}", name):
                candidate = backups / name
                try:
                    value = verify_snapshot(candidate, app, helper)
                except formats.FormatError as error:
                    print(f"warning: kept backup {name}: {error}", file=sys.stderr)
                    continue
                except (OSError, ValueError):
                    continue
                if candidate != folder:
                    candidates.append((value["created_ns"], candidate, value))
        for _, old, value in sorted(candidates, reverse=True)[keep - 1:]:
            prune_payload(old, value)
            shutil.rmtree(old.name, dir_fd=parent)
    return folder


def prune_payload(folder: Path, value: dict) -> None:
    if not any(private_area(key.split("/", 1)[0]) for key in value["files"]):
        return
    with lease(value, True) as home:
        home = require_home(home)
        try:
            parent = os.open("backups", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=home)
        except FileNotFoundError:
            return
        try:
            trusted(os.fstat(parent), directory=True)
            try:
                entry = os.open(folder.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            except FileNotFoundError:
                return
            try:
                trusted(os.fstat(entry), directory=True)
            finally:
                os.close(entry)
            shutil.rmtree(folder.name, dir_fd=parent)
        finally:
            os.close(parent)


def target(value: dict, area: str, name: str) -> Path:
    scope = helper_binding()
    if scope is not None:
        scope.validate(value)
        if area == "app" and (scope.app is None or name != ".env"):
            raise ValueError("file is outside the helper-only transaction write set")
    allowed = {"app": APP_FILES, "helper": HELPER_FILES,
               "schedule": ("schedule.json",), "hook": ("script", "name", "description")}.get(area, ())
    if name not in allowed:
        raise ValueError("path is not in the installer write set")
    return Path(value[area]) / name


def lease(value: dict, needed: bool):
    scope = helper_binding()
    if scope is not None:
        scope.validate(value)
        return scope.opened()
    if not needed:
        return nullcontext(None)
    expected = value.get("helper_inode")
    if expected is None:
        raise ValueError("helper operation requires its recorded directory identity")
    return helper_home(Path(value["helper"]), expected)


def private_area(area: str) -> bool:
    return helper_binding() is not None or area in {"helper", "hook", "schedule"}


def require_home(home: int | None) -> int:
    if home is None:
        raise ValueError("helper operation requires a validated directory lease")
    return home


def read_target(home: int | None, path: Path, area: str, name: str) -> tuple[bytes, os.stat_result]:
    private = name in PRIVATE_FILES
    if area == "helper":
        return read_at(require_home(home), name, private=private)
    data = read_safe(path, private=private)
    with opened(path, uid=path.lstat().st_uid if name == "config.toml" else None) as fd:
        return data, os.fstat(fd)


def read_backup(folder: Path, key: str, home: int | None) -> bytes:
    if private_area(key.split("/", 1)[0]):
        return read_at(require_home(home), "backups/" + folder.name + "/" + key, private=True)[0]
    return read_safe(folder / key, private=True)


def watch(folder: Path, area: str, name: str) -> None:
    value = manifest(folder)
    path = target(value, area, name)
    key = area + "/" + name
    if key in value["files"]:
        return
    with lease(value, private_area(area)) as home:
        try:
            data, info = read_target(home, path, area, name)
            if private_area(area):
                write_at(require_home(home), "backups/" + folder.name + "/" + key, data)
            else:
                copy = folder / key
                with opened(copy.parent, directory=True, create=True):
                    pass
                write_safe(copy, data)
            entry = {"sha256": digest(data), "uid": info.st_uid, "gid": info.st_gid,
                     "mode": stat.S_IMODE(info.st_mode)}
        except FileNotFoundError:
            entry = None
    value["files"][key] = {"before": entry, "after": entry["sha256"] if entry else None}
    save(folder, value)


def seal(folder: Path, area: str, name: str) -> None:
    value = manifest(folder)
    path = target(value, area, name)
    with lease(value, private_area(area)) as home:
        data, _ = read_target(home, path, area, name)
    value["files"][area + "/" + name]["after"] = digest(data)
    save(folder, value)


def replace(folder: Path, area: str, name: str, data: bytes, uid: int | None = None,
            *, expected_hook: str | None = None, expected: tuple[bytes | None] | None = None) -> None:
    """`expected=(bytes or None,)` refuses when the live file no longer matches, before journaling and again before
    the write; rollback leaves a schedule.json someone else changed as they left it."""
    watch(folder, area, name)
    value = manifest(folder)
    if expected is not None:
        live = target(value, area, name)
        try:
            with opened(live.parent, directory=True) as parent:
                current: bytes | None = read_at(parent, name)[0]
        except FileNotFoundError:
            current = None
        if current != expected[0]:
            raise ValueError(name + " changed during setup; rerun setup")
    path = record_intent(folder, value, area, name, data)
    with lease(value, private_area(area)) as home:
        if area == "helper":
            write_at(require_home(home), name, data, uid=uid,
                     mode=0o700 if name in {"helper.pyz", "helper.pyz.prev", "shazzzbot-helper-unraid.py"} else 0o600)
        elif area == "app" and name == "docker-proxy/haproxy.cfg":
            with opened(path.parent, directory=True, create=True) as parent:
                write_at(parent, path.name, data, uid=uid, mode=0o644)
        elif area == "hook" and name == "script":
            with opened(path.parent, directory=True, create=True) as parent:
                try:
                    current_hook = digest(read_at(parent, name)[0])
                except FileNotFoundError:
                    current_hook = None
                if current_hook != expected_hook:
                    raise ValueError("helper hook changed before publication")
                write_at(parent, name, data, uid=uid)
        elif expected is not None:
            with opened(path.parent, directory=True) as parent:
                try:
                    current = read_at(parent, name)[0]
                except FileNotFoundError:
                    current = None
                if current != expected[0]:
                    entry = value["files"][area + "/" + name]
                    entry["after"] = entry["before"]["sha256"] if entry["before"] else None
                    save(folder, value)
                    raise ValueError(name + " changed during setup; rerun setup")
                write_at(parent, name, data, uid=uid)
        else:
            write_safe(path, data, uid=uid)


def _restore_schedule_row(live: bytes | None, before: bytes | None, script: str, *, untouched: bool) -> bytes | None:
    def ours(value: dict) -> dict:
        return {key: row for key, row in value.items() if isinstance(row, dict) and row.get("script") == script}

    now = json.loads(live) if live is not None else {}
    old = json.loads(before) if before is not None else {}
    if not isinstance(now, dict) or not isinstance(old, dict):
        raise TypeError("invalid User Scripts schedule")
    rows, restored = ours(now), ours(old)
    if untouched or not rows or any(row.get("frequency") != "boot" for row in rows.values()) \
            or any(key in now and key not in rows for key in restored):
        return live
    for key in rows:
        del now[key]
    now.update(restored)
    return json.dumps(now, sort_keys=True).encode()


def record_intent(folder: Path, value: dict, area: str, name: str, data: bytes) -> Path:
    path = target(value, area, name)
    value["files"][area + "/" + name]["after"] = digest(data)
    save(folder, value)
    return path


def _hash(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _metadata(value: dict, area: str, name: str) -> None:
    if set(value) != {"sha256", "uid", "gid", "mode"} or not _hash(value["sha256"]):
        raise ValueError("invalid backup file metadata")
    uid, gid, mode = value["uid"], value["gid"], value["mode"]
    owners = {0, 10001} if area == "app" and name == "config.toml" else {0}
    if type(uid) is not int or uid not in owners or type(gid) is not int or not 0 <= gid < 2**32 - 1 \
            or type(mode) is not int or mode & ~0o777 or mode & 0o022 \
            or name in PRIVATE_FILES and mode & 0o077:
        raise ValueError("invalid backup file ownership or mode")


def _bound_entries(value: dict, app: Path | None, helper: Path) -> dict:
    if value.get("app") != (str(app) if app is not None else None) or value.get("helper") != str(helper):
        raise ValueError("backup does not match this installation")
    files = value.get("files")
    if not isinstance(files, dict):
        raise TypeError("invalid backup write set")
    for key in files:
        area, name = key.split("/", 1)
        target(value, area, name)
        if area in {"hook", "schedule"}:
            hook = Path(os.environ.get("SHAZZZBOT_HELPER_HOOK_DIR",
                                       "/boot/config/plugins/user.scripts/scripts/shazzzbot-helper"))
            if value.get("hook") != str(hook) \
                    or area == "schedule" and value.get("schedule") != str(hook.parent.parent):
                raise ValueError("backup hook does not match this installation")
    return files


def has_prior(folder: Path, area: str, name: str) -> bool:
    """True when the snapshot holds a digest-verified copy of the file as it was before this transaction."""
    value = manifest(folder)
    key = area + "/" + name
    if key not in value["files"]:
        return False
    with lease(value, private_area(area)) as home:
        return _backup(folder, key, value["files"][key], home) is not None


def _backup(folder: Path, key: str, entry: dict, home: int | None) -> bytes | None:
    if not isinstance(entry, dict) or set(entry) != {"before", "after"} \
            or entry["after"] is not None and not _hash(entry["after"]):
        raise ValueError("invalid backup file entry")
    before = entry["before"]
    if before is None:
        return None
    if not isinstance(before, dict):
        raise TypeError("invalid backup file metadata")
    _metadata(before, *key.split("/", 1))
    data = read_backup(folder, key, home)
    if digest(data) != before["sha256"]:
        raise ValueError("backup verification failed")
    return data


def verify_entries(folder: Path, value: dict, app: Path | None, helper: Path, home: int | None) -> None:
    for key, entry in _bound_entries(value, app, helper).items():
        _backup(folder, key, entry, home)


def verify_snapshot(folder: Path, app: Path | None, helper: Path) -> dict:
    value = manifest(folder)
    with lease(value, any(private_area(key.split("/", 1)[0]) for key in value["files"])) as home:
        verify_entries(folder, value, app, helper, home)
    return value


def _file_state(parent: int | None, name: str) -> tuple[dict | None, bytes | None]:
    if parent is None:
        return None, None
    try:
        uid = os.stat(name, dir_fd=parent, follow_symlinks=False).st_uid if name == "config.toml" else None
        if uid is not None and uid not in {0, 10001}:
            raise ValueError("config.toml must be owned by root or uid 10001")
        data, info = read_at(parent, name, private=name in PRIVATE_FILES, uid=uid)
    except FileNotFoundError:
        return None, None
    return {"sha256": digest(data), "uid": info.st_uid, "gid": info.st_gid, "mode": stat.S_IMODE(info.st_mode)}, data


def _inode(fd: int | None) -> list[int] | None:
    if fd is None:
        return None
    info = os.fstat(fd)
    return [info.st_dev, info.st_ino]


def _restore_parent(stack: ExitStack, path: Path, area: str, home: int | None) -> int | None:
    if area == "helper":
        return require_home(home)
    try:
        return stack.enter_context(opened(path.parent, directory=True))
    except FileNotFoundError:
        return None


def _restore_metadata(key: str, before: dict | None, data: bytes | None, parent: int | None) -> dict | None:
    from tools.setup_config import has_api_key

    if before is None or data is None:
        return None
    if key == "app/.env" and has_api_key(data):
        mode = 0o700 if before["mode"] == 0o700 and parent is not None and vfat(parent) else 0o600
        return {**before, "mode": mode}
    return before


def _canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _restore_context(folder: Path, app: Path | None, helper: Path, scope: str) -> tuple[dict, dict]:
    bound = helper_binding() is not None
    if scope not in ({"helper-only"} if bound else {"app", "helper"}):
        raise ValueError("invalid recovery set")
    value = manifest(folder)
    files = _bound_entries(value, app, helper)
    if scope == "app" and "app_data" in value:
        from tools.setup_data import check_progress

        check_progress(folder, value)
    return value, {key: entry for key, entry in files.items()
                   if bound or (key.startswith("app/") == (scope == "app"))}


def check_restore_binding(folder: Path, app: Path | None, helper: Path) -> None:
    _bound_entries(manifest(folder), app, helper)


def plan_restore(folder: Path, app: Path | None, helper: Path, scope: str) -> dict:
    value, files = _restore_context(folder, app, helper, scope)
    rows = {}
    with lease(value, any(private_area(key.split("/", 1)[0]) for key in files)) as home:
        for key, entry in files.items():
            area, name = key.split("/", 1)
            path = target(value, area, name)
            try:
                with ExitStack() as stack:
                    parent = _restore_parent(stack, path, area, home)
                    before = _backup(folder, key, entry, home)
                    live, live_data = _file_state(parent, path.name)
                    desired = _restore_metadata(key, entry["before"], before, parent)
                    merged = None
                    present = live["sha256"] if live is not None else None
                    prior = desired["sha256"] if desired is not None else None
                    untouched = entry["after"] == prior
                    if area == "schedule" and (untouched or present not in {prior, entry["after"]}):
                        result = _restore_schedule_row(live_data, before, value["hook"] + "/script",
                                                       untouched=untouched)
                        desired = live
                        if result != live_data and result is not None and live is not None:
                            merged = result.decode()
                            desired = {**live, "sha256": digest(result)}
                    elif present not in {prior, entry["after"]}:
                        raise ValueError("file changed outside this transaction")
                    if parent is None and desired is not None:
                        raise ValueError("target directory is missing")
                    rows[key] = {"parent": _inode(parent), "live": live, "desired": desired, "merged": merged}
            except (OSError, ValueError, TypeError, RecursionError) as error:
                raise ValueError(f"{name}: {error}") from None
    return {"format": 1, "scope": scope, "manifest": digest(_canonical(value)), "files": rows}


def _plan_file(scope: str) -> str:
    if scope not in {"app", "helper", "helper-only"}:
        raise ValueError("invalid recovery set")
    return "restore-" + scope + ".json"


def save_restore_plan(folder: Path, app: Path | None, helper: Path, scope: str) -> str:
    data = _canonical(plan_restore(folder, app, helper, scope))
    write_restore_plan(folder, scope, data)
    return digest(data)


def write_restore_plan(folder: Path, scope: str, data: bytes) -> None:
    name = _plan_file(scope)
    binding = helper_binding()
    if binding is None:
        write_safe(folder / name, data)
    else:
        with binding.opened() as home:
            write_at(home, binding.relative(folder) + "/" + name, data)


def read_restore_plan(folder: Path, scope: str, expected: str) -> dict:
    name = _plan_file(scope)
    binding = helper_binding()
    if binding is None:
        data = read_safe(folder / name, private=True)
    else:
        with binding.opened() as home:
            data = read_at(home, binding.relative(folder) + "/" + name, private=True)[0]
    if digest(data) != expected:
        raise ValueError("recovery plan digest mismatch")
    return formats.load(json.loads(data), "recovery plan", 1)


def previous_data_binds(folder: Path, value: dict, app: Path) -> dict[str, str]:
    from tools.setup_data import previous_binds

    pointer = value["files"].get("app/.setup-data")
    if pointer is not None:
        old_pointer = _backup(folder, "app/.setup-data", pointer, None)
    else:
        try:
            old_pointer = read_safe(app / ".setup-data", private=True)
        except FileNotFoundError:
            old_pointer = None
    return previous_binds(folder, old_pointer)


def stage_restore_launch(folder: Path, app: Path, helper: Path, expected: str,
                         destination: Path, compose: str, role: str) -> None:
    if compose not in {"compose.yaml", "compose.relay.yaml"} or role not in {"bot", "relay"}:
        raise ValueError("invalid recovery launch files")
    value = manifest(folder)
    names = (compose, ".env", "config.toml") if role == "bot" else (compose, ".env")
    binds = previous_data_binds(folder, value, app) if "app_data" in value else {}
    stage_app_preimages(folder, app, helper, read_restore_plan(folder, "app", expected), destination, names,
                        compose=compose, binds=binds)


def stage_app_preimages(folder: Path, app: Path, helper: Path, plan: dict, destination: Path,
                        names: tuple[str, ...], *, compose: str = "", binds: dict | None = None) -> None:
    apply_restore(folder, app, helper, "app", plan, check=True)
    value = manifest(folder)
    with opened(destination, directory=True) as target_fd:
        if os.fstat(target_fd).st_mode & 0o077:
            raise ValueError("recovery launch staging must be private")
        for name in names:
            key = "app/" + name
            if key in plan["files"]:
                data = _backup(folder, key, value["files"][key], None)
                if data is None:
                    raise ValueError(f"previous {name} is unavailable")
            else:
                data = read_safe(app / name, private=name in PRIVATE_FILES)
            if name == compose and binds:
                from tools.setup_layout import restore_data_binds

                data = restore_data_binds(data.decode(), binds).encode()
            write_at(target_fd, name, data)


def apply_restore(folder: Path, app: Path | None, helper: Path, scope: str, plan: dict, *, verify: bool = False,
                  check: bool = False) -> None:
    value, files = _restore_context(folder, app, helper, scope)
    rows = plan.get("files")
    if plan.get("scope") != scope or plan.get("manifest") != digest(_canonical(value)) \
            or not isinstance(rows, dict) or rows.keys() != files.keys():
        raise ValueError("recovery plan does not match this backup")
    with ExitStack() as stack:
        home = stack.enter_context(lease(value, any(private_area(key.split("/", 1)[0]) for key in files)))
        targets = {}
        for key, entry in files.items():
            area, name = key.split("/", 1)
            path = target(value, area, name)
            row = rows[key]
            parent = _restore_parent(stack, path, area, home)
            before = _backup(folder, key, entry, home)
            live, _ = _file_state(parent, path.name)
            desired = row["desired"]
            if _inode(parent) != row["parent"] or live != desired and (verify or live != row["live"]):
                raise ValueError(f"{name} changed outside this transaction")
            data = row["merged"].encode() if row["merged"] is not None else before
            if desired is not None:
                _metadata(desired, area, name)
                if desired != row["live"] and (data is None or digest(data) != desired["sha256"]):
                    raise ValueError(f"{name} recovery bytes do not match")
            targets[key] = (path, area, data)
        if check or verify:
            return
        for key, (path, area, data) in targets.items():
            row = rows[key]
            desired = row["desired"]
            with ExitStack() as current_stack:
                current_home = current_stack.enter_context(lease(value, True)) if area == "helper" else home
                parent = _restore_parent(current_stack, path, area, current_home)
                current, _ = _file_state(parent, path.name)
                if _inode(parent) != row["parent"]:
                    raise ValueError(f"{path.name} directory changed during recovery")
                if current == desired:
                    continue
                if current != row["live"] or parent is None:
                    raise ValueError(f"{path.name} changed outside this transaction")
                if desired is None:
                    unlink_at(parent, path.name)
                elif data is not None:
                    write_at(parent, path.name, data, uid=desired["uid"], gid=desired["gid"], mode=desired["mode"])
                else:
                    # Unreachable: the plan loop refuses missing bytes unless the file is current. reviewed 2026-11
                    raise ValueError(f"{path.name} recovery bytes are missing")  # pragma: no cover
        for key, (path, area, _) in targets.items():
            with ExitStack() as current_stack:
                current_home = current_stack.enter_context(lease(value, True)) if area == "helper" else home
                parent = _restore_parent(current_stack, path, area, current_home)
                if _inode(parent) != rows[key]["parent"] \
                        or _file_state(parent, path.name)[0] != rows[key]["desired"]:
                    raise ValueError(f"could not verify restored {path.name}")


def restore_snapshot(folder: Path, app: Path | None, helper: Path, *, helper_changed: bool = False) -> None:
    scopes: tuple[str, ...]
    if helper_binding() is not None:
        scopes = ("helper-only",)
    else:
        scopes = ("app", "helper") if helper_changed else ("app",)
    plans = [plan_restore(folder, app, helper, scope) for scope in scopes]
    for scope, plan in zip(scopes, plans, strict=True):
        apply_restore(folder, app, helper, scope, plan)


def scoped_restore(action: str, folder: Path, app: Path | None, helper: Path, scope: str, expected: str = "") -> None:
    if action == "restore-plan":
        print(save_restore_plan(folder, app, helper, scope))
    else:
        apply_restore(folder, app, helper, scope, read_restore_plan(folder, scope, expected),
                      check=action == "restore-check", verify=action == "restore-verify")
