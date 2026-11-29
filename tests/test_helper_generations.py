import asyncio
import hashlib
import hmac
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from shazzzbot.helper import config as helper_config
from shazzzbot.helper import files as helper_files
from shazzzbot.helper import footprint, generation_handoff, generation_ready, generations, hooktrust
from shazzzbot.helper import server as helper_server
from shazzzbot.helper.auth import canonical
from shazzzbot.helper.constants import PROTOCOL
from tests.test_helper_support import OWNER, archive_bytes, hook_bytes, write_generation_identity
from tools import build_helper, setup_files, setup_helper, setup_helper_generation, setup_schedule, setup_transaction

HOME = "/mnt/pool/appdata/helper"
HOOK = "/boot/user.scripts/scripts/shazzzbot-helper/script"
def _descriptor(**changes):
    return {"id": "b" * 32, "archive_format": 2, "archive_sha256": "c" * 64, "config_sha256": "d" * 64, **changes}


def _hook(**changes):
    values = {"TRUST_FORMAT": 2, "HOME": HOME, "HOOK": HOOK, "INSTALL_ID": OWNER, "ENTRY_SHA256": "e" * 64,
              "PENDING": False,
              "ACTIVE": _descriptor(), "PRIOR": _descriptor(id="f" * 32, archive_format=0), **changes}
    return "".join(f"{name} = {json.dumps(value)}\n" for name, value in values.items()).encode()


def test_format_2_binds_both_generations_to_the_install():
    parsed = hooktrust.parse_hook(_hook(), HOME, HOOK, install_id=OWNER)
    assert parsed["ACTIVE"] == _descriptor()
    assert parsed["PRIOR"] == _descriptor(id="f" * 32, archive_format=0)
    assert hooktrust.parse_hook(_hook(PRIOR=None), HOME, HOOK, install_id=OWNER)["PRIOR"] is None
    for install_id in (None, "c" * 32):
        with pytest.raises(ValueError, match="install ID"):
            hooktrust.parse_hook(_hook(), HOME, HOOK, install_id=install_id)
    with pytest.raises(ValueError, match="install ID"):
        hooktrust.replace_hook(_hook(), HOME, HOOK, ["a" * 64], "b" * 64)


@pytest.mark.parametrize(("changes", "reason"), [
    ({"TRUST_FORMAT": 3}, "trust format"),
    ({"PINS": ["c" * 64]}, "trust fields"),
    ({"ACTIVE": _descriptor(id="../bad")}, "generation ID"),
    ({"ACTIVE": _descriptor(archive_format=0)}, "archive format"),
    ({"PRIOR": _descriptor(archive_format=False)}, "archive format"),
    ({"PRIOR": _descriptor()}, "duplicate helper generation ID"),
    ({"ENTRY_SHA256": "bad"}, "trust digest"),
])
def test_format_2_rejects_mixed_or_invalid_descriptors(changes, reason):
    with pytest.raises(ValueError, match=reason):
        hooktrust.parse_hook(_hook(**changes), HOME, HOOK, install_id=OWNER)


def test_format_2_rejects_noncanonical_paths_and_duplicate_json_keys():
    for path in (f"{HOME}/.", f"{HOME}/../helper", f"{HOME}/"):
        with pytest.raises(ValueError, match="trust paths"):
            hooktrust.parse_hook(_hook(HOME=path), path, HOOK, install_id=OWNER)
    body = _hook().replace(b'"archive_format": 2', b'"archive_format": 0, "archive_format": 2')
    with pytest.raises(ValueError, match="duplicate helper trust field"):
        hooktrust.parse_hook(body, HOME, HOOK, install_id=OWNER)


@pytest.mark.parametrize("version", [0, 1, 2])
def test_archive_reader_requires_the_expected_format_after_digest_admission(version):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("__main__.py", "raise RuntimeError('must not execute')")
        if version:
            archive.writestr("TRUST_FORMAT", f"{version}\n")
    data = buffer.getvalue()
    digest = hashlib.sha256(data).hexdigest()
    assert hooktrust.trust_archive(data, [digest], expected_format=version) == digest
    with pytest.raises(ValueError, match="trust format"):
        hooktrust.trust_archive(data, [digest], expected_format=(version + 1) % 3)
    with pytest.raises(ValueError, match="pinned by flash"):
        hooktrust.trust_archive(data, ["a" * 64], expected_format=version)


@pytest.fixture
def staged(tmp_path, monkeypatch):
    mount = tmp_path / "mnt"
    home = mount / "pool" / "appdata" / "home"
    home.mkdir(mode=0o700, parents=True)
    hook = tmp_path / "script"
    write_generation_identity(home, hook, b"previous")
    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    work.joinpath("socket").mkdir(mode=0o750)
    monkeypatch.setattr(footprint, "MNT", mount)
    monkeypatch.setattr(footprint, "WORK", work)
    monkeypatch.setattr(footprint, "HOOK", hook)
    monkeypatch.setattr(footprint, "open_home", lambda value: setup_files.opened(
        footprint.home(value) if isinstance(value, dict) else value, directory=True))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("TRUST_FORMAT", "2\n")
    raw = buffer.getvalue()
    entry = build_helper.entry_source(Path(__file__).resolve().parents[1] / "shazzzbot-helper-unraid.py")
    with footprint.open_home(home) as fd:
        active = generations.stage(fd, raw, b"active config", hashlib.sha256(raw).hexdigest(), archive_format=2,
                                   bundle=(entry, b"{}"))
        prior = generations.stage(fd, raw, b"prior config", hashlib.sha256(raw).hexdigest(), archive_format=2)
    return home, hook, work, raw, active, prior


