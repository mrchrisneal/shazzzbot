import json
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from shazzzbot.helper import footprint
from tests.setup_shkit import run
from tools import setup_compose_recovery, setup_detect, setup_files, setup_ledger, setup_transaction
from tools import setup_journal as journal

OWNER = "a" * 32
HOST = "c" * 32
APP_ID = "d" * 64
TXN = "20261125-120000.0123456789ab"
SHELL = Path(__file__).resolve().parents[1] / "tools/setup_journal.sh"
UPGRADE = ("--upgrade", "--unattended")


def mount(source, destination="/data", rw=True, kind="bind"):
    return {"Source": str(source), "Destination": destination, "RW": rw, "Type": kind}


def container(identifier, mounts, *, install=OWNER, state="running"):
    return {"id": identifier, "labels": {"org.shazzzbot.install": install}, "mounts": mounts,
            "running": state == "running", "state": state}


@pytest.fixture
def mounts(tmp_path, monkeypatch):
    root = tmp_path / "mnt"
    for name in ("user", "user0", "disk1", "cache"):
        (root / name / "appdata").mkdir(parents=True)
    with setup_files.opened(root, directory=True) as fd:
        identifier = setup_ledger._mount_id(fd)

    def row(name, filesystem, mount_id=identifier, mode="rw"):
        return f"{mount_id} 1 0:1 / {root / name} {mode} - {filesystem} device {mode}\n"

    mountinfo = tmp_path / "mountinfo"
    lines = row("user", "fuse.shfs") + row("user0", "fuse.shfs") + row("disk1", "xfs") + row("cache", "btrfs")
    mountinfo.write_text(lines)
    monkeypatch.setattr(footprint, "MNT", root)
    monkeypatch.setattr(footprint, "MOUNTINFO", mountinfo)
    attributes = {}

    def getxattr(path, key, **_kwargs):
        assert key == "system.LOCATION"
        value = attributes.get(path)
        if isinstance(value, int):
            raise OSError(value, os.strerror(value))
        return value if value is not None else b""

    monkeypatch.setattr(os, "getxattr", getxattr)
    return SimpleNamespace(root=root, attributes=attributes, mountinfo=mountinfo,
                           lines=lines, row=row, identifier=identifier)


@pytest.fixture
def layout(tmp_path, monkeypatch):
    app, backup, helper = (tmp_path / part for part in ("app", "backups", "helper"))
    for directory in (app, backup, helper):
        directory.mkdir(mode=0o700)
    data = app / "data"
    data.mkdir(mode=0o700)
    os.chown(data, 10001, 10001)
    machine = tmp_path / "machine-id"
    setup_files.write_safe(machine, HOST.encode())
    monkeypatch.setenv("SHAZZZBOT_MACHINE_ID", str(machine))
    monkeypatch.setenv("SHAZZZBOT_INSTALL_ID", OWNER)
    setup_files.write_safe(backup / "install-identity.json", json.dumps({
        "format": 1, "host": HOST, "app": str(app), "install_id": OWNER,
    }).encode())
    env, cfg = app / ".env", app / "config.toml"
    setup_files.write_safe(env, b"HEARTBEAT=/data/nested/beat\n")
    setup_files.write_safe(cfg, b'config_format = 1\nstate_file = "/data/nested/state.json"\n')
    nested = data / "nested"
    nested.mkdir(mode=0o750)
    os.chown(nested, 10001, 10001)
    old = container(APP_ID, [mount(data), mount(cfg, "/config/config.toml", rw=False)])
    rows = [old]
    environments = {APP_ID: {"HEARTBEAT": "/data/nested/beat"}}
    monkeypatch.setattr(setup_detect, "data_inventory", lambda: rows)
    monkeypatch.setattr(setup_detect, "data_environment", environments.__getitem__)
    folder = setup_transaction.snapshot(app, helper, backup, 5)
    setup_files.write_safe(backup / "pending", (str(folder) + "\n").encode())
    args = (app, backup, helper, OWNER, APP_ID, "bot", env, cfg)
    return SimpleNamespace(app=app, data=data, folder=folder, backup=backup, helper=helper, args=args,
                           old=old, rows=rows, dst=app / f"data.{folder.name}", env=env, cfg=cfg)


