"""Read-only check of an installed Shazzzbot against the signed file manifest of its own version."""
from __future__ import annotations

import argparse
import errno
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess  # nosec B404 -- fixed docker, curl and gh argv, no shell; reviewed 2026-11
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from shazzzbot.helper import hooktrust
from tools import manifest, setup_detect
from tools.setup_artifacts import MAX_UPDATE
from tools.setup_schedule import hook_text

REPO = "mrchrisneal/shazzzbot"
WORKFLOW = f"{REPO}/.github/workflows/release.yml"


class Cannot(Exception):
    pass


class Changed(Exception):
    pass


def _read_file(path: Path, cap: int) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as error:
        if error.errno == errno.ELOOP or not stat.S_ISREG(path.lstat().st_mode):
            raise Changed("not a regular file") from error
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Changed("not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(cap + 1)
        if len(raw) > cap:
            raise Changed("file exceeds the size limit")
        return raw
    finally:
        os.close(fd)


def _helper_read(home: Path, name: str, cap: int, lines: list[str]) -> bytes | None:
    try:
        return _read_file(home / name, cap)
    except Changed as error:
        lines.append(f"CHANGED helper/{name} ({error})")
    except FileNotFoundError:
        lines.append(f"MISSING helper/{name}")
    return None


def _digest(raw: bytes) -> tuple[str, int]:
    return hashlib.sha256(raw).hexdigest(), len(raw)


def _run(argv: list[str], timeout: int = 120) -> str:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout,  # nosec B603 -- reviewed 2026-11
                              check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise Cannot(f"{argv[0]} {argv[1]} failed") from error


def fetch(url: str, out: Path) -> bool:
    try:
        # B607 stays open: setup runs tools from root's PATH, as its shell steps do (KI-48). reviewed 2026-11
        done = subprocess.run(  # nosec B603 B607 -- fixed argv, HTTPS only
            ["curl", "-sS", "-L", "--proto", "=https", "--proto-redir", "=https", "--max-time", "60",
             "--max-filesize", str(manifest.MAX_MANIFEST), "-o", str(out), "-w", "%{http_code}", url],
            capture_output=True, text=True, timeout=90, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise Cannot(f"cannot download {url}") from error
    code = done.stdout.strip()
    if done.returncode != 0:
        raise Cannot(f"cannot download {url} (curl exit {done.returncode}, HTTP {code or 'none'})")
    if code == "404":
        return False
    if code != "200":
        raise Cannot(f"cannot download {url} (HTTP {code or 'error'})")
    return True


class Manifests:
    def __init__(self, source: str, signers: Path, work: Path):
        self.source, self.signers, self.work, self.cache = source.rstrip("/"), signers, work, {}
        self.raw: dict[str, bytes] = {}

    def get(self, version: str) -> dict:
        if not isinstance(version, str) or manifest.VERSION.fullmatch(version) is None:
            raise Cannot("manifest version must be vX.Y.Z")
        if version not in self.cache:
            data, signature = self.work / f"{version}.json", self.work / f"{version}.json.sig"
            if not fetch(f"{self.source}/{version}/files.json", data):
                raise Cannot(f"no manifest published for {version}")
            if not fetch(f"{self.source}/{version}/files.json.sig", signature):
                raise Cannot(f"no manifest signature published for {version}")
            raw = data.read_bytes()
            manifest.check_signature(raw, signature, self.signers)
            value = manifest.load(raw)
            if value["version"] != version:
                raise manifest.BadSignature(f"manifest for {version} names {value['version']}")
            self.cache[version] = value
            self.raw[version] = raw
        return self.cache[version]


def _image(value: object) -> tuple[str, str] | None:
    match = re.fullmatch(r"(ghcr\.io/[a-z0-9._/-]+)(?::[A-Za-z0-9._-]+)?@(sha256:[0-9a-f]{64})", value) \
        if isinstance(value, str) else None
    return (match[1], match[2]) if match else None


def signed_release(release: dict, source: str, signers: Path, work: Path, *, raw: bytes) -> None:
    manifests = Manifests(source, signers, work)
    version = release["version"]
    signed = manifests.get(version)
    sums, signature = work / "SHA256SUMS", work / "SHA256SUMS.sig"
    for name, path in (("SHA256SUMS", sums), ("SHA256SUMS.sig", signature)):
        if not fetch(f"{source.rstrip('/')}/{version}/{name}", path):
            raise Cannot("no signed release checksums published")
    checksums = _read_file(sums, manifest.MAX_MANIFEST)
    manifest.check_signature(checksums, signature, signers)
    hashes: dict[str, str] = {}
    try:
        lines = checksums.decode("ascii").splitlines()
    except UnicodeError as error:
        raise manifest.BadSignature("invalid signed release checksums") from error
    for line in lines:
        match = re.fullmatch(r"([0-9a-f]{64}) [ *]([A-Za-z0-9._-]+)", line)
        if match is None or match[2] in hashes or match[2] in {".", ".."}:
            raise manifest.BadSignature("invalid signed release checksums")
        hashes[match[2]] = match[1]
    files = {row["path"]: row["sha256"] for row in signed["files"] if "sha256" in row}
    expected = {"release.json": hashlib.sha256(raw).hexdigest(),
                "files.json": hashlib.sha256(manifests.raw[version]).hexdigest(),
                "source.tar.gz": release["source_sha256"], "helper.pyz": release["helper_sha256"],
                "helper-unraid.json": release["platforms"]["unraid"],
                "shazzzbot-helper-unraid.py": files.get("helper/shazzzbot-helper-unraid.py")}
    if (signed.get("revision") != release["revision"]
            or _image(signed.get("image")) != _image(release["image"])
            or files.get("helper/helper.pyz") != release["helper_sha256"]
            or files.get("helper/helper-unraid.json") != release["platforms"]["unraid"]
            or any(value is None or hashes.get(name) != value for name, value in expected.items())):
        raise manifest.BadSignature("release metadata differs from its signed manifests")


def bot(image: str, containers: list[dict] | None = None) -> dict | None:
    rows = [row for row in (setup_detect.containers(image) if containers is None else containers) if not row["proxy"]]
    def owner(row: dict) -> str | None:
        label = (row.get("labels") or {}).get("org.shazzzbot.install")
        return label if isinstance(label, str) and re.fullmatch(r"[0-9a-f]{32}", label) else None

    active = {owner(row) for row in rows if not row.get("leftover")} - {None}
    rows = [row for row in rows if not row.get("leftover") or owner(row) not in active]
    if len(rows) > 1:
        names = ", ".join(row["name"] for row in rows)
        raise Cannot(f"expected one Shazzzbot container, found {names}")
    return rows[0] if rows else None


def identity(row: dict, image: str) -> tuple[str, str]:
    version = setup_detect._version(row["labels"]["org.opencontainers.image.version"])
    image_id = _run(["docker", "inspect", "--format", "{{.Image}}", row["id"]])
    digests = json.loads(_run(["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image_id]) or "[]")
    published = [item for item in digests or [] if setup_detect._repo(item) == setup_detect._repo(image)]
    if not version or not published:
        raise Cannot("this container runs a local build, not a published release")
    return version, published[0]


def app_files(container: str) -> dict:
    # B607 stays open: setup runs tools from root's PATH, as its shell steps do (KI-48). reviewed 2026-11
    process = subprocess.Popen(["docker", "cp", f"{container}:/app", "-"],  # nosec B603 B607
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        return manifest.tar_files(process.stdout)
    finally:
        process.kill()
        process.wait(timeout=10)


def install_dir(row: dict) -> Path | None:
    from tools.setup_data_consumer import install_root

    folder = row["labels"]["com.docker.compose.project.working_dir"]
    if not folder:
        priority = ("/config/config.toml", "/config/.env", "/config", "/data", "/run/shazzzbot-upgrade")
        sources = {mount["destination"]: mount for mount in row["mounts"]}
        folder = next((str(root) for target in priority if target in sources
                       and (root := install_root(sources[target])) is not None), "")
    return Path(setup_detect._install_path(folder)) if folder else None


def data_lines(folder: Path, row: dict) -> list[str]:
    from tools.setup_data_consumer import reported_data, runtime_uid

    try:
        active = reported_data(folder, row, row["labels"].get("org.shazzzbot.install", ""), runtime_uid())
    except (OSError, ValueError, TypeError, RecursionError):
        return ["CHANGED install data generation"]
    return ["ok install data generation " + str(active)] if active is not None else []


def generation_lines(manifests: Manifests, home: Path, hook: Path, body: bytes) -> list[str]:
    from shazzzbot.helper import footprint, generations
    from tools.setup_helper_only import installed_trust
    from tools.setup_schedule import generation_hook

    try:
        with footprint.open_home(home) as fd:
            trust = installed_trust(home, fd, body, hook=hook)
            if trust["PENDING"] or hooktrust.generation_pending(fd, selector=trust.get(hooktrust.RECOVERY_FIELD)):
                return ["SKIPPED hook/script (helper generation recovery pending)"]
            active = trust["ACTIVE"]
            raw_archive, _config = generations.select(fd, active)
            raw_source = hooktrust.read_generation_entry(fd, trust, footprint.read_at)
            with hooktrust.generation_dir(fd, hooktrust.GENERATION_ROOT) as root, \
                    hooktrust.generation_dir(root, active["id"]) as folder:
                raw_bundle = footprint.read_at(folder, "helper-unraid.json", 65536)
        metadata = json.loads(raw_bundle)
        version = metadata.get("version") if isinstance(metadata, dict) else None
        if not isinstance(version, str) or manifest.VERSION.fullmatch(version) is None:
            return ["CHANGED helper/helper-unraid.json"]
        assets = {"helper/helper.pyz": _digest(raw_archive), "helper/shazzzbot-helper-unraid.py": _digest(raw_source),
                  "helper/helper-unraid.json": _digest(raw_bundle)}
        actual = {**assets, **manifest.helper_extras(home)}
        lines = manifest.compare(manifests.get(version), actual, list(assets), ["helper"])
        lines += ["ok helper/config.json"]
        expected = generation_hook(home, hook, raw_source, trust["INSTALL_ID"], active, trust["PRIOR"],
                                   recovery=trust.get(hooktrust.RECOVERY_FIELD))
        lines += [("ok" if body == expected else "CHANGED") + " hook/script"]
        return lines
    except PermissionError:
        return ["SKIPPED hook/script (needs root)"]
    except FileNotFoundError:
        return ["MISSING helper generation files"]
    except (ValueError, KeyError, TypeError):
        return ["CHANGED hook/script (invalid helper generation trust)"]


def helper_lines(manifests: Manifests, home: Path, hook: Path, own: str) -> list[str]:
    try:
        body = _read_file(hook / "script", hooktrust.HOOK_LIMIT)
    except (FileNotFoundError, Changed, PermissionError):
        pass
    else:
        if hooktrust.declares_format(body, 2):
            return generation_lines(manifests, home, hook / "script", body)
    try:
        raw_archive = _read_file(home / "helper.pyz", MAX_UPDATE)
    except FileNotFoundError:
        for path in (home / ".identity.json", home / "config.json", hook / "script"):
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            return ["MISSING helper/helper.pyz"]
        return ["SKIPPED helper (not installed)"]
    except Changed as error:
        return [f"CHANGED helper/helper.pyz ({error})"]
    try:
        with zipfile.ZipFile(io.BytesIO(raw_archive)) as archive, archive.open("VERSION") as stream:
            raw_version = stream.read(33)
    except KeyError as error:
        raise Cannot("installed helper version is unreadable") from error
    runtime = "v" + raw_version.decode("ascii").strip()
    if len(raw_version) > 32 or manifest.VERSION.fullmatch(runtime) is None:
        raise Cannot("installed helper version is unreadable")
    lines = manifest.compare(manifests.get(runtime), {
        "helper/helper.pyz": _digest(raw_archive), **manifest.helper_extras(home)},
        ["helper/helper.pyz"], ["helper"])
    raw_bundle = _helper_read(home, "helper-unraid.json", 65536, lines)
    if raw_bundle is None:
        return [*lines, "SKIPPED hook/script (helper bundle unavailable)"]
    metadata = json.loads(raw_bundle)
    bundle = metadata.get("version") if isinstance(metadata, dict) else None
    if not isinstance(bundle, str) or manifest.VERSION.fullmatch(bundle) is None:
        raise Cannot("installed helper version is unreadable")
    release = manifests.get(bundle)
    raw_source = _helper_read(home, "shazzzbot-helper-unraid.py", 65536, lines)
    actual = {"helper/helper-unraid.json": _digest(raw_bundle)}
    if raw_source is not None:
        actual["helper/shazzzbot-helper-unraid.py"] = _digest(raw_source)
    checked = manifest.compare(release, actual, list(actual))
    lines += checked
    if bundle != own:
        return [*lines, f"SKIPPED hook/script (installed by {bundle})"]
    if raw_source is None or "ok helper/shazzzbot-helper-unraid.py" not in checked:
        return [*lines, "SKIPPED hook/script (helper source unavailable)"]
    try:
        body = _read_file(hook / "script", 65536)
        trust = hooktrust.parse_hook(body, str(home), str(hook / "script"))
        hooktrust.trust_archive(raw_archive, trust["PINS"])
        config_data = _helper_read(home, "config.json", MAX_UPDATE, lines)
        if config_data is not None and hashlib.sha256(config_data).hexdigest() != trust["CONFIG_SHA256"]:
            lines.append("CHANGED helper/config.json (flash pin mismatch)")
        expected = hook_text(home, hook / "script", raw_source, trust["PINS"], trust["CONFIG_SHA256"])
        seen = manifest.dir_files(hook, ["script"], "hook")["hook/script"]
    except PermissionError:
        lines.append("SKIPPED hook/script (needs root)")
    except FileNotFoundError:
        lines.append("MISSING hook/script")
    except (Changed, ValueError):
        lines.append("CHANGED hook/script (invalid helper trust)")
    else:
        lines.append(("MISSING" if seen is None else "ok" if seen == _digest(expected) else "CHANGED") + " hook/script")
    return lines


def github_lines(version: str, digest: str) -> list[str]:
    if shutil.which("gh") is None:
        return ["UNAVAILABLE gh checks (install gh for the GitHub attestation check)"]
    try:
        _run(["gh", "auth", "status"])
    except Cannot:
        return ["UNAVAILABLE gh checks (not signed in)"]
    lines = []
    for label, argv in (("release", ["gh", "release", "verify", version, "-R", REPO]),
                        ("attestation", ["gh", "attestation", "verify", f"oci://{digest}", "-R", REPO,
                                         "--signer-workflow", WORKFLOW])):
        try:
            _run(argv)
            lines.append(f"ok gh {label}")
        except Cannot:
            lines.append(f"FAILED gh {label}")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-url", required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--helper-dir", type=Path, required=True)
    parser.add_argument("--hook-dir", type=Path, required=True)
    parser.add_argument("--signers", type=Path, required=True)
    parser.add_argument("--own-version", required=True)
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory() as work:
        try:
            manifests = Manifests(args.source_url, args.signers, Path(work))
            containers = setup_detect.containers(args.image)
            row = bot(args.image, containers)
            if row is None:
                lines = ["SKIPPED app (no Shazzzbot container)", "SKIPPED image (no Shazzzbot container)",
                         "SKIPPED gh checks (no Shazzzbot container)"]
            else:
                version, digest = identity(row, args.image)
                print(f"Checking {row['name']} {version} against its signed manifest")
                release = manifests.get(version)
                lines = [("ok" if digest.rpartition("@")[2] == str(release.get("image", "")).rpartition("@")[2]
                          else "CHANGED") + " image digest"]
                lines += manifest.compare(release, app_files(row["id"]), ["app"], ["app"])
                folder = install_dir(row)
                if folder is not None:
                    lines += data_lines(folder, row)
                proxy = manifest.dir_files(folder, manifest.INSTALL_STATIC, "install") if folder else {}
                if any(container["proxy"] for container in containers) or any(
                        value is not None for value in proxy.values()):
                    lines += manifest.compare(release, proxy, ["install"])
                else:
                    lines.append("SKIPPED install/docker-proxy/haproxy.cfg (not installed)")
                lines += github_lines(version, digest)
            helper = helper_lines(manifests, args.helper_dir, args.hook_dir, "v" + args.own_version.removeprefix("v"))
            if row is None and helper == ["SKIPPED helper (not installed)"]:
                raise Cannot("no Shazzzbot or helper installation found")
            lines += helper
        except manifest.BadSignature as error:
            print(f"{error}\nFAIL")
            return 1
        except (Cannot, manifest.Invalid, OSError, ValueError, zipfile.BadZipFile, tarfile.TarError) as error:
            print(f"cannot check: {error}", file=sys.stderr)
            return 2
    for line in lines:
        print(line)
    failed = [line for line in lines if not line.startswith(("ok ", "SKIPPED ", "UNAVAILABLE "))]
    if failed:
        print("FAIL")
        return 1
    if any(line.startswith("SKIPPED hook/script") for line in lines):
        print("INCOMPLETE")
        return 2
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
