import json
import os
from dataclasses import asdict
from unittest.mock import Mock

import pytest

from tests import setup_data_support as support
from tools import setup_data, setup_data_launch, setup_files, setup_journal, setup_ledger
from tools import setup_data_retention as retention

layout = support.layout
staged_data_launch = support.staged_data_launch


@pytest.fixture
def committed_retirement(staged_data_launch):
    def commit(retire=""):
        trial = staged_data_launch(retire=retire)
        setup_data_launch.register(*trial.args, trial.row)
        trial.prepare_commit()
        assert setup_data_launch.publish_admission(*trial.args) == (trial.primary,)
        return trial

    return commit


def test_retention_preserves_the_first_prior_and_ignores_it_at_preflight(layout, committed_retirement):
    trial = committed_retirement()
    before = support.data_tree(layout.app, layout.backup)
    assert retention.check(layout.app, layout.backup, support.OWNER, 10001) == []
    assert retention.prune(*trial.args) is None
    assert support.data_tree(layout.app, layout.backup) == before


@pytest.mark.parametrize(("fault", "reason"), [
    ("digest", "previous launch record changed before app data retirement"),
    ("binding", "launch record belongs to another transaction"),
    ("old-container", "previous containers must be retired before pruning app data"),
])
def test_retirement_refuses_unverified_or_still_occupied_previous_launch(layout, committed_retirement, fault, reason):
    trial = committed_retirement("legacy")
    if fault == "digest":
        setup_files.write_safe(trial.record, trial.record.read_bytes() + b"\n")
    elif fault == "binding":
        record = json.loads(trial.record.read_bytes())
        record["app_dir"] = str(layout.app / "different")
        raw = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
        setup_files.write_safe(trial.record, raw)
        path = layout.backup / f"journal.{layout.folder.name}"
        value = setup_journal.parse(path.read_bytes(), layout.folder.name)
        value["launch_sha"] = setup_journal.launch_digest(raw)
        setup_files.write_safe(path, setup_journal.render(layout.folder.name, value))
    else:
        layout.rows.append(layout.old)
    before = support.data_tree(layout.app, layout.backup)
    with pytest.raises(ValueError) as refused:
        retention.prune(*trial.args)
    assert str(refused.value) == reason
    assert support.data_tree(layout.app, layout.backup) == before


def test_retirement_prunes_only_the_oldest_store_after_validating_the_record(layout, committed_retirement):
    trial = committed_retirement("legacy")
    active = trial.generation.path(layout.app)
    prior = trial.previous.path(layout.app)
    for path, value in ((layout.data, b"retired"), (active, b"active"), (prior, b"prior")):
        (path / "payload").write_bytes(value)
    assert retention.prune(*trial.args) is None
    assert not layout.data.exists()
    assert (active / "payload").read_bytes() == b"active"
    assert (prior / "payload").read_bytes() == b"prior"
    ledger = layout.backup / setup_ledger.NAME
    assert not setup_ledger.created(ledger, support.OWNER, str(layout.data))
    assert {item["path"] for item in setup_ledger._items(ledger, support.OWNER)} == {
        str(active.parent), str(prior.parent),
    }


def test_retirement_refuses_a_store_reselected_after_commit_verification(layout, committed_retirement, monkeypatch):
    trial = committed_retirement("legacy")
    snapshots = []
    verify_committed = setup_data_launch.verify_committed

    def reselect_after_verification(*args):
        verified = verify_committed(*args)
        setup_files.write_safe(layout.app / ".setup-data", setup_data._encoded({
            "format": 1, "install_id": support.OWNER, "active": asdict(trial.generation),
            "prior": asdict(trial.retired),
        }))
        snapshots.append(support.data_tree(layout.app, layout.backup))
        return verified

    monkeypatch.setattr(setup_data_launch, "verify_committed", reselect_after_verification)
    with pytest.raises(ValueError, match=r"^refusing to prune a selected data generation$"):
        retention.prune(*trial.args)
    assert snapshots == [support.data_tree(layout.app, layout.backup)]


def test_retirement_keeps_an_owned_legacy_store_on_a_separate_mount(
    layout, committed_retirement, monkeypatch, caplog,
):
    trial = committed_retirement("legacy")
    identity = layout.data.stat()
    mount_id = setup_ledger._mount_id

    def observed_mount(fd):
        info = os.fstat(fd)
        separate = (info.st_dev, info.st_ino) == (identity.st_dev, identity.st_ino)
        return mount_id(fd) + int(separate)

    monkeypatch.setattr(setup_ledger, "_mount_id", observed_mount)
    before = support.data_tree(layout.app, layout.backup)
    with caplog.at_level("DEBUG", logger=setup_data.LOG.name):
        assert retention.prune(*trial.args) == layout.data
    assert "Kept legacy data: the directory is a separate mount" in caplog.messages
    assert support.data_tree(layout.app, layout.backup) == before


@pytest.mark.parametrize(("fault", "reason"), [
    ("replacement", "retired data generation changed identity or is unowned"),
    ("missing-data", "retired data directory is missing before recorded removal"),
    ("kept", "retired data generation could not be removed"),
])
def test_retirement_refuses_unverified_or_unremoved_managed_data(
    layout, committed_retirement, monkeypatch, fault, reason,
):
    trial = committed_retirement("managed")
    target = layout.app / trial.retired.name
    remove = Mock(return_value=[f"kept {target}"])
    monkeypatch.setattr(setup_ledger, "remove", remove)
    if fault == "replacement":
        target.rename(layout.app / "saved-generation")
        target.mkdir(mode=0o711)
    elif fault == "missing-data":
        (target / "data").rmdir()
    else:
        _, progress = setup_data._load(layout.folder)
        setup_data._progress_write(layout.folder, {**progress, "retiring": True})
    before = support.data_tree(layout.app, layout.backup)
    with pytest.raises(ValueError) as refused:
        retention.prune(*trial.args)
    assert str(refused.value) == reason
    if fault == "kept":
        remove.assert_called_once_with(layout.backup / setup_ledger.NAME, support.OWNER, [("tree", str(target))])
    else:
        remove.assert_not_called()
    assert support.data_tree(layout.app, layout.backup) == before
