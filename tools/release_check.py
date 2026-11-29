"""Validate release versions, artifacts, and the draft asset list."""
import argparse
import hashlib
import json
import re
import tarfile
from collections.abc import Sequence
from pathlib import Path

from tools.setup_artifacts import MAX_DOWNLOAD, MAX_FILES, MAX_SOURCE

SBOM = "runtime.cdx.json"
BOOTSTRAP = "shazzzbot.sh"
MAX_SBOM = 8 * 1024 * 1024
LEGACY_ASSETS = ("source.tar.gz", "helper.pyz", "helper-unraid.json", "shazzzbot-helper-unraid.py",
                 "release.json", "files.json", "SHA256SUMS")
SIGNATURES = ("files.json.sig", "SHA256SUMS.sig")
DRAFT = (*LEGACY_ASSETS, SBOM, BOOTSTRAP)
FINAL = (*DRAFT, *SIGNATURES)
MODES = {"draft": DRAFT, "final": FINAL, "legacy": (*LEGACY_ASSETS, *SIGNATURES),
         "legacy-sbom": (*LEGACY_ASSETS, SBOM, *SIGNATURES)}


def version_file(path: Path) -> str:
    value = path.read_bytes().decode("ascii").removesuffix("\n")
    check_versions("v" + value, value, value, value)
    return value


def notes(text: str, tag: str) -> str:
    version = tag.removeprefix("v")
    check_versions(tag, version, version, version)
    lines = text.splitlines(keepends=True)
    found = [index for index, line in enumerate(lines) if line.rstrip("\r\n") == f"## {version}"]
    if len(found) != 1:
        raise ValueError("CHANGELOG must contain exactly one section for the release version")
    start = found[0] + 1
    end = next((index for index in range(start, len(lines)) if lines[index].startswith("## ")), len(lines))
    body = "".join(lines[start:end]).strip()
    if not body:
        raise ValueError("the release CHANGELOG section must not be empty")
    return body + "\n"


def check_draft(value: object) -> dict:
    if not isinstance(value, dict) or value.get("draft") is not True:
        raise ValueError("release must remain a draft until every asset is verified")
    return value


def check_assets(value: object, root: Path, names: tuple[str, ...] = DRAFT) -> None:
    assets = check_draft(value).get("assets")
    if not isinstance(assets, list) or len(assets) != len(names):
        raise ValueError(f"release must contain exactly the {len(names)} expected assets")
    seen = set()
    for asset in assets:
        if not isinstance(asset, dict) or asset.get("name") not in names or asset["name"] in seen:
            raise ValueError("release contains an unexpected or duplicate asset")
        name = asset["name"]
        seen.add(name)
        if type(asset.get("size")) is not int or asset["size"] != (root / name).stat().st_size \
                or asset["size"] <= 0 or asset.get("state") != "uploaded":
            raise ValueError("release asset size or upload state does not match the local file")


def _digest(path: Path) -> bytes:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(65536):
            digest.update(block)
    return digest.digest()


def _checksum_rows(path: Path, asset: str) -> list[str]:
    with path.open("rb") as stream:
        sums = stream.read(MAX_SBOM + 1)
    if len(sums) > MAX_SBOM:
        label = "the runtime SBOM" if asset == SBOM else BOOTSTRAP
        raise ValueError(f"SHA256SUMS is too large to check {label}")
    matches = []
    for line in sums.decode("ascii").splitlines():
        entry = re.fullmatch(r"([0-9a-f]{64}) [ *]([A-Za-z0-9._-]+)", line)
        if entry is None:
            raise ValueError("invalid SHA256SUMS row")
        if entry[2] == asset:
            matches.append(entry[1])
    return matches


def check_bootstrap(checksums: Path, *, optional: bool = False) -> bool:
    path = checksums.with_name(BOOTSTRAP)
    matches = _checksum_rows(checksums, BOOTSTRAP)
    if optional and not matches and not path.exists() and not path.is_symlink():
        return False
    if len(matches) != 1 or path.is_symlink() or not path.is_file() or matches[0] != _digest(path).hex():
        raise ValueError(f"SHA256SUMS must have one matching {BOOTSTRAP} entry")
    return True


def check_downloads(root: Path, downloaded: Path, names: tuple[str, ...] = DRAFT) -> None:
    if {path.name for path in downloaded.iterdir()} != set(names):
        raise ValueError("downloaded release assets do not match the expected names")
    for name in names:
        if _digest(root / name) != _digest(downloaded / name):
            raise ValueError("downloaded release asset SHA-256 does not match the local file")


