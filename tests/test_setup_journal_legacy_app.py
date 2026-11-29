import json
import os
import pty
import selectors
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.released_support import _released_fixture, load_released_install, relocate_upgrade_work
from tests.setup_data_support import legacy_marker, mount, record_v100_launch, values
from tests.setup_shkit import env, run
from tools import setup_files, setup_journal, setup_transaction

__all__ = ["env"]

OWNER = "a" * 32
BOT = f"{1:064d}"
PROXY = f"{2:064d}"
APPROVAL = "Restore the previous files and start shazzzbot-proxy, shazzzbot? [y/N]"
DOCKER = r'''
import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

root = Path(__file__).resolve().parents[1]
file = root / "legacy-docker.json"
model = json.loads(file.read_bytes())
rows = model["rows"]
folder = Path(model["folder"])
args = sys.argv[1:]
command, *rest = args
with (root / "legacy-calls").open("a") as trace:
    trace.write(json.dumps(args) + "\n")

def guarded():
    guard = Path("/proc") / str(os.getppid())
    assert b"setup_docker_guard.py" in (guard / "cmdline").read_bytes()
    assert (guard / "fd/9").is_file()

def options(key):
    return [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == key]

def env_file(path):
    return dict(line.strip().split("=", 1) for line in Path(path).read_text().splitlines()
                if line.strip() and not line.lstrip().startswith("#"))

def compose_model():
    import yaml

    values = {**env_file(options("--env-file")[0]), **os.environ}
    def substitute(match):
        key, operator, default = match.groups()
        value = values.get(key, "")
        if operator == ":?":
            assert value
        return value or default or ""

    def interpolate(value):
        if isinstance(value, dict):
            return {key: interpolate(item) for key, item in value.items()}
        if isinstance(value, list):
            return [interpolate(item) for item in value]
        if isinstance(value, str):
            return re.sub(r"\$\{([A-Z0-9_]+)(?:(:-|:\?)([^}]*))?\}", substitute, value)
        return value

    selected = Path(options("-f")[0])
    doc = interpolate(yaml.safe_load(selected.read_text()))
    app = Path(options("--project-directory")[0])
    for service in doc["services"].values():
        service["networks"] = {"default": None}
        if old_env := service.pop("env_file", None):
            service["environment"] = {**env_file(old_env), **service["environment"]}
        volumes = []
        for volume in service["volumes"]:
            if isinstance(volume, str):
                source, target, *mode = volume.split(":")
                volume = {"type": "bind", "source": source, "target": target, "read_only": mode == ["ro"]}
            volumes.append({**volume, "source": str(app / volume["source"])})
        service["volumes"] = volumes
        if ports := service.get("ports"):
            service["ports"] = [{"host_ip": host, "published": published, "target": int(target)}
                                for host, published, target in (port.rsplit(":", 2) for port in ports)]
        service["mem_limit"] = str(int(service["mem_limit"].removesuffix("m")) * 1024**2)
    return doc

def port_bindings(ports):
    result = {}
    for port in ports:
        key = str(port["target"]) + "/" + port.get("protocol", "tcp")
        result.setdefault(key, []).append({"HostIp": port["host_ip"], "HostPort": port["published"]})
    return result or None

def record_create(slot, project, service, network, aliases):
    guarded()
    name = f"{project}-{slot}-1" if project else slot
    assert not any(row["name"] == "/" + name for row in rows)
    image = model["images"][service["image"]]
    config = {**image, "Labels": {**image.get("Labels", {}), **service["labels"]},
              "Env": [f"{k}={v}" for k, v in service.get("environment", {}).items()],
              "User": service.get("user", image.get("User", ""))}
    if project:
        config["Labels"].update({"com.docker.compose.project": project, "com.docker.compose.service": slot})
    host = {"NetworkMode": network, "ReadonlyRootfs": service["read_only"], "CapDrop": service["cap_drop"],
            "SecurityOpt": service["security_opt"], "Memory": int(service["mem_limit"]),
            "PidsLimit": service["pids_limit"], "Tmpfs": dict.fromkeys(service["tmpfs"], ""),
            "GroupAdd": service.get("group_add"), "PortBindings": port_bindings(service.get("ports", [])),
            "RestartPolicy": {"Name": service["restart"], "MaximumRetryCount": 0},
            "LogConfig": {"Type": service["logging"]["driver"], "Config": service["logging"]["options"]}}
    mounts = [{"Type": "bind", "Source": v["source"], "Destination": v["target"], "RW": not v.get("read_only")}
              for v in service["volumes"]]
    assert all(Path(m["Source"]).exists() for m in mounts)
    identifier = f"{101 if 'proxy' in slot else 100:064d}"
    rows.append({"id": identifier, "name": "/" + name, "image": service["image"], "state": "created",
                 "created": datetime.now(UTC).isoformat().replace("+00:00", "Z"), "config": config, "host": host,
                 "mounts": mounts, "networks": {network: {"NetworkID": "", "Aliases": aliases}}})
    file.write_text(json.dumps(model))
    print(identifier)

if command == "ps":
    if (root / "swap-next-slot").exists():
        (root / "swap-next-slot").unlink()
        rows[0]["id"] = "3" * 64
        file.write_text(json.dumps(model))
    if model.get("fault") == "lookup":
        sys.exit(1)
    matches = rows
    for clause in (args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "--filter"):
        kind, _, wanted = clause.partition("=")
        if kind == "name":
            matches = [row for row in matches if re.fullmatch(wanted, row["name"])]
        elif kind == "label":
            key, _, value = wanted.partition("=")
            matches = [row for row in matches if row["config"]["Labels"].get(key) == value]
        else:
            sys.exit(92)
    for row in matches:
        if "--format" in args:
            print(row["id"], row["state"])
        else:
            print(row["id"])
elif command == "inspect":
    row = next(row for row in rows if row["id"] == args[-1])
    template = args[args.index("--format") + 1]
    labels = row["config"]["Labels"]
    if '"created":' in template:
        if '"finished":' not in template:
            row = {key: value for key, value in row.items() if key != "finished"}
        print(json.dumps(row))
    elif template == "{{.State.Running}}":
        print(str(row["state"] == "running").lower())
    elif "{{.Name}}" in template:
        print("|".join((row["id"], row["name"], row["image"], row["state"], labels["org.shazzzbot.install"],
                        labels.get("com.docker.compose.project", ""), labels.get("com.docker.compose.service", ""),
                        labels.get("org.shazzzbot.txn", ""), labels.get("org.shazzzbot.rollback", ""))))
    else:
        print(row["image"], labels["org.shazzzbot.install"], row["created"])
elif command == "image" and args[1] == "inspect":
    image = model.get("images", {}).get(args[-1])
    if "images" in model and image is None:
        sys.exit(1)
    if image is None:
        image = next(row["config"] for row in rows if row["image"] == args[-1])
    if '"config":' in args[args.index("--format") + 1]:
        print(json.dumps({"id": args[-1], "config": image}))
    else:
        print(args[-1] + "|" + image["Labels"]["org.shazzzbot.install"])
elif command == "network" and args[1] == "inspect":
    assert args[-1] == model["network"]["name"]
    print(json.dumps(model["network"]))
elif command == "compose" and "config" in args:
    assert args[-3:] == ["config", "--format", "json"]
    print(json.dumps(model["compose"] if "compose" in model else compose_model()))
elif command == "compose" and "up" in args:
    assert args[-8:-1] == ["up", "--no-start", "--no-deps", "--no-recreate", "--no-build", "--pull", "never"]
    doc = json.loads(Path(options("-f")[0]).read_text().replace("$$", "$"))
    network = doc["networks"]["default"]
    assert network == {"name": model["network"]["name"], "external": True}
    slot, project = args[-1], options("-p")[0]
    assert all(v["bind"] == {"create_host_path": False} for v in doc["services"][slot]["volumes"])
    record_create(slot, project, doc["services"][slot], network["name"], [f"{project}-{slot}-1", slot])
elif command == "create":
    slot, network = options("--name")[0], options("--network")[0]
    def fields(text):
        return dict(field.split("=", 1) for field in text.split(",") if "=" in field)
    volumes = [{**fields(value), "read_only": value.endswith(",readonly")} for value in options("--mount")]
    ports = [{"host_ip": addr.strip("[]"), "published": publish, "target": target.split("/")[0],
              "protocol": target.split("/")[1]}
             for addr, publish, target in (value.rsplit(":", 2) for value in options("--publish"))]
    service = {"image": args[-1], "labels": dict(value.split("=", 1) for value in options("--label")),
               "environment": env_file(options("--env-file")[0]), "volumes": volumes, "ports": ports,
               "read_only": "--read-only" in args, "cap_drop": options("--cap-drop"), "tmpfs": options("--tmpfs"),
               "security_opt": options("--security-opt"), "mem_limit": options("--memory")[0],
               "pids_limit": int(options("--pids-limit")[0]), "group_add": options("--group-add"),
               "restart": options("--restart")[0], "logging": {"driver": options("--log-driver")[0],
                        "options": dict(value.split("=", 1) for value in options("--log-opt"))}}
    if options("--user"):
        service["user"] = options("--user")[0]
    record_create(slot, "", service, network, options("--network-alias"))
elif command == "start":
    row = next(row for row in rows if row["id"] == rest[0])
    assert len(rest) == 1 and row["state"] in {"created", "exited"}
    guarded()
    journal = folder.parent / ("journal." + folder.name)
    with (root / "legacy-start-proof").open("a") as proof:
        proof.write(journal.read_bytes().hex() + "\n")
    row["state"] = "running"
    if "networks" in row:
        attached = "e" * 64 if model.get("fault") == "network-mismatch-on-start" else model["network"]["id"]
        next(iter(row["networks"].values()))["NetworkID"] = attached
    file.write_text(json.dumps(model))
elif command == "stop":
    row = next(row for row in rows if row["id"] == rest[0])
    assert len(rest) == 1 and row["state"] == "running"
    guarded()
    row["state"] = "exited"
    file.write_text(json.dumps(model))
elif command == "info":
    print("fixture-daemon")
elif command == "exec":
    row = next(row for row in rows if row["id"] == rest[0])
    assert row["state"] == "running"
    if (root / "fail-ready").exists():
        sys.exit(1)
else:
    sys.exit(91)
'''


