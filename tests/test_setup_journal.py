import io
import json
import subprocess
import sys

import pytest

from tests.setup_data_support import SHELL, TXN, layout, values
from tools import setup_files
from tools import setup_journal as journal
from tools import setup_manage as manage

__all__ = ["layout"]


def test_round_trip_keeps_awkward_values_and_shell_output_is_inert():
    odd = values(app_dir="/mnt/user/my app/$(touch x);`id`'\"\n", st_ref="caf\u00e9", parking_started="1")
    data = journal.render(TXN, odd)
    assert data.isascii() and b"$(" not in data
    assert journal.parse(data, TXN) == odd
    out = recovery_reader(journal.shell(odd))
    assert out.returncode == 0, out.stderr
    assert out.stdout.decode() == odd["app_dir"] + "|1"


def recovery_reader(data, producer_status="0", operation="journal-check"):
    body = '''
set -eu
source "$1"
fs() { cat; return "$producer_status"; }
producer_status="$2"
read_recovery_fields "$3" || exit 7
printf '%s|%s' "${J_APP_DIR:-}" "${J_PARKING_STARTED:-}"
'''
    return subprocess.run(["bash", "-c", body, "journal-reader", str(SHELL), producer_status, operation],
                          input=data, capture_output=True, check=False, timeout=5)


@pytest.mark.parametrize("damage", ["unknown", "malformed", "duplicate", "truncated", "incomplete", "failed"])
def test_shell_reader_refuses_malformed_records_and_failed_producers(damage):
    data = journal.shell(values())
    part = data.partition(b"\0")[0]
    changed = {
        "unknown": data.replace(b"J_ROLE=", b"BASH_ENV=", 1),
        "malformed": data.replace(b"J_ROLE=", b"J_ROLE ", 1),
        "duplicate": data + part + b"\0",
        "truncated": data[:-1],
        "incomplete": data[len(part) + 1:],
        "failed": data,
    }[damage]
    result = recovery_reader(changed, producer_status="2" if damage == "failed" else "0")
    assert result.returncode == 7
    assert result.stdout == b""


def test_shell_reader_limits_legacy_fields_to_the_legacy_allowlist():
    data = journal.shell({key: "example" for key in journal.LEGACY_KEYS}, legacy=True)
    assert recovery_reader(data, operation="legacy-context").returncode == 0
    assert recovery_reader(data.replace(b"J_HELPER_DIR=", b"J_APP_DIR="), operation="legacy-context").returncode == 7


def test_format_one_journal_has_no_restore_intent():
    record = values()
    rows = journal.render(TXN, record).splitlines(keepends=True)
    legacy = b"format 1\n" + b"".join(rows[1:len(journal.V1_KEYS) + 2])
    assert journal.parse(legacy, TXN) == record


@pytest.mark.parametrize("over", [{"committed": "2"}, {"parking_started": ""}, {"role": None}])
def test_render_rejects_bad_flags_and_key_sets(over):
    record = values(**{k: v for k, v in over.items() if v is not None})
    for key in [k for k, v in over.items() if v is None]:
        del record[key]
    with pytest.raises(ValueError):
        journal.render(TXN, record)


def test_render_rejects_bad_txn():
    with pytest.raises(ValueError):
        journal.render("../" + TXN, values())


def corrupt(data, kind):
    lines = data.split(b"\n")
    return {
        "truncated": data[:-1],
        "other_txn": data.replace(TXN.encode(), b"20261125-120000.ffffffffffff"),
        "swapped": b"\n".join(lines[:2] + [lines[3], lines[2]] + lines[4:]),
        "extra": data + b"extra 1\n",
        "missing": b"\n".join(lines[:-2] + [b""]),
        "nul": data.replace(b"compose", b"comp\0se"),
        "raw_space": data.replace(b"method compose", b"method com pose"),
        "lower_hex": data.replace(b"role bot", b"role b%6ft"),
        "bad_utf8": data.replace(b"role bot", b"role %FF"),
        "format": data.replace(b"format 2", b"format 999"),
        "huge": data + b"x" * journal.MAX,
    }[kind]


