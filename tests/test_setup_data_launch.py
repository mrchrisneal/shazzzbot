import io
import json
import sys
from copy import deepcopy

import pytest

from tests import setup_data_support as support
from tools import setup_data, setup_data_launch, setup_files

layout = support.layout
staged_data_launch = support.staged_data_launch


@pytest.mark.parametrize(("role", "method", "profile", "notifications"), [
    ("bot", "bot-only", "files", True),
    ("bot", "bot-only", "api", False),
    ("relay", "docker-run", "files", False),
    ("relay", "compose-image", "files", False),
])
@pytest.mark.transition("data-pointer", "absent", 1, "forward")
@pytest.mark.transition("data-admission", "absent", "data-generation-v1", "forward")
def test_launch_dispatch_registers_verifies_and_publishes_exact_candidate(
    layout, staged_data_launch, api_mode, monkeypatch, capsys, role, method, profile, notifications,
):
    trial = staged_data_launch(role=role, method=method, profile=profile, notifications=notifications)
    trial.container["mounts"].append({"Type": "tmpfs", "Destination": "/tmp", "RW": True})
    folder, *_ = trial.args
    args = list(map(str, trial.args[1:]))
    monkeypatch.setattr(sys, "stdin", io.StringIO(trial.row + "\n"))
    setup_data_launch.manage("data-register-launch", folder, args)
    assert capsys.readouterr() == ("", "")
    assert setup_data._load(folder)[1]["launch"] == {
        trial.slot: {"id": trial.primary, "image": trial.row.split()[-1]},
    }
    setup_data_launch.manage("data-verify-launch", folder, args)
    assert capsys.readouterr() == (trial.primary + "\n", "")
    setup_data_launch.manage("data-rollback-candidates", folder, args[:2])
    assert capsys.readouterr() == (trial.primary + "\n", "")

    setup_data_launch.manage("data-pointer", folder, [])
    selection = json.loads(capsys.readouterr().out)
    assert selection["active"]["name"] == trial.generation.name
    assert selection["prior"]["name"] == trial.previous.name
    assert selection["install_id"] == support.OWNER
    assert not (layout.app / ".setup-data").exists()

    trial.prepare_commit()
    setup_data_launch.manage("data-publish-admission", folder, args)
    assert capsys.readouterr() == (trial.primary + "\n", "")
    for name in ("admitted", "committed"):
        proof = layout.dst / name
        assert proof.read_text() == trial.generation.name + "\n"
        assert proof.stat().st_mode & 0o777 == 0o444
    before = support.data_tree(layout.app, layout.backup)
    setup_data_launch.manage("data-verify-committed", folder, args)
    assert capsys.readouterr() == (trial.primary + "\n", "")
    assert support.data_tree(layout.app, layout.backup) == before


@pytest.mark.parametrize(("fault", "reason"), [
    ("duplicate", "duplicate data candidate slot"),
    ("oversized", "data candidate inventory exceeds its limit"),
    ("non-bind", "data candidate shazzzbot changed image or mounts"),
])
def test_launch_registration_refuses_duplicate_oversize_or_nonbind_input(
    layout, staged_data_launch, monkeypatch, capsys, fault, reason,
):
    trial = staged_data_launch()
    if fault == "non-bind":
        trial.container["mounts"].append(support.mount(layout.helper, "/fixture", kind="volume"))
    raw = {"duplicate": f"{trial.row}\n{trial.row}\n", "oversized": "x" * 5000, "non-bind": trial.row}[fault]
    stdin = io.StringIO(raw)
    monkeypatch.setattr(sys, "stdin", stdin)
    before = support.data_tree(layout.app, layout.backup), deepcopy(layout.rows)
    with pytest.raises(ValueError) as refused:
        setup_data_launch.manage("data-register-launch", layout.folder, list(map(str, trial.args[1:])))
    assert str(refused.value) == reason
    assert stdin.tell() == min(len(raw), 2049)
    assert (support.data_tree(layout.app, layout.backup), layout.rows) == before
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(("action", "role", "reason"), [
    ("data-rollback-candidates", "invalid", "invalid data launch role"),
    ("data-unknown", "bot", "unknown data launch operation"),
])
def test_launch_dispatch_refuses_unknown_role_or_operation(
    layout, staged_data_launch, capsys, action, role, reason,
):
    trial = staged_data_launch()
    args = ["bot-only", role]
    if action == "data-unknown":
        args.append(str(trial.args[-1]))
    before = support.data_tree(layout.app, layout.backup)
    with pytest.raises(ValueError) as refused:
        setup_data_launch.manage(action, layout.folder, args)
    assert str(refused.value) == reason
    assert support.data_tree(layout.app, layout.backup) == before
    assert capsys.readouterr() == ("", "")


@pytest.mark.transition("data-pointer", "absent", 1, "refusal")
def test_pointer_refuses_to_overwrite_an_already_changed_selection(layout, staged_data_launch):
    trial = staged_data_launch()
    setup_files.write_safe(layout.app / ".setup-data", setup_data_launch.pointer(layout.folder))
    before = support.data_tree(layout.app, layout.backup)
    with pytest.raises(ValueError, match=r"^the previous data selection changed before publication$"):
        setup_data_launch.pointer(trial.args[0])
    assert support.data_tree(layout.app, layout.backup) == before


def test_admission_refuses_a_committed_journal_without_the_selected_candidate(layout, staged_data_launch):
    trial = staged_data_launch()
    setup_data_launch.register(*trial.args, trial.row)
    trial.prepare_commit()
    (layout.app / ".setup-data").unlink()
    before = support.data_tree(layout.app, layout.backup)
    with pytest.raises(ValueError, match=r"^the committed data selection changed$"):
        setup_data_launch.publish_admission(*trial.args)
    assert support.data_tree(layout.app, layout.backup) == before


def test_admission_refuses_a_candidate_directory_swapped_after_selection(layout, staged_data_launch, monkeypatch):
    trial = staged_data_launch()
    setup_data_launch.register(*trial.args, trial.row)
    trial.prepare_commit()
    select = setup_data._selection
    snapshots = []

    def swap_after_selection(*args):
        result = select(*args)
        layout.dst.rename(layout.app / "saved-candidate")
        layout.dst.mkdir(mode=0o711)
        snapshots.append(support.data_tree(layout.app, layout.backup))
        return result

    monkeypatch.setattr(setup_data, "_selection", swap_after_selection)
    with pytest.raises(ValueError, match=r"^the committed data generation changed identity$"):
        setup_data_launch.publish_admission(*trial.args)
    assert snapshots == [support.data_tree(layout.app, layout.backup)]
    assert list(layout.dst.iterdir()) == []
