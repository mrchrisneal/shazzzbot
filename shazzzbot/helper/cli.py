from __future__ import annotations

import argparse
import asyncio
import errno
import hashlib
import json
import logging
import os
import re
import stat
import sys
from pathlib import Path

from . import (
    config,
    files,
    footprint,
    formats,
    generation_ready,
    generations,
    hooktrust,
    installation,
    platforms,
    server,
    updates,
)
from .constants import MAX_UPDATE


def artifact_path() -> Path:
    return Path(os.path.abspath(str(getattr(globals().get("__loader__"), "archive", __file__))))


def bind_artifact(cfg: dict, loaded: Path, *, checking: bool = False) -> Path:
    canonical = footprint.home(cfg) / "helper.pyz"
    archive_fd = os.environ.pop("SHAZZZBOT_HELPER_ARCHIVE_FD", "")
    match = re.fullmatch(r"/proc/self/fd/([0-9]+)", str(loaded))
    if archive_fd and (not archive_fd.isdecimal() or not match or int(archive_fd) != int(match[1])):
        raise ValueError("loaded helper archive descriptor does not match")
    executable = footprint.ensure_workdir() / "runtime/helper.pyz"
    if match:
        fd = int(match[1])
        if fd < 3:
            raise ValueError("invalid helper archive descriptor")
        os.set_inheritable(fd, False)
        info = os.fstat(fd)
        with files.trusted_open(executable) as current:
            expected = os.fstat(current)
            if (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino):
                raise ValueError("loaded helper archive is outside its RAM runtime")
    elif checking and loaded.is_relative_to(footprint.WORK):
        with files.trusted_open(loaded) as source:
            fd = os.dup(source)
        info = os.fstat(fd)
    else:
        raise ValueError("start the helper through its startup hook")
    if info.st_uid != 0 or info.st_mode & 0o077 or not stat.S_ISREG(info.st_mode):
        raise ValueError("loaded helper archive must be private and root-owned")
    data = os.pread(fd, MAX_UPDATE + 1, 0)
    if len(data) > MAX_UPDATE:
        raise ValueError("loaded helper archive is too large")
    cfg["_loaded_archive_fd"] = fd
    cfg["_loaded_file"] = str(executable)
    cfg["_loaded_sha256"] = hashlib.sha256(data).hexdigest()
    if "_generation" in cfg:
        installation.readiness_guard(cfg)
        descriptor = cfg["_generation"]
        hooktrust.trust_archive(data, [descriptor["archive_sha256"]], expected_format=descriptor["archive_format"])
    else:
        installation.policy(cfg, canonical, active=not checking)
        pins = [cfg["_loaded_sha256"]]
        if not checking:
            trust = hooktrust.parse_hook(footprint.read_hook(footprint.HOOK), str(footprint.home(cfg)),
                                        str(footprint.HOOK))
            pins = trust["PINS"]
        hooktrust.trust_archive(data, pins)
    return canonical