def test_generations_hold_independent_pinned_pairs_and_refuse_changed_config(staged):
    home, _, _, archive, active, prior = staged
    replacement = home / "generations" / active["id"] / "config.json"
    with footprint.open_home(home) as fd:
        assert generations.select(fd, active) == (archive, b"active config")
        assert generations.select(fd, prior) == (archive, b"prior config")
        setup_files.write_safe(replacement, b"modified")
        with pytest.raises(ValueError, match="configuration changed"):
            generations.select(fd, active)
        replacement.unlink()
        replacement.symlink_to(home / "generations" / prior["id"] / "config.json")
        with pytest.raises(OSError):
            generations.select(fd, active)
        assert generations.select(fd, prior) == (archive, b"prior config")


def test_stage_flushes_generation_and_both_parent_directories(staged, monkeypatch):
    home, _, _, archive, _, _ = staged
    paths = []
    fsync = os.fsync

    def record(fd):
        paths.append(footprint.fd_path(fd).readlink())
        fsync(fd)

    monkeypatch.setattr(generations.os, "fsync", record)
    with footprint.open_home(home) as fd:
        descriptor = generations.stage(fd, archive, b"new config", hashlib.sha256(archive).hexdigest(),
                                       archive_format=2)
    root = home / "generations"
    assert paths[-3:] == [root / descriptor["id"], root, home]


def _selector(home, hook, active, prior, *, pending=False):
    entry = Path(__file__).resolve().parents[1] / "shazzzbot-helper-unraid.py"
    return setup_schedule.generation_hook(home, hook, build_helper.entry_source(entry), OWNER, active, prior,
                                          pending=pending)


def test_generation_flash_selector_is_standalone_python(staged):
    home, hook, _, _, active, prior = staged
    for previous in (None, prior):
        body = _selector(home, hook, active, previous)
        trust = hooktrust.parse_hook(body, str(home), str(hook), install_id=OWNER)
        assert (trust["ACTIVE"], trust["PRIOR"]) == (active, previous)
        source = body.partition(b"<<'SHAZZZBOT_HELPER_PY'\n")[2].removesuffix(b"SHAZZZBOT_HELPER_PY\n")
        assert b"from shazzzbot" not in source
        compile(source, str(hook), "exec")


@pytest.mark.parametrize("draft", [None, b"not JSON", b'{"installation_policy":"/outside"}'])
def test_embedded_format_one_boot_recovers_the_pinned_config(staged, monkeypatch, caplog, draft):
    from tests.test_helper_support import hook_bytes

    home, old_hook, work, _, _, _ = staged
    plugin = old_hook.parent / "user.scripts"
    hook = plugin / "scripts" / "shazzzbot-helper" / "script"
    hook.parent.mkdir(parents=True)
    source = home / "shazzzbot-helper-unraid.py"
    entry = Path(__file__).resolve().parents[1] / source.name
    program = build_helper.entry_source(entry)
    setup_files.write_safe(source, program)
    spec = importlib.util.spec_from_file_location("format_one_boot", source)
    embedded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(embedded)
    monkeypatch.setattr(embedded, "WORK", work)
    baseline = json.dumps({"format": 1, "key_file": str(home / "api.key"),
                           "socket": str(work / "socket/helper.sock"),
                           "installation_policy": str(home / "policy.json")}).encode()
    digest = "a" * 64
    setup_files.write_safe(home / "helper-unraid.json", json.dumps({
        "format": 1, "platform": "unraid", "version": "v1.0.0", "revision": "a" * 40,
        "files": {source.name: {"sha256": hashlib.sha256(program).hexdigest(), "size": len(program)}},
    }).encode())
    setup_files.write_safe(home / "policy.json", json.dumps({
        "format": 1, "artifact": str(home / "helper.pyz"), "sha256": digest, "config": str(home / "config.json"),
    }).encode())
    setup_files.write_safe(home / "api.key", b"a" * 32)
    setup_files.write_safe(home / "config.pinned.json", baseline)
    schedule = {"shazzzbot-helper": {"frequency": "boot", "script": str(hook)}}
    setup_files.write_safe(plugin / "schedule.json", json.dumps(schedule).encode())
    live = home / "config.json"
    if draft is not None:
        setup_files.write_safe(live, draft)
    write_generation_identity(home, hook, hook_bytes(home, hook, baseline, [digest]), active=True)
    hook.chmod(0o700)
    drafts = () if draft is None else (draft, b"different draft", draft)
    with caplog.at_level("DEBUG"), footprint.open_home(home) as fd:
        config = embedded.active(fd, home, hook)
        assert config["installation_policy"] == str(home / "policy.json")
        embedded.reconcile(fd, home, hook, config, digest)
        for raw in drafts:
            setup_files.write_safe(live, raw)
            embedded.reconcile(fd, home, hook, embedded.active(fd, home, hook), digest)
            assert live.read_bytes() == baseline
        assert embedded.active(fd, home, hook)["_config_restore"] is None
    assert live.read_bytes() == baseline
    saved_drafts = list(home.glob("config.draft.*.json"))
    assert sorted(saved.read_bytes() for saved in saved_drafts) == sorted(set(drafts))
    for saved in saved_drafts:
        assert saved.name == f"config.draft.{hashlib.sha256(saved.read_bytes()).hexdigest()[:16]}.json"
        assert saved.name in caplog.text
        assert saved.stat().st_mode & 0o777 == 0o600


