from __future__ import annotations

import fcntl
import hashlib
import io
import json
import logging
import os
import re
import stat
import time
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import PurePosixPath

TRUST_FORMAT = 1
HOOK_LIMIT = 65536
HOOK_FIELDS = ("TRUST_FORMAT", "HOME", "HOOK", "PINS", "CONFIG_SHA256")
GENERATION_FIELDS = ("TRUST_FORMAT", "HOME", "HOOK", "INSTALL_ID", "ENTRY_SHA256", "ACTIVE", "PRIOR", "PENDING")
RECOVERY_FIELD = "RECOVERY_SHA256"
ARCHIVE_LIMIT = 1024 * 1024
GENERATION_ROOT = "generations"
HANDOFF = "generation.json"


class NoPinnedConfig(ValueError):
    pass


def declares_format(body: bytes, version: int | None = None) -> bool:
    name = b"TRUST_FORMAT = "
    if version is None:
        return any(line.startswith(name) for line in body.splitlines())
    return name + str(version).encode("ascii") in body.splitlines()


def trust_digest(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("invalid helper trust digest")
    return value


def read_live_config(home: int, read_bytes: Callable[[int, str], bytes]) -> bytes | None:
    try:
        return read_bytes(home, "config.json")
    except FileNotFoundError:
        logging.getLogger(__name__).debug("config.json absent")
        return None
    except (OSError, ValueError) as error:
        logging.getLogger(__name__).debug("config.json failed the private read (%s)", type(error).__name__)
        raise


def pinned_config(home: int, pin: str, live: bytes | None, read_bytes: Callable[[int, str], bytes]) -> bytes:
    pin = trust_digest(pin)
    log = logging.getLogger(__name__)
    if live is not None:
        if hashlib.sha256(live).hexdigest() == pin:
            log.debug("Selected config.json because it matches the flash pin")
            return live
        log.debug("config.json failed the flash digest check")
    try:
        mirror = read_bytes(home, "config.pinned.json")
    except FileNotFoundError:
        log.debug("config.pinned.json absent")
    except (OSError, ValueError) as error:
        log.debug("config.pinned.json failed the private read (%s)", type(error).__name__)
        raise
    else:
        if hashlib.sha256(mirror).hexdigest() == pin:
            log.debug("Selected config.pinned.json because it matches the flash pin")
            return mirror
        log.debug("config.pinned.json failed the flash digest check")
    raise NoPinnedConfig("no verified helper config baseline matching the flash pin")


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("duplicate helper trust field")
        result[name] = value
    return result


def _generation(value: object, *, prior: bool = False) -> str:
    if not isinstance(value, dict) or set(value) != {"id", "archive_format", "archive_sha256", "config_sha256"}:
        raise ValueError("invalid helper generation")
    identifier = value["id"]
    if not isinstance(identifier, str) or re.fullmatch(r"[0-9a-f]{32}", identifier) is None:
        raise ValueError("invalid helper generation ID")
    version = value["archive_format"]
    if type(version) is not int or version not in ((0, 1, 2) if prior else (2,)):
        raise ValueError("invalid helper generation archive format")
    trust_digest(value["archive_sha256"])
    trust_digest(value["config_sha256"])
    return identifier


def _generation_hook(rows: dict, install_id: str | None) -> None:
    if set(rows) - {RECOVERY_FIELD} != set(GENERATION_FIELDS):
        raise ValueError("invalid helper generation trust fields")
    if RECOVERY_FIELD in rows:
        trust_digest(rows[RECOVERY_FIELD])
    if type(rows["PENDING"]) is not bool:
        raise ValueError("invalid helper generation commit state")
    for name in ("HOME", "HOOK"):
        value = rows[name]
        if not isinstance(value, str):
            raise TypeError("invalid helper trust paths")
        path = PurePosixPath(value)
        if path.anchor != "/" or path == PurePosixPath("/") or ".." in path.parts \
                or str(path) != value or any(ord(c) < 32 for c in value):
            raise ValueError("invalid helper trust paths")
    owner = rows["INSTALL_ID"]
    if not isinstance(owner, str) or re.fullmatch(r"[0-9a-f]{32}", owner) is None \
            or owner != install_id:
        raise ValueError("invalid helper trust install ID")
    trust_digest(rows["ENTRY_SHA256"])
    active = _generation(rows["ACTIVE"])
    if rows["PRIOR"] is not None and _generation(rows["PRIOR"], prior=True) == active:
        raise ValueError("duplicate helper generation ID")


def parse_hook(body: bytes, home: str, hook: str, *, install_id: str | None = None) -> dict:
    if len(body) > HOOK_LIMIT:
        raise ValueError("helper hook exceeds its size limit")
    rows: dict = {}
    for line in body.decode("utf-8").splitlines():
        name, separator, value = line.partition(" = ")
        if separator and (name in HOOK_FIELDS or name in GENERATION_FIELDS or name == RECOVERY_FIELD):
            if name in rows:
                raise ValueError("duplicate helper trust field")
            try:
                rows[name] = json.loads(value, object_pairs_hook=_unique_object)
            except RecursionError:
                raise ValueError("invalid helper trust field") from None
    version = rows.get("TRUST_FORMAT")
    if type(version) is not int or version not in (1, 2):
        raise ValueError("invalid helper trust format")
    if rows.get("HOME") != home or rows.get("HOOK") != hook:
        raise ValueError("helper trust paths changed")
    if version == 2:
        _generation_hook(rows, install_id)
        return rows
    if set(rows) != set(HOOK_FIELDS):
        raise ValueError("invalid helper trust format")
    pins = rows["PINS"]
    if not isinstance(pins, list) or not 1 <= len(pins) <= 2:
        raise ValueError("invalid helper trust pins")
    for pin in pins:
        trust_digest(pin)
    if len(set(pins)) != len(pins):
        raise ValueError("duplicate helper trust pin")
    trust_digest(rows["CONFIG_SHA256"])
    return rows


def replace_hook(body: bytes, home: str, hook: str, pins: list[str], config_sha256: str) -> bytes:
    parse_hook(body, home, hook)
    changes = {"PINS": pins, "CONFIG_SHA256": config_sha256}
    result = b"".join((name + " = " + json.dumps(changes[name], separators=(",", ":")) + "\n").encode()
                      if (name := line.decode().partition(" = ")[0]) in changes else line
                      for line in body.splitlines(keepends=True))
    parse_hook(result, home, hook)
    return result


def trust_archive(data: bytes, pins: list[str], *, expected_format: int = 1) -> str:
    if not 1 <= len(data) <= ARCHIVE_LIMIT or type(expected_format) is not int or expected_format not in (0, 1, 2):
        raise ValueError("invalid helper archive size or trust format")
    digest = hashlib.sha256(data).hexdigest()
    if digest not in pins:
        raise ValueError("helper archive is not pinned by flash")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
            if len(names) != len(set(names)):
                raise ValueError("duplicate helper archive member in trust format check")
            if expected_format == 0 and "TRUST_FORMAT" not in names:
                return digest
            marker = archive.getinfo("TRUST_FORMAT")
            if expected_format == 0 or marker.file_size != 2:
                raise ValueError("helper archive has no supported trust format")
            with archive.open(marker) as stream:
                if stream.read(3) != f"{expected_format}\n".encode("ascii"):
                    raise ValueError("helper archive has no supported trust format")
    except (zipfile.BadZipFile, KeyError, RuntimeError) as error:
        raise ValueError("helper archive has no supported trust format") from error
    return digest


@contextmanager
def generation_dir(parent: int, name: str, *, create: bool = False) -> Iterator[int]:
    if name != GENERATION_ROOT and re.fullmatch(r"[0-9a-f]{32}", name) is None:
        raise ValueError("invalid helper generation ID")
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            if name != GENERATION_ROOT:
                raise
        os.fsync(parent)
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700 or info.st_dev != os.fstat(parent).st_dev:
            raise ValueError("unsafe helper generation directory")
        yield fd
    finally:
        os.close(fd)


def read_generation(home: int, descriptor: dict, read_bytes: Callable[[int, str], bytes]) -> tuple[bytes, bytes]:
    identifier = _generation(descriptor, prior=True)
    with generation_dir(home, GENERATION_ROOT) as root, generation_dir(root, identifier) as folder:
        archive = read_bytes(folder, "helper.pyz")
        config = read_bytes(folder, "config.json")
    trust_archive(archive, [descriptor["archive_sha256"]], expected_format=descriptor["archive_format"])
    if hashlib.sha256(config).hexdigest() != descriptor["config_sha256"]:
        raise ValueError("helper generation configuration changed")
    return archive, config


def read_generation_entry(home: int, trust: dict, read_bytes: Callable[[int, str], bytes]) -> bytes:
    identifier = _generation(trust["ACTIVE"])
    with generation_dir(home, GENERATION_ROOT) as root, generation_dir(root, identifier) as folder:
        entry = read_bytes(folder, "shazzzbot-helper-unraid.py")
    if len(entry) > HOOK_LIMIT or hashlib.sha256(entry).hexdigest() != trust["ENTRY_SHA256"]:
        raise ValueError("helper generation entry changed")
    return entry


def generation_pending(home: int, provisional: str | None = None, *, selector: str | None = None) -> bool:
    try:
        fd = os.open("transactions", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=home)
    except FileNotFoundError:
        return False
    try:
        info = os.fstat(fd)
        if info.st_uid != 0 or info.st_mode & 0o077:
            raise ValueError("unsafe helper transaction directory")
        if selector is not None:
            try:
                handoff = os.open(HANDOFF, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            except FileNotFoundError:
                return False
            with os.fdopen(handoff, "rb") as stream:
                info = os.fstat(stream.fileno())
                if info.st_uid != 0 or info.st_mode & 0o077 or not stat.S_ISREG(info.st_mode):
                    raise ValueError("unsafe helper generation handoff")
                data = stream.read(ARCHIVE_LIMIT + 1)
            if len(data) > ARCHIVE_LIMIT:
                raise ValueError("helper generation handoff is too large")
            if hashlib.sha256(data).hexdigest() != selector:
                return False
        try:
            marker = os.open("pending", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except FileNotFoundError:
            return False
        with os.fdopen(marker, "rb") as stream:
            info = os.fstat(stream.fileno())
            if provisional is None or info.st_uid != 0 or info.st_mode & 0o077 or not stat.S_ISREG(info.st_mode):
                raise ValueError("helper generation recovery is pending")
            data = stream.read(4097)
        if len(data) > 4096 or hashlib.sha256(data).hexdigest() != provisional:
            raise ValueError("helper generation recovery marker changed")
        return True
    finally:
        os.close(fd)


def update_lock(folder: str, inherited: str | None = None, timeout: float = 30) -> int:
    parent = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    lock = None
    try:
        info = os.fstat(parent)
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("unsafe helper update directory")
        lock = os.open("update.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
        info = os.fstat(lock)
        if info.st_uid != 0 or info.st_mode & 0o077 or not stat.S_ISREG(info.st_mode):
            raise ValueError("unsafe helper update lock")
        if inherited is not None:
            if not inherited.isdecimal() or int(inherited) < 3:
                raise ValueError("invalid inherited helper update lock")
            source = int(inherited)
            other = os.fstat(source)
            if (info.st_dev, info.st_ino) != (other.st_dev, other.st_ino):
                raise ValueError("inherited helper update lock changed")
            os.close(lock)
            lock = os.dup(source)
            os.set_inheritable(source, False)
        end = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise TimeoutError("helper update lock timed out") from None
                time.sleep(min(0.05, max(0, end - time.monotonic())))
        result, lock = lock, None
        return result
    finally:
        if lock is not None:
            os.close(lock)
        os.close(parent)
