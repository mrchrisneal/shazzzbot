import hashlib
import importlib.util
import io
import json
import os
import shlex
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from shazzzbot.helper import footprint, generation_handoff, generations, hooktrust
from tests.test_helper_support import OWNER, legacy_install, make_legacy_install, released, write_generation_identity
from tools import build_helper, setup_files, setup_helper, setup_helper_generation, setup_helper_legacy, setup_schedule

__all__ = ["legacy_install", "released"]

@pytest.mark.parametrize("previous", [False, True])
def test_released_markerless_hook_keeps_its_exact_rollback_bytes(legacy_install, previous):
    version, home, hook = legacy_install
    name = "helper.pyz"
    if previous:
        (home / name).rename(home / "helper.pyz.prev")
        name = "helper.pyz.prev"
    files = [hook, *home.iterdir()]
    before = {path: path.read_bytes() for path in files}
    candidate = setup_helper_legacy.baseline(home, hook, OWNER)
    assert candidate.version == version
    assert candidate.archive == before[home / name]
    assert candidate.config == before[home / "config.json"]
    assert candidate.hook == before[hook]
    assert {path: path.read_bytes() for path in files} == before


def test_released_markerless_config_edits_are_read_without_an_old_flash_pin(legacy_install, tmp_path):
    from tools import setup_helper_only

    _, home, _ = legacy_install
    live = home / "config.json"
    edited = json.loads(live.read_bytes())
    edited["enabled"] = ["tasks", "ups_shutdown"]
    raw = json.dumps(edited).encode()
    setup_files.write_safe(live, raw)
    stage = tmp_path / "candidate"
    stage.mkdir(mode=0o700)
    assert setup_helper_only.capture(home, stage) is False
    assert (stage / "config.previous.json").read_bytes() == raw
    assert setup_helper_only.approved(home, stage) == raw
    setup_helper_only.revalidate(home, stage)


def test_released_hook_refuses_a_different_install_or_launcher_even_with_a_matching_hash(legacy_install):
    _, home, hook = legacy_install
    with pytest.raises(ValueError, match="identity does not match"):
        setup_helper_legacy.baseline(home, hook, "d" * 32)
    good = hook.read_bytes()
    hook.write_bytes(good + b"\n")
    with pytest.raises(ValueError, match="does not match its identity"):
        setup_helper_legacy.baseline(home, hook, OWNER)
    write_generation_identity(home, hook, good + b"\n")
    with pytest.raises(ValueError, match="does not match a released launcher"):
        setup_helper_legacy.baseline(home, hook, OWNER)


def test_released_hook_refuses_an_unreleased_archive_even_if_policy_pins_it(legacy_install):
    _, home, hook = legacy_install
    primary = home / "helper.pyz"
    primary.rename(home / "helper.pyz.prev")
    setup_files.write_safe(primary, b"unreleased")
    policy_path = home / "policy.json"
    policy = json.loads(policy_path.read_bytes())
    policy["previous_sha256"] = policy["sha256"]
    policy["sha256"] = hashlib.sha256(primary.read_bytes()).hexdigest()
    setup_files.write_safe(policy_path, json.dumps(policy).encode())
    with pytest.raises(ValueError, match="policy selects an unreleased archive"):
        setup_helper_legacy.baseline(home, hook, OWNER)


def test_released_baseline_requires_the_original_manifest_and_private_config(legacy_install):
    _, home, hook = legacy_install
    manifest = home / "helper-unraid.json"
    config = home / "config.json"
    original = manifest.read_bytes()
    setup_files.write_safe(manifest, original + b" ")
    with pytest.raises(ValueError, match="bundle does not match a release"):
        setup_helper_legacy.baseline(home, hook, OWNER)
    setup_files.write_safe(manifest, original)
    config.chmod(0o644)
    with pytest.raises(ValueError, match="root-owned and private"):
        setup_helper_legacy.baseline(home, hook, OWNER)


