from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import zipfile
from collections.abc import Callable
from pathlib import Path

from shazzzbot.helper import files, footprint, generation_handoff, generations, hooktrust
from tools import setup_files, setup_helper, setup_helper_only, setup_ledger, setup_schedule, setup_transaction

LOG = logging.getLogger(__name__)


def cutover(home: Path, hook: Path, snapshot: Path, app: Path | None, install_id: str,
            replacement: bytes, previous: bytes | None, *, was_running: bool,
            checkpoint: Callable[[dict], None], drain: Callable[[], None],
            start_public: Callable[[dict], tuple[int, str] | None], start_now: bool | None = None) -> None:
    trust = hooktrust.parse_hook(replacement, str(home), str(hook), install_id=install_id)
    if trust["TRUST_FORMAT"] != 2 or not trust["PENDING"]:
        raise ValueError("helper cutover requires a provisional generation selector")
    active, prior = trust["ACTIVE"], trust["PRIOR"]
    verified = setup_transaction.verify_snapshot(snapshot, app, home)
    if verified["hook"] != str(hook.parent) or (prior is None) != (previous is None) \
            or was_running and prior is None:
        raise ValueError("helper cutover does not match the verified snapshot")

    def revalidate() -> None:
        with footprint.open_home(home) as fd:
            info = os.fstat(fd)
            if footprint.identity(fd)["install_id"] != install_id \
                    or verified["helper_inode"] != [info.st_dev, info.st_ino]:
                raise ValueError("helper cutover installation changed")
            generations.select(fd, active)
            hooktrust.read_generation_entry(fd, trust, footprint.read_at)
            if prior is not None:
                generations.select(fd, prior)
        try:
            current: bytes | None = footprint.read_hook(hook)
        except FileNotFoundError:
            current = None
        if current != previous:
            raise ValueError("helper hook changed before cutover")

    directory = footprint.WORK / "socket"
    lock = hooktrust.update_lock(str(directory), os.environ.get("SHAZZZBOT_HELPER_UPDATE_LOCK_FD"))
    try:
        revalidate()
        LOG.info("Helper generation staged")
        LOG.debug("Helper generation files staged and flushed")
        setup_helper.trial(home, active, install_id)
        LOG.info("Helper generation trial ready")
        LOG.debug("Helper candidate archive and config verified over the trial socket")
        expected_hook = hashlib.sha256(previous).hexdigest() if previous is not None else None
        setup_transaction.watch(snapshot, "hook", "script")
        captured = setup_transaction.verify_snapshot(snapshot, app, home)["files"]["hook/script"]["before"]
        if (captured["sha256"] if captured is not None else None) != expected_hook:
            raise ValueError("helper hook backup does not match the cutover baseline")
        record = {"install_id": install_id, "snapshot": snapshot.name, "active": active, "prior": prior,
                  "was_running": was_running, "replacement_sha256": hashlib.sha256(replacement).hexdigest(),
                  "previous_sha256": expected_hook}
        checkpoint(record)
        revalidate()
        if was_running:
            drain()
            LOG.info("Previous helper drained")
        with files.trusted_open(directory, directory=True) as fd:
            try:
                os.stat("helper.sock", dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise ValueError("helper public socket is occupied")
        revalidate()
        setup_transaction.replace(snapshot, "hook", "script", replacement, expected_hook=expected_hook,
                                  expected=(previous,))
        LOG.info("Helper flash selector switched")
        if (was_running if start_now is None else start_now):
            ready = start_public(active)
            if ready is not None:
                setup_helper.confirm_generation(home, active, *ready, 15)
                LOG.info("Helper generation public socket ready")
    finally:
        os.close(lock)


def candidate_format(binary: Path) -> int:
    raw = setup_files.read_safe(binary, private=True)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        if "TRUST_FORMAT" not in archive.namelist():
            return 0
        marker = archive.getinfo("TRUST_FORMAT")
        if marker.file_size == 2:
            with archive.open(marker) as stream:
                value = stream.read(3)
            if value in (b"1\n", b"2\n"):
                version = int(value)
                hooktrust.trust_archive(raw, [hashlib.sha256(raw).hexdigest()], expected_format=version)
                return version
    raise ValueError("invalid helper archive trust format")


def _stage(home: Path, fd: int, owner: str, raw: bytes, config: bytes, version: int,
           bundle: tuple[bytes, bytes] | None = None) -> dict:
    root = home / hooktrust.GENERATION_ROOT
    ledger = home / setup_ledger.NAME
    try:
        os.mkdir(hooktrust.GENERATION_ROOT, 0o700, dir_fd=fd)
    except FileExistsError:
        root_state = "existed"
    else:
        os.fsync(fd)
        root_state = "created"
    setup_ledger.record(ledger, owner, str(root), root_state)
    descriptor = generations.stage(fd, raw, config, hashlib.sha256(raw).hexdigest(),
                                   archive_format=version, bundle=bundle)
    setup_ledger.record(ledger, owner, str(root / descriptor["id"]), "created")
    return descriptor


def checkpoint_config(home: Path, snapshot: Path, expected: str | None, baseline: bytes) -> None:
    state = setup_transaction.manifest(snapshot)
    key = "helper/config.json"
    pin = setup_transaction.digest(baseline)
    with footprint.open_home(home) as fd:
        current = hooktrust.read_live_config(fd, footprint.read_at)
        present = setup_transaction.digest(current) if current is not None else None
        info = os.fstat(fd)
        if state["helper"] != str(home) or state["helper_inode"] != [info.st_dev, info.st_ino] \
                or present != expected:
            raise ValueError("helper config changed before the rollback checkpoint")
        if present == pin:
            return
        if key in state["files"]:
            raise ValueError("helper config already has a rollback checkpoint")
        if current is not None:
            generation_handoff.preserve_draft(fd, current, footprint.read_at)
        setup_files.write_at(fd, f"backups/{snapshot.name}/{key}", baseline)
        state["files"][key] = {"before": {"sha256": pin, "uid": 0, "gid": 0, "mode": 0o600},
                               "after": present}
        setup_transaction.save(snapshot, state)
    LOG.debug("Recorded the verified format-1 helper config for rollback")


def install(home: Path, hook: Path, snapshot: Path, app: Path | None, stage: Path, owner: str, *,
            helper_only: bool, was_running: bool, enable: bool, start_now: bool) -> None:
    setup_helper_only.revalidate(home, stage)
    previous = None
    prior = None
    legacy = {}
    archive, entry, bundle = setup_helper_only.approved_bundle(stage)
    config = setup_helper_only.approved(home, stage)
    captured = setup_helper_only.captured(stage)
    rollback_config = None
    with footprint.open_home(home) as fd:
        original = footprint.read_at(fd, ".identity.json", 65536)
        try:
            previous = footprint.read_hook(hook)
        except FileNotFoundError:
            pass
        if previous is not None:
            old = setup_helper_only.installed_trust(home, fd, previous)
            if old["TRUST_FORMAT"] == 2:
                prior = old["ACTIVE"]
            else:
                old_config = config
                if hashlib.sha256(old_config).hexdigest() != setup_helper_only.config_pin(old):
                    old_config = setup_files.read_safe(stage / "config.previous.json", private=True)
                if hashlib.sha256(old_config).hexdigest() != setup_helper_only.config_pin(old):
                    raise ValueError("helper predecessor configuration no longer matches its pin")
                prior = _stage(home, fd, owner, setup_helper_only.installed_archive(fd, old),
                               old_config, old["TRUST_FORMAT"])
                if old["TRUST_FORMAT"] == 1:
                    rollback_config = old_config
                if old["TRUST_FORMAT"] == 0:
                    for name in generation_handoff.LEGACY_FILES:
                        try:
                            legacy[name] = hashlib.sha256(footprint.read_at(fd, name)).hexdigest()
                        except FileNotFoundError:
                            legacy[name] = None
        active = _stage(home, fd, owner, archive, config, 2, (entry, bundle))
    mirror = None
    if captured["baseline"] is not None and captured["config"] in {None, captured["baseline"]}:
        mirror = [captured["config"]]
    record = generation_handoff.handoff_record(snapshot, helper_only, original, previous, legacy, mirror=mirror)
    recovery = hashlib.sha256(record).hexdigest()
    replacement = setup_schedule.generation_hook(home, hook, entry, owner, active, prior, pending=True,
                                                 recovery=recovery)
    final = generation_handoff.selector_state(replacement, pending=False)

    def checkpoint(_record: dict) -> None:
        if rollback_config is not None:
            checkpoint_config(home, snapshot, captured["config"], rollback_config)
        setup_transaction.watch(snapshot, "helper", ".identity.json")
        with footprint.open_home(home) as fd:
            setup_files.write_at(fd, "transactions/" + hooktrust.HANDOFF, record)

    def publish_identity(descriptor: dict) -> None:
        scheduled = enable and setup_schedule.schedule(hook.parent, snapshot, preserve=previous is not None)
        if enable and not scheduled:
            LOG.info("Helper startup was disabled during setup")
        identity = footprint.identity_payload(home, owner, hook, require_boot=False)
        setup_transaction.replace(snapshot, "helper", ".identity.json", identity)
        if scheduled and start_now:
            marker = hashlib.sha256((str(snapshot) + "\n").encode()).hexdigest()
            setup_helper.start(hook, home / "config.json", home / "helper.pyz", provisional=marker,
                               committed_hook=hashlib.sha256(final).hexdigest(), generation=descriptor)
            LOG.info("Helper generation public socket ready")

    cutover(home, hook, snapshot, app, owner, replacement, previous, was_running=was_running,
            checkpoint=checkpoint, drain=lambda: setup_helper.drain(home),
            start_public=publish_identity, start_now=True)


def recovery_process(home: Path, snapshot: Path, app: Path | None, operation: str) -> None:
    if operation not in {"signal", "helper"}:
        raise ValueError("invalid helper recovery process operation")
    hook = footprint.HOOK
    try:
        body = footprint.read_hook(hook)
    except FileNotFoundError:
        body = b""
    config = home / "config.json"
    generation = None
    if hooktrust.declares_format(body, 2):
        with footprint.open_home(home) as fd:
            identity = footprint.identity(fd)
            selector_digest = setup_transaction.digest(body)
            if identity["hook_sha256"] != selector_digest:
                marker = setup_files.read_at(fd, "transactions/pending", private=True)[0]
                value = setup_transaction.verify_snapshot(snapshot, app, home)
                info = os.fstat(fd)
                if marker != (str(snapshot) + "\n").encode() or value["hook"] != str(hook.parent) \
                        or value["helper_inode"] != [info.st_dev, info.st_ino]:
                    raise ValueError("helper selector does not match its pending recovery")
                entries = value["files"]
                selector = entries.get("hook/script", {})
                identity_entry = entries.get("helper/.identity.json", {})
                identity_digest = setup_transaction.digest(footprint.read_at(fd, ".identity.json", 65536))
                transition = (selector_digest, identity_digest)
                if transition not in {
                    (selector.get("after"), (identity_entry.get("before") or {}).get("sha256")),
                    ((selector.get("before") or {}).get("sha256"), identity_entry.get("after")),
                }:
                    raise ValueError("helper selector and identity differ from the recorded cutover")
                trust = hooktrust.parse_hook(body, str(home), str(hook), install_id=identity["install_id"])
                generation = trust["ACTIVE"]
                if operation == "signal":
                    LOG.debug("Checking the helper process against the recorded cutover selector")
    elif not config.is_file() and not hooktrust.declares_format(body, 1):
        return
    setup_helper.process(config, home / "helper.pyz", operation, generation=generation)


def finish(home: Path, hook: Path) -> None:
    def directory(path: Path) -> int:
        with setup_files.opened(path, directory=True) as fd:
            return os.dup(fd)

    def read(fd: int, name: str) -> bytes:
        return setup_files.read_at(fd, name, private=name != "script")[0]

    with footprint.open_home(home) as root:
        completed = generation_handoff.replay_generation(root, home, hook, read=read, directory=directory,
                                                          write=setup_files.write_at, commit_only=True)
        if completed is None:
            body = footprint.read_hook(hook)
            if hooktrust.declares_format(body, 2):
                trust = setup_helper_only.installed_trust(home, root, body, hook=hook)
                if trust["PENDING"]:
                    raise ValueError("provisional helper selector has no recovery record")
    if completed:
        LOG.info("Helper generation committed")
        LOG.debug("Helper generation commit handoff flushed to flash")
    if not (home / hooktrust.GENERATION_ROOT).is_dir():
        return
    try:
        prune(home)
    except (OSError, ValueError):
        LOG.warning("Helper generation retention could not be completed")


def prune(home: Path, *, uninstall: bool = False) -> list[str]:
    with footprint.open_home(home) as fd:
        owner = footprint.identity(fd)["install_id"]
        try:
            setup_files.read_at(fd, "transactions/pending", private=True)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("helper generation cleanup refused during an open transaction")
        keep = set()
        if not uninstall:
            try:
                body = footprint.read_hook(footprint.HOOK)
            except FileNotFoundError:
                return []
            trust = setup_helper_only.installed_trust(home, fd, body)
            if trust["TRUST_FORMAT"] != 2 or trust["PENDING"]:
                return []
            hooktrust.read_generation_entry(fd, trust, footprint.read_at)
            for descriptor in (trust["ACTIVE"], trust["PRIOR"]):
                if descriptor is not None:
                    generations.select(fd, descriptor)
                    keep.add(descriptor["id"])
    ledger = home / setup_ledger.NAME
    root = home / hooktrust.GENERATION_ROOT
    results = setup_ledger.remove_generations(ledger, owner, root, keep)
    if uninstall:
        results += setup_ledger.remove(ledger, owner, [("dir", str(root))])
    return results


def clear_rollback(home: Path, snapshot: Path) -> None:
    with footprint.open_home(home) as fd:
        name = "transactions/" + hooktrust.HANDOFF
        try:
            record = json.loads(setup_files.read_at(fd, name, private=True)[0])
        except FileNotFoundError:
            return
        if record.get("snapshot") != str(snapshot):
            raise ValueError("helper handoff belongs to another transaction")
        setup_files.unlink_at(fd, name)
