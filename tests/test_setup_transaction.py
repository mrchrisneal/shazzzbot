import json
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path

import pytest

from shazzzbot.helper import footprint
from tests import setup_data_support
from tools import setup_data, setup_files, setup_manage, setup_schedule
from tools import setup_transaction as transaction

layout = setup_data_support.layout


def initialized_helper(helper, identifier="a" * 32):
    data = {"format": 1, "install_id": identifier, "hook": str(footprint.HOOK), "hook_sha256": "", "active": False}
    setup_files.write_safe(helper / ".identity.json", json.dumps(data).encode())


@pytest.fixture(autouse=True)
def helper_pool_paths(monkeypatch):
    monkeypatch.setattr(footprint, "open_home", lambda path: setup_files.opened(path, directory=True))


@pytest.fixture
def journal(tmp_path, monkeypatch):
    monkeypatch.setenv("SHAZZZBOT_HELPER_INSTALLING", "1")
    app, helper = (tmp_path / name for name in ("app", "helper"))
    for root in (app, helper):
        root.mkdir(mode=0o700)
    monkeypatch.setenv("SHAZZZBOT_INSTALL_ID", "a" * 32)
    initialized_helper(helper)
    folder = transaction.snapshot(app, helper, tmp_path / "backups", 2)
    return folder, app, helper, None


def test_only_the_write_set_is_restored_and_untouched_helper_updates_survive(journal):
    folder, app, helper, _ = journal
    (app / "compose.yaml").write_bytes(b"old")
    (helper / "helper.pyz").write_bytes(b"old helper")
    transaction.replace(folder, "app", "compose.yaml", b"new")
    transaction.replace(folder, "app", "compose.yaml", b"newer")
    assert (folder / "app/compose.yaml").read_bytes() == b"old"
    (helper / "helper.pyz").write_bytes(b"independent helper update")
    transaction.restore_snapshot(folder, app, helper)
    assert (app / "compose.yaml").read_bytes() == b"old"
    assert (helper / "helper.pyz").read_bytes() == b"independent helper update"






def test_concurrent_edits_are_not_overwritten(journal):
    folder, app, helper, _ = journal
    transaction.replace(folder, "app", "compose.yaml", b"installer")
    (app / "compose.yaml").write_bytes(b"operator")
    with pytest.raises(ValueError, match="outside this transaction"):
        transaction.restore_snapshot(folder, app, helper)
    assert (app / "compose.yaml").read_bytes() == b"operator"


@pytest.mark.parametrize("bad", ["preimage", "live", "metadata"])
def test_restore_validates_all_targets_before_replacing_the_first(journal, bad):
    folder, app, helper, _ = journal
    for name in (".env", "compose.yaml"):
        setup_files.write_safe(app / name, b"original")
        transaction.replace(folder, "app", name, b"changed")
    if bad == "preimage":
        setup_files.write_safe(folder / "app/compose.yaml", b"broken")
    elif bad == "live":
        setup_files.write_safe(app / "compose.yaml", b"outside change")
    else:
        manifest = transaction.manifest(folder)
        manifest["files"]["app/compose.yaml"]["before"]["mode"] = 0o622
        transaction.save(folder, manifest)
    with pytest.raises(ValueError, match="compose.yaml"):
        transaction.plan_restore(folder, app, helper, "app")
    assert (app / ".env").read_bytes() == b"changed"


def test_replay_accepts_a_completed_write_and_deletion_from_the_bound_plan(journal, monkeypatch):
    folder, app, helper, _ = journal
    path = app / ".env"
    setup_files.write_safe(path, b"original")
    path.chmod(0o400)
    transaction.replace(folder, "app", ".env", b"changed")
    transaction.replace(folder, "app", "compose.yaml", b"created")
    expected = transaction.save_restore_plan(folder, app, helper, "app")
    plan = transaction.read_restore_plan(folder, "app", expected)
    remove = transaction.unlink_at

    def interrupted(parent, name):
        remove(parent, name)
        raise InterruptedError

    with monkeypatch.context() as patch:
        patch.setattr(transaction, "unlink_at", interrupted)
        with pytest.raises(InterruptedError):
            transaction.apply_restore(folder, app, helper, "app", plan)
    assert path.read_bytes() == b"original"
    assert path.stat().st_mode & 0o777 == 0o400
    assert not (app / "compose.yaml").exists()
    transaction.apply_restore(folder, app, helper, "app", plan)
    transaction.apply_restore(folder, app, helper, "app", plan, verify=True)


def test_a_bad_helper_backup_does_not_require_a_helper_lease_for_app_recovery(journal, monkeypatch):
    folder, app, helper, _ = journal
    setup_files.write_safe(app / ".env", b"original app")
    setup_files.write_safe(helper / "policy.json", b"original helper")
    transaction.replace(folder, "app", ".env", b"changed app")
    transaction.replace(folder, "helper", "policy.json", b"changed helper")
    (helper / "backups" / folder.name / "helper/policy.json").write_bytes(b"broken")
    with pytest.raises(ValueError, match="policy.json: backup verification failed"):
        transaction.plan_restore(folder, app, helper, "helper")

    def unexpected(*args):
        raise AssertionError("app recovery opened helper storage")

    monkeypatch.setattr(transaction, "helper_home", unexpected)
    plan = transaction.plan_restore(folder, app, helper, "app")
    transaction.apply_restore(folder, app, helper, "app", plan)
    assert (app / ".env").read_bytes() == b"original app"
    assert (helper / "policy.json").read_bytes() == b"changed helper"


