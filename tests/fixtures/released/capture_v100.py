"""Capture an unmodified v1.0.0 install in a network-disabled Docker sandbox."""

import argparse
import hashlib
import json
import os
import shutil
import stat
import sys
from pathlib import Path

from tests.released_support import (
    V100_CASES,
    V100_FIXTURES,
    V100_HELPER_HOME,
    V100_HELPER_HOOK,
    V100_HELPER_POOL,
    V100_INSTALL_ROOT,
    V100_REVISION,
    V100_TAG,
    v100_command,
    v100_environment,
    v100_install_paths,
    v100_isolated,
)
from tests.setup_shkit import run, seed_relay_files


def helper_boundary(env):
    if not V100_HELPER_POOL.is_mount() or any(V100_HELPER_POOL.iterdir()):
        raise ValueError("mount an empty ext4, XFS, Btrfs or ZFS directory at /mnt/v100fixture")
    V100_HELPER_POOL.chmod(0o755)
    os.chown(V100_HELPER_POOL, 0, 0)
    V100_HELPER_HOME.parent.mkdir(mode=0o700)
    V100_HELPER_HOOK.parent.mkdir(parents=True, mode=0o700)
    host_python = Path("/usr/bin/python3")
    if not host_python.exists():
        host_python.symlink_to(sys.executable)
    shutil.copyfile(env["SHAZZZBOT_UNRAID_MARKER"], "/etc/unraid-version")
    tool = Path("/usr/bin/testparm")
    with tool.open("x", encoding="ascii") as stream:
        stream.write("#!/bin/sh\nprintf '[global]\\n'\n")
    tool.chmod(0o755)
    bundle = Path("/capture/legacy-bundle")
    bundle.mkdir(mode=0o700)
    for name in ("helper.pyz", "shazzzbot-helper-unraid.py", "helper-unraid.json"):
        destination = bundle / name
        shutil.copyfile(V100_FIXTURES / name, destination)
        destination.chmod(0o600)
    env.update(SHAZZZBOT_APP_DIR="", SHAZZZBOT_HELPER_DIR=str(V100_HELPER_HOME),
               SHAZZZBOT_HELPER_HOOK_DIR=str(V100_HELPER_HOOK))


def relay_boundary(env):
    env["SHAZZZBOT_RELAY_ALLOW"] = "relay.example.test"
    seed_relay_files(env)


def entries(path):
    yield path
    if path.is_dir():
        yield from sorted(path.rglob("*"))


def export(path, folder, archive):
    out = folder / path
    out.mkdir()
    blobs = out / "files"
    blobs.mkdir()
    bundled = {hashlib.sha256((V100_FIXTURES / name).read_bytes()).hexdigest(): name
               for name in ("helper.pyz", "shazzzbot-helper-unraid.py", "helper-unraid.json")}
    records = []
    for target in sorted({item for root in v100_install_paths(path) for item in entries(root)}):
        info = target.lstat()
        record = {"path": str(target), "uid": info.st_uid, "gid": info.st_gid, "mode": stat.S_IMODE(info.st_mode)}
        if stat.S_ISREG(info.st_mode):
            if target == V100_HELPER_HOME / "api.key":
                raw = b"v100-helper-fixture-key-placeholder\n"
                record["synthetic"] = True
            else:
                raw = target.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            record["sha256"] = digest
            if digest in bundled:
                record["release_asset"] = bundled[digest]
            else:
                (blobs / digest).write_bytes(raw)
        elif not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"unsupported fixture entry: {target}")
        records.append(record)
    (out / "SOURCE").write_text(json.dumps({
        "tag": V100_TAG, "revision": V100_REVISION,
        "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "command": ["bash", "setup.sh", *v100_command(path)], "entries": records,
    }, indent=2) + "\n")
    owner = folder.stat()
    for target in entries(out):
        os.chown(target, owner.st_uid, owner.st_gid)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="git archive --prefix=shazzzbot/ v1.0.0")
    parser.add_argument("path", choices=V100_CASES)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not v100_isolated() or not all(Path(p).is_mount() for p in ("/capture", "/tmp", args.output)):
        parser.error("run in a disposable rootful container with private /capture and /tmp mounts and an output bind")
    root = V100_INSTALL_ROOT / args.path
    V100_INSTALL_ROOT.mkdir(mode=0o700)
    root.mkdir(mode=0o700)
    env = v100_environment(root, args.archive)
    role, method = V100_CASES[args.path]
    if role == "helper":
        helper_boundary(env)
    elif role == "relay":
        relay_boundary(env)
    result = run(env, *v100_command(args.path), stdin="y\ny\nn\n" if role == "helper" else "")
    if result.returncode:
        lines = result.stdout + result.stderr
        print(lines.replace(env["SHAZZZBOT_DISCORD_TOKEN"], "<test token>"), file=sys.stderr)
        return result.returncode
    if role == "helper":
        if not (V100_HELPER_HOOK / "script").is_file():
            raise ValueError("tagged installer did not publish the enabled helper hook")
    else:
        app = Path(env["SHAZZZBOT_APP_DIR"])
        state = json.loads((app / ".setup-state").read_bytes())
        expected = {"format": 1, "role": role, "method": method,
                    "ref": V100_REVISION if method == "compose-build" else V100_TAG}
        if state != expected or not (root / "running-image").is_file():
            raise ValueError("tagged installer did not leave the expected running install")
    export(args.path, args.output, args.archive)
    print(f"Captured {V100_TAG} {args.path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