def _replay_setup(tmp_path, app, home, hook, snapshot, *, committed, flat_stage=None, extra=""):
    driver = tmp_path / "replay-driver.py"
    driver.write_text("""\
import os
import sys
from pathlib import Path
sys.path.insert(0, os.environ["SETUP_HOME"])
from shazzzbot.helper import footprint
from tools import setup_files
footprint.HOOK = Path(os.environ["HOOK_DIR"]) / "script"
footprint.WORK = Path(os.environ["WORK_ROOT"])
footprint.open_home = lambda path: setup_files.opened(path, directory=True)
mode, *args = sys.argv[1:]
if mode == "inspect":
    from tools import setup_helper_only
    setup_helper_only.main(args)
elif mode == "transaction":
    from tools import setup_helper_transaction
    setup_helper_transaction.main(args)
else:
    from tools import setup_manage
    setup_manage.manage(args)
""")
    script = """\
set -euo pipefail
source "$SETUP_HOME/tools/setup_prereqs.sh"
source "$SETUP_HOME/tools/setup_install_helper.sh"
source "$SETUP_HOME/tools/setup_helper_only.sh"
source "$SETUP_HOME/tools/setup_journal.sh"
DEFAULT_HELPER_DIR=/mnt/user/appdata/shazzzbot-helper
DEFAULT_HOOK_DIR=/boot/config/plugins/user.scripts/scripts/shazzzbot-helper
helper_inspect() { "$PYTHON" -I -B "$DRIVER" inspect "$@"; }
helper_transaction() { "$PYTHON" -I -B "$DRIVER" transaction "$@"; }
fs() { "$PYTHON" -I -B "$DRIVER" fs "$@"; }
helper_update_lock() { exec 8>>"$WORK_ROOT/socket/update.lock"; flock -n 8; }
say() { printf '%s\\n' "$*"; }
warn() { say "$*" >&2; }
die() { warn "$*"; exit 1; }
HELPER_CHANGED=1 HELPER_WAS_RUNNING=0
""" + extra + """
if [ -n "$FLAT_STAGE" ]; then
  HELPER=yes HELPER_STAGE="" HELPER_BUNDLE="$FLAT_STAGE" HELPER_PREFLIGHT_DONE=1 SRC="$SETUP_HOME" UNATTENDED=1
  temp_in() { TMPF="$(mktemp "$@")"; }
  helper_platform_bundle() { cp -- "$FLAT_STAGE"/* "$1"/; }
  bounded() { [ "${*: -1}" != --check ] || exit 92; "$@"; }
  backup_now() { exit 91; }
  stop_helper() { exit 90; }
  prepare_helper_bundle
elif [ "$HELPER_ONLY" = 1 ]; then helper_only_replay
elif [ "$COMMITTED" = 1 ]; then finish_helper_generation
else prepare_helper_recovery; fi
"""
    env = {**os.environ, "PYTHON": sys.executable, "SETUP_HOME": str(Path(__file__).resolve().parents[1]),
           "APP_DIR": str(app or ""), "HELPER_DIR": str(home), "HOOK_DIR": str(hook.parent),
           "WORK_ROOT": str(tmp_path / "work"), "DRIVER": str(driver), "BACKUP_PATH": str(snapshot),
           "BACKUP_ROOT": str(snapshot.parent), "HELPER_RUNTIME": str(home / "helper.pyz"), "ROLE": "bot",
           "METHOD": "bot-only", "INSTALL_ID": OWNER, "DOCKER_SOCK": "/var/run/docker.sock", "ST_REF": "v1.0.0",
           "OLD_BOT_IMAGE": "", "OLD_PROXY_IMAGE": "", "SERVICE_CHANGED": "0", "RECOVERING_SETS": "1",
           "HELPER_ONLY": str(int(app is None)), "COMMITTED": str(int(committed)), "FLAT_STAGE": str(flat_stage or ""),
           "SHAZZZBOT_HELPER_APP": "", "SHAZZZBOT_BOT_INSTALL_ID": ""}
    try:
        return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=25, check=False)
    except subprocess.TimeoutExpired as error:
        pytest.fail(f"Recovery command timed out. Last output: {(error.stderr or b'')[-3000:]!r}")


