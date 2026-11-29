"""Verified storage primitives for an installer data generation."""
from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import stat
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from shazzzbot.helper import footprint, formats
from shazzzbot.helper.recovery_journal import TXN
from tools import setup_detect, setup_ledger
from tools.setup_files import opened, read_at, read_safe, trusted, write_at

LOG = logging.getLogger(__name__)
POINTER = ".setup-data"
HEADROOM = 64 * 1024 * 1024
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NOATIME
FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_NOATIME
STOPPED = {"created", "exited", "dead"}
INSTALL_ID = re.compile(r"[0-9a-f]{32}")
CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
MOUNT_ESCAPE = re.compile(r"\\([0-7]{3})")
MountTable = dict[int, tuple[str, Path, Path]]
SHARES = {"user", "user0"}
UPGRADE_MOUNT = Path("/run/shazzzbot-upgrade")
SPANS_POOLS = ("Appdata spans multiple pools. Move this install and its data to one pool in Unraid, "
               "then rerun setup.sh --dir /mnt/<pool>/appdata/<name>.")


def _path(value: object) -> Path:
    if not isinstance(value, str) or not value.startswith("/") or not value.isprintable() \
            or value.startswith("//") or os.path.normpath(value) != value:
        raise ValueError("invalid absolute data path")
    return Path(value)


def _identifier(value: str) -> None:
    if INSTALL_ID.fullmatch(value) is None:
        raise ValueError("invalid data installation ID")


def _name(value: object) -> str:
    if isinstance(value, str) and (value == "data" or value.startswith("data.") and TXN.fullmatch(value[5:])):
        return value
    raise ValueError("invalid data generation name")


