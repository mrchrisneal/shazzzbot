import json
from pathlib import Path

import pytest

from tests.released_support import relocate_upgrade_work
from tests.setup_shkit import env, run
from tests.test_setup_journal_legacy_app import (
    BOT,
    PROXY,
    _case,
    _cut_missing,
    _docker_model,
    _missing_case,
    _mutations,
    _replacement,
    _rewrite_model,
    _row,
    _seam,
    _state,
    _trace,
    _tty,
)
from tools import setup_journal, setup_transaction

__all__ = ["env"]

RESTORE = '  HOLD_LOCK=1 app_restore_files restore-apply || return 1\n'


def case(env, tmp_path, monkeypatch, role, kept, running=(), method="compose-build"):
    app, backups, folder, prior, rows = _case(env, tmp_path, monkeypatch, method, role)
    manifest = setup_transaction.manifest(folder)
    _, slots = setup_journal.launch_slots(role, method)
    for slot, row in zip(slots, rows, strict=True):
        if slot in kept:
            manifest["images"]["proxy" if slot == "docker-proxy" else "bot"] = ""
            row["state"] = kept[slot]
            if row["state"] == "exited":
                row["finished"] = "2000-01-02T00:00:00.123456789Z"
        elif slot in running:
            row["state"] = "running"
    setup_transaction.save(folder, manifest)
    return app, backups, folder, prior, [row for row in rows if row["state"] != "absent"]


def model(env, folder, rows):
    root = _docker_model(env, folder, rows)
    relocate_upgrade_work(root / "bundle", root / "work")
    return root


@pytest.mark.transition("legacy-stopped-compose-no-image", "absent", (2, 3, 4), "forward")
@pytest.mark.parametrize(("role", "method", "kept", "running", "started", "probed"), [
    ("bot", "compose-build", {"shazzzbot": "exited"}, (), [PROXY], [PROXY]),
    ("bot", "compose-image", {"shazzzbot": "exited"}, ("docker-proxy",), [], [PROXY]),
    ("bot", "compose-build", {"docker-proxy": "exited"}, ("shazzzbot",), [], [BOT]),
    ("bot", "compose-image", {"shazzzbot": "exited", "docker-proxy": "created"}, (), [], []),
    ("relay", "compose-image", {"relay": "exited"}, (), [], []),
    ("relay", "compose-build", {"relay": "created"}, (), [], []),
], ids=["start-recorded-proxy", "running-proxy", "running-bot", "both-kept", "relay-exited", "relay-created"])
def test_recovery_restores_files_and_leaves_unrecorded_compose_slots_stopped(
    env, tmp_path, monkeypatch, role, method, kept, running, started, probed,
):
    app, backups, folder, prior, rows = case(env, tmp_path, monkeypatch, role, kept, running, method)
    root = model(env, folder, rows)
    result = _tty(env, role, answer="y")

    assert result.returncode == 0, result.stdout + result.stderr
    slot_names = ", ".join(reversed(kept))
    choice = " and start docker-proxy" if started else ""
    assert f"Restore the previous files and leave {slot_names} stopped{choice}? [y/N]" in result.stderr
    trace = _trace(root)
    assert _mutations(trace) == [["start", identifier] for identifier in started]
    assert [call[1] for call in trace if call[0] == "exec"] == probed
    _, slots = setup_journal.launch_slots(role, method)
    observed = json.loads((root / "legacy-docker.json").read_text())["rows"]
    for slot, row, original in zip(slots, observed, rows, strict=True):
        if slot in kept:
            assert row == original
            assert f"The previous {slot} container was left stopped." in result.stdout
    assert (app / ".env").read_bytes() == prior
    assert not (backups / "pending").exists() and not (backups / f"journal.{folder.name}").exists()


