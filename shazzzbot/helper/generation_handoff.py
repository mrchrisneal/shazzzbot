from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import stat
from pathlib import Path

from .hooktrust import (
    HANDOFF,
    RECOVERY_FIELD,
    parse_hook,
    read_generation,
    read_generation_entry,
    read_live_config,
    trust_digest,
)
from .recovery_journal import TXN, parse_helper_recovery
from .recovery_journal import parse as parse_recovery_journal

HANDOFF_FIELDS = {"format", "snapshot", "helper_only", "identity", "previous", "legacy"}
IDENTITY_FIELDS = {"format", "install_id", "hook", "hook_sha256", "active"}
LEGACY_FILES = ("helper.pyz", "helper.pyz.prev", "shazzzbot-helper-unraid.py", "helper-unraid.json",
                "config.json", "policy.json", "api.key")
HANDOFF_LOG = logging.getLogger("shazzzbot.helper.cutover")


def handoff_record(snapshot: Path, helper_only: bool, identity: bytes, previous: bytes | None,
                   legacy: dict[str, str | None], *, mirror: list[str | None] | None = None) -> bytes:
    return json.dumps({"format": 1, "snapshot": str(snapshot), "helper_only": helper_only,
                       "identity": base64.b64encode(identity).decode(),
                       "previous": base64.b64encode(previous).decode() if previous is not None else None,
                       "legacy": legacy, "mirror": mirror},
                      sort_keys=True).encode()


def replace_private(root: int, name: str, data: bytes, *, replace: bool = True) -> None:
    temporary = ".helper-" + os.urandom(12).hex()
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=root)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temporary, name, src_dir_fd=root, dst_dir_fd=root)
        else:
            os.link(temporary, name, src_dir_fd=root, dst_dir_fd=root, follow_symlinks=False)
        os.fsync(root)
    finally:
        try:
            os.unlink(temporary, dir_fd=root)
        except FileNotFoundError:
            pass


def preserve_draft(root, data, read):
    name = f"config.draft.{hashlib.sha256(data).hexdigest()[:16]}.json"
    try:
        replace_private(root, name, data, replace=False)
    except FileExistsError:
        if read(root, name) != data:
            raise ValueError("helper draft digest prefix collision") from None
    HANDOFF_LOG.debug("Preserved unmatched config.json in %s", name)


def reconcile_mirror(root, config, mirror, read):
    if mirror is None:
        return
    if not isinstance(mirror, list) or len(mirror) != 1:
        raise ValueError("invalid helper config mirror record")
    expected = trust_digest(mirror[0]) if mirror[0] is not None else None
    try:
        current = read_live_config(root, read)
        if current == config:
            return
        digest = hashlib.sha256(current).hexdigest() if current is not None else None
        if digest == expected:
            replace_private(root, "config.json", config, replace=current is not None)
            HANDOFF_LOG.debug("Refreshed the untouched config.json mirror from the committed generation")
        else:
            HANDOFF_LOG.debug("Left the edited config.json mirror inactive")
    except (OSError, ValueError) as error:
        HANDOFF_LOG.debug("Could not refresh config.json mirror (%s)", type(error).__name__)


def selector_state(body: bytes, *, pending: bool) -> bytes:
    old, new = (b"false", b"true") if pending else (b"true", b"false")
    line = b"\nPENDING = " + old + b"\n"
    if body.count(line) != 1:
        raise ValueError("invalid helper selector state")
    return body.replace(line, b"\nPENDING = " + new + b"\n", 1)


