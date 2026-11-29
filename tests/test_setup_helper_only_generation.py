import hashlib
import io
import json
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from shazzzbot.helper import footprint, generations
from shazzzbot.helper.generation_handoff import selector_state
from tests.test_helper_support import homes, installed, stage_signed_bundle, write_generation_identity
from tools import setup_files, setup_helper, setup_helper_generation, setup_schedule
from tools import setup_helper_only as helper

__all__ = ["homes"]


@pytest.fixture
def released_config_offer(homes, monkeypatch):
    home, stage = homes
    installed(home, stage)
    raw = b'{"format":1,"enabled":["vm"],"peer_uids":[10001]}'
    setup_files.write_safe(home / "config.json", raw)
    monkeypatch.setattr(footprint, "_shape", lambda path: ("pool", path.name))
    monkeypatch.setattr(helper, "installed_trust", lambda *_: {
        "TRUST_FORMAT": 0, "VERSION": "v1.0.0", "CONFIG_SHA256": hashlib.sha256(raw).hexdigest(),
    })
    stage_signed_bundle(stage)
    return home, stage, raw


@pytest.mark.transition("config-capture", "absent", 1, "forward")
def test_only_signed_release_can_automatically_materialize_the_released_profile(released_config_offer, capsys):
    home, stage, raw = released_config_offer
    assert not helper.current(home, stage)
    assert not helper.capture(home, stage, unattended=True)
    candidate = helper.approved(home, stage)
    capture = helper.captured(stage)
    assert capture["automatic"] and not capture["changed"]
    assert hashlib.sha256(candidate).hexdigest() == capture["candidate"] != capture["baseline"]
    assert json.loads(candidate) == {**json.loads(raw), "profile": "full"}
    helper.revalidate(home, stage)
    assert capsys.readouterr().out == ""
    (stage / helper.RELEASE_PROOF).unlink()
    assert not helper.capture(home, stage, unattended=True)
    assert helper.approved(home, stage) == raw
    assert not helper.captured(stage)["automatic"]


@pytest.mark.parametrize("name", ["helper.pyz", "helper-unraid.json", "shazzzbot-helper-unraid.py",
                                  helper.RELEASE_PROOF, "config.previous.json", "config.approved.json"])
@pytest.mark.transition("config-capture", "absent", 1, "refusal")
def test_signed_migration_refuses_replaced_release_or_config_bytes(released_config_offer, name):
    home, stage, _ = released_config_offer
    assert not helper.capture(home, stage, unattended=True)
    setup_files.write_safe(stage / name, (stage / name).read_bytes() + b"\n")
    with pytest.raises(ValueError, match="changed"):
        helper.revalidate(home, stage)


def test_signed_migration_that_changes_authority_needs_exact_confirmation(released_config_offer, monkeypatch, capsys):
    from shazzzbot.helper.platforms.unraid import Unraid

    home, stage, _ = released_config_offer
    vm = {**Unraid.operations["vm"], "extra": "extra"}
    monkeypatch.setattr(Unraid, "operations", {**Unraid.operations, "vm": vm})
    assert helper.capture(home, stage, unattended=True)
    capture = helper.captured(stage)
    assert capture["changed"] and not capture["automatic"]
    out = capsys.readouterr().out
    assert "authority could not be verified as unchanged" in out
    assert f"Candidate SHA-256: {capture['candidate']}" in out
    with pytest.raises(ValueError, match="displayed helper config digest changed"):
        helper.revalidate(home, stage, capture["baseline"])
    helper.revalidate(home, stage, capture["candidate"])


@pytest.mark.parametrize(("name", "message"), [
    ("helper-unraid.json", "helper platform manifest changed after release verification"),
    ("helper.pyz", "helper bundle changed after release verification"),
    ("shazzzbot-helper-unraid.py", "helper bundle file changed after release verification"),
])
def test_capture_checks_each_signed_bundle_binding_before_staging(released_config_offer, name, message):
    home, stage, raw = released_config_offer
    changed = stage / name
    setup_files.write_safe(changed, changed.read_bytes() + b"\n")
    before = {p.name: p.read_bytes() for p in stage.iterdir()}
    with pytest.raises(ValueError) as refused:
        helper.capture(home, stage)
    assert str(refused.value) == message
    assert (home / "config.json").read_bytes() == raw
    assert {p.name: p.read_bytes() for p in stage.iterdir()} == before


