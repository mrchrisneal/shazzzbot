import hashlib
import json
import os
from pathlib import Path

import pytest

from shazzzbot.helper import footprint, generations, hooktrust
from tests.released_support import (
    V100_HELPER_HOME,
    V100_HELPER_HOOK,
    durable_files,
    load_released_install,
    released_helper_replay,
)
from tests.test_helper_support import stage_signed_bundle
from tools import (
    setup_helper,
    setup_helper_generation,
    setup_helper_only,
    setup_helper_transaction,
    setup_ledger,
    setup_schedule,
    setup_transaction,
)


class Interrupt(BaseException):
    pass


@pytest.mark.xdist_group("released-helper-only")
@pytest.mark.parametrize("phase", [
    "staged", "trial-ready", "drained", "selector", "public-ready", "committed", "retention", "rollback",
])
def test_released_helper_upgrade_interrupt(tmp_path, monkeypatch, phase):
    with load_released_install("helper-only") as (env, _):
        root = Path(env["STUB_ROOT"])
        home = V100_HELPER_HOME
        hook = V100_HELPER_HOOK / "script"
        work = root / "work"
        monkeypatch.setattr(footprint, "MOUNTINFO", root / "mountinfo")
        info = home.stat()
        owner = json.loads((home / ".identity.json").read_bytes())["install_id"]
        binding = {
            "SHAZZZBOT_HELPER_HOOK_DIR": str(hook.parent),
            "SHAZZZBOT_HELPER_HOME": str(home),
            "SHAZZZBOT_HELPER_APP": "",
            "SHAZZZBOT_HELPER_INSTALLING": "1",
            "SHAZZZBOT_HELPER_INODE": json.dumps([info.st_dev, info.st_ino]),
            "SHAZZZBOT_INSTALL_ID": owner,
        }
        for key, value in binding.items():
            monkeypatch.setenv(key, value)
        env.update(binding)
        with monkeypatch.context() as runtime:
            runtime.setattr(footprint, "WORK", work)
            footprint.ensure_socket()
        old_files = durable_files([hook, *(path for path in home.iterdir() if path.is_file())])
        snapshot = setup_transaction.snapshot(None, home, home / "transactions", 5)
        setup_helper_transaction.pending(home, snapshot)
        setup_helper_transaction.recovery(snapshot, ["1", "1", "0", ""])
        stage = tmp_path / "candidate"
        stage_signed_bundle(stage)
        for asset in stage.iterdir():
            asset.chmod(0o600)
        assert setup_helper_only.capture(home, stage, unattended=True) is False

        state = ["predecessor"]
        running = root / "running-helper"
        running.write_text("predecessor\n")

        def trial(path, descriptor, install_id):
            assert path == home and install_id == owner and state == ["predecessor"]
            with footprint.open_home(home) as fd:
                archive, _ = generations.select(fd, descriptor)
            assert archive == (stage / "helper.pyz").read_bytes()
            if phase == "staged":
                raise Interrupt(phase)
            state.append("trial-ready")

        def drain(path):
            assert path == home and state == ["predecessor", "trial-ready"]
            state.append("drained")
            running.write_text("stopped\n")

        def start(path, _config, _binary, *, provisional, committed_hook, generation):
            assert path == hook and state == ["predecessor", "trial-ready", "drained"]
            trust = hooktrust.parse_hook(hook.read_bytes(), str(home), str(hook), install_id=owner)
            assert trust["PENDING"] and generation == trust["ACTIVE"]
            assert provisional and committed_hook
            state.append("public-ready")
            running.write_text("candidate\n")

        monkeypatch.setattr(setup_helper, "trial", trial)
        monkeypatch.setattr(setup_helper, "drain", drain)
        monkeypatch.setattr(setup_helper, "start", start)
        cutover = setup_helper_generation.cutover

        def isolated_cutover(*args, **kwargs):
            with monkeypatch.context() as runtime:
                runtime.setattr(footprint, "WORK", work)
                cutover(*args, **kwargs)

        monkeypatch.setattr(setup_helper_generation, "cutover", isolated_cutover)
        watch, replace = setup_transaction.watch, setup_transaction.replace

        def cut_watch(folder, area, name):
            if phase == "trial-ready" and (area, name) == ("hook", "script"):
                raise Interrupt(phase)
            return watch(folder, area, name)

        def cut_replace(folder, area, name, *args, **kwargs):
            if phase == "drained" and (area, name) == ("hook", "script"):
                raise Interrupt(phase)
            if phase == "selector" and (area, name) == ("helper", ".identity.json"):
                raise Interrupt(phase)
            return replace(folder, area, name, *args, **kwargs)

        committed = phase in {"committed", "retention"}
        tx = home / "transactions"
        handoff = tx / hooktrust.HANDOFF
        older = None
        if phase == "retention":
            archive = (home / "helper.pyz").read_bytes()
            with footprint.open_home(home) as fd:
                descriptor = generations.stage(fd, archive, (home / "config.json").read_bytes(),
                                               hashlib.sha256(archive).hexdigest(), archive_format=0)
            older = home / hooktrust.GENERATION_ROOT / descriptor["id"]
            setup_ledger.record(home / setup_ledger.NAME, owner, str(older), "created")

        with monkeypatch.context() as cutting:
            cutting.setattr(setup_transaction, "watch", cut_watch)
            cutting.setattr(setup_transaction, "replace", cut_replace)

            def cut_prune(path, **kwargs):
                assert path == home and not handoff.exists() and not (tx / "pending").exists()
                assert older.is_dir()
                raise Interrupt(phase)

            if phase == "retention":
                cutting.setattr(setup_helper_generation, "prune", cut_prune)
            with pytest.raises(Interrupt, match=f"^{phase}$"):
                setup_helper_generation.install(home, hook, snapshot, None, stage, owner,
                                                helper_only=True, was_running=True, enable=True, start_now=True)
                if committed:
                    setup_helper_transaction.recovery(snapshot, ["1", "1", "1", ""])
                if phase == "retention":
                    setup_helper_generation.finish(home, hook)
                else:
                    raise Interrupt(phase)

        expected_steps = {"staged": 1, "trial-ready": 2, "drained": 3, "selector": 3}
        assert state == ["predecessor", "trial-ready", "drained", "public-ready"][:expected_steps.get(phase, 4)]
        assert setup_helper_transaction.recovery(snapshot)[:3] == ["1", "1", str(int(committed))]
        if phase != "retention":
            assert setup_helper_transaction.pending(home) == snapshot
        assert handoff.exists() == (phase not in {"staged", "trial-ready", "retention"})

        if phase == "rollback":
            cut = released_helper_replay(env, home, hook, running, work, cut_rollback=True)
            assert cut.returncode == -9, cut.stdout + cut.stderr
            assert hook.read_bytes() == old_files[hook][3]
            assert setup_helper_transaction.pending(home) == snapshot
            assert running.read_text() == "stopped\n"
        if phase == "retention":
            # The pending marker is already gone. A later finish retries retention.
            setup_helper_generation.finish(home, hook)
            assert not older.exists()
        else:
            replay = released_helper_replay(env, home, hook, running, work)
            assert replay.returncode == 0, replay.stdout + replay.stderr
            assert "Helper recovery complete." in replay.stdout
        if committed:
            trust = hooktrust.parse_hook(hook.read_bytes(), str(home), str(hook), install_id=owner)
            assert trust["TRUST_FORMAT"] == 2 and not trust["PENDING"]
            assert trust["PRIOR"]["archive_format"] == 0
            assert set(os.listdir(home / hooktrust.GENERATION_ROOT)) == {trust[x]["id"] for x in ("PRIOR", "ACTIVE")}
            assert setup_helper_only.current(home, stage, unattended=True)
            assert running.read_text() == "candidate\n"
        else:
            assert durable_files(old_files) == old_files
            assert running.read_text() == "predecessor\n"
        assert setup_helper_transaction.pending(home) is None
        assert setup_schedule.active(hook.parent) and not handoff.exists()
