import json

import pytest

from shazzzbot.helper import recovery_journal

TXN = "20261126-000000.0123456789ab"
DIGEST = "a" * 64


@pytest.fixture
def record():
    return {**dict.fromkeys(recovery_journal.KEYS, ""), **dict.fromkeys(recovery_journal.FLAGS, "0"),
            "role": "bot", "method": "docker-run", "app_dir": "/app"}


@pytest.mark.parametrize(("changes", "reason"), [
    ({"app_restore": "done:invalid"}, "invalid journal restore state app_restore"),
    ({"helper_restore": "invalid"}, "invalid journal restore state helper_restore"),
    ({"launch_sha": "invalid"}, "invalid journal launch_sha"),
    ({"compose_restore_sha": "invalid"}, "invalid journal compose_restore_sha"),
    ({"compose_restore_sha": DIGEST}, "journal effect lacks a launch record"),
    ({"build_started": "1"}, "journal effect lacks a launch record"),
    ({"launch_sha": DIGEST, "compose_restore_sha": DIGEST}, "journal effect differs from its deployment method"),
    ({"launch_sha": DIGEST, "method": "compose-image", "build_started": "1"},
     "journal effect differs from its deployment method"),
    ({"app_dir": "/" + " " * 5500}, "journal exceeds its size limit"),
], ids=["app-restore", "helper-restore", "launch-digest", "compose-digest", "restore-without-launch",
        "build-without-launch", "compose-effect-on-docker-run", "build-effect-on-compose-image", "oversized"])
def test_render_refuses_invalid_records_without_mutating_them(record, changes, reason):
    record.update(changes)
    before = record.copy()
    with pytest.raises(ValueError, match=f"^{reason}$"):
        recovery_journal.render(TXN, record)
    assert record == before


def test_parse_requires_a_launch_digest_in_format_three(record):
    valid = recovery_journal.render(TXN, {**record, "launch_sha": DIGEST})
    assert recovery_journal.parse(valid, TXN)["launch_sha"] == DIGEST
    missing = valid.replace(f"launch_sha {DIGEST}\n".encode(), b"launch_sha \n", 1)
    with pytest.raises(ValueError, match=r"^journal format 3 lacks a launch record$"):
        recovery_journal.parse(missing, TXN)


def test_parse_requires_an_app_approval_in_format_four(record):
    format_two = recovery_journal.render(TXN, record)
    missing = format_two.replace(b"format 2\n", b"format 4\n", 1) + b"legacy_app_approval \n"
    with pytest.raises(ValueError, match=r"^journal format 4 lacks an app approval$"):
        recovery_journal.parse(missing, TXN)


@pytest.mark.parametrize("state", [None, ["1", "0", "0"], ["2", "0", "0", ""], ["1", "0", "0", 5],
                                   ["1", "0", "0", "done:invalid"]])
def test_helper_recovery_rejects_invalid_state_from_a_bound_record(state):
    owner = "b" * 32
    snapshot = f"/backup/{TXN}"
    raw = json.dumps({"format": 1, "snapshot": snapshot, "install_id": owner, "state": state}).encode()
    with pytest.raises(ValueError, match=r"^invalid helper recovery state$"):
        recovery_journal.parse_helper_recovery(raw, snapshot, owner)


BOT, PROXY, OLD, NEW = (f"sha256:{1:064d}", f"sha256:{2:064d}", "c" * 64, "d" * 64)


def approved(record, rows):
    return {**record, "legacy": "1", "st_ref": "v1.0.0", "app_restore": DIGEST, "old_bot_image": BOT,
            "old_proxy_image": PROXY, "legacy_app_approval": f"yes|{DIGEST}|{rows}"}


@pytest.mark.parametrize("rolled_back", ["0", "1"])
def test_legacy_app_approval_round_trips_in_format_four(record, rolled_back):
    value = approved(record, f"shazzzbot,exited,{BOT},{OLD},-;shazzzbot-proxy,absent,{PROXY},-,{NEW}")
    if rolled_back == "1":
        value.update(rolled_back=rolled_back, app_restore=f"done:{DIGEST}")
    data = recovery_journal.render(TXN, value)
    assert data.startswith(b"format 4\n")
    assert recovery_journal.parse(data, TXN) == value
    assert recovery_journal.approval_rows(value)[1] == ["shazzzbot-proxy", "absent", PROXY, "-", NEW]


def test_legacy_done_app_requires_every_replacement_id(record):
    value = approved(record, f"shazzzbot,exited,{BOT},{OLD},-;shazzzbot-proxy,absent,{PROXY},-,-")
    assert recovery_journal.parse(recovery_journal.render(TXN, value), TXN) == value
    with pytest.raises(ValueError, match=r"^invalid legacy app approval slot$"):
        recovery_journal.render(TXN, {**value, "app_restore": f"done:{DIGEST}"})


