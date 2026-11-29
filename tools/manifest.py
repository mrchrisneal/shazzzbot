"""Build, sign-check and verify files.json, the per-release list of installed files and their SHA-256."""
import argparse
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess  # nosec B404 -- fixed ssh-keygen and git argv, no shell; reviewed 2026-11
import sys
import tarfile
import tempfile
from collections.abc import Iterable, Sequence
from pathlib import Path

FORMAT = 1
PROJECT = "shazzzbot"
NAMESPACE = "shazzzbot-release"
MAX_MANIFEST = 4 * 1024 * 1024
MAX_FILES = 20000
MAX_TAR_BYTES = 1024 * 1024 * 1024
HELPER_STATIC = ("helper.pyz", "shazzzbot-helper-unraid.py", "helper-unraid.json")
INSTALL_STATIC = ("docker-proxy/haproxy.cfg",)
GENERATED = ("hook/script",)
HELPER_MUTABLE = frozenset({
    "config.json", "config.pinned.json", "api.key", "policy.json", ".identity.json", "helper.pyz.prev",
    "helper.log", "helper.log.1",
    "helper.pid", "helper.sock", "socket", "data", "cache", "config", "schedule.json", "transactions",
    "update.json", "update.result", "backups", "generations", "install-ledger.json"})
SHA = re.compile(r"[0-9a-f]{64}")
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def system_tool(name: str) -> str:
    """Absolute path of a tool from the system directories, so the caller's PATH cannot substitute it."""
    found = shutil.which(name, path=SYSTEM_PATH)
    if found is None:
        raise FileNotFoundError(errno.ENOENT, f"{name} is not installed in a system directory", name)
    return found
VERSION = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")


class Invalid(ValueError):
    pass


class BadSignature(Invalid):
    pass


def canonical(path: str) -> str:
    parts = path.split("/")
    if not path or "\\" in path or "\0" in path or any(part in ("", ".", "..") for part in parts):
        raise Invalid(f"unsafe path: {path!r}")
    return path


def _hash(stream, limit: int) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    while block := stream.read(65536):
        size += len(block)
        if size > limit:
            raise Invalid("file exceeds the size limit")
        digest.update(block)
    return digest.hexdigest(), size


def tar_files(stream, root: str = "app") -> dict[str, tuple[str, int]]:
    found: dict[str, tuple[str, int]] = {}
    total = 0
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            name = member.name.removesuffix("/")
            if name == root and member.isdir():
                continue
            name = canonical(name)
            if not name.startswith(root + "/"):
                raise Invalid(f"entry outside {root}/: {name!r}")
            if member.isdir():
                continue
            if not member.isreg():
                raise Invalid(f"not a regular file: {name}")
            if name in found or len(found) >= MAX_FILES:
                raise Invalid(f"duplicate entry or too many files: {name}")
            data = archive.extractfile(member)
            if data is None:
                raise Invalid(f"unreadable entry: {name}")
            found[name] = _hash(data, MAX_TAR_BYTES - total)
            total += found[name][1]
    return found


UNEXPECTED = ("", -1)


