import hashlib
import io
import json
import sys

import pytest

from tools import setup_compose_recovery, setup_files, setup_manage

TXN = "20261125-120000.0123456789ab"
OWNER = "a" * 32
IMAGE = "sha256:" + "b" * 64
PROXY = "sha256:" + "c" * 64


def feed(monkeypatch, data):
    stream = io.TextIOWrapper(io.BytesIO(data))
    monkeypatch.setattr(sys, "stdin", stream)
    return stream.buffer


@pytest.fixture
def rollback(tmp_path):
    config = {"services": {"shazzzbot": {
        "image": IMAGE, "labels": {"org.shazzzbot.install": OWNER, "org.shazzzbot.rollback": TXN},
        "volumes": [
            {"type": "bind", "source": str(tmp_path / "data"), "target": "/data"},
            {"type": "bind", "source": str(tmp_path / "config.toml"), "target": "/config/config.toml",
             "read_only": True},
        ],
    }}}
    args = ["compose-mounts", str(tmp_path), "shazzzbot", OWNER, TXN, IMAGE, "files", "", "", ""]
    return config, args


def test_compose_override_dispatch_writes_exact_pins(tmp_path, capsys):
    target = tmp_path / "launch.yaml"
    assert setup_manage.manage(["compose-override", str(target), TXN, "bot", IMAGE, PROXY]) is None
    assert json.loads(target.read_bytes()) == {"services": {
        "shazzzbot": {"image": IMAGE, "labels": {"org.shazzzbot.txn": TXN}},
        "docker-proxy": {"image": PROXY, "labels": {"org.shazzzbot.txn": TXN}},
    }}
    assert target.stat().st_mode & 0o777 == 0o600
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(("txn", "role", "image", "proxy", "message"), [
    ("bad", "bot", IMAGE, PROXY, "invalid Compose transaction"),
    (TXN, "other", IMAGE, PROXY, "invalid Compose transaction"),
    (TXN, "bot", "bad", PROXY, "invalid exact candidate image IDs"),
    (TXN, "bot", IMAGE, "", "invalid exact candidate image IDs"),
])
def test_compose_override_refuses_invalid_transaction_or_pins(tmp_path, capsys, txn, role, image, proxy, message):
    target = tmp_path / "launch.yaml"
    with pytest.raises(ValueError) as refused:
        setup_manage.manage(["compose-override", str(target), txn, role, image, proxy])
    assert str(refused.value) == message
    assert not target.exists()
    assert capsys.readouterr() == ("", "")


def test_compose_rollback_dispatch_saves_and_checks_exact_bytes(tmp_path, capsys):
    staged, saved = tmp_path / "staged.yaml", tmp_path / "rollback.yaml"
    raw = b"services: {}\n"
    setup_files.write_safe(staged, raw)
    digest = hashlib.sha256(raw).hexdigest()
    assert setup_manage.manage(["compose-rollback-save", str(saved), str(staged)]) is None
    assert capsys.readouterr() == (f"{digest}\n", "")
    assert saved.read_bytes() == raw
    assert saved.stat().st_mode & 0o777 == 0o600
    assert setup_manage.manage(["compose-rollback-check", str(saved), digest]) is None
    for invalid in ("invalid-digest", "0" * 64):
        with pytest.raises(ValueError) as refused:
            setup_manage.manage(["compose-rollback-check", str(saved), invalid])
        assert str(refused.value) == "Compose rollback file digest mismatch"
    assert saved.read_bytes() == raw
    assert capsys.readouterr() == ("", "")


def test_compose_rollback_save_refuses_oversize_without_replacing_target(tmp_path, capsys):
    staged, saved = tmp_path / "staged.yaml", tmp_path / "rollback.yaml"
    setup_files.write_safe(staged, b" " * (setup_compose_recovery.LIMIT + 1))
    setup_files.write_safe(saved, b"previous rollback\n")
    with pytest.raises(ValueError) as refused:
        setup_manage.manage(["compose-rollback-save", str(saved), str(staged)])
    assert str(refused.value) == "Compose rollback file exceeds its size limit"
    assert saved.read_bytes() == b"previous rollback\n"
    assert capsys.readouterr() == ("", "")