@pytest.mark.transition("legacy-stopped-compose-no-image", "absent", (2, 3, 4), "refusal")
@pytest.mark.parametrize(("fault", "reason"), [
    ("owner", "Cannot verify the previous container"),
    ("created-after", "cannot verify the previous container"),
    ("finished-after", "Docker finish time is outside the creation-to-backup interval"),
    ("finished-before-creation", "Docker finish time is outside the creation-to-backup interval"),
    ("missing-finish", "Docker did not record a finish time"),
    ("invalid-finish", "Docker recorded an invalid finish time"),
    ("rollback", "the container has a transaction or rollback label"),
    ("candidate", "the container has a transaction or rollback label"),
    ("wrong-bind", "previous /data bind differs from its install path"),
])
def test_recovery_refuses_unproven_keep_stopped_slots(env, tmp_path, monkeypatch, fault, reason):
    app, backups, folder, _, rows = case(env, tmp_path, monkeypatch, "relay", {"relay": "exited"})
    row = rows[0]
    if fault == "owner":
        row["config"]["Labels"]["org.shazzzbot.install"] = "b" * 32
    elif fault == "created-after":
        row["created"] = "2099-01-01T00:00:00Z"
    elif fault == "finished-after":
        row["finished"] = "2099-01-01T00:00:00Z"
    elif fault == "finished-before-creation":
        row["finished"] = "1999-01-01T00:00:00Z"
    elif fault == "missing-finish":
        row["finished"] = "0001-01-01T00:00:00Z"
    elif fault == "invalid-finish":
        row["finished"] = "invalid"
    elif fault in {"rollback", "candidate"}:
        label = "org.shazzzbot.rollback" if fault == "rollback" else "org.shazzzbot.txn"
        row["config"]["Labels"][label] = ""
    elif fault == "wrong-bind":
        row["mounts"][0]["Source"] = str(app)
    root = model(env, folder, rows)
    before = _state(app, backups)

    result = _tty(env, "relay")

    assert result.returncode == 1
    assert reason in result.stderr, result.stderr
    assert "[y/N]" not in result.stderr
    assert _state(app, backups) == before
    assert not _mutations(_trace(root))


@pytest.mark.parametrize("phase", ["approval", "restore"])
def test_keep_stopped_recovery_resumes_without_another_prompt(env, tmp_path, monkeypatch, phase):
    app, backups, folder, prior, rows = case(env, tmp_path, monkeypatch, "relay", {"relay": "exited"})
    root = model(env, folder, rows)
    if phase == "approval":
        _cut_missing(root, "approval")
    else:
        _seam(root, "setup_legacy_app.sh", RESTORE,
              '  if [ ! -f "$STUB_ROOT/did-cut" ]; then : > "$STUB_ROOT/did-cut"; kill -KILL "$BASHPID"; fi\n')
    interrupted = _tty(env, "relay", answer="y")
    assert interrupted.returncode == 1 and (root / "did-cut").is_file(), interrupted.stderr
    journal = setup_journal.parse((backups / f"journal.{folder.name}").read_bytes(), folder.name)
    assert journal["old_bot_image"] == ""
    assert journal["legacy_app_approval"].endswith(f"relay,exited,sha256:{BOT},{BOT},-")
    assert ((app / ".env").read_bytes() == prior) is (phase == "restore")

    result = run(env, "--role", "relay", "--recover", "--yes")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "[y/N]" not in result.stderr
    assert "The previous relay container was left stopped." in result.stdout
    assert not (backups / "pending").exists() and (app / ".env").read_bytes() == prior
    assert not _mutations(_trace(root)) and not any(call[0] == "exec" for call in _trace(root))


@pytest.mark.parametrize("change", ["started", "replaced", "image", "rolled-back-started"])
def test_keep_stopped_replay_refuses_a_changed_approved_slot(env, tmp_path, monkeypatch, change):
    _, backups, folder, _, rows = case(env, tmp_path, monkeypatch, "relay", {"relay": "exited"})
    root = model(env, folder, rows)
    if change == "rolled-back-started":
        _seam(root, "setup_journal.sh", "drop_marker() {\n", '  kill -KILL "$BASHPID"\n')
    else:
        _cut_missing(root, "approval")
    interrupted = _tty(env, "relay", answer="y")
    record = backups / f"journal.{folder.name}"
    assert interrupted.returncode == 1 and record.is_file(), interrupted.stderr
    saved = setup_journal.parse(record.read_bytes(), folder.name)
    assert (saved["rolled_back"] == "1") is (change == "rolled-back-started")
    assert (saved["app_restore"].startswith("done:")) is (change == "rolled-back-started")
    pending = (backups / "pending").read_bytes()
    key, value = {"started": ("state", "running"), "replaced": ("id", "b" * 64),
                  "image": ("image", "sha256:" + "b" * 64), "rolled-back-started": ("state", "running")}[change]
    _rewrite_model(root, lambda inventory: inventory["rows"][0].update({key: value}))

    result = run(env, "--role", "relay", "--recover", "--yes")

    assert result.returncode == 1
    assert "The previous relay container changed after approval. App recovery stays pending." in result.stderr
    assert "[y/N]" not in result.stderr
    assert (backups / "pending").read_bytes() == pending
    assert not _mutations(_trace(root)) and not any(call[0] == "exec" for call in _trace(root))