@pytest.mark.parametrize("helper_only", [False, True])
@pytest.mark.parametrize("case", [
    pytest.param("boot-rollback", marks=[
        pytest.mark.transition("helper-trust", 0, 2, "rollback"),
        pytest.mark.transition("generation-handoff", "absent", 1, "rollback"),
    ]),
    pytest.param("boot-commit", marks=[
        pytest.mark.transition("helper-trust", 0, 2, "forward"),
        pytest.mark.transition("generation-handoff", "absent", 1, "forward"),
    ]),
    "setup-mismatch", "commit-corrupt",
    "format-one-boot", "format-one-setup", "format-one-commit", "format-one-commit-edit",
    "finalized-without-commit", "commit-without-ready-identity", "changed-predecessor",
])
def test_released_install_cutover_replays_from_the_durable_decision(
    legacy_install, tmp_path, monkeypatch, helper_only, case,
):
    from shazzzbot.helper import recovery_journal
    from tests.setup_data_support import values as journal_values
    from tests.test_helper_support import hook_bytes
    from tools import setup_helper_only, setup_helper_transaction, setup_transaction

    _, home, hook = legacy_install
    committed = case in {"boot-commit", "commit-corrupt", "format-one-commit", "format-one-commit-edit",
                         "commit-without-ready-identity"}
    format_one = case.startswith("format-one")
    work = tmp_path / "work"
    (work / "socket").mkdir(mode=0o750, parents=True)
    monkeypatch.setattr(footprint, "WORK", work)
    config = json.loads((home / "config.json").read_bytes())
    config["socket"] = str(work / "socket/helper.sock")
    old_cfg = json.dumps(config).encode()
    setup_files.write_safe(home / "config.json", old_cfg)
    mirror = old_cfg
    if format_one:
        flat = home / "helper.pyz"
        with zipfile.ZipFile(flat, "a") as binary:
            binary.writestr("TRUST_FORMAT", "1\n")
        write_generation_identity(
            home, hook, hook_bytes(home, hook, old_cfg, [hashlib.sha256(flat.read_bytes()).hexdigest()]),
        )
        setup_files.write_safe(home / "config.pinned.json", old_cfg)
        if case == "format-one-setup":
            mirror = old_cfg + b"\n"
            setup_files.write_safe(home / "config.json", mirror)
        else:
            mirror = None
            (home / "config.json").unlink()
        assert setup_helper.launch_config(home / "config.json") == config
    previous = hook.read_bytes()
    original = (home / ".identity.json").read_bytes()
    archive = (home / "helper.pyz").read_bytes()
    monkeypatch.setenv("SHAZZZBOT_HELPER_HOOK_DIR", str(hook.parent))
    monkeypatch.setenv("SHAZZZBOT_INSTALL_ID", OWNER)
    monkeypatch.setenv("SHAZZZBOT_HELPER_INSTALLING", "1")
    app = None if helper_only else tmp_path / "bot app"
    if app is not None:
        app.mkdir(mode=0o700)
    transactions = home / "transactions"
    transactions.mkdir(mode=0o700)
    if helper_only:
        monkeypatch.setenv("SHAZZZBOT_HELPER_HOME", str(home))
        info = home.stat()
        monkeypatch.setenv("SHAZZZBOT_HELPER_INODE", json.dumps([info.st_dev, info.st_ino]))
        root = transactions
    else:
        root = tmp_path / "backup-root"
        root.mkdir(mode=0o700)
    snapshot = setup_transaction.snapshot(app, home, root, 5)
    setup_files.write_safe(transactions / "pending", (str(snapshot) + "\n").encode())
    stage = tmp_path / "candidate"
    build_helper.bundle(stage, "v" + build_helper.version(), "a" * 40)
    for path in stage.iterdir():
        path.chmod(0o600)
    assert setup_helper_generation.candidate_format(stage / "helper.pyz") == 2
    assert setup_helper_only.capture(home, stage) == (case == "format-one-setup")

    def trial(root, descriptor, identifier):
        assert root == home and identifier == OWNER
        assert hook.read_bytes() == previous and (home / "helper.pyz").read_bytes() == archive
        with footprint.open_home(home) as fd:
            assert generations.select(fd, descriptor)[1] == (mirror or old_cfg)

    monkeypatch.setattr(setup_helper, "trial", trial)

    def cutover():
        setup_helper_generation.install(home, hook, snapshot, app, stage, OWNER,
                                        helper_only=helper_only, was_running=False, enable=False, start_now=False)

    if case == "setup-mismatch":
        replace = setup_transaction.replace

        def interrupt_at_identity(folder, area, name, *args, **kwargs):
            if (area, name) == ("helper", ".identity.json"):
                raise InterruptedError("stopped before identity publication")
            return replace(folder, area, name, *args, **kwargs)

        with monkeypatch.context() as cutover_fs:
            cutover_fs.setattr(setup_transaction, "replace", interrupt_at_identity)
            with pytest.raises(InterruptedError, match="before identity publication"):
                cutover()
    else:
        cutover()
    provisional = hook.read_bytes()
    trust = hooktrust.parse_hook(provisional, str(home), str(hook), install_id=OWNER)
    assert trust["PENDING"] and trust["PRIOR"]["archive_format"] == int(format_one)
    if mirror is None:
        assert not (home / "config.json").exists()
    else:
        assert (home / "config.json").read_bytes() == mirror
    assert (home / "helper.pyz").read_bytes() == archive
    assert (transactions / "pending").exists()
    with pytest.raises(ValueError, match="open transaction"):
        setup_helper_generation.prune(home)
    record = transactions / hooktrust.HANDOFF
    saved_record = record.read_bytes()
    if case == "boot-commit":
        record.unlink()
        with pytest.raises(ValueError, match="no recovery record"):
            setup_helper_generation.finish(home, hook)
        assert (transactions / "pending").exists() and hook.read_bytes() == provisional
        setup_files.write_safe(record, saved_record)

    if helper_only:
        setup_helper_transaction.recovery(snapshot, ["1", "0", str(int(committed)), ""])
    else:
        fields = journal_values(app_dir=str(app), backup_root=str(root), helper_dir=str(home),
                                hook_dir=str(hook.parent), install_id=OWNER, helper_changed="1",
                                committed=str(int(committed)))
        setup_files.write_safe(root / ("journal." + snapshot.name), recovery_journal.render(snapshot.name, fields))

    if case in {"setup-mismatch", "format-one-setup"}:
        if case == "setup-mismatch":
            assert (home / ".identity.json").read_bytes() == original
            with pytest.raises(ValueError, match="launcher changed"):
                setup_helper.launch_config(home / "config.json")
            setup_files.write_safe(home / ".identity.json", original + b"\n")
            with pytest.raises(ValueError, match="differ from the recorded cutover"):
                setup_helper_generation.recovery_process(home, snapshot, app, "signal")
            setup_files.write_safe(home / ".identity.json", original)
        result = _replay_setup(tmp_path, app, home, hook, snapshot, committed=False)
        assert result.returncode == 0, result.stdout + result.stderr
        assert hook.read_bytes() == previous and (home / ".identity.json").read_bytes() == original
        assert (home / "helper.pyz").read_bytes() == archive and not record.exists()
        assert (home / "config.json").read_bytes() == old_cfg
        if case == "format-one-setup":
            assert [path.read_bytes() for path in home.glob("config.draft.*.json")] == [mirror]
        if helper_only:
            assert not (transactions / "pending").exists()
        return

    if case == "commit-corrupt":
        setup_files.write_safe(record, b"{")
        identity = (home / ".identity.json").read_bytes()
        result = _replay_setup(tmp_path, app, home, hook, snapshot, committed=True)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "Cannot verify the committed helper handoff" in result.stderr
        commands = [line.removeprefix("To resume recovery, run ") for line in result.stderr.splitlines()
                    if line.startswith("To resume recovery, run ")]
        installer = Path(__file__).resolve().parents[1] / "setup.sh"
        expected = ["env", f"SHAZZZBOT_HELPER_DIR={home}", f"SHAZZZBOT_HELPER_HOOK_DIR={hook.parent}"]
        if helper_only:
            expected += ["bash", str(installer), "--helper-only"]
        else:
            expected += [f"SHAZZZBOT_BACKUP_DIR={root}", "bash", str(installer), "--role", "bot", "--dir", str(app)]
        assert len(commands) == 1 and shlex.split(commands[0]) == expected
        assert hook.read_bytes() == provisional and (home / ".identity.json").read_bytes() == identity
        assert record.read_bytes() == b"{" and (transactions / "pending").exists()
        setup_files.write_safe(record, saved_record)
        retry = _replay_setup(tmp_path, app, home, hook, snapshot, committed=True)
        assert retry.returncode == 0, retry.stdout + retry.stderr
        assert hook.read_bytes() == generation_handoff.selector_state(provisional, pending=False)
        assert not (transactions / "pending").exists() and not record.exists()
        return

    def directory(path):
        with setup_files.opened(path, directory=True) as fd:
            return os.dup(fd)

    refusal = {
        "finalized-without-commit": "uncommitted helper handoff has a finalized selector",
        "commit-without-ready-identity": "helper cutover was not ready before commit",
        "changed-predecessor": "released helper predecessor files changed",
    }.get(case)
    if refusal is not None:
        if case == "finalized-without-commit":
            write_generation_identity(home, hook, generation_handoff.selector_state(provisional, pending=False))
        elif case == "commit-without-ready-identity":
            setup_files.write_safe(home / ".identity.json", original)
        else:
            policy = home / "policy.json"
            setup_files.write_safe(policy, policy.read_bytes() + b"\n")
        files = (hook, *home.rglob("*"), *snapshot.parent.rglob("*"))
        before = {path: path.read_bytes() for path in files if path.is_file()}
        predecessor = []
        with footprint.open_home(home) as fd, pytest.raises(ValueError) as refused:
            generation_handoff.replay_generation(
                fd, home, hook, read=footprint.read_at, directory=directory, write=setup_files.write_at,
                on_predecessor=predecessor.append,
            )
        assert str(refused.value) == refusal
        files = (hook, *home.rglob("*"), *snapshot.parent.rglob("*"))
        assert {path: path.read_bytes() for path in files if path.is_file()} == before
        assert predecessor == []
        return

    if committed:
        later_edit = old_cfg + b"\n" if case == "format-one-commit-edit" else None
        if later_edit is not None:
            setup_files.write_safe(home / "config.json", later_edit)
        if helper_only:
            program = provisional[provisional.index(b"#!/usr/bin/env python3"):
                                  provisional.rindex(b"SHAZZZBOT_HELPER_PY")]
            source = tmp_path / "helper_boot_test.py"
            source.write_bytes(program)
            spec = importlib.util.spec_from_file_location("helper_boot_test", source)
            embedded = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(embedded)
            with footprint.open_home(home) as fd:
                assert embedded.replay_generation(
                    fd, home, hook, read=footprint.read_at, directory=directory, write=setup_files.write_at,
                ) is True
        setup_helper_generation.finish(home, hook)
        setup_helper_generation.finish(home, hook)
        assert hook.read_bytes() == generation_handoff.selector_state(provisional, pending=False)
        assert not (transactions / "pending").exists()
        assert (home / "config.json").read_bytes() == (later_edit or old_cfg)
        assert setup_helper_only.current(home, stage) == (later_edit is None)
    else:
        predecessor = []
        with footprint.open_home(home) as fd:
            assert generation_handoff.replay_generation(
                fd, home, hook, read=footprint.read_at, directory=directory, write=setup_files.write_at,
                on_predecessor=predecessor.append,
            ) is False
        assert predecessor == [previous]
        assert hook.read_bytes() == previous and (home / ".identity.json").read_bytes() == original
        assert (transactions / "pending").exists()
        assert (home / "config.json").read_bytes() == old_cfg
        setup_helper_generation.clear_rollback(home, snapshot)
        setup_helper_generation.clear_rollback(home, snapshot)