def test_restore_rechecks_targets_when_an_edit_arrives_during_publication(journal, monkeypatch):
    folder, app, helper, _ = journal
    for name in (".env", "compose.yaml"):
        setup_files.write_safe(app / name, b"old")
        transaction.replace(folder, "app", name, b"new")
    plan = transaction.plan_restore(folder, app, helper, "app")
    write = transaction.write_at

    def edited(*args, **kwargs):
        write(*args, **kwargs)
        (app / "compose.yaml").write_bytes(b"operator")

    monkeypatch.setattr(transaction, "write_at", edited)
    with pytest.raises(ValueError, match="compose.yaml changed outside"):
        transaction.apply_restore(folder, app, helper, "app", plan)
    assert (app / ".env").read_bytes() == b"old"
    assert (app / "compose.yaml").read_bytes() == b"operator"


def test_recovery_stages_previous_compose_inputs_without_modifying_the_live_files(journal, tmp_path):
    folder, app, helper, _ = journal
    old = {"compose.yaml": b"previous launch", ".env": b"PREVIOUS=1\n", "config.toml": b"config_format = 1\n"}
    for name, data in old.items():
        setup_files.write_safe(app / name, data)
        if name != "config.toml":
            transaction.replace(folder, "app", name, b"changed")
    expected = transaction.save_restore_plan(folder, app, helper, "app")
    stage = tmp_path / "stage"
    stage.mkdir(mode=0o700)
    transaction.stage_restore_launch(folder, app, helper, expected, stage, "compose.yaml", "bot")
    assert {path.name: path.read_bytes() for path in stage.iterdir()} == old
    assert (stage / ".env").stat().st_mode & 0o777 == 0o600
    assert (app / ".env").read_bytes() == b"changed"


def test_regular_replacement_saves_the_same_durable_intent_before_publication(journal, monkeypatch):
    folder, app, _, _ = journal
    original, candidate = b"old configuration", b"new configuration"
    target = app / "compose.yaml"
    target.write_bytes(original)
    actual_write = transaction.write_safe

    def publish(path, data, **kwargs):
        if path == target:
            recorded = transaction.manifest(folder)["files"]["app/compose.yaml"]
            assert recorded["before"]["sha256"] == transaction.digest(original)
            assert recorded["after"] == transaction.digest(candidate)
            assert target.read_bytes() == original
        actual_write(path, data, **kwargs)

    monkeypatch.setattr(transaction, "write_safe", publish)
    transaction.replace(folder, "app", "compose.yaml", candidate)
    assert target.read_bytes() == candidate


def test_seal_records_a_published_file_so_rollback_can_remove_it(journal):
    folder, app, helper, _ = journal
    transaction.watch(folder, "app", "compose.yaml")
    (app / "compose.yaml").write_bytes(b"published configuration")
    transaction.seal(folder, "app", "compose.yaml")
    recorded = transaction.manifest(folder)["files"]["app/compose.yaml"]
    assert recorded == {"before": None, "after": transaction.digest(b"published configuration")}
    transaction.restore_snapshot(folder, app, helper)
    assert not (app / "compose.yaml").exists()


def test_prior_file_dispatch_requires_a_verified_copy_taken_before_the_change(journal, capsys):
    folder, app, _, _ = journal
    transaction.watch(folder, "app", "compose.yaml")
    (app / "compose.yaml").write_bytes(b"candidate")
    manifest = folder / "manifest.json"
    before = manifest.read_bytes()
    for name in ("config.toml", "compose.yaml"):
        with pytest.raises(SystemExit) as refused:
            setup_manage.manage(["prior-file", str(folder), "app", name])
        assert refused.value.code == 1
    assert manifest.read_bytes() == before
    assert (app / "compose.yaml").read_bytes() == b"candidate"
    (app / ".env").write_bytes(b"previous")
    (app / ".env").chmod(0o600)
    transaction.watch(folder, "app", ".env")
    (app / ".env").write_bytes(b"candidate")
    before = manifest.read_bytes()
    args = ["prior-file", str(folder), "app", ".env"]
    assert setup_manage.manage(args) is None
    assert manifest.read_bytes() == before
    assert (app / ".env").read_bytes() == b"candidate"
    assert (folder / "app" / ".env").read_bytes() == b"previous"
    (folder / "app" / ".env").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="backup verification failed"):
        setup_manage.manage(args)
    assert capsys.readouterr() == ("", "")


def test_private_helper_files_restore_only_after_a_helper_mutation(journal):
    folder, app, helper, _ = journal
    transaction.replace(folder, "helper", "policy.json", b"new policy")
    transaction.restore_snapshot(folder, app, helper)
    assert (helper / "policy.json").read_bytes() == b"new policy"
    transaction.restore_snapshot(folder, app, helper, helper_changed=True)
    assert not (helper / "policy.json").exists()