def test_compose_mount_fingerprints_print_mount_digests_and_the_port_record(tmp_path, monkeypatch, capsys):
    stored, notifications = str(tmp_path / "data"), str(tmp_path / "notifications")
    rows = [
        {"Type": "tmpfs"},
        {"Type": "bind", "Source": notifications, "Destination": "/host/notifications", "RW": False},
        {"Type": "bind", "Source": stored, "Destination": "/data", "RW": True},
    ]
    ports = {"8443/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8443"}]}
    feed(monkeypatch, json.dumps({"mounts": rows, "ports": ports}).encode())
    assert setup_manage.manage(["compose-mount-fingerprints", str(tmp_path)]) is None
    persistent = [("bind", stored, "/data", False)]
    all_binds = [*persistent, ("bind", notifications, "/host/notifications", True)]
    wanted = [hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()
              for rows in (all_binds, persistent)]
    wanted.append('[["0.0.0.0","8443",8443,"tcp"]]')
    assert capsys.readouterr() == (" ".join(wanted) + "\n", "")
    monkeypatch.setenv("SHAZZZBOT_SETUP_DEBUG", "1")
    feed(monkeypatch, json.dumps({"mounts": rows, "ports": ports}).encode())
    setup_manage.manage(["compose-mount-fingerprints", str(tmp_path)])
    assert capsys.readouterr() == (" ".join(wanted) + "\n", "DEBUG: Recorded 1 previous Compose port bindings\n")


def test_compose_mount_fingerprints_refuse_a_port_record_over_its_limit(tmp_path):
    ports = {f"{port}/tcp": [{"HostIp": "0.0.0.0", "HostPort": str(port)}] for port in range(10000, 10200)}
    with pytest.raises(ValueError) as refused:
        setup_compose_recovery.fingerprints(json.dumps({"mounts": [], "ports": ports}).encode(), tmp_path)
    assert str(refused.value) == "previous launch ports exceed their size limit"


@pytest.mark.parametrize(("raw", "message"), [
    (b"[{}]", "invalid previous Docker mounts or ports"),
    (b"null", "invalid previous Docker mounts or ports"),
    (b'{"mounts": []}', "invalid previous Docker mounts or ports"),
    (b'{"mounts": [], "ports": false}', "unexpected Docker port binding"),
    (b'{"mounts": [], "ports": []}', "unexpected Docker port binding"),
    (b'{"mounts": [], "ports": ""}', "unexpected Docker port binding"),
    (b'{"mounts": [], "ports": {"8443/tcp": [{"HostIp": "", "HostPort": ""}]}}',
     "Published port 8443/tcp has no fixed host port. Set one in the Compose file, then rerun setup.sh."),
    (b'{"mounts": [], "ports": {"8443": [{"HostIp": "", "HostPort": "8443"}]}}', "unexpected Docker port binding"),
    (b" " * (setup_compose_recovery.LIMIT + 2), "Compose input exceeds its size limit"),
], ids=["missing-fields", "invalid-shape", "missing-ports", "false-ports", "list-ports", "string-ports",
        "ephemeral", "port-key", "oversized"])
def test_compose_mount_fingerprints_refuse_unusable_input(tmp_path, monkeypatch, capsys, raw, message):
    stream = feed(monkeypatch, raw)
    with pytest.raises(ValueError) as refused:
        setup_manage.manage(["compose-mount-fingerprints", str(tmp_path)])
    assert str(refused.value) == message
    assert stream.tell() == min(len(raw), setup_compose_recovery.LIMIT + 1)
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(("fault", "message"), [
    ("transaction", "invalid previous Compose image or transaction"),
    ("image", "invalid previous Compose image or transaction"),
    ("non-bind", "unexpected Compose mount"),
    ("duplicate", "duplicate Compose mount"),
    ("missing-data", "Compose rollback lacks an application mount"),
    ("missing-config", "Compose rollback lacks an application mount"),
    ("shape", "invalid restored Compose configuration"),
    ("api-host-mount", "restored API Compose mounts do not match the required profile"),
])
def test_compose_mount_dispatch_refuses_invalid_rollback(tmp_path, monkeypatch, capsys, rollback, fault, message):
    config, args = rollback
    volumes = config["services"]["shazzzbot"]["volumes"]
    if fault == "transaction":
        args[4] = "bad"
    elif fault == "image":
        args[5] = "bad"
    elif fault == "non-bind":
        volumes[0]["type"] = "volume"
    elif fault == "duplicate":
        volumes.append(volumes[0].copy())
    elif fault in {"missing-data", "missing-config"}:
        volumes.pop(0 if fault == "missing-data" else 1)
    elif fault == "shape":
        config = {"services": []}
    elif fault == "api-host-mount":
        args[6] = "api"
        volumes.append({"type": "bind", "source": "/proc", "target": "/host/proc", "read_only": True})
    feed(monkeypatch, json.dumps(config).encode())
    with pytest.raises(ValueError) as refused:
        setup_manage.manage(args)
    assert str(refused.value) == message
    assert not list(tmp_path.iterdir())
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("profile", ["api", "files"])
def test_compose_mount_dispatch_validates_the_selected_profile(tmp_path, monkeypatch, capsys, rollback, profile):
    config, args = rollback
    args[6] = profile
    if profile == "files":
        volumes = config["services"]["shazzzbot"]["volumes"]
        volumes.append({"type": "bind", "source": "/proc", "target": "/host/proc", "read_only": True})
        actual = json.dumps({"mounts": [
            {"Type": "bind", "Source": row["source"], "Destination": row["target"],
             "RW": not row.get("read_only", False)}
            for row in volumes
        ], "ports": None}).encode()
        path = tmp_path / "actual.json"
        setup_files.write_safe(path, actual)
        args[-3:] = [*setup_compose_recovery.fingerprints(actual, tmp_path), str(path)]
    feed(monkeypatch, json.dumps(config).encode())
    assert setup_manage.manage(args) is None
    assert capsys.readouterr() == ("", "")


