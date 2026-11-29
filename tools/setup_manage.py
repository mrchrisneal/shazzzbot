from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from shazzzbot.helper import formats
from tools import setup_artifacts as artifacts
from tools import setup_transaction as transaction
from tools.setup_files import (
    helper_home,
    host_identity,
    inspect_file,
    install_identity,
    opened,
    private_env,
    read_at,
    read_safe,
    select_pinned_helper,
    trusted_code,
    verify_pin,
    write_safe,
)


def managed_names(role: str, method: str) -> tuple[str, ...]:
    if role not in {"bot", "relay"} or method not in {"compose-build", "compose-image", "docker-run", "bot-only"}:
        raise ValueError("unknown install role or method")
    if role == "relay" and method == "bot-only":
        raise ValueError("unknown install role or method")
    names: tuple[str, ...] = ()
    if method in {"compose-build", "compose-image"}:
        names = ("compose.relay.yaml" if method == "compose-build" and role == "relay" else "compose.yaml",)
    if role == "bot" and method != "bot-only":
        names += ("docker-proxy/haproxy.cfg",)
    return names


def proxy_rollback_readable(app: Path, folder: Path, helper: Path, source: Path, uid: int,
                            primary_gid: int | None, groups: set[int], *, manifest: dict | None = None) -> None:
    from tools.setup_data import resolve_deployed_bind

    name = "docker-proxy/haproxy.cfg"
    cfg = app / name
    if not source.is_absolute() or ".." in source.parts or resolve_deployed_bind(app, source) != cfg:
        raise ValueError("previous Docker proxy configuration bind differs from the install path")
    value = transaction.verify_snapshot(folder, app, helper) if manifest is None else manifest
    entry = value["files"].get("app/" + name)
    if entry is None:
        with opened(cfg) as fd:
            info = os.fstat(fd)
        owner, group, mode = info.st_uid, info.st_gid, info.st_mode & 0o777
    else:
        before = entry["before"]
        if before is None:
            raise ValueError("previous Docker proxy configuration is missing from the backup")
        owner, group, mode = before["uid"], before["gid"], before["mode"]
    if uid == owner:
        needed = 0o400
    elif group == primary_gid or group in groups:
        needed = 0o040
    else:
        needed = 0o044 if primary_gid is None else 0o004
    readable = mode & needed == needed
    if os.environ.get("SHAZZZBOT_SETUP_DEBUG") == "1":
        print(f"DEBUG: Previous Docker proxy UID {uid}, preimage mode {mode:04o}, "
              f"read access {'granted' if readable else 'refused'}", file=sys.stderr)
    if not readable:
        raise ValueError("previous Docker proxy has no read access to the restored HAProxy configuration")


def identity(app: Path, role: str, method: str, ref: str) -> bytes:
    identifier = os.environ.get("SHAZZZBOT_INSTALL_ID", "")
    if re.fullmatch(r"[0-9a-f]{32}", identifier) is None:
        raise ValueError("invalid install id")
    values = {}
    names = (".env", "config.toml", ".setup-data") if role == "bot" else (".env", ".setup-data")
    for name in names + managed_names(role, method):
        try:
            data = read_safe(app / name, private=name in transaction.PRIVATE_FILES)
        except FileNotFoundError:
            continue
        values[name] = hashlib.sha256(data).hexdigest()
    return json.dumps(formats.dump({"host": host_identity(),
                       "install_id": identifier,
                       "app": str(app), "role": role, "method": method,
                       "ref": ref, "files": values}, 2), sort_keys=True).encode()


def compose_stale_id(app: Path, observed: str, role: str, method: str, ref: str) -> bool:
    from tools.setup_config import dotenv

    expected = os.environ.get("SHAZZZBOT_INSTALL_ID", "")
    if method not in {"compose-image", "compose-build"} or role not in {"bot", "relay"} \
            or re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+|[0-9a-f]{40}", ref) is None \
            or re.fullmatch(r"[0-9a-f]{32}", expected) is None \
            or re.fullmatch(r"[0-9a-f]{32}", observed) is None or observed == expected:
        return False
    try:
        identity = formats.load(json.loads(read_safe(app / ".setup-identity", private=True)), "install identity", 2)
        if tuple(identity.get(key) for key in ("install_id", "host", "app", "role", "method", "ref")) != (
            expected, host_identity(), str(app), role, method, ref,
        ):
            return False
        values = dotenv(private_env(app / ".env", os.geteuid(), relay=role == "relay").decode())
    except (OSError, ValueError, TypeError, RecursionError):
        return False
    return values.get("SHAZZZBOT_INSTALL_ID") == observed


def managed_files(app: Path, role: str, method: str) -> None:
    value = formats.load(json.loads(read_safe(app / ".setup-identity", private=True)), "install identity", 2)
    if not isinstance(value.get("files"), dict):
        raise TypeError("unsupported install identity")
    for name in managed_names(role, method):
        try:
            data = read_safe(app / name)
        except FileNotFoundError:
            continue
        if name not in value["files"] or hashlib.sha256(data).hexdigest() != value["files"][name]:
            raise ValueError(f"managed file {name} changed; reconcile it before upgrading")


def remove_managed(app: Path, role: str, method: str, ledger: Path, install_id: str) -> list[str]:
    """Deletes each managed file whose bytes still match the install identity, inside the recorded app directory."""
    from tools import setup_ledger

    names = managed_names(role, method)
    items = setup_ledger._items(ledger, install_id)
    with opened(app, directory=True) as fd:
        if not setup_ledger._recorded(items, str(app), os.fstat(fd), created=False):
            return [f"kept {app / name}" for name in names]
        value = formats.load(json.loads(read_at(fd, ".setup-identity", private=True)[0]), "install identity", 2)
        if not isinstance(value.get("files"), dict):
            raise TypeError("unsupported install identity")
        results = []
        for name in names:
            try:
                data = read_at(fd, name)[0]
            except FileNotFoundError:
                continue
            if value["files"].get(name) != hashlib.sha256(data).hexdigest():
                results.append(f"kept {app / name}")
                continue
            folder, leaf = os.path.split(name)
            parent = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd) if folder else fd
            try:
                os.unlink(leaf, dir_fd=parent)
            finally:
                if parent != fd:
                    os.close(parent)
            results.append(f"removed {app / name}")
    return results