def test_journal_rejects_unknown_paths_versions_and_retention(journal):
    folder, app, helper, _ = journal
    for area, name in (("app", "../../outside"), ("other", "config.json"), ("helper", "foreign")):
        with pytest.raises(ValueError, match="write set"):
            transaction.watch(folder, area, name)
    with pytest.raises(ValueError, match="retention"):
        transaction.snapshot(app, helper, folder.parent, 0)
    value = transaction.manifest(folder)
    value["format"] = 999
    (folder / "manifest.json").write_text(json.dumps(value))
    with pytest.raises(ValueError, match="written by a newer Shazzzbot"):
        transaction.verify_snapshot(folder, app, helper)



@pytest.mark.parametrize(("found", "message"), [
    (1, "backup manifest format is unsupported; no upgrade step is available"),
    (999, "backup manifest was written by a newer Shazzzbot"),
])
def test_retention_keeps_backups_of_another_format_and_still_prunes_valid_ones(journal, capsys, found, message):
    folder, app, helper, _ = journal
    path = app / ".env"
    original, live = b"LOG_LEVEL=info\n", b"LOG_LEVEL=warning\n"
    setup_files.write_safe(path, original)
    transaction.replace(folder, "app", ".env", live)
    valid = transaction.snapshot(app, helper, folder.parent, 100)
    value = transaction.manifest(folder)
    value["format"] = found
    manifest_path = folder / "manifest.json"
    manifest_path.write_text(json.dumps(value))
    before = manifest_path.read_bytes()
    with pytest.raises(ValueError) as error:
        transaction.restore_snapshot(folder, app, helper)
    assert str(error.value) == message
    assert path.read_bytes() == live
    newest = transaction.snapshot(app, helper, folder.parent, 1)
    assert newest.exists() and not valid.exists()
    assert manifest_path.read_bytes() == before
    assert (folder / "app/.env").read_bytes() == original and path.read_bytes() == live
    captured = capsys.readouterr()
    assert captured.err == f"warning: kept backup {folder.name}: {message}\n"
    assert captured.out == ""


def test_a_backup_written_by_v100_restores_the_exact_config_and_is_prunable(tmp_path):
    app, helper, backups = (tmp_path / name for name in ("app", "helper", "backups"))
    folder = backups / "20000101-000000.123456abcdef"
    for path in (app, helper, backups, folder, folder / "app"):
        path.mkdir(mode=0o700)
    value = json.loads(setup_data_support.V100_BACKUP_5B9A69C)
    value.update(app=str(app), helper=str(helper))
    for entry in value["files"].values():
        entry["before"].update(uid=os.geteuid(), gid=os.getegid())
    manifest_bytes = json.dumps(value, sort_keys=True).encode()
    setup_files.write_safe(folder / "manifest.json", manifest_bytes)
    inputs = {
        ".env": (b"LOG_LEVEL=info\n# keep this line\n", b"LOG_LEVEL=warning\n"),
        "config.toml": (b"config_format = 1\r\nguild_id = 1\r\noutputs = [{channel = 2}]\r\n",
                        b"config_format = 2\nguild_id = 1\noutputs = [{channel = 2}]\n"),
    }
    for name, (original, replacement) in inputs.items():
        setup_files.write_safe(folder / "app" / name, original)
        setup_files.write_safe(app / name, replacement)

    assert transaction.verify_snapshot(folder, app, helper) == value
    transaction.restore_snapshot(folder, app, helper)
    assert (folder / "manifest.json").read_bytes() == manifest_bytes
    for name, (original, _) in inputs.items():
        assert (app / name).read_bytes() == (folder / "app" / name).read_bytes() == original

    newest = transaction.snapshot(app, helper, backups, 1)
    assert set(backups.iterdir()) == {newest}


@pytest.mark.parametrize("branch", ["resource-guard", "compose-stop", "file-restore"])
def test_recovery_errors_keep_files_until_active_resources_are_stopped(tmp_path, branch):
    root = Path(__file__).resolve().parent.parent
    command = f'''source "{root / 'tools/setup_prereqs.sh'}"
APP_DIR="$TARGET" HELPER_DIR="$TARGET" BACKUP_PATH=verified METHOD=compose-image ROLE=bot ST_REF=""
HELPER_CHANGED=0 HELPER_WAS_RUNNING=0 SERVICE_CHANGED=1 PREV_READY=0 CODE_CHANGED=0
export ROLLING_BACK=0
say() {{ :; }}
warn() {{ :; }}
die() {{ exit 1; }}
assert_resources() {{ [ "$BRANCH" != resource-guard ] || die; }}
compose() {{ [ "$BRANCH" != compose-stop ]; }}
service() {{ echo shazzzbot; }}
compose_file() {{ echo compose.yaml; }}
fs() {{ printf '%s\\n' "$*" >> "$TARGET/restores"; [ "$BRANCH" != file-restore ]; }}
rollback
'''
    (tmp_path / "compose.yaml").write_text("owned")
    result = subprocess.run(["bash", "-c", command], env={**os.environ, "TARGET": str(tmp_path), "BRANCH": branch},
                            capture_output=True, text=True, check=False, timeout=5)
    assert result.returncode != 0
    if branch == "file-restore":
        assert "restore verified" in (tmp_path / "restores").read_text()
    else:
        assert not (tmp_path / "restores").exists()


