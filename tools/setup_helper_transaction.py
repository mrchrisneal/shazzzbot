from __future__ import annotations

import json
import logging
import os
import re
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from shazzzbot.helper import formats
from shazzzbot.helper.recovery_journal import helper_recovery_fields, parse_helper_recovery
from tools.setup_files import (
    helper_home,
    host_identity,
    read_at,
    read_safe,
    read_with_info,
    trusted,
    unlink_at,
    write_at,
)

IDENTIFIER = re.compile(r"[0-9]{8}-[0-9]{6}\.[0-9a-f]{12}")
FULL_RECOVERY = "transactions/pending"
LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Binding:
    home: Path
    inode: list[int]
    app: Path | None

    @contextmanager
    def opened(self):
        from shazzzbot.helper.footprint import identity

        with helper_home(self.home, self.inode) as fd:
            if identity(fd)["install_id"] != os.environ.get("SHAZZZBOT_INSTALL_ID"):
                raise ValueError("helper directory belongs to another installation")
            yield fd

    def relative(self, folder: Path) -> str:
        if folder.parent != self.home / "transactions" or IDENTIFIER.fullmatch(folder.name) is None:
            raise ValueError("helper transaction must stay in its private home")
        return "transactions/" + folder.name

    def validate(self, value: dict) -> None:
        if value.get("helper") != str(self.home) or value.get("helper_inode") != self.inode \
                or value.get("app") != (str(self.app) if self.app is not None else None):
            raise ValueError("helper transaction does not match its independently recorded installation")
        hook = Path(os.environ.get("SHAZZZBOT_HELPER_HOOK_DIR",
                         "/boot/config/plugins/user.scripts/scripts/shazzzbot-helper"))
        if value.get("hook") != str(hook) or "schedule" in value and value["schedule"] != str(hook.parent.parent):
            raise ValueError("helper transaction hook does not match its installation")
        entries = value.get("files")
        if not isinstance(entries, dict):
            raise TypeError("invalid helper transaction files")
        for key in entries:
            area, separator, name = key.partition("/")
            if not separator or area not in {"helper", "hook", "schedule", "app"} \
                    or area == "app" and (self.app is None or name != ".env"):
                raise ValueError("file is outside the helper-only transaction write set")


def binding() -> Binding:
    home = Path(os.environ["SHAZZZBOT_HELPER_HOME"])
    inode = json.loads(os.environ["SHAZZZBOT_HELPER_INODE"])
    if not isinstance(inode, list) or len(inode) != 2 or any(type(n) is not int or n < 0 for n in inode):
        raise ValueError("invalid independently recorded helper inode")
    selected = os.environ.get("SHAZZZBOT_HELPER_APP", "")
    app = Path(selected) if selected else None
    if app is not None:
        identity = formats.load(json.loads(read_safe(app / ".setup-identity", private=True)), "install identity", 2)
        identifier = os.environ.get("SHAZZZBOT_BOT_INSTALL_ID", "")
        if identity.get("app") != str(app) \
                or identity.get("host") != host_identity() or identity.get("role") != "bot" \
                or re.fullmatch(r"[0-9a-f]{32}", identifier) is None or identity.get("install_id") != identifier:
            raise ValueError("helper wiring requires an independently verified managed bot")
    return Binding(home, inode, app)


@contextmanager
def roots(path: Path, create: bool = False):
    scope = binding()
    if path != scope.home / "transactions":
        raise ValueError("helper transaction metadata must stay in its private home")
    with scope.opened() as home:
        if create:
            try:
                os.mkdir("transactions", 0o700, dir_fd=home)
                os.fsync(home)
            except FileExistsError:
                pass
        fd = os.open("transactions", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=home)
        try:
            trusted(os.fstat(fd), directory=True)
            if os.fstat(fd).st_mode & 0o077:
                raise ValueError("helper transaction metadata must be private")
            yield fd
        finally:
            os.close(fd)


