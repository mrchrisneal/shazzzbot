import hashlib
import io
import json
import os
import socket
import sys
from contextlib import closing
from pathlib import Path

import pytest

from shazzzbot.helper import recovery_journal
from tests.setup_data_support import data_tree, mount
from tools import setup_detect, setup_legacy_launch, setup_transaction
from tools import setup_manage as manage
from tools.setup_files import write_safe

OWNER = "a" * 32
BOT = "shazzzbot"
PROXY = "shazzzbot-proxy"
CREATED = "2026-01-01T00:00:00.000000001Z"
FINISHED = "2026-01-01T00:00:01Z"
NETWORK = "b" * 64
IMAGE = "sha256:" + "c" * 64
PROXY_IMAGE = "sha256:" + "d" * 64
BOT_ID = "e" * 64
PROXY_ID = "f" * 64
REPLACEMENT = "1" * 64
PROXY_CONF = "docker-proxy/haproxy.cfg"
SOCKET_BIND = "/var/run/docker.sock"
CONFIG_BIND = "/usr/local/etc/haproxy/haproxy.cfg"


def _stdin(monkeypatch, raw):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))


def _socket(path):
    with closing(socket.socket(socket.AF_UNIX)) as sock:
        sock.bind(str(path))
    path.chmod(0o660)


@pytest.mark.parametrize(("case", "mode", "user", "groups", "reason"), [
    ("owner-live", 0o600, "owner", set(), ""),
    ("primary-backup", 0o640, "primary", set(), ""),
    ("supplemental", 0o640, "unknown", "group", ""),
    ("unknown-readable", 0o644, "unknown", set(), ""),
    ("unknown-denied", 0o604, "unknown", set(), "previous Docker proxy has no read access"),
    ("other-readable", 0o604, "other", set(), ""),
    ("owner-denied", 0o044, "owner", set(), "previous Docker proxy has no read access"),
    ("missing-before", 0o600, "owner", set(), "previous Docker proxy configuration is missing from the backup"),
    ("different-bind", 0o600, "owner", set(), "previous Docker proxy configuration bind differs"),
    ("relative-bind", 0o600, "owner", set(), "previous Docker proxy configuration bind differs"),
    ("parent-bind", 0o600, "owner", set(), "previous Docker proxy configuration bind differs"),
])
def test_proxy_rollback_access_uses_preimage_permissions_without_changing_them(
    tmp_path, monkeypatch, capsys, case, mode, user, groups, reason,
):
    app, helper, backup = (tmp_path / name for name in ("app", "helper", "backups"))
    for path in (app, helper, backup, app / "docker-proxy"):
        path.mkdir(mode=0o700)
    cfg = app / PROXY_CONF
    snapshot = setup_transaction.snapshot(app, helper, backup, 1)
    if case == "missing-before":
        setup_transaction.watch(snapshot, "app", PROXY_CONF)
    write_safe(cfg, b"proxy preimage\n")
    cfg.chmod(mode)
    if case == "primary-backup":
        setup_transaction.watch(snapshot, "app", PROXY_CONF)
        cfg.chmod(0o600)
    info = cfg.stat()
    foreign = info.st_uid + 1
    uid = info.st_uid if user == "owner" else foreign
    gid = info.st_gid if user == "primary" else info.st_gid + 1 if user == "other" else None
    groups = {info.st_gid} if groups == "group" else groups
    source = {"different-bind": tmp_path / "other", "relative-bind": Path(PROXY_CONF),
              "parent-bind": app / "wrong" / ".." / PROXY_CONF}.get(case, cfg)
    if case != "owner-live":
        monkeypatch.setenv("SHAZZZBOT_SETUP_DEBUG", "1")
    before = data_tree(app, backup)
    args = ["proxy-rollback-readable", str(app), str(snapshot), str(helper), str(source), str(uid),
            "" if gid is None else str(gid), *map(str, groups)]
    if reason:
        with pytest.raises(ValueError, match=reason):
            manage.manage(args)
    else:
        assert manage.manage(args) is None
    assert data_tree(app, backup) == before
    stderr = capsys.readouterr().err
    if case in {"primary-backup", "unknown-denied"}:
        assert f"preimage mode {mode:04o}" in stderr
        assert f"read access {'refused' if reason else 'granted'}" in stderr