def stop(layout):
    layout.old.update(running=False, state="exited")


def data_tree(*roots):
    result = {}
    for root in roots:
        for path in (root, *root.rglob("*")):
            info = path.lstat()
            payload = path.readlink() if path.is_symlink() else path.read_bytes() if path.is_file() else None
            result[path] = (info.st_ino, info.st_mode, info.st_uid, info.st_gid, info.st_nlink, payload)
    return result


@pytest.fixture
def staged_data_launch(layout, monkeypatch):
    from tools import setup_data, setup_data_launch

    def seed(name):
        (layout.app / name).mkdir(mode=0o711)
        inner = layout.app / name / "data"
        inner.mkdir(mode=0o700)
        os.chown(inner, 10001, -1)
        with setup_files.opened(layout.app, directory=True) as fd, setup_data._store(fd, name, 10001) as (entry, _):
            return entry

    def stage(*, role="bot", method="bot-only", profile="files", notifications=False, retire=""):
        app, folder = layout.app, layout.folder
        monkeypatch.setenv("SHAZZZBOT_REQUIRE_ROOT", "1")
        image = "sha256:" + "1" * 64
        primary = "b" * 64
        socket = layout.helper / "docker.sock"
        helper_socket = layout.helper / "socket"
        notify = app / "notifications"
        if role == "bot":
            env = layout.env.read_bytes() + f"HELPER_SOCKET_DIR={helper_socket}\nNOTIFY_DIR={notify}\n".encode()
            setup_files.write_safe(layout.env, env)
            if profile == "api":
                setup_files.write_safe(layout.cfg, layout.cfg.read_bytes() + b'[host]\nsource = "api"\n')
        legacy = setup_data.active(app, OWNER, layout.data)
        previous, retired = legacy, None
        if retire:
            retired = legacy if retire == "legacy" else seed("data.20000101-000000.111111111111")
            previous = seed("data.20000101-000000.222222222222")
            setup_files.write_safe(app / ".setup-data", setup_data._encoded({
                "format": 1, "install_id": OWNER, "active": asdict(previous), "prior": asdict(retired),
            }))
            ledger = layout.backup / setup_ledger.NAME
            setup_ledger.record(ledger, OWNER, str(app / retired.name), "created")
            setup_ledger.record(ledger, OWNER, str(app / previous.name), "created")
        previous_binds = [mount(previous.path(app))]
        if previous != legacy:
            previous_binds.append(mount(app / previous.name, str(setup_data.UPGRADE_MOUNT), rw=False))
        if role == "bot":
            previous_binds.append(mount(layout.cfg, "/config/config.toml", rw=False))
        layout.old["mounts"] = previous_binds
        setup_data.begin(folder, app, layout.backup, layout.helper, OWNER, APP_ID, role,
                         layout.env, layout.cfg if role == "bot" else None)
        stop(layout)
        generation = setup_data.clone(folder)
        layout.rows.clear()
        binds = [mount(generation.path(app)), mount(layout.dst, str(setup_data.UPGRADE_MOUNT), rw=False)]
        if role == "bot":
            binds.append(mount(layout.cfg, "/config/config.toml", rw=False))
            if profile == "files":
                binds.extend([
                    mount(helper_socket, "/run/shazzzbot-helper", rw=False),
                    mount("/proc", "/host/proc", rw=False), mount("/sys", "/host/sys", rw=False),
                    mount("/var/local/emhttp", "/host/emhttp", rw=False),
                ])
                if notifications:
                    notify.mkdir()
                    binds.append(mount(notify, "/host/notifications", rw=False))
        project, old_slots = journal.launch_slots(role, method)
        assert len(old_slots) == 1
        slot = old_slots[0]
        trial = container(primary, binds, state="created")
        trial["name"] = "/" + slot
        trial["labels"]["org.shazzzbot.txn"] = folder.name
        if project:
            trial["labels"].update({
                "com.docker.compose.project": project, "com.docker.compose.service": slot,
            })
        layout.rows.append(trial)
        environments = {primary: {"SHAZZZBOT_DATA_GENERATION": generation.name}}
        images = {primary: image}
        monkeypatch.setattr(setup_detect, "data_environment", environments.__getitem__)
        monkeypatch.setattr(setup_detect, "data_image", images.__getitem__)
        row = f"{slot} {primary} {image}"
        args = (folder, method, role, socket)
        state = values(app_dir=str(app), backup_root=str(layout.backup), helper_dir=str(layout.helper),
                       install_id=OWNER, method=method, role=role, docker_sock=str(socket), st_ref="v1.0.0",
                       service_changed="1", old_bot_image=image)
        context = {key: state[key] for key in journal.LAUNCH_CONTEXT}
        context.update(project=project, compose_file="compose.yaml" if project else "")
        service = f"service {slot} {APP_ID} {image} exited"
        if project:
            launch = json.dumps({"mounts": layout.old["mounts"], "ports": None}).encode()
            service += " " + " ".join(setup_compose_recovery.fingerprints(launch, app))
        record = journal.launch_bytes(folder.name, context, service)
        record_path = layout.backup / f"launch.{folder.name}.json"
        setup_files.write_safe(record_path, record)
        state["launch_sha"] = journal.launch_digest(record)
        journal_path = layout.backup / f"journal.{folder.name}"
        setup_files.write_safe(journal_path, journal.render(folder.name, state))

        def prepare_commit():
            setup_transaction.replace(folder, "app", ".setup-data", setup_data_launch.pointer(folder))
            trial.update(state="running", running=True)
            setup_files.write_safe(journal_path, journal.render(folder.name, {**state, "committed": "1"}))

        return SimpleNamespace(args=args, row=row, slot=slot, container=trial, generation=generation,
                               previous=previous, retired=retired, primary=primary, record=record_path,
                               prepare_commit=prepare_commit)

    return stage


