import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest

from shazzzbot.helper import recovery_journal
from tests.released_support import (
    V100_CASES,
    durable_files,
    load_released_install,
    released_app_phase,
    upgrade_docker_model,
)
from tests.setup_shkit import ROOT, SOURCE_FILES
from tools import setup_data, setup_transaction

COMMON_CUTS = ("file", "trial-ready", "data-selection", "committed", "cleanup", "rollback")
COMPOSE_CUTS = ("create", "start")
BUILD_CUTS = ("build",)
PUSH_CUTS = {
    "docker-run": {"trial-ready", "data-selection", "rollback"},
    "compose-image": {"file", "create", "start"},
    "compose-build": {"build", "committed"},
    "relay-docker-run": {"trial-ready", "cleanup"},
    "relay-compose-image": {"create", "start"},
    "relay-compose-build": {"build", "rollback"},
}
FULL_MATRIX_ONLY = pytest.mark.skipif(
    os.environ.get("SHAZZZBOT_FULL_MATRIX") != "1",
    reason="full released matrix runs on the daily schedule",
)


@pytest.mark.parametrize(("path", "phase"), [
    pytest.param(path, phase, marks=(
        pytest.mark.xdist_group(f"released-{path}"),
        *(() if phase in PUSH_CUTS[path] else (FULL_MATRIX_ONLY,)),
    ))
    for path, (role, method) in V100_CASES.items() if role != "helper"
    for phase in COMMON_CUTS + (COMPOSE_CUTS if method.startswith("compose-") else ())
    + (BUILD_CUTS if method == "compose-build" else ())
])
def test_released_app_upgrade_interrupt(path, phase):
    role, method = V100_CASES[path]
    with load_released_install(path, verify=False) as (env, _):
        root = Path(env["STUB_ROOT"])
        app = Path(env["SHAZZZBOT_APP_DIR"])
        backups = Path(env["SHAZZZBOT_BACKUP_DIR"])
        upgrade_docker_model(root, method, role)
        (root / "work").mkdir(mode=0o700)
        source = root / ("remote-repo" if method == "compose-build" else "cut-source")
        for name in SOURCE_FILES:
            target = source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, target)
            target.chmod(0o644)
        env["SHAZZZBOT_INSTALL_ID"] = json.loads((app / ".setup-identity").read_bytes())["install_id"]
        data = app / "data"
        payload = data / "preserved"
        payload.write_bytes(b"released state\n")
        os.chown(payload, 10001, 0)
        originals = durable_files(path for path in app.rglob("*") if path.is_file())
        tags = sorted(root.glob("tag_*"))
        previous_tags = durable_files(tags)

        result = released_app_phase(env, role, method, phase)
        assert result.returncode == -9, result.stdout + result.stderr
        assert (root / "reached").read_text() == phase + "\n"
        pending = backups / "pending"
        snapshot = Path(pending.read_text().strip())
        journal = backups / f"journal.{snapshot.name}"
        record = recovery_journal.parse(journal.read_bytes(), snapshot.name)
        committed = phase in {"committed", "cleanup"}
        assert record["committed"] == str(int(committed))
        assert record["service_changed"] == str(int(phase not in {"file", "build"}))
        assert record["build_started"] == str(int(method == "compose-build" and phase != "file"))
        if phase == "build":
            assert durable_files(tags) != previous_tags
        manifest = setup_transaction.manifest(snapshot)
        assert ("app_data" in manifest) == (phase != "build")
        if phase != "build":
            intent = manifest["app_data"]
            progress = json.loads((backups / f"app-data.{snapshot.name}.json").read_bytes())
            assert progress["phase"] == ("absent" if phase == "file" else "ready")
            assert bool(progress["launch"]) == (phase not in {"file", "create"})
            if phase == "cleanup":
                assert (app / intent["candidate"] / "committed").read_text() == intent["candidate"] + "\n"
        pointer = app / ".setup-data"
        assert pointer.exists() == (committed or phase == "data-selection")
        if pointer.exists():
            assert manifest["files"]["app/.setup-data"]["after"] == hashlib.sha256(pointer.read_bytes()).hexdigest()
        if phase == "committed":
            assert (app / ".setup-state").read_bytes() != originals[app / ".setup-state"][3]
        if phase == "rollback":
            cut = released_app_phase(env, role, method, phase, replay=True)
            assert cut.returncode == -9, cut.stdout + cut.stderr
            assert (root / "reached").read_text() == "restore-apply\n"
            assert pending.exists() and journal.exists()
        result = released_app_phase(env, role, method, "", replay=True)
        assert result.returncode == 0, result.stdout + result.stderr
        assert not pending.exists() and not journal.exists()
        if committed:
            active = setup_data.Generation.load(json.loads(pointer.read_bytes())["active"])
            assert (active.path(app) / payload.name).read_bytes() == payload.read_bytes()
            assert (active.path(app).parent / "committed").read_text() == active.name + "\n"
        else:
            assert durable_files(originals) == originals
            assert not pointer.exists() and not list(app.glob("data.*"))
            assert sorted(root.glob("tag_*")) == tags
            assert durable_files(tags) == previous_tags
        assert not list(backups.glob("launch.*"))