def _seal(path, data):
    setup_files.write_safe(path, data)


def _row(method, role, app, sock, slot, identifier, *, owner=OWNER, state="exited"):
    project, _ = setup_journal.launch_slots(role, method)
    labels = {"org.shazzzbot.install": owner}
    if project:
        labels.update({"com.docker.compose.project": project, "com.docker.compose.service": slot})
    if slot in {"docker-proxy", "shazzzbot-proxy"}:
        mounts = [mount(sock, "/var/run/docker.sock"),
                  mount(app / "docker-proxy/haproxy.cfg", "/usr/local/etc/haproxy/haproxy.cfg", rw=False)]
    else:
        mounts = [mount(app / "data")]
        if role == "bot":
            mounts.append(mount(app / "config.toml", "/config/config.toml", rw=False))
    return {"id": identifier, "name": "/" + (f"{project}-{slot}-1" if project else slot),
            "image": f"sha256:{identifier}", "state": state, "created": "2000-01-01T00:00:00.123456789Z",
            "config": {"Labels": labels, "User": "0", "Env": ["TEST_FIXTURE=not-for-logs"]},
            "host": {"GroupAdd": None, "PortBindings": None}, "mounts": mounts}


def _docker_model(env, folder, rows, fault=""):
    root = Path(env["STUB_ROOT"])
    docker = root / "bin/docker"
    docker.write_text(f"#!{sys.executable}\n" + DOCKER)
    docker.chmod(0o700)
    (root / "legacy-docker.json").write_text(json.dumps({"rows": rows, "folder": str(folder), "fault": fault}))
    return root