def values(**over):
    base = {key: "" for key in journal.KEYS}
    base.update({flag: "0" for flag in journal.FLAGS})
    base.update(role="bot", method="compose", app_dir="/mnt/user/appdata/shazzzbot", install_id="a" * 32,
                backup_root="/mnt/user/appdata/shazzzbot/backups", docker_sock="/var/run/docker.sock")
    base.update(over)
    return base


def seeded_containers(root):
    return {(root / "ids" / f).read_text().strip(): f for f in (p.name for p in (root / "ids").iterdir())}


def _stale(root):
    (root / "running-image").write_text("ghcr.io/mrchrisneal/shazzzbot:v1.0.0\n")


def upgrade_seeded_install(env):
    _stale(Path(env["STUB_ROOT"]))
    return run(env, *UPGRADE)


def interrupt_data_cutover(root, phase):
    bundle = root / "bundle"
    marker = root / "interrupt-data"
    marker.touch()
    main = bundle / "setup.sh"
    text = main.read_text()
    needle = "  resume_interrupted\n"
    assert text.count(needle) == 1
    main.write_text(text.replace(needle, needle + '  if [ "${STUB_REPLAY_ONLY:-}" = 1 ]; then return 0; fi\n'))
    if phase == "cleanup":
        (root / "kill_at").write_text("rm *")
        return
    if phase == "copy":
        path = bundle / "tools/setup_data.py"
        needle = "            remaining -= len(chunk)\n"
        cut = """            marker = Path(os.environ["STUB_ROOT"], "interrupt-data")
            if name == "state.json" and remaining and marker.is_file():
                marker.unlink()
                pid = os.getppid()
                while pid > 1:
                    proc = Path("/proc") / str(pid)
                    command = (proc / "cmdline").read_bytes().split(b"\\0")
                    if os.fsencode(Path(os.environ["STUB_ROOT"], "bundle/setup.sh")) in command:
                        os.kill(pid, 9)
                        os._exit(90)
                    pid = int((proc / "stat").read_text().rpartition(")")[2].split()[1])
                raise RuntimeError("test could not locate its setup.sh")
"""
    else:
        path = bundle / ("tools/setup_journal.sh" if phase == "commit" else "tools/setup_data.sh")
        needle = {
            "stopped": '  data_debug "Quiesced the verified previous deployment"\n',
            "cloned": '  data_debug "Prepared the replacement data bind at $DATA_BIND"\n',
            "pointer": '  seal_file "$APP_DIR/.setup-data"\n',
            "commit": '  journal_save || { COMMITTED=0; return 1; }\n',
        }[phase]
        cut = ('  if [ -f "$STUB_ROOT/interrupt-data" ]; then\n'
               '    rm -f -- "$STUB_ROOT/interrupt-data"\n'
               '    kill -KILL "$$"\n'
               '  fi\n')
    text = path.read_text()
    assert text.count(needle) == 1
    path.write_text(text.replace(needle, needle + cut))


