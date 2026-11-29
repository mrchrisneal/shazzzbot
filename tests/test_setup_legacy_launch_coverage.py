import json

import pytest

from tools import setup_legacy_launch as launch
from tools.setup_files import write_safe

OWNER = "a" * 32
NETWORK = "b" * 64
IMAGE = "sha256:" + "c" * 64
TXN = "20261125-120000.0123456789ab"
PROJECT = "shazzzbot"
PROXY = "docker-proxy"
BOTTOM = 1_767_225_600_000_000_000


@pytest.mark.parametrize(("value", "expected"), [
    ("2026-01-01T00:00:00Z", BOTTOM),
    ("2026-01-01T00:00:00.000000001Z", BOTTOM + 1),
    ("2026-01-01", None),
])
def test_container_creation_time_preserves_nanoseconds(value, expected):
    if expected is None:
        with pytest.raises(ValueError, match="^invalid previous container creation time$"):
            launch.container_timestamp(value)
    else:
        assert launch.container_timestamp(value) == expected


@pytest.mark.parametrize(("state", "created", "finished", "label", "error"), [
    ("created", BOTTOM, None, "", ""),
    ("exited", BOTTOM, "2026-01-01T00:00:00.000000001Z", "", ""),
    ("created", BOTTOM, None, launch.CANDIDATE, "the container has a transaction or rollback label"),
    ("created", BOTTOM, None, launch.ROLLBACK, "the container has a transaction or rollback label"),
    ("created", 0, None, "", "Docker did not record a creation time"),
    ("exited", BOTTOM, None, "", "Docker did not record a finish time"),
    ("exited", BOTTOM, "0001-01-01T00:00:00Z", "", "Docker did not record a finish time"),
    ("exited", BOTTOM, "bad", "", "Docker recorded an invalid finish time"),
    ("exited", BOTTOM + 2, "2026-01-01T00:00:00.000000001Z", "",
     "Docker finish time is outside the creation-to-backup interval"),
    ("exited", BOTTOM, "2026-01-01T00:00:01Z", "", "Docker finish time is outside the creation-to-backup interval"),
])
def test_stopped_evidence_checks_labels_and_finish_interval(state, created, finished, label, error):
    info = {"config": {"Labels": {label: "fixture"} if label else {}}, "finished": finished}
    if error:
        with pytest.raises(ValueError, match=f"^{error}$"):
            launch.check_stopped_evidence(info, state, created, BOTTOM + 1_000_000_000)
    else:
        assert launch.check_stopped_evidence(info, state, created, BOTTOM + 1_000_000_000) is None


@pytest.mark.parametrize(("identifier", "value", "owner", "error", "reason"), [
    ("old:tag", {}, None, ValueError, "the backup has no recorded image ID"),
    (IMAGE, b"garbled", None, ValueError, "Missing recorded image"),
    (IMAGE, [], None, TypeError, "invalid Docker launch evidence"),
    (IMAGE, {"id": "other", "config": {}}, None, ValueError, "cannot verify the recorded image settings"),
    (IMAGE, {"id": IMAGE}, None, ValueError, "cannot verify the recorded image settings"),
    (IMAGE, {"id": IMAGE, "config": {"Volumes": {"/data": {}}}}, None, ValueError,
     "cannot verify the recorded image settings"),
    (IMAGE, {"id": IMAGE, "config": {"Labels": {launch.OWNER: "foreign"}}}, OWNER, ValueError,
     "the recorded build image for app is not owned by this installation"),
    (IMAGE, {"id": IMAGE, "config": {"Labels": {launch.OWNER: OWNER}}}, OWNER, None, ""),
])
def test_local_image_validates_exact_identity_and_build_owner(monkeypatch, identifier, value, owner, error, reason):
    def inspect(args):
        assert args[:4] == ["docker", "image", "inspect", "--format"] and args[-1] == IMAGE
        return value if isinstance(value, bytes) else json.dumps(value).encode()

    monkeypatch.setattr(launch, "_run", inspect)
    if error is not None:
        with pytest.raises(error, match=reason):
            launch.local_image(identifier, "app", owner)
    else:
        assert launch.local_image(identifier, "app", owner) == value["config"]