def _case(env, tmp_path, monkeypatch, method="docker-run", role="bot"):
    app, helper, backups, folder, _ = legacy_marker(tmp_path, monkeypatch, method, role)
    record_v100_launch(app, folder, method, role)
    before_env = (app / ".env").read_bytes()
    edited = b"LOG_LEVEL=debug\n"
    value = setup_transaction.manifest(folder)
    value["files"]["app/.env"]["after"] = setup_transaction.digest(edited)
    setup_transaction.save(folder, value)
    _seal(app / ".env", edited)
    (app / "data").mkdir(mode=0o700)
    if role == "bot" and method != "bot-only":
        (app / "docker-proxy").mkdir(mode=0o700)
        _seal(app / "docker-proxy/haproxy.cfg", b"global\n")
    if method.startswith("compose"):
        file = "compose.relay.yaml" if role == "relay" and method == "compose-build" else "compose.yaml"
        _seal(app / file, b"services: {}\n")
    env.update(SHAZZZBOT_MACHINE_ID=os.environ["SHAZZZBOT_MACHINE_ID"], SHAZZZBOT_APP_DIR=str(app),
               SHAZZZBOT_HELPER_DIR=str(helper), SHAZZZBOT_BACKUP_DIR=str(backups),
               SHAZZZBOT_HELPER_HOOK_DIR=value["hook"], SHAZZZBOT_SETUP_DEBUG="1")
    env.pop("HEARTBEAT", None)
    sock = Path(env["SHAZZZBOT_DOCKER_SOCK"])
    sock.chmod(0o600)
    slots = setup_journal.launch_slots(role, method)[1]
    rows = [_row(method, role, app, sock, slot, identifier)
            for slot, identifier in zip(slots, (BOT, PROXY), strict=False)]
    return app, backups, folder, before_env, rows


def _state(*roots):
    state = {}
    for root in roots:
        for path in root.rglob("*"):
            if path.is_file():
                info = path.stat()
                state[path] = (path.read_bytes(), stat.S_IMODE(info.st_mode),
                               info.st_uid, info.st_gid, info.st_mtime_ns)
    return state


def _trace(root):
    path = root / "legacy-calls"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _mutations(trace):
    return [call for call in trace if call[0] in {"start", "stop", "rm", "run", "rename", "create"}
            or call[0] == "compose" and "up" in call]


def _launch(env, role, *args):
    return ["bash", str(Path(env["STUB_ROOT"]) / "bundle/setup.sh"), "--role", role, *args]