def check_saved_owner(root: Path, app: Path, install_id: str) -> str:
    machine = host_identity()
    saved = formats.load(json.loads(read_safe(root / "install-identity.json", private=True)),
                         "saved install identity", 1)
    if re.fullmatch(r"[0-9a-f]{32}", install_id) is None \
            or saved != {"format": 1, "host": machine, "app": str(app), "install_id": install_id}:
        raise ValueError("backup installation identity mismatch")
    return machine


def _legacy_context(folder: Path, app: Path, requested_helper: Path, install_id: str,
                    *, journal_exists: bool = False) -> dict[str, str]:
    from shazzzbot.helper import footprint
    from tools.setup_journal import TXN
    from tools.setup_layout import state_values

    root = folder.parent
    if TXN.fullmatch(folder.name) is None or read_safe(root / "pending", private=True) != (str(folder) + "\n").encode():
        raise ValueError("invalid legacy recovery marker")
    for prefix in ("journal", "parked", "commit"):
        if prefix == "journal" and journal_exists:
            continue
        artifact = root / (prefix + "." + folder.name)
        if artifact.exists() or artifact.is_symlink():
            raise ValueError("a legacy marker cannot use modern recovery metadata")
    machine = check_saved_owner(root, app, install_id)
    value = transaction.manifest(folder)
    if "app_data" in value:
        raise ValueError("a data generation transaction requires its setup recovery journal")
    helper = Path(value["helper"])
    if helper != requested_helper and helper != footprint.resolve_home(requested_helper):
        raise ValueError("legacy backup helper directory mismatch")
    transaction.check_restore_binding(folder, app, helper)

    def previous(name: str) -> bytes | None:
        key = "app/" + name
        if key in value["files"]:
            return transaction._backup(folder, key, value["files"][key], None)
        try:
            return read_safe(app / name, private=True)
        except FileNotFoundError:
            return None

    identities = []
    prior = previous(".setup-identity")
    try:
        live = read_safe(app / ".setup-identity", private=True)
    except FileNotFoundError:
        live = None
    for data in (prior, live):
        if data is None:
            continue
        record = formats.load(json.loads(data), "install identity", 2)
        if (record.get("host"), record.get("app"), record.get("install_id")) != (machine, str(app), install_id):
            raise ValueError("legacy install identity does not agree with the backup")
        identities.append((record["method"], record["role"]))
    if not identities or len(set(identities)) != 1:
        raise ValueError("legacy deployment method or role cannot be verified")
    method, role = identities[0]
    managed_names(role, method)
    state = previous(".setup-state")
    ref = ""
    if state is not None:
        old_method, old_role, ref = state_values(formats.load(json.loads(state), "deployment state", 1))
        if (old_method, old_role) != (method, role):
            raise ValueError("legacy deployment state does not agree with the backup")
    images = value["images"]
    if set(images) != {"bot", "proxy"} or any(not isinstance(item, str) or item and
                                             re.fullmatch(r"sha256:[0-9a-f]{64}", item) is None
                                             for item in images.values()):
        raise ValueError("invalid legacy image identities")
    return {
        "method": method, "role": role, "st_ref": ref, "helper_dir": str(helper),
        "helper_changed": str(int(value.get("helper_inode") is not None)),
        "old_bot_image": images["bot"], "old_proxy_image": images["proxy"],
    }


def legacy_context(folder: Path, app: Path, requested_helper: Path, install_id: str) -> bytes:
    from tools.setup_journal import shell

    return shell(_legacy_context(folder, app, requested_helper, install_id), legacy=True)


LEGACY_INSPECT = (
    '{"id":{{json .Id}},"name":{{json .Name}},"image":{{json .Image}},"created":{{json .Created}},'
    '"state":{{json .State.Status}},"config":{{json .Config}},"host":{{json .HostConfig}},"mounts":{{json .Mounts}}}'
)


def _legacy_proxy(app: Path, folder: Path, helper: Path, manifest: dict, socket: Path,
                  info: dict, binds: dict) -> None:
    user, sep, group = info["config"]["User"].partition(":")
    supplemental = info["host"].get("GroupAdd") or []
    if not isinstance(supplemental, list) or any(
        not isinstance(piece, str) or re.fullmatch(r"[0-9]{1,10}", piece) is None
        or int(piece) >= 2**32 - 1 for piece in (user, *((group,) if sep else ()), *supplemental)
    ):
        raise ValueError("previous proxy user or groups are invalid")
    uid, gid = int(user), int(group) if sep else None
    groups = {int(item) for item in supplemental}
    source, kind, writable = binds["/var/run/docker.sock"]
    if source is None or kind != "bind" or not writable:
        raise ValueError("previous proxy Docker socket bind is invalid")
    bound, selected = source.stat(), socket.stat()
    if not stat.S_ISSOCK(bound.st_mode) or (bound.st_dev, bound.st_ino) != (selected.st_dev, selected.st_ino):
        raise ValueError("previous proxy Docker socket bind differs from the selected socket")
    bits = 0o600 if uid == bound.st_uid else 0o060 if bound.st_gid in groups | {gid} else 0
    if not bits or bound.st_mode & bits != bits:
        raise ValueError("previous proxy cannot use the selected Docker socket")
    source, kind, writable = binds["/usr/local/etc/haproxy/haproxy.cfg"]
    if source is None or kind != "bind" or writable:
        raise ValueError("previous proxy configuration bind is invalid")
    proxy_rollback_readable(app, folder, helper, source, uid, gid, groups, manifest=manifest)