def dir_files(root: Path, names: Iterable[str], label: str) -> dict[str, tuple[str, int] | None]:
    found: dict[str, tuple[str, int] | None] = {}
    for name in names:
        try:
            fd = os.open(root / canonical(name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except FileNotFoundError:
            found[f"{label}/{name}"] = None
            continue
        except OSError as error:
            if error.errno != errno.ELOOP:
                raise
            found[f"{label}/{name}"] = UNEXPECTED
            continue
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                found[f"{label}/{name}"] = UNEXPECTED
                continue
            with os.fdopen(fd, "rb", closefd=False) as stream:
                found[f"{label}/{name}"] = _hash(stream, MAX_TAR_BYTES)
        finally:
            os.close(fd)
    return found


def build(app: dict[str, tuple[str, int]], helper: Path, install: Path, version: str, revision: str,
          image: str) -> dict:
    if VERSION.fullmatch(version) is None or re.fullmatch(r"[0-9a-f]{40}", revision) is None:
        raise Invalid("version must be vX.Y.Z and revision a full commit id")
    rows = {**app, **dir_files(helper, HELPER_STATIC, "helper"), **dir_files(install, INSTALL_STATIC, "install")}
    if None in rows.values() or UNEXPECTED in rows.values():
        raise Invalid("a static release file is missing or not a regular file")
    files: list[dict] = [{"path": path, "sha256": row[0], "bytes": row[1]}
                         for path, row in rows.items() if row is not None]
    files += [{"path": path, "class": "generated"} for path in GENERATED]
    return {"format": FORMAT, "project": PROJECT, "version": version, "revision": revision, "image": image,
            "roots": {"app": "/app", "helper": "helper directory", "install": "install directory",
                      "hook": "helper schedule hook"},
            "files": sorted(files, key=lambda row: row["path"])}


def dump(manifest: dict) -> bytes:
    return (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()


def load(data: bytes) -> dict:
    if len(data) > MAX_MANIFEST:
        raise Invalid("manifest is too large")
    try:
        manifest = json.loads(data)
    except ValueError as error:
        raise Invalid("manifest is not JSON") from error
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT or manifest.get("project") != PROJECT \
            or not isinstance(manifest.get("version"), str) or VERSION.fullmatch(manifest["version"]) is None \
            or not isinstance(manifest.get("files"), list) or len(manifest["files"]) > MAX_FILES:
        raise Invalid("unsupported manifest")
    seen = []
    for row in manifest["files"]:
        if not isinstance(row, dict) or not isinstance(row.get("path"), str):
            raise Invalid("bad manifest row")
        canonical(row["path"])
        if row.get("class") == "generated":
            ok = set(row) == {"path", "class"}
        else:
            ok = set(row) == {"path", "sha256", "bytes"} and isinstance(row["sha256"], str) \
                and SHA.fullmatch(row["sha256"]) is not None and type(row["bytes"]) is int and row["bytes"] >= 0
        if not ok:
            raise Invalid(f"bad manifest row: {row['path']}")
        seen.append(row["path"])
    if seen != sorted(set(seen)):
        raise Invalid("manifest paths must be unique and sorted")
    return manifest


def check_signature(data: bytes, signature: Path, signers: Path) -> None:
    with tempfile.NamedTemporaryFile() as payload:
        payload.write(data)
        payload.flush()
        with open(payload.name, "rb") as stdin:
            try:
                result = subprocess.run(  # nosec B603 -- fixed argv, system ssh-keygen; reviewed 2026-11
                    [system_tool("ssh-keygen"), "-Y", "verify", "-f", str(signers), "-I", NAMESPACE, "-n", NAMESPACE,
                     "-s", str(signature)], stdin=stdin, capture_output=True, timeout=30, check=False)
            except (OSError, subprocess.SubprocessError) as error:
                raise BadSignature("release signature verification is unavailable or timed out") from error
    if result.returncode != 0:
        raise BadSignature("signature does not verify against the pinned release key")


def compare(manifest: dict, actual: dict[str, tuple[str, int] | None], select: Sequence[str],
            extra_roots: Iterable[str] = ()) -> list[str]:
    def chosen(path: str) -> bool:
        return any(path == item or path.startswith(item + "/") for item in select)
    expected = {row["path"]: row for row in manifest["files"] if chosen(row["path"]) and "sha256" in row}
    lines = []
    for path, row in expected.items():
        seen = actual.get(path)
        if seen is None:
            lines.append(f"MISSING {path}")
        elif seen != (row["sha256"], row["bytes"]):
            lines.append(f"CHANGED {path}")
        else:
            lines.append(f"ok {path}")
    roots = tuple(extra_roots)
    for path in actual:
        if path not in expected and path.split("/", 1)[0] in roots:
            lines.append(f"EXTRA {path}")
    return sorted(lines, key=lambda line: line.split(" ", 1)[1])


def helper_extras(root: Path) -> dict[str, tuple[str, int] | None]:
    names = [name for name in os.listdir(root) if name not in HELPER_MUTABLE and name not in HELPER_STATIC]
    return {f"helper/{name}": UNEXPECTED for name in sorted(names)}


def git_mismatches(manifest: dict, revision: str) -> list[str]:
    git = system_tool("git")
    # nosec B603 below: fixed git argv from the system directories, no shell. reviewed 2026-11
    tree = subprocess.run([git, "ls-tree", "-r", "-z", revision], capture_output=True,  # nosec B603
                          check=True, timeout=60).stdout.decode()
    blobs = {line.split("\t", 1)[1]: line.split()[2] for line in tree.split("\0") if line}
    bad = []
    for row in manifest["files"]:
        path = row["path"].removeprefix("app/")
        if not row["path"].startswith("app/") or path not in blobs:
            continue
        data = subprocess.run([git, "cat-file", "blob", blobs[path]], capture_output=True,  # nosec B603
                              check=True, timeout=60).stdout
        if hashlib.sha256(data).hexdigest() != row["sha256"]:
            bad.append(row["path"])
    return bad


def _report(lines: list[str]) -> int:
    for line in lines:
        print(line)
    failed = [line for line in lines if not line.startswith(("ok ", "SKIPPED "))]
    print("FAIL" if failed else "PASS")
    return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("build")
    make.add_argument("--app-tar", type=Path, required=True)
    make.add_argument("--helper-dir", type=Path, required=True)
    make.add_argument("--install-dir", type=Path, required=True)
    make.add_argument("--version", required=True)
    make.add_argument("--revision", required=True)
    make.add_argument("--image", required=True)
    make.add_argument("--out", type=Path, required=True)
    check = commands.add_parser("check")
    check.add_argument("manifest", type=Path)
    check.add_argument("signature", type=Path)
    check.add_argument("--signers", type=Path, required=True)
    check.add_argument("--version", required=True)
    check.add_argument("--select", required=True, help="comma-separated roots or paths to check")
    check.add_argument("--app-tar", type=Path)
    check.add_argument("--helper-dir", type=Path)
    check.add_argument("--install-dir", type=Path)
    check.add_argument("--image", help="image digest reference the running container uses")
    sig = commands.add_parser("signature")
    sig.add_argument("manifest", type=Path)
    sig.add_argument("signature", type=Path)
    sig.add_argument("--signers", type=Path, required=True)
    git = commands.add_parser("git")
    git.add_argument("manifest", type=Path)
    git.add_argument("revision")
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            with args.app_tar.open("rb") as stream:
                app = tar_files(stream)
            data = dump(build(app, args.helper_dir, args.install_dir, args.version, args.revision, args.image))
            args.out.write_bytes(data)
            return 0
        data = args.manifest.read_bytes()
        if args.command == "git":
            bad = git_mismatches(load(data), args.revision)
            return _report([f"CHANGED {path} (differs from git)" for path in bad] or ["ok app files match git"])
        check_signature(data, args.signature, args.signers)
        manifest = load(data)
        if args.command == "signature":
            print(f"signature ok for {manifest['version']}")
            return 0
        if manifest["version"] != args.version:
            raise Invalid(f"manifest is for {manifest['version']}, not {args.version}")
        select = [canonical(item) for item in args.select.split(",") if item]
        actual: dict[str, tuple[str, int] | None] = {}
        extra: list[str] = []
        lines = []
        if args.image is not None:
            digest = args.image.rpartition("@")[2]
            same = re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is not None \
                and digest == str(manifest.get("image", "")).rpartition("@")[2]
            lines.append(("ok" if same else "CHANGED") + " image digest")
        if args.app_tar is not None:
            with args.app_tar.open("rb") as stream:
                actual.update(tar_files(stream))
            extra.append("app")
        if args.helper_dir is not None:
            names = [path.split("/", 1)[1] for path in select if path.startswith("helper/")]
            names = names or (list(HELPER_STATIC) if "helper" in select else [])
            actual.update(dir_files(args.helper_dir, names, "helper"))
            if "helper" in select or "helper/helper.pyz" in select:
                actual.update(helper_extras(args.helper_dir))
                extra.append("helper")
        if args.install_dir is not None:
            actual.update(dir_files(args.install_dir, INSTALL_STATIC, "install"))
        return _report(lines + compare(manifest, actual, select, extra))
    except BadSignature as error:
        print(f"{error}\nFAIL")
        return 1
    except (OSError, Invalid, tarfile.TarError, subprocess.SubprocessError) as error:
        print(f"cannot check: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