def _tty(env, role="bot", *, answer=None, on_prompt=None, args=()):
    master, terminal = pty.openpty()
    try:
        with subprocess.Popen(_launch(env, role, "--recover", *args), env=env, stdin=terminal, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as child:
            prefix = bytearray()
            stderr = child.stderr
            assert stderr is not None
            try:
                if answer is not None:
                    with selectors.DefaultSelector() as selector:
                        selector.register(stderr, selectors.EVENT_READ)
                        deadline = time.monotonic() + 40
                        while b"[y/N]" not in prefix:
                            assert selector.select(max(0, deadline - time.monotonic())), bytes(prefix).decode()
                            chunk = os.read(stderr.fileno(), 4096)
                            assert chunk, bytes(prefix).decode()
                            prefix.extend(chunk)
                    if on_prompt is not None:
                        on_prompt(bytes(prefix).decode())
                    os.write(master, answer.encode() + b"\n")
                out, error = child.communicate(timeout=60)
            finally:
                if child.poll() is None:
                    child.kill()
            return subprocess.CompletedProcess(child.args, child.returncode, out.decode(), (prefix + error).decode())
    finally:
        os.close(terminal)
        os.close(master)


def _seam(root, filename, needle, inserted):
    path = root / "bundle/tools" / filename
    text = path.read_text()
    assert text.count(needle) == 1
    path.write_text(text.replace(needle, needle + inserted))


@pytest.mark.transition("legacy-stopped-app", "absent", (2, 3, 4), "forward")
def test_v100_recover_starts_retained_proxy_then_bot_with_real_prompt(env, monkeypatch):
    with load_released_install("docker-run") as (released_env, _):
        source = Path(env["STUB_ROOT"]) / "bundle"
        env = {**released_env, "SHAZZZBOT_SETUP_DEBUG": "1"}
        env.pop("HEARTBEAT", None)
        root = Path(env["STUB_ROOT"])
        shutil.copytree(source, root / "bundle")
        app, helper, backups, sock = (Path(env["SHAZZZBOT_" + key])
                                      for key in ("APP_DIR", "HELPER_DIR", "BACKUP_DIR", "DOCKER_SOCK"))
        sock.chmod(0o600)
        monkeypatch.setenv("SHAZZZBOT_HELPER_HOOK_DIR", env["SHAZZZBOT_HELPER_HOOK_DIR"])
        folder = setup_transaction.snapshot(app, helper, backups, 20, f"sha256:{BOT}", f"sha256:{PROXY}")
        prior = (app / ".env").read_bytes()
        setup_transaction.replace(folder, "app", ".env", prior + b"# interrupted upgrade\n")
        _seal(backups / "pending", f"{folder}\n".encode())
        owner = json.loads((app / ".setup-identity").read_bytes())["install_id"]
        slots = setup_journal.launch_slots("bot", "docker-run")[1]
        rows = [_row("docker-run", "bot", app, sock, slot, identifier, owner=owner)
                for slot, identifier in zip(slots, (BOT, PROXY), strict=True)]
        _docker_model(env, folder, rows)
        before = _state(app, backups)

        def pending(prompt):
            assert APPROVAL in prompt
            assert _state(app, backups) == before
            assert _mutations(_trace(root)) == []

        result = _tty(env, answer="y", on_prompt=pending)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "not-for-logs" not in result.stdout + result.stderr
        assert (app / ".env").read_bytes() == prior
        assert _mutations(_trace(root)) == [["start", PROXY], ["start", BOT]]
        proof = (root / "legacy-start-proof").read_text().splitlines()
        assert len(proof) == 2 and proof[0] == proof[1]
        journal = bytes.fromhex(proof[0])
        assert journal.startswith(b"format 4\n")
        approved = setup_journal.parse(journal, folder.name)
        assert approved["legacy_app_approval"].endswith(f";shazzzbot-proxy,exited,sha256:{PROXY},{PROXY},-")
        assert [(line[1], line[2]) for line in _trace(root) if line[0] == "exec"] == [
            (PROXY, "haproxy"), (BOT, "python"), (BOT, "python")]
        assert not (backups / "pending").exists()


@pytest.mark.transition("legacy-stopped-app", "absent", (2, 3, 4), "refusal")
@pytest.mark.parametrize("response", ["no-flag", "decline", "yes-flag", "pipe"])
def test_v100_recover_refuses_without_writes(env, tmp_path, monkeypatch, response):
    app, backups, folder, _, rows = _case(env, tmp_path, monkeypatch)
    root = _docker_model(env, folder, rows)
    helper = Path(env["SHAZZZBOT_HELPER_DIR"])
    info = helper.stat()
    manifest = setup_transaction.manifest(folder)
    manifest["helper_inode"] = [info.st_dev, info.st_ino]
    setup_transaction.save(folder, manifest)
    before = _state(app, backups, helper)
    if response == "decline":
        result = _tty(env, answer="n")
        assert APPROVAL in result.stderr and "App recovery declined. Nothing was changed." in result.stderr
    else:
        args = {"no-flag": (), "yes-flag": ("--recover", "--yes"), "pipe": ("--recover",)}[response]
        result = run(env, "--role", "bot", *args, stdin="y\n")
        assert "To verify and restore them, run in a terminal:" in result.stderr
        assert APPROVAL not in result.stderr
    assert result.returncode == 1
    assert (f"SHAZZZBOT_HELPER_DIR={helper} SHAZZZBOT_BACKUP_DIR={backups} "
            f"bash {Path(env['STUB_ROOT']).resolve()}/bundle/setup.sh --recover --role bot --dir {app}"
            ) in result.stderr
    assert "Helper recovery" not in result.stderr
    assert _state(app, backups, helper) == before
    assert _mutations(_trace(root)) == []


@pytest.mark.parametrize(("fault", "message"), [
    ("owner", "Cannot verify the previous container for shazzzbot."),
    ("image", "cannot verify the previous image or state for shazzzbot"),
    ("created", "cannot verify the previous container for shazzzbot"),
    ("data-symlink", "previous data path is not a trusted directory"),
    ("ambiguous", "Cannot verify the previous container slot shazzzbot."),
    ("lookup", "Cannot verify the previous container slot shazzzbot."),
])
def test_v100_recover_rejects_unproven_slots(env, tmp_path, monkeypatch, fault, message):
    app, backups, folder, _, rows = _case(env, tmp_path, monkeypatch)
    if fault == "owner":
        rows[0]["config"]["Labels"]["org.shazzzbot.install"] = "b" * 32
    elif fault == "image":
        rows[0]["image"] = "sha256:" + "b" * 64
    elif fault == "created":
        created = setup_transaction.manifest(folder)["created_ns"]
        seconds, nanos = divmod(created, 1_000_000_000)
        timestamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(seconds))
        rows[0]["created"] = f"{timestamp}.{nanos:09d}Z"
    elif fault == "data-symlink":
        data = app / "data"
        renamed = app / "other-data"
        data.rename(renamed)
        data.symlink_to(renamed, target_is_directory=True)
    elif fault == "ambiguous":
        rows.append({**rows[0], "id": "b" * 64})
    root = _docker_model(env, folder, rows, fault)
    before = _state(app, backups)
    result = _tty(env)
    assert result.returncode == 1
    assert message in result.stderr
    assert "Restore the previous files and start" not in result.stderr
    assert _state(app, backups) == before
    assert _mutations(_trace(root)) == []


def test_v100_recover_refuses_an_id_swap_after_approval(env, tmp_path, monkeypatch):
    app, backups, folder, _, rows = _case(env, tmp_path, monkeypatch)
    root = _docker_model(env, folder, rows)
    before = _state(app, backups)
    result = _tty(env, answer="y", on_prompt=lambda _: (root / "swap-next-slot").touch())
    assert result.returncode == 1
    assert "A retained app slot changed after approval. Nothing was restored." in result.stderr
    assert _state(app, backups) == before
    assert _mutations(_trace(root)) == []


def test_v100_recover_replays_after_first_start(env, tmp_path, monkeypatch):
    app, backups, folder, prior, rows = _case(env, tmp_path, monkeypatch)
    root = _docker_model(env, folder, rows)
    _seam(root, "setup_legacy_app.sh", '    guarded_docker start "$id" >/dev/null || return 1\n', r'''
    if [ "$slot" = shazzzbot-proxy ] && [ -f "$STUB_ROOT/cut-start" ]; then
      kill -KILL "$BASHPID"
    fi
''')
    cut = root / "cut-start"
    cut.touch()
    interrupted = _tty(env, answer="y")
    assert interrupted.returncode == 1, interrupted.stderr
    assert _mutations(_trace(root)) == [["start", PROXY]]
    assert (app / ".env").read_bytes() == prior
    assert (backups / "pending").is_file()
    record = backups / f"journal.{folder.name}"
    plan = (folder / "restore-app.json").read_bytes()
    approved = setup_journal.parse(record.read_bytes(), folder.name)
    assert approved["rolled_back"] == "0"
    cut.unlink()

    retried = run(env, "--role", "bot", "--recover")
    assert retried.returncode == 0, retried.stdout + retried.stderr
    assert "Restore the previous files and start" not in retried.stderr
    assert _mutations(_trace(root)) == [["start", PROXY], ["start", BOT]]
    assert (folder / "restore-app.json").read_bytes() == plan
    assert not (backups / "pending").exists()