def test_transaction_manifest_is_private_and_contains_only_the_touched_files(journal):
    folder, _, _, _ = journal
    transaction.replace(folder, "app", ".env", b"secret")
    value = json.loads((folder / "manifest.json").read_text())
    assert set(value["files"]) == {"app/.env"}
    assert "secret" not in (folder / "manifest.json").read_text()
    assert (folder / "manifest.json").stat().st_mode & 0o077 == 0


def test_watched_but_unmodified_absence_needs_no_cleanup(journal):
    folder, app, helper, _ = journal
    transaction.watch(folder, "app", "config.toml")
    transaction.restore_snapshot(folder, app, helper)
    assert not (app / "config.toml").exists()








def test_helper_backups_stay_inside_its_pinned_home(tmp_path, monkeypatch):
    app, helper = tmp_path / "app", tmp_path / "helper"
    app.mkdir(mode=0o700)
    helper.mkdir(mode=0o700)
    monkeypatch.setenv("SHAZZZBOT_HELPER_INSTALLING", "1")
    monkeypatch.setenv("SHAZZZBOT_INSTALL_ID", "a" * 32)
    initialized_helper(helper)
    folder = transaction.snapshot(app, helper, app / "backups", 2)
    (helper / "config.json").write_bytes(b"old")
    (helper / "config.json").chmod(0o600)
    transaction.replace(folder, "helper", "config.json", b"new")
    assert (helper / "backups" / folder.name / "helper/config.json").read_bytes() == b"old"
    assert not (folder / "helper").exists()
    transaction.restore_snapshot(folder, app, helper, helper_changed=True)
    assert (helper / "config.json").read_bytes() == b"old"
    helper.rename(tmp_path / "replaced")
    helper.mkdir(mode=0o700)
    with pytest.raises(ValueError, match="identity changed"):
        transaction.restore_snapshot(folder, app, helper, helper_changed=True)


def test_snapshot_retention_keeps_unrecognised_or_unverifiable_directories(journal):
    folder, app, helper, _ = journal
    unknown = folder.parent / "operator-files"
    unknown.mkdir(mode=0o700)
    malformed = folder.parent / "20000101-000000.123456abcdef"
    malformed.mkdir(mode=0o700)
    newest = transaction.snapshot(app, helper, folder.parent, 1)
    assert newest.is_dir() and unknown.is_dir() and malformed.is_dir()
    assert not folder.exists()


def test_snapshot_rejects_wrong_installation_and_changed_backup(journal):
    folder, app, helper, _ = journal
    with pytest.raises(ValueError, match="does not match"):
        transaction.verify_snapshot(folder, helper, app)
    (app / "compose.yaml").write_bytes(b"original")
    transaction.replace(folder, "app", "compose.yaml", b"replacement")
    (folder / "app/compose.yaml").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="verification failed"):
        transaction.restore_snapshot(folder, app, helper)
    assert (app / "compose.yaml").read_bytes() == b"replacement"


def test_retention_prunes_helper_payloads_before_their_journals(journal):
    folder, app, helper, _ = journal
    (helper / "policy.json").write_bytes(b"old pin")
    transaction.replace(folder, "helper", "policy.json", b"new pin")
    unrelated = helper / "backups/operator-files"
    unrelated.mkdir(mode=0o700)
    newest = transaction.snapshot(app, helper, folder.parent, 1)
    assert newest.is_dir() and unrelated.is_dir()
    assert not folder.exists() and not (helper / "backups" / folder.name).exists()


def test_retention_handles_absent_helper_payloads(journal):
    folder, _, helper, _ = journal
    transaction.replace(folder, "helper", "policy.json", b"new pin")
    value = transaction.manifest(folder)
    transaction.prune_payload(folder, value)
    (helper / "backups").mkdir(mode=0o700)
    transaction.prune_payload(folder, value)
    value["helper_inode"] = [-1, -1]
    with pytest.raises(ValueError, match="identity changed"):
        transaction.prune_payload(folder, value)
    assert folder.is_dir() and (helper / "policy.json").read_bytes() == b"new pin"


def test_retention_keeps_the_journal_if_helper_cleanup_fails(journal, monkeypatch):
    folder, app, helper, _ = journal
    (helper / "policy.json").write_bytes(b"old pin")
    transaction.replace(folder, "helper", "policy.json", b"new pin")
    def busy(*args, **kwargs):
        raise OSError("busy")
    monkeypatch.setattr(transaction.shutil, "rmtree", busy)
    with pytest.raises(OSError, match="busy"):
        transaction.snapshot(app, helper, folder.parent, 1)
    assert folder.is_dir()
    assert (helper / "backups" / folder.name / "helper/policy.json").read_bytes() == b"old pin"