V100_BACKUP_5B9A69C = b'''{
  "app": "/tmp/b9-v100-yjo_lx0u/app",
  "created_ns": 1795649187627576998,
  "files": {
    "app/.env": {
      "after": "ed88daa2bfa9f649efed5f1f24d0f0ae7c6824356b49cd5fc564f2bd188256e0",
      "before": {"gid": 0, "mode": 384, "sha256": "035adcbdef311e08226231528199456f33ae127ed684c7c76028875faf0ca64d",
                 "uid": 0}
    },
    "app/config.toml": {
      "after": "12d9ea20af13d635a127b3cb62196f6f93a9c03bb3ac378b7cb312c16d3600da",
      "before": {"gid": 0, "mode": 384, "sha256": "c3624721f17b54ddebc41ec2397ca99e648591d223a03865e83fcbad446ae8bd",
                 "uid": 0}
    }
  },
  "format": 2,
  "helper": "/tmp/b9-v100-yjo_lx0u/helper",
  "helper_inode": null,
  "hook": "/boot/config/plugins/user.scripts/scripts/shazzzbot-helper",
  "images": {"bot": "", "proxy": ""}
}'''


def legacy_marker(tmp_path, monkeypatch, method="docker-run", role="bot"):
    app, helper, backups = [tmp_path / name for name in ("app", "helper", "backups")]
    for path in (app, helper, backups, backups / TXN):
        path.mkdir(mode=0o700)
    folder = backups / TXN
    machine = tmp_path / "machine-id"
    setup_files.write_safe(machine, b"b" * 32)
    monkeypatch.setenv("SHAZZZBOT_MACHINE_ID", str(machine))
    install_id = "a" * 32
    monkeypatch.setenv("SHAZZZBOT_INSTALL_ID", install_id)
    identity = {"host": "b" * 32, "app": str(app), "install_id": install_id}
    setup_files.write_safe(backups / "install-identity.json", json.dumps({**identity, "format": 1}).encode())
    setup_files.write_safe(app / ".setup-identity",
                           json.dumps({**identity, "role": role, "method": method, "format": 2}).encode())
    manifest = json.loads(V100_BACKUP_5B9A69C)
    setup_files.write_safe(folder / "manifest.json", json.dumps({**manifest, "app": str(app),
                                                                "helper": str(helper)}).encode())
    pending = backups / "pending"
    setup_files.write_safe(pending, f"{folder}\n".encode())
    return app, helper, backups, folder, install_id


