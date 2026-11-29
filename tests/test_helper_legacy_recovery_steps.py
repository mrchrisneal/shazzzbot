import pytest

from shazzzbot.helper import footprint
from tests.test_helper_released_recovery import interrupted_helper, released
from tools import setup_files, setup_helper_transaction, setup_transaction

__all__ = ["interrupted_helper", "released"]


@pytest.fixture
def install(interrupted_helper, monkeypatch):
    monkeypatch.setattr(footprint, "HOOK", interrupted_helper.hook)
    monkeypatch.setattr(footprint, "WORK", interrupted_helper.base / "work")
    monkeypatch.setattr(footprint, "open_home", lambda path: setup_files.opened(path, directory=True))
    return interrupted_helper


def _run(install, step, expected=""):
    return setup_helper_transaction.legacy_helper_recovery(
        install.snapshot, None, install.home, "helper-only", step, expected)


def test_legacy_helper_recovery_checks_saves_and_verifies_in_order(install):
    digest, proof, startable = _run(install, "check").split()
    assert startable in {"0", "1"}
    assert _run(install, "save", f"{digest}:{proof}") == f"{digest} {proof} {startable}"
    assert install.plan.exists()
    assert _run(install, "verify", f"done:{digest}") == ""


def test_legacy_helper_recovery_refuses_a_save_after_the_backup_changed(install):
    digest, proof, _ = _run(install, "check").split()
    install.schedule.chmod(0o644)
    with pytest.raises(ValueError, match="changed after it was verified"):
        _run(install, "save", f"{digest}:{proof}")
    assert not install.plan.exists() and install.pending.exists()


def test_legacy_helper_recovery_verify_refuses_changed_approved_files(install):
    digest, proof, _ = _run(install, "check").split()
    _run(install, "save", f"{digest}:{proof}")
    saved = install.plan.read_bytes()
    install.config.write_bytes(install.config.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="approved helper files changed"):
        _run(install, "verify", f"done:{digest}")
    assert install.plan.read_bytes() == saved and install.pending.exists()


def test_legacy_helper_recovery_reads_tracked_files_from_the_backup(install):
    setup_transaction.replace(install.snapshot, "helper", "config.json", b"not json")
    assert install.config.read_bytes() == b"not json"
    assert len(_run(install, "check").split()) == 3


@pytest.mark.parametrize(("backup", "error", "message"), [
    (b"x" * (1 << 24), ValueError, "exceeds its size limit"),
    (None, FileNotFoundError, "helper/config.json"),
])
def test_legacy_helper_recovery_refuses_an_unusable_tracked_backup(install, monkeypatch, backup, error, message):
    prior = install.config.read_bytes()
    setup_transaction.replace(install.snapshot, "helper", "config.json", prior.replace(b"{", b'{"x": 1, ', 1))
    real = setup_transaction._backup
    monkeypatch.setattr(setup_transaction, "_backup",
                        lambda folder, key, *args: backup if key == "helper/config.json" else real(folder, key, *args))
    with pytest.raises(error, match=message):
        _run(install, "check")


def test_legacy_helper_recovery_verify_without_an_approval_is_a_no_op(install):
    plan = setup_transaction.plan_restore(install.snapshot, None, install.home, "helper-only")
    setup_transaction.write_restore_plan(install.snapshot, "helper-only", setup_transaction._canonical(plan))
    assert _run(install, "verify", f"done:{setup_transaction.digest(setup_transaction._canonical(plan))}") == ""


@pytest.mark.parametrize(("step", "expected"), [("bogus", ""), ("check", "x"), ("save", ""), ("verify", "")])
def test_legacy_helper_recovery_rejects_a_bad_step(install, step, expected):
    with pytest.raises(ValueError, match="invalid legacy helper recovery step"):
        _run(install, step, expected)


def test_legacy_helper_recovery_refuses_another_hook(install, monkeypatch):
    real = setup_transaction.manifest
    monkeypatch.setattr(setup_transaction, "manifest", lambda folder: {**real(folder), "hook": "/elsewhere"})
    monkeypatch.setattr(setup_transaction, "check_restore_binding", lambda *args: None)
    with pytest.raises(ValueError, match="does not match this helper hook"):
        _run(install, "check")


def test_legacy_helper_recovery_refuses_another_install(install, monkeypatch):
    monkeypatch.delenv("SHAZZZBOT_HELPER_HOME")
    monkeypatch.setattr(setup_transaction, "check_restore_binding", lambda *args: None)
    monkeypatch.setattr(footprint, "identity", lambda fd: {"install_id": "b" * 32})
    with pytest.raises(ValueError, match="belongs to another installation"):
        _run(install, "check")


def test_legacy_helper_recovery_reads_a_missing_schedule_as_absent(install):
    install.schedule.unlink()
    manifest = setup_transaction.manifest(install.snapshot)
    manifest["files"].pop("schedule/schedule.json", None)
    setup_transaction.save(install.snapshot, manifest)
    *_, startable = _run(install, "check").split()
    assert startable == "0"


def _row(desired=None, merged=None):
    return {"desired": desired, "merged": merged}


def test_restored_reads_the_live_file_when_no_restore_is_planned(tmp_path):
    path = tmp_path / "f"
    path.write_bytes(b"live")
    data, meta = setup_helper_transaction._restored({}, "hook/script", None,
                                                    lambda: setup_files.read_with_info(path))
    assert data == b"live" and meta["mode"] == path.stat().st_mode & 0o7777


def test_restored_treats_a_missing_unplanned_file_as_absent(tmp_path):
    def live():
        raise FileNotFoundError(tmp_path / "gone")
    assert setup_helper_transaction._restored({}, "k", None, live) == (None, None)


def test_restored_follows_a_planned_removal():
    assert setup_helper_transaction._restored({"k": _row()}, "k", b"x", lambda: (b"", None)) == (None, None)


@pytest.mark.parametrize("source", ["merged", "prior", "live"])
def test_restored_picks_the_bytes_matching_the_planned_digest(source):
    data = b"wanted"
    desired = {"sha256": setup_transaction.digest(data), "uid": 0, "mode": 0o600}
    rows = {"k": _row(desired, data.decode() if source == "merged" else None)}
    prior = data if source == "prior" else b"other"

    def live():
        if source != "live":
            pytest.fail("restore read the live file although planned bytes were available")
        return data, None
    assert setup_helper_transaction._restored(rows, "k", prior, live) == (data, desired)


def test_restored_refuses_a_file_changed_during_planning():
    desired = {"sha256": setup_transaction.digest(b"wanted"), "uid": 0, "mode": 0o600}
    with pytest.raises(ValueError, match="changed while setup planned its restore"):
        setup_helper_transaction._restored({"k": _row(desired)}, "k", None, lambda: (b"drifted", None))


def test_main_routes_legacy_helper_recovery(install, capsys):
    expected = _run(install, "check")
    setup_helper_transaction.main(["legacy-helper-recovery", str(install.snapshot), "check"])
    assert capsys.readouterr().out == expected + "\n"