@pytest.mark.parametrize(("name", "owner", "delta", "reason"), [
    ("shazzzbot", OWNER, {}, ""),
    ("shazzzbot", OWNER, {"name": "other"}, "is unavailable or belongs to another installation"),
    ("shazzzbot", OWNER, {"id": True}, "is unavailable or belongs to another installation"),
    ("shazzzbot", OWNER, {"id": "junk"}, "is unavailable or belongs to another installation"),
    ("shazzzbot", OWNER, {"labels": None}, "is unavailable or belongs to another installation"),
    ("bridge", None, {}, ""),
    ("other", None, {}, "is not the built-in bridge"),
    ("bridge", None, {"driver": "overlay"}, "is not the built-in bridge"),
    ("bridge", None, {"scope": "swarm"}, "is not the built-in bridge"),
    ("bridge", None, {"options": {}}, "is not the built-in bridge"),
])
def test_network_verifies_identity_and_builtin_bridge(monkeypatch, name, owner, delta, reason):
    row = {"name": name, "id": NETWORK, "labels": {launch.OWNER: OWNER}, "driver": "bridge", "scope": "local",
           "options": {"com.docker.network.bridge.default_bridge": "true"}, **delta}
    monkeypatch.setattr(launch, "_run", lambda _args: json.dumps(row).encode())
    if reason:
        with pytest.raises(ValueError, match=reason + "$"):
            launch._network(name, owner)
    else:
        assert launch._network(name, owner) == NETWORK


@pytest.mark.parametrize(("values", "error"), [
    ({"A": "a"}, ValueError), ([1], TypeError), (["A"], ValueError), (["A=x", "A=y"], ValueError),
    (["9=x"], ValueError), (None, None), (["A=x=y"], None),
])
def test_docker_environment_requires_unique_name_value_pairs(values, error):
    if error:
        with pytest.raises(error, match="^invalid Docker launch environment$"):
            launch._env_map(values)
    else:
        assert launch._env_map(values) == ({"A": "x=y"} if values else {})


@pytest.fixture
def compose_launch(tmp_path):
    app, stage, work = (tmp_path / name for name in ("app", "stage", "work"))
    for root in (app, stage, work, app / "data", work / "socket"):
        root.mkdir(mode=0o700)
    write_safe(stage / ".env", f"HELPER_SOCKET_DIR={work / 'socket'}\n".encode())
    base = (b"services:\n  shazzzbot:\n    image: old\n    env_file: .env\n"
            b"  docker-proxy:\n    image: old\n")
    write_safe(stage / "compose.yaml", base)
    env = {"HELPER_SOCKET_DIR": str(work / "socket")}
    service = launch._service(app, app / "sock", work, env, "shazzzbot", IMAGE)
    service.update(labels={launch.OWNER: OWNER}, networks={"default": None})
    proxy = launch._service(app, app / "sock", work, env, "shazzzbot-proxy", IMAGE)
    proxy.update(labels={launch.OWNER: OWNER}, networks={"default": {}})
    doc = {"name": PROJECT, "services": {"shazzzbot": service, PROXY: proxy},
           "networks": {"default": {"name": f"{PROJECT}_default", "labels": {launch.OWNER: OWNER}}}}
    return app, stage, work, base, doc


