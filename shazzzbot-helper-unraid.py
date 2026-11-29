#!/usr/bin/env python3
from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import stat
import sys
import time
from pathlib import Path

from shazzzbot.helper.generation_handoff import preserve_draft, replace_private, replay_generation
from shazzzbot.helper.hooktrust import (
    RECOVERY_FIELD,
    generation_pending,
    parse_hook,
    pinned_config,
    read_generation,
    read_generation_entry,
    read_live_config,
    trust_archive,
    trust_digest,
    update_lock,
)

HOME = None
HOOK = None
TRUST_FORMAT = None
PINS = None
CONFIG_SHA256 = None
MOUNTINFO = Path("/proc/self/mountinfo")
MAX_BYTES = 1024**2
WORK = Path("/tmp/shazzzbot-helper")
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}
ENTRY = "shazzzbot-helper-unraid.py"


def mounted(home: Path) -> bool:
    if not home.is_absolute() or len(home.parts) != 5 or home.parts[1] != "mnt" \
            or home.parts[2] in {"user", "user0", "disks", "remotes"} or home.parts[3] != "appdata" \
            or re.fullmatch(r"disk[0-9]+", home.parts[2]) is not None or ".." in home.parts:
        raise ValueError("helper home must be on a real pool under appdata")
    with MOUNTINFO.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("mount information exceeds its size limit")
    pool = str(Path(*home.parts[:3]))
    for row in data.decode().splitlines():
        fields = row.split()
        if len(fields) < 10 or fields[4] != pool or "-" not in fields:
            continue
        index = fields.index("-")
        if len(fields) > index + 3 and fields[index + 1] in {"xfs", "btrfs", "zfs", "ext4"} \
                and "rw" in fields[5].split(",") and "rw" in fields[index + 3].split(","):
            return True
    return False