def check_versions(tag: str, source: str, bot: str, helper: str) -> None:
    if not isinstance(tag, str) or \
            re.fullmatch(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", tag) is None:
        raise ValueError("release tag must be canonical vMAJOR.MINOR.PATCH")
    if any(value != tag[1:] for value in (source, bot, helper)):
        raise ValueError("release tag, source, bot, and helper versions must agree")


def check_source(path: Path) -> None:
    """The release source archive must fit setup's download, unpacked-size, and entry limits."""
    if path.stat().st_size > MAX_DOWNLOAD:
        raise ValueError(f"{path.name} is {path.stat().st_size} bytes; setup downloads at most {MAX_DOWNLOAD}")
    with tarfile.open(path, "r:gz") as archive:
        entries = [item for item in archive.getmembers() if not (len(Path(item.name).parts) == 1 and item.isdir())]
    total = sum(item.size for item in entries)
    if len(entries) > MAX_FILES or total > MAX_SOURCE:
        raise ValueError(f"{path.name} unpacks to {len(entries)} files, {total} bytes; setup allows "
                         f"{MAX_FILES} files, {MAX_SOURCE} bytes")


def _invalid_constant(_: str) -> None:
    raise ValueError("runtime SBOM contains an invalid JSON constant")


def check_sbom(path: Path, checksums: Path | None = None) -> None:
    with path.open("rb") as stream:
        raw = stream.read(MAX_SBOM + 1)
    if len(raw) > MAX_SBOM:
        raise ValueError(f"runtime SBOM exceeds {MAX_SBOM} bytes")
    try:
        bom = json.loads(raw.decode("utf-8"), parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        raise ValueError("runtime SBOM is invalid JSON") from None
    if not isinstance(bom, dict) or bom.get("bomFormat") != "CycloneDX":
        raise ValueError("runtime SBOM must be a CycloneDX object")
    components = bom.get("components")
    if not isinstance(components, list) or not components:
        raise ValueError("runtime SBOM has no components")
    package_types = set()
    for component in components:
        if not isinstance(component, dict) or not component:
            raise ValueError("runtime SBOM contains an invalid component")
        if "purl" in component:
            purl = component["purl"]
            if not isinstance(purl, str) or not purl.startswith("pkg:"):
                raise ValueError("runtime SBOM contains an invalid package URL")
            kind, _, package = purl[4:].partition("/")
            if not kind or not package:
                raise ValueError("runtime SBOM contains an invalid package URL")
            package_types.add(kind)
    if not {"deb", "pypi"} <= package_types:
        raise ValueError("runtime SBOM must list Debian and PyPI packages")
    if checksums is not None and _checksum_rows(checksums, SBOM) != [hashlib.sha256(raw).hexdigest()]:
        raise ValueError("SHA256SUMS must have one matching runtime SBOM entry")


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    versions = commands.add_parser("versions")
    for name in ("tag", "source", "bot", "helper"):
        versions.add_argument(name)
    version = commands.add_parser("version")
    version.add_argument("path", type=Path)
    changelog = commands.add_parser("notes")
    changelog.add_argument("tag")
    changelog.add_argument("path", type=Path)
    draft = commands.add_parser("draft")
    draft.add_argument("json_file", type=Path)
    assets = commands.add_parser("assets")
    assets.add_argument("json_file", type=Path)
    assets.add_argument("root", type=Path)
    source = commands.add_parser("source")
    source.add_argument("path", type=Path)
    sbom = commands.add_parser("sbom")
    sbom.add_argument("path", type=Path)
    sbom.add_argument("--checksums", type=Path)
    bootstrap = commands.add_parser("bootstrap")
    bootstrap.add_argument("checksums", type=Path)
    bootstrap.add_argument("--optional", action="store_true")
    downloads = commands.add_parser("downloads")
    downloads.add_argument("root", type=Path)
    downloads.add_argument("downloaded", type=Path)
    for command in (assets, downloads):
        group = command.add_mutually_exclusive_group(required=True)
        group.add_argument("--draft", dest="mode", action="store_const", const="draft")
        group.add_argument("--final", dest="mode", action="store_const", const="final")
        if command is downloads:
            group.add_argument("--legacy", dest="mode", action="store_const", const="legacy")
            group.add_argument("--legacy-sbom", dest="mode", action="store_const", const="legacy-sbom")
    args = parser.parse_args(argv)
    try:
        if args.command == "versions":
            check_versions(args.tag, args.source, args.bot, args.helper)
        elif args.command == "version":
            print(version_file(args.path))
        elif args.command == "notes":
            print(notes(args.path.read_text(), args.tag), end="")
        elif args.command == "draft":
            check_draft(json.loads(args.json_file.read_text()))
        elif args.command == "source":
            check_source(args.path)
        elif args.command == "sbom":
            check_sbom(args.path, args.checksums)
        elif args.command == "bootstrap":
            if check_bootstrap(args.checksums, optional=args.optional):
                print(BOOTSTRAP)
        elif args.command == "assets":
            check_assets(json.loads(args.json_file.read_text()), args.root, MODES[args.mode])
        else:
            check_downloads(args.root, args.downloaded, MODES[args.mode])
    except (OSError, ValueError, tarfile.TarError) as error:
        parser.exit(1, f"release check failed: {error}\n")


if __name__ == "__main__":
    main()