@pytest.mark.parametrize("fault", ["id", "files", "ready"])
def test_v100_recover_rolled_back_retry_keeps_marker_on_failed_check(env, tmp_path, monkeypatch, fault):
    app, backups, folder, _, rows = _case(env, tmp_path, monkeypatch)
    root = _docker_model(env, folder, rows)
    _seam(root, "setup_journal.sh", "drop_marker() {\n", r'''
  if [ -f "$STUB_ROOT/cut-rolled-back" ]; then kill -KILL "$BASHPID"; fi
''')
    cut = root / "cut-rolled-back"
    cut.touch()
    interrupted = _tty(env, answer="y")
    assert interrupted.returncode == 1, interrupted.stderr
    record = backups / f"journal.{folder.name}"
    assert setup_journal.parse(record.read_bytes(), folder.name)["rolled_back"] == "1"
    cut.unlink()
    if fault == "id":
        (root / "swap-next-slot").touch()
    elif fault == "files":
        _seal(app / ".env", b"outside recovery\n")
    else:
        (root / "fail-ready").touch()
    before = _state(app, backups)
    history = _trace(root)

    result = run(env, "--role", "bot", "--recover")
    assert result.returncode == 1
    assert "the recovered retained app launch could not be verified" in result.stderr
    assert _state(app, backups) == before
    assert _mutations(_trace(root)[len(history):]) == []


def test_v100_recover_keeps_shared_marker_when_app_is_refused(env, tmp_path, monkeypatch):
    app, backups, folder, _, rows = _case(env, tmp_path, monkeypatch)
    root = _docker_model(env, folder, rows)
    state = values(role="bot", method="docker-run", app_dir=str(app), backup_root=str(backups),
                   helper_dir=env["SHAZZZBOT_HELPER_DIR"], hook_dir=env["SHAZZZBOT_HELPER_HOOK_DIR"],
                   install_id=OWNER, docker_sock=env["SHAZZZBOT_DOCKER_SOCK"], st_ref="v1.0.0",
                   old_bot_image=f"sha256:{BOT}", old_proxy_image=f"sha256:{PROXY}",
                   helper_restore="a" * 64, helper_changed="1", legacy="1")
    record = backups / f"journal.{folder.name}"
    _seal(record, setup_journal.render(folder.name, state))
    _seam(root, "setup_helper_recovery.sh", "prepare_helper_recovery() {\n",
          '  : > "$STUB_ROOT/helper-restored"\n  return 0\n')
    _seam(root, "setup_install_helper.sh", "helper_update_lock() {\n", "  return 0\n")
    before = _state(app)

    result = run(env, "--role", "bot", "--recover", "--yes")
    assert result.returncode == 1 and "Helper recovery complete." in result.stderr
    assert (root / "helper-restored").is_file()
    assert (backups / "pending").is_file()
    saved = setup_journal.parse(record.read_bytes(), folder.name)
    assert saved["helper_restore"] == "done:" + "a" * 64 and saved["app_restore"] == ""
    assert _state(app) == before and _mutations(_trace(root)) == []


@pytest.mark.parametrize(("method", "role"), [
    ("bot-only", "bot"),
    ("docker-run", "relay"),
    ("compose-image", "bot"),
    ("compose-build", "bot"),
    ("compose-image", "relay"),
    ("compose-build", "relay"),
])
def test_v100_recover_started_retained_service_by_method_and_role(env, tmp_path, monkeypatch, method, role):
    app, backups, folder, prior, rows = _case(env, tmp_path, monkeypatch, method, role)
    root = _docker_model(env, folder, rows)
    result = _tty(env, role, answer="y")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _mutations(_trace(root)) == [["start", row["id"]] for row in reversed(rows)]
    assert (app / ".env").read_bytes() == prior
    assert not (backups / "pending").exists()



def _missing_model(env, folder, rows, role, method, *, fault=""):
    root = _docker_model(env, folder, rows[:-1], fault)
    project, _ = setup_journal.launch_slots(role, method)
    network = f"{project}_default" if project else "bridge" if role == "relay" else "shazzzbot"
    owner = rows[0]["config"]["Labels"]["org.shazzzbot.install"]
    bridge = {"driver": "bridge", "scope": "local", "options": {"com.docker.network.bridge.default_bridge": "true"}}
    file = root / "legacy-docker.json"
    model = json.loads(file.read_bytes())
    labels = {} if network == "bridge" else {"org.shazzzbot.install": owner}
    model.update(network={"name": network, "id": "b" * 64, "labels": labels,
                          **(bridge if network == "bridge" else {})},
                 images={row["image"]: {"Labels": {"org.shazzzbot.install": owner}, "Cmd": ["fixture-entry"]}
                         for row in rows})
    file.write_text(json.dumps(model))
    return root


def _rewrite_model(root, update):
    path = root / "legacy-docker.json"
    model = json.loads(path.read_bytes())
    update(model)
    path.write_text(json.dumps(model))


def _missing_case(env, tmp_path, monkeypatch, method, role, *, fault=""):
    app, backups, folder, _, rows = _case(env, tmp_path, monkeypatch, method, role)
    root = _missing_model(env, folder, rows, role, method, fault=fault)
    work = root / "work"
    relocate_upgrade_work(root / "bundle", work)
    emhttp = root / "emhttp"
    emhttp.mkdir(mode=0o700)
    prior = (f"EMHTTP_DIR={emhttp}\nHELPER_SOCKET_DIR={work / 'socket'}\n"
             "RELAY_ALLOW=example.invalid\nRELAY_BIND=127.0.0.1\nTEST_FIXTURE=not-for-logs\n").encode()
    manifest = setup_transaction.manifest(folder)
    manifest["files"]["app/.env"]["before"]["sha256"] = setup_transaction.digest(prior)
    _seal(folder / "app/.env", prior)
    setup_transaction.save(folder, manifest)
    if method.startswith("compose-"):
        fixture = method if role == "bot" else f"relay-{method}"
        captured = _released_fixture(fixture)
        identity = next(raw for path, _, raw in captured if path.name == ".setup-identity")
        captured_owner = json.loads(identity)["install_id"].encode()
        for path, _, raw in captured:
            if path.name in {"compose.yaml", "compose.relay.yaml"}:
                assert raw is not None
                _seal(app / path.name, raw.replace(captured_owner, OWNER.encode()))
    return app, backups, folder, prior, rows, root