def test_runtime_uses_the_pinned_generation_and_refuses_pending(staged, monkeypatch):
    home, _, _, archive, _, prior = staged
    plugin = home.parent / "user.scripts"
    hook = plugin / "scripts" / "shazzzbot-helper" / "script"
    hook.parent.mkdir(parents=True)
    monkeypatch.setattr(footprint, "HOOK", hook)
    schedule = {"shazzzbot-helper": {"frequency": "boot", "script": str(hook)}}
    (plugin / "schedule.json").write_text(json.dumps(schedule))
    setup_files.write_safe(home / "api.key", b"a" * 32)
    setup_files.write_safe(home / "config.json", b"unapproved draft")
    platform = SimpleNamespace(operations={}, readonly={"tasks"}, ensure_safe=AsyncMock())
    config = b'{"format":1,"enabled":["tasks"]}'
    entry = build_helper.entry_source(Path(__file__).resolve().parents[1] / "shazzzbot-helper-unraid.py")
    with footprint.open_home(home) as fd:
        active = generations.stage(fd, archive, config, hashlib.sha256(archive).hexdigest(), archive_format=2,
                                   bundle=(entry, b"{}"))
        body = _selector(home, hook, active, prior)
        write_generation_identity(home, hook, body, active=True)
        monkeypatch.setattr(footprint, "ensure_socket", lambda _gid: None)
        path = home / "config.json"
        loaded, key = helper_config._load_config(path, platform, fd, active["config_sha256"], generation=active["id"])
        assert loaded["enabled"] == ["tasks"] and key == b"a" * 32
        assert path.read_bytes() == b"unapproved draft"
        pending = home / "transactions" / "pending"
        pending.parent.mkdir(mode=0o700)
        marker = b"verified setup snapshot\n"
        setup_files.write_safe(pending, marker)
        with pytest.raises(ValueError, match="recovery is pending"):
            footprint.guard(loaded)
        write_generation_identity(home, hook, _selector(home, hook, active, prior, pending=True), active=True)
        claimed = hashlib.sha256(marker).hexdigest()
        provisional, _ = helper_config._load_config(path, platform, fd, active["config_sha256"],
                                                     generation=active["id"], provisional=claimed,
                                                     committed_hook=hashlib.sha256(body).hexdigest())
        footprint.guard(provisional, readiness=True)
        with pytest.raises(ValueError, match="recovery is pending"):
            footprint.guard(provisional)
        setup_files.write_safe(pending, b"different snapshot\n")
        with pytest.raises(ValueError, match="marker changed"):
            footprint.guard(provisional, readiness=True)
        pending.unlink()
        with pytest.raises(ValueError, match="recovery is pending"):
            footprint.guard(provisional, readiness=True)
        setup_files.write_safe(pending, marker)
        old_identity = footprint.identity(fd)
        identity = dict(old_identity)
        identity["hook_sha256"] = hashlib.sha256(body).hexdigest()
        setup_files.write_safe(home / ".identity.json", json.dumps(identity).encode())
        footprint.guard(provisional, readiness=True)
        with pytest.raises(ValueError, match="hook changed"):
            footprint.guard(provisional)
        hook.write_bytes(body)
        setup_files.write_safe(home / ".identity.json", json.dumps(old_identity).encode())
        footprint.guard(provisional, readiness=True)
        setup_files.write_safe(home / ".identity.json", json.dumps(identity).encode())
        with pytest.raises(ValueError, match="recovery is pending"):
            footprint.guard(provisional)
        pending.unlink()
        footprint.guard(provisional)

        write_generation_identity(home, hook, _selector(home, hook, active, prior, pending=True), active=True)
        setup_files.write_safe(pending, marker)
        handoff, _ = helper_config._load_config(path, platform, fd, active["config_sha256"], generation=active["id"],
                                                 provisional=claimed, committed_hook=hashlib.sha256(body).hexdigest())
        finish_read = footprint.read_hook_trust

        def commit_during_read(value, root):
            selected = finish_read(value, root)
            if selected["PENDING"]:
                write_generation_identity(home, hook, body, active=True)
                pending.unlink()
            return selected

        monkeypatch.setattr(footprint, "read_hook_trust", commit_during_read)
        footprint.guard(handoff, readiness=True)
        assert handoff["_hook_sha256"] == hashlib.sha256(body).hexdigest()


@pytest.mark.parametrize("action", ["generation-ready", "hello", "tasks", "parity.start"])
def test_installer_trial_only_serves_generation_ready_even_to_a_declared_peer(staged, tmp_path, monkeypatch, action):
    home, hook, work, _, _, _ = staged
    archive = tmp_path / "candidate.pyz"
    build_helper.build(archive, trust_format=2)
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from types import SimpleNamespace\n"
        "from helper import cli, files, footprint, platforms\n"
        f"footprint.MNT = Path({str(footprint.MNT)!r})\n"
        f"footprint.HOOK = Path({str(hook)!r})\n"
        f"footprint.WORK = Path({str(work)!r})\n"
        "footprint.resolve_home = lambda path: path\n"
        "footprint.open_home = lambda path: files.trusted_open(path, directory=True)\n"
        "async def safe(_flash): pass\n"
        "platforms.detect = lambda: SimpleNamespace(operations={'parity': {'start'}}, readonly={'tasks'}, "
        "ensure_safe=safe)\n"
        "cli.main()\n"
    )
    trial_archive = io.BytesIO()
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(trial_archive, "w") as target:
        for name in source.namelist():
            target.writestr(name, code.encode() if name == "__main__.py" else source.read(name))
    data = trial_archive.getvalue()
    setup_files.write_safe(home / "api.key", b"a" * 32)
    with footprint.open_home(home) as fd:
        config = b'{"format":1,"peer_uids":[0],"enabled":["tasks","parity"]}'
        descriptor = generations.stage(fd, data, config, hashlib.sha256(data).hexdigest(), archive_format=2)
    public = work / "socket" / "helper.sock"
    public.write_bytes(b"still running")
    if action == "generation-ready":
        setup_helper.trial(home, descriptor, OWNER, timeout=10)
    else:
        def probe(channel, pid, start, descriptor, key, timeout):
            generation_ready.peer(channel, pid, start)
            request = {"action": action, "args": {}, "ts": time.time(), "nonce": "x" * 16, "protocol": PROTOCOL}
            request["sig"] = hmac.new(key, canonical(request), hashlib.sha256).hexdigest()
            channel.sendall(canonical(request) + b"\n")
            assert channel.recv(4096) == b""
            raise ValueError("trial request refused")

        monkeypatch.setattr(generation_ready, "probe", probe)
        with pytest.raises(ValueError, match="trial request refused"):
            setup_helper.trial(home, descriptor, OWNER, timeout=10)
    assert public.read_bytes() == b"still running"
    assert not (work / "socket" / "trial.sock").exists()