class RecoveryFixture:
    def __init__(self, root, monkeypatch, *, method="docker-run", role="bot", proxy=True, unrecorded=False):
        self.app, self.helper, self.backups, self.work = (root / name for name in ("app", "helper", "backup", "work"))
        for path in (self.app, self.helper, self.backups, self.work, self.app / "data", self.app / "docker-proxy"):
            path.mkdir(mode=0o700)
        self.docker_socket = root / "sock"
        _socket(self.docker_socket)
        self.method, self.role = method, role
        self.project, self.slots = recovery_journal.launch_slots(role, method)
        self.images = ("" if unrecorded else IMAGE, PROXY_IMAGE if proxy else "")
        self.ref = "b" * 40 if method == "compose-build" else "v1.0.0"
        machine = root / "machine"
        write_safe(machine, b"b" * 32)
        monkeypatch.setenv("SHAZZZBOT_MACHINE_ID", str(machine))
        monkeypatch.setenv("SHAZZZBOT_INSTALL_ID", OWNER)
        monkeypatch.setenv("SHAZZZBOT_SETUP_DEBUG", "1")
        self.files = {".env": (f"HELPER_SOCKET_DIR={self.work / 'socket'}\nEMHTTP_DIR={self.app}\n"
                               "DOCKER_GID=10001\n").encode() if role == "bot" else b"RELAY_BIND=127.0.0.1\n"}
        if role == "bot":
            self.files["config.toml"] = b"config_format = 1\nguild_id = 1\noutputs = [{channel = 2}]\n"
        if proxy:
            self.files[PROXY_CONF] = b"proxy archive fixture\n"
        if self.project:
            yaml_name = "compose.relay.yaml" if role == "relay" and method == "compose-build" else "compose.yaml"
            yaml = "".join(f"  {slot}:\n    image: fixture:{slot}\n" for slot in self.slots)
            self.files[yaml_name] = ("services:\n" + yaml).encode()
        for name, content in self.files.items():
            write_safe(self.app / name, content)
        self.folder = setup_transaction.snapshot(self.app, self.helper, self.backups, 2, *self.images)
        write_safe(self.backups / "install-identity.json", json.dumps(
            {"format": 1, "host": "b" * 32, "app": str(self.app), "install_id": OWNER}).encode())
        manage.manage(["identity", str(self.app), role, method, self.ref])
        write_safe(self.app / ".setup-state", json.dumps(
            {"format": 1, "method": method, "role": role, "ref": self.ref}).encode())
        write_safe(self.backups / "pending", f"{self.folder}\n".encode())
        self.rows = []
        self.inspections = {}
        self.commands = []
        for index, slot in enumerate(self.slots):
            identifier = PROXY_ID if index else BOT_ID
            image = PROXY_IMAGE if index else IMAGE
            self.rows.append([slot, "exited", image, identifier, "-"])
            binds = ([mount(self.docker_socket, SOCKET_BIND), mount(self.app / PROXY_CONF, CONFIG_BIND, rw=False)]
                     if index else [mount(self.app / "data")])
            if index == 0 and role == "bot":
                binds.append(mount(self.app / "config.toml", "/config/config.toml", rw=False))
            labels = {"org.shazzzbot.install": OWNER}
            if self.project:
                labels.update({"com.docker.compose.project": self.project, "com.docker.compose.service": slot})
            self.inspections[identifier] = {"id": identifier, "name": f"/{slot}", "image": image, "created": CREATED,
                                            "state": "exited", "finished": FINISHED, "config": {
                                                "User": str(os.getuid()), "Labels": labels},
                                            "host": {"GroupAdd": []}, "mounts": binds}
        monkeypatch.setattr(setup_detect, "_run", self.docker)
        monkeypatch.setattr(setup_legacy_launch, "_run", self.docker)

    def docker(self, argv, **kwargs):
        self.commands.append(argv)
        assert argv[0] == "docker"
        target = argv[-1]
        if argv[1] == "inspect":
            return json.dumps(self.inspections[target]).encode()
        if argv[1:3] == ["image", "inspect"]:
            if kwargs.get("cap") == 256:
                return f"{target}|{OWNER}\n".encode()
            return json.dumps({"id": target, "config": {"Labels": {"org.shazzzbot.install": OWNER}}}).encode()
        assert argv[1:3] == ["network", "inspect"]
        row = {"id": NETWORK, "name": target, "labels": {"org.shazzzbot.install": OWNER}}
        if target == "bridge":
            row.update(driver="bridge", scope="local", options={"com.docker.network.bridge.default_bridge": "true"})
        return json.dumps(row).encode()

    def request(self, monkeypatch, step, expected="", approval="", destination="", slot="", *, raw=None, **changes):
        if raw is None:
            raw = ("\n".join(",".join(row) for row in self.rows) + "\n").encode()
        _stdin(monkeypatch, raw)
        return manage.legacy_app_plan(self.folder, self.app, self.helper, self.docker_socket, self.work,
                                      changes.get("old_bot", self.images[0]), self.images[1], step,
                                      expected, approval, str(destination), slot)

    def save(self, monkeypatch):
        digest, spec = self.request(monkeypatch, "check").split()
        approval = "yes|" + spec + "|" + ";".join(",".join(row) for row in self.rows)
        assert self.request(monkeypatch, "save", digest, approval) == ""
        return digest, approval

    def tree(self):
        return data_tree(self.app, self.helper, self.backups, self.work)