def directory(path: Path, *, home: bool = False, allow_sticky_leaf: bool = False) -> int:
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("invalid helper path")
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for index, name in enumerate(path.parts[1:], 1):
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            try:
                item = os.fstat(child)
                public = home and index in {2, 3}
                leaf = home and index == len(path.parts) - 1
                sticky = (index < len(path.parts) - 1 or allow_sticky_leaf) \
                    and item.st_uid == 0 and item.st_mode & stat.S_ISVTX
                if not public and (item.st_uid != 0 or leaf and stat.S_IMODE(item.st_mode) != 0o700
                                   or not leaf and item.st_mode & 0o022 and not sticky):
                    raise ValueError("helper directory ownership or permissions are invalid")
            except BaseException:
                os.close(child)
                raise
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def read(root: int, name: str) -> tuple[int, bytes]:
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=root)
    try:
        item = os.fstat(fd)
        if not stat.S_ISREG(item.st_mode) or item.st_uid != 0 or item.st_mode & 0o077:
            raise ValueError("helper file ownership or permissions are invalid")
        with os.fdopen(os.dup(fd), "rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError("helper file exceeds its size limit")
        return fd, data
    except BaseException:
        os.close(fd)
        raise


def document(root: int, name: str) -> dict:
    fd, data = read(root, name)
    os.close(fd)
    result = json.loads(data)
    if not isinstance(result, dict):
        raise TypeError("helper document must be an object")
    return result


def header(value: dict, kind: str) -> dict:
    if not isinstance(value, dict):
        raise TypeError(kind + " must be an object")
    number = value.get("format")
    if type(number) is not int or number < 1:
        raise ValueError(kind + ": invalid format")
    if number != 1:
        raise ValueError(kind + ": written by a newer Shazzzbot")
    return value


def read_bytes(root: int, name: str) -> bytes:
    fd, data = read(root, name)
    os.close(fd)
    return data


def verify_legacy_entry(root: int) -> None:
    manifest = header(document(root, "helper-unraid.json"), "helper platform manifest")
    entries = manifest.get("files")
    record = entries.get(ENTRY) if isinstance(entries, dict) else None
    if manifest.get("platform") != "unraid" \
            or not isinstance(record, dict) or set(record) != {"sha256", "size"} \
            or not isinstance(record["sha256"], str) or re.fullmatch(r"[0-9a-f]{64}", record["sha256"]) is None \
            or type(record["size"]) is not int or not 0 < record["size"] <= MAX_BYTES:
        raise ValueError("invalid helper platform manifest")
    entry_fd, source = read(root, ENTRY)
    os.close(entry_fd)
    if len(source) != record["size"] or not hmac.compare_digest(hashlib.sha256(source).hexdigest(), record["sha256"]):
        raise ValueError("helper platform entry does not match its manifest")


def enabled(hook: Path) -> bool:
    folder = directory(hook.parent.parent.parent)
    try:
        schedule = document(folder, "schedule.json")
    finally:
        os.close(folder)
    return any(isinstance(row, dict) and row.get("frequency") == "boot" and row.get("script") == str(hook)
               for row in schedule.values())


def active(root: int, home: Path, hook: Path, *, provisional: str | None = None) -> dict:
    identity = header(document(root, ".identity.json"), "helper identity")
    if set(identity) != {"format", "install_id", "hook", "hook_sha256", "active"} \
            or identity.get("active") is not True or identity.get("hook") != str(hook) \
            or not isinstance(identity.get("install_id"), str) \
            or re.fullmatch(r"[0-9a-f]{32}", identity["install_id"]) is None:
        raise ValueError("helper installation is not active")
    folder = directory(hook.parent)
    try:
        fd, body = read(folder, hook.name)
        os.close(fd)
        digest = identity.get("hook_sha256")
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise ValueError("invalid helper hook identity")
        trust = parse_hook(body, str(home), str(hook), install_id=identity["install_id"])
    finally:
        os.close(folder)
    if not enabled(hook):
        raise ValueError("helper startup hook is not enabled")
    if trust["TRUST_FORMAT"] == 2:
        if hashlib.sha256(body).hexdigest() != digest:
            raise ValueError("helper generation launcher changed")
        read_generation_entry(root, trust, read_bytes)
        pending = generation_pending(root, provisional, selector=None if trust["PENDING"]
                                     else trust.get(RECOVERY_FIELD))
        if trust["PENDING"] != pending:
            raise ValueError("helper generation recovery is pending")
        candidate, data = read_generation(root, trust["ACTIVE"], read_bytes)
        cfg = header(json.loads(data), "helper config")
        if cfg.get("key_file") != str(home / "api.key") or cfg.get("socket") != str(WORK / "socket/helper.sock") \
                or cfg.get("installation_policy") != str(home / "policy.json"):
            raise ValueError("helper configuration leaves its private home")
        read_bytes(root, "api.key")
        cfg.update(_trust=trust, _identity=identity, _generation_archive=candidate)
        return cfg
    if provisional is not None:
        raise ValueError("helper startup does not support provisional readiness")
    verify_legacy_entry(root)
    live = read_live_config(root, read_bytes)
    config_data = pinned_config(root, trust["CONFIG_SHA256"], live, read_bytes)
    cfg = header(json.loads(config_data), "helper config")
    if cfg.get("key_file") != str(home / "api.key") or cfg.get("socket") != str(WORK / "socket/helper.sock") \
            or cfg.get("installation_policy") != str(home / "policy.json"):
        raise ValueError("helper configuration leaves its private home")
    fd, _key = read(root, "api.key")
    os.close(fd)
    cfg.update(_trust=trust, _identity=identity, _hook_body=body,
               _config_restore=config_data if config_data != live else None,
               _config_current_sha=hashlib.sha256(live).hexdigest() if live is not None else None)
    return cfg


def policy_value(root: int, home: Path) -> dict:
    policy = header(document(root, "policy.json"), "helper policy")
    if set(policy) not in ({"format", "artifact", "sha256", "config"},
                          {"format", "artifact", "sha256", "config", "previous_sha256"}) \
            or policy.get("artifact") != str(home / "helper.pyz") or policy.get("config") != str(home / "config.json"):
        raise ValueError("invalid helper policy")
    if not all(isinstance(policy[key], str) and re.fullmatch(r"[0-9a-f]{64}", policy[key])
               for key in ("sha256", "previous_sha256") if key in policy):
        raise ValueError("invalid helper pin")
    return policy


def archive(root: int, home: Path, pins: list[str]) -> int:
    policy_value(root, home)
    for name in ("helper.pyz", "helper.pyz.prev"):
        try:
            fd, data = read(root, name)
        except (OSError, ValueError):
            continue
        try:
            trust_archive(data, pins)
        except ValueError:
            os.close(fd)
            continue
        else:
            os.lseek(fd, 0, os.SEEK_SET)
            return fd
    raise ValueError("no verified helper archive is available")


def workdir(gid: int = 10001) -> None:
    if type(gid) is not int or not 0 <= gid <= 4294967294:
        raise ValueError("invalid helper socket group")
    parent = directory(WORK.parent, allow_sticky_leaf=True)
    try:
        try:
            os.mkdir(WORK.name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
        fd = os.open(WORK.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            item = os.fstat(fd)
            if item.st_uid != 0 or item.st_mode & 0o022:
                raise ValueError("helper working directory must be root-owned without group/other writes")
            # Root-owned private work directories require owner traversal. reviewed 2026-11
            # bearer:disable python_lang_file_permissions
            # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
            os.fchmod(fd, 0o700)
            for name, mode in (("runtime", 0o700), ("socket", 0o750)):
                try:
                    os.mkdir(name, mode, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    info = os.fstat(child)
                    if info.st_uid != 0 or info.st_mode & 0o022:
                        raise ValueError("helper work subdirectory is not trusted")
                    os.fchmod(child, mode)
                    if name == "socket":
                        os.fchown(child, 0, gid)
                finally:
                    os.close(child)
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def publish(data: bytes) -> int:
    root = directory(WORK / "runtime")
    name = ".helper." + os.urandom(8).hex()
    try:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o700, dir_fd=root)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, "helper.pyz", src_dir_fd=root, dst_dir_fd=root)
        os.fsync(root)
        return os.open("helper.pyz", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=root)
    finally:
        try:
            os.unlink(name, dir_fd=root)
        except FileNotFoundError:
            pass
        os.close(root)


def reconcile(root: int, home: Path, hook: Path, cfg: dict, digest: str) -> None:
    folder = directory(hook.parent)
    try:
        fd, body = read(folder, hook.name)
        os.close(fd)
    finally:
        os.close(folder)
    if body != cfg["_hook_body"] or document(root, ".identity.json") != cfg["_identity"]:
        raise ValueError("helper generation changed during startup")
    policy = policy_value(root, home)
    policy["sha256"] = digest
    others = [pin for pin in cfg["_trust"]["PINS"] if pin != digest]
    if others:
        policy["previous_sha256"] = others[0]
    else:
        policy.pop("previous_sha256", None)
    if cfg["_config_restore"] is not None:
        current = read_live_config(root, read_bytes)
        digest_now = hashlib.sha256(current).hexdigest() if current is not None else None
        if digest_now != cfg["_config_current_sha"]:
            raise ValueError("helper config changed during startup")
        if current is not None:
            preserve_draft(root, current, read_bytes)
            if read_live_config(root, read_bytes) != current:
                raise ValueError("helper config changed during startup")
        replace_private(root, "config.json", cfg["_config_restore"], replace=current is not None)
        logging.getLogger(__name__).debug("Restored config.json from the verified flash baseline")
    if document(root, "policy.json") != policy:
        replace_private(root, "policy.json", json.dumps(policy).encode())
    identity = dict(cfg["_identity"])
    identity["hook_sha256"] = hashlib.sha256(body).hexdigest()
    if identity != cfg["_identity"]:
        replace_private(root, ".identity.json", json.dumps(identity).encode())


def seal_hook(body: bytes) -> int:
    fd = os.memfd_create("verified-helper-hook", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        with os.fdopen(os.dup(fd), "wb") as stream:
            stream.write(body)
        os.lseek(fd, 0, os.SEEK_SET)
        seals = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SEAL
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, seals)
        return fd
    except BaseException:
        os.close(fd)
        raise


def recover_at_boot(root: int, home: Path, hook: Path) -> tuple[bool | None, int | None]:
    def recovery_directory(path: Path) -> int:
        parts = path.parts
        if len(parts) >= 5 and parts[1] == "mnt" and parts[3] == "appdata" and parts[2] not in {"user", "user0"} \
                and mounted(Path(*parts[:5])):
            return directory(path, home=True)
        return directory(path)

    try:
        socket_dir = directory(WORK / "socket")
    except FileNotFoundError:
        workdir()
    else:
        os.close(socket_dir)
    lock = update_lock(str(WORK / "socket"))
    try:
        logging.basicConfig(level=logging.DEBUG if os.environ.get("SHAZZZBOT_SETUP_DEBUG") == "1" else logging.INFO,
                            format="%(levelname)s: %(message)s")
        previous: list[bytes] = []
        result = replay_generation(root, home, hook, read=read_bytes, directory=recovery_directory,
                                   write=replace_private, on_predecessor=previous.append)
        if result is False and previous and document(root, ".identity.json")["active"] and enabled(hook):
            logging.getLogger(__name__).debug("Boot replay prepared a sealed predecessor hook")
            return result, seal_hook(previous[0])
        return result, None
    finally:
        os.close(lock)


def launch(home: Path, hook: Path, timeout: float = 30, options: list[str] | None = None) -> bool:
    if os.geteuid() != 0:
        raise ValueError("helper hook requires root")
    options = options or []
    if options not in ([], ["--check"]) and not (len(options) == 2 and options[0] == "--update"
                                                and re.fullmatch(r"[0-9a-f]{64}", options[1])):
        raise ValueError("invalid helper hook option")
    inherited = os.environ.pop("SHAZZZBOT_HELPER_UPDATE_LOCK_FD", None)
    provisional = os.environ.pop("SHAZZZBOT_HELPER_PROVISIONAL_SHA256", None)
    committed_hook = os.environ.pop("SHAZZZBOT_HELPER_COMMITTED_HOOK_SHA256", None)
    if provisional is not None and inherited is None:
        raise ValueError("provisional helper startup requires the installer lock")
    if (provisional is None) != (committed_hook is None):
        raise ValueError("provisional helper startup requires both digests")
    deadline = time.monotonic() + timeout
    while not mounted(home):
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)
    root = directory(home, home=True)
    try:
        if provisional is None and inherited is None and TRUST_FORMAT == 2:
            replayed, predecessor = recover_at_boot(root, home, hook)
            if replayed is False:
                if predecessor is None:
                    return False
                try:
                    os.set_inheritable(predecessor, True)
                    # Fixed Bash reads only the sealed, verified hook; options are allowlisted. reviewed 2026-11
                    # bearer:disable python_lang_code_injection
                    os.execve("/bin/bash", ["/bin/bash", f"/proc/self/fd/{predecessor}", *options], ENV)
                finally:
                    os.close(predecessor)
                return True
        first = active(root, home, hook) if provisional is None else active(root, home, hook, provisional=provisional)
        info = os.fstat(root)
        original_inode = (info.st_dev, info.st_ino)
    finally:
        os.close(root)
    workdir(first.get("socket_gid", 10001))
    lock = update_lock(str(WORK / "socket"), inherited)
    root = None
    fd = None
    try:
        root = directory(home, home=True)
        info = os.fstat(root)
        if (info.st_dev, info.st_ino) != original_inode:
            raise ValueError("helper home changed during startup")
        cfg = active(root, home, hook) if provisional is None else active(root, home, hook, provisional=provisional)
        if cfg["_identity"]["install_id"] != first["_identity"]["install_id"]:
            raise ValueError("helper install identity changed during startup")
        trust = cfg["_trust"]
        binding = {}
        if trust["TRUST_FORMAT"] == 2:
            if options and options != ["--check"]:
                raise ValueError("update helper generations with setup.sh --helper-only")
            data = cfg["_generation_archive"]
            descriptor = trust["ACTIVE"]
            config_digest = descriptor["config_sha256"]
            binding["SHAZZZBOT_HELPER_GENERATION"] = descriptor["id"]
            if provisional is not None:
                binding["SHAZZZBOT_HELPER_PROVISIONAL_SHA256"] = provisional
                binding["SHAZZZBOT_HELPER_COMMITTED_HOOK_SHA256"] = trust_digest(committed_hook)
        else:
            fd = archive(root, home, trust["PINS"])
            with os.fdopen(os.dup(fd), "rb") as stream:
                data = stream.read(MAX_BYTES + 1)
            os.close(fd)
            fd = None
            reconcile(root, home, hook, cfg, hashlib.sha256(data).hexdigest())
            config_digest = trust["CONFIG_SHA256"]
        fd = publish(data)
        os.close(root)
        root = None
        os.chdir(WORK)
        os.set_inheritable(fd, True)
        env = {**ENV, "HOME": str(WORK), "TMPDIR": str(WORK), "XDG_CACHE_HOME": str(WORK / "cache"),
               "XDG_CONFIG_HOME": str(WORK / "config"), "XDG_DATA_HOME": str(WORK / "data"),
               "SHAZZZBOT_HELPER_ARCHIVE_FD": str(fd),
               "SHAZZZBOT_HELPER_CONFIG_SHA256": config_digest, **binding}
        os.close(lock)
        lock = None
        # Executes the SHA-256-verified archive from a private RAM fd. reviewed 2026-11
        # bearer:disable python_lang_code_injection
        os.execve("/usr/bin/python3", ["/usr/bin/python3", "-I", "-B", f"/proc/self/fd/{fd}",
                  "--config", str(home / "config.json"), *options], env)
        return True
    finally:
        if fd is not None:
            os.close(fd)
        if root is not None:
            os.close(root)
        if lock is not None:
            os.close(lock)


def main() -> None:
    logging.basicConfig(level=logging.DEBUG if os.environ.get("SHAZZZBOT_SETUP_DEBUG") == "1" else logging.INFO,
                        format="%(levelname)s: %(message)s")
    try:
        home = Path(os.path.abspath(__file__)).parent if HOME is None else Path(HOME)
        hook = Path("/boot/config/plugins/user.scripts/scripts/shazzzbot-helper/script") if HOOK is None else Path(HOOK)
        if not home.is_absolute() or not hook.is_absolute():
            raise TypeError("helper hook has no installation")
        if not launch(home, hook, options=sys.argv[1:]):
            print("helper storage is not mounted; nothing started", file=sys.stderr)
    except (OSError, ValueError, TypeError, KeyError):
        raise SystemExit("helper hook refused") from None


if __name__ == "__main__":
    main()
