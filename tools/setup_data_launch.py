from __future__ import annotations

import os
import sys
from pathlib import Path

from tools import setup_data as data
from tools import setup_detect, setup_layout, setup_transaction
from tools.setup_files import opened, read_at, read_safe, write_at
from tools.setup_journal import IMAGE, launch_digest, parse, read_launch

GENERATION_ENV = "SHAZZZBOT_DATA_GENERATION"
INSTALL_LABEL = "org.shazzzbot.install"
TXN_LABEL = "org.shazzzbot.txn"


def _expected(app: Path, generation: data.Generation, slot: str, method: str,
              socket: Path) -> dict[Path, tuple[Path, bool]]:
    from tools.setup_config import dotenv

    if slot in {"docker-proxy", "shazzzbot-proxy"}:
        return {Path("/usr/local/etc/haproxy/haproxy.cfg"): (app / "docker-proxy/haproxy.cfg", False),
                Path("/var/run/docker.sock"): (socket, True)}
    result = {Path("/data"): (generation.path(app), True),
              data.UPGRADE_MOUNT: (generation.path(app).parent, False)}
    if slot in {"relay", "shazzzbot-relay"}:
        return result
    profile = setup_layout.bot_mounts(app / "config.toml")
    env = dotenv(read_safe(app / ".env", private=True).decode())
    result[Path("/config/config.toml")] = (app / "config.toml", False)
    if profile != "api":
        result[Path("/run/shazzzbot-helper")] = (data._path(env.get("HELPER_SOCKET_DIR")), False)
    if profile == "files":
        result[Path("/host/proc")] = (Path("/proc"), False)
        result[Path("/host/sys")] = (Path("/sys"), False)
        result[Path("/host/emhttp")] = (data._path(env.get("EMHTTP_DIR") or "/var/local/emhttp"), False)
        notify = (env.get("NOTIFY_DIR") or "/tmp/notifications").rstrip("/") or "/"
        path = Path(notify)
        if path.is_absolute() and not {".", ".."} & set(notify.split("/")) and path.is_dir() \
                and not path.is_symlink() and (method.startswith("compose-") or "," not in notify):
            result[Path("/host/notifications")] = (path, False)
    return result


def _matches(row: dict, expected: dict[Path, tuple[Path, bool]]) -> bool:
    actual = []
    for mount, target, kind, writable in data._mounts(row, resolve=False):
        if kind == "tmpfs" and target == Path("/tmp"):
            continue
        if kind != "bind":
            return False
        actual.append((target, (mount, writable)))
    return len(actual) == len(expected) and dict(actual) == expected


def slots(role: str, method: str) -> tuple[str, ...]:
    compose = method.startswith("compose-")
    if role == "relay":
        return ("relay" if compose else "shazzzbot-relay",)
    if role != "bot":
        raise ValueError("invalid data launch role")
    if method == "bot-only":
        return ("shazzzbot",)
    return ("docker-proxy" if compose else "shazzzbot-proxy", "shazzzbot")


def _inspect(folder: Path, launch: dict, method: str, role: str, socket: Path, *, before_start: bool) -> str:
    intent, _ = data._load(folder)
    generation = data.verify(folder)
    previous = data.Generation.load(intent["source"])
    app = Path(intent["app"])
    order = slots(role, method)
    if launch.keys() != set(order):
        raise ValueError("data candidate launch does not cover its exact slots")
    rows = setup_detect.data_inventory()
    by_id = {row["id"]: row for row in rows}
    seen = set()
    for slot in order:
        entry = launch[slot]
        if not isinstance(entry, dict) or set(entry) != {"id", "image"} \
                or not isinstance(entry["id"], str) or data.CONTAINER_ID.fullmatch(entry["id"]) is None \
                or not isinstance(entry["image"], str) or IMAGE.fullmatch(entry["image"]) is None:
            raise ValueError("invalid data candidate launch entry")
        identifier = entry["id"]
        row = by_id.get(identifier)
        labels = (row["labels"] or {}) if row is not None else {}
        if row is None or identifier in seen or labels.get(INSTALL_LABEL) != intent["install_id"] \
                or labels.get(TXN_LABEL) != folder.name or before_start and row["state"] != "created":
            raise ValueError(f"data candidate {slot} changed identity")
        if method.startswith("compose-"):
            if labels.get("com.docker.compose.service") != slot \
                    or labels.get("com.docker.compose.project") != setup_layout.project(role):
                raise ValueError(f"data candidate {slot} changed Compose ownership")
        elif row["name"] != "/" + slot:
            raise ValueError(f"data candidate {slot} changed container name")
        if slot in {"docker-proxy", "shazzzbot-proxy"}:
            for mount in row["mounts"]:
                if isinstance(mount, dict) and mount.get("Destination") == "/var/run/docker.sock":
                    source = mount.get("Source")
                    if isinstance(source, str) and Path(source) == socket:
                        mount["Source"] = str(socket)
        if not _matches(row, _expected(app, generation, slot, method, socket)) \
                or setup_detect.data_image(identifier) != entry["image"]:
            raise ValueError(f"data candidate {slot} changed image or mounts")
        seen.add(identifier)
    data._writers(rows, previous.path(app))
    marked = {row["id"] for row in rows if (row["labels"] or {}).get(TXN_LABEL) == folder.name}
    if marked != seen:
        raise ValueError("another container has the data transaction label")
    primary = launch[order[-1]]["id"]
    if setup_detect.data_environment(primary).get(GENERATION_ENV) != generation.name:
        raise ValueError("data candidate has no matching upgrade gate setting")
    data._writers(rows, generation.path(app).parent, exempt=primary, referenced=True)
    return primary