@pytest.mark.parametrize("state", ["created", "exited"])
def test_legacy_approval_round_trips_a_compose_slot_that_must_stay_stopped(record, state):
    value = approved(record, f"shazzzbot,{state},{BOT},{OLD},-;docker-proxy,running,{PROXY},{NEW},-")
    value.update(method="compose-image", old_bot_image="", app_restore=f"done:{DIGEST}", rolled_back="1")
    assert recovery_journal.parse(recovery_journal.render(TXN, value), TXN) == value
    assert recovery_journal.approval_rows(value)[0] == ["shazzzbot", state, BOT, OLD, "-"]


@pytest.mark.parametrize("restore", [DIGEST, f"done:{DIGEST}"])
def test_legacy_approval_round_trips_a_compose_slot_that_must_stay_absent(record, restore):
    value = approved(record, f"shazzzbot,absent,,-,-;docker-proxy,running,{PROXY},{NEW},-")
    value.update(method="compose-image", old_bot_image="", app_restore=restore)
    assert recovery_journal.parse(recovery_journal.render(TXN, value), TXN) == value
    assert recovery_journal.approval_rows(value)[0] == ["shazzzbot", "absent", "", "-", "-"]


@pytest.mark.parametrize(("method", "state", "identifier", "replacement", "image"), [
    ("compose-build", "running", OLD, "-", BOT),
    ("compose-build", "absent", "-", "-", BOT),
    ("compose-build", "absent", "-", OLD, ""),
    ("compose-build", "absent", OLD, "-", ""),
    ("docker-run", "exited", OLD, "-", BOT),
    ("docker-run", "absent", "-", "-", ""),
    ("compose-build", "exited", OLD, "d" * 64, BOT),
    ("compose-build", "exited", OLD, "-", ""),
], ids=["running", "absent-with-image", "absent-with-replacement", "absent-with-original", "non-compose-stopped",
        "non-compose-absent", "replacement", "no-observed-image"])
def test_legacy_approval_refuses_invalid_leave_unchanged_rows(record, method, state, identifier, replacement, image):
    proxy = "shazzzbot-proxy" if method == "docker-run" else "docker-proxy"
    value = approved(record, f"shazzzbot,{state},{image},{identifier},{replacement};{proxy},running,{PROXY},{NEW},-")
    value.update(method=method, old_bot_image="")
    with pytest.raises(ValueError, match=r"^invalid legacy app approval slot$"):
        recovery_journal.render(TXN, value)


@pytest.mark.parametrize("change", [
    {"legacy": "0"}, {"st_ref": ""}, {"app_restore": ""}, {"launch_sha": DIGEST},
    {"committed": "1"}, {"rolled_back": "1"}, {"rolled_back": "1", "app_restore": "done:invalid"},
    {"method": "unknown"},
    {"role": "unknown", "rows": f"shazzzbot-relay,exited,{BOT},{OLD},-"},
    {"role": "relay", "method": "bot-only", "rows": f"shazzzbot,exited,{BOT},{OLD},-"},
    {"legacy_app_approval": f"no|{DIGEST}|x"}, {"legacy_app_approval": "yes|short|x"},
    {"rows": f"shazzzbot-proxy,absent,{PROXY},-,-;shazzzbot,exited,{BOT},{OLD},-"},
    {"rows": f"shazzzbot,exited,{PROXY},{OLD},-;shazzzbot-proxy,absent,{PROXY},-,-"},
    {"rows": f"shazzzbot,absent,{BOT},{OLD},-;shazzzbot-proxy,absent,{PROXY},-,-"},
    {"rows": f"shazzzbot,exited,{BOT},{OLD},{NEW};shazzzbot-proxy,absent,{PROXY},-,-"},
    {"rows": f"shazzzbot,exited,{BOT},{OLD},-;shazzzbot-proxy,absent,{PROXY},-,{OLD}"},
    {"rows": f"shazzzbot,paused,{BOT},{OLD},-;shazzzbot-proxy,absent,{PROXY},-,-"},
    {"rows": f"shazzzbot,exited,{BOT},{OLD},-"},
], ids=["not-legacy", "no-ref", "no-restore", "launch-record", "committed", "rollback-not-done", "rollback-bad-digest",
        "unknown-method", "unknown-role", "relay-bot-only", "declined", "spec", "order", "image",
        "absent-with-original", "retained-with-replacement", "duplicate-id", "state", "missing-slot"])
def test_legacy_app_approval_refuses_inconsistent_rows(record, change):
    change = change.copy()
    rows = change.pop("rows", f"shazzzbot,exited,{BOT},{OLD},-;shazzzbot-proxy,absent,{PROXY},-,-")
    with pytest.raises(ValueError, match="legacy app approval"):
        recovery_journal.render(TXN, {**approved(record, rows), **change})
