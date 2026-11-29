import hashlib
import json
from dataclasses import asdict
from pathlib import Path

import pytest

from tests import setup_data_support as support
from tools import setup_data as data
from tools import setup_files, setup_transaction

layout = support.layout
staged_data_launch = support.staged_data_launch


@pytest.mark.parametrize(("fault", "reason"), [
    ("install-id", "invalid data installation ID"),
    ("name", "invalid data generation name"),
    ("inode", "invalid data directory identity"),
    ("shape", "invalid data generation identity"),
    ("legacy-active", "invalid active and prior data generations"),
    ("same-name", "invalid active and prior data generations"),
    ("same-inode", "invalid active and prior data generations"),
])
def test_active_pointer_refuses_invalid_generation_identities(layout, fault, reason):
    legacy = data.active(layout.app, support.OWNER, layout.data)
    active = asdict(data.Generation("data." + support.TXN, (1, 2), (1, 3)))
    prior = asdict(legacy)
    if fault == "name":
        active["name"] = "../other"
    elif fault == "inode":
        active["data"] = [True, 3]
    elif fault == "shape":
        del active["outer"]
    elif fault == "legacy-active":
        active = prior.copy()
    elif fault == "same-name":
        prior["name"] = active["name"]
    elif fault == "same-inode":
        active["data"] = prior["data"]
    setup_files.write_safe(layout.app / data.POINTER, data._encoded({
        "format": 1, "install_id": support.OWNER, "active": active, "prior": prior,
    }))
    before = support.data_tree(layout.app, layout.backup)
    with pytest.raises(ValueError) as caught:
        data.active(layout.app, "invalid" if fault == "install-id" else support.OWNER, layout.data)
    assert str(caught.value) == reason
    assert support.data_tree(layout.app, layout.backup) == before


def test_active_managed_generation_refuses_a_writeable_outer_directory(layout):
    previous = data.active(layout.app, support.OWNER, layout.data)
    name = "data." + support.TXN
    outer = layout.app / name
    outer.mkdir(mode=0o700)
    candidate = data.Generation(name, (1, 2), (1, 3))
    setup_files.write_safe(layout.app / data.POINTER, data._encoded({
        "format": 1, "install_id": support.OWNER, "active": asdict(candidate), "prior": asdict(previous),
    }))
    before = support.data_tree(layout.app, layout.backup)
    with pytest.raises(ValueError) as caught:
        data.active(layout.app, support.OWNER, outer / "data")
    assert str(caught.value) == "untrusted managed data generation directory"
    assert support.data_tree(layout.app, layout.backup) == before


@pytest.mark.parametrize(("fault", "reason"), [
    ("missing-data", "the previous app must have one /data bind"),
    ("extra-proof", "legacy data must not have a generation proof bind"),
    ("wrong-config", "deployed config.toml is not from the verified appdata directory"),
    ("wrong-proof", "deployed proof bind does not match the active data generation"),
])
def test_deployed_data_checks_the_exact_config_and_proof_binds(layout, staged_data_launch, fault, reason):
    if fault == "missing-data":
        layout.old["mounts"].pop(0)
    elif fault == "extra-proof":
        layout.old["mounts"].append(support.mount(layout.helper, str(data.UPGRADE_MOUNT), rw=False))
    elif fault == "wrong-config":
        layout.old["mounts"][-1]["Source"] = str(layout.helper / "config.toml")
    else:
        staged_data_launch(retire="legacy")
        proof = next(row for row in layout.old["mounts"] if row["Destination"] == str(data.UPGRADE_MOUNT))
        proof["Source"] = str(layout.helper)
    before = support.data_tree(layout.app, layout.backup)
    with pytest.raises(ValueError) as caught:
        data.deployed(layout.app, support.OWNER, layout.old, "bot", 10001)
    assert str(caught.value) == reason
    assert support.data_tree(layout.app, layout.backup) == before