@pytest.mark.parametrize("outcome", ["success", "wrong digest"])
def test_trial_proves_kernel_peer_and_pair_without_touching_public_socket(staged, outcome):
    _, _, work, _, active, _ = staged
    public = work / "socket" / "helper.sock"
    public.write_bytes(b"original")
    path = work / "socket" / "trial.sock"
    script = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from shazzzbot.helper import footprint, generation_ready\n"
        "footprint.WORK = Path(sys.argv[1])\n"
        "generation_ready.serve_trial(json.loads(sys.argv[2]), b'a' * 32, int(sys.argv[3]), sys.argv[4])\n"
    )
    parent = os.getpid()
    with subprocess.Popen([sys.executable, "-c", script, str(work), json.dumps(active), str(parent),
                           helper_files.process_start(parent)]) as child:
        try:
            start = helper_files.process_start(child.pid)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                deadline = time.monotonic() + 5
                while True:
                    try:
                        client.connect(str(path))
                    except (FileNotFoundError, ConnectionRefusedError):
                        if time.monotonic() >= deadline or child.poll() is not None:
                            raise
                        time.sleep(0.02)
                    else:
                        break
                assert path.stat().st_mode & 0o777 == 0o600
                if outcome == "success":
                    generation_ready.probe(client, child.pid, start, active, b"a" * 32, 2)
                else:
                    wrong = {**active, "config_sha256": "0" * 64}
                    with pytest.raises(ValueError, match="generation changed"):
                        generation_ready.probe(client, child.pid, start, wrong, b"a" * 32, 2)
            assert child.wait(timeout=5) == 0
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
    assert not path.exists()
    assert public.read_bytes() == b"original"


def test_public_readiness_checks_archive_and_config_with_kernel_peer(staged, monkeypatch):
    home, _, work, _, active, _ = staged
    setup_files.write_safe(home / "api.key", b"a" * 32)
    helper = helper_server.Helper.__new__(helper_server.Helper)
    helper_server.Verifier.__init__(helper, b"a" * 32)
    helper.clients = set()
    helper.cfg = {"peer_uids": [], "read_timeout": 2, "_generation": active}
    guarded = []
    monkeypatch.setattr(helper_server.installation, "guard", guarded.append)
    path = work / "socket" / "helper.sock"
    pid = os.getpid()
    start = helper_files.process_start(pid)
    async def check():
        async with await asyncio.start_unix_server(helper.client, str(path)):
            await asyncio.to_thread(setup_helper.confirm_generation, home, active, pid, start, 2)
            wrong = {**active, "archive_sha256": "0" * 64}
            with pytest.raises(ValueError, match="generation changed"):
                await asyncio.to_thread(setup_helper.confirm_generation, home, wrong, pid, start, 2)

    asyncio.run(check())
    assert guarded == [helper.cfg, helper.cfg]


@pytest.mark.parametrize("side_effect", ["ready", "trial failure", "occupied", "stopped"])
def test_cutover_orders_trial_durable_record_drain_flash_and_readiness(staged, monkeypatch, side_effect):
    home, hook, work, _, active, prior = staged
    replacement = _selector(home, hook, active, prior, pending=True)
    info = home.stat()
    snapshot = {"hook": str(hook.parent), "helper_inode": [info.st_dev, info.st_ino]}
    transaction = setup_helper_generation.setup_transaction
    monkeypatch.setattr(transaction, "verify_snapshot", lambda *_: snapshot)
    monkeypatch.setattr(transaction, "watch", lambda *_: snapshot.update(
        files={"hook/script": {"before": {"sha256": hashlib.sha256(hook.read_bytes()).hexdigest()}}}))
    steps = []
    public = work / "socket" / "helper.sock"
    if side_effect == "occupied":
        public.write_bytes(b"foreign")

    def trial(*_):
        assert hook.read_bytes() == b"previous"
        steps.append("trial")
        if side_effect == "trial failure":
            raise ValueError("trial stopped")

    def checkpoint(record):
        assert record["prior"] == prior and record["active"] == active
        assert record["previous_sha256"] == hashlib.sha256(b"previous").hexdigest()
        steps.append("record")

    def drain():
        assert hook.read_bytes() == b"previous"
        steps.append("drain")

    def replace(_snapshot, area, name, data, *, expected_hook, expected):
        assert (area, name, expected) == ("hook", "script", (b"previous",))
        assert expected_hook == hashlib.sha256(expected[0]).hexdigest()
        hook.write_bytes(data)
        steps.append("flash")

    def ready(descriptor):
        assert hook.read_bytes() == replacement and descriptor == active
        steps.append("ready")
        return 321, "9"

    def confirm(path, descriptor, pid, start, timeout):
        assert (path, descriptor, pid, start, timeout) == (home, active, 321, "9", 15)
        steps.append("confirm")

    monkeypatch.setattr(setup_helper_generation.setup_helper, "trial", trial)
    monkeypatch.setattr(setup_helper_generation.setup_helper, "confirm_generation", confirm)
    monkeypatch.setattr(transaction, "replace", replace)

    def cutover():
        setup_helper_generation.cutover(home, hook, home / "backup", None, OWNER, replacement, b"previous",
                                        was_running=side_effect != "stopped", checkpoint=checkpoint,
                                        drain=drain, start_public=ready)

    if side_effect in ("ready", "stopped"):
        cutover()
        assert steps == (["trial", "record", "drain", "flash", "ready", "confirm"] if side_effect == "ready"
                         else ["trial", "record", "flash"])
    else:
        with pytest.raises(ValueError, match="trial stopped|socket is occupied"):
            cutover()
        assert steps == (["trial"] if side_effect == "trial failure" else ["trial", "record", "drain"])
        assert hook.read_bytes() == b"previous"