def register(folder: Path, method: str, role: str, socket: Path, raw: str) -> None:
    entries = {}
    for line in raw.splitlines():
        slot, identifier, image = line.split()
        if slot in entries:
            raise ValueError("duplicate data candidate slot")
        entries[slot] = {"id": identifier, "image": image}
    _, state = data._load(folder)
    _inspect(folder, entries, method, role, socket, before_start=True)
    if state["launch"] and state["launch"] != entries:
        raise ValueError("data candidate launch changed after registration")
    state["launch"] = entries
    data._progress_write(folder, state)
    data.LOG.debug("Recorded exact data candidate container identities")


def verified(folder: Path, method: str, role: str, socket: Path) -> str:
    _, state = data._load(folder)
    return _inspect(folder, state["launch"], method, role, socket, before_start=False)


def pointer(folder: Path) -> bytes:
    intent, _ = data._load(folder)
    candidate = data.verify(folder)
    with opened(Path(intent["app"]), directory=True) as fd:
        data._check_app(fd, intent)
        active, prior = data._selection(fd, intent["install_id"], intent["uid"])
        retired = data.Generation.load(intent["retired"]) if intent["retired"] is not None else None
        if active != data.Generation.load(intent["source"]) or prior != retired:
            raise ValueError("the previous data selection changed before publication")
    return data._encoded({"format": 1, "install_id": intent["install_id"],
                          "active": data.asdict(candidate), "prior": intent["source"]})


def _committed(folder: Path, intent: dict, method: str, role: str, socket: Path) -> None:
    state = parse(read_safe(folder.parent / ("journal." + folder.name), private=True), folder.name)
    if (state["app_dir"], state["backup_root"], state["install_id"], state["method"], state["role"],
        Path(state["docker_sock"]), state["committed"], state["rolled_back"], state["service_changed"]) != (
        intent["app"], str(folder.parent), intent["install_id"], method, role, data._path(str(socket)), "1", "0", "1",
    ) or not state["launch_sha"]:
        raise ValueError("the app data generation is not durably committed")


def _proof(folder_fd: int, name: str, expected: bytes) -> None:
    raw, info = read_at(folder_fd, name)
    if raw != expected or info.st_mode & 0o7777 != 0o444 or info.st_nlink != 1:
        raise ValueError(f"invalid data generation {name} proof")


def _publish_proof(fd: int, name: str, expected: bytes) -> None:
    try:
        _proof(fd, name, expected)
    except FileNotFoundError:
        write_at(fd, name, expected, mode=0o444)
        _proof(fd, name, expected)


def _published(folder: Path, method: str, role: str, socket: Path, *, publish: bool) -> tuple[str, ...]:
    intent, state = data._load(folder)
    _committed(folder, intent, method, role, socket)
    primary = _inspect(folder, state["launch"], method, role, socket, before_start=False)
    candidate = data.Generation.load(state["candidate"])
    previous = data.Generation.load(intent["source"])
    expected = (candidate.name + "\n").encode()
    with opened(Path(intent["app"]), directory=True) as root:
        data._check_app(root, intent)
        if data._selection(root, intent["install_id"], intent["uid"]) != (candidate, previous):
            raise ValueError("the committed data selection changed")
        with data._directory(root, candidate.name) as fd:
            if data._inode(os.fstat(fd)) != candidate.outer:
                raise ValueError("the committed data generation changed identity")
            if publish:
                try:
                    _publish_proof(fd, "admitted", expected)
                except (OSError, ValueError) as error:
                    data.LOG.debug("Optional data admission marker unavailable (%s)", type(error).__name__)
                _publish_proof(fd, "committed", expected)
                data.LOG.debug("Published durable admission for the committed data generation")
            _proof(fd, "committed", expected)
    order = slots(role, method)
    return (primary, *(state["launch"][slot]["id"] for slot in order[:-1]))