@pytest.mark.parametrize(("fault", "reason"), [
    ("references", "the previous Compose file contains unsupported references"),
    ("escape", "the previous Compose file contains unsupported references"),
    ("environment", "the previous Compose file uses an unsupported environment file"),
    ("build", "the previous Compose file uses an unsupported build context"),
    ("invalid-json", "cannot verify the saved Compose configuration"),
    ("not-object", "the previous Compose project contains unsupported settings"),
    ("extra-key", "the previous Compose project contains unsupported settings"),
    ("name", "the previous Compose project contains unsupported settings"),
    ("slots", "the previous Compose project contains unsupported settings"),
    ("networks", "the previous Compose project contains unsupported settings"),
    ("logging", "the previous Compose file uses unsupported logging settings"),
    ("network-key", "the previous Compose network is not bound to this installation"),
    ("network-ipam", "the previous Compose network is not bound to this installation"),
    ("network-label", "the previous Compose network is not bound to this installation"),
    ("service-key", "unsupported previous Compose settings for shazzzbot"),
    ("image", "unsupported previous Compose settings for shazzzbot"),
    ("label", "unsupported previous Compose settings for shazzzbot"),
    ("service-network", "unsupported previous Compose settings for shazzzbot"),
    ("service-network-options", "unsupported previous Compose settings for shazzzbot"),
    ("dependencies", "unsupported previous Compose dependencies for shazzzbot"),
    ("volume-extra", "the previous Compose file uses an unsupported bind"),
    ("volume-type", "the previous Compose file uses an unsupported bind"),
    ("volume-bind", "the previous Compose file uses an unsupported bind"),
    ("omit-proxy", ""),
    ("keep-proxy", ""),
])
def test_saved_compose_launch_filters_settings_and_rewrites_private_copy(compose_launch, monkeypatch, fault, reason):
    app, stage, _, base, doc = compose_launch
    socket = app / "sock"
    service = doc["services"]["shazzzbot"]
    network = doc["networks"]["default"]
    extras = {"references": b"    extends: other\n", "escape": b"    command: \\x42\n",
              "environment": b"    env_file: another\n", "build": b"    build: /elsewhere\n"}
    if fault in extras:
        base += extras[fault]
        write_safe(stage / "compose.yaml", base)
    if fault == "extra-key":
        doc["secrets"] = {}
    elif fault == "name":
        doc["name"] = "other"
    elif fault == "slots":
        doc["services"].pop(PROXY)
    elif fault == "networks":
        doc["networks"]["extra"] = {}
    elif fault == "logging":
        doc["x-logging"] = {"driver": "other"}
    elif fault == "network-key":
        network["external"] = True
    elif fault == "network-ipam":
        network["ipam"] = {"driver": "other"}
    elif fault == "network-label":
        network["labels"] = {}
    elif fault == "service-key":
        service["privileged"] = True
    elif fault == "image":
        service["image"] = "other"
    elif fault == "label":
        service["labels"] = {}
    elif fault == "service-network":
        service["networks"]["extra"] = {}
    elif fault == "service-network-options":
        service["networks"]["default"] = {"aliases": ["other"]}
    elif fault.startswith("volume-"):
        service["volumes"][0].update({
            "volume-extra": {"consistency": "other"}, "volume-type": {"type": "volume"},
            "volume-bind": {"bind": {"propagation": "shared"}},
        }[fault])
    omitted = fault in {"dependencies", "omit-proxy"}
    if omitted:
        service["depends_on"] = [PROXY] if fault == "dependencies" else {PROXY: {"condition": "service_started"}}
    images = {"shazzzbot": IMAGE, PROXY: "" if omitted else IMAGE}

    def docker(args):
        assert args[-3:] == ["config", "--format", "json"]
        assert f"env_file: {json.dumps(str(stage / '.env'))}" in (stage / "legacy-compose.yaml").read_text()
        if fault == "invalid-json":
            return b"["
        return json.dumps([] if fault == "not-object" else doc).encode()

    monkeypatch.setattr(launch, "_run", docker)
    args = app, socket, stage, PROJECT, OWNER, TXN, images, "compose.yaml"
    if reason:
        with pytest.raises(ValueError, match=f"^{reason}$"):
            launch._compose(*args)
    else:
        spec = launch._compose(*args)
        staged = json.loads((stage / "legacy-compose.yaml").read_bytes())
        assert staged["networks"] == {"default": {"name": f"{PROJECT}_default", "external": True}}
        assert set(spec["services"]) == ({"shazzzbot"} if omitted else {"shazzzbot", PROXY})
        assert spec["services"]["shazzzbot"]["labels"][launch.ROLLBACK] == TXN
        if omitted:
            assert spec["services"]["shazzzbot"]["depends_on"] == {}
    assert (stage / "compose.yaml").read_bytes() == base