def test_keep_stopped_recovery_rechecks_before_starting_a_recorded_sibling(env, tmp_path, monkeypatch):
    app, backups, folder, prior, rows = case(env, tmp_path, monkeypatch, "bot", {"shazzzbot": "exited"})
    root = model(env, folder, rows)
    source = root / "legacy-docker.json"
    changed = json.loads(source.read_bytes())
    changed["rows"][0]["state"] = "running"
    (root / "changed-docker.json").write_text(json.dumps(changed))
    _seam(root, "setup_legacy_app.sh", RESTORE,
          '  cp "$STUB_ROOT/changed-docker.json" "$STUB_ROOT/legacy-docker.json"\n')

    result = _tty(env, answer="y")

    assert result.returncode == 1
    assert "The previous shazzzbot container changed after approval. App recovery stays pending." in result.stderr
    assert (backups / "pending").is_file() and (app / ".env").read_bytes() == prior
    assert not _mutations(_trace(root))


@pytest.mark.parametrize(("kept", "running", "started", "probed"), [
    ({"shazzzbot": "absent"}, (), [PROXY], [PROXY]),
    ({"docker-proxy": "absent"}, ("shazzzbot",), [], [BOT]),
    ({"shazzzbot": "absent"}, ("docker-proxy",), [], [PROXY]),
    ({"shazzzbot": "absent", "docker-proxy": "absent"}, (), [], []),
], ids=["bot", "proxy-with-running-bot", "bot-with-running-proxy", "both-absent"])
def test_recovery_restores_files_and_leaves_unrecorded_compose_slots_absent(
    env, tmp_path, monkeypatch, kept, running, started, probed,
):
    app, backups, folder, prior, rows = case(env, tmp_path, monkeypatch, "bot", kept, running)
    root = model(env, folder, rows)
    result = _tty(env, answer="y")

    assert result.returncode == 0, result.stdout + result.stderr
    slot_names = ", ".join(reversed(kept))
    choice = ", then start docker-proxy" if started else ""
    assert f"Restore the previous files and leave {slot_names} absent{choice}? [y/N]" in result.stderr
    trace = _trace(root)
    assert _mutations(trace) == [["start", identifier] for identifier in started]
    assert [call[1] for call in trace if call[0] == "exec"] == probed
    observed = json.loads((root / "legacy-docker.json").read_text())["rows"]
    assert [row["id"] for row in observed] == [row["id"] for row in rows]
    for slot in kept:
        assert f"The previous {slot} container is still absent." in result.stdout
    assert (app / ".env").read_bytes() == prior
    assert not (backups / "pending").exists() and not (backups / f"journal.{folder.name}").exists()


def test_recovery_recreates_only_the_recorded_sibling_of_a_keep_absent_slot(env, tmp_path, monkeypatch):
    app, backups, folder, prior, _, root = _missing_case(env, tmp_path, monkeypatch, "compose-image", "bot")
    manifest = setup_transaction.manifest(folder)
    manifest["images"]["bot"] = ""
    setup_transaction.save(folder, manifest)
    _rewrite_model(root, lambda inventory: inventory["rows"].clear())

    result = _tty(env, answer="y")

    assert result.returncode == 0, result.stdout + result.stderr
    prompt = "Restore the previous files and leave shazzzbot absent, then recreate and start docker-proxy? [y/N]"
    assert prompt in result.stderr
    trace = _trace(root)
    create, start = _mutations(trace)
    assert create[0] == "compose" and create[-1] == "docker-proxy" and "--no-deps" in create
    replacement = _replacement("docker-proxy")
    assert start == ["start", replacement]
    assert [call[1] for call in trace if call[0] == "exec"] == [replacement]
    assert "The previous shazzzbot container is still absent." in result.stdout
    assert not (backups / "pending").exists() and (app / ".env").read_bytes() == prior


def occupant(env, app):
    return _row("compose-build", "relay", app, Path(env["SHAZZZBOT_DOCKER_SOCK"]), "relay", BOT)