@pytest.mark.parametrize("unsafe", ["symlink", "parent-mode", "entry-mode"])
def test_retention_never_follows_untrusted_payload_paths(journal, unsafe, tmp_path):
    folder, _, helper, _ = journal
    (helper / "policy.json").write_bytes(b"old pin")
    transaction.replace(folder, "helper", "policy.json", b"new pin")
    parent, entry = helper / "backups", helper / "backups" / folder.name
    if unsafe == "symlink":
        entry.rename(tmp_path / "saved")
        entry.symlink_to(tmp_path / "saved", target_is_directory=True)
    else:
        (parent if unsafe == "parent-mode" else entry).chmod(0o777)
    with pytest.raises((OSError, ValueError)):
        transaction.prune_payload(folder, transaction.manifest(folder))
    assert folder.is_dir()
    assert (entry / "helper/policy.json").read_bytes() == b"old pin"






@pytest.mark.parametrize("area,name", [("helper", "config.json"), ("hook", "script"), ("schedule", "schedule.json")])
def test_watch_keeps_source_and_backup_payload_in_the_validated_helper(journal, tmp_path, monkeypatch, area, name):
    folder, _, helper, _ = journal
    source = helper if area == "helper" else tmp_path / area
    source.mkdir(mode=0o700, exist_ok=True)
    value = transaction.manifest(folder)
    value[area] = str(source)
    transaction.save(folder, value)
    (source / name).write_bytes(b"original")
    (source / name).chmod(0o600)
    foreign, saved = tmp_path / "foreign", tmp_path / "validated"
    foreign.mkdir(mode=0o700)
    (foreign / name).write_bytes(b"foreign")
    original = transaction.helper_home
    @contextmanager
    def swapped(path, expected=None):
        with original(path, expected) as fd:
            helper.rename(saved)
            foreign.rename(helper)
            yield fd
    monkeypatch.setattr(transaction, "helper_home", swapped)
    transaction.watch(folder, area, name)
    assert (saved / "backups" / folder.name / area / name).read_bytes() == b"original"
    assert (helper / name).read_bytes() == b"foreign"
    before = transaction.manifest(folder)["files"][area + "/" + name]["before"]
    assert before["sha256"] == transaction.digest(b"original")


@pytest.mark.parametrize("operation", ["seal", "replace", "verify", "restore", "unlink"])
def test_helper_operations_never_reopen_a_swapped_helper(journal, tmp_path, monkeypatch, operation):
    folder, app, helper, _ = journal
    name = "policy.json"
    if operation != "unlink":
        (helper / name).write_bytes(b"original")
        (helper / name).chmod(0o600)
    transaction.replace(folder, "helper", name, b"installed")
    foreign, saved = tmp_path / "foreign", tmp_path / "validated"
    foreign.mkdir(mode=0o700)
    (foreign / name).write_bytes(b"foreign")
    original = transaction.helper_home
    @contextmanager
    def swapped(path, expected=None):
        with original(path, expected) as fd:
            helper.rename(saved)
            foreign.rename(helper)
            yield fd
    monkeypatch.setattr(transaction, "helper_home", swapped)
    if operation == "seal":
        transaction.seal(folder, "helper", name)
        assert transaction.manifest(folder)["files"]["helper/" + name]["after"] == transaction.digest(b"installed")
    elif operation == "replace":
        transaction.replace(folder, "helper", name, b"replacement")
        assert (saved / name).read_bytes() == b"replacement"
    elif operation == "verify":
        transaction.verify_snapshot(folder, app, helper)
    else:
        with pytest.raises(ValueError, match="helper home identity changed"):
            transaction.restore_snapshot(folder, app, helper, helper_changed=True)
        assert (saved / name).read_bytes() == b"installed"
    assert (helper / name).read_bytes() == b"foreign"


def test_snapshot_records_the_validated_helper_inode_even_if_the_name_is_swapped(journal, tmp_path, monkeypatch):
    folder, app, helper, _ = journal
    foreign, saved = tmp_path / "foreign", tmp_path / "validated"
    foreign.mkdir(mode=0o700)
    expected = [helper.stat().st_dev, helper.stat().st_ino]
    original = transaction.helper_home
    @contextmanager
    def swapped(path, expected=None):
        with original(path, expected) as fd:
            helper.rename(saved)
            foreign.rename(helper)
            yield fd
    monkeypatch.setattr(transaction, "helper_home", swapped)
    newest = transaction.snapshot(app, helper, folder.parent, 2)
    assert transaction.manifest(newest)["helper_inode"] == expected
    assert list(helper.iterdir()) == []


@pytest.mark.parametrize("name,mode", [("helper.pyz", 0o700), ("helper.pyz.prev", 0o700), ("api.key", 0o600),
                                      ("shazzzbot-helper-unraid.py", 0o700), ("helper-unraid.json", 0o600)])
def test_helper_publication_applies_final_mode_before_replacement(journal, name, mode):
    folder, _, helper, _ = journal
    transaction.replace(folder, "helper", name, b"published")
    assert (helper / name).stat().st_mode & 0o777 == mode