def _replacement(slot):
    return f"{101 if 'proxy' in slot else 100:064d}"


def _assert_recreated(env, root, backups, folder, prior, rows, role, method, result):
    assert result.returncode == 0, result.stdout + result.stderr
    assert "not-for-logs" not in result.stdout + result.stderr
    assert (Path(env["SHAZZZBOT_APP_DIR"]) / ".env").read_bytes() == prior
    assert not (backups / "pending").exists()
    project, slots = setup_journal.launch_slots(role, method)
    target = slots[-1]
    identifier = _replacement(target)
    calls = _trace(root)
    create, *starts = _mutations(calls)
    if project:
        assert create[0] == "compose" and create[-1] == target and "--no-recreate" in create
    else:
        assert create[0] == "create" and create[-1] == rows[-1]["image"] and "--env-file" in create
        assert create[create.index("--pull") + 1] == "never"
    assert "not-for-logs" not in json.dumps(calls)
    assert starts == [["start", identifier], *[["start", row["id"]] for row in reversed(rows[:-1])]]
    model = json.loads((root / "legacy-docker.json").read_bytes())
    replacement = next(row for row in model["rows"] if row["id"] == identifier)
    assert replacement["image"] == rows[-1]["image"]
    if len(rows) == 2:
        assert replacement["config"]["User"] == "0"
        assert Path(env["SHAZZZBOT_DOCKER_SOCK"]).stat().st_mode & 0o777 == 0o600
    if role == "relay":
        host = "127.0.0.1"
        assert replacement["host"]["PortBindings"] == {"8443/tcp": [{"HostIp": host, "HostPort": "8443"}]}
    proofs = (root / "legacy-start-proof").read_text().splitlines()
    assert setup_journal.parse(bytes.fromhex(proofs[0]), folder.name)["legacy_app_approval"].endswith(identifier)
    assert [call[1] for call in calls if call[0] == "exec"][:len(rows)] == [identifier, *[r["id"] for r in rows[:-1]]]


@pytest.mark.parametrize(("role", "method"), [
    ("bot", "docker-run"), ("relay", "docker-run"), ("bot", "bot-only"),
    ("bot", "compose-image"), ("bot", "compose-build"), ("relay", "compose-image"), ("relay", "compose-build"),
])
def test_v100_recover_recreates_a_missing_slot_by_exact_image_and_id(env, tmp_path, monkeypatch, role, method):
    _, backups, folder, prior, rows, root = _missing_case(env, tmp_path, monkeypatch, method, role)
    target = setup_journal.launch_slots(role, method)[1][-1]
    result = _tty(env, role, answer="y")
    assert f"recreate and start {target}" in result.stderr
    _assert_recreated(env, root, backups, folder, prior, rows, role, method, result)


@pytest.mark.transition("app-recovery-journal", "absent", (2, 3, 4), "forward")
def test_v100_recreates_missing_proxy_from_released_install(env, monkeypatch):
    with load_released_install("docker-run") as (released, _):
        source = Path(env["STUB_ROOT"]) / "bundle"
        env = {**released, "SHAZZZBOT_SETUP_DEBUG": "1"}
        env.pop("HEARTBEAT", None)
        root = Path(env["STUB_ROOT"])
        shutil.copytree(source, root / "bundle")
        relocate_upgrade_work(root / "bundle", root / "work")
        app, helper, backups, sock = (Path(env["SHAZZZBOT_" + key])
                                      for key in ("APP_DIR", "HELPER_DIR", "BACKUP_DIR", "DOCKER_SOCK"))
        sock.chmod(0o600)
        monkeypatch.setenv("SHAZZZBOT_HELPER_HOOK_DIR", env["SHAZZZBOT_HELPER_HOOK_DIR"])
        owner = json.loads((app / ".setup-identity").read_bytes())["install_id"]
        folder = setup_transaction.snapshot(app, helper, backups, 20, f"sha256:{BOT}", f"sha256:{PROXY}")
        prior = (app / ".env").read_bytes()
        setup_transaction.replace(folder, "app", ".env", prior + b"# interrupted upgrade\n")
        _seal(backups / "pending", f"{folder}\n".encode())
        slots = setup_journal.launch_slots("bot", "docker-run")[1]
        rows = [_row("docker-run", "bot", app, sock, slot, identifier, owner=owner)
                for slot, identifier in zip(slots, (BOT, PROXY), strict=True)]
        _missing_model(env, folder, rows, "bot", "docker-run")
        result = _tty(env, answer="y")
        assert "recreate and start shazzzbot-proxy, then start shazzzbot?" in result.stderr
        _assert_recreated(env, root, backups, folder, prior, rows, "bot", "docker-run", result)