def test_generation_retention_keeps_active_prior_and_unowned_directories(staged):
    from tools import setup_ledger

    home, hook, _, archive, active, prior = staged
    root = home / "generations"
    led = home / setup_ledger.NAME
    with footprint.open_home(home) as fd:
        oldest = generations.stage(fd, archive, b"old config", hashlib.sha256(archive).hexdigest(),
                                   archive_format=2)
    for descriptor in (active, prior, oldest):
        setup_ledger.record(led, OWNER, str(root / descriptor["id"]), "created")
    foreign = root / ("f" * 32)
    foreign.mkdir(mode=0o700)
    body = _selector(home, hook, active, prior)
    write_generation_identity(home, hook, body)
    removed = setup_helper_generation.prune(home)
    assert removed == [f"removed {root / oldest['id']}"]
    assert set(os.listdir(root)) == {active["id"], prior["id"], foreign.name}
    assert setup_helper_generation.prune(home) == []


def test_generation_check_reads_the_selected_config_without_serving(monkeypatch, tmp_path, capsys):
    from shazzzbot.helper import cli

    generation = "b" * 32
    platform = SimpleNamespace(readonly={"tasks"})
    config_path = tmp_path / "config.json"
    monkeypatch.setenv("SHAZZZBOT_HELPER_GENERATION", generation)
    monkeypatch.setattr(sys, "argv", ["helper.pyz", "--config", str(config_path), "--check"])
    monkeypatch.setattr(cli.platforms, "detect", lambda: platform)
    monkeypatch.setattr(footprint, "ensure_workdir", lambda: tmp_path)
    monkeypatch.chdir(tmp_path)

    def load(path, detected, expected, **binding):
        assert path == config_path and detected is platform
        assert binding == {"generation": generation, "provisional": None, "committed_hook": None}
        return {"enabled": ["tasks"], "profile": "full"}, b"x" * 32

    def bind(cfg, loaded, *, checking):
        assert checking
        return tmp_path / "helper.pyz"

    monkeypatch.setattr(cli.config, "load_config", load)
    monkeypatch.setattr(cli, "bind_artifact", bind)
    cli.main()
    assert "enabled: hello tasks (profile: full)" in capsys.readouterr().out


@pytest.mark.parametrize("legacy_bundle", [False, True])
def test_public_hello_and_release_check_follow_the_committed_generation(staged, monkeypatch, capsys, legacy_bundle):
    from shazzzbot import helperclient

    home, _, work, _, _, _ = staged
    plugin = home.parent / "user.scripts"
    hook = plugin / "scripts" / "shazzzbot-helper" / "script"
    hook.parent.mkdir(parents=True)
    monkeypatch.setattr(footprint, "HOOK", hook)
    setup_files.write_safe(plugin / "schedule.json", json.dumps({
        "shazzzbot-helper": {"frequency": "boot", "script": str(hook)},
    }).encode())
    setup_files.write_safe(home / "api.key", b"a" * 32)
    if legacy_bundle:
        setup_files.write_safe(home / "helper-unraid.json", b"obsolete canonical manifest")
    candidate = work / "bundle"
    build_helper.bundle(candidate, "v" + build_helper.version(), "a" * 40)
    archive, entry, manifest = ((candidate / name).read_bytes() for name in ("helper.pyz", *footprint.BUNDLE_FILES))
    config = b'{"format":1,"peer_uids":[0],"update_version":"99.0.0","update_sha256":"' + b"b" * 64 + b'"}'
    marker = home / "transactions" / "pending"
    marker.parent.mkdir(mode=0o700)
    pending = b"verified setup snapshot\n"
    setup_files.write_safe(marker, pending)
    platform = SimpleNamespace(operations={}, readonly=set(), ensure_safe=AsyncMock())
    with footprint.open_home(home) as fd:
        active = generations.stage(fd, archive, config, hashlib.sha256(archive).hexdigest(), archive_format=2,
                                   bundle=(entry, manifest))
        committed = _selector(home, hook, active, None)
        write_generation_identity(home, hook, _selector(home, hook, active, None, pending=True), active=True)
        cfg, key = helper_config._load_config(
            home / "config.json", platform, fd, active["config_sha256"], generation=active["id"],
            provisional=hashlib.sha256(pending).hexdigest(), committed_hook=hashlib.sha256(committed).hexdigest(),
        )
    cfg["_loaded_sha256"] = active["archive_sha256"]
    helper = helper_server.Helper(cfg, key, home / "helper.pyz", platform)
    release_calls = AsyncMock(wraps=helper.check_release)
    monkeypatch.setattr(helper, "check_release", release_calls)
    monkeypatch.setenv("TEST_HELPER_KEY", "a" * 32)

    async def exercise():
        looked_up = asyncio.Event()

        async def release(_cfg):
            looked_up.set()
            return "99.0.0"

        monkeypatch.setattr(helper_server.updates, "release", release)
        with helper_files.trusted_open(work / "socket", directory=True) as fd:
            settings = helperclient.Settings(str(footprint.fd_path(fd) / "helper.sock"), "TEST_HELPER_KEY")
            task = asyncio.create_task(helper_server.serve(helper))
            try:
                end = time.monotonic() + 5
                while not (work / "socket" / "helper.pid").exists():
                    if task.done():
                        task.result()
                    assert time.monotonic() < end
                    await asyncio.sleep(0.01)
                with pytest.raises(helperclient.Error, match="refused"):
                    await helperclient.request(settings, "hello")
                release_calls.assert_not_awaited()
                write_generation_identity(home, hook, committed, active=True)
                marker.unlink()
                await asyncio.wait_for(looked_up.wait(), 5)
                reply = await helperclient.request(settings, "hello")
                assert reply["sha256"] == active["archive_sha256"]
                assert reply["entry_sha256"] == hashlib.sha256(entry).hexdigest()
                assert reply["bundle_version"] == build_helper.version()
                release_calls.assert_awaited_once()
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

    asyncio.run(exercise())
    notice = capsys.readouterr().err
    assert f"bundle v{build_helper.version()} -> 99.0.0" in notice
    assert "verified release installer on this host with --upgrade --helper" in notice
    assert "runtime only" not in notice and " --update " not in notice


