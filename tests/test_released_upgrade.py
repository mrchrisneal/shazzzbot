import json
import os
import pty
import subprocess
from pathlib import Path

import pytest

from shazzzbot.helper import footprint, hooktrust
from tests.released_support import (
    UPGRADE_REVISION,
    V100_CASES,
    V100_HELPER_HOME,
    V100_HELPER_HOOK,
    durable_files,
    load_released_install,
    offer_signed_helper,
    stage_upgrade,
    upgrade_docker_model,
    upgrade_helper_host,
)
from tests.setup_shkit import ROOT, run
from tools import setup_config, setup_data, setup_helper_transaction, setup_ledger, setup_schedule, setup_transaction


def app_files(app):
    return sorted(path for path in app.iterdir() if path.is_file()) + sorted(
        path for path in (app / "docker-proxy").glob("*") if path.is_file()
    )


def app_runtime(root):
    entries = root / "ids"
    return durable_files([*sorted(entries.iterdir()), *sorted(root.glob("run_*")),
                          *(root / f"runtime_{path.name}" for path in sorted(entries.iterdir()))])


def installation(env):
    app = Path(env["SHAZZZBOT_APP_DIR"])
    root = Path(env["STUB_ROOT"])
    durable = durable_files(app_files(app))
    layout = json.loads((app / ".setup-data").read_bytes())
    active = setup_data.Generation.load(layout["active"]).path(app)
    storage = durable_files(path for directory in (app / "data", active)
                            for path in directory.rglob("*") if path.is_file())
    return durable, storage, app_runtime(root)


@pytest.mark.transition("data-intent", "absent", 1, "forward")
@pytest.mark.transition("data-progress", "absent", 1, "forward")
@pytest.mark.transition("data-pointer", "absent", 1, "forward")
@pytest.mark.transition("data-admission", "absent", "data-generation-v1", "forward")
@pytest.mark.transition("launch-record", "absent", 1, "forward")
@pytest.mark.transition("install-ledger", "absent", 1, "forward")
@pytest.mark.parametrize("path", [
    pytest.param(path, marks=pytest.mark.xdist_group(f"released-{path}"))
    for path, (role, _) in V100_CASES.items() if role != "helper"
])
def test_released_app_upgrade_and_noop(path):
    role, method = V100_CASES[path]
    with load_released_install(path) as (env, _):
        root = Path(env["STUB_ROOT"])
        app = Path(env["SHAZZZBOT_APP_DIR"])
        backups = Path(env["SHAZZZBOT_BACKUP_DIR"])
        tag = "v" + (ROOT / "VERSION").read_text().strip()
        build = method == "compose-build"
        stage_upgrade(root, tag, build=build)
        upgrade_docker_model(root, method, role)
        owner = json.loads((app / ".setup-identity").read_bytes())["install_id"]
        legacy = app / "data"
        state = legacy / "released-data.txt"
        state.write_bytes(b"state to preserve\n")
        os.chown(state, 10001, 0)
        original = durable_files(path for path in legacy.rglob("*") if path.is_file())
        original_env = setup_config.dotenv((app / ".env").read_text())
        config = (app / "config.toml").read_bytes() if role == "bot" else None
        old_ids = {path.name for path in (root / "ids").iterdir()}

        args = ("--role", role, "--upgrade", "--unattended", "--no-helper")
        result = run(env, *args)
        assert result.returncode == 0, result.stdout + result.stderr
        ref = UPGRADE_REVISION if build else tag
        assert json.loads((app / ".setup-state").read_bytes())["ref"] == ref
        assert json.loads((app / ".setup-identity").read_bytes())["install_id"] == owner
        if config is not None:
            assert (app / "config.toml").read_bytes() == config
        saved_env = setup_config.dotenv((app / ".env").read_text())
        assert {key: saved_env[key] for key in original_env if key != "DOCKER_GID"} == {
            key: value for key, value in original_env.items() if key != "DOCKER_GID"
        }
        layout = json.loads((app / ".setup-data").read_bytes())
        generation = setup_data.Generation.load(layout["active"])
        active = generation.path(app)
        assert layout["format"] == 1 and layout["install_id"] == owner and layout["prior"]["name"] == "data"
        assert (active.parent / "committed").read_text() == generation.name + "\n"
        snapshot = backups / generation.name.removeprefix("data.")
        intent = setup_transaction.manifest(snapshot)["app_data"]
        assert intent["format"] == 1 and intent["candidate"] == generation.name
        progress = json.loads((backups / f"app-data.{snapshot.name}.json").read_bytes())
        assert progress["format"] == 1 and progress["phase"] == "ready"
        assert durable_files(original) == original
        assert durable_files(active / path.relative_to(legacy) for path in original) == {
            active / path.relative_to(legacy): metadata for path, metadata in original.items()
        }
        assert json.loads((backups / setup_ledger.NAME).read_bytes())["install_id"] == owner
        containers = {path.read_text().strip(): path.name for path in (root / "ids").iterdir()}
        assert set(containers.values()).isdisjoint(old_ids)
        primary = "shazzzbot" if role == "bot" else "shazzzbot-relay" if method == "docker-run" else "relay"
        runtime = json.loads((root / f"runtime_{containers[primary]}").read_bytes())
        assert {mount["Destination"]: mount["Source"] for mount in runtime["mounts"]}["/data"] == str(active)
        assert progress["launch"][primary]["id"] == containers[primary]
        assert not (backups / "pending").exists()
        assert not list(backups.glob("journal.*")) and not list(backups.glob("launch.*"))
        committed = installation(env)

        result = run(env, *args)
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"the {role} already runs {ref[:12]}; nothing to change" in result.stdout
        assert installation(env) == committed
        assert not (backups / "pending").exists()
        assert not list(backups.glob("journal.*")) and not list(backups.glob("launch.*"))