def test_snapshot_without_helper_installation_does_not_open_or_pin_a_helper(journal, monkeypatch):
    folder, app, helper, _ = journal
    monkeypatch.delenv("SHAZZZBOT_HELPER_INSTALLING")
    def forbidden(*args, **kwargs):
        pytest.fail("an app-only snapshot must not open the helper")
    monkeypatch.setattr(transaction, "helper_home", forbidden)
    newest = transaction.snapshot(app, helper, folder.parent, 2)
    assert transaction.manifest(newest)["helper_inode"] is None


def test_missing_helper_lease_fails_closed():
    with pytest.raises(ValueError, match="validated directory lease"):
        transaction.require_home(None)


@pytest.mark.parametrize("mode", [0o400, 0o700])
def test_helper_restore_preserves_recorded_private_mode_and_ownership(journal, mode):
    folder, app, helper, _ = journal
    path = helper / "config.json"
    path.write_bytes(b"original")
    path.chmod(mode)
    original = path.stat()
    transaction.replace(folder, "helper", "config.json", b"replacement")
    assert path.stat().st_mode & 0o777 == 0o600
    transaction.restore_snapshot(folder, app, helper, helper_changed=True)
    restored = path.stat()
    assert path.read_bytes() == b"original"
    assert (restored.st_mode & 0o777, restored.st_uid, restored.st_gid) == (mode, original.st_uid, original.st_gid)


def test_snapshot_refuses_a_foreign_helper_swapped_in_before_open(journal, tmp_path):
    folder, app, helper, _ = journal
    foreign = tmp_path / "foreign"
    foreign.mkdir(mode=0o700)
    initialized_helper(foreign, "b" * 32)
    (foreign / "config.json").write_bytes(b"foreign")
    helper.rename(tmp_path / "original")
    foreign.rename(helper)
    with pytest.raises(ValueError, match="another installation"):
        transaction.snapshot(app, helper, folder.parent, 2)
    assert (helper / "config.json").read_bytes() == b"foreign"
    assert json.loads((helper / ".identity.json").read_bytes())["install_id"] == "b" * 32


def test_unbound_journal_cannot_write_verify_restore_or_remove_helper_data(journal, monkeypatch):
    folder, app, helper, _ = journal
    monkeypatch.delenv("SHAZZZBOT_HELPER_INSTALLING")
    unbound = transaction.snapshot(app, helper, folder.parent, 2)
    path = helper / "policy.json"
    path.write_bytes(b"untouched")
    transaction.replace(unbound, "app", "compose.yaml", b"app-only")
    assert (app / "compose.yaml").read_bytes() == b"app-only"
    with pytest.raises(ValueError, match="recorded directory identity"):
        transaction.replace(unbound, "helper", "policy.json", b"foreign replacement")
    value = transaction.manifest(unbound)
    value["files"]["helper/policy.json"] = {"before": None, "after": transaction.digest(b"untouched")}
    transaction.save(unbound, value)
    payload = helper / "backups" / unbound.name
    payload.mkdir(parents=True, mode=0o700)
    (payload / "keep").write_bytes(b"retained")
    for operation in (lambda: transaction.verify_snapshot(unbound, app, helper),
                      lambda: transaction.restore_snapshot(unbound, app, helper, helper_changed=True),
                      lambda: transaction.prune_payload(unbound, value)):
        with pytest.raises(ValueError, match="recorded directory identity"):
            operation()
    assert path.read_bytes() == b"untouched"
    assert (payload / "keep").read_bytes() == b"retained"
    assert unbound.is_dir()


def test_proxy_config_replacement_creates_its_directory_and_rolls_back_to_absence(journal):
    folder, app, helper, _ = journal
    transaction.replace(folder, "app", "docker-proxy/haproxy.cfg", b"global\n")
    proxy = app / "docker-proxy" / "haproxy.cfg"
    assert proxy.read_bytes() == b"global\n" and proxy.stat().st_mode & 0o777 == 0o644
    recorded = transaction.manifest(folder)["files"]["app/docker-proxy/haproxy.cfg"]
    assert recorded["before"] is None and recorded["after"] == transaction.digest(b"global\n")
    transaction.restore_snapshot(folder, app, helper)
    assert not proxy.exists()


def restore_tree(*roots):
    state = {}
    for root in roots:
        for path in (root, *root.rglob("*")):
            info = path.stat()
            state[path] = (info.st_ino, info.st_mode, info.st_uid, info.st_gid,
                           path.read_bytes() if path.is_file() else None)
    return state


@pytest.mark.parametrize(("fault", "error", "reason"), [
    ("files", TypeError, "invalid backup write set"),
    ("entry", ValueError, "invalid backup file entry"),
    ("after", ValueError, "invalid backup file entry"),
    ("before", TypeError, "invalid backup file metadata"),
    ("metadata", ValueError, "invalid backup file metadata"),
])
def test_snapshot_verification_refuses_malformed_write_set_without_mutation(journal, fault, error, reason):
    folder, app, helper, _ = journal
    setup_files.write_safe(app / ".env", b"previous")
    transaction.replace(folder, "app", ".env", b"candidate")
    value = transaction.manifest(folder)
    entry = value["files"]["app/.env"]
    if fault == "files":
        value["files"] = []
    elif fault == "entry":
        value["files"]["app/.env"] = []
    elif fault == "after":
        entry["after"] = "invalid"
    elif fault == "before":
        entry["before"] = "invalid"
    else:
        entry["before"].pop("gid")
    transaction.save(folder, value)
    before = restore_tree(folder, app, helper)
    with pytest.raises(error, match=f"^{reason}$"):
        transaction.verify_snapshot(folder, app, helper)
    assert restore_tree(folder, app, helper) == before