@pytest.mark.parametrize(("match", "message"), [
    ("owner", "Unexpected install-owned containers. App recovery stays pending."),
    ("project-service", "Cannot verify the previous container for relay."),
    ("name", "Cannot verify the previous container slot relay."),
    ("rollback", "Unexpected transaction-labelled containers. App recovery stays pending."),
    ("transaction", "Unexpected transaction-labelled containers. App recovery stays pending."),
])
def test_keep_absent_recovery_requires_a_free_slot(env, tmp_path, monkeypatch, match, message):
    app, backups, folder, _, _ = case(env, tmp_path, monkeypatch, "relay", {"relay": "absent"})
    row = occupant(env, app)
    labels = row["config"]["Labels"]
    if match != "owner":
        labels["org.shazzzbot.install"] = "b" * 32
    if match != "project-service":
        labels["com.docker.compose.project"] = "different"
    if match != "name":
        row["name"] = "/spare"
    if match in {"rollback", "transaction"}:
        labels["org.shazzzbot.rollback" if match == "rollback" else "org.shazzzbot.txn"] = folder.name
    root = model(env, folder, [row])
    before = _state(app, backups)

    result = _tty(env, "relay")

    assert result.returncode == 1
    assert message in result.stderr, result.stderr
    assert "[y/N]" not in result.stderr
    assert _state(app, backups) == before
    assert not _mutations(_trace(root))


@pytest.mark.parametrize("phase", ["approval-occupant", "restore", "rolled-back-occupant"])
def test_keep_absent_replay_rechecks_the_slot(env, tmp_path, monkeypatch, phase):
    app, backups, folder, prior, rows = case(env, tmp_path, monkeypatch, "relay", {"relay": "absent"})
    root = model(env, folder, rows)
    if phase == "approval-occupant":
        _cut_missing(root, "approval")
    elif phase == "restore":
        _seam(root, "setup_legacy_app.sh", RESTORE,
              '  if [ ! -f "$STUB_ROOT/did-cut" ]; then : > "$STUB_ROOT/did-cut"; kill -KILL "$BASHPID"; fi\n')
    else:
        _seam(root, "setup_journal.sh", "drop_marker() {\n", '  kill -KILL "$BASHPID"\n')
    interrupted = _tty(env, "relay", answer="y")
    record = backups / f"journal.{folder.name}"
    assert interrupted.returncode == 1 and record.is_file(), interrupted.stderr
    saved = setup_journal.parse(record.read_bytes(), folder.name)
    assert saved["legacy_app_approval"].endswith("relay,absent,,-,-")
    assert (saved["rolled_back"] == "1") is (phase == "rolled-back-occupant")
    assert ((app / ".env").read_bytes() == prior) is (phase != "approval-occupant")
    appeared = phase.endswith("occupant")
    if appeared:
        _rewrite_model(root, lambda inventory: inventory["rows"].append(occupant(env, app)))

    result = run(env, "--role", "relay", "--recover", "--yes")

    assert "[y/N]" not in result.stderr
    if appeared:
        assert result.returncode == 1
        assert "The previous relay container changed after approval. App recovery stays pending." in result.stderr
        assert (backups / "pending").is_file()
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "The previous relay container is still absent." in result.stdout
        assert not (backups / "pending").exists() and (app / ".env").read_bytes() == prior
    assert not _mutations(_trace(root)) and not any(call[0] == "exec" for call in _trace(root))


def test_replay_refuses_to_promote_an_observed_image_to_a_recorded_image(env, tmp_path, monkeypatch):
    app, backups, folder, _, rows = case(env, tmp_path, monkeypatch, "relay", {"relay": "exited"})
    root = model(env, folder, rows)
    _cut_missing(root, "approval")
    interrupted = _tty(env, "relay", answer="y")
    assert interrupted.returncode == 1 and (root / "did-cut").is_file(), interrupted.stderr
    record = backups / f"journal.{folder.name}"
    saved = setup_journal.parse(record.read_bytes(), folder.name)
    saved["old_bot_image"] = f"sha256:{BOT}"
    record.write_bytes(setup_journal.render(folder.name, saved))
    before = _state(app, backups)

    result = run(env, "--role", "relay", "--recover", "--yes")

    assert result.returncode == 1
    assert "The recovery journal image IDs differ from the backup. App recovery stays pending." in result.stderr
    assert _state(app, backups) == before
    assert not _mutations(_trace(root))