@pytest.mark.parametrize(("case", "reason"), [
    ("network-name", "the previous Compose network name differs from the released project"),
    ("entrypoint", "the previous launch does not match the released security settings"),
    ("security", "the previous launch does not match the released security settings"),
    ("memory", "the previous launch does not match the released resource limits"),
    ("pids", "the previous launch does not match the released resource limits"),
    ("logging", "the previous launch does not match the released resource limits"),
    ("config-bind", "previous bind paths differ from the installation for shazzzbot"),
    ("writable", "a previous host bind is not a trusted read-only path"),
    ("wrong-proc", "a previous host bind directory is unavailable"),
    ("wrong-sys", "a previous host bind directory is unavailable"),
    ("missing-emhttp", "a previous host bind directory is unavailable"),
    ("wrong-helper", "previous helper socket does not match the private work directory"),
    ("port", "the previous published ports cannot be verified for shazzzbot"),
    ("relay-no-ports", "the previous published ports cannot be verified for relay"),
    ("relay-bad-host", "the previous relay bind address is invalid"),
    ("candidate", "the recorded image has a transaction label"),
    ("proxy-uid", "the previous proxy does not use the released UID"),
    ("proxy-env", "the previous launch does not match the released role or groups"),
    ("role", "the previous launch does not match the released role or groups"),
    ("group", "the previous launch does not match the released role or groups"),
    ("env-name", "invalid previous container environment"),
    ("env-type", "invalid previous container environment"),
    ("env-newline", "invalid previous container environment"),
    ("data-symlink", "previous data path is not a trusted directory"),
    ("bot", ""),
    ("proxy", ""),
])
def test_desired_launch_requires_released_security_and_verified_resources(compose_launch, monkeypatch, case, reason):
    app, stage, work, _, doc = compose_launch
    socket = app / "sock"
    service = doc["services"]["shazzzbot"]
    service["volumes"][3]["source"] = str(app)
    proxy = case.startswith("proxy")
    slot = PROXY if proxy else "shazzzbot"
    environment = service["environment"]
    labels = {}
    changes = {
        "entrypoint": {"entrypoint": ["other"]}, "security": {"read_only": False}, "memory": {"mem_limit": 0},
        "pids": {"pids_limit": 0}, "logging": {"logging": {}}, "group": {"group_add": ["01"]},
        "port": {"ports": [{"host_ip": "::1", "published": "8443", "target": 8443}]},
    }
    service.update(changes.get(case, {}))
    if case == "network-name":
        doc["networks"]["default"]["name"] = "other"
    elif case == "config-bind":
        del service["volumes"][4]
    elif case in {"writable", "wrong-proc", "wrong-sys", "missing-emhttp", "wrong-helper"}:
        index, fields = {
            "writable": (2, {"read_only": False}),
            "wrong-proc": (1, {"source": str(app)}), "wrong-sys": (2, {"source": str(app)}),
            "missing-emhttp": (3, {"source": str(app / "missing")}), "wrong-helper": (5, {"source": str(work)}),
        }[case]
        service["volumes"][index].update(fields)
    elif case == "candidate":
        labels[launch.CANDIDATE] = TXN
    elif case == "proxy-uid":
        doc["services"][PROXY]["user"] = "10001"
    elif case == "proxy-env":
        doc["services"][PROXY]["environment"] = {"SETTING": "on"}
    elif case == "role":
        environment["SHAZZZBOT_ROLE"] = "relay"
    elif case in {"env-name", "env-type", "env-newline"}:
        key, value = {"env-name": ("bad-name", "x"), "env-type": ("A", 1), "env-newline": ("A", "x\ny")}[case]
        environment[key] = value
    elif case == "data-symlink":
        (app / "data").rmdir()
        (app / "data").symlink_to(stage)
    images = {"shazzzbot": IMAGE, PROXY: IMAGE}
    project = PROJECT
    method = "compose-image"
    if case == "relay-no-ports":
        slot, project = "relay", "shazzzbot_relay"
        images = {slot: IMAGE}
        write_safe(stage / "compose.yaml", b"services:\n  relay:\n    image: old\n")
        service = launch._service(app, socket, work, {}, "shazzzbot-relay", IMAGE)
        service.pop("ports")
        service.update(labels={launch.OWNER: OWNER}, networks={"default": None})
        doc = {"name": project, "services": {slot: service},
               "networks": {"default": {"name": f"{project}_default", "labels": {launch.OWNER: OWNER}}}}
    elif case == "relay-bad-host":
        slot, project, method = "shazzzbot-relay", "", "docker-run"
        images = {slot: IMAGE}
        write_safe(stage / ".env", b"RELAY_BIND=bad-host\n")
    monkeypatch.setattr(launch, "_run", lambda args: json.dumps(doc if args[0] == "env" else {
        "id": IMAGE, "config": {"Labels": labels, "Env": ["A=from-image"]},
    }).encode())
    args = app, socket, work, stage, method, project, OWNER, TXN, images, [slot]
    if reason:
        with pytest.raises(ValueError, match=f"^{reason}$"):
            launch.desired_launch(*args, network_id=NETWORK)
    else:
        spec = launch.desired_launch(*args, network_id=NETWORK)[slot]
        assert spec["network_id"] == NETWORK and spec["labels"][launch.OWNER] == OWNER
        assert spec["env"]["A"] == "from-image"
        assert (spec["data"] is None) is proxy