@pytest.fixture
def app_recovery(tmp_path, monkeypatch):
    return RecoveryFixture(tmp_path, monkeypatch)


@pytest.mark.parametrize(("fault", "reason"), [
    ("created-time", "invalid legacy snapshot time or slot inventory"),
    ("wrong-slot", "invalid legacy snapshot time or slot inventory"),
    ("replacement", "cannot verify the previous image or state for shazzzbot"),
    ("id", "cannot verify the previous image or state for shazzzbot"),
    ("image", "cannot verify the previous image or state for shazzzbot"),
    ("state", "cannot verify the previous image or state for shazzzbot"),
    ("owner", "cannot verify the previous container for shazzzbot"),
    ("new-container", "cannot verify the previous container for shazzzbot"),
    ("inspect-id", "cannot verify the previous container for shazzzbot"),
    ("name", "previous container does not belong to slot shazzzbot"),
    ("project", "previous container does not belong to slot shazzzbot"),
    ("missing-image", "previous image is unavailable or unowned for shazzzbot"),
    ("duplicate-bind", "duplicate mounts for shazzzbot"),
    ("wrong-bind", "previous /data bind differs from its install path"),
    ("writable-config", "previous /config/config.toml bind differs from its install path"),
    ("untrusted-data", "previous data path is not a trusted directory"),
    ("missing-file", "previous .env is missing"),
    ("proxy-user", "previous proxy user or groups are invalid"),
    ("proxy-group-type", "previous proxy user or groups are invalid"),
    ("proxy-group-limit", "previous proxy user or groups are invalid"),
    ("proxy-socket-mode", "previous proxy Docker socket bind is invalid"),
    ("proxy-socket-other", "previous proxy Docker socket bind differs from the selected socket"),
    ("proxy-socket-read", "previous proxy cannot use the selected Docker socket"),
    ("proxy-config-mode", "previous proxy configuration bind is invalid"),
])
def test_retained_app_proof_refuses_changed_container_or_backup(app_recovery, monkeypatch, fault, reason):
    fixture = app_recovery
    bot, proxy = fixture.inspections.values()
    if fault == "created-time":
        record = setup_transaction.manifest(fixture.folder)
        record["created_ns"] = 0
        setup_transaction.save(fixture.folder, record)
    elif fault in {"wrong-slot", "state", "image", "id", "replacement"}:
        index, value = {"wrong-slot": (0, "other"), "state": (1, "paused"), "image": (2, PROXY_IMAGE),
                        "id": (3, "-"), "replacement": (4, REPLACEMENT)}[fault]
        fixture.rows[0][index] = value
    elif fault == "owner":
        bot["config"]["Labels"]["org.shazzzbot.install"] = "other"
    elif fault == "new-container":
        bot["created"] = "2100-01-01T00:00:00Z"
    elif fault == "inspect-id":
        bot["id"] = PROXY_ID
    elif fault == "name":
        bot["name"] = "/other"
    elif fault == "project":
        bot["config"]["Labels"]["com.docker.compose.project"] = "other"
    elif fault == "missing-image":
        original = fixture.docker

        def docker(argv, **kwargs):
            if argv[1:3] == ["image", "inspect"]:
                return b"not-an-image"
            return original(argv, **kwargs)

        monkeypatch.setattr(setup_detect, "_run", docker)
    elif fault == "duplicate-bind":
        bot["mounts"].append(bot["mounts"][0])
    elif fault == "wrong-bind":
        bot["mounts"][0]["Source"] = str(fixture.app / "wrong")
    elif fault == "writable-config":
        bot["mounts"][1]["RW"] = True
    elif fault == "untrusted-data":
        store = fixture.app / "data"
        store.rmdir()
        store.write_bytes(b"not a directory")
    elif fault == "missing-file":
        (fixture.app / ".env").unlink()
        setup_transaction.watch(fixture.folder, "app", ".env")
    elif fault == "proxy-user":
        proxy["config"]["User"] = "root"
    elif fault == "proxy-group-type":
        proxy["host"]["GroupAdd"] = "10001"
    elif fault == "proxy-group-limit":
        proxy["config"]["User"] = "4294967295:0"
    elif fault == "proxy-socket-mode":
        proxy["mounts"][0]["RW"] = False
    elif fault == "proxy-socket-other":
        other = fixture.docker_socket.with_name("other")
        _socket(other)
        proxy["mounts"][0]["Source"] = str(other)
    elif fault == "proxy-socket-read":
        fixture.docker_socket.chmod(0o400)
    elif fault == "proxy-config-mode":
        proxy["mounts"][1]["RW"] = True
    before = fixture.tree()
    with pytest.raises(ValueError, match=reason):
        fixture.request(monkeypatch, "check")
    assert fixture.tree() == before