def replay_marker(app, helper, backups, role="bot", socket_status="0", *, fault="", extra=""):
    body = r'''
set -Eeuo pipefail
source "$TOOLS/setup_journal.sh"
source "$TOOLS/setup_prereqs.sh"
source "$TOOLS/setup_deploy.sh"
source "$TOOLS/setup_compose_recovery.sh"
HELPER_ONLY=0 COMMITTED=0 ROLE="$REPLAY_ROLE" DOCKER_SOCK=/configured.sock SETUP_HOME="${TOOLS%/tools}"
DEFAULT_HELPER_DIR=/mnt/user/appdata/shazzzbot-helper
DEFAULT_HOOK_DIR=/boot/config/plugins/user.scripts/scripts/shazzzbot-helper
HOOK_DIR="$DEFAULT_HOOK_DIR"
INSTALL_ID="$SHAZZZBOT_INSTALL_ID"
resolve_paths() { PROJECT=shazzzbot; }
take_lock() { :; }
fs() {
  [ "$1" = work-root ] || "$PYTHON" -I -B "$TOOLS/setup_manage.py" "$@"
}
docker_socket_gid() { printf 'checked socket %s\n' "$1" >&2; return "$SOCKET_STATUS"; }
die() { printf '%s\n' "$*" >&2; exit 1; }
warn() { printf '%s\n' "$*" >&2; }
say() { printf '%s\n' "$*"; }
container_id() {
  if [[ "$*" = *proxy* ]]; then printf '%064d\n' 2; else printf '%064d\n' 1; fi
}
compose() {
  [ "$1" = ps ] || exit 91
  [ "$FAULT" = missing ] || container_id "$@"
}
docker() {
  local state=running id name slot project=''
  [ "$FAULT" != stopped ] || state=exited
  case "$1" in
    ps)
      [ "$FAULT" != missing ] || return 0
      case "$*" in
        *com.docker.compose.service=*) container_id "$@" ;;
        *name=*'-1$'*|*name=*'_1$'*) ;;
        *) printf '%s %s\n' "$(container_id "$@")" "$state" ;;
      esac ;;
    inspect)
      id="${*: -1}"
      if [[ "$*" = *'{{.Name}}'* ]]; then
        slot="$(service)" name="$(container)"
        if [ "$id" = "$(container_id proxy)" ]; then slot=docker-proxy name=shazzzbot-proxy; fi
        if [[ "$METHOD" = compose-* ]]; then project="$PROJECT" name="$slot"; else slot=''; fi
        printf '%s|/%s|sha256:%s|%s|%s|%s|%s||\n' "$id" "$name" "$id" "$state" "$INSTALL_ID" "$project" "$slot"
      else printf 'sha256:%s %s 2000-01-01T00:00:00Z\n' "$id" "$INSTALL_ID"; fi ;;
    *) exit 91 ;;
  esac
}
healthy() { [ "$1" = now ] && [ "$FAULT" != stopped ] && echo 'verified existing service'; }
''' + extra + r'''
replay_root "$ROLE"
'''
    env_values = {**os.environ, "TOOLS": str(SHELL.parent), "PYTHON": sys.executable, "REPLAY_ROLE": role,
                  "APP_DIR": str(app), "HELPER_DIR": str(helper), "BACKUP_ROOT": str(backups),
                  "WORK_ROOT": str(backups), "SOCKET_STATUS": socket_status, "FAULT": fault}
    return subprocess.run(["bash", "-c", body], env=env_values, capture_output=True, text=True, check=False,
                          timeout=30)


def record_v100_launch(app, folder, method, role):
    ref = "b" * 40 if method == "compose-build" else "v1.0.0"
    setup_files.write_safe(app / ".setup-state", json.dumps({
        "format": 1, "method": method, "role": role, "ref": ref,
    }).encode())
    manifest = json.loads((folder / "manifest.json").read_bytes())
    manifest["images"] = {"bot": f"sha256:{1:064d}", "proxy": f"sha256:{2:064d}" if role == "bot" else ""}
    files = {".env": b"LOG_LEVEL=info\n# keep this line\n"}
    if role == "bot":
        files["config.toml"] = b"config_format = 1\r\nguild_id = 1\r\noutputs = [{channel = 2}]\r\n"
    else:
        del manifest["files"]["app/config.toml"]
    encoded = json.dumps(manifest).encode()
    setup_files.write_safe(folder / "manifest.json", encoded)
    (folder / "app").mkdir(mode=0o700)
    for name, data in files.items():
        setup_files.write_safe(app / name, data)
        setup_files.write_safe(folder / "app" / name, data)
    return encoded