@pytest.mark.parametrize("method", ["compose-image", "compose-build"])
def test_v100_recover_recreates_compose_bot_and_proxy(env, tmp_path, monkeypatch, method):
    app, backups, folder, prior, rows, root = _missing_case(env, tmp_path, monkeypatch, method, "bot")
    _rewrite_model(root, lambda model: model["rows"].clear())
    result = _tty(env, answer="y")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "recreate and start docker-proxy, then recreate and start shazzzbot?" in result.stderr
    proxy, bot = _replacement("docker-proxy"), _replacement("shazzzbot")
    trace = _trace(root)
    proxy_create, proxy_start, bot_create, bot_start = _mutations(trace)
    assert proxy_create[-1] == "docker-proxy" and proxy_start == ["start", proxy]
    assert bot_create[-1] == "shazzzbot" and bot_start == ["start", bot]
    model = json.loads((root / "legacy-docker.json").read_bytes())
    assert [row["image"] for row in reversed(model["rows"])] == [row["image"] for row in rows]
    assert any(mount["Destination"] == "/run/shazzzbot-helper" for mount in model["rows"][1]["mounts"])
    first, second = (root / "legacy-start-proof").read_text().splitlines()
    assert setup_journal.parse(bytes.fromhex(first), folder.name)["legacy_app_approval"].endswith(proxy)
    assert f",-,{bot};" in setup_journal.parse(bytes.fromhex(second), folder.name)["legacy_app_approval"]
    assert [call[1] for call in trace if call[0] == "exec"][:2] == [proxy, bot]
    assert (app / ".env").read_bytes() == prior and not (backups / "pending").exists()


CUTS = {
    "approval": '  legacy_app_debug "saved retained app recovery decision"\n',
    "create": '        if [ "$current" = "$row" ]; then legacy_app_create "$slot" >/dev/null || return 1; fi\n',
    "id": '        legacy_app_debug "saved replacement ID $replacement for $slot"\n',
    "start": '    guarded_docker start "$id" >/dev/null || return 1\n',
}


def _cut_missing(root, phase):
    _seam(root, "setup_legacy_app.sh", CUTS[phase],
          '  if [ ! -f "$STUB_ROOT/did-cut" ]; then : > "$STUB_ROOT/did-cut"; kill -KILL "$BASHPID"; fi\n')


@pytest.mark.parametrize("method", ["docker-run", "compose-image"])
@pytest.mark.parametrize("phase", CUTS)
def test_v100_missing_slot_replays_each_create_boundary(env, tmp_path, monkeypatch, method, phase):
    _, backups, folder, prior, rows, root = _missing_case(env, tmp_path, monkeypatch, method, "relay")
    _cut_missing(root, phase)
    interrupted = _tty(env, "relay", answer="y")
    assert interrupted.returncode == 1 and (root / "did-cut").is_file(), interrupted.stderr
    plan = (folder / "restore-app.json").read_bytes()
    approval = setup_journal.parse((backups / f"journal.{folder.name}").read_bytes(), folder.name)
    slot = setup_journal.launch_slots("relay", method)[1][0]
    assert approval["legacy_app_approval"].endswith(_replacement(slot) if phase in {"id", "start"} else ",-,-")
    assert len(_mutations(_trace(root))) == {"approval": 0, "create": 1, "id": 1, "start": 2}[phase]
    result = run(env, "--role", "relay", "--recover", "--yes")
    assert "[y/N]" not in result.stderr
    assert (folder / "restore-app.json").read_bytes() == plan
    _assert_recreated(env, root, backups, folder, prior, rows, "relay", method, result)


@pytest.mark.parametrize(("method", "fault"), [
    ("compose-image", "network"), ("docker-run", "network"),
    ("compose-image", "yaml"), ("docker-run", "env"),
    *[("docker-run", name) for name in ("owner", "image", "slot", "txn", "command", "extra", "deleted", "swapped")],
])
def test_v100_missing_slot_refuses_wrong_replacement_on_retry(env, tmp_path, monkeypatch, method, fault):
    mode = "network-mismatch-on-start" if fault == "network" else ""
    app, backups, folder, prior, _, root = _missing_case(env, tmp_path, monkeypatch, method, "relay", fault=mode)
    if fault == "env":
        manifest = setup_transaction.manifest(folder)
        del manifest["files"]["app/.env"]
        (folder / "app/.env").unlink()
        setup_transaction.save(folder, manifest)
        _seal(app / ".env", prior)
    _cut_missing(root, "id" if fault in {"deleted", "swapped"} else "create")
    interrupted = _tty(env, "relay", answer="y")
    assert interrupted.returncode == 1 and (root / "did-cut").is_file(), interrupted.stderr
    identifier = _replacement(setup_journal.launch_slots("relay", method)[1][0])
    if fault in {"env", "yaml"}:
        path = app / (".env" if fault == "env" else "compose.yaml")
        _seal(path, path.read_bytes() + b"# changed outside recovery\n")
    before = _state(app, backups)
    history = _trace(root)

    def change(model):
        row = model["rows"][0]
        labels = row["config"]["Labels"]
        if fault == "owner":
            labels["org.shazzzbot.install"] = "f" * 32
        elif fault == "image":
            row["image"] = "sha256:" + "f" * 64
        elif fault == "slot":
            row["name"] = "/foreign"
        elif fault == "txn":
            labels["org.shazzzbot.rollback"] = "other"
        elif fault == "command":
            row["config"]["Cmd"] = ["wrong"]
        elif fault == "extra":
            model["rows"].append({**row, "name": "/extra", "id": "f" * 64})
        elif fault == "deleted":
            model["rows"].clear()
        elif fault == "swapped":
            row["id"] = "f" * 64

    _rewrite_model(root, change)
    result = run(env, "--role", "relay", "--recover", "--yes")
    assert result.returncode == 1
    assert (backups / "pending").exists()
    suffix = _trace(root)[len(history):]
    if fault == "network":
        assert f"Replacement {identifier} did not join the approved Docker network." in result.stderr
        assert _mutations(suffix) == [["start", identifier], ["stop", identifier]]
        proof = bytes.fromhex((root / "legacy-start-proof").read_text().strip())
        journal = setup_journal.parse(proof, folder.name)
        assert journal["legacy_app_approval"].endswith(identifier) and not journal["app_restore"].startswith("done:")
        assert all(call[0] != "exec" for call in suffix)
    else:
        reasons = {
            "owner": "Cannot verify the previous container", "image": "slot changed after approval",
            "slot": "Unexpected transaction-labelled containers", "txn": "belongs to another recovery",
            "command": "replacement environment or image settings differ", "extra": "Unexpected transaction-labelled",
            "deleted": "slot changed after approval", "swapped": "slot changed after approval",
            "env": "the retained app launch or restore plan changed after approval",
            "yaml": "the retained app launch or restore plan changed after approval",
        }
        assert reasons[fault] in result.stderr
        assert _state(app, backups) == before
        assert _mutations(suffix) == []