def test_full_upgrade_selects_a_verified_generation_without_a_canonical_archive(staged, monkeypatch):
    from tools import setup_helper_only

    home, hook, _, _, active, _ = staged
    write_generation_identity(home, hook, _selector(home, hook, active, None), active=True)
    monkeypatch.setattr(footprint, "resolve_home", lambda path: path)
    assert not (home / "helper.pyz").exists()
    assert setup_helper_only.installed(home)
    script = Path(__file__).resolve().parents[1] / "tools/setup_configure.sh"
    shell = r'''
set -eu
source "$1"
ROLE=bot HELPER=ask MODE=upgrade UNATTENDED=1 HELPER_DIR="$2" HOOK_DIR="$3"
helper_inspect() { [ "$1" = installed ] && [ "$2" = "$HELPER_DIR" ] && echo 1; }
missing() { :; }
select_helper
printf '%s\n' "$HELPER"
'''
    result = subprocess.run(["bash", "-c", shell, "select", str(script), str(home), str(hook.parent)],
                            capture_output=True, check=True, text=True, timeout=5)
    assert result.stdout == "yes\n"
    archive = home / "generations" / active["id"] / "helper.pyz"
    setup_files.write_safe(archive, b"changed")
    with pytest.raises(ValueError, match="pinned"):
        setup_helper_only.installed(home)


def test_cutover_timeout_uses_the_verified_daemon_drain_bound(staged, monkeypatch):
    from unittest.mock import Mock

    home, _, _, _, _, _ = staged
    inspect = Mock(return_value=330)
    monkeypatch.setattr(setup_helper, "_process", inspect)
    assert setup_helper.cutover_timeout(home, was_running=False, start_now=False) == 37
    assert setup_helper.cutover_timeout(home, was_running=False, start_now=True) == 77
    inspect.assert_not_called()
    assert setup_helper.cutover_timeout(home, was_running=True, start_now=True) == 407
    inspect.assert_called_once_with(home / "config.json", home / "helper.pyz", "helper")


@pytest.fixture
def generation_snapshot(staged, tmp_path, monkeypatch):
    home, old_hook, _, _, active, prior = staged
    hook = tmp_path / "user.scripts/scripts/shazzzbot-helper/script"
    hook.parent.mkdir(parents=True, mode=0o700)
    old_hook.rename(hook)
    monkeypatch.setattr(footprint, "HOOK", hook)
    write_generation_identity(home, hook, b"previous")
    monkeypatch.setenv("SHAZZZBOT_HELPER_INSTALLING", "1")
    monkeypatch.setenv("SHAZZZBOT_HELPER_HOOK_DIR", str(hook.parent))
    monkeypatch.setenv("SHAZZZBOT_INSTALL_ID", OWNER)
    app = tmp_path / "app"
    app.mkdir(mode=0o700)
    snapshot = setup_transaction.snapshot(app, home, tmp_path / "backups", 2)
    return SimpleNamespace(home=home, hook=hook, active=active, prior=prior, app=app, snapshot=snapshot)


def generation_files(*roots):
    return {path: path.read_bytes() for root in roots for path in (root, *root.rglob("*")) if path.is_file()}


@pytest.mark.parametrize(("fault", "message"), [
    ("selector", "helper cutover requires a provisional generation selector"),
    ("snapshot", "helper cutover does not match the verified snapshot"),
    ("identity", "helper cutover installation changed"),
    ("live-hook", "helper hook changed before cutover"),
    ("backup-hook", "helper hook backup does not match the cutover baseline"),
])
def test_cutover_refuses_conflicting_evidence_before_checkpoint(generation_snapshot, monkeypatch, fault, message):
    paths = generation_snapshot
    home, hook, folder = paths.home, paths.hook, paths.snapshot
    previous = b"previous"
    if fault == "identity":
        identity = home / ".identity.json"
        setup_files.write_safe(identity, json.dumps({
            **json.loads(identity.read_bytes()), "install_id": "c" * 32,
        }).encode())
    elif fault == "live-hook":
        hook.unlink()
    elif fault == "backup-hook":
        setup_transaction.watch(folder, "hook", "script")
        previous = b"edited after the backup"
        setup_files.write_safe(hook, previous)
    candidate = _selector(home, hook, paths.active, None if fault == "snapshot" else paths.prior,
                          pending=fault != "selector")
    trial, checkpoint, drain, start = Mock(), Mock(), Mock(), Mock()
    monkeypatch.setattr(setup_helper, "trial", trial)
    before = generation_files(home, hook, folder)
    with pytest.raises(ValueError) as refused:
        setup_helper_generation.cutover(home, hook, folder, paths.app, OWNER, candidate, previous,
                                        was_running=True, checkpoint=checkpoint, drain=drain, start_public=start)
    assert str(refused.value) == message
    assert generation_files(home, hook, folder) == before
    assert trial.call_count == int(fault == "backup-hook")
    for operation in (checkpoint, drain, start):
        operation.assert_not_called()


