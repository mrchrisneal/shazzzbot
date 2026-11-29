import json
from pathlib import Path

import pytest

from tools import setup_legacy_launch as launch
from tools.setup_files import write_safe

OWNER = "a" * 32
NETWORK = "b" * 64
IMAGE = "sha256:" + "c" * 64
TXN = "20261125-120000.0123456789ab"
SLOT = "relay"
PROJECT = "shazzzbot_relay"


def _inspection(spec):
    return {
        "id": "d" * 64, "name": f"/{PROJECT}-{SLOT}-1", "state": "created", "image": IMAGE,
        "config": {**spec["settings"], "Env": [f"{name}={value}" for name, value in spec["env"].items()],
                   "Labels": {**spec["labels"], "com.docker.compose.project": PROJECT,
                              "com.docker.compose.service": SLOT}},
        "host": {"NetworkMode": spec["network"], "ReadonlyRootfs": True, "CapDrop": ["ALL"],
                 "SecurityOpt": [launch.SECURITY], "Memory": 268435456, "PidsLimit": 128,
                 "Tmpfs": {"/tmp": ""}, "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
                 "PortBindings": {"8443/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8443"}]},
                 "LogConfig": {"Type": "json-file", "Config": launch.LOG_OPTIONS}},
        "mounts": [{"Type": kind, "Source": source, "Destination": target, "RW": not readonly}
                   for kind, source, target, readonly in spec["mounts"]],
        "networks": {spec["network"]: {"Aliases": [SLOT, f"{PROJECT}-{SLOT}-1"], "NetworkID": ""}},
    }


@pytest.mark.parametrize(("fault", "reason"), [
    ("data-bind", "data bind is outside its installation generations"),
    ("port", "replacement binds or published ports differ for relay"),
    ("command", "replacement environment or image settings differ for relay"),
    ("privilege", "replacement privileges or namespaces differ for relay"),
    ("network-id", "replacement network differs for relay"),
    ("network-swapped", "the required Docker network changed after approval"),
    ("network-alias", "replacement network differs for relay"),
    ("valid", ""),
])
def test_legacy_launch_verifies_effective_preimages_and_created_settings(tmp_path, monkeypatch, fault, reason):
    app = tmp_path / "app"
    app.mkdir()
    (app / "data").mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    write_safe(stage / ".env", b"RELAY_ALLOW=example.invalid\n")
    write_safe(stage / "compose.yaml", b"services:\n  relay:\n    image: fixture:old\n")
    owner = {launch.OWNER: OWNER}
    network = f"{PROJECT}_default"
    normal = {"name": PROJECT, "services": {SLOT: {
        "image": IMAGE, "labels": owner, "networks": {"default": None},
        "volumes": [{"type": "bind", "source": str(app / ("bad" if fault == "data-bind" else "data")),
                     "target": "/data"}],
        "ports": [{"host_ip": "127.0.0.1", "published": "8443", "target": 8443}],
        "logging": {"driver": "json-file", "options": launch.LOG_OPTIONS}, "mem_limit": "268435456",
        "pids_limit": 128, "cap_drop": ["ALL"], "security_opt": [launch.SECURITY], "read_only": True,
        "restart": "unless-stopped", "tmpfs": ["/tmp"],
        "environment": {"SHAZZZBOT_ROLE": "relay", "RELAY_ALLOW": "example.invalid", "LITERAL": "$dollars"},
    }}, "networks": {"default": {"name": network, "labels": owner}}}
    inspections = []

    def docker(args):
        if args[-3:] == ["config", "--format", "json"]:
            staged = Path(args[args.index("-f") + 1])
            assert str(staged) == str(stage / "legacy-compose.yaml")
            assert f"    image: {IMAGE}\n" in staged.read_text()
            assert "fixture:old" not in staged.read_text()
            return json.dumps(normal).encode()
        assert args[0] == "docker"
        if args[1] == "network":
            inspections.append(args[-1])
            assert args[-1] == network
            identifier = "e" * 64 if fault == "network-swapped" and len(inspections) > 1 else NETWORK
            return json.dumps({"name": network, "id": identifier, "labels": owner}).encode()
        assert args[1:3] == ["image", "inspect"] and args[-1] == IMAGE
        return json.dumps({"id": IMAGE, "config": {"Cmd": ["fixture"], "User": "10001"}}).encode()

    monkeypatch.setattr(launch, "_run", docker)

    def desired():
        return launch.desired_launch(app, tmp_path / "docker.sock", work, stage, "compose-image", PROJECT,
                                     OWNER, TXN, {SLOT: IMAGE}, [SLOT])[SLOT]

    if fault == "data-bind":
        with pytest.raises(ValueError, match=f"^{reason}$"):
            desired()
        return
    spec = desired()
    staged = json.loads((stage / "legacy-compose.yaml").read_bytes())
    assert staged["networks"] == {"default": {"name": network, "external": True}}
    assert staged["services"][SLOT]["environment"]["LITERAL"] == "$$dollars"
    row = _inspection(spec)
    if fault == "port":
        row["host"]["PortBindings"]["8443/tcp"][0]["HostPort"] = "8444"
    elif fault == "command":
        row["config"]["Cmd"] = ["wrong"]
    elif fault == "privilege":
        row["host"]["Privileged"] = True
    elif fault == "network-id":
        row["networks"][network]["NetworkID"] = "e" * 64
    elif fault == "network-alias":
        row["networks"][network]["Aliases"] = [SLOT]
    if reason:
        with pytest.raises(ValueError, match=f"^{reason}$"):
            launch.replacement_matches(row, spec, SLOT, PROJECT, app)
    else:
        assert launch.replacement_matches(row, spec, SLOT, PROJECT, app)
        assert inspections == [network, network]
        row["state"] = "running"
        assert not launch.replacement_matches(row, spec, SLOT, PROJECT, app)
        row["networks"][network]["NetworkID"] = NETWORK
        assert launch.replacement_matches(row, spec, SLOT, PROJECT, app)


