"""Install ledger: the directories setup.sh created, so --uninstall removes only those."""
from __future__ import annotations

import errno
import fnmatch
import json
import os
import re
import stat
from pathlib import Path

from shazzzbot.helper import formats
from tools.setup_files import opened, read_at, write_at

NAME = "install-ledger.json"
FORMAT = 1
FIELDS = {"path", "created", "dev", "ino"}


def _valid(target: str) -> None:
    if not 1 < len(target) <= 4096 or not target.isprintable() or not target.isascii() \
            or not target.startswith("/") or os.path.normpath(target) != target:
        raise ValueError("ledger paths must be canonical absolute directories")


def _parse(data: bytes, install_id: str) -> list[dict]:
    value = formats.load(json.loads(data), "install ledger", FORMAT)
    items = value.get("items")
    if value.get("install_id") != install_id or not isinstance(items, list):
        raise ValueError("install ledger belongs to another installation")
    for item in items:
        if not isinstance(item, dict) or set(item) != FIELDS or type(item["created"]) is not bool \
                or type(item["dev"]) is not int or type(item["ino"]) is not int or not isinstance(item["path"], str):
            raise ValueError("invalid install ledger item")
        _valid(item["path"])
    return items


def record(path: Path, install_id: str, target: str, state: str) -> bool:
    """Records a directory after it exists; the first record wins, so a retry never claims what it found."""
    if state not in {"created", "existed"}:
        raise ValueError("ledger state must be created or existed")
    _valid(target)
    info = os.stat(target, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("ledger targets must be directories")
    with opened(path.parent, directory=True) as parent:
        try:
            items = _parse(read_at(parent, path.name, private=True)[0], install_id)
        except FileNotFoundError:
            items = []
        if any(item["path"] == target for item in items):
            return False
        items.append({"path": target, "created": state == "created", "dev": info.st_dev, "ino": info.st_ino})
        value = formats.dump({"install_id": install_id, "items": items}, FORMAT)
        write_at(parent, path.name, (json.dumps(value, indent=1, sort_keys=True) + "\n").encode())
    return True


def _items(path: Path, install_id: str) -> list[dict]:
    with opened(path.parent, directory=True) as parent:
        try:
            return _parse(read_at(parent, path.name, private=True)[0], install_id)
        except FileNotFoundError:
            return []


def _owned(items: list[dict], target: str, info: os.stat_result) -> bool:
    return stat.S_ISDIR(info.st_mode) and any(
        item["path"] == target and item["created"] and (item["dev"], item["ino"]) == (info.st_dev, info.st_ino)
        for item in items)


def created(path: Path, install_id: str, target: str) -> bool:
    """True only when setup created target and the same directory is still there."""
    _valid(target)
    items = _items(path, install_id)
    try:
        return _owned(items, target, os.stat(target, follow_symlinks=False))
    except FileNotFoundError:
        return False


MOUNTINFO = Path("/proc/self/mountinfo")


def mounts_under(targets: list[str]) -> list[str]:
    """Mount points below any target; a removal never crosses them. A target may itself be a mount point."""
    points = [re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[4])
              for line in MOUNTINFO.read_text().splitlines()]
    roots = [Path(target) for target in targets]
    return sorted({point for point in points for root in roots if root in Path(point).parents})


def _mount_id(fd: int) -> int:
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return int(line.split()[1])
    raise ValueError("cannot read a directory's mount")


def _open_dir(name: str, parent: int, mount: int | None) -> int | None:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    except FileNotFoundError:
        return None
    if mount is not None and _mount_id(fd) != mount:
        os.close(fd)
        raise ValueError("removal would cross a mount")
    return fd


def _clear(fd: int, mount: int) -> None:
    for name in os.listdir(fd):
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            try:
                os.unlink(name, dir_fd=fd)
            except FileNotFoundError:
                pass
            continue
        child = _open_dir(name, fd, mount)
        if child is None:
            continue
        try:
            if (os.fstat(child).st_dev, os.fstat(child).st_ino) != (info.st_dev, info.st_ino):
                raise ValueError("directory changed during removal")
            _clear(child, mount)
        finally:
            os.close(child)
        os.rmdir(name, dir_fd=fd)


def _recorded(items: list[dict], target: str, info: os.stat_result, created: bool) -> bool:
    return stat.S_ISDIR(info.st_mode) and any(
        item["path"] == target and (item["created"] or not created)
        and (item["dev"], item["ino"]) == (info.st_dev, info.st_ino) for item in items)