@pytest.mark.parametrize(("fault", "reason"), [
    ("journal-id", "The recovery journal image IDs differ from the backup"),
    ("oversize", "invalid retained app recovery request"),
    ("step", "invalid retained app recovery request"),
    ("unset-ref", "invalid retained app recovery request"),
    ("short-row", "invalid retained app slot evidence"),
    ("bad-replacement", "invalid retained app slot evidence"),
    ("save-running", "invalid previous launch inventory"),
    ("save-count", "invalid previous launch inventory"),
    ("change-after-save", "a retained app slot changed after approval"),
    ("change-digest", "the retained app launch or restore plan changed after approval"),
    ("nonmissing-stage", "only an empty approved slot can be staged"),
])
def test_legacy_plan_rejects_unapproved_request_without_writing(app_recovery, monkeypatch, fault, reason):
    fixture = app_recovery
    approval = digest = ""
    step = "check"
    args = {}
    if fault == "journal-id":
        args["old_bot"] = PROXY_IMAGE
    elif fault == "oversize":
        args["raw"] = b"x" * (recovery_journal.MAX + 1)
    elif fault == "step":
        step = "elsewhere"
    elif fault == "unset-ref":
        (fixture.app / ".setup-state").unlink()
    elif fault == "short-row":
        args["raw"] = b"shazzzbot,exited\n"
    elif fault == "bad-replacement":
        fixture.rows[0][4] = "bad"
    elif fault == "save-running":
        step = "save"
        for row in fixture.rows:
            row[1] = "running"
            fixture.inspections[row[3]]["state"] = "running"
        digest, spec = fixture.request(monkeypatch, "check").split()
        approval = "yes|" + spec + "|" + ";".join(",".join(row) for row in fixture.rows)
    else:
        digest, approval = fixture.save(monkeypatch)
        step = "stage" if fault == "nonmissing-stage" else "verify"
        if fault == "save-count":
            fixture.rows.pop()
        elif fault == "change-after-save":
            fixture.rows[0][3] = REPLACEMENT
        elif fault == "change-digest":
            fixture.inspections[BOT_ID]["created"] = "2026-01-01T00:00:00.000000002Z"
    before = fixture.tree()
    with pytest.raises(ValueError, match=reason):
        fixture.request(monkeypatch, step, digest, approval, **args)
    assert fixture.tree() == before