@pytest.mark.parametrize(("method", "phase"), [("docker-run", "create"), ("compose-image", "approval")])
def test_v100_missing_slot_refuses_changed_network_before_start(env, tmp_path, monkeypatch, method, phase):
    _, backups, folder, _, _, root = _missing_case(env, tmp_path, monkeypatch, method, "relay")
    _cut_missing(root, phase)
    interrupted = _tty(env, "relay", answer="y")
    assert interrupted.returncode == 1 and (root / "did-cut").is_file(), interrupted.stderr

    history = _trace(root)
    assert [call[0] for call in _mutations(history)] == (["create"] if phase == "create" else [])
    pending = (backups / "pending").read_bytes()
    assert pending == f"{folder}\n".encode()
    before = _state(folder)
    plan = json.loads((folder / "restore-app.json").read_bytes())
    assert plan["legacy_network"] == "b" * 64
    _rewrite_model(root, lambda model: model["network"].update(id="e" * 64))

    result = run(env, "--role", "relay", "--recover", "--yes")
    assert result.returncode == 1
    assert "the required Docker network changed after approval" in result.stderr
    suffix = _trace(root)[len(history):]
    assert any(call[:2] == ["network", "inspect"] for call in suffix)
    assert _mutations(suffix) == []
    assert (backups / "pending").read_bytes() == pending
    assert _state(folder) == before


@pytest.mark.parametrize(("fault", "reason"), [
    ("default", "To verify and restore them, run in a terminal:"),
    ("no-tty", "To verify and restore them, run in a terminal:"),
    ("yes", "To verify and restore them, run in a terminal:"),
    ("declined", "App recovery declined. Nothing was changed."),
    ("missing-image", "Restore it from a trusted local backup"),
    ("no-image-id", "the backup has no recorded image ID"),
    ("unowned-build", "the recorded build image for relay is not owned by this installation"),
    ("foreign", "Cannot verify the previous container for shazzzbot-relay."),
])
def test_v100_missing_slot_refuses_without_changes(env, tmp_path, monkeypatch, fault, reason):
    method = "compose-build" if fault == "unowned-build" else "docker-run"
    app, backups, folder, _, rows, root = _missing_case(env, tmp_path, monkeypatch, method, "relay")
    if fault == "missing-image":
        _rewrite_model(root, lambda model: model["images"].clear())
    elif fault == "no-image-id":
        manifest = setup_transaction.manifest(folder)
        manifest["images"]["bot"] = ""
        setup_transaction.save(folder, manifest)
    elif fault == "unowned-build":
        _rewrite_model(root, lambda model: model["images"][rows[0]["image"]]["Labels"].clear())
    elif fault == "foreign":
        rows[0]["config"]["Labels"]["org.shazzzbot.install"] = "f" * 32
        _rewrite_model(root, lambda model: model["rows"].append(rows[0]))
    before = _state(app, backups)
    if fault == "default":
        result = run(env, "--role", "relay", "--upgrade", "--unattended")
    elif fault == "no-tty":
        result = run(env, "--role", "relay", "--recover")
    elif fault == "yes":
        result = _tty(env, "relay", args=("--yes",))
    else:
        result = _tty(env, "relay", answer="n" if fault == "declined" else None)
    assert result.returncode == 1
    assert reason in result.stderr
    if fault in {"default", "no-tty", "yes", "declined"}:
        assert (f"SHAZZZBOT_HELPER_DIR={env['SHAZZZBOT_HELPER_DIR']} SHAZZZBOT_BACKUP_DIR={backups} "
                f"bash {Path(env['STUB_ROOT']).resolve()}/bundle/setup.sh --recover --role relay --dir {app}"
                ) in result.stderr
    assert _state(app, backups) == before
    assert _mutations(_trace(root)) == []


def test_v100_missing_slot_keeps_pending_on_failed_readiness(env, tmp_path, monkeypatch):
    app, backups, folder, _, _, root = _missing_case(env, tmp_path, monkeypatch, "docker-run", "relay")
    _seam(root, "setup_journal.sh", "drop_marker() {\n",
          '  if [ -f "$STUB_ROOT/cut-rolled-back" ]; then kill -KILL "$BASHPID"; fi\n')
    ready = root / "fail-ready"
    ready.touch()
    result = _tty(env, "relay", answer="y")
    assert result.returncode == 1 and "App recovery is pending" in result.stderr
    record = backups / f"journal.{folder.name}"
    journal = setup_journal.parse(record.read_bytes(), folder.name)
    identifier = _replacement("shazzzbot-relay")
    assert journal["legacy_app_approval"].endswith(identifier) and not journal["app_restore"].startswith("done:")
    assert any(call[:2] == ["exec", identifier] for call in _trace(root))
    ready.unlink()
    (root / "cut-rolled-back").touch()
    result = run(env, "--role", "relay", "--recover", "--yes")
    assert result.returncode == 1 and "Killed" in result.stderr
    assert setup_journal.parse(record.read_bytes(), folder.name)["rolled_back"] == "1"

    _seal(app / ".env", b"# edit after recovery\n")
    before = _state(app, backups)
    history = _trace(root)
    result = run(env, "--role", "relay", "--recover", "--yes")
    assert result.returncode == 1
    assert "the recovered retained app launch could not be verified" in result.stderr
    assert (backups / "pending").exists() and _state(app, backups) == before
    mutations = _mutations(_trace(root))
    assert mutations[-1] == ["start", identifier] and len(mutations) == 2
    assert _mutations(_trace(root)[len(history):]) == []