def read_manifest(folder: Path) -> bytes:
    scope = binding()
    relative = scope.relative(folder) + "/manifest.json"
    with scope.opened() as home:
        return read_at(home, relative, private=True)[0]


def save_manifest(folder: Path, value: dict, data: bytes) -> None:
    scope = binding()
    scope.validate(value)
    relative = scope.relative(folder) + "/manifest.json"
    with scope.opened() as home:
        write_at(home, relative, data)


def home_snapshot(home: Path, app: Path | None, keep: int, expected: list[int], managed: bool = False) -> Path:
    from tools import setup_transaction as transaction

    scope = binding()
    if home != scope.home or expected != scope.inode or app != scope.app or managed != (app is not None):
        raise ValueError("helper snapshot does not match its independently recorded scope")
    if os.environ.get("SHAZZZBOT_HELPER_INSTALLING") != "1":
        raise ValueError("helper-only snapshot requires its installation identity")
    return transaction.snapshot(app, home, home / "transactions", keep)


def _pending(home: Path, folder: Path | None, commit: bool) -> Path | None:
    from tools import setup_transaction as transaction

    scope = binding()
    if home != scope.home:
        raise ValueError("helper pending marker is outside its private home")
    if folder is not None:
        transaction.manifest(folder)
    with roots(home / "transactions", create=folder is not None) as parent:
        try:
            raw = read_at(parent, "pending", private=True)[0]
        except FileNotFoundError:
            current = None
        else:
            if len(raw) > 4096:
                raise ValueError("helper pending marker is too large")
            current = Path(raw.decode().removesuffix("\n"))
            scope.relative(current)
            if raw != (str(current) + "\n").encode() or "\n" in str(current) or "\r" in str(current):
                raise ValueError("invalid helper pending marker")
        if commit:
            if current is not None:
                transaction.manifest(current)
                os.unlink("pending", dir_fd=parent)
                os.fsync(parent)
            return current
        if folder is not None:
            if current is not None and current != folder:
                raise ValueError("another helper transaction needs recovery")
            write_at(parent, "pending", (str(folder) + "\n").encode())
            return folder
        return current