@pytest.mark.parametrize(("fault", "reason"), [
    ("live", "schedule.json: invalid User Scripts schedule"),
    ("hook", "backup hook does not match this installation"),
    ("schedule", "backup hook does not match this installation"),
])
def test_recovery_refuses_malformed_schedule_or_wrong_hook_binding(journal, tmp_path, monkeypatch, fault, reason):
    previous, app, helper, _ = journal
    schedule_root = tmp_path / "user.scripts"
    hook = schedule_root / "scripts" / "shazzzbot-helper"
    hook.mkdir(mode=0o700, parents=True)
    monkeypatch.setenv("SHAZZZBOT_HELPER_HOOK_DIR", str(hook))
    folder = transaction.snapshot(app, helper, previous.parent, 2)
    schedule = schedule_root / "schedule.json"
    setup_files.write_safe(schedule, b"{}")
    assert setup_schedule.schedule(hook, folder)
    if fault == "live":
        setup_files.write_safe(schedule, b"[]")
    elif fault == "hook":
        monkeypatch.setenv("SHAZZZBOT_HELPER_HOOK_DIR", str(hook.with_name("other")))
    else:
        value = transaction.manifest(folder)
        transaction.save(folder, {**value, "schedule": str(tmp_path / "other")})
    before = restore_tree(folder, app, helper, schedule_root)
    with pytest.raises(ValueError) as refused:
        transaction.plan_restore(folder, app, helper, "helper")
    assert str(refused.value) == reason
    assert restore_tree(folder, app, helper, schedule_root) == before


@pytest.mark.parametrize("prior", [False, True])
def test_missing_target_directory_is_only_valid_for_a_file_that_was_absent(journal, prior):
    folder, app, helper, _ = journal
    proxy = app / "docker-proxy/haproxy.cfg"
    if prior:
        proxy.parent.mkdir(mode=0o700)
        setup_files.write_safe(proxy, b"previous proxy")
    transaction.watch(folder, "app", "docker-proxy/haproxy.cfg")
    if prior:
        proxy.unlink()
        proxy.parent.rmdir()
        value = transaction.manifest(folder)
        value["files"]["app/docker-proxy/haproxy.cfg"]["after"] = None
        transaction.save(folder, value)
    before = restore_tree(folder, app, helper)
    if prior:
        with pytest.raises(ValueError, match=r"^docker-proxy/haproxy\.cfg: target directory is missing$"):
            transaction.plan_restore(folder, app, helper, "app")
    else:
        plan = transaction.plan_restore(folder, app, helper, "app")
        assert plan["files"]["app/docker-proxy/haproxy.cfg"] == {
            "parent": None, "live": None, "desired": None, "merged": None,
        }
        transaction.apply_restore(folder, app, helper, "app", plan)
    assert restore_tree(folder, app, helper) == before


def test_plan_refuses_a_config_with_an_unrecognized_owner(journal):
    folder, app, helper, _ = journal
    config = app / "config.toml"
    setup_files.write_safe(config, b"previous config")
    transaction.replace(folder, "app", "config.toml", b"candidate config")
    os.chown(config, 10002, -1)
    before = restore_tree(folder, app, helper)
    with pytest.raises(ValueError, match=r"^config\.toml: config\.toml must be owned by root or uid 10001$"):
        transaction.plan_restore(folder, app, helper, "app")
    assert restore_tree(folder, app, helper) == before


def test_app_recovery_rejects_helper_only_and_unrecognized_plan_scopes(journal):
    folder, app, helper, _ = journal
    before = restore_tree(folder, app, helper)
    with pytest.raises(ValueError, match=r"^invalid recovery set$"):
        transaction.plan_restore(folder, app, helper, "helper-only")
    with pytest.raises(ValueError, match=r"^invalid recovery set$"):
        transaction.read_restore_plan(folder, "unrecognized", "a" * 64)
    assert restore_tree(folder, app, helper) == before


@pytest.mark.parametrize(("fault", "reason"), [
    ("digest", "recovery plan digest mismatch"),
    ("scope", "recovery plan does not match this backup"),
    ("bytes", ".env recovery bytes do not match"),
])
def test_recovery_refuses_a_plan_that_does_not_match_the_backup(journal, fault, reason):
    folder, app, helper, _ = journal
    setup_files.write_safe(app / ".env", b"previous")
    transaction.replace(folder, "app", ".env", b"candidate")
    expected = transaction.save_restore_plan(folder, app, helper, "app")
    plan = transaction.read_restore_plan(folder, "app", expected)
    if fault == "scope":
        plan["scope"] = "helper"
    elif fault == "bytes":
        plan["files"]["app/.env"]["merged"] = "unbound recovery bytes"
    before = restore_tree(folder, app, helper)
    with pytest.raises(ValueError) as refused:
        if fault == "digest":
            transaction.read_restore_plan(folder, "app", "a" * 64)
        else:
            transaction.apply_restore(folder, app, helper, "app", plan)
    assert str(refused.value) == reason
    assert restore_tree(folder, app, helper) == before