def _ported(tmp_path, rollback, compose_ports, docker_ports):
    config, args = rollback
    config["services"]["shazzzbot"]["ports"] = compose_ports
    actual = json.dumps({"mounts": [
        {"Type": "bind", "Source": row["source"], "Destination": row["target"], "RW": not row.get("read_only", False)}
        for row in config["services"]["shazzzbot"]["volumes"]], "ports": docker_ports}).encode()
    path = tmp_path / "actual.json"
    setup_files.write_safe(path, actual)
    return config, args, actual, path


RELAY = {"mode": "ingress", "host_ip": "0.0.0.0", "target": 8443, "published": "8443", "protocol": "tcp"}
STAGED_PORT_MISMATCH = "Compose rollback ports differ from the previous container"


@pytest.mark.parametrize(("compose_ports", "message"), [
    ([RELAY], None),
    ([{**RELAY, "published": "18443"}], STAGED_PORT_MISMATCH),
    ([{key: value for key, value in RELAY.items() if key != "host_ip"}], STAGED_PORT_MISMATCH),
    ([], STAGED_PORT_MISMATCH),
    (None, "unexpected Compose port"),
    ({}, "unexpected Compose port"),
    ("", "unexpected Compose port"),
    ([{key: value for key, value in RELAY.items() if key != "published"}],
     "Published port 8443/tcp has no fixed host port. Set one in the Compose file, then rerun setup.sh."),
    ([{**RELAY, "mode": "host"}], "unexpected Compose port"),
    ([{**RELAY, "name": "web"}], "unexpected Compose port"),
], ids=["same", "published", "host-ip-omitted", "removed", "null-ports", "dict-ports", "string-ports",
        "ephemeral", "host-mode", "unknown-key"])
def test_compose_rollback_refuses_changed_published_ports(tmp_path, monkeypatch, capsys, rollback, compose_ports,
                                                          message):
    docker = {"8443/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8443"}]}
    config, args, before, _ = _ported(tmp_path, rollback, [RELAY], docker)
    config["services"]["shazzzbot"]["ports"] = compose_ports
    args[-3:] = setup_compose_recovery.fingerprints(before, tmp_path)
    feed(monkeypatch, json.dumps(config).encode())
    if message is None:
        assert setup_manage.manage(args) is None
    else:
        with pytest.raises(ValueError) as refused:
            setup_manage.manage(args)
        assert str(refused.value) == message
    assert capsys.readouterr() == ("", "")


def test_compose_restored_ports_must_match_the_rollback_file(tmp_path, monkeypatch, capsys, rollback):
    docker = {"8443/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8443"}]}
    config, args, before, _ = _ported(tmp_path, rollback, [RELAY], docker)
    _, _, _, moved = _ported(tmp_path, rollback, [RELAY], {"8443/tcp": [{"HostIp": "", "HostPort": "8443"}]})
    args[-3:] = [*setup_compose_recovery.fingerprints(before, tmp_path), str(moved)]
    feed(monkeypatch, json.dumps(config).encode())
    with pytest.raises(ValueError) as refused:
        setup_manage.manage(args)
    assert str(refused.value) == "restored Compose mounts or ports differ from the recorded launch"
    assert capsys.readouterr() == ("", "")