def helper_installation():
    home = V100_HELPER_HOME
    return durable_files([V100_HELPER_HOOK / "script", *(path for path in home.rglob("*")
                         if path.is_file() and path.name != "helper.log")])


@pytest.mark.xdist_group("released-helper-only")
def test_released_helper_recovery_command_uses_resolved_home_in_a_clean_shell(monkeypatch):
    with load_released_install("helper-only") as (env, _):
        root = Path(env["STUB_ROOT"])
        home = V100_HELPER_HOME
        tag = "v" + (ROOT / "VERSION").read_text().strip()
        stage_upgrade(root, tag, build=False)
        upgrade_helper_host(root)
        offer_signed_helper(root, tag)
        info = home.stat()
        owner = json.loads((home / ".identity.json").read_bytes())["install_id"]
        config = home / "config.json"
        before = config.read_bytes()
        with monkeypatch.context() as snapshot_env:
            snapshot_env.setattr(footprint, "MOUNTINFO", root / "mountinfo")
            for key, value in {
                "SHAZZZBOT_HELPER_HOME": str(home), "SHAZZZBOT_HELPER_HOOK_DIR": str(V100_HELPER_HOOK),
                "SHAZZZBOT_HELPER_INODE": json.dumps([info.st_dev, info.st_ino]), "SHAZZZBOT_HELPER_APP": "",
                "SHAZZZBOT_HELPER_INSTALLING": "1", "SHAZZZBOT_INSTALL_ID": owner,
            }.items():
                snapshot_env.setenv(key, value)
            snapshot = setup_transaction.snapshot(None, home, home / "transactions", 5)
            setup_transaction.replace(snapshot, "helper", "config.json", before + b"\n")
            setup_helper_transaction.pending(home, snapshot)

        pending = home / "transactions/pending"
        assert not (snapshot / "recovery.json").exists()
        refused = run(env, "--helper-only", "--yes")
        assert refused.returncode == 1, refused.stdout + refused.stderr
        prompt = "To verify the backup and restore it, run: "
        command, = [line.split(prompt, 1)[1] for line in refused.stderr.splitlines() if prompt in line]
        setup = (root / "bundle/setup.sh").resolve()
        assert command == f"SHAZZZBOT_HELPER_DIR={home} bash {setup} --helper-only --recover"
        assert pending.exists() and config.read_bytes() == before + b"\n"

        clean_env = {key: env[key] for key in ("PATH", "STUB_ROOT", "STUB_LOG", "STUB_DOCKER_MODEL",
                                               "SHAZZZBOT_LOCK_FILE", "SHAZZZBOT_UNRAID_MARKER")}
        master, terminal = pty.openpty()
        try:
            os.write(master, b"n\n")
            recovered = subprocess.run(["bash", "-c", command], cwd=root / "bundle", env=clean_env, stdin=terminal,
                                       capture_output=True, text=True, check=False, timeout=60)
        finally:
            os.close(terminal)
            os.close(master)
        assert recovered.returncode == 0, recovered.stdout + recovered.stderr
        assert "Start the host helper after it is restored? [y/N]" in recovered.stderr
        assert "Helper recovery complete." in recovered.stdout
        assert config.read_bytes() == before and not pending.exists()


@pytest.mark.transition("helper-trust", 0, 2, "forward")
@pytest.mark.transition("generation-handoff", "absent", 1, "forward")
@pytest.mark.transition("config-capture", "absent", 1, "forward")
@pytest.mark.transition("signed-inventory", "absent", 1, "forward")
@pytest.mark.xdist_group("released-helper-only")
def test_released_helper_upgrade_and_noop():
    with load_released_install("helper-only") as (env, _):
        root = Path(env["STUB_ROOT"])
        tag = "v" + (ROOT / "VERSION").read_text().strip()
        home = V100_HELPER_HOME
        stage_upgrade(root, tag, build=False)
        upgrade_helper_host(root)
        offer_signed_helper(root, tag)
        owner = json.loads((home / ".identity.json").read_bytes())["install_id"]
        key = durable_files([home / "api.key"])
        old_config = (home / "config.json").read_bytes()
        old_archive = (home / "helper.pyz").read_bytes()
        args = ("--helper-only", "--yes")
        result = run(env, *args)
        assert result.returncode == 0, result.stdout + result.stderr
        hook = V100_HELPER_HOOK / "script"
        trust = hooktrust.parse_hook(hook.read_bytes(), str(home), str(hook), install_id=owner)
        assert trust["TRUST_FORMAT"] == 2 and not trust["PENDING"]
        assert trust["PRIOR"]["archive_format"] == 0
        generation_root = home / hooktrust.GENERATION_ROOT
        assert {path.name for path in generation_root.iterdir()} == {trust[x]["id"] for x in ("ACTIVE", "PRIOR")}
        candidate = generation_root / trust["ACTIVE"]["id"]
        prior = generation_root / trust["PRIOR"]["id"]
        assert (candidate / "helper.pyz").read_bytes() == (root / "helper-offer/helper.pyz").read_bytes()
        assert (prior / "helper.pyz").read_bytes() == old_archive
        assert (prior / "config.json").read_bytes() == old_config
        assert json.loads((candidate / "config.json").read_bytes()) == json.loads(old_config) | {"profile": "full"}
        assert durable_files(key) == key
        assert setup_schedule.active(V100_HELPER_HOOK)
        assert not (home / "transactions/pending").exists()
        committed = helper_installation()

        result = run(env, *args)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "helper is current; nothing to install" in result.stdout
        assert helper_installation() == committed
        assert not (home / "transactions/pending").exists()
