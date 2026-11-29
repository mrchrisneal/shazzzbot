"""Read-only views of the selected application data generation."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from shazzzbot.helper import formats
from tools import setup_data as data
from tools import setup_detect, setup_ledger
from tools.setup_files import _read_fd, host_identity, opened, private_env, read_safe, trusted


def _generation_root(path: Path) -> bool:
    return path.name.startswith("data.") and data.TXN.fullmatch(path.name[5:]) is not None


def install_root(mount: dict) -> Path | None:
    source = Path(mount["source"])
    destination = mount["destination"]
    if destination == "/config":
        return source
    if destination == str(data.UPGRADE_MOUNT):
        return source.parent if _generation_root(source) else None
    if destination == "/data" and source.name == "data" and _generation_root(source.parent):
        return source.parent.parent
    return source.parent


def has_pointer(app: Path) -> bool:
    pointer = app / data.POINTER
    return pointer.exists() or pointer.is_symlink()


def selected(app: Path, install_id: str, uid: int, *, proof: bool = False) -> data.Generation:
    with opened(app, directory=True) as fd:
        active, _ = data._selection(fd, install_id, uid)
        if proof and active.name != "data":
            from tools.setup_data_launch import _proof

            with data._directory(fd, active.name) as folder:
                _proof(folder, "committed", (active.name + "\n").encode())
    data.LOG.debug("Selected application data generation %s", active.name)
    return active


def retained_slots_absent(rows: list[dict], role: str, method: str, install_id: str, project: str,
                          slots: tuple[str, ...]) -> None:
    names = ({name for slot in slots for name in (f"{project}-{slot}-1", f"{project}_{slot}_1")}
             if project else set(slots))
    for row in rows:
        name = row["name"].removeprefix("/")
        labels = row["labels"] or {}
        parked = labels.get("org.shazzzbot.install") == install_id and any(
            name.startswith((slot + "-prev-", slot + "-new-")) for slot in slots)
        if parked:
            data.LOG.debug("Refused the retained launch because a parked container is present")
            raise ValueError("a container kept by an unfinished recovery still exists")
        if name in names or (project and labels.get("com.docker.compose.project") == project
                             and labels.get("com.docker.compose.service") in slots):
            data.LOG.debug("Refused the retained launch because a recorded slot is occupied")
            raise ValueError("a recorded container slot is occupied; left unchanged")
    data.LOG.debug("Verified absent %s container slots for %s", role, method)


def retained(app: Path, install_id: str, role: str, uid: int, rows: list[dict]) -> data.Generation:
    from tools.setup_journal import launch_slots
    from tools.setup_layout import state_values

    state = formats.load(json.loads(read_safe(app / ".setup-state", private=True)), "install state", 1)
    method, expected_role, ref = state_values(state)
    identity = formats.load(json.loads(read_safe(app / ".setup-identity", private=True)), "install identity", 2)
    if (expected_role != role or not isinstance(identity.get("files"), dict)
            or tuple(identity.get(key) for key in ("host", "app", "install_id", "role", "method", "ref"))
            != (host_identity(), str(app), install_id, role, method, ref)):
        raise ValueError("retained installation identity does not match its host and deployment state")
    try:
        pointer = hashlib.sha256(read_safe(app / data.POINTER, private=True)).hexdigest()
    except FileNotFoundError:
        pointer = None
    if identity["files"].get(data.POINTER) != pointer:
        raise ValueError("retained data selection differs from its recorded install identity")
    project, slots = launch_slots(role, method)
    retained_slots_absent(rows, role, method, install_id, project, slots)
    active = selected(app, install_id, uid, proof=True)
    data._writers(rows, active.path(app), referenced=True)
    if role == "relay":
        verify_relay_files(app, active, uid)
    data.LOG.debug("Selected retained data generation %s after proving its launch absent", active.name)
    return active


def previous(app: Path, install_id: str, identifier: str, role: str, uid: int,
             rows: list[dict]) -> tuple[data.Generation, dict[str, str]]:
    if identifier == "absent":
        generation = retained(app, install_id, role, uid, rows)
        source = generation.path(app)
        binds = {"/data": str(source)}
        if generation.name != "data":
            binds[str(data.UPGRADE_MOUNT)] = str(source.parent)
        if role == "bot":
            binds["/config/config.toml"] = str(app / "config.toml")
        return generation, binds
    row = data._old_container(rows, identifier, install_id)
    generation = data.deployed(app, install_id, row, role, uid)
    targets = {Path("/data"), Path("/config/config.toml"), data.UPGRADE_MOUNT}
    binds = {str(target): str(path) for path, target, _, _ in data._mounts(row, resolve=False)
             if path is not None and target in targets}
    return generation, binds


def copy_omissions(app: Path, identifier: str, role: str, candidate_env: Path,
                   candidate_config: Path | None) -> tuple[str, ...]:
    from tools.setup_config import dotenv

    old_config = new_config = b""
    if role == "bot":
        if candidate_config is None:
            raise ValueError("candidate bot config is required for data preflight")
        old_config = read_safe(app / "config.toml", private=True)
        new_config = read_safe(candidate_config, private=True)
    new_env = dotenv(private_env(candidate_env, os.geteuid(), relay=role == "relay").decode())
    if identifier == "absent":
        old_env = dotenv(private_env(app / ".env", os.geteuid(), relay=role == "relay").decode())
    else:
        old_env = setup_detect.data_environment(identifier)
    old_stored, old_ephemeral = data._layout(role, old_config, old_env)
    new_stored, new_ephemeral = data._layout(role, new_config, new_env)
    if role == "relay" and old_stored != new_stored:
        raise ValueError("RELAY_DIR cannot change during a data generation upgrade")
    data._check_ephemeral(old_stored, new_ephemeral)
    if identifier == "absent":
        return ()
    return tuple(sorted(str(path) for path in old_ephemeral - old_stored - new_stored))


def reported_data(app: Path, row: dict, owner: str, uid: int) -> Path | None:
    mounts = row["mounts"]
    observed = [Path(mount["source"]) for mount in mounts if mount["destination"] == "/data"]
    proof = [mount for mount in mounts if mount["destination"] == str(data.UPGRADE_MOUNT)]
    managed = has_pointer(app) or bool(proof) or any(
        install_root({"source": path, "destination": "/data"}) != path.parent for path in observed)
    if not managed:
        return None
    generation = selected(app, owner, uid, proof=True)
    if generation.name == "data":
        raise ValueError("a legacy install cannot have a data generation proof bind")
    active = generation.path(app)
    if len(observed) != 1 or data.resolve_deployed_bind(app, observed[0]) != active:
        raise ValueError("deployed /data bind differs from the recorded data generation")
    if len(proof) != 1 or data.resolve_deployed_bind(app, Path(proof[0]["source"])) != active.parent \
            or proof[0].get("type") != "bind" or proof[0].get("writable") is not False:
        raise ValueError("deployed proof bind differs from the recorded data generation")
    storage = next(mount for mount in mounts if mount["destination"] == "/data")
    if storage.get("type") != "bind" or storage.get("writable") is not True:
        raise ValueError("deployed data generation is not a writable bind")
    return active


def runtime(app: Path, install_id: str, identifier: str, role: str, uid: int) -> None:
    row = data._old_container(setup_detect.data_inventory(), identifier, install_id)
    active = data.deployed(app, install_id, row, role, uid)
    if active != selected(app, install_id, uid, proof=True) \
            or setup_detect.data_environment(identifier).get("SHAZZZBOT_DATA_GENERATION") != active.name:
        raise ValueError("container does not use the committed data generation")


def relay_directory(app: Path) -> Path:
    from tools.setup_config import dotenv

    try:
        env = dotenv(private_env(app / ".env", os.geteuid(), relay=True).decode())
    except FileNotFoundError:
        env = {}
    return data._data_relative(env.get("RELAY_DIR", "/data"), "RELAY_DIR", root=True)


@contextmanager
def _relay_store(app: Path, active: data.Generation | None, uid: int) -> Iterator[int]:
    relative = relay_directory(app)
    with ExitStack() as stack:
        root = stack.enter_context(opened(app, directory=True))
        actual, directory = stack.enter_context(data._store(root, active.name if active else "data", uid))
        if active is not None and actual != active:
            raise ValueError("relay data generation changed while reading its identity")
        mount = setup_ledger._mount_id(directory)
        for name in relative.parts:
            directory = stack.enter_context(data._directory(directory, name))
            trusted(os.fstat(directory), directory=True, uid=uid)
            if setup_ledger._mount_id(directory) != mount:
                raise ValueError("relay identity is on a different mount")

        yield directory


def verify_relay_files(app: Path, active: data.Generation, uid: int) -> None:
    with _relay_store(app, active, uid) as directory:
        mount = setup_ledger._mount_id(directory)
        for name in ("api.key", "cert.pem", "key.pem"):
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            try:
                info = os.fstat(fd)
                trusted(info, directory=False, uid=uid)
                if info.st_nlink != 1 or not info.st_size or setup_ledger._mount_id(fd) != mount \
                        or name != "cert.pem" and info.st_mode & 0o077:
                    raise ValueError("invalid retained relay credential")
            finally:
                os.close(fd)


def relay_pair(app: Path, install_id: str) -> tuple[str, str]:
    import ssl

    def read(directory: int, name: str, *, private: bool = False) -> tuple[bytes, os.stat_result]:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            return _read_fd(fd, private=private, uid=10001)
        finally:
            os.close(fd)

    active = selected(app, install_id, 10001, proof=True) if has_pointer(app) else None
    with _relay_store(app, active, 10001) as directory:
        key, info = read(directory, "api.key", private=True)
        if stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
            raise ValueError("invalid relay key mode")
        cert, _ = read(directory, "cert.pem")
    try:
        token = key.decode("ascii").strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{32,}", token) is None:
            raise ValueError("invalid relay key")
        return token, hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.decode("ascii"))).hexdigest()
    except ValueError:
        raise ValueError("invalid relay key or certificate") from None


def inventory(app: Path, backup: Path, install_id: str) -> list[tuple[str, Path | None]]:
    if has_pointer(app):
        selected(app, install_id, runtime_uid(), proof=True)
    ledger = backup / setup_ledger.NAME
    results: list[tuple[str, Path | None]] = []
    with opened(app, directory=True) as fd:
        for name in sorted(os.listdir(fd)):
            if not name.startswith("data."):
                continue
            path = app / name
            if not name.isascii() or not name.isprintable():
                results.append(("unknown", None))
                continue
            owned = data.TXN.fullmatch(name[5:]) and setup_ledger.created(ledger, install_id, str(path))
            if owned:
                with data._directory(fd, name) as folder:
                    data._outer(fd, folder)
            results.append(("owned" if owned else "kept", path))
    data.LOG.debug("Found %d managed-name data entries for uninstall", len(results))
    return results


def runtime_uid() -> int:
    return os.geteuid() if os.environ.get("SHAZZZBOT_REQUIRE_ROOT") == "0" else 10001