@pytest.mark.parametrize("fault", ["lost-release", "changed-candidate"])
def test_automatic_approval_rechecks_release_and_migration(released_config_offer, fault):
    home, stage, raw = released_config_offer
    assert not helper.capture(home, stage, unattended=True)
    record = helper.captured(stage)
    if fault == "lost-release":
        (stage / helper.RELEASE_PROOF).unlink()
        record["bundle"].pop(helper.RELEASE_PROOF)
        message = "automatic helper approval lost its release or baseline"
    else:
        setup_files.write_safe(stage / "config.approved.json", raw)
        record["candidate"] = hashlib.sha256(raw).hexdigest()
        message = "automatic helper approval no longer matches the signed migration"
    setup_files.write_safe(stage / "config.capture.json", json.dumps(record).encode())
    before = {p.name: p.read_bytes() for p in stage.iterdir()}
    with pytest.raises(ValueError) as refused:
        helper.revalidate(home, stage)
    assert str(refused.value) == message
    assert (home / "config.json").read_bytes() == raw
    assert {p.name: p.read_bytes() for p in stage.iterdir()} == before


@pytest.mark.parametrize("fault", ["zip", "shape", "entrypoint", "policy", "legacy-layout"])
def test_automatic_policy_fingerprint_checks_archive_members(released_config_offer, fault):
    _, stage, _ = released_config_offer
    raw = (stage / "helper.pyz").read_bytes()
    if fault == "zip":
        assert not helper._known_policy(b"not a zip", current_version=True)
        return
    target = {"shape": "TRUST_FORMAT", "entrypoint": "__main__.py", "policy": "helper/cli.py",
              "legacy-layout": "helper/config_migrate.py"}[fault]
    buffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as archive, zipfile.ZipFile(buffer, "w") as altered:
        for name in archive.namelist():
            if name == target and fault in {"shape", "legacy-layout"}:
                continue
            altered.writestr(name, b"changed" if name == target else archive.read(name))
    assert helper._known_policy(buffer.getvalue()) is (fault == "legacy-layout")
    assert not helper._known_policy(buffer.getvalue(), current_version=True)


@pytest.mark.parametrize("fault", ["candidate", "previous", "authority"])
def test_migration_requires_verified_policy_and_comparable_authority(released_config_offer, fault):
    home, stage, raw = released_config_offer
    candidate = b"unknown archive" if fault == "candidate" else (stage / "helper.pyz").read_bytes()
    trust = {"TRUST_FORMAT": 0, "VERSION": "v1.2.3" if fault == "previous" else "v1.0.0"}
    baseline = b"invalid config" if fault == "authority" else raw
    with footprint.open_home(home) as fd:
        assert helper._migrated_candidate(home, fd, trust, baseline, candidate) == (baseline, False)