@pytest.mark.parametrize(("fault", "message"), [
    ("none", None),
    ("pending-selector", "previous helper selector changed"),
    ("wrong-generation", "previous helper selector changed"),
    ("changed-entry", "helper generation entry changed"),
])
def test_format_two_predecessor_requires_its_exact_committed_selector_and_entry(legacy_install, fault, message):
    _, home, hook = legacy_install
    binary = io.BytesIO()
    with zipfile.ZipFile(binary, "w") as archive:
        archive.writestr("TRUST_FORMAT", "2\n")
    raw = binary.getvalue()
    source = build_helper.entry_source(Path(__file__).resolve().parents[1] / "shazzzbot-helper-unraid.py")
    with footprint.open_home(home) as fd:
        descriptor = generations.stage(fd, raw, (home / "config.json").read_bytes(), hashlib.sha256(raw).hexdigest(),
                                       archive_format=2, bundle=(source, b"{}"))
        previous = setup_schedule.generation_hook(home, hook, source, OWNER, descriptor, None,
                                                  pending=fault == "pending-selector")
        write_generation_identity(home, hook, previous)
        if fault == "wrong-generation":
            descriptor = {**descriptor, "config_sha256": "0" * 64}
        elif fault == "changed-entry":
            entry = home / "generations" / descriptor["id"] / "shazzzbot-helper-unraid.py"
            setup_files.write_safe(entry, source + b"\n")
        before = {path: path.read_bytes() for path in (hook, *home.rglob("*")) if path.is_file()}
        args = (fd, home, hook, OWNER, previous, descriptor, {}, footprint.read_at)
        if message is None:
            assert generation_handoff.verify_predecessor(*args) is None
        else:
            with pytest.raises(ValueError) as refused:
                generation_handoff.verify_predecessor(*args)
            assert str(refused.value) == message
    assert {path: path.read_bytes() for path in (hook, *home.rglob("*")) if path.is_file()} == before


