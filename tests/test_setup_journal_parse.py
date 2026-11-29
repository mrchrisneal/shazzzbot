import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.setup_data_support import APP_ID, OWNER, TXN, values
from tools import setup_journal as journal
from tools.setup_layout import image_repository

IMAGE = "sha256:" + "1" * 64


def _context(method="bot-only"):
    state = values(method=method, st_ref="v1.0.0")
    project, _ = journal.launch_slots("bot", method)
    return {key: state[key] for key in journal.LAUNCH_CONTEXT} | {
        "project": project, "compose_file": "compose.yaml" if project else "",
    }


def _record(context):
    lines = f"service shazzzbot {APP_ID} {IMAGE} exited"
    if context["project"]:
        lines += f" {APP_ID} {APP_ID} []\nservice docker-proxy absent"
    if context["method"] == "compose-build":
        repo = image_repository(OWNER)
        lines += f"\ntag {repo}:dev {IMAGE}\ntag {repo}:prev absent"
    return journal.launch_bytes(TXN, context, lines)


@pytest.mark.parametrize("fault", ["missing", "nul"])
def test_recovery_shell_rejects_invalid_fields(fault):
    state = values()
    if fault == "missing":
        del state["docker_sock"]
    else:
        state["docker_sock"] += "\0"
    with pytest.raises(ValueError) as caught:
        journal.shell(state)
    assert str(caught.value) == "invalid recovery shell fields"


def test_launch_writer_refuses_a_slot_with_the_wrong_field_count():
    with pytest.raises(ValueError) as caught:
        journal.launch_bytes(TXN, _context(), f"service shazzzbot {APP_ID} {IMAGE}")
    assert str(caught.value) == "invalid launch slot"


def test_compose_launch_writer_requires_a_ports_field():
    context = _context("compose-image")
    rows = f"service shazzzbot {APP_ID} {IMAGE} exited {APP_ID} {APP_ID}\nservice docker-proxy absent"
    with pytest.raises(ValueError, match="^invalid launch slot$"):
        journal.launch_bytes(TXN, context, rows)


@pytest.mark.parametrize(("ports", "reason"), [
    (APP_ID, "invalid previous launch ports"),
    ([], "invalid previous launch ports"),
    ('[["", "8443", 8443, "tcp"]]', "previous launch ports are not canonical"),
    ('[["::1","8443",8443,"tcp"],["","8443",8443,"tcp"]]', "previous launch ports are not canonical"),
    ('[["","8443",8443,"tcp"],["","8443",8443,"tcp"]]', "duplicate published port"),
    ('[["localhost","8443",8443,"tcp"]]', "invalid published port host address"),
    ('[["fe80::1%eth0","8443",8443,"tcp"]]', "invalid published port host address"),
    ("{}", "invalid previous launch ports"),
    ('[["","8443",true,"tcp"]]', "unexpected published port"),
    ('[["","8443",8443,[]]]', "unexpected published port"),
    ('[["","8443",8443]]', "unexpected published port"),
    ("[" + " " * 4096 + "]", "previous launch ports exceed their size limit"),
], ids=["digest-only", "native-list", "spacing", "order", "duplicate", "address", "zone-id", "object",
        "target", "protocol", "short-row", "oversized"])
def test_launch_reader_refuses_invalid_port_records(ports, reason):
    context = _context("compose-image")
    value = json.loads(_record(context))
    value["services"]["shazzzbot"]["ports"] = ports
    payload = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
    with pytest.raises(ValueError) as refused:
        journal.read_launch(payload, TXN, context)
    assert str(refused.value) == reason


@pytest.mark.parametrize("fault", ["oversized", "missing-newline", "txn", "recursion", "noncanonical"])
@pytest.mark.transition("launch-record", "absent", 1, "refusal")
def test_launch_reader_refuses_bad_envelopes(monkeypatch, fault):
    context = _context()
    payload = _record(context)
    txn = TXN
    reason = "invalid launch record"
    if fault == "oversized":
        payload = b" " * journal.MAX + b"\n"
    elif fault == "missing-newline":
        payload = payload.rstrip(b"\n")
    elif fault == "txn":
        txn = "invalid"
    elif fault == "recursion":
        loads = Mock(side_effect=RecursionError)
        monkeypatch.setattr(journal, "json", SimpleNamespace(loads=loads))
    else:
        payload = b" " + payload
        reason = "launch record is not canonical"
    with pytest.raises(ValueError) as caught:
        journal.read_launch(payload, txn, context)
    assert str(caught.value) == reason
    if fault == "recursion":
        loads.assert_called_once_with(payload)


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("owner", "invalid launch method or owner"),
        ("role", "invalid launch method or owner"),
        ("project", "invalid launch project or Compose filename"),
        ("filename", "invalid launch project or Compose filename"),
        ("compose-mount", "invalid previous launch mounts"),
        ("run-mount", "invalid previous launch service"),
        ("image", "launch record differs from the captured previous image"),
        ("tag", "invalid previous launch tag"),
    ],
)
def test_launch_reader_refuses_invalid_bound_service_evidence(fault, reason):
    method = {"compose-mount": "compose-image", "tag": "compose-build"}.get(fault, "bot-only")
    context = _context(method)
    value = json.loads(_record(context))
    if fault in {"owner", "role", "project", "filename"}:
        field = {"owner": "install_id", "role": "role", "project": "project", "filename": "compose_file"}[fault]
        change = {"role": "relay"}.get(fault, "invalid")
        context[field] = value[field] = change
    elif fault in {"compose-mount", "run-mount"}:
        value["services"]["shazzzbot"].update(
            mounts="invalid" if fault == "compose-mount" else APP_ID, without_notify=APP_ID, ports=APP_ID,
        )
    elif fault == "image":
        context["old_bot_image"] = "sha256:" + "2" * 64
    else:
        value["tags"][image_repository(OWNER) + ":dev"] = "not-an-image-id"
    payload = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
    with pytest.raises(ValueError) as caught:
        journal.read_launch(payload, TXN, context)
    assert str(caught.value) == reason