@pytest.mark.parametrize("kind", ["truncated", "other_txn", "swapped", "extra", "missing", "nul", "raw_space",
                                  "lower_hex", "bad_utf8", "format", "huge"])
def test_parse_rejects_damaged_records(kind):
    with pytest.raises(ValueError):
        journal.parse(corrupt(journal.render(TXN, values(st_ref="v1.0.0 x")), kind), TXN)


def test_manage_save_and_check_use_a_private_atomic_file(tmp_path, capsys):
    path = tmp_path / f"journal.{TXN}"
    manage.manage(["journal-save", str(path), TXN, *(f"{k}={v}" for k, v in values(committed="1").items())])
    assert path.stat().st_mode & 0o777 == 0o600
    manage.manage(["journal-check", str(path), TXN])
    assert "J_COMMITTED=1\0" in capsys.readouterr().out
    path.write_bytes(path.read_bytes()[:-1])
    with pytest.raises(ValueError):
        manage.manage(["journal-check", str(path), TXN])


def test_launch_record_is_bound_to_local_service_state_and_journal(tmp_path, capsys, monkeypatch):
    path = tmp_path / f"launch.{TXN}.json"
    ports = '[["","18443",8443,"tcp"],["::1","18443",8443,"tcp"]]'
    body = (f"service shazzzbot {'a' * 64} sha256:{'b' * 64} exited"
            f" {'c' * 64} {'d' * 64} {ports}\nservice docker-proxy absent\n")
    value = values(method="compose-image", backup_root=str(tmp_path), st_ref="v1.0.0",
                   old_bot_image="sha256:" + "b" * 64)
    context = {key: value[key] for key in journal.LAUNCH_CONTEXT}
    context.update(project="shazzzbot", compose_file="compose.yaml")
    args = ["launch-save", str(path), TXN, *(f"{key}={item}" for key, item in context.items())]
    monkeypatch.setattr(sys, "stdin", io.StringIO(body))
    manage.manage(args)
    digest = capsys.readouterr().out.strip()
    data = path.read_bytes()
    assert digest == journal.launch_digest(data) and path.stat().st_mode & 0o777 == 0o600
    saved = journal.read_launch(data, TXN, value)["services"]["shazzzbot"]
    assert (saved["state"], saved["mounts"], saved["without_notify"], saved["ports"]) \
        == ("exited", "c" * 64, "d" * 64, ports)
    value["launch_sha"] = digest
    entry = tmp_path / f"journal.{TXN}"
    manage.manage(["journal-save", str(entry), TXN, *(f"{key}={item}" for key, item in value.items())])
    assert entry.read_bytes().startswith(b"format 3\n")
    manage.manage(["journal-check", str(entry), TXN])
    assert f"J_LAUNCH_SHA={digest}\0" in capsys.readouterr().out
    path.write_bytes(data.replace(b"18443", b"19443", 1))
    with pytest.raises(ValueError, match="launch record digest mismatch"):
        manage.manage(["journal-check", str(entry), TXN])
    with pytest.raises(ValueError, match="another transaction"):
        journal.read_launch(data, TXN, {**value, "docker_sock": "/other/socket"})


@pytest.mark.parametrize("kind", ["missing", "fresh occupied", "transitional", "duplicate"])
def test_launch_record_rejects_incomplete_or_unowned_service_slot_evidence(kind):
    value = values(method="compose-image", st_ref="" if kind == "fresh occupied" else "v1.0.0")
    context = {key: value[key] for key in journal.LAUNCH_CONTEXT}
    context.update(project="shazzzbot", compose_file="compose.yaml")
    state = "restarting" if kind == "transitional" else "running"
    service = f"service shazzzbot {'a' * 64} sha256:{'b' * 64} {state}\n"
    proxy = "service docker-proxy absent\n"
    rows = {"missing": service, "duplicate": service + service + proxy}.get(kind, service + proxy)
    with pytest.raises(ValueError, match="launch slot|launch service"):
        journal.launch_bytes(TXN, context, rows)