def publish_admission(folder: Path, method: str, role: str, socket: Path) -> tuple[str, ...]:
    return _published(folder, method, role, socket, publish=True)


def verify_committed(folder: Path, method: str, role: str, socket: Path) -> tuple[str, ...]:
    return _published(folder, method, role, socket, publish=False)


def absent_launch(folder: Path, app: Path, owner: str, role: str | None = None) -> dict:
    txn = folder.name
    journal = parse(read_safe(folder.parent / f"journal.{txn}", private=True), txn)
    if (journal["app_dir"], journal["backup_root"], journal["install_id"]) != (str(app), str(folder.parent), owner) \
            or role is not None and journal["role"] != role or not journal["st_ref"]:
        raise ValueError("absent launch does not match the retained installation")
    raw = read_safe(folder.parent / f"launch.{txn}.json", private=True)
    if launch_digest(raw) != journal["launch_sha"]:
        raise ValueError("absent launch record digest changed")
    launch = read_launch(raw, txn, journal)
    if any(row is not None for row in launch["services"].values()):
        raise ValueError("the recorded launch has an occupied slot")
    data.LOG.debug("Verified the recorded absent launch for %s", launch["role"])
    return launch


def verify_restore(folder: Path, identifier: str, *, before: bool) -> None:
    value = setup_transaction.manifest(folder)
    app = Path(value["app"])
    if before:
        expected = setup_transaction.previous_data_binds(folder, value, app)
    else:
        try:
            raw = read_safe(app / data.POINTER, private=True)
        except FileNotFoundError:
            raw = None
        expected = data.previous_binds(folder, raw)
    install_id = value["app_data"]["install_id"]
    if identifier == "absent":
        from tools.setup_data_consumer import retained

        launch = absent_launch(folder, app, install_id)
        rows = setup_detect.data_inventory()
        if before:
            data._writers(rows, Path(expected["/data"]), referenced=True)
        else:
            generation = retained(app, install_id, launch["role"], value["app_data"]["uid"], rows)
            if generation.path(app) != Path(expected["/data"]):
                raise ValueError("restored data differs from the retained launch")
        data.LOG.debug("Verified retained app data for the absent launch during recovery")
        return
    row = data._old_container(setup_detect.data_inventory(), identifier, install_id)
    for target, source in expected.items():
        data._container_mount(row, Path(target), Path(source), target == "/data")
    data.LOG.debug("Verified the previous app data binds for recovery")


def rollback_candidates(folder: Path, method: str, role: str) -> list[str]:
    intent, state = data._load(folder)
    order = slots(role, method)
    found: dict[str, str] = {}
    for row in setup_detect.data_inventory():
        labels = row["labels"] or {}
        if labels.get(TXN_LABEL) != folder.name:
            continue
        name = row["name"].removeprefix("/")
        slot = name.removesuffix(f"-new-{folder.name}")
        identifier = row["id"]
        if slot not in order or slot in found or labels.get(INSTALL_LABEL) != intent["install_id"] \
                or data.CONTAINER_ID.fullmatch(identifier) is None or (
                    state["launch"] and identifier != state["launch"].get(slot, {}).get("id")
                ):
            raise ValueError("unexpected container in the app data transaction")
        found[slot] = identifier
    return [found[slot] for slot in reversed(order) if slot in found]


def manage(action: str, folder: Path, args: list[str]) -> None:
    if action == "data-pointer" and not args:
        sys.stdout.buffer.write(pointer(folder))
        return
    if action in {"data-check-restore", "data-restored"}:
        identifier, = args
        verify_restore(folder, identifier, before=action == "data-check-restore")
        return
    if action == "data-rollback-candidates":
        print("\n".join(rollback_candidates(folder, *args)))
        return
    method, role, socket = args
    path = data._path(str(Path(socket)))
    if action == "data-register-launch":
        raw = sys.stdin.read(2049)
        if len(raw) > 2048:
            raise ValueError("data candidate inventory exceeds its limit")
        register(folder, method, role, path, raw)
    elif action == "data-verify-launch":
        print(verified(folder, method, role, path))
    elif action == "data-publish-admission":
        print(*publish_admission(folder, method, role, path))
    elif action == "data-verify-committed":
        print(*verify_committed(folder, method, role, path))
    else:
        raise ValueError("unknown data launch operation")