def test_released_rollback_child_does_not_inherit_the_update_lock(legacy_install, monkeypatch, tmp_path):
    from unittest.mock import Mock

    _, home, hook = legacy_install
    config, archive = home / "config.json", home / "helper.pyz"
    child = SimpleNamespace(pid=42, poll=lambda: None)
    process = Mock(return_value=child)
    monkeypatch.setattr(setup_helper.subprocess, "Popen", process)
    monkeypatch.setattr(setup_helper, "_process", lambda *_args, **_kw: 1)
    path = tmp_path / "update.lock"
    with path.open("wb") as lock:
        monkeypatch.setenv("SHAZZZBOT_HELPER_UPDATE_LOCK_FD", str(lock.fileno()))
        monkeypatch.setattr(hooktrust, "update_lock", lambda _path, inherited: os.dup(int(inherited)))
        setup_helper.start(hook, config, archive)
        assert not lock.closed
    assert process.call_args.args == (["/bin/bash", str(hook)],)
    assert process.call_args.kwargs["pass_fds"] == ()
    assert "SHAZZZBOT_HELPER_UPDATE_LOCK_FD" not in process.call_args.kwargs["env"]


def _released_helper_snapshot(home, hook, monkeypatch):
    from tools import setup_helper_transaction, setup_transaction

    monkeypatch.setenv("SHAZZZBOT_HELPER_HOOK_DIR", str(hook.parent))
    monkeypatch.setenv("SHAZZZBOT_INSTALL_ID", OWNER)
    monkeypatch.setenv("SHAZZZBOT_HELPER_INSTALLING", "1")
    monkeypatch.setenv("SHAZZZBOT_HELPER_HOME", str(home))
    monkeypatch.setenv("SHAZZZBOT_HELPER_APP", "")
    info = home.stat()
    monkeypatch.setenv("SHAZZZBOT_HELPER_INODE", json.dumps([info.st_dev, info.st_ino]))
    snapshot = setup_transaction.snapshot(None, home, home / "transactions", 5)
    setup_helper_transaction.pending(home, snapshot)
    return snapshot