def test_compose_override_labels_only_the_managed_services():
    from tools import setup_compose_recovery as compose

    bot = json.loads(compose.override(TXN, "bot"))
    assert bot == {"services": {
        "shazzzbot": {"labels": {"org.shazzzbot.txn": TXN}},
        "docker-proxy": {"labels": {"org.shazzzbot.txn": TXN}},
    }}
    relay = json.loads(compose.override(TXN, "relay"))
    assert relay == {"services": {"relay": {"labels": {"org.shazzzbot.txn": TXN}}}}


@pytest.mark.parametrize("case", ["ok", "extra", "foreign", "writable-config", "fetch", "changed-before"])
def test_verified_compose_rollback_rejects_unexpected_mounts_or_build(tmp_path, case):
    from tools import setup_compose_recovery as compose

    owner, image = "a" * 32, "sha256:" + "b" * 64
    raw = [
        {"Source": str(tmp_path / "data"), "Destination": "/data", "Type": "bind", "RW": True},
        {"Source": str(tmp_path / "config.toml"), "Destination": "/config/config.toml", "Type": "bind", "RW": False},
    ]
    service = {
        "image": image,
        "labels": {"org.shazzzbot.install": owner, "org.shazzzbot.rollback": TXN},
        "volumes": [
            {"source": row["Source"], "target": row["Destination"], "type": row["Type"], "read_only": not row["RW"]}
            for row in raw
        ],
    }
    if case == "extra":
        raw.append({"Source": "/tmp/outside", "Destination": "/outside", "Type": "bind", "RW": True})
    elif case == "foreign":
        raw[0]["Source"] = str(tmp_path / "another-install/data")
    elif case == "writable-config":
        raw[1]["RW"] = True
    elif case == "fetch":
        service["build"] = {"context": "."}
    data = json.dumps({"services": {"shazzzbot": service}}).encode()
    actual = json.dumps({"mounts": raw, "ports": None}).encode()
    if case == "ok":
        notification = {"Source": "/tmp/notifications", "Destination": "/host/notifications",
                        "Type": "bind", "RW": False}
        saved = compose.fingerprints(json.dumps({"mounts": [*raw, notification], "ports": {}}).encode(), tmp_path)
        assert saved[0] != saved[1]
        compose.mounts(data, tmp_path, "shazzzbot", owner, TXN, image, "api", actual, saved)
    else:
        saved = ("a" * 64, "b" * 64, "[]") if case == "changed-before" else None
        message = "data bind is outside its installation generations" if case == "foreign" else "Compose"
        with pytest.raises(ValueError, match=message):
            compose.mounts(data, tmp_path, "shazzzbot", owner, TXN, image, "api", actual, saved)


def test_data_installed_and_final_config_use_the_verified_copy_policy(layout, capsys):
    app, root, helper, owner, identifier, role, _, _ = layout.args
    assert manage.manage(["data-installed", str(app), owner, identifier, role, "10001"]) is None
    assert capsys.readouterr() == (f"{layout.data}\n", "")
    staged_env, staged_config = root / "candidate.env", root / "candidate.toml"
    setup_files.write_safe(staged_env, b"HEARTBEAT=/data/next-heartbeat\n")
    setup_files.write_safe(staged_config, layout.cfg.read_bytes())
    manage.manage(["data-begin", str(layout.folder), str(app), str(root), str(helper), owner, identifier, role,
                   str(staged_env), str(staged_config), "10001"])
    manifest = layout.folder / "manifest.json"
    before = manifest.read_bytes()
    assert "nested/beat" in json.loads(before)["app_data"]["omit"]
    final = ["data-final-config", str(layout.folder), identifier, role, str(staged_env), str(staged_config)]
    assert manage.manage(final) is None
    setup_files.write_safe(staged_config, b'config_format = 2\nstate_file = "/data/nested/beat"\n')
    with pytest.raises(ValueError, match=r"^the staged configuration changed the verified data copy policy$"):
        manage.manage(final)
    assert capsys.readouterr() == ("", "")
    assert manifest.read_bytes() == before and not layout.dst.exists()