@pytest.mark.parametrize(("marker", "result"), [(None, 0), ("3\n", None), ("22\n", None)])
def test_candidate_format_refuses_unsupported_markers(tmp_path, marker, result):
    binary = tmp_path / "helper.pyz"
    with zipfile.ZipFile(binary, "w") as archive:
        archive.writestr("VERSION", "1.0.0\n")
        if marker is not None:
            archive.writestr("TRUST_FORMAT", marker)
    binary.chmod(0o600)
    before = binary.read_bytes()
    if result is None:
        with pytest.raises(ValueError, match=r"^invalid helper archive trust format$"):
            setup_helper_generation.candidate_format(binary)
    else:
        assert setup_helper_generation.candidate_format(binary) == result
    assert binary.read_bytes() == before


@pytest.mark.parametrize(("fault", "message"), [
    ("unchanged", None),
    ("changed", "helper config changed before the rollback checkpoint"),
    ("already-recorded", "helper config already has a rollback checkpoint"),
])
def test_config_checkpoint_keeps_the_existing_verified_baseline(generation_snapshot, fault, message):
    paths = generation_snapshot
    live = paths.home / "config.json"
    baseline = b'{"format":1}'
    current = baseline if fault == "unchanged" else baseline + b"\n"
    setup_files.write_safe(live, current)
    if fault == "already-recorded":
        setup_transaction.watch(paths.snapshot, "helper", "config.json")
    expected = hashlib.sha256(current).hexdigest() if fault != "changed" else None
    before = generation_files(paths.home, paths.snapshot)
    if message is None:
        setup_helper_generation.checkpoint_config(paths.home, paths.snapshot, expected, baseline)
    else:
        with pytest.raises(ValueError) as refused:
            setup_helper_generation.checkpoint_config(paths.home, paths.snapshot, expected, baseline)
        assert str(refused.value) == message
    assert generation_files(paths.home, paths.snapshot) == before


def generation_stage(paths, *, fresh=False):
    stage = paths.app.parent / "stage"
    stage.mkdir(mode=0o700)
    current = paths.home / "generations" / paths.active["id"]
    for name in ("helper.pyz", *footprint.BUNDLE_FILES):
        setup_files.write_safe(stage / name, (current / name).read_bytes())
    if fresh:
        paths.hook.unlink()
        identity = paths.home / ".identity.json"
        value = json.loads(identity.read_bytes())
        setup_files.write_safe(identity, json.dumps({**value, "hook_sha256": ""}).encode())
    else:
        archive, entry, manifest = ((stage / name).read_bytes() for name in ("helper.pyz", *footprint.BUNDLE_FILES))
        config = b'{"format":1}'
        with footprint.open_home(paths.home) as fd:
            paths.active = generations.stage(fd, archive, config, hashlib.sha256(archive).hexdigest(),
                                             archive_format=2, bundle=(entry, manifest))
        write_generation_identity(paths.home, paths.hook, _selector(
            paths.home, paths.hook, paths.active, paths.prior,
        ), active=True)
        setup_files.write_safe(paths.home / "config.json", config)
    return stage


@pytest.mark.parametrize("state", ["fresh", "disabled", "enabled"])
def test_generation_install_keeps_previous_pair_and_starts_only_when_scheduled(
    generation_snapshot, monkeypatch, caplog, state,
):
    from tools import setup_helper_only

    paths = generation_snapshot
    home, hook, folder = paths.home, paths.hook, paths.snapshot
    stage = generation_stage(paths, fresh=state == "fresh")
    assert not setup_helper_only.capture(home, stage)
    if state == "fresh":
        setup_files.write_safe(home / "config.json", b'{"format":1}')
    prior_identity = (home / ".identity.json").read_bytes()
    prior_hook = None if state == "fresh" else hook.read_bytes()
    schedule = hook.parent.parent.parent / "schedule.json"
    if state != "fresh":
        setup_files.write_safe(schedule, json.dumps({
            "shazzzbot-helper": {"script": str(hook), "frequency": "boot" if state == "enabled" else "disabled"},
        }).encode())
    start = Mock()

    def trial(path, descriptor, owner):
        assert path == home and owner == OWNER
        assert (hook.read_bytes() if hook.exists() else None) == prior_hook
        start.assert_not_called()
        with footprint.open_home(home) as fd:
            archive, config = generations.select(fd, descriptor)
        assert archive == (stage / "helper.pyz").read_bytes()
        assert json.loads(config) == {"format": 1}

    run_trial = Mock(side_effect=trial)
    monkeypatch.setattr(setup_helper, "trial", run_trial)
    monkeypatch.setattr(setup_helper, "start", start)
    with caplog.at_level("INFO", logger=setup_helper_generation.__name__):
        setup_helper_generation.install(home, hook, folder, paths.app, stage, OWNER, helper_only=False,
                                        was_running=False, enable=True, start_now=True)
    body = hook.read_bytes()
    trust = hooktrust.parse_hook(body, str(home), str(hook), install_id=OWNER)
    run_trial.assert_called_once_with(home, trust["ACTIVE"], OWNER)
    assert trust["PENDING"]
    assert trust["PRIOR"] == (None if state == "fresh" else paths.active)
    if state == "disabled":
        start.assert_not_called()
        assert "Helper startup was disabled during setup" in caplog.messages
    else:
        assert setup_schedule.active(hook.parent)
        start.assert_called_once_with(
            hook, home / "config.json", home / "helper.pyz", generation=trust["ACTIVE"],
            provisional=hashlib.sha256(f"{folder}\n".encode()).hexdigest(),
            committed_hook=hashlib.sha256(generation_handoff.selector_state(body, pending=False)).hexdigest(),
        )
    if state == "enabled":
        setup_files.write_safe(home / ".identity.json", prior_identity)
        marker = home / "transactions/pending"
        setup_files.write_safe(marker, b"foreign snapshot\n")
        process = Mock()
        monkeypatch.setattr(setup_helper, "process", process)
        before = generation_files(home, hook, folder)
        with pytest.raises(ValueError, match=r"^helper selector does not match its pending recovery$"):
            setup_helper_generation.recovery_process(home, folder, paths.app, "signal")
        assert generation_files(home, hook, folder) == before
        process.assert_not_called()
        setup_files.write_safe(marker, f"{folder}\n".encode())
        for action in ("signal", "helper"):
            setup_helper_generation.recovery_process(home, folder, paths.app, action)
            process.assert_called_with(home / "config.json", home / "helper.pyz", action, generation=trust["ACTIVE"])
        assert process.call_count == 2