def trial(path: Path, handoff: dict) -> None:
    if os.geteuid() != 0 or path.name != "config.json":
        raise ValueError("invalid helper trial configuration")
    loaded = re.fullmatch(r"/proc/self/fd/([0-9]+)", str(artifact_path()))
    if loaded is None or int(loaded[1]) < 3:
        raise ValueError("helper trial archive descriptor is missing")
    home = footprint.resolve_home(path.parent)
    descriptor = handoff["generation"]
    with footprint.open_home(home) as fd:
        info = os.fstat(fd)
        if handoff["inode"] != [info.st_dev, info.st_ino] \
                or footprint.identity(fd)["install_id"] != handoff["install_id"]:
            raise ValueError("helper trial installation changed")
        archive, data = generations.select(fd, descriptor)
        if os.pread(int(loaded[1]), MAX_UPDATE + 1, 0) != archive:
            raise ValueError("helper trial archive changed")
        key = footprint.read_at(fd, "api.key", 4096).strip()
    if re.fullmatch(rb"[A-Za-z0-9_-]{32,}", key) is None:
        raise ValueError("invalid helper trial key")
    platform = platforms.detect()
    cfg = config._parse_config(home / "config.json", platform, data)
    asyncio.run(platform.ensure_safe(cfg["accept_flash_share"]))
    generation_ready.serve_trial(descriptor, key, handoff["parent"], handoff["parent_start"])


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description="Local signed host actions over a Unix socket", allow_abbrev=False)
    parser.add_argument("--config", type=Path, default=None)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--update", metavar="SHA256")
    mode.add_argument("--trial-fd", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    expected = os.environ.pop("SHAZZZBOT_HELPER_CONFIG_SHA256", None)
    preparation = os.environ.pop("SHAZZZBOT_HELPER_PREPARE_FD", None)
    generation = os.environ.pop("SHAZZZBOT_HELPER_GENERATION", None)
    provisional = os.environ.pop("SHAZZZBOT_HELPER_PROVISIONAL_SHA256", None)
    committed_hook = os.environ.pop("SHAZZZBOT_HELPER_COMMITTED_HOOK_SHA256", None)
    phase = "platform"
    try:
        if args.trial_fd is not None:
            phase = "trial"
            if args.trial_fd < 3 or args.config is None or preparation is not None \
                    or generation is not None or provisional is not None or committed_hook is not None:
                raise ValueError("invalid helper trial handoff")
            with os.fdopen(args.trial_fd, "rb") as channel:
                handoff = channel.read(4097)
            if len(handoff) > 4096:
                raise ValueError("helper trial handoff is too large")
            trial(args.config, json.loads(handoff))
            return
        platform = platforms.detect()
        phase = "config"
        config_path = args.config or footprint.resolve_home(footprint.DEFAULT_HOME) / "config.json"
        if generation is None:
            if provisional is not None or committed_hook is not None:
                raise ValueError("invalid provisional helper startup")
            cfg, key = config.load_config(config_path, platform, expected, checking=args.check)
        else:
            if args.update or preparation is not None:
                raise ValueError("invalid helper generation options")
            cfg, key = config.load_config(config_path, platform, expected, generation=generation,
                                          provisional=provisional, committed_hook=committed_hook)
        phase = "artifact"
        if preparation is not None and (not preparation.isdecimal() or int(preparation) < 3
                                        or args.check or args.update):
            raise ValueError("invalid helper preparation descriptor")
        path = bind_artifact(cfg, artifact_path(), checking=args.check or preparation is not None)
        if preparation is not None:
            phase = "prepare"
            updates.prepare(cfg, int(preparation))
        phase = "workdir"
        os.chdir(footprint.ensure_workdir())
        if args.check:
            phase = "check"
            enabled = " ".join(["hello", *cfg["enabled"]])
            print(f"enabled: {enabled} (profile: {cfg['profile']})", flush=True)
            print("available read families: " + " ".join(sorted(platform.readonly)), flush=True)
        elif args.update:
            phase = "update"
            updates.update(cfg, path, args.update)
        else:
            phase = "policy"
            if generation is None:
                installation.policy(cfg, path)
            phase = "serve"
            helper = server.Helper(cfg, key, path, platform)
            if asyncio.run(server.serve(helper)):
                phase = "reexec"
                cfg, _ = config.load_config(config_path, platform, cfg["_config_sha256"])
                updates.restart_hook(cfg)
    except updates.ParentLost:
        if preparation is None:
            print("helper failed: phase=" + phase + " ParentLost", file=sys.stderr, flush=True)
            raise SystemExit(1) from None
        try:
            updates.restart_hook(cfg)
        except (OSError, ValueError, TypeError) as error:
            print("helper failed: phase=recovery " + type(error).__name__, file=sys.stderr, flush=True)
            raise SystemExit(1) from None
    except formats.FormatError as exc:
        print(f"helper failed: phase={phase} FormatError {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1) from None
    except (ValueError, OSError, KeyError, TypeError, SyntaxError, AttributeError) as exc:
        code = f" errno={errno.errorcode.get(exc.errno, 'UNKNOWN')}" \
            if isinstance(exc, OSError) and exc.errno is not None else ""
        print(f"helper failed: phase={phase} {type(exc).__name__}{code}", file=sys.stderr, flush=True)
        raise SystemExit(1) from None
