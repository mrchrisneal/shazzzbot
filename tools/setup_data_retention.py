"""Retire only the old data directory named in the committed setup intent."""
from __future__ import annotations

import os
from pathlib import Path

from tools import setup_data as data
from tools import setup_data_consumer as consumer
from tools import setup_data_launch, setup_detect, setup_journal, setup_ledger, setup_transaction
from tools.setup_files import opened, read_safe


def check(app: Path, backup: Path, owner: str, uid: int) -> list[Path | None]:
    with opened(app, directory=True) as fd:
        active, prior = data._selection(fd, owner, uid)
        keep = {active.name, prior.name if prior is not None else ""}
    kept = []
    for status, path in consumer.inventory(app, backup, owner):
        if path is not None and path.name in keep:
            continue
        if status == "owned":
            raise ValueError(f"owned data generation {path} still needs cleanup; no clone was started")
        kept.append(path)
    data.LOG.debug("Retention preflight kept %s and its recorded prior", active.name)
    return kept


def _old_ids(folder: Path) -> set[str]:
    txn = folder.name
    state = setup_journal.parse(read_safe(folder.parent / f"journal.{txn}", private=True), txn)
    raw = read_safe(folder.parent / f"launch.{txn}.json", private=True)
    if setup_journal.launch_digest(raw) != state["launch_sha"]:
        raise ValueError("previous launch record changed before app data retirement")
    previous = setup_journal.read_launch(raw, txn, state)
    return {row["id"] for row in previous["services"].values() if row is not None}


def prune(folder: Path, method: str, role: str, socket: Path) -> Path | None:
    intent, progress = data._load(folder)
    setup_data_launch.verify_committed(folder, method, role, socket)
    rows = setup_detect.data_inventory()
    if _old_ids(folder) & {row["id"] for row in rows}:
        raise ValueError("previous containers must be retired before pruning app data")
    if intent["retired"] is None:
        data.LOG.debug("Retained the first previous data generation")
        return None
    retired = data.Generation.load(intent["retired"])
    app, owner = Path(intent["app"]), intent["install_id"]
    target = app / retired.name
    ledger = folder.parent / setup_ledger.NAME
    with opened(app, directory=True) as fd:
        data._check_app(fd, intent)
        active, prior = data._selection(fd, owner, intent["uid"])
        if prior is None or retired.name in {active.name, prior.name}:
            raise ValueError("refusing to prune a selected data generation")
        owned = setup_ledger.created(ledger, owner, str(target))
        if retired.name == "data" and not owned and (target.exists() or target.is_symlink()):
            data.LOG.debug("Kept legacy data: setup cannot prove ownership of the directory")
            return target
        try:
            child = os.open(retired.name, data.DIR_FLAGS, dir_fd=fd)
        except FileNotFoundError:
            os.fsync(fd)
            setup_ledger.retire_entries(ledger, owner, {str(target)})
            data.LOG.debug("Previously retired data generation %s is absent", retired.name)
            return None
        try:
            same_mount = setup_ledger._mount_id(child) == setup_ledger._mount_id(fd)
            if retired.name == "data" and not same_mount:
                data.LOG.debug("Kept legacy data: the directory is a separate mount")
                return target
            if not owned or not same_mount or data._inode(os.fstat(child)) != retired.outer:
                raise ValueError("retired data generation changed identity or is unowned")
            data._apart(target, folder.parent, Path(setup_transaction.manifest(folder)["helper"]))
            data._writers(rows, target, referenced=True)
            try:
                data._verify(fd, retired, intent["uid"])
            except FileNotFoundError:
                if not progress.get("retiring"):
                    raise ValueError("retired data directory is missing before recorded removal") from None
            if not progress.get("retiring"):
                progress["retiring"] = True
                data._progress_write(folder, progress)
                data.LOG.debug("Recorded retirement of app data generation %s", retired.name)
            if setup_ledger.remove(ledger, owner, [("tree", str(target))]) != [f"removed {target}"]:
                raise ValueError("retired data generation could not be removed")
            os.fsync(fd)
        finally:
            os.close(child)
    setup_ledger.retire_entries(ledger, owner, {str(target)})
    data.LOG.debug("Retired app data generation %s", retired.name)
    return None