@pytest.mark.transition("helper-recovery", "absent", 1, "refusal")
def test_released_helper_pending_after_drain_keeps_marker_and_backup(legacy_install, tmp_path, monkeypatch):
    _, home, hook = legacy_install
    snapshot = _released_helper_snapshot(home, hook, monkeypatch)
    before = {path: path.read_bytes() for path in (hook, *home.rglob("*")) if path.is_file()}

    result = _replay_setup(tmp_path, None, home, hook, snapshot, committed=False)

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.splitlines() == [
        ("This interrupted setup changed the host helper before it recorded whether the helper was running. "
         "The helper and its backup were left unchanged. To verify the backup and restore it, run: "
         f"SHAZZZBOT_HELPER_DIR={home} SHAZZZBOT_HELPER_HOOK_DIR={hook.parent} "
         f"bash {Path(__file__).resolve().parents[1]}/setup.sh --helper-only --recover"),
    ]
    assert {path: path.read_bytes() for path in (hook, *home.rglob("*")) if path.is_file()} == before


RECOVER = """
RECOVER=1 UNATTENDED=0
interactive() { [ "$ANSWER" != none ]; }
confirm() { [ -z "${DURING_PROMPT:-}" ] || eval "$DURING_PROMPT"; [ "$ANSWER" = y ]; }
resume_helper() { : > "$WORK_ROOT/started"; }
helper_running() { [ -e "$WORK_ROOT/started" ]; }
"""


def _scheduled_install(released, tmp_path, monkeypatch, *, row, mode=0o600):
    hook_dir = tmp_path / "user.scripts/scripts/shazzzbot-helper"
    monkeypatch.setattr(footprint, "WORK", tmp_path / "work")
    _, home, hook = make_legacy_install(released, tmp_path, monkeypatch, hook_dir / "script", active=True)
    hook.chmod(0o700)
    if row is not None:
        schedule = hook_dir.parent.parent / "schedule.json"
        schedule.write_text(json.dumps({"shazzzbot-helper": row}))
        schedule.chmod(mode)
    return home, hook