def decision(snapshot, helper_only, home, hook, inode, owner, read, directory):
    parent = directory(snapshot)
    try:
        manifest = json.loads(read(parent, "manifest.json"))
        if not isinstance(manifest, dict) or manifest.get("format") != 2 \
                or manifest.get("helper") != str(home) or manifest.get("helper_inode") != inode \
                or manifest.get("hook") != str(hook.parent):
            raise ValueError("helper handoff snapshot does not match this installation")
        if helper_only:
            fields = parse_helper_recovery(read(parent, "recovery.json"), str(snapshot), owner)
            if fields[0] != "1":
                raise ValueError("helper handoff has no recorded helper change")
            return fields[2] == "1"
    finally:
        os.close(parent)
    parent = directory(snapshot.parent)
    try:
        state = parse_recovery_journal(read(parent, "journal." + snapshot.name), snapshot.name)
    finally:
        os.close(parent)
    if (state["role"], state["backup_root"], state["app_dir"], state["helper_dir"], state["hook_dir"],
            state["install_id"], state["helper_changed"]) != (
            "bot", str(snapshot.parent), manifest["app"], str(home), str(hook.parent), owner, "1"):
        raise ValueError("helper handoff journal does not match this installation")
    if state["committed"] == state["rolled_back"] == "1":
        raise ValueError("helper handoff journal has conflicting terminal decisions")
    return state["committed"] == "1"