def _entries(fd: int, mode: str, directory: str, pattern: str, mount: int) -> list[str]:
    results = []
    for name in fnmatch.filter(os.listdir(fd), pattern) if "*" in pattern else [pattern]:
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            os.unlink(name, dir_fd=fd)
        elif mode != "subtree":
            results.append(f"kept {directory}/{name}")
            continue
        else:
            child = _open_dir(name, fd, mount)
            if child is None:
                continue
            try:
                _clear(child, mount)
            finally:
                os.close(child)
            os.rmdir(name, dir_fd=fd)
        results.append(f"removed {directory}/{name}")
    return results


def _remove_one(items: list[dict], path: Path, mode: str, target: str) -> list[str]:
    if mode in {"entry", "subtree"}:
        directory, pattern = os.path.split(target)
        with opened(Path(directory), directory=True) as fd:
            if not _recorded(items, directory, os.fstat(fd), created=False):
                return [f"kept {target}"]
            return _entries(fd, mode, directory, pattern, _mount_id(fd))
    folder, name = os.path.split(target)
    with opened(Path(folder), directory=True) as parent:
        fd = _open_dir(name, parent, None)
        if fd is None:
            return [f"absent {target}"]
        try:
            info = os.fstat(fd)
            if not _recorded(items, target, info, created=True):
                return [f"kept {target}"]
            if mode == "tree":
                _clear(fd, _mount_id(fd))
            elif path.parent == Path(target):
                try:
                    os.unlink(path.name, dir_fd=fd)
                except FileNotFoundError:
                    pass
        finally:
            os.close(fd)
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
            raise ValueError(f"{target} changed during removal")
        try:
            os.rmdir(name, dir_fd=parent)
        except OSError as error:
            if error.errno not in {errno.ENOTEMPTY, errno.EEXIST, errno.EBUSY}:
                raise
            return [f"nonempty {target}"]
    return [f"removed {target}"]


def remove(path: Path, install_id: str, targets: list[tuple[str, str]]) -> list[str]:
    """Deletes in order, each through a descriptor whose directory matches its ledger record.

    tree and dir need a directory setup created. entry deletes the files DIR/NAME (NAME may hold *) in any
    recorded directory and keeps directories; subtree also deletes matching directories. The ledger is read
    once first, so a tree that holds it can go before a later target."""
    items = _items(path, install_id)
    if not items:
        return [f"kept {target}" for _, target in targets]
    for mode, target in targets:
        if mode not in {"tree", "dir", "entry", "subtree"}:
            raise ValueError("removal mode must be tree, dir, entry, or subtree")
        _valid(target if mode in {"tree", "dir"} else os.path.dirname(target))
        if mode in {"entry", "subtree"} and os.path.basename(target) in {"", ".", ".."}:
            raise ValueError("an entry must name something inside its directory")
    crossed = mounts_under([target if mode == "tree" else os.path.dirname(target)
                            for mode, target in targets if mode in {"tree", "subtree"}])
    if crossed:
        raise ValueError("a mount sits inside a removal target: " + " ".join(crossed))
    results: list[str] = []
    for mode, target in targets:
        results += _remove_one(items, path, mode, target)
    return results


def remove_generations(path: Path, install_id: str, root: Path, keep: set[str]) -> list[str]:
    items = _items(path, install_id)
    targets = []
    for item in items:
        target = Path(item["path"])
        if item["created"] and target.parent == root and re.fullmatch(r"[0-9a-f]{32}", target.name) \
                and target.name not in keep:
            targets.append(("tree", str(target)))
    if targets and mounts_under([str(root)]):
        raise ValueError("a mount sits inside the helper generation root")
    results = remove(path, install_id, targets)
    finished = {target for result in results if (parts := result.split(" ", 1))[0] in {"absent", "removed"}
                for target in parts[1:]}
    retire_entries(path, install_id, finished)
    return results


def retire_entries(path: Path, install_id: str, finished: set[str]) -> None:
    if finished:
        items = _items(path, install_id)
        remaining = [item for item in items if item["path"] not in finished]
        if len(items) == len(remaining):
            return
        value = formats.dump({"install_id": install_id, "items": remaining}, FORMAT)
        with opened(path.parent, directory=True) as parent:
            write_at(parent, path.name, (json.dumps(value, indent=1, sort_keys=True) + "\n").encode())