@pytest.mark.parametrize(("fault", "reason"), [
    ("share", "data cloning requires the installation's real appdata pool"),
    ("root", "invalid app data transaction root"),
    ("name", "invalid data transaction name"),
    ("pending", "data transaction does not match the pending setup run"),
    ("occupied", "data clone directory is already occupied"),
    ("progress", "the app data progress path is already occupied"),
])
def test_copy_intent_refuses_unverified_or_occupied_paths(layout, fault, reason):
    folder, args = layout.folder, layout.args
    if fault == "share":
        args = (Path("/mnt/user/appdata/app"), *args[1:])
    elif fault == "root":
        args = (layout.app, layout.helper, *args[2:])
    elif fault == "name":
        folder = layout.backup / "wrong-name"
    elif fault == "pending":
        setup_files.write_safe(layout.backup / "pending", b"/other/transaction\n")
    elif fault == "occupied":
        layout.dst.mkdir(mode=0o700)
        (layout.dst / "unknown").write_bytes(b"keep")
    else:
        setup_files.write_safe(data._progress_file(folder), b"external data")
    before = support.data_tree(layout.app, layout.backup)
    with pytest.raises(ValueError) as caught:
        if fault == "share":
            data.preflight(*args)
        else:
            data.begin(folder, *args)
    assert str(caught.value) == reason
    assert support.data_tree(layout.app, layout.backup) == before
    assert "app_data" not in setup_transaction.manifest(layout.folder)


@pytest.mark.parametrize(("fault", "reason"), [
    ("intent", "invalid app data recovery intent"),
    ("duplicate", "duplicate data generation identity"),
    ("bind-record", "invalid previous data bind record"),
    ("copy-policy", "invalid data copy policy"),
    ("omission", "copy omission must stay under the writable /data bind"),
    ("omission-type", "invalid data copy policy"),
    ("owner", "data transaction belongs to another installation"),
    ("copy-progress", "invalid app data copy progress"),
    ("launch-progress", "invalid app data launch progress"),
])
def test_clone_refuses_invalid_recovery_intent_or_progress(layout, fault, reason):
    folder = layout.folder
    data.begin(folder, *layout.args)
    manifest = setup_transaction.manifest(folder)
    intent = manifest["app_data"]
    if fault == "intent":
        intent["format"] = True
    elif fault == "duplicate":
        intent["retired"] = intent["source"]
    elif fault == "bind-record":
        del intent["binds"]["/data"]
    elif fault == "copy-policy":
        intent["uid"] = -1
    elif fault == "omission":
        intent["omit"] = [""]
    elif fault == "omission-type":
        intent["omit"] = [5]
    elif fault == "owner":
        owner = layout.backup / "install-identity.json"
        setup_files.write_safe(owner, data._encoded(json.loads(owner.read_bytes()) | {"install_id": "f" * 32}))
    else:
        _, progress = data._load(folder)
        change = {"phase": "ready"} if fault == "copy-progress" else {"launch": {"extra": support.APP_ID}}
        data._progress_write(folder, progress | change)
    if fault in {"intent", "duplicate", "bind-record", "copy-policy", "omission", "omission-type"}:
        setup_transaction.save(folder, manifest)
    before = support.data_tree(layout.app, layout.backup)
    with pytest.raises(ValueError) as caught:
        data.clone(folder)
    assert str(caught.value) == reason
    assert support.data_tree(layout.app, layout.backup) == before


@pytest.mark.parametrize("fault", ["none", "missing", "changed", "source"])
def test_previous_binds_verify_the_saved_selection_and_bind_sources(layout, staged_data_launch, fault):
    staged = staged_data_launch(retire="legacy")
    folder = layout.folder
    old = (layout.app / data.POINTER).read_bytes()
    if fault == "missing":
        old = None
        reason = "missing previous data selection from the backup"
    elif fault == "changed":
        old = data._encoded({
            "format": 1, "install_id": support.OWNER, "active": asdict(staged.generation),
            "prior": asdict(staged.previous),
        })
        reason = "previous data selection differs from its recorded launch"
    elif fault == "source":
        manifest = setup_transaction.manifest(folder)
        intent, progress = data._load(folder)
        intent["binds"]["/data"] = str(layout.data)
        setup_transaction.save(folder, manifest | {"app_data": intent})
        data._progress_write(folder, progress | {"intent": hashlib.sha256(data._encoded(intent)).hexdigest()})
        reason = "previous mount source differs from the verified data selection"
    before = support.data_tree(layout.app, layout.backup)
    if fault == "none":
        assert data.previous_binds(folder, old) == {
            "/data": str(staged.previous.path(layout.app)),
            "/config/config.toml": str(layout.cfg),
            str(data.UPGRADE_MOUNT): str(layout.app / staged.previous.name),
        }
    else:
        with pytest.raises(ValueError) as caught:
            data.previous_binds(folder, old)
        assert str(caught.value) == reason
    assert support.data_tree(layout.app, layout.backup) == before