BOOT_ROW = "BOOT"


def _row(tmp_path, row):
    return {"frequency": "boot", "script": str(tmp_path / "user.scripts/scripts/shazzzbot-helper/script")} \
        if row == BOOT_ROW else row


def _tree(home, hook):
    return {path: path.read_bytes() for path in (hook, *home.rglob("*")) if path.is_file()}


@pytest.mark.transition("helper-recovery", "absent", 1, "forward")
@pytest.mark.parametrize(("answer", "started"), [("y", True), ("n", False)])
def test_recover_restores_a_released_helper_and_asks_before_start(released, tmp_path, monkeypatch, answer, started):
    home, hook = _scheduled_install(released, tmp_path, monkeypatch, row=_row(tmp_path, BOOT_ROW))
    snapshot = _released_helper_snapshot(home, hook, monkeypatch)
    (tmp_path / "work/socket").mkdir(parents=True)
    monkeypatch.setenv("ANSWER", answer)

    result = _replay_setup(tmp_path, None, home, hook, snapshot, committed=False, extra=RECOVER)

    assert result.returncode == 0, result.stderr
    assert "Helper recovery complete." in result.stdout
    assert (tmp_path / "work/started").exists() is started
    assert not (home / "transactions/pending").exists()


@pytest.mark.transition("helper-recovery", "absent", 1, "forward")
@pytest.mark.parametrize(("row", "mode"), [(None, 0o600), ({"frequency": "boot", "script": "/elsewhere/script"}, 0o600),
                                           ({"frequency": "daily", "script": "SAME"}, 0o600), (BOOT_ROW, 0o644)],
                         ids=["absent", "elsewhere", "daily", "public-schedule"])
def test_recover_leaves_a_helper_stopped_when_its_schedule_row_is_off_or_changed(released, tmp_path, monkeypatch, row,
                                                                                  mode):
    if isinstance(row, dict) and row["script"] == "SAME":
        row = {**row, "script": str(tmp_path / "user.scripts/scripts/shazzzbot-helper/script")}
    home, hook = _scheduled_install(released, tmp_path, monkeypatch, row=_row(tmp_path, row), mode=mode)
    snapshot = _released_helper_snapshot(home, hook, monkeypatch)
    (tmp_path / "work/socket").mkdir(parents=True)
    monkeypatch.setenv("ANSWER", "y")

    result = _replay_setup(tmp_path, None, home, hook, snapshot, committed=False, extra=RECOVER)

    assert result.returncode == 0, result.stderr
    assert "restored but not started: its startup schedule entry is off or changed" in result.stdout
    assert not (tmp_path / "work/started").exists()
    assert not (home / "transactions/pending").exists()


@pytest.mark.transition("helper-recovery", "absent", 1, "refusal")
@pytest.mark.parametrize("row", [BOOT_ROW, None], ids=["startable", "not-startable"])
def test_recover_without_an_answer_changes_nothing(released, tmp_path, monkeypatch, row):
    home, hook = _scheduled_install(released, tmp_path, monkeypatch, row=_row(tmp_path, row))
    snapshot = _released_helper_snapshot(home, hook, monkeypatch)
    (tmp_path / "work/socket").mkdir(parents=True)
    monkeypatch.setenv("ANSWER", "none")
    before = _tree(home, hook)

    result = _replay_setup(tmp_path, None, home, hook, snapshot, committed=False, extra=RECOVER)

    assert result.returncode == 1
    assert "--recover needs an answer; run it in a terminal. Nothing was changed." in result.stderr
    assert _tree(home, hook) == before


@pytest.mark.transition("helper-recovery", "absent", 1, "refusal")
def test_recover_refuses_when_the_schedule_changes_during_the_prompt(released, tmp_path, monkeypatch):
    home, hook = _scheduled_install(released, tmp_path, monkeypatch, row=_row(tmp_path, BOOT_ROW))
    snapshot = _released_helper_snapshot(home, hook, monkeypatch)
    (tmp_path / "work/socket").mkdir(parents=True)
    monkeypatch.setenv("ANSWER", "y")
    monkeypatch.setenv("DURING_PROMPT", f"chmod 644 {hook.parent.parent.parent / 'schedule.json'}")
    before = _tree(home, hook)

    result = _replay_setup(tmp_path, None, home, hook, snapshot, committed=False, extra=RECOVER)

    assert result.returncode == 1
    assert "The helper backup changed while setup checked it. Nothing was changed." in result.stderr
    assert _tree(home, hook) == before
    assert not (tmp_path / "work/started").exists()