@pytest.mark.parametrize("new_state", ["exited", "running"])
def test_retained_plan_dispatch_saves_scoped_plan_and_accepts_approved_start(
    app_recovery, monkeypatch, capsys, new_state,
):
    fixture = app_recovery
    if new_state == "exited":
        monkeypatch.setenv("SHAZZZBOT_SETUP_DEBUG", "0")
    args = ["legacy-app-plan", str(fixture.folder), str(fixture.app), str(fixture.helper), str(fixture.backups),
            str(fixture.docker_socket), str(fixture.work), *fixture.images]
    wrong = [*args]
    wrong[4] = str(fixture.app)
    before = fixture.tree()
    with pytest.raises(ValueError, match="^backup is outside its recorded recovery root$"):
        manage.manage([*wrong, "check"])
    assert fixture.tree() == before
    raw = ("\n".join(",".join(row) for row in fixture.rows) + "\n").encode()
    _stdin(monkeypatch, raw)
    manage.manage([*args, "check"])
    digest, spec = capsys.readouterr().out.split()
    assert fixture.tree() == before
    approval = "yes|" + spec + "|" + ";".join(",".join(row) for row in fixture.rows)
    _stdin(monkeypatch, raw)
    manage.manage([*args, "save", digest, approval])
    assert capsys.readouterr().out == ""
    assert setup_transaction.read_restore_plan(fixture.folder, "app", digest)["files"] == {}
    fixture.rows[-1][1] = new_state
    fixture.inspections[PROXY_ID]["state"] = new_state
    assert fixture.request(monkeypatch, "verify", f"done:{digest}", approval) == ""


@pytest.mark.parametrize("case", ["left-absent", "left-stopped", "changed-after-approval", "unproven-stop"])
def test_unrecorded_compose_slot_can_only_be_left_alone(tmp_path, monkeypatch, case):
    fixture = RecoveryFixture(tmp_path, monkeypatch, method="compose-image", unrecorded=True)
    if case == "left-absent":
        fixture.rows[0][1:] = ["absent", "", "-", "-"]
    elif case == "unproven-stop":
        fixture.inspections[BOT_ID]["finished"] = "0001-01-01T00:00:00Z"
        before = fixture.tree()
        with pytest.raises(ValueError, match="Cannot verify that the previous shazzzbot container was stopped"):
            fixture.request(monkeypatch, "check")
        assert fixture.tree() == before
        return
    digest, approval = fixture.save(monkeypatch)
    before = fixture.tree()
    if case == "changed-after-approval":
        fixture.rows[0][1] = "running"
        with pytest.raises(ValueError, match="The previous shazzzbot container changed after approval"):
            fixture.request(monkeypatch, "verify", digest, approval)
    else:
        assert fixture.request(monkeypatch, "verify", digest, approval) == ""
        assert any("FinishedAt" in call[-2] for call in fixture.commands if call[1] == "inspect") is (
            case == "left-stopped")
    assert fixture.tree() == before