def test_generation_install_refuses_a_changed_predecessor_pin(generation_snapshot, monkeypatch):
    from tools import setup_helper_only

    paths = generation_snapshot
    home, hook, folder = paths.home, paths.hook, paths.snapshot
    stage = generation_stage(paths)
    archive = archive_bytes()
    baseline = b'{"format":1}'
    setup_files.write_safe(home / "helper.pyz", archive)
    setup_files.write_safe(home / "config.json", baseline + b"\n")
    setup_files.write_safe(home / "config.pinned.json", baseline)
    write_generation_identity(home, hook, hook_bytes(home, hook, baseline, [hashlib.sha256(archive).hexdigest()]))
    assert setup_helper_only.capture(home, stage)
    revalidate = setup_helper_only.revalidate

    def race(*args):
        revalidate(*args)
        setup_files.write_safe(stage / "config.previous.json", b"changed after revalidation")

    monkeypatch.setattr(setup_helper_only, "revalidate", race)
    trial = Mock()
    monkeypatch.setattr(setup_helper, "trial", trial)
    before = generation_files(home, hook, folder)
    with pytest.raises(ValueError, match=r"^helper predecessor configuration no longer matches its pin$"):
        setup_helper_generation.install(home, hook, folder, paths.app, stage, OWNER, helper_only=False,
                                        was_running=False, enable=False, start_now=False)
    assert generation_files(home, hook, folder) == before
    trial.assert_not_called()


def test_recovery_process_refuses_unknown_operations_and_skips_missing_install(staged, monkeypatch):
    home, hook, _, _, _, _ = staged
    hook.unlink()
    process = Mock()
    monkeypatch.setattr(setup_helper, "process", process)
    before = generation_files(home)
    with pytest.raises(ValueError, match=r"^invalid helper recovery process operation$"):
        setup_helper_generation.recovery_process(home, home / "snapshot", None, "unsupported")
    setup_helper_generation.recovery_process(home, home / "snapshot", None, "signal")
    process.assert_not_called()
    assert not hook.exists() and generation_files(home) == before


@pytest.mark.parametrize("state", ["missing-root", "missing-hook", "legacy", "pending", "retention-error", "uninstall"])
def test_generation_retention_preserves_files_without_admission_and_uninstalls_only_owned(
    staged, monkeypatch, caplog, state,
):
    from tools import setup_ledger

    home, hook, _, _, active, prior = staged
    root = home / "generations"
    ledger = home / setup_ledger.NAME
    setup_ledger.record(ledger, OWNER, str(root), "created")
    for item in active, prior:
        setup_ledger.record(ledger, OWNER, str(root / item["id"]), "created")
    write_generation_identity(home, hook, _selector(home, hook, active, None, pending=state == "pending"))
    if state == "missing-root":
        root.rename(home / "saved-generations")
    elif state == "missing-hook":
        hook.unlink()
    elif state == "legacy":
        write_generation_identity(home, hook, hook_bytes(home, hook, b"config", ["a" * 64]))
    elif state == "retention-error":
        monkeypatch.setattr(setup_ledger, "mounts_under", lambda _paths: ["mounted"])
    before = generation_files(home, hook)
    if state in {"missing-root", "retention-error"}:
        setup_helper_generation.finish(home, hook)
        assert ("Helper generation retention could not be completed" in caplog.messages) == (state == "retention-error")
    elif state == "uninstall":
        removed = setup_helper_generation.prune(home, uninstall=True)
        assert set(removed) == {f"removed {root / active['id']}", f"removed {root / prior['id']}", f"removed {root}"}
        assert not root.exists() and hook.read_bytes() == before[hook]
        return
    else:
        assert setup_helper_generation.prune(home) == []
    assert generation_files(home, hook) == before


def test_clear_rollback_refuses_to_remove_another_snapshot_handoff(staged):
    home, _, _, _, _, _ = staged
    directory = home / "transactions"
    directory.mkdir(mode=0o700)
    record = directory / hooktrust.HANDOFF
    raw = json.dumps({"snapshot": str(home / "other")}).encode()
    setup_files.write_safe(record, raw)
    with pytest.raises(ValueError, match=r"^helper handoff belongs to another transaction$"):
        setup_helper_generation.clear_rollback(home, home / "snapshot")
    assert record.read_bytes() == raw