def _legacy_spec(folder: Path, app: Path, helper: Path, socket: Path, context: dict[str, str],
                 owner: str, rows: list[list[str]], missing: dict[str, dict],
                 network_mismatches: list[str], staged: dict[str, str]) -> str:
    from shazzzbot.helper.recovery_journal import IMAGE, SHA, launch_slots
    from tools.setup_data import _mounts, resolve_deployed_bind
    from tools.setup_detect import _run
    from tools.setup_legacy_launch import check_stopped_evidence, container_timestamp

    method, role = context["method"], context["role"]
    project, slots = launch_slots(role, method)
    manifest = transaction.manifest(folder)
    created = manifest["created_ns"]
    if type(created) is not int or created <= 0 or [row[0] for row in rows] != list(slots):
        raise ValueError("invalid legacy snapshot time or slot inventory")
    recorded = (context["old_bot_image"], context["old_proxy_image"])
    inspected = []
    for index, (row, expected) in enumerate(zip(rows, recorded, strict=False)):
        slot, state, image, identifier, replacement = row
        if project and not expected and row[1:] == ["absent", "", "-", "-"]:
            inspected.append({"absent": slot})
            _legacy_debug(f"verified {slot} is absent (leave absent)")
            continue
        keep_stopped = not expected and bool(project) and state in {"exited", "created"}
        if slot in missing:
            from tools.setup_legacy_launch import replacement_matches

            launch = missing[slot]
            if image != expected or identifier != "-":
                raise ValueError(f"previous image differs for missing slot {slot}")
            if replacement != "-":
                query = LEGACY_INSPECT[:-1] + ',"networks":{{json .NetworkSettings.Networks}}}'
                info = json.loads(_run(["docker", "inspect", "--format", query, replacement]))
                if info["id"] != replacement or info["state"] != state \
                        or state not in {"created", "exited", "running"} \
                        or container_timestamp(info["created"]) < created or not project and info["name"] != "/" + slot:
                    raise ValueError(f"replacement container state or identity differs for {slot}")
                if not replacement_matches(info, launch, slot, project, app):
                    network_mismatches.append(replacement)
            elif state != "absent":
                # Unreachable: a missing slot can be non-absent only with a replacement ID. reviewed 2026-11
                raise ValueError(f"missing slot state differs for {slot}")  # pragma: no cover
            if index:
                launch_binds = {target: (Path(source), kind, not readonly)
                                for kind, source, target, readonly in launch["mounts"]}
                projected = {"config": {"User": launch["settings"]["User"]}, "host": {"GroupAdd": launch["groups"]}}
                _legacy_proxy(app, folder, helper, manifest, socket, projected, launch_binds)
            inspected.append(launch)
            _legacy_debug(f"verified replacement launch for {slot}")
            continue
        if replacement != "-" or SHA.fullmatch(identifier) is None or IMAGE.fullmatch(image) is None \
                or (image != expected and not keep_stopped) or state not in {"running", "exited", "created"}:
            raise ValueError(f"cannot verify the previous image or state for {slot}")
        query = LEGACY_INSPECT
        if keep_stopped and state == "exited":
            query = query[:-1] + ',"finished":{{json .State.FinishedAt}}}'
        info = json.loads(_run(["docker", "inspect", "--format", query, identifier]))
        labels = info["config"]["Labels"]
        container_created = container_timestamp(info["created"])
        if (info["id"], info["image"], info.pop("state")) != (identifier, image, state) \
                or labels.get("org.shazzzbot.install") != owner or container_created >= created:
            _legacy_debug(f"retained {slot} proof failed: container identity, state, owner or creation time differs")
            raise ValueError(f"cannot verify the previous container for {slot}")
        if (labels.get("com.docker.compose.project", ""), labels.get("com.docker.compose.service", "")) != (
                (project, slot) if project else ("", "")) or (not project and info["name"] != "/" + slot):
            raise ValueError(f"previous container does not belong to slot {slot}")
        if keep_stopped:
            try:
                check_stopped_evidence(info, state, container_created, created)
            except ValueError as error:
                _legacy_debug(f"keep-stopped proof failed for {slot}: {error}")
                raise ValueError(f"Cannot verify that the previous {slot} container was stopped before the backup. "
                                 "The backup and pending marker were kept.") from None
        image_format = '{{.Id}}|{{index .Config.Labels "org.shazzzbot.install"}}'
        actual, sep, label = _run(["docker", "image", "inspect", "--format", image_format, image],
                                  cap=256).decode().strip().partition("|")
        if not sep or actual != image or (method == "compose-build" and index == 0 and label != owner):
            raise ValueError(f"previous image is unavailable or unowned for {slot}")
        mounts = list(_mounts(info, resolve=False))
        binds = {str(target): (source, kind, writable) for source, target, kind, writable in mounts}
        if len(mounts) != len(binds):
            raise ValueError(f"duplicate mounts for {slot}")
        if index:
            _legacy_proxy(app, folder, helper, manifest, socket, info, binds)
        else:
            data = app / "data"
            required = {"/data": (data, True)}
            if role == "bot":
                required["/config/config.toml"] = (app / "config.toml", False)
            for target, (wanted, writable) in required.items():
                source, kind, rw = binds[target]
                if source is None or kind != "bind" or rw != writable or resolve_deployed_bind(app, source) != wanted:
                    raise ValueError(f"previous {target} bind differs from its install path")
            node = data.lstat()
            if node.st_uid not in {0, 10001} or not stat.S_ISDIR(node.st_mode):
                raise ValueError("previous data path is not a trusted directory")
            with opened(data, directory=True, uid=node.st_uid) as fd:
                store = os.fstat(fd)
            info["data_directory"] = [store.st_dev, store.st_ino]
        inspected.append(info)
        outcome = "leave stopped" if keep_stopped else "recorded image"
        _legacy_debug(f"verified retained {slot} image, settings and mounts ({outcome})")

    files = manifest["files"]
    preimages = {}
    for name in (".env", *(("config.toml",) if role == "bot" else ()), *managed_names(role, method)):
        if name in staged:
            preimages[name] = staged[name]
            continue
        key = "app/" + name
        raw = (transaction._backup(folder, key, files[key], None) if key in files
               else read_safe(app / name, private=name in transaction.PRIVATE_FILES))
        if raw is None:
            raise ValueError(f"previous {name} is missing")
        preimages[name] = transaction.digest(raw)
    return transaction.digest(transaction._canonical({"containers": inspected, "files": preimages}))