def test_legacy_docker_run_rejects_a_different_helper_socket(tmp_path):
    app, stage, work = (tmp_path / name for name in ("app", "stage", "work"))
    for path in (app, stage, work):
        path.mkdir()
    write_safe(stage / ".env", f"HELPER_SOCKET_DIR={tmp_path / 'unexpected'}\n".encode())
    reason = r"^previous helper socket directory does not match the installer work directory$"
    with pytest.raises(ValueError, match=reason):
        launch.desired_launch(app, tmp_path / "docker.sock", work, stage, "bot-only", "", OWNER, TXN,
                              {"shazzzbot": IMAGE}, ["shazzzbot"])


def test_legacy_docker_run_preserves_relay_ipv6_bind(tmp_path, monkeypatch):
    app, stage = (tmp_path / name for name in ("app", "stage"))
    (app / "data").mkdir(parents=True)
    stage.mkdir()
    write_safe(stage / ".env", b"RELAY_BIND=[::1]\n")

    def docker(args):
        if args[1] == "network":
            assert args[-1] == "bridge"
            return json.dumps({"id": NETWORK, "name": "bridge", "driver": "bridge", "scope": "local",
                               "options": {"com.docker.network.bridge.default_bridge": "true"}}).encode()
        assert args[1:3] == ["image", "inspect"] and args[-1] == IMAGE
        return json.dumps({"id": IMAGE, "config": {}}).encode()

    monkeypatch.setattr(launch, "_run", docker)
    slot = "shazzzbot-relay"
    spec = launch.desired_launch(app, tmp_path / "docker.sock", stage, stage, "docker-run", "", OWNER, TXN,
                                 {slot: IMAGE}, [slot])[slot]
    argv = launch.docker_create_args(stage, slot, spec)
    assert argv[argv.index("--publish") + 1] == "[::1]:8443:8443/tcp"
    assert argv[argv.index("--pull") + 1] == "never"