def _inode(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _id(value: object) -> tuple[int, int]:
    if not isinstance(value, list) or len(value) != 2 or any(type(item) is not int or item < 0 for item in value):
        raise ValueError("invalid data directory identity")
    return value[0], value[1]


@dataclass(frozen=True)
class Generation:
    name: str
    outer: tuple[int, int]
    data: tuple[int, int]

    def path(self, app: Path) -> Path:
        root = app / self.name
        return root if self.name == "data" else root / "data"

    @classmethod
    def load(cls, value: object) -> Generation:
        if not isinstance(value, dict) or set(value) != {"name", "outer", "data"}:
            raise ValueError("invalid data generation identity")
        return cls(_name(value["name"]), _id(value["outer"]), _id(value["data"]))


@contextmanager
def _directory(parent: int, name: str) -> Iterator[int]:
    fd = os.open(name, DIR_FLAGS, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _new_directory(parent: int, name: str) -> Iterator[int]:
    os.mkdir(name, 0o700, dir_fd=parent)
    with _directory(parent, name) as fd:
        info = os.fstat(fd)
        if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700 \
                or setup_ledger._mount_id(fd) != setup_ledger._mount_id(parent) or os.listdir(fd):
            raise ValueError("new data clone directory is not empty and trusted")
        yield fd


def _outer(parent: int, fd: int) -> os.stat_result:
    info = os.fstat(fd)
    if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o711:
        raise ValueError("untrusted managed data generation directory")
    if setup_ledger._mount_id(fd) != setup_ledger._mount_id(parent):
        raise ValueError("managed data generation is on a different mount")
    return info


@contextmanager
def _store(app_fd: int, name: str, uid: int) -> Iterator[tuple[Generation, int]]:
    with _directory(app_fd, _name(name)) as outer:
        info = os.fstat(outer)
        if name == "data":
            trusted(info, directory=True, uid=uid)
            yield Generation(name, _inode(info), _inode(info)), outer
            return
        info = _outer(app_fd, outer)
        with _directory(outer, "data") as fd:
            child = os.fstat(fd)
            trusted(child, directory=True, uid=uid)
            if setup_ledger._mount_id(fd) != setup_ledger._mount_id(outer):
                raise ValueError("managed data directory is on a different mount")
            yield Generation(name, _inode(info), _inode(child)), fd


def _verify(app_fd: int, generation: Generation, uid: int) -> None:
    with _store(app_fd, generation.name, uid) as (actual, _):
        if actual != generation:
            raise ValueError(f"data generation {generation.name} changed identity")


def _pointer(raw: bytes, install_id: str) -> tuple[Generation, Generation]:
    pointer = formats.load(json.loads(raw), "data generation pointer", 1)
    if set(pointer) != {"format", "install_id", "active", "prior"} or pointer["install_id"] != install_id:
        raise ValueError("data generation pointer belongs to another installation")
    selected, prior = Generation.load(pointer["active"]), Generation.load(pointer["prior"])
    if selected.name == "data" or selected.name == prior.name or selected.data == prior.data:
        raise ValueError("invalid active and prior data generations")
    return selected, prior


def _selection(app_fd: int, install_id: str, uid: int) -> tuple[Generation, Generation | None]:
    _identifier(install_id)
    try:
        raw, _ = read_at(app_fd, POINTER, private=True)
    except FileNotFoundError:
        with _store(app_fd, "data", uid) as (legacy, _):
            return legacy, None
    selected, prior = _pointer(raw, install_id)
    _verify(app_fd, selected, uid)
    _verify(app_fd, prior, uid)
    return selected, prior


def active(app: Path, install_id: str, mounted: Path, uid: int = 10001) -> Generation:
    with opened(app, directory=True) as fd:
        selected, _ = _selection(fd, install_id, uid)
        if resolve_deployed_bind(app, mounted) != selected.path(app):
            raise ValueError("deployed /data bind differs from the recorded data generation")
    LOG.debug("Selected data generation %s: %s agrees with deployed /data", selected.name,
              "legacy layout" if selected.name == "data" else "verified pointer")
    return selected


def _share_parts(path: Path) -> tuple[str, ...]:
    if not path.is_relative_to(footprint.MNT):
        return ()
    parts = path.relative_to(footprint.MNT).parts
    return parts if parts and parts[0] in SHARES else ()


def _unraid_mounts(*, shares: bool = False) -> dict[str, int]:
    result = {}
    for line in footprint._read(footprint.MOUNTINFO).decode().splitlines():
        before, separator, after = line.partition(" - ")
        fields, filesystem = before.split(), after.split()
        if not separator or len(fields) < 6 or len(filesystem) < 3:
            raise ValueError("invalid mount information")
        path = Path(footprint._unescape(fields[4]))
        if shares:
            eligible = path.name in SHARES and filesystem[0] == "fuse.shfs"
        else:
            eligible = bool(re.fullmatch(r"disk[1-9][0-9]*", path.name)) and filesystem[0] in footprint.POOL_TYPES
        if path.parent != footprint.MNT or not eligible or "rw" not in fields[5].split(","):
            continue
        if path.name in result:
            raise ValueError("ambiguous Unraid appdata mount")
        result[path.name] = int(fields[0])
    return result


def array_ancestor(path: Path) -> bool:
    if not path.is_relative_to(footprint.MNT):
        return False
    parts = path.relative_to(footprint.MNT).parts
    if len(parts) not in {1, 2} or len(parts) == 2 and parts[1] != "appdata" \
            or re.fullmatch(r"disk[1-9][0-9]*", parts[0]) is None:
        return False
    mount_id = _unraid_mounts().get(parts[0])
    if mount_id is None:
        raise ValueError("array appdata disk is not mounted")
    with opened(footprint.MNT, directory=True) as fd, _directory(fd, parts[0]) as disk:
        if setup_ledger._mount_id(disk) != mount_id:
            raise ValueError("array appdata mount changed")
    return True


def _locations(path: Path) -> set[str]:
    try:
        value = os.getxattr(path, "system.LOCATION", follow_symlinks=False).decode().strip()
    except OSError as error:
        if error.errno in {errno.ENOENT, errno.ENODATA, errno.ENOTSUP}:
            return set()
        raise
    return {Path(item).relative_to(footprint.MNT).parts[0] if item.startswith(str(footprint.MNT) + "/")
            else item.split("/", 1)[0] for item in re.split(r"[,\s]+", value) if item}


def resolve_app_share(requested: Path) -> Path:
    parts = _share_parts(requested)
    if not parts:
        return requested
    if len(parts) != 3 or parts[1] != "appdata" or any(char in parts[2] for char in ":,\\"):
        raise ValueError("app home must be /mnt/<pool>/appdata/<name>")
    share, _, leaf = parts
    if (mount_id := _unraid_mounts(shares=True).get(share)) is None:
        raise ValueError("the Unraid appdata share is not mounted")
    with opened(footprint.MNT, directory=True) as root, _directory(root, share) as alias:
        if setup_ledger._mount_id(alias) != mount_id:
            raise ValueError("the Unraid appdata share mount changed")
        try:
            with _directory(alias, "appdata"):
                pass
        except FileNotFoundError:
            pass
    try:
        if not stat.S_ISDIR(requested.lstat().st_mode):
            raise ValueError("the appdata share entry is not a directory")
    except FileNotFoundError:
        pass
    caches, disks = footprint.mounted_pools(), _unraid_mounts()
    eligible = disks if share == "user0" else {**caches, **disks}
    located = _locations(requested)
    if len(located) > 1:
        raise ValueError(SPANS_POOLS)
    if located - eligible.keys():
        raise ValueError("appdata location does not identify a mounted real pool")
    present = set()
    for pool in caches.keys() | disks.keys():
        candidate = footprint.MNT / pool / "appdata" / leaf
        try:
            with opened(candidate, directory=True):
                present.add(pool)
        except FileNotFoundError:
            continue
    if len(located | present) > 1:
        raise ValueError(SPANS_POOLS)
    if present and present <= eligible.keys() and located <= present:
        selected = present
    elif os.path.lexists(requested) or located:
        raise ValueError("cannot verify the real appdata directory")
    elif share == "user":
        return footprint.resolve_home(requested)
    else:
        selected = _locations(requested.parent) & eligible.keys()
    if len(selected) != 1:
        raise ValueError("appdata pool is ambiguous; pass --dir /mnt/<pool>/appdata/<name>")
    real = footprint.MNT / selected.pop() / "appdata" / leaf
    LOG.debug("Resolved appdata share to %s", real)
    return real


def resolve_deployed_bind(app: Path, source: Path) -> Path:
    parts = _share_parts(source)
    if not parts:
        return source
    if len(parts) < 3:
        raise ValueError("deployed bind does not name an appdata path")
    real = resolve_app_share(footprint.MNT.joinpath(*parts[:3]))
    if real != app:
        raise ValueError("deployed bind does not share the verified appdata pool")
    mode = source.lstat().st_mode
    if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
        raise ValueError("deployed appdata bind is not a regular file or directory")
    locations = _locations(source)
    if locations - {real.parent.parent.name}:
        raise ValueError(SPANS_POOLS)
    return real.joinpath(*parts[3:])


def _aliases(path: Path) -> set[Path]:
    parts = path.parts
    if len(parts) >= 4 and parts[:2] == ("/", "mnt") and parts[3] == "appdata":
        return {path, *(Path("/mnt", pool, *parts[3:]) for pool in ("user", "user0"))}
    return {path}


def _overlap(left: Path, right: Path) -> bool:
    return any(a == b or a in b.parents or b in a.parents for a in _aliases(left) for b in _aliases(right))


def _under(path: Path, root: Path) -> bool:
    return any(a == b or b in a.parents for a in _aliases(path) for b in _aliases(root))


def _mount_table() -> MountTable:
    def unescape(value: str) -> Path:
        return Path(MOUNT_ESCAPE.sub(lambda match: chr(int(match[1], 8)), value))

    mounts = {}
    for line in setup_ledger.MOUNTINFO.read_text().splitlines():
        identifier, _, device, root, point, *_ = line.split()
        mounts[int(identifier)] = (device, unescape(root), unescape(point))
    return mounts


def _backing(path: Path, mounts: MountTable) -> tuple[str, Path]:
    path = path.resolve()
    for location in (path, *path.parents):
        try:
            fd = os.open(location, os.O_PATH | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        try:
            device, root, mountpoint = mounts[setup_ledger._mount_id(fd)]
            return device, root / path.relative_to(mountpoint)
        except (KeyError, ValueError):
            raise ValueError("cannot verify the backing mount for a data path") from None
        finally:
            os.close(fd)
    raise ValueError("cannot find a backing mount for a data path")


def _source(value: object) -> Path:
    source = _path(value)
    return source if source.parts[:3] in {("/", "mnt", "user"), ("/", "mnt", "user0")} else source.resolve()


def _mounts(row: dict, *, resolve: bool = True) -> Iterator[tuple[Path | None, Path, str, bool]]:
    for item in row["mounts"]:
        if not isinstance(item, dict) or not isinstance(item.get("Type"), str) or type(item.get("RW")) is not bool:
            raise ValueError("invalid Docker mount for data verification")
        target = _path(item.get("Destination"))
        source = None
        if item["Type"] != "tmpfs" or item.get("Source"):
            source = (_source if resolve else _path)(item.get("Source"))
        yield source, target, item["Type"], item["RW"]


def _writers(rows: list[dict], source: Path, exempt: str = "", *, referenced: bool = False) -> None:
    mounts = _mount_table()
    device, root = _backing(source, mounts)
    checked = {}
    for row in rows:
        live = row["running"] or row["state"] not in STOPPED
        if row["id"] == exempt or not (live or referenced):
            continue
        for mount, _, _, writable in _mounts(row):
            if mount is None or not (live and writable or referenced):
                continue
            if mount not in checked:
                volume, path = _backing(mount, mounts)
                child = volume == device and (path == root or root in path.parents)
                parent = volume == device and path in root.parents
                checked[mount] = (_overlap(mount, source) or child or parent, _under(mount, source) or child)
            overlaps, inside = checked[mount]
            if live and writable and overlaps or referenced and inside:
                raise ValueError(f"Docker container {row['id'][:12]} can access {source}; data operation refused")


def _container_mount(row: dict, target: Path, expected: Path, writable: bool) -> None:
    mounts = [entry for entry in _mounts(row, resolve=False)
              if entry[1] == target or target in entry[1].parents or entry[1] in target.parents]
    if mounts != [(expected, target, "bind", writable)]:
        raise ValueError(f"deployed {target} is not the expected bind")


def _data_relative(value: object, key: str, *, root: bool = False) -> Path:
    try:
        relative = _path(value).relative_to("/data")
    except ValueError:
        raise ValueError(f"{key} must stay under the writable /data bind") from None
    if relative == Path(".") and not root:
        raise ValueError(f"{key} must name a file under /data")
    return relative


def _layout(role: str, config: bytes, env: dict[str, str]) -> tuple[set[Path], set[Path]]:
    from shazzzbot import migrate, schema

    heartbeat = _data_relative(env.get("HEARTBEAT", "/data/heartbeat"), "HEARTBEAT")
    relay = _data_relative(env.get("RELAY_DIR", "/data"), "RELAY_DIR", root=True)
    ephemeral = {heartbeat.with_name(heartbeat.name + suffix) for suffix in ("", ".tmp", ".trial", ".trial.tmp")}
    if role == "relay":
        credentials = {relay / name for name in ("api.key", "cert.pem", "key.pem")}
        _check_ephemeral(credentials, ephemeral)
        return credentials, ephemeral
    if role != "bot" or env.get("SHAZZZBOT_CONFIG", "/config/config.toml") != "/config/config.toml":
        raise ValueError("cannot verify the bot config path used by the container")
    try:
        values, _ = migrate.config(tomllib.loads(config.decode()))
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("cannot read the data paths in config.toml") from None
    state = _data_relative(values.get("state_file", schema.default("config", "state_file")), "state_file")
    ephemeral.add(heartbeat.parent / "shazzzbot-api/admitted")
    stored = {state, *(state.parent / name for name in ("perms.json", "history.db", "history.db-wal",
                                                       "history-api.db", "history-api.db-wal",
                                                       "history.db.bad", "history-api.db.bad",
                                                       "apps.json", "apps-api.json", "config-overrides.json",
                                                       "preview-login.json"))}
    _check_ephemeral(stored, ephemeral)
    return stored, ephemeral | {state.parent / name for name in ("history.db-shm", "history-api.db-shm")}


def _check_ephemeral(stored: set[Path], ephemeral: set[Path]) -> None:
    if any(a == b or a in b.parents or b in a.parents or
           (a.name == "preview-login.json" and any(
               part.parent == a.parent and part.match("preview-password-*.txt") for part in (b, *b.parents)
           )) for a in stored for b in ephemeral):
        raise ValueError("readiness paths conflict with persisted data")


def _old_container(rows: list[dict], identifier: str, install_id: str) -> dict:
    if CONTAINER_ID.fullmatch(identifier) is None:
        raise ValueError("invalid previous app container ID")
    for row in rows:
        if row["id"] == identifier and (row["labels"] or {}).get("org.shazzzbot.install") == install_id:
            return row
    raise ValueError("the previous app container is missing or belongs to another installation")


def _apart(source: Path, backup_root: Path, helper: Path) -> None:
    mounts = _mount_table()
    device, origin = _backing(source, mounts)
    for item in (backup_root, helper):
        path = _path(str(item))
        volume, directory = _backing(path, mounts)
        if _overlap(path, source) or _overlap(path.resolve(), source) or volume == device and (
                directory == origin or directory in origin.parents or origin in directory.parents):
            raise ValueError("data generation overlaps backup or helper storage")


@dataclass(frozen=True)
class Estimate:
    copy_bytes: int
    required_bytes: int
    available_bytes: int
    required_inodes: int
    available_inodes: int | None


def _signature(info: os.stat_result) -> tuple[int, ...]:
    return (*_inode(info), info.st_mode, info.st_uid, info.st_gid, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _copy_file(source: int, destination: int, name: str, info: os.stat_result) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    target = os.open(name, flags, 0o600, dir_fd=destination)
    with os.fdopen(target, "wb") as out, os.fdopen(os.dup(source), "rb") as stream:
        remaining = info.st_size
        while remaining:
            chunk = stream.read(min(1024 * 1024, remaining))
            if not chunk:
                raise ValueError("data file shrank during copy")
            out.write(chunk)
            remaining -= len(chunk)
        if stream.read(1):
            raise ValueError("data file grew during copy")
        out.flush()
        if out.tell() != info.st_size:
            # Unreachable: the loop writes exactly st_size bytes or raises. reviewed 2026-11
            raise ValueError("data file changed length during copy")  # pragma: no cover
        _finish(out.fileno(), info)


def _finish(fd: int, info: os.stat_result) -> None:
    os.fchown(fd, info.st_uid, info.st_gid)
    os.fchmod(fd, stat.S_IMODE(info.st_mode))
    os.utime(fd, ns=(info.st_atime_ns, info.st_mtime_ns))
    os.fsync(fd)


def _walk(source: int, mount: int, uid: int, block: int, *, relative: Path = Path("."),
          destination: int | None = None, omit: frozenset[Path] = frozenset()) -> tuple[int, int]:
    if len(relative.parts) > 128:
        raise ValueError("data store exceeds the directory depth limit")
    initial = os.fstat(source)
    size, count = block, 1
    with os.scandir(source) as entries:
        for entry in entries:
            name = entry.name
            path = relative / name
            before = entry.stat(follow_symlinks=False)
            directory = stat.S_ISDIR(before.st_mode)
            trusted(before, directory=directory, uid=before.st_uid)
            if before.st_uid not in {0, uid} or before.st_mode & 0o7000:
                raise ValueError("untrusted data file owner or mode")
            if not directory and before.st_nlink != 1:
                raise ValueError("data store contains a hard-linked file")
            child = os.open(name, DIR_FLAGS if directory else FILE_FLAGS, dir_fd=source)
            try:
                if _signature(os.fstat(child)) != _signature(before) or setup_ledger._mount_id(child) != mount:
                    raise ValueError("data entry changed or is on a nested mount")
                if directory:
                    if destination is None:
                        child_size, child_count = _walk(child, mount, uid, block, relative=path, omit=omit)
                    else:
                        with _new_directory(destination, name) as target:
                            child_size, child_count = _walk(child, mount, uid, block, relative=path,
                                                           destination=target, omit=omit)
                else:
                    child_size = block + (before.st_size + block - 1) // block * block
                    child_count = 1
                    if destination is not None and path not in omit:
                        _copy_file(child, destination, name, before)
                if _signature(os.fstat(child)) != _signature(before) \
                        or _inode(os.stat(name, dir_fd=source, follow_symlinks=False)) != _inode(before):
                    raise ValueError("data entry changed while it was being read")
                size += child_size
                count += child_count
            finally:
                os.close(child)
    if _signature(os.fstat(source)) != _signature(initial):
        raise ValueError("data directory changed while it was being read")
    if destination is not None:
        _finish(destination, initial)
    return size, count


def _estimate(app_fd: int, source_fd: int, source: Path, uid: int) -> Estimate:
    disk = os.fstatvfs(app_fd)
    block = disk.f_frsize
    if block <= 0:
        raise ValueError("cannot determine app filesystem allocation size")
    size, count = _walk(source_fd, setup_ledger._mount_id(source_fd), uid, block)
    size += 3 * block
    # btrfs and similar filesystems allocate inodes on demand and report f_files == 0.
    inodes = disk.f_favail if disk.f_files else None
    estimate = Estimate(size, size + max(HEADROOM, (size + 9) // 10), disk.f_bavail * block, count + 3, inodes)
    shown = "not reported" if inodes is None else str(inodes)
    LOG.debug("Data clone preflight at %s: %d estimated bytes, %d required, %d available, "
              "%d inodes required, %s available", source, estimate.copy_bytes, estimate.required_bytes,
              estimate.available_bytes, estimate.required_inodes, shown)
    if estimate.available_bytes < estimate.required_bytes or inodes is not None and inodes < estimate.required_inodes:
        raise ValueError(f"insufficient clone space for {source}: need {estimate.required_bytes} bytes and "
                         f"{estimate.required_inodes} inodes; have {estimate.available_bytes} bytes and "
                         f"{shown} inodes")
    return estimate


@dataclass(frozen=True)
class Preflight:
    generation: Generation
    estimate: Estimate
    omit: tuple[str, ...]
    binds: dict[str, str]


def deployed(app: Path, install_id: str, row: dict, role: str, uid: int) -> Generation:
    def source(target: Path, writable: bool) -> Path:
        mounted = [path for path, destination, _, _ in _mounts(row, resolve=False) if destination == target]
        if len(mounted) != 1 or mounted[0] is None:
            raise ValueError(f"the previous app must have one {target} bind")
        _container_mount(row, target, mounted[0], writable)
        return mounted[0]

    generation = active(app, install_id, source(Path("/data"), True), uid)
    if generation.name != "data":
        if resolve_deployed_bind(app, source(UPGRADE_MOUNT, False)) != generation.path(app).parent:
            raise ValueError("deployed proof bind does not match the active data generation")
    elif any(destination == UPGRADE_MOUNT for _, destination, _, _ in _mounts(row, resolve=False)):
        raise ValueError("legacy data must not have a generation proof bind")
    if role == "bot" and resolve_deployed_bind(app, source(Path("/config/config.toml"), False)) \
            != app / "config.toml":
        raise ValueError("deployed config.toml is not from the verified appdata directory")
    return generation


def preflight(app: Path, backup_root: Path, helper: Path, install_id: str, identifier: str, role: str,
              candidate_env: Path, candidate_config: Path | None, uid: int = 10001) -> Preflight:
    from tools.setup_data_consumer import copy_omissions, previous

    _identifier(install_id)
    if app.parts[:3] in {("/", "mnt", "user"), ("/", "mnt", "user0")}:
        raise ValueError("data cloning requires the installation's real appdata pool")
    rows = setup_detect.data_inventory()
    generation, binds = previous(app, install_id, identifier, role, uid, rows)
    source = generation.path(app)
    _apart(source, backup_root, helper)
    if identifier != "absent":
        _writers(rows, source, identifier)
    omit = copy_omissions(app, identifier, role, candidate_env, candidate_config)
    with opened(app, directory=True) as app_fd, _store(app_fd, generation.name, uid) as (bound, source_fd):
        if bound != generation:
            raise ValueError("data generation changed during preflight")
        estimate = _estimate(app_fd, source_fd, source, uid)
    return Preflight(generation, estimate, omit, binds)


def _encoded(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _progress_file(folder: Path) -> Path:
    if TXN.fullmatch(folder.name) is None:
        raise ValueError("invalid data transaction name")
    return folder.parent / f"app-data.{folder.name}.json"


def _pending(folder: Path) -> None:
    if read_safe(folder.parent / "pending", private=True) != (str(folder) + "\n").encode():
        raise ValueError("data transaction does not match the pending setup run")


def _progress_write(folder: Path, value: dict) -> None:
    path = _progress_file(folder)
    with opened(path.parent, directory=True) as fd:
        write_at(fd, path.name, _encoded(value))


def _intent(folder: Path, manifest: dict) -> dict:
    _progress_file(folder)
    intent = manifest.get("app_data")
    fields = {"format", "install_id", "snapshot", "app", "app_inode", "source", "candidate", "retired", "uid", "omit",
              "binds"}
    if not isinstance(intent, dict) or set(intent) != fields or type(intent["format"]) is not int \
            or intent["format"] != 1 or intent["snapshot"] != str(folder) or intent["app"] != manifest["app"] \
            or intent["candidate"] != "data." + folder.name:
        raise ValueError("invalid app data recovery intent")
    _identifier(intent["install_id"])
    _id(intent["app_inode"])
    _path(intent["app"])
    source = Generation.load(intent["source"])
    prior = Generation.load(intent["retired"]) if intent["retired"] is not None else None
    if source.name == intent["candidate"] or prior is not None \
            and (prior.name in {source.name, intent["candidate"]} or prior.data == source.data):
        raise ValueError("duplicate data generation identity")
    binds = intent["binds"]
    if not isinstance(binds, dict) or not {"/data"} <= binds.keys() <= {
        "/data", "/config/config.toml", str(UPGRADE_MOUNT),
    } or (str(UPGRADE_MOUNT) in binds) != (source.name != "data"):
        raise ValueError("invalid previous data bind record")
    for path in binds.values():
        _path(path)
    if type(intent["uid"]) is not int or not 0 <= intent["uid"] < 2**32 - 1 or not isinstance(intent["omit"], list) \
            or len(intent["omit"]) > 7 or not all(isinstance(name, str) for name in intent["omit"]):
        raise ValueError("invalid data copy policy")
    for name in intent["omit"]:
        _data_relative("/data/" + name, "copy omission")
    return intent


def _owner(folder: Path, app: Path, install_id: str) -> None:
    from tools.setup_files import host_identity

    raw = read_safe(folder.parent / "install-identity.json", private=True)
    owner = formats.load(json.loads(raw), "saved install identity", 1)
    if owner != {"format": 1, "host": host_identity(), "app": str(app), "install_id": install_id}:
        raise ValueError("data transaction belongs to another installation")


def _open_intent(folder: Path, value: dict) -> tuple[dict, dict]:
    intent = _intent(folder, value)
    app = Path(intent["app"])
    _owner(folder, app, intent["install_id"])
    helper = Path(value["helper"])
    _apart(Generation.load(intent["source"]).path(app), folder.parent, helper)
    _apart(app / intent["candidate"], folder.parent, helper)
    state = formats.load(json.loads(read_safe(_progress_file(folder), private=True)), "app data progress", 1)
    if set(state) - {"retiring"} != {"format", "intent", "phase", "outer", "candidate", "launch"} \
            or state["intent"] != hashlib.sha256(_encoded(intent)).hexdigest() \
            or state["phase"] not in {"absent", "created", "copying", "ready", "cleaning", "cleaned"} \
            or "retiring" in state and (state["retiring"] is not True or state["phase"] != "ready"):
        raise ValueError("app data progress does not match the bound intent")
    outer = _id(state["outer"]) if state["outer"] is not None else None
    candidate = Generation.load(state["candidate"]) if state["candidate"] is not None else None
    if candidate is not None and (candidate.name != intent["candidate"] or candidate.outer != outer) \
            or state["phase"] == "absent" and outer is not None \
            or state["phase"] == "created" and (outer is None or candidate is not None) \
            or state["phase"] in {"copying", "ready"} and candidate is None:
        raise ValueError("invalid app data copy progress")
    if not isinstance(state["launch"], dict) or state["launch"] and state["phase"] != "ready":
        raise ValueError("invalid app data launch progress")
    return intent, state


def check_progress(folder: Path, value: dict) -> None:
    _open_intent(folder, value)


def begin(folder: Path, app: Path, backup_root: Path, helper: Path, install_id: str, identifier: str, role: str,
          candidate_env: Path, candidate_config: Path | None, uid: int = 10001) -> None:
    from tools import setup_transaction as transaction

    if folder.parent != backup_root or transaction.helper_binding() is not None:
        raise ValueError("invalid app data transaction root")
    _progress_file(folder)
    _pending(folder)
    transaction.check_restore_binding(folder, app, helper)
    value = transaction.manifest(folder)
    if "app_data" in value:
        raise ValueError("data transaction already has an immutable copy intent")
    with opened(folder, directory=True) as snapshot_fd:
        for scope in ("app", "helper"):
            try:
                os.stat(transaction._plan_file(scope), dir_fd=snapshot_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise ValueError("cannot bind data copy intent after a recovery plan was saved")
    _owner(folder, app, install_id)
    if identifier == "absent":
        from tools.setup_data_launch import absent_launch

        absent_launch(folder, app, install_id, role)
    checked = preflight(app, backup_root, helper, install_id, identifier, role, candidate_env, candidate_config, uid)
    with opened(app, directory=True) as app_fd, opened(backup_root, directory=True) as backup_fd:
        source, prior = _selection(app_fd, install_id, uid)
        candidate = "data." + folder.name
        if source != checked.generation or source.name == candidate:
            raise ValueError("data generation changed before its copy intent")
        _apart(app / candidate, backup_root, helper)
        try:
            os.stat(candidate, dir_fd=app_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("data clone directory is already occupied")
        intent = {"format": 1, "install_id": install_id, "snapshot": str(folder), "app": str(app),
                  "app_inode": list(_inode(os.fstat(app_fd))), "source": asdict(source), "candidate": candidate,
                  "retired": asdict(prior) if prior is not None else None, "uid": uid, "omit": list(checked.omit),
                  "binds": checked.binds}
        state = {"format": 1, "intent": hashlib.sha256(_encoded(intent)).hexdigest(), "phase": "absent",
                 "outer": None, "candidate": None, "launch": {}}
        progress = _progress_file(folder)
        try:
            os.stat(progress.name, dir_fd=backup_fd, follow_symlinks=False)
        except FileNotFoundError:
            write_at(backup_fd, progress.name, _encoded(state))
        else:
            raise ValueError("the app data progress path is already occupied")
        transaction.save(folder, {**value, "app_data": intent})
    LOG.debug("Recorded the absent data clone target %s and bound its copy intent", candidate)


def _load(folder: Path) -> tuple[dict, dict]:
    from tools.setup_transaction import manifest

    _pending(folder)
    return _open_intent(folder, manifest(folder))


def _check_app(fd: int, intent: dict) -> None:
    if _inode(os.fstat(fd)) != _id(intent["app_inode"]):
        raise ValueError("data installation directory changed identity")


def clone(folder: Path) -> Generation:
    intent, state = _load(folder)
    if state["phase"] != "absent":
        raise ValueError("data clone has already started; recover it before retrying")
    app, uid = Path(intent["app"]), intent["uid"]
    source = Generation.load(intent["source"])
    name = intent["candidate"]
    target = app / name
    source_path = source.path(app)
    ledger = folder.parent / setup_ledger.NAME
    with opened(app, directory=True) as app_fd, _store(app_fd, source.name, uid) as (bound, origin):
        _check_app(app_fd, intent)
        if bound != source or _selection(app_fd, intent["install_id"], uid)[0] != source:
            raise ValueError("previous data generation changed before its copy")
        _writers(setup_detect.data_inventory(), source_path)
        _estimate(app_fd, origin, source_path, uid)
        rows = setup_detect.data_inventory()
        _writers(rows, source_path)
        _writers(rows, target, referenced=True)
        LOG.debug("Data clone passed the post-stop writer and capacity checks")
        with _new_directory(app_fd, name) as outer:
            # Root-owned so the bot cannot forge its commit proof; traversable so it reaches /data. reviewed 2026-11
            # bearer:disable python_lang_file_permissions
            # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
            os.fchmod(outer, 0o711)  # nosec B103 -- fixed generation directory mode; reviewed 2026-11
            outer_info = _outer(app_fd, outer)
            os.fsync(outer)
            os.fsync(app_fd)
            state.update(phase="created", outer=list(_inode(outer_info)))
            _progress_write(folder, state)
            if not setup_ledger.record(ledger, intent["install_id"], str(target), "created") \
                    or not setup_ledger.created(ledger, intent["install_id"], str(target)):
                raise ValueError("cannot verify the data clone ownership record")
            if _inode(os.stat(name, dir_fd=app_fd, follow_symlinks=False)) != _inode(outer_info):
                raise ValueError("data clone root changed before copying")
            with _new_directory(outer, "data") as destination:
                initial = os.fstat(origin)
                os.fchown(destination, initial.st_uid, initial.st_gid)
                os.fsync(outer)
                generation = Generation(name, _inode(outer_info), _inode(os.fstat(destination)))
                state.update(phase="copying", candidate=asdict(generation))
                _progress_write(folder, state)
                LOG.debug("Copying into verified data clone %s", name)
                _walk(origin, setup_ledger._mount_id(origin), uid, os.fstatvfs(app_fd).f_frsize,
                      destination=destination, omit=frozenset(Path(item) for item in intent["omit"]))
                os.fsync(outer)
                os.fsync(app_fd)
            _verify(app_fd, generation, uid)
            _verify(app_fd, source, uid)
            rows = setup_detect.data_inventory()
            _writers(rows, source_path)
            _writers(rows, target, referenced=True)
            state["phase"] = "ready"
            _progress_write(folder, state)
    LOG.debug("Data clone %s is synced and ready", name)
    return generation


def verify(folder: Path) -> Generation:
    intent, state = _load(folder)
    if state["phase"] != "ready":
        raise ValueError("the transaction data clone is not ready")
    generation = Generation.load(state["candidate"])
    with opened(Path(intent["app"]), directory=True) as fd:
        _check_app(fd, intent)
        _verify(fd, generation, intent["uid"])
        _verify(fd, Generation.load(intent["source"]), intent["uid"])
    return generation


def previous_binds(folder: Path, old_pointer: bytes | None) -> dict[str, str]:
    intent, _ = _load(folder)
    app = Path(intent["app"])
    source = Generation.load(intent["source"])
    retired = intent["retired"]
    prior = Generation.load(retired) if retired is not None else None
    if old_pointer is None:
        if source.name != "data" or prior is not None:
            raise ValueError("missing previous data selection from the backup")
    elif _pointer(old_pointer, intent["install_id"]) != (source, prior):
        raise ValueError("previous data selection differs from its recorded launch")
    with opened(app, directory=True) as fd:
        _check_app(fd, intent)
        _verify(fd, source, intent["uid"])
        if prior is not None:
            _verify(fd, prior, intent["uid"])
    binds = intent["binds"]
    expected = {"/data": source.path(app), "/config/config.toml": app / "config.toml",
                str(UPGRADE_MOUNT): source.path(app).parent}
    if any(resolve_deployed_bind(app, Path(path)) != expected[target] for target, path in binds.items()):
        raise ValueError("previous mount source differs from the verified data selection")
    return binds


def cleanup(folder: Path) -> None:
    intent, state = _load(folder)
    if state.get("retiring"):
        raise ValueError("cannot roll back committed data retirement")
    app = Path(intent["app"])
    source = Generation.load(intent["source"])
    name = intent["candidate"]
    target = app / name
    install_id = intent["install_id"]
    ledger = folder.parent / setup_ledger.NAME
    with opened(app, directory=True) as fd:
        _check_app(fd, intent)
        chosen, prior = _selection(fd, install_id, intent["uid"])
        if chosen != source or (prior.name if prior is not None else None) == name:
            raise ValueError("cannot remove a data generation before restoring the previous selection")
        _writers(setup_detect.data_inventory(), target, referenced=True)
        try:
            child = os.open(name, DIR_FLAGS, dir_fd=fd)
        except FileNotFoundError:
            os.fsync(fd)
            setup_ledger.retire_entries(ledger, install_id, {str(target)})
            state.update(phase="cleaned", launch={})
            _progress_write(folder, state)
            return
        try:
            info = os.fstat(child)
            if setup_ledger._mount_id(child) != setup_ledger._mount_id(fd) or info.st_uid != 0:
                raise ValueError("data clone cleanup target is untrusted")
            if _inode(os.stat(name, dir_fd=fd, follow_symlinks=False)) != _inode(info):
                raise ValueError("data clone cleanup identity changed")
            phase = state["phase"]
            if phase != "absent" and (phase == "cleaned" or _inode(info) != _id(state["outer"])):
                raise ValueError("data clone cleanup identity changed")
            if phase == "absent" or phase == "created" and not setup_ledger.created(ledger, install_id, str(target)):
                if stat.S_IMODE(info.st_mode) not in {0o700, 0o711} or os.listdir(child):
                    raise ValueError("unrecorded data clone is not pristine; kept")
                os.rmdir(name, dir_fd=fd)
            else:
                if state["candidate"] is not None:
                    try:
                        _verify(fd, Generation.load(state["candidate"]), intent["uid"])
                    except FileNotFoundError:
                        if phase != "cleaning":
                            raise
                state.update(phase="cleaning", launch={})
                _progress_write(folder, state)
                result = setup_ledger.remove(ledger, install_id, [("tree", str(target))])
                if result != [f"removed {target}"]:
                    raise ValueError("data clone could not be removed with its ownership record")
        finally:
            os.close(child)
        os.fsync(fd)
        setup_ledger.retire_entries(ledger, install_id, {str(target)})
        state.update(phase="cleaned", launch={})
        _progress_write(folder, state)
    LOG.debug("Removed the rolled-back data clone %s", name)


def _require_lock() -> None:
    path = Path(os.environ.get("SHAZZZBOT_LOCK_FILE") or "/tmp/shazzzbot-helper/installer.lock")
    try:
        with opened(path) as current:
            if _inode(os.fstat(9)) != _inode(os.fstat(current)):
                raise ValueError("data clone requires the inherited installer lock")
        fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise ValueError("data clone requires the inherited installer lock") from None


def manage(action: str, path: Path, args: list[str]) -> None:
    if os.environ.get("SHAZZZBOT_SETUP_DEBUG") == "1":
        logging.basicConfig(level=logging.DEBUG, format="%(levelname)s: %(message)s")
    if action in {"data-register-launch", "data-verify-launch", "data-pointer", "data-check-restore", "data-restored",
                  "data-publish-admission", "data-verify-committed", "data-rollback-candidates"}:
        from tools import setup_data_launch

        setup_data_launch.manage(action, path, args)
    elif action == "data-intent" and not args:
        from tools.setup_transaction import manifest

        print(int("app_data" in manifest(path)))
    elif action == "data-resolve" and not args:
        print(resolve_app_share(_path(str(path))))
    elif action == "data-active":
        install_id, mounted, uid = args
        print(json.dumps(asdict(active(path, install_id, _path(mounted), int(uid)))))
    elif action == "data-installed":
        from tools.setup_data_consumer import previous

        install_id, identifier, role, uid = args
        generation, _ = previous(path, install_id, identifier, role, int(uid), setup_detect.data_inventory())
        print(generation.path(path))
    elif action == "data-final-config":
        from tools.setup_data_consumer import copy_omissions

        identifier, role, env, config = args
        intent, _ = _load(path)
        if list(copy_omissions(Path(intent["app"]), identifier, role, _path(env), _path(config) if config else None)) \
                != intent["omit"]:
            raise ValueError("the staged configuration changed the verified data copy policy")
        LOG.debug("Final staged configuration agrees with the recorded copy policy")
    elif action in {"data-preflight", "data-begin"}:
        if action == "data-begin":
            app, *args = args
            folder, path = path, _path(app)
        root, helper, install_id, container, role, env, config, uid = args
        selection = (path, _path(root), _path(helper), install_id, container, role,
                     _path(env), _path(config) if config else None, int(uid))
        if action == "data-begin":
            begin(folder, *selection)
        else:
            print(json.dumps(asdict(preflight(*selection))))
    elif action == "data-clone" and not args:
        _require_lock()
        print(json.dumps(asdict(clone(path))))
    elif action == "data-verify" and not args:
        print(json.dumps(asdict(verify(path))))
    elif action == "data-cleanup" and not args:
        cleanup(path)
    else:
        raise ValueError("unknown data installer operation")