def test_generation_capture_keeps_an_unattended_draft_inactive(homes, monkeypatch, capsys):
    home, stage = homes
    installed(home, stage)
    stage_signed_bundle(stage)
    monkeypatch.setattr(footprint, "resolve_home", lambda value: value)
    archive, entry, manifest = ((stage / name).read_bytes() for name in ("helper.pyz", *footprint.BUNDLE_FILES))
    config = (home / "config.json").read_bytes()
    with footprint.open_home(home) as fd:
        generation = generations.stage(fd, archive, config, hashlib.sha256(archive).hexdigest(),
                                       archive_format=2, bundle=(entry, manifest))
    hook = footprint.HOOK
    body = setup_schedule.generation_hook(home, hook, entry, "a" * 32, generation, None)
    write_generation_identity(home, hook, selector_state(body, pending=True), active=True)
    with pytest.raises(ValueError, match=r"^helper generation needs recovery$"):
        helper.installed(home)
    write_generation_identity(home, hook, body, active=True)
    assert helper.installed(home)
    draft = config + b"\n"
    setup_files.write_safe(home / "config.json", draft)
    assert helper.capture(home, stage)
    folder = stage / "backup"
    helper.backup_config(home, stage, folder)
    assert not folder.exists()
    capsys.readouterr()
    helper.main(["capture", str(home), str(stage), "baseline-only"])
    assert helper.captured(stage)["automatic"] and helper.approved(home, stage) == config
    assert (home / "config.json").read_bytes() == draft
    helper.main(["candidate-digest", str(stage)])
    assert capsys.readouterr().out == hashlib.sha256(config).hexdigest() + "\n"
    selected = home / "generations" / generation["id"] / "config.json"
    setup_files.write_safe(selected, config + b" ")
    captured = (stage / "config.capture.json").read_bytes()
    with pytest.raises(ValueError, match=r"^helper generation configuration changed$"):
        helper.capture(home, stage)
    assert selected.read_bytes() == config + b" "
    assert (stage / "config.capture.json").read_bytes() == captured


@pytest.mark.parametrize(("action", "function", "args", "expected", "flags", "result", "output"), [
    ("format", "candidate_format", (), (), {}, 2, "2\n"),
    ("timeout", "cutover_timeout", ("1", "0"), (), {"was_running": True, "start_now": False}, 30, "30\n"),
    ("install", "install", ("hook", "snap", "app", "stage", "owner", "0", "1", "0", "1"),
     (Path("hook"), Path("snap"), Path("app"), Path("stage"), "owner"),
     {"helper_only": False, "was_running": True, "enable": False, "start_now": True}, None, ""),
    ("recovery-process", "recovery_process", ("snap", "", "signal"), (Path("snap"), None, "signal"), {}, None, ""),
    ("finish", "finish", ("hook",), (Path("hook"),), {}, None, ""),
    ("rollback", "clear_rollback", ("snap",), (Path("snap"),), {}, None, ""),
    ("uninstall", "prune", (), (), {"uninstall": True}, ["removed generation"], "removed generation\n"),
    ("retain", "prune", (), (), {}, [], ""),
])
def test_generation_cli_dispatches_paths_and_flags(monkeypatch, capsys, action, function, args,
                                                   expected, flags, result, output):
    backend = setup_helper if action == "timeout" else setup_helper_generation
    operation = Mock(return_value=result)
    monkeypatch.setattr(backend, function, operation)
    helper.main(["generation-" + action, "/home", *args])
    operation.assert_called_once_with(Path("/home"), *expected, **flags)
    assert capsys.readouterr() == (output, "")


def test_helper_cli_refuses_invalid_modes_and_redacts_generation_errors(homes, monkeypatch, capsys):
    home, stage = map(str, homes)
    monkeypatch.setenv("SHAZZZBOT_SETUP_DEBUG", "1")
    for args, message in [
        (["current", home, stage, "unknown"], "invalid helper current check mode"),
        (["generation-unknown", home], "unknown helper generation inspection"),
    ]:
        with pytest.raises(ValueError) as refused:
            helper.main(args)
        assert str(refused.value) == message
    monkeypatch.setattr(setup_helper_generation, "finish", Mock(side_effect=OSError("private path")))
    monkeypatch.setattr(helper, "require_profile", Mock(side_effect=RecursionError("private config")))
    for args, message in [
        (["generation-finish", home, "hook"], "Cannot verify the committed helper handoff (OSError)."),
        (["profile", home, "full"], "invalid verified helper configuration"),
        (["capture", home, stage, "unknown"], "Cannot verify the helper config capture (ValueError)."),
    ]:
        with pytest.raises(SystemExit) as refused:
            helper.main(args)
        assert refused.value.code == message
    assert capsys.readouterr() == ("", "")