@pytest.mark.parametrize("case", ["proxy", "bot", "relay", "unsafe-bind"])
def test_docker_create_uses_argv_without_exposing_env_values(tmp_path, case):
    slot = {"proxy": "shazzzbot-proxy", "relay": "shazzzbot-relay"}.get(case, "shazzzbot")
    spec = {"network": "bridge" if case == "relay" else "shazzzbot", "memory": 128, "pids": 64,
            "logging": {"driver": "json-file", "options": launch.LOG_OPTIONS},
            "labels": {launch.OWNER: OWNER, launch.ROLLBACK: TXN}, "groups": ["10001"] if case == "bot" else [],
            "mounts": [("bind", "/with,comma" if case == "unsafe-bind" else "/safe", "/data", case != "proxy")],
            "ports": [("127.0.0.1", "8443", 8443, "tcp")] if case == "relay" else [],
            "env": {"SETTING": "fixture value"}, "image": IMAGE}
    if case == "unsafe-bind":
        with pytest.raises(ValueError, match="^the previous mount path cannot be passed to Docker$"):
            launch.docker_create_args(tmp_path, slot, spec)
        assert not list(tmp_path.iterdir())
        return
    args = launch.docker_create_args(tmp_path, slot, spec)
    assert args[-3:] == ["--env-file", str(tmp_path / "docker.env"), IMAGE]
    assert "fixture value" not in args and (tmp_path / "docker.env").read_bytes() == b"SETTING=fixture value\n"
    assert ("--network-alias" in args) is (case == "proxy")
    assert ("--group-add" in args) is (case == "bot")
    if case == "relay":
        assert args[args.index("--publish") + 1] == "127.0.0.1:8443:8443/tcp"


@pytest.mark.parametrize(("group", "allowed"), [("0", True), ("4294967294", True), ("4294967295", False),
                                               ("-1", False), ("01", False)])
def test_legacy_group_is_an_unsigned_canonical_docker_gid(group, allowed):
    assert launch._gid(group) is allowed