def pending(home: Path, folder: Path | None = None, commit: bool = False) -> Path | None:
    try:
        return _pending(home, folder, commit)
    except FileNotFoundError:
        if folder is not None:
            raise
        with binding().opened() as parent:
            try:
                os.stat("transactions", dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return None
        raise


def recovery(folder: Path, fields: list[str] | None = None) -> list[str] | None:
    from tools.setup_transaction import manifest

    scope = binding()
    relative = scope.relative(folder) + "/recovery.json"
    manifest(folder)
    with scope.opened() as home:
        if fields is None:
            try:
                raw = read_at(home, relative, private=True)[0]
            except FileNotFoundError:
                return None
            return parse_helper_recovery(raw, str(folder), os.environ["SHAZZZBOT_INSTALL_ID"])
        fields = helper_recovery_fields(fields)
        write_at(home, relative, json.dumps(formats.dump({
            "snapshot": str(folder), "install_id": os.environ["SHAZZZBOT_INSTALL_ID"], "state": fields,
        }, 1)).encode())
    return fields


def full_recovery_guard(home: Path, snapshot: Path, *, clear: bool = False) -> None:
    from shazzzbot.helper import footprint
    from tools.setup_transaction import manifest

    value = manifest(snapshot)
    if value.get("helper") != str(home) or value.get("helper_inode") is None \
            or IDENTIFIER.fullmatch(snapshot.name) is None:
        raise ValueError("full recovery does not match this helper")
    with helper_home(home, value["helper_inode"]) as fd:
        if footprint.identity(fd)["install_id"] != os.environ.get("SHAZZZBOT_INSTALL_ID"):
            raise ValueError("helper directory belongs to another installation")
        try:
            current = read_at(fd, FULL_RECOVERY, private=True)[0]
        except FileNotFoundError:
            current = None
        data = (str(snapshot) + "\n").encode()
        if current is not None and current != data:
            raise ValueError("another full setup run needs helper recovery")
        if clear and current is not None:
            unlink_at(fd, FULL_RECOVERY)
        elif not clear and current is None:
            write_at(fd, FULL_RECOVERY, data)


EVIDENCE = "legacy_approved_files"


def _restored(rows: dict, key: str, prior: bytes | None, live) -> tuple[bytes | None, dict | None]:
    """Bytes, owner, and mode a file holds once the planned restore runs."""
    from tools.setup_transaction import digest

    row = rows.get(key)
    if row is None:
        try:
            data, info = live()
        except FileNotFoundError:
            return None, None
        return data, {"uid": info.st_uid, "mode": info.st_mode & 0o7777}
    desired = row["desired"]
    if desired is None:
        return None, None
    merged = row["merged"].encode() if row["merged"] is not None else None
    for data in (merged, prior):
        if data is not None and digest(data) == desired["sha256"]:
            return data, desired
    data = live()[0]
    if digest(data) != desired["sha256"]:
        raise ValueError(f"{key} changed while setup planned its restore")
    return data, desired


def legacy_helper_recovery(folder: Path, app: Path | None, home: Path, scope: str, step: str,
                           expected: str = "") -> str:
    """Prove a markerless v1.0.0 helper backup is this install's and restorable; on save, persist the exact plan.

    The proof digest covers every byte read live in place of a tracked backup, plus the start eligibility, so a
    change between the answer and the save refuses. The plan keeps a digest of the approved helper and hook bytes,
    which verify recomputes on every retry."""
    import hashlib

    from shazzzbot.helper import footprint
    from tools import setup_transaction as transaction
    from tools.setup_helper_legacy import released_startable, verify_released

    if step not in {"check", "save", "verify"} or (step != "check") != bool(expected):
        raise ValueError("invalid legacy helper recovery step")
    if step == "verify":
        recorded = transaction.read_restore_plan(folder, scope, expected.removeprefix("done:")).get(EVIDENCE)
        if recorded is None:
            return ""
    install_id = os.environ.get("SHAZZZBOT_INSTALL_ID", "")
    hook_dir = Path(os.environ.get("SHAZZZBOT_HELPER_HOOK_DIR",
                                   "/boot/config/plugins/user.scripts/scripts/shazzzbot-helper"))
    value = transaction.manifest(folder)
    transaction.check_restore_binding(folder, app, home)
    files = value["files"]
    if value.get("hook") != str(hook_dir):
        raise ValueError("backup does not match this helper hook")
    hook = hook_dir / "script"
    evidence: list[str] = []

    with transaction.lease(value, True) as fd:
        if footprint.identity(fd)["install_id"] != install_id:
            raise ValueError("helper directory belongs to another installation")

        def prior(area: str, name: str, live):
            key = area + "/" + name
            if key in files:
                data = transaction._backup(folder, key, files[key], fd)
                if data is None:
                    raise FileNotFoundError(key)
            else:
                data = live()
            evidence.append(f"{key} {hashlib.sha256(data).hexdigest()}")
            return data

        def read(name: str, limit: int) -> bytes:
            data = prior("helper", name, lambda: footprint.read_at(fd, name, limit))
            if len(data) > limit:
                raise ValueError("legacy helper file exceeds its size limit")
            return data

        body = prior("hook", "script", lambda: footprint.read_hook(hook))
        identity = verify_released(read, body, home, hook, install_id)[1]
        approved = hashlib.sha256("\n".join(evidence).encode()).hexdigest()
        if step == "verify":
            if approved != recorded:
                raise ValueError("the approved helper files changed after recovery was approved")
            LOG.debug("legacy helper recovery verify: backup %s, approved files %s unchanged", folder, approved)
            return ""
        path = hook_dir.parent.parent / "schedule.json"
        try:
            schedule = prior("schedule", "schedule.json", lambda: read_safe(path))
        except FileNotFoundError:
            schedule = None
    value_plan = {**transaction.plan_restore(folder, app, home, scope), EVIDENCE: approved}
    rows = value_plan["files"]
    restored_hook = _restored(rows, "hook/script", body, lambda: read_with_info(hook))
    restored_schedule = _restored(rows, "schedule/schedule.json", schedule, lambda: read_with_info(path))
    for key, (data, meta) in (("hook", restored_hook), ("schedule", restored_schedule)):
        evidence.append(f"restored {key} {'absent' if data is None else transaction.digest(data)} {meta}")
    startable = all(meta is not None and meta["uid"] == 0 and not meta["mode"] & 0o077
                    for _, meta in (restored_hook, restored_schedule)) \
        and released_startable(identity, restored_hook[0], restored_schedule[0], hook)
    evidence.append(f"startable {int(startable)}")
    proof = hashlib.sha256("\n".join(evidence).encode()).hexdigest()
    plan = transaction._canonical(value_plan)
    digest = transaction.digest(plan)
    if step == "save":
        if f"{digest}:{proof}" != expected:
            raise ValueError("the helper backup changed after it was verified")
        transaction.write_restore_plan(folder, scope, plan)
    LOG.debug("legacy helper recovery %s: backup %s, %d files, plan %s, proof %s, startable %s",
              step, folder, len(files), digest, proof, startable)
    return f"{digest} {proof} {int(startable)}"


def pending_app(folder: Path) -> str:
    value = formats.load(json.loads(read_manifest(folder)), "backup manifest", 2)
    selected = value.get("app")
    if selected is None:
        return ""
    if not isinstance(selected, str) or not Path(selected).is_absolute() or ".." in Path(selected).parts \
            or any(c in selected for c in "\r\n\0"):
        raise ValueError("invalid pending helper app path")
    return selected


def main(argv: list[str] | None = None) -> None:
    from tools import setup_transaction as transaction

    action, *args = sys.argv[1:] if argv is None else argv
    scope = binding()
    if action == "snapshot":
        app = Path(args[1]) if args[1] else None
        print(home_snapshot(Path(args[0]), app, int(args[2]), scope.inode, managed=app is not None))
    elif action in {"pending", "commit", "check-pending", "pending-path"}:
        folder = Path(args[1]) if action == "pending" else None
        current = pending(Path(args[0]), folder, commit=action == "commit")
        if action == "check-pending" and current is not None:
            raise ValueError(f"an interrupted helper install needs recovery from {current}")
        if action == "pending-path" and current is not None:
            print(current)
    elif action in {"save-recovery", "read-recovery"}:
        fields = recovery(Path(args[0]), args[1:] if action == "save-recovery" else None)
        if action == "read-recovery" and fields is not None:
            print(*fields)
    elif action == "pending-app":
        print(pending_app(Path(args[0])))
    elif action == "legacy-env-recovery":
        value = transaction.manifest(Path(args[0]))
        if scope.app is None or set(value["files"]) != {"app/.env"}:
            raise ValueError("legacy helper service state cannot be verified")
        transaction.check_restore_binding(Path(args[0]), scope.app, scope.home)
    elif action == "legacy-helper-recovery":
        print(legacy_helper_recovery(Path(args[0]), scope.app, scope.home, "helper-only", *args[1:]))
    elif action in {"restore", "restore-plan", "restore-check", "restore-apply", "restore-verify"}:
        app = Path(args[1]) if args[1] else None
        if app != scope.app or Path(args[2]) != scope.home:
            raise ValueError("helper recovery does not match its independently recorded scope")
        if action == "restore":
            if args[3] not in {"0", "1"}:
                raise ValueError("invalid helper restore flag")
            transaction.restore_snapshot(Path(args[0]), app, scope.home, helper_changed=args[3] == "1")
        else:
            transaction.scoped_restore(action, Path(args[0]), app, scope.home, "helper-only", *args[3:])
    else:
        raise ValueError("unknown helper transaction operation")


if __name__ == "__main__":
    main()