def _legacy_debug(message: str) -> None:
    if os.environ.get("SHAZZZBOT_SETUP_DEBUG") == "1":
        print(f"DEBUG: {message}", file=sys.stderr)


def _legacy_slot_matches(row: list[str], prior: list[str], step: str, *, leave_alone: bool) -> bool:
    if leave_alone:
        return row == prior
    if prior[1] != "absent" or step == "save":
        return row[:1] + row[2:] == prior[:1] + prior[2:] and (
            row[1] == prior[1] or step != "save" and row[1] == "running")
    if row[:1] + row[2:4] != prior[:1] + prior[2:4]:
        return False
    if prior[4] == "-":
        return row[1] == "absent" and row[4] == "-" or row[1] == "created" and row[4] != "-"
    return row[4] == prior[4] and row[1] in {"created", "exited", "running"}


def legacy_app_plan(folder: Path, app: Path, helper: Path, socket: Path, work: Path,
                    old_bot_image: str, old_proxy_image: str, step: str,
                    expected: str = "", approval: str = "", destination: str = "", slot: str = "") -> str:
    from shazzzbot.helper.recovery_journal import MAX, SHA, approval_rows, launch_slots

    owner = os.environ.get("SHAZZZBOT_INSTALL_ID", "")
    context = _legacy_context(folder, app, helper, owner, journal_exists=True)
    images = (context["old_bot_image"], context["old_proxy_image"])
    if (old_bot_image, old_proxy_image) != images:
        _legacy_debug("legacy app proof failed: journal images differ from the backup")
        raise ValueError("The recovery journal image IDs differ from the backup. App recovery stays pending.")
    raw = sys.stdin.buffer.read(MAX + 1)
    if len(raw) > MAX or step not in {"check", "save", "verify", "stage"} or not context["st_ref"]:
        raise ValueError("invalid retained app recovery request")
    rows = [line.split(",") for line in raw.decode("ascii").splitlines()]
    if any(len(row) != 5 or row[4] != "-" and SHA.fullmatch(row[4]) is None for row in rows):
        raise ValueError("invalid retained app slot evidence")
    plan = (transaction.read_restore_plan(folder, "app", expected.removeprefix("done:")) if step in {"verify", "stage"}
            else transaction.plan_restore(folder, app, helper, "app"))
    approved = rows
    if step != "check":
        approved = approval_rows({**context, "legacy_app_approval": approval, "app_restore": expected,
                                  "legacy": "1", "launch_sha": "", "committed": "0", "rolled_back": "0"})
        if not any(prior[1] != "running" for prior in approved) or len(rows) != len(approved):
            raise ValueError("invalid previous launch inventory")
        for row, prior, image in zip(rows, approved, images, strict=False):
            if not _legacy_slot_matches(row, prior, step, leave_alone=not image):
                if not image:
                    _legacy_debug(f"legacy app proof failed for {prior[0]}: approved row changed")
                    raise ValueError(f"The previous {prior[0]} container changed after approval. "
                                     "App recovery stays pending.")
                raise ValueError("a retained app slot changed after approval")
    with ExitStack() as stack:
        missing = [row[0] for row in approved if row[1] == "absent" and row[2]]
        launches = {}
        staged = {}
        stage = None
        if missing:
            from tools.setup_legacy_launch import desired_launch, docker_create_args, verify_network

            method, role = context["method"], context["role"]
            project, slots = launch_slots(role, method)
            names = (".env", *(("config.toml",) if role == "bot" else ()))
            if project:
                names += ("compose.relay.yaml" if role == "relay" and method == "compose-build" else "compose.yaml",)
            stage = Path(destination) if step == "stage" else Path(
                stack.enter_context(TemporaryDirectory(prefix="legacy-app.", dir=work)))
            if stage.parent != work or not stage.name.startswith("legacy-app."):
                raise ValueError("untrusted legacy launch staging path")
            transaction.stage_app_preimages(folder, app, helper, plan, stage, names)
            staged = {name: transaction.digest(read_safe(stage / name, private=True)) for name in names}
            recorded_images = dict(zip(slots, images, strict=False))
            network_id = ""
            if step in {"verify", "stage"}:
                network_id = plan.get("legacy_network", "")
                if SHA.fullmatch(network_id) is None:
                    raise ValueError("invalid approved Docker network ID")
            launches = desired_launch(app, socket, work, stage, method, project, owner, folder.name, recorded_images,
                                      missing, network_id=network_id)
            if step in {"check", "save"}:
                plan["legacy_network"] = launches[missing[0]]["network_id"]
        payload = transaction._canonical(plan)
        digest = transaction.digest(payload)
        network_mismatches: list[str] = []
        spec = _legacy_spec(folder, app, helper, socket, context, owner, rows, launches, network_mismatches, staged)
        if step != "check" and (spec != approval.split("|")[1] or digest != expected.removeprefix("done:")):
            raise ValueError("the retained app launch or restore plan changed after approval")
        if step == "stage":
            if stage is None or slot not in launches or any(row[0] == slot and row[1] != "absent" for row in rows):
                raise ValueError("only an empty approved slot can be staged")
            if not project:
                argv = docker_create_args(stage, slot, launches[slot])
                write_safe(stage / f"argv.{slot}", ("\0".join(argv) + "\0").encode())
            if not (work / "socket").exists() and any(
                target == "/run/shazzzbot-helper" for _, _, target, _ in launches[slot]["mounts"]
            ):
                group, = launches[slot]["groups"]
                write_safe(stage / "socket-group", f"{group}\n".encode())
        if network_mismatches:
            if step != "verify":
                raise ValueError("replacement Docker network differs from the approved network")
            return "\n".join(network_mismatches)
        if missing and step in {"stage", "verify"} and any(row[0] in launches and row[1] == "absent" for row in rows):
            verify_network(launches[missing[0]], project)
    if step == "save":
        transaction.apply_restore(folder, app, helper, "app", plan, check=True)
        transaction.write_restore_plan(folder, "app", payload)
    _legacy_debug(f"retained app recovery {step}: verified launch and restore plan")
    return f"{digest} {spec}" if step == "check" else ""


