from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from shazzzbot.helper import footprint, formats, hooktrust
from tools.setup_files import helper_home

ENTRY_SHA256 = "a0dd653532a8e16a9f16dc523a7896b9bbb4ea6a8f005c6e1eaaf0eb97ddcf15"
HOOK_SHA256 = "289c68cbcbfa517eecab1816e9e2006c13bb4f224fce039d102403a1f5178373"
RELEASES = {
    "v1.0.0": ("34c3605dfc40e1cc13398d7cd1bb10d936b01fa649530a4d87b8be1a6f18073a",
               "958439de6bb3577c58d2a19157632a1ac0db8b4d6b7c0f0995babb740077f4fb"),
}


@dataclass(frozen=True, repr=False)
class LegacyBaseline:
    version: str
    archive: bytes
    config: bytes
    hook: bytes


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


Reader = Callable[[str, int], bytes]


def _reader(fd: int) -> Reader:
    return lambda name, limit: footprint.read_at(fd, name, limit)


def _released(read: Reader, body: bytes, home: Path, hook: Path, install_id: str) -> dict:
    identity = footprint.parse_identity(read(".identity.json", 65536))
    if identity["install_id"] != install_id or identity["hook"] != str(hook):
        raise ValueError("legacy helper identity does not match this install")
    if _digest(body) != identity["hook_sha256"]:
        raise ValueError("legacy helper hook does not match its identity")
    template = body
    for name, actual, placeholder in (
        ("HOME", home, "/mnt/__helper_pool__/appdata/__helper_home__"),
        ("HOOK", hook, "/boot/__helper_hook__/script"),
    ):
        line = f"\n{name} = Path({str(actual)!r})\n".encode()
        if template.count(line) != 1:
            raise ValueError("legacy helper hook paths changed")
        template = template.replace(line, f"\n{name} = Path({placeholder!r})\n".encode(), 1)
    if _digest(template) != HOOK_SHA256:
        raise ValueError("legacy helper hook does not match a released launcher")
    entry, manifest = footprint.BUNDLE_FILES
    if _digest(read(entry, hooktrust.HOOK_LIMIT)) != ENTRY_SHA256 \
            or _digest(read(manifest, 65536)) not in {row[1] for row in RELEASES.values()}:
        raise ValueError("legacy helper bundle does not match a release")
    return identity


def read_released(fd: int, home: Path, hook: Path, install_id: str) -> bytes:
    body = footprint.read_hook(hook)
    _released(_reader(fd), body, home, hook, install_id)
    return body


def _archive(read: Reader, home: Path) -> tuple[str, bytes]:
    policy = formats.load(json.loads(read("policy.json", 65536)), "helper policy", 1)
    fields = {"format", "artifact", "sha256", "config"}
    if set(policy) not in (fields, fields | {"previous_sha256"}) \
            or policy["artifact"] != str(home / "helper.pyz") or policy["config"] != str(home / "config.json"):
        raise ValueError("invalid legacy helper policy")
    pins = [hooktrust.trust_digest(policy[name]) for name in ("sha256", "previous_sha256") if name in policy]
    released = {row[0]: version for version, row in RELEASES.items()}
    for name in ("helper.pyz", "helper.pyz.prev"):
        try:
            data = read(name, hooktrust.ARCHIVE_LIMIT)
        except FileNotFoundError:
            continue
        digest = _digest(data)
        if digest in pins:
            if digest not in released:
                raise ValueError("legacy helper policy selects an unreleased archive")
            hooktrust.trust_archive(data, [digest], expected_format=0)
            return released[digest], data
    raise ValueError("no released legacy helper archive is available")


def verify_released(read: Reader, body: bytes, home: Path, hook: Path, install_id: str) -> tuple[LegacyBaseline, dict]:
    identity = _released(read, body, home, hook, install_id)
    version, archive = _archive(read, home)
    config = read("config.json", footprint.MAX_BYTES)
    value = formats.load(json.loads(config), "helper config", 1)
    if value.get("key_file") != str(home / "api.key") \
            or value.get("socket") != str(footprint.WORK / "socket/helper.sock") \
            or value.get("installation_policy") != str(home / "policy.json"):
        raise ValueError("legacy helper config leaves its installation")
    if re.fullmatch(rb"[A-Za-z0-9_-]{32,}", read("api.key", 4096).strip()) is None:
        raise ValueError("invalid legacy helper key")
    return LegacyBaseline(version, archive, config, body), identity


def released_startable(identity: dict, body: bytes, schedule: bytes | None, hook: Path) -> bool:
    """Whether the v1.0.0 launcher would start: active identity bound to this hook body and its exact boot row."""
    from tools.setup_schedule import LEGACY, legacy_row

    if identity.get("active") is not True or identity.get("hook") != str(hook) or schedule is None \
            or len(schedule) > footprint.MAX_BYTES or len(body) > footprint.MAX_BYTES \
            or identity.get("hook_sha256") != hashlib.sha256(body).hexdigest():
        return False
    value = json.loads(schedule)
    return isinstance(value, dict) and value.get(LEGACY) == legacy_row(hook.parent)


def released_active(home: Path, hook_dir: Path) -> bool:
    from tools.setup_files import read_with_info

    def private(path: Path) -> bytes | None:
        try:
            data, info = read_with_info(path)
        except FileNotFoundError:
            return None
        return data if info.st_uid == 0 and not info.st_mode & 0o077 else None

    hook = hook_dir / "script"
    with footprint.open_home(home) as fd:
        identity = footprint.identity(fd)
    body = private(hook)
    return body is not None and released_startable(identity, body, private(hook_dir.parent.parent / "schedule.json"),
                                                   hook)


def baseline(home: Path, hook: Path, install_id: str, *, expected_inode: list[int] | None = None) -> LegacyBaseline:
    with helper_home(home, expected_inode) as fd:
        return verify_released(_reader(fd), footprint.read_hook(hook), home, hook, install_id)[0]