def _replacement(app, project, slot):
    proxy = slot == "shazzzbot-proxy"
    name = f"/{project}-{slot}-1" if project else f"/{slot}"
    network = f"{project}_default" if project else "shazzzbot"
    expected = {launch.OWNER: OWNER, launch.ROLLBACK: TXN}
    labels = {**expected, "com.docker.compose.project": project, "com.docker.compose.service": slot} if project else {
        **expected,
    }
    aliases = [slot, name[1:]] if project else ["docker-proxy"] if proxy else []
    data = [("bind", str(app / "data"), "/data", False)]
    spec = {"image": IMAGE, "settings": {"User": "0"}, "labels": expected, "mounts": data, "ports": [],
            "groups": ["10001"] if not proxy else [], "env": {"A": "b"}, "network": network, "network_id": NETWORK,
            "memory": 128, "pids": 64, "logging": {"driver": "json-file", "options": launch.LOG_OPTIONS}}
    info = {
        "config": {"Labels": labels, "User": "0", "Env": ["A=b"]},
        "host": {"NetworkMode": network, "ReadonlyRootfs": True, "CapDrop": ["ALL"],
                 "SecurityOpt": [launch.SECURITY], "Memory": 128, "PidsLimit": 64, "Tmpfs": {"/tmp": ""},
                 "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
                 "LogConfig": {"Type": "json-file", "Config": launch.LOG_OPTIONS}, "GroupAdd": spec["groups"]},
        "mounts": [{"Type": "bind", "Source": data[0][1], "Destination": "/data", "RW": True}],
        "name": name, "image": IMAGE, "state": "created",
        "networks": {network: {"Aliases": aliases, "NetworkID": NETWORK}},
    }
    return spec, info


@pytest.mark.parametrize(("case", "reason"), [
    ("docker-run", ""),
    ("compose", ""),
    ("exited", ""),
    ("wrong-image", "replacement identity differs"),
    ("foreign-owner", "replacement identity differs"),
    ("wrong-service", "replacement identity differs"),
    ("extra-compose-label", "replacement identity differs"),
    ("tty", "replacement environment or image settings differ"),
    ("env", "replacement environment or image settings differ"),
    ("propagation", "replacement binds or published ports differ"),
    ("extra-tmpfs", "replacement binds or published ports differ"),
    ("extra-mount", "replacement binds or published ports differ"),
    ("privileged", "replacement privileges or namespaces differ"),
    ("ipc", "replacement privileges or namespaces differ"),
    ("resources", "replacement runtime settings differ"),
    ("groups", "replacement runtime settings differ"),
    ("mode", "replacement network differs"),
    ("endpoint-settings", "replacement network has unexpected endpoint settings"),
    ("ipam", "replacement network has unexpected endpoint settings"),
])
def test_replacement_matches_rejects_changed_runtime_evidence(tmp_path, monkeypatch, case, reason):
    app = tmp_path
    project = PROJECT if case in {"compose", "wrong-service"} else ""
    slot = "shazzzbot" if project else "shazzzbot-proxy"
    spec, info = _replacement(app, project, slot)
    config, host = info["config"], info["host"]
    endpoint = info["networks"][spec["network"]]
    if case == "wrong-image":
        info["image"] = "other"
    elif case == "foreign-owner":
        config["Labels"][launch.OWNER] = "foreign"
    elif case in {"wrong-service", "extra-compose-label"}:
        config["Labels"]["com.docker.compose.service"] = "other"
    elif case == "tty":
        config["Tty"] = True
    elif case == "env":
        config["Env"] = ["A=c"]
    elif case == "propagation":
        info["mounts"][0]["Propagation"] = "shared"
    elif case == "extra-tmpfs":
        info["mounts"].append({"Type": "tmpfs", "Destination": "/extra"})
    elif case == "extra-mount":
        info["mounts"].clear()
    elif case == "privileged":
        host["Privileged"] = True
    elif case == "ipc":
        host["IpcMode"] = "host"
    elif case == "resources":
        host["Memory"] = 0
    elif case == "groups":
        host["GroupAdd"] = ["10002"]
    elif case == "mode":
        host["NetworkMode"] = "other"
    elif case == "endpoint-settings":
        endpoint["GwPriority"] = 1
    elif case == "ipam":
        endpoint["IPAMConfig"] = {"IPv4Address": "192.0.2.6"}
    elif case == "exited":
        info["state"] = "exited"

    calls = []

    def inspect(argv):
        calls.append(argv[-1])
        return json.dumps({"id": NETWORK, "name": spec["network"], "labels": {launch.OWNER: OWNER}}).encode()

    monkeypatch.setattr(launch, "_run", inspect)
    if reason:
        with pytest.raises(ValueError, match=f"^{reason} for {slot}$"):
            launch.replacement_matches(info, spec, slot, project, app)
        assert calls == []
    else:
        assert launch.replacement_matches(info, spec, slot, project, app)
        assert calls == [spec["network"]]