@pytest.mark.parametrize(("fault", "reason"), [
    ("compose", "invalid recovery launch files"),
    ("role", "invalid recovery launch files"),
    ("public-stage", "recovery launch staging must be private"),
    ("missing-prior", "previous compose.yaml is unavailable"),
])
def test_launch_staging_refuses_before_copying_any_file(journal, tmp_path, fault, reason):
    folder, app, helper, _ = journal
    if fault != "missing-prior":
        setup_files.write_safe(app / "compose.yaml", b"previous compose")
    transaction.replace(folder, "app", "compose.yaml", b"candidate compose")
    setup_files.write_safe(app / ".env", b"PREVIOUS=1\n")
    setup_files.write_safe(app / "config.toml", b"config_format = 2\n")
    expected = transaction.save_restore_plan(folder, app, helper, "app")
    stage = tmp_path / "stage"
    stage.mkdir(mode=0o755 if fault == "public-stage" else 0o700)
    before = restore_tree(folder, app, helper, stage)
    with pytest.raises(ValueError) as refused:
        transaction.stage_restore_launch(folder, app, helper, expected, stage,
                                         "other.yaml" if fault == "compose" else "compose.yaml",
                                         "other" if fault == "role" else "bot")
    assert str(refused.value) == reason
    assert restore_tree(folder, app, helper, stage) == before


def test_launch_staging_rebinds_the_verified_prior_data_without_applying_the_restore(layout, tmp_path):
    folder, app, helper = layout.folder, layout.app, layout.helper
    compose = app / "compose.yaml"
    source = (b"services:\n  shazzzbot:\n    volumes:\n      - ./data:/data\n"
              b"      - ./config.toml:/config/config.toml:ro\n")
    setup_files.write_safe(compose, source)
    transaction.replace(folder, "app", "compose.yaml", b"candidate compose")
    transaction.watch(folder, "app", ".setup-data")
    setup_data.begin(folder, *layout.args)
    expected = transaction.save_restore_plan(folder, app, helper, "app")
    stage = tmp_path / "stage"
    stage.mkdir(mode=0o700)
    before = restore_tree(folder, app, helper)
    transaction.stage_restore_launch(folder, app, helper, expected, stage, "compose.yaml", "bot")
    assert (stage / "compose.yaml").read_text() == (
        "services:\n  shazzzbot:\n    volumes:\n"
        f"      - type: bind\n        source: {json.dumps(str(layout.data))}\n        target: /data\n"
        "        bind:\n          create_host_path: false\n"
        f"      - type: bind\n        source: {json.dumps(str(layout.cfg))}\n"
        "        target: /config/config.toml\n        read_only: true\n"
        "        bind:\n          create_host_path: false\n"
    )
    assert (stage / ".env").read_bytes() == layout.env.read_bytes()
    assert (stage / "config.toml").read_bytes() == layout.cfg.read_bytes()
    assert restore_tree(folder, app, helper) == before


@pytest.mark.parametrize(("race_at", "reason"), [
    (1, "haproxy.cfg directory changed during recovery"),
    (3, "could not verify restored haproxy.cfg"),
])
def test_recovery_refuses_a_parent_swap_or_final_read_change(journal, monkeypatch, race_at, reason):
    folder, app, helper, _ = journal
    proxy = app / "docker-proxy/haproxy.cfg"
    proxy.parent.mkdir(mode=0o700)
    setup_files.write_safe(proxy, b"previous")
    transaction.replace(folder, "app", "docker-proxy/haproxy.cfg", b"candidate")
    plan = transaction.plan_restore(folder, app, helper, "app")
    if race_at == 3:
        transaction.apply_restore(folder, app, helper, "app", plan)
    read_at = transaction.read_at
    reads = 0
    changes = []

    def read(parent, name, **kwargs):
        nonlocal reads
        result = read_at(parent, name, **kwargs)
        if name == proxy.name:
            reads += 1
            if reads == race_at:
                if race_at == 1:
                    proxy.parent.rename(app / "saved-proxy")
                    proxy.parent.mkdir(mode=0o700)
                    setup_files.write_safe(proxy, b"external replacement")
                else:
                    setup_files.write_safe(proxy, b"external edit")
                    result = read_at(parent, name, **kwargs)
                changes.append(restore_tree(folder, app, helper))
        return result

    monkeypatch.setattr(transaction, "read_at", read)
    with pytest.raises(ValueError) as refused:
        transaction.apply_restore(folder, app, helper, "app", plan)
    assert str(refused.value) == reason
    assert len(changes) == 1 and restore_tree(folder, app, helper) == changes[0]