def _replacement(fixture, slot, spec, state):
    index = fixture.slots.index(slot)
    fixture.rows[index][1], fixture.rows[index][4] = state, REPLACEMENT
    bind_rows = [mount(source, target, not readonly, kind) for kind, source, target, readonly in spec["mounts"]]
    info = {"id": REPLACEMENT, "name": f"/{slot}", "image": spec["image"], "state": state,
            "created": "2100-01-01T00:00:00Z", "config": {**spec["settings"], "Labels": spec["labels"],
            "Env": [f"{key}={value}" for key, value in spec["env"].items()]},
            "mounts": bind_rows, "networks": {spec["network"]: {"NetworkID": "", "Aliases": []}},
            "host": {"NetworkMode": spec["network"], "ReadonlyRootfs": True, "CapDrop": ["ALL"],
                     "SecurityOpt": [setup_legacy_launch.SECURITY], "Memory": spec["memory"],
                     "PidsLimit": spec["pids"], "Tmpfs": {"/tmp": ""},
                     "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
                     "LogConfig": {"Type": "json-file", "Config": setup_legacy_launch.LOG_OPTIONS},
                     "GroupAdd": spec["groups"]}}
    fixture.inspections[REPLACEMENT] = info
    return info


@pytest.mark.parametrize("case", ["bot-missing", "proxy-missing", "untrusted-staging", "recorded-id", "verify-empty",
                                  "image-drift", "wrong-state", "wrong-name", "network-changed",
                                  "replacement-verified", "wrong-approved-row"])
def test_missing_app_plan_binds_private_staging_and_rechecks_replacement(tmp_path, monkeypatch, case):
    fixture = RecoveryFixture(tmp_path, monkeypatch)
    index = 1 if case == "proxy-missing" else 0
    slot = fixture.rows[index][0]
    fixture.rows[index][1:] = ["absent", fixture.images[index], "-", "-"]
    digest, approval = fixture.save(monkeypatch)
    stage = fixture.work / "legacy-app.staged"
    stage.mkdir(mode=0o700)
    before = fixture.tree()
    if case == "untrusted-staging":
        with pytest.raises(ValueError, match="^untrusted legacy launch staging path$"):
            fixture.request(monkeypatch, "stage", digest, approval, tmp_path, slot)
        assert fixture.tree() == before
        return
    if case == "wrong-approved-row":
        fixture.rows[index][2] = PROXY_IMAGE
        with pytest.raises(ValueError, match="^a retained app slot changed after approval$"):
            fixture.request(monkeypatch, "verify", digest, approval)
        assert fixture.tree() == before
        return
    if case == "verify-empty":
        assert fixture.request(monkeypatch, "verify", digest, approval) == ""
        assert fixture.tree() == before
        return
    if case != "recorded-id":
        assert fixture.request(monkeypatch, "stage", digest, approval, stage, slot) == ""
        argv = (stage / f"argv.{slot}").read_bytes().split(b"\0")[:-1]
        assert argv[-1] == fixture.images[index].encode()
        assert argv[argv.index(b"--env-file") + 1] == os.fsencode(stage / "docker.env")
        assert (stage / "socket-group").exists() is (index == 0)
        if case in {"bot-missing", "proxy-missing"}:
            return
    launch = setup_legacy_launch.desired_launch(
        fixture.app, fixture.docker_socket, fixture.work, stage, "docker-run", "", OWNER,
        fixture.folder.name, dict(zip(fixture.slots, fixture.images, strict=True)), [slot], network_id=NETWORK,
    ) if case != "recorded-id" else {}
    if case == "recorded-id":
        original = setup_transaction.read_restore_plan(fixture.folder, "app", digest)
        original["legacy_network"] = "broken"
        payload = setup_transaction._canonical(original)
        setup_transaction.write_restore_plan(fixture.folder, "app", payload)
        with pytest.raises(ValueError, match="^invalid approved Docker network ID$"):
            fixture.request(monkeypatch, "verify", setup_transaction.digest(payload), approval)
        return
    spec = launch[slot]
    info = _replacement(fixture, slot, spec, "created")
    if case == "image-drift":
        info["id"] = BOT_ID
    elif case == "wrong-state":
        info["state"] = "exited"
    elif case == "wrong-name":
        info["name"] = "/other"
    elif case == "network-changed":
        approval = approval.replace(f"{slot},absent,{IMAGE},-,-", f"{slot},absent,{IMAGE},-,{REPLACEMENT}")
        info["state"] = fixture.rows[index][1] = "running"
    before = fixture.tree()
    if case in {"network-changed", "replacement-verified"}:
        result = fixture.request(monkeypatch, "verify", digest, approval)
        assert result == (REPLACEMENT if case == "network-changed" else "")
    else:
        with pytest.raises(ValueError, match=f"^replacement container state or identity differs for {slot}$"):
            fixture.request(monkeypatch, "verify", digest, approval)
    assert fixture.tree() == before