def replay_generation(root, home, hook, *, read, directory, write, commit_only=False, on_predecessor=None):
    try:
        folder = os.open("transactions", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(folder)
        if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700 or info.st_dev != os.fstat(root).st_dev:
            raise ValueError("unsafe helper handoff directory")
        try:
            raw = read(folder, HANDOFF)
        except FileNotFoundError:
            return None
        flash = directory(hook.parent)
        try:
            return _replay_generation(root, folder, flash, raw, home, hook, read, directory, write,
                                      commit_only, on_predecessor)
        finally:
            os.close(flash)
    finally:
        os.close(folder)


def _replay_generation(root, folder, flash, raw, home, hook, read, directory, write, commit_only, on_predecessor):
    body = read(flash, hook.name)
    identity = json.loads(read(root, ".identity.json"))
    if not isinstance(identity, dict) or set(identity) != IDENTITY_FIELDS or type(identity["active"]) is not bool \
            or type(identity["format"]) is not int or identity["format"] != 1:
        raise ValueError("invalid helper identity during handoff")
    owner = identity["install_id"]
    trust = parse_hook(body, str(home), str(hook), install_id=owner)
    if trust["TRUST_FORMAT"] == 2 and not trust["PENDING"] \
            and hashlib.sha256(body).hexdigest() == identity["hook_sha256"] \
            and hashlib.sha256(raw).hexdigest() != trust.get(RECOVERY_FIELD) and not commit_only:
        return None
    if trust["TRUST_FORMAT"] != 2 or hashlib.sha256(raw).hexdigest() != trust.get(RECOVERY_FIELD):
        raise ValueError("helper handoff no longer matches the flash selector")
    record = json.loads(raw)
    if not isinstance(record, dict) or set(record) - {"mirror"} != HANDOFF_FIELDS \
            or type(record["format"]) is not int \
            or record["format"] != 1 or type(record["helper_only"]) is not bool:
        raise ValueError("invalid helper generation handoff")
    snapshot = Path(record["snapshot"])
    if str(snapshot) != record["snapshot"] or not snapshot.is_absolute() or ".." in snapshot.parts \
            or TXN.fullmatch(snapshot.name) is None \
            or record["helper_only"] != (snapshot.parent == home / "transactions"):
        raise ValueError("invalid helper generation snapshot")
    try:
        marker = read(folder, "pending")
    except FileNotFoundError:
        marker = None
    if marker not in (None, (str(snapshot) + "\n").encode()) or marker is None and trust["PENDING"]:
        raise ValueError("helper handoff no longer matches the pending transaction")
    previous = base64.b64decode(record["previous"], validate=True) if record["previous"] is not None else None
    previous_identity = base64.b64decode(record["identity"], validate=True)
    old = json.loads(previous_identity)
    before = hashlib.sha256(previous).hexdigest() if previous is not None else ""
    if old["install_id"] != owner or old["hook"] != str(hook) or old["hook_sha256"] != before \
            or (previous is None) != (trust["PRIOR"] is None):
        raise ValueError("helper handoff predecessor no longer matches")
    provisional = body if trust["PENDING"] else selector_state(body, pending=True)
    committed = body if not trust["PENDING"] else selector_state(body, pending=False)
    new_digest = hashlib.sha256(committed).hexdigest()
    pending_digest = hashlib.sha256(provisional).hexdigest()
    if identity["hook"] != str(hook) or identity["hook_sha256"] not in (before, pending_digest, new_digest):
        raise ValueError("helper handoff identity changed")
    info = os.fstat(root)
    complete = decision(snapshot, record["helper_only"], home, hook,
                        [info.st_dev, info.st_ino], owner, read, directory)
    if not complete and commit_only:
        raise ValueError("helper handoff is not committed")
    if not complete and not trust["PENDING"]:
        raise ValueError("uncommitted helper handoff has a finalized selector")
    if complete and identity["hook_sha256"] not in (pending_digest, new_digest):
        raise ValueError("helper cutover was not ready before commit")
    if not commit_only:
        HANDOFF_LOG.info("Helper replay: %s", "committed generation" if complete else "previous generation")
        HANDOFF_LOG.debug("Helper replay selected from durable setup decision")
    target = trust["ACTIVE"] if complete else trust["PRIOR"]
    config = None
    if target is not None:
        _, config = read_generation(root, target, read)
    if complete:
        if config is None:
            raise ValueError("committed helper config is missing")
        read_generation_entry(root, trust, read)
        reconcile_mirror(root, config, record.get("mirror"), read)
        identity["hook_sha256"] = new_digest
        write(root, ".identity.json", json.dumps(identity).encode())
        if trust["PENDING"]:
            write(flash, hook.name, committed)
        if marker is not None:
            os.unlink("pending", dir_fd=folder)
            os.fsync(folder)
        os.unlink(HANDOFF, dir_fd=folder)
        os.fsync(folder)
        return True
    if previous is not None:
        verify_predecessor(root, home, hook, owner, previous, trust["PRIOR"], record["legacy"], read)
        if trust["PRIOR"]["archive_format"] == 1 and config is not None:
            current = read_live_config(root, read)
            if current != config:
                if current is not None:
                    preserve_draft(root, current, read)
                    if read_live_config(root, read) != current:
                        raise ValueError("helper config changed during rollback")
                replace_private(root, "config.json", config, replace=current is not None)
                HANDOFF_LOG.debug("Restored config.json from the verified previous generation")
    write(root, ".identity.json", previous_identity)
    if previous is None:
        os.unlink(hook.name, dir_fd=flash)
        os.fsync(flash)
        return False
    write(flash, hook.name, previous)
    if on_predecessor is not None:
        on_predecessor(previous)
    return False


def verify_predecessor(root, home, hook, owner, previous, descriptor, legacy, read):
    version = descriptor["archive_format"]
    if version == 2:
        trust = parse_hook(previous, str(home), str(hook), install_id=owner)
        if trust["TRUST_FORMAT"] != 2 or trust["PENDING"] or trust["ACTIVE"] != descriptor:
            raise ValueError("previous helper selector changed")
        read_generation_entry(root, trust, read)
        return
    if version == 1:
        trust = parse_hook(previous, str(home), str(hook), install_id=owner)
        if trust["TRUST_FORMAT"] != 1 or descriptor["archive_sha256"] not in trust["PINS"] \
                or descriptor["config_sha256"] != trust["CONFIG_SHA256"]:
            raise ValueError("previous helper selector changed")
        return
    if not isinstance(legacy, dict) or set(legacy) != set(LEGACY_FILES):
        raise ValueError("missing released helper predecessor verification")
    for name in LEGACY_FILES:
        try:
            live = hashlib.sha256(read(root, name)).hexdigest()
        except FileNotFoundError:
            live = None
        if live != legacy[name]:
            raise ValueError("released helper predecessor files changed")