@pytest.mark.transition("helper-recovery", "absent", 1, "refusal")
def test_recover_retry_refuses_helper_files_changed_after_approval(released, tmp_path, monkeypatch):
    home, hook = _scheduled_install(released, tmp_path, monkeypatch, row=_row(tmp_path, BOOT_ROW))
    snapshot = _released_helper_snapshot(home, hook, monkeypatch)
    (tmp_path / "work/socket").mkdir(parents=True)
    monkeypatch.setenv("ANSWER", "y")
    crash = RECOVER + 'resume_helper() { exit 7; }\n'
    assert _replay_setup(tmp_path, None, home, hook, snapshot, committed=False, extra=crash).returncode == 7
    config = json.loads((home / "config.json").read_bytes())
    setup_files.write_safe(home / "config.json", json.dumps({**config, "log_level": "debug"}).encode())

    result = _replay_setup(tmp_path, None, home, hook, snapshot, committed=False, extra=RECOVER)

    assert result.returncode == 1
    assert "The helper files changed after their recovery was approved. Recovery stays pending." in result.stderr
    assert not (tmp_path / "work/started").exists()
    assert (home / "transactions/pending").exists()


@pytest.mark.transition("helper-recovery", "absent", 1, "refusal")
@pytest.mark.parametrize("tamper", ["archive", "owner"])
def test_recover_refuses_an_unproven_helper_before_any_change(released, tmp_path, monkeypatch, tamper):
    home, hook = _scheduled_install(released, tmp_path, monkeypatch, row=None)
    snapshot = _released_helper_snapshot(home, hook, monkeypatch)
    (tmp_path / "work/socket").mkdir(parents=True)
    monkeypatch.setenv("ANSWER", "y")
    if tamper == "archive":
        setup_files.write_safe(home / "helper.pyz", b"not a released archive")
    else:
        identity = json.loads((home / ".identity.json").read_bytes())
        setup_files.write_safe(home / ".identity.json", json.dumps({**identity, "install_id": "b" * 32}).encode())
    before = _tree(home, hook)

    result = _replay_setup(tmp_path, None, home, hook, snapshot, committed=False, extra=RECOVER)

    assert result.returncode == 1
    assert ("Nothing was changed." if tamper == "archive" else "belongs to another installation") in result.stderr
    assert _tree(home, hook) == before


def test_full_setup_checks_a_local_bundle_before_any_install_state():
    main = (Path(__file__).resolve().parents[1] / "setup.sh").read_text().split("\n  select_helper\n", 1)[1]
    staged = main.index("prepare_helper_bundle")
    assert staged < main.index("guard_switch") < main.index("layout_activate")
    assert '[ -n "$HELPER_BUNDLE" ]' in main[:staged]


@pytest.mark.transition("flat-helper-trust", 0, 1, "refusal")
def test_local_flat_candidate_cannot_select_a_released_rollback_archive(legacy_install, tmp_path, monkeypatch):
    from tools import setup_helper_transaction

    _, home, hook = legacy_install
    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    config = home / "config.json"
    value = json.loads(config.read_bytes())
    value["socket"] = str(work / "socket/helper.sock")
    setup_files.write_safe(config, json.dumps(value).encode())
    snapshot = _released_helper_snapshot(home, hook, monkeypatch)
    setup_helper_transaction.pending(home, commit=True)
    stage = work / "flat"
    stage.mkdir(mode=0o700)
    build_helper.bundle(stage, "v" + build_helper.version(), "a" * 40, trust_format=1)
    for path in stage.iterdir():
        path.chmod(0o600)
    before = {path: path.read_bytes() for path in (hook, *home.rglob("*")) if path.is_file()}

    result = _replay_setup(tmp_path, None, home, hook, snapshot, committed=False, flat_stage=stage)

    assert result.returncode == 1
    assert result.stderr.splitlines()[-1] == (
        "This helper bundle uses the old flat layout, which cannot update a v1.0.0 helper. Run the published "
        "installer without --helper-bundle, or build a bundle with: python3 tools/build_helper.py --bundle-dir DIR "
        "--revision COMMIT")
    assert not (stage / "rollback.pyz").exists()
    assert {path: path.read_bytes() for path in (hook, *home.rglob("*")) if path.is_file()} == before