def test_legacy_helper_dispatch_checks_marker_binding_before_recovery(app_recovery, monkeypatch, capsys):
    from tools import setup_helper_transaction

    fixture = app_recovery
    calls = []

    def recovery(folder, app, home, scope, step):
        calls.append((folder, app, home, scope, step))
        return "proof reviewed"

    monkeypatch.setattr(setup_helper_transaction, "legacy_helper_recovery", recovery)
    args = ["legacy-helper-recovery", str(fixture.folder), str(fixture.app), str(fixture.helper),
            str(fixture.backups), OWNER, "check"]
    before = fixture.tree()
    for index, value in ((1, str(fixture.backups / "bad")), (4, str(fixture.app)), (5, "b" * 32)):
        bad = args.copy()
        bad[index] = value
        with pytest.raises(ValueError, match="^backup is outside its recorded recovery root$"):
            manage.manage(bad)
    assert calls == []
    manage.manage(args)
    assert calls == [(fixture.folder, fixture.app, fixture.helper, "helper", "check")]
    assert capsys.readouterr().out == "proof reviewed\n"
    assert fixture.tree() == before


def test_launch_save_retries_with_same_bytes_without_replacing_record(tmp_path, monkeypatch, capsys):
    from tests.setup_data_support import TXN, values
    from tools import setup_journal

    state = values(method="docker-run", backup_root=str(tmp_path), st_ref="v1.0.0", old_bot_image=IMAGE)
    context = {key: state[key] for key in setup_journal.LAUNCH_CONTEXT}
    context.update(project="", compose_file="")
    path = tmp_path / f"launch.{TXN}.json"
    args = ["launch-save", str(path), TXN, *(f"{key}={value}" for key, value in context.items())]
    rows = f"service {BOT} {BOT_ID} {IMAGE} exited\nservice {PROXY} absent\n"
    for attempt in range(2):
        monkeypatch.setattr(sys, "stdin", io.StringIO(rows))
        manage.manage(args)
        assert capsys.readouterr().out == hashlib.sha256(path.read_bytes()).hexdigest() + "\n"
        if attempt == 0:
            before = data_tree(tmp_path)
        else:
            assert data_tree(tmp_path) == before