def _check_launch_record(path: Path, txn: str, value: dict[str, str]) -> dict:
    from tools import setup_journal

    if not value.get("launch_sha"):
        return {}
    backup = Path(value["backup_root"])
    if path != backup / f"journal.{txn}":
        raise ValueError("journal path differs from its backup root")
    data = read_safe(backup / f"launch.{txn}.json", private=True)
    if setup_journal.launch_digest(data) != value["launch_sha"]:
        raise ValueError("launch record digest mismatch")
    return setup_journal.read_launch(data, txn, value)


def manage(argv: list[str]) -> None:
    action, *args = argv
    path = Path(args[0])
    if action == "detect":
        from tools import setup_detect

        if len(args) != 7:
            raise ValueError("install detection requires seven arguments")
        print(setup_detect.emit(setup_detect.detect(*args)))
    elif action in {"data-runtime", "data-inventory", "data-relay-pair", "data-retire", "data-check-retention"}:
        import logging

        from tools import setup_data_consumer

        if os.environ.get("SHAZZZBOT_SETUP_DEBUG") == "1":
            logging.basicConfig(level=logging.DEBUG, format="%(levelname)s: %(message)s")
        if action == "data-runtime":
            owner, identifier, role, uid = args[1:]
            setup_data_consumer.runtime(path, owner, identifier, role, int(uid))
        elif action == "data-inventory":
            backup, owner = args[1:]
            for status, target in setup_data_consumer.inventory(path, Path(backup), owner):
                print(status, target if target is not None else "")
        elif action == "data-relay-pair":
            print(*setup_data_consumer.relay_pair(path, args[1]), sep="\n")
        else:
            from tools import setup_data_retention
            from tools.setup_data import _require_lock

            if action == "data-retire":
                _require_lock()
                method, role, socket = args[1:]
                if (kept := setup_data_retention.prune(path, method, role, Path(socket))) is not None:
                    print(f"Kept older legacy data in {kept}; setup could not prove it owns the directory and mount.")
            else:
                backup, owner, uid = args[1:]
                for kept in setup_data_retention.check(path, Path(backup), owner, int(uid)):
                    print(kept if kept is not None else "(unsupported name)")
    elif action.startswith("data-") and action != "data-directory":
        from tools import setup_data

        setup_data.manage(action, path, args[1:])
    elif action == "state-fingerprint":
        record: dict[str, object] = {}
        for name, target in (("state", path / ".setup-state"), ("identity", path / ".setup-identity"),
                             ("data", path / ".setup-data"),
                             ("pending", Path(args[1]) / "pending")):
            try:
                data = read_safe(target, private=True)
            except FileNotFoundError:
                record[name] = None
            else:
                record[name] = hashlib.sha256(data).hexdigest()
        try:
            with opened(path, directory=True) as fd:
                info = os.fstat(fd)
                record["directory"] = [info.st_dev, info.st_ino]
        except FileNotFoundError:
            record["directory"] = None
        print(hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest())
    elif action == "occupants":
        from tools.setup_detect import occupants
        print("\n".join(occupants(args[0], args[1:])))
    elif action == "remove-managed":
        if len(args) != 5:
            raise ValueError("remove-managed requires: app role method ledger install-id")
        print("\n".join(remove_managed(path, args[1], args[2], Path(args[3]), args[4])))
    elif action == "ledger-remove":
        from tools import setup_ledger
        if len(args) < 4 or len(args) % 2:
            raise ValueError("ledger-remove requires: path install-id (tree|dir|entry|subtree target)...")
        print("\n".join(setup_ledger.remove(path, args[1], list(zip(args[2::2], args[3::2], strict=True)))))
    elif action == "mounts-under":
        from tools import setup_ledger
        print("\n".join(setup_ledger.mounts_under(args)))
    elif action in {"ledger", "ledger-created"}:
        from tools import setup_ledger

        if len(args) != (4 if action == "ledger" else 3):
            raise ValueError("ledger requires: path install-id directory [created|existed]")
        if action == "ledger":
            setup_ledger.record(path, args[1], args[2], args[3])
        else:
            print("created" if setup_ledger.created(path, args[1], args[2]) else "kept")
    elif action == "trust":
        inspect_file(path) if path.is_file() or path.is_symlink() else _directory(path)
    elif action in {"lock-parent", "external-root"}:
        with opened(path, directory=True):
            pass
    elif action == "path":
        if path.anchor != "/" or path == Path("/") or ".." in path.parts \
                or any(c in str(path) for c in "\n\r\0:,"):
            raise ValueError("invalid installation path")
        print(path)
    elif action in {"resolve-helper", "init-helper", "work-root", "socket-directory"}:
        from shazzzbot.helper import footprint

        if action == "resolve-helper":
            print(footprint.resolve_home(path))
        elif action == "init-helper":
            footprint.initialize(path, args[1])
        elif action == "socket-directory":
            if path != footprint.WORK / "socket":
                raise ValueError("socket must stay in the helper work directory")
            footprint.ensure_socket(int(args[1]))
        else:
            footprint.ensure_workdir()
    elif action == "layout-state":
        from tools.setup_layout import state

        print(state(path))
    elif action == "layout-state-data":
        from tools.setup_layout import state_data

        sys.stdout.buffer.write(state_data(*args[1:]))
    elif action == "layout-info":
        from tools.setup_layout import context

        print(context()[args[1]])
    elif action == "layout-env":
        from tools.setup_layout import context, normalize_environment

        normalize_environment(path, Path(args[1]), context()["role"])
    elif action == "layout-rollback-compose":
        from tools.setup_compose_recovery import read_ports
        from tools.setup_journal import parse
        from tools.setup_layout import rollback_compose

        if len(args) == 6:
            txn, journal = args[4], Path(args[5])
            record = _check_launch_record(journal, txn, parse(read_safe(journal, private=True), txn))
            ports = {slot: read_ports(row["ports"]) for slot, row in record["services"].items() if row is not None}
            rollback_compose(path, Path(args[1]), args[2], args[3], txn=txn, ports=ports)
        elif len(args) in (3, 4):
            rollback_compose(path, Path(args[1]), args[2], args[3] if len(args) == 4 else "")
        else:
            raise ValueError("invalid Compose rollback arguments")
    elif action == "layout-check-api-mounts":
        from tools.setup_layout import check_api_mounts

        check_api_mounts(sys.stdin.buffer.read(1024 * 1024 + 1), args[1], generation=len(args) > 2 and args[2] == "1")
    elif action == "source-pack":
        from tools.setup_pack import apply

        apply(path, Path(args[1]), args[2], args[3])
    elif action == "layout-compose":
        from tools.setup_layout import context, render_compose

        sys.stdout.write(render_compose(read_safe(Path(args[1])).decode(), context(), path,
                                        Path(args[3]) if len(args) > 3 else None))
    elif action == "layout-compose-input":
        from tools.setup_layout import context, render_compose

        sys.stdout.write(render_compose(sys.stdin.read(artifacts.MAX_SOURCE + 1), context(), path,
                                        Path(args[1]) if len(args) > 1 else None))
    elif action == "helper-policy":
        value = formats.load(json.loads(read_safe(path / "policy.json", private=True)), "helper policy", 1)
        expected = {"artifact": str(path / "helper.pyz"), "config": str(path / "config.json")}
        if any(value.get(key) != item for key, item in expected.items()):
            raise ValueError("helper installation identity does not match this directory")
        verify_pin(value, value.get("sha256", ""))
    elif action == "select-helper":
        value = transaction.manifest(Path(args[2]))
        if value.get("helper") != str(path) or value.get("helper_inode") is None:
            raise ValueError("helper rollback selection requires its recorded installation")
        print(select_pinned_helper(path, Path(args[1]), value["helper_inode"]))
    elif action == "launcher-text":
        from shazzzbot.helper import hooktrust
        from tools.setup_helper_only import approved
        from tools.setup_schedule import hook_text

        stage = Path(args[2]).parent
        archive = read_safe(stage / "helper.pyz", private=True)
        pins = [hooktrust.trust_archive(archive, [hashlib.sha256(archive).hexdigest()])]
        try:
            previous = read_safe(stage / "rollback.pyz", private=True)
        except FileNotFoundError:
            pass
        else:
            old = hooktrust.parse_hook(read_safe(Path(args[1])), str(path), args[1])
            digest = hooktrust.trust_archive(previous, old["PINS"])
            if digest not in pins:
                pins.append(digest)
        config_data = approved(path, stage)
        sys.stdout.buffer.write(hook_text(path, Path(args[1]), read_safe(Path(args[2]), private=True), pins,
                                         hashlib.sha256(config_data).hexdigest()))
    elif action == "check-launcher":
        from tools.setup_helper_only import installed_trust

        with helper_home(Path(args[1])) as fd:
            installed_trust(Path(args[1]), fd, read_safe(path / "script"), hook=path / "script")
    elif action == "helper-identity":
        from shazzzbot.helper.footprint import identity_payload

        sys.stdout.buffer.write(identity_payload(path, args[1], hook=Path(args[2]), active=args[3] == "1"))
    elif action == "hook-active":
        from shazzzbot.helper import footprint, hooktrust
        from tools.setup_schedule import active

        try:
            released = bool(args[1:]) and not hooktrust.declares_format(footprint.read_hook(path / "script"))
        except FileNotFoundError:
            released = False
        if released:
            from tools.setup_helper_legacy import released_active

            print(int(released_active(Path(args[1]), path)))
        else:
            print(int(active(path)))
    elif action == "schedule-owned":
        from tools.setup_schedule import owned

        owned(path)
    elif action == "checksum":
        print(hashlib.sha256(read_safe(path)).hexdigest())
    elif action == "verify-policy":
        verify_pin(formats.load(json.loads(read_safe(path, private=True)), "helper policy", 1), args[1])
    elif action == "schedule":
        from tools.setup_schedule import schedule

        print("enabled" if schedule(path, Path(args[1]), preserve=args[2:] == ["preserve"]) else "disabled")
    elif action == "unschedule":
        from tools.setup_schedule import unschedule

        print("removed" if unschedule(path) else "absent")
    elif action in {"save-answers", "restore-answers"}:
        from tools.setup_answers import answers

        answers(path, Path(args[1]), Path(args[2]), args[3], args[4], save=action == "save-answers")
    elif action == "private":
        inspect_file(path, private=True, uid=int(args[1]) if len(args) > 1 else 0)
    elif action in {"private-env", "read-private-env"}:
        data = private_env(path, int(args[1]), relay=args[2:] == ["relay"])
        if action == "read-private-env":
            sys.stdout.buffer.write(data)
    elif action == "mkdir":
        with opened(path, directory=True, create=True):
            pass
    elif action == "data-directory":
        with opened(path, directory=True, uid=int(args[1])):
            pass
    elif action == "empty":
        with opened(path, directory=True) as fd, os.scandir(fd) as entries:
            if next(entries, None) is not None:
                raise ValueError("directory contains files not owned by this install")
    elif action == "write":
        write_safe(path, sys.stdin.buffer.read(artifacts.MAX_SOURCE + 1))
    elif action == "read":
        sys.stdout.buffer.write(read_safe(path))
    elif action == "bot-source":
        from tools.setup_config import bot_source

        print(bot_source(read_safe(path, private=True).decode()))
    elif action == "bot-mounts":
        from tools.setup_layout import bot_mounts

        print(bot_mounts(path))
    elif action == "api-pair":
        env = private_env(path / ".env", os.geteuid())
        config = read_safe(path / "config.toml", private=True)
        print(hashlib.sha256(env).hexdigest())
        print(hashlib.sha256(config).hexdigest())
    elif action == "env":
        from tools.setup_config import dotenv

        try:
            env_text = read_safe(path, private=True).decode()
        except FileNotFoundError:
            env_text = ""
        print(dotenv(env_text).get(args[1], ""))
    elif action == "env-file":
        from tools.setup_config import dotenv

        values = dotenv(read_safe(path, private=True).decode())
        write_safe(Path(args[1]), "".join(f"{key}={value}\n" for key, value in values.items()).encode())
    elif action == "docker-env":
        from tools.setup_config import dotenv

        gid = args[1]
        if not re.fullmatch(r"0|[1-9][0-9]{0,9}", gid) or int(gid) >= 2**32 - 1:
            raise ValueError("invalid Docker socket group")
        original = read_safe(path, private=True).decode()
        dotenv(original)
        lines = [line for line in original.splitlines(keepends=True)
                 if not re.match(r"^\s*(?:export )?\s*DOCKER_GID\s*=", line)]
        env_text = "".join(lines)
        if env_text and not env_text.endswith("\n"):
            env_text += "\n"
        updated = f"{env_text}DOCKER_GID={gid}\n".encode()
        if len(args) == 3:
            transaction.replace(Path(args[2]), "app", ".env", updated)
        else:
            sys.stdout.buffer.write(updated)
    elif action == "proxy-readable":
        with opened(path / "docker-proxy/haproxy.cfg") as fd:
            if os.fstat(fd).st_mode & 0o7777 != 0o644:
                raise ValueError("replacement Docker proxy configuration must have mode 0644")
    elif action == "proxy-rollback-readable":
        folder, helper, source, uid, primary_gid, *groups = args[1:]
        proxy_rollback_readable(path, Path(folder), Path(helper), Path(source), int(uid),
                                int(primary_gid) if primary_gid else None, set(map(int, groups)))
    elif action == "code":
        trusted_code(path)
    elif action == "owner":
        value = formats.load(json.loads(read_safe(path / ".setup-identity", private=True)), "install identity", 2)
        if value.get("host") != host_identity() or value.get("app") != str(path) \
                or value.get("install_id") != os.environ.get("SHAZZZBOT_INSTALL_ID"):
            raise ValueError("host or installation identity mismatch")
    elif action == "managed":
        managed_files(path, args[1], args[2])
    elif action == "compose-stale-id":
        print(int(compose_stale_id(path, *args[1:])))
    elif action == "host":
        print(install_identity(host_identity(path), Path(args[1]), Path(args[2]) if len(args) > 2 else None))
    elif action == "remember-id":
        if re.fullmatch(r"[0-9a-f]{32}", args[2]) is None:
            raise ValueError("invalid install id")
        value = formats.dump({"host": host_identity(), "app": args[1], "install_id": args[2]}, 1)
        try:
            old = formats.load(json.loads(read_safe(path / "install-identity.json", private=True)),
                               "saved install identity", 1)
        except FileNotFoundError:
            old = value
        if old != value:
            raise ValueError("saved install identity mismatch")
        write_safe(path / "install-identity.json", json.dumps(value).encode())
    elif action == "journal-save":
        from tools import setup_journal

        value = dict(item.split("=", 1) for item in args[2:])
        data = setup_journal.render(args[1], value)
        _check_launch_record(path, args[1], value)
        write_safe(path, data)
    elif action == "journal-check":
        from tools import setup_journal

        value = setup_journal.parse(read_safe(path, private=True), args[1])
        _check_launch_record(path, args[1], value)
        sys.stdout.buffer.write(setup_journal.shell(value))
    elif action == "launch-rows":
        from tools import setup_journal

        value = setup_journal.parse(read_safe(path, private=True), args[1])
        record = _check_launch_record(path, args[1], value)
        for name, row in record[args[2]].items():
            if isinstance(row, dict):
                print(name, row["id"], row["image"], row["state"],
                      *(row[key] for key in setup_journal.FINGERPRINTS if key in row))
            else:
                print(name, row or "absent")
    elif action in {"compose-override", "compose-rollback-save", "compose-rollback-check", "compose-mounts",
                    "compose-mount-fingerprints"}:
        from tools import setup_compose_recovery

        setup_compose_recovery.manage(action, path, args[1:])
    elif action == "launch-save":
        from tools import setup_journal

        txn = args[1]
        context = dict(item.split("=", 1) for item in args[2:])
        if path != Path(context["backup_root"]) / f"launch.{txn}.json":
            raise ValueError("launch record path differs from its backup root")
        data = setup_journal.launch_bytes(txn, context, sys.stdin.read(setup_journal.MAX + 1))
        try:
            current = read_safe(path, private=True)
        except FileNotFoundError:
            write_safe(path, data)
        else:
            if current != data:
                raise ValueError("launch record already exists with different bytes")
        print(setup_journal.launch_digest(data))
    elif action == "backup":
        print(transaction.snapshot(path, Path(args[1]), Path(args[2]), int(args[3]), *args[4:]))
    elif action in {"watch", "seal"}:
        getattr(transaction, action)(path, args[1], args[2])
    elif action == "prior-file":
        if not transaction.has_prior(path, args[1], args[2]):
            raise SystemExit(1)
    elif action == "replace":
        transaction.replace(path, args[1], args[2], sys.stdin.buffer.read(artifacts.MAX_SOURCE + 1),
                            int(args[3]) if len(args) > 3 else None)
    elif action == "snapshot-check":
        transaction.verify_snapshot(path, Path(args[1]), Path(args[2]))
    elif action == "snapshot-binding":
        from tools.setup_journal import TXN

        if path.parent != Path(args[3]) or TXN.fullmatch(path.name) is None:
            raise ValueError("backup is outside its recorded recovery root")
        check_saved_owner(path.parent, Path(args[1]), args[4])
        transaction.check_restore_binding(path, Path(args[1]), Path(args[2]))
    elif action == "legacy-helper-recovery":
        from tools.setup_helper_transaction import legacy_helper_recovery
        from tools.setup_journal import TXN

        if path.parent != Path(args[3]) or TXN.fullmatch(path.name) is None \
                or os.environ.get("SHAZZZBOT_INSTALL_ID") != args[4]:
            raise ValueError("backup is outside its recorded recovery root")
        check_saved_owner(path.parent, Path(args[1]), args[4])
        print(legacy_helper_recovery(path, Path(args[1]), Path(args[2]), "helper", *args[5:]))
    elif action == "legacy-context":
        sys.stdout.buffer.write(legacy_context(path, Path(args[1]), Path(args[2]), args[3]))
    elif action == "legacy-app-plan":
        if path.parent != Path(args[3]):
            raise ValueError("backup is outside its recorded recovery root")
        result = legacy_app_plan(path, Path(args[1]), Path(args[2]), Path(args[4]), Path(args[5]), *args[6:])
        if result:
            print(result)
    elif action == "backup-created":
        created = transaction.manifest(path)["created_ns"]
        if type(created) is not int or created <= 0:
            raise ValueError("invalid backup creation time")
        print(created // 1_000_000_000)
    elif action in {"helper-recovery-guard", "helper-recovery-clear"}:
        from tools.setup_helper_transaction import full_recovery_guard

        full_recovery_guard(path, Path(args[1]), clear=action == "helper-recovery-clear")
    elif action in {"restore-plan", "restore-check", "restore-apply", "restore-verify"}:
        transaction.scoped_restore(action, path, Path(args[1]), Path(args[2]), *args[3:])
    elif action == "restore-launch":
        transaction.stage_restore_launch(path, Path(args[1]), Path(args[2]), args[3],
                                         Path(args[4]), args[5], args[6])
    elif action == "restore":
        transaction.restore_snapshot(path, Path(args[1]), Path(args[2]), helper_changed=args[3] == "1")
    elif action in {"identity", "identity-data", "drift"}:
        data = identity(path, *args[1:])
        if action == "identity-data":
            sys.stdout.buffer.write(data)
        elif action == "identity":
            write_safe(path / ".setup-identity", data)
        elif read_safe(path / ".setup-identity", private=True) != data:
            raise ValueError("install identity or configuration changed")
    elif action in {"helper", "signal"}:
        from tools.setup_helper import process

        process(path, Path(args[1]), action)
    elif action == "start-helper":
        from tools.setup_helper import start

        start(path, Path(args[1]), Path(args[2]))
    elif action == "release":
        print(artifacts.release(path, args[1])[args[2]])
    elif action == "release-signed":
        from tools import setup_verify

        raw = read_safe(path)
        value = artifacts.release_bytes(raw, args[1])
        try:
            setup_verify.signed_release(value, args[2], Path(args[3]), Path(args[4]), raw=raw)
        except (setup_verify.Cannot, setup_verify.Changed) as error:
            raise ValueError(str(error)) from None
        print(json.dumps(value, sort_keys=True))
    elif action == "release-data":
        print(artifacts.release_bytes(sys.stdin.buffer.read(65537), str(path))[args[1]])
    elif action == "release-tag":
        print(formats.load(json.loads(read_safe(path)), "release manifest", 1)["version"])
    elif action == "extract":
        artifacts.extract(path, Path(args[1]), args[2])
    elif action == "verify":
        artifacts.verify(path, args[1])
    else:
        raise ValueError("unknown installer operation")


def _directory(path: Path) -> None:
    with opened(path, directory=True):
        pass


def main() -> None:
    try:
        manage(sys.argv[1:])
    except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.SubprocessError) as exc:
        raise SystemExit("installer file operation failed: " + str(exc)) from None


if __name__ == "__main__":
    main()