@pytest.mark.parametrize("method", ["compose-image", "compose-build"])
def test_missing_compose_relay_stages_only_approved_yaml_and_rechecks_owned_network(tmp_path, monkeypatch, method):
    fixture = RecoveryFixture(tmp_path, monkeypatch, method=method, role="relay", proxy=False)
    slot, = fixture.slots
    fixture.rows[0][1:] = ["absent", IMAGE, "-", "-"]
    compose_file = "compose.relay.yaml" if method == "compose-build" else "compose.yaml"
    fallback = fixture.docker
    commands = []

    def docker(args, **kwargs):
        if args[0] != "env":
            return fallback(args, **kwargs)
        source = Path(args[args.index("-f") + 1])
        assert (source.parent / compose_file).read_bytes() == fixture.files[compose_file]
        assert f"    image: {IMAGE}\n" in source.read_text()
        commands.append(source)
        service = setup_legacy_launch._service(fixture.app, fixture.docker_socket, fixture.work,
                                               {"RELAY_BIND": "127.0.0.1"}, "shazzzbot-relay", IMAGE)
        service.update(labels={setup_legacy_launch.OWNER: OWNER}, networks={"default": None})
        return json.dumps({"name": fixture.project, "services": {slot: service},
                           "networks": {"default": {"name": f"{fixture.project}_default",
                                                    "labels": {setup_legacy_launch.OWNER: OWNER}}}}).encode()

    monkeypatch.setattr(setup_legacy_launch, "_run", docker)
    digest, approval = fixture.save(monkeypatch)
    stage = fixture.work / "legacy-app.compose"
    stage.mkdir(mode=0o700)
    assert fixture.request(monkeypatch, "stage", digest, approval, stage, slot) == ""
    assert commands[-1] == stage / "legacy-compose.yaml"
    assert sorted(path.name for path in stage.iterdir()) == [".env", compose_file, "legacy-compose.yaml"]
    staged = json.loads(commands[-1].read_bytes())
    assert staged["networks"]["default"] == {"external": True, "name": f"{fixture.project}_default"}
    assert staged["services"][slot]["image"] == IMAGE
    assert fixture.commands[-1][-1] == f"{fixture.project}_default"


def test_missing_launch_check_rejects_image_evidence_other_than_recorded_value(app_recovery, monkeypatch):
    fixture = app_recovery
    fixture.rows[0][1:] = ["absent", PROXY_IMAGE, "-", "-"]
    before = fixture.tree()
    with pytest.raises(ValueError, match="^previous image differs for missing slot shazzzbot$"):
        fixture.request(monkeypatch, "check")
    assert fixture.tree() == before


def test_retained_relay_needs_only_its_data_bind(tmp_path, monkeypatch):
    fixture = RecoveryFixture(tmp_path, monkeypatch, role="relay", proxy=False)
    digest, approval = fixture.save(monkeypatch)
    assert fixture.request(monkeypatch, "verify", digest, approval) == ""


def test_staging_second_missing_slot_refuses_a_running_replacement_with_changed_network(tmp_path, monkeypatch):
    fixture = RecoveryFixture(tmp_path, monkeypatch)
    for row, image in zip(fixture.rows, fixture.images, strict=True):
        row[1:] = ["absent", image, "-", "-"]
    digest, approval = fixture.save(monkeypatch)
    stage = fixture.work / "legacy-app.first"
    stage.mkdir(mode=0o700)
    assert fixture.request(monkeypatch, "stage", digest, approval, stage, BOT) == ""
    spec = setup_legacy_launch.desired_launch(
        fixture.app, fixture.docker_socket, fixture.work, stage, fixture.method, "", OWNER,
        fixture.folder.name, dict(zip(fixture.slots, fixture.images, strict=True)), [BOT], network_id=NETWORK,
    )[BOT]
    _replacement(fixture, BOT, spec, "running")
    approval = approval.replace(f"{BOT},absent,{IMAGE},-,-", f"{BOT},absent,{IMAGE},-,{REPLACEMENT}")
    stage = fixture.work / "legacy-app.second"
    stage.mkdir(mode=0o700)
    before = data_tree(fixture.app, fixture.backups)
    with pytest.raises(ValueError, match="^replacement Docker network differs from the approved network$"):
        fixture.request(monkeypatch, "stage", digest, approval, stage, PROXY)
    assert data_tree(fixture.app, fixture.backups) == before
