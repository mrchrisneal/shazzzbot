import asyncio
import hashlib
import hmac
import io
import json
import os
import signal
import struct
import time
import urllib.request
import zipapp
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from shazzzbot.helper import auth, constants, footprint, hooktrust, updates
from shazzzbot.helper import config as configuration
from shazzzbot.helper import files as storage
from shazzzbot.helper.platforms import tasks, unraid
from tools import setup_files, setup_helper_legacy
from tools import setup_helper_only as helper

FLASH_CHECK = unraid.ensure_flash_safe

def directory_mount_id(path: Path) -> int:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        text = Path(f"/proc/{os.getpid()}/fdinfo/{fd}").read_text()
        return next(int(line.partition(":")[2]) for line in text.splitlines() if line.startswith("mnt_id:"))
    finally:
        os.close(fd)


def archive_bytes(extra=(), version="0.2.0", *, source=None, main=None):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        def put(name, value):
            # A fixed timestamp keeps the bytes, and so the SHA-256, identical across calls.
            if isinstance(name, zipfile.ZipInfo):
                return archive.writestr(name, value)
            archive.writestr(zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0)), value, compress_type=zipfile.ZIP_DEFLATED)
        put("VERSION", version + "\n")
        put("TRUST_FORMAT", "1\n")
        put("__main__.py", main if main is not None else 'raise RuntimeError("never execute during validation")\n')
        put("helper/constants.py", source if source is not None else "pass\n")
        for name, value in extra:
            put(name, value)
    output = io.BytesIO()
    stream.seek(0)
    zipapp.create_archive(stream, output, interpreter="/usr/bin/env python3")
    return output.getvalue()


def hook_bytes(home, hook, config, pins):
    fields = {"TRUST_FORMAT": 1, "HOME": str(home), "HOOK": str(hook), "PINS": pins,
              "CONFIG_SHA256": hashlib.sha256(config).hexdigest()}
    return ("\n".join(key + " = " + json.dumps(value) for key, value in fields.items()) + "\n").encode()


OWNER = "a" * 32


def write_generation_identity(home, hook, body, *, active=False):
    hook.write_bytes(body)
    setup_files.write_safe(home / ".identity.json", json.dumps({
        "format": 1, "install_id": OWNER, "hook": str(hook),
        "hook_sha256": hashlib.sha256(body).hexdigest(), "active": active,
    }).encode())


def signed(helper, **changes):
    obj = {"action": "hello", "args": {}, "ts": time.time(), "nonce": "n" * 16, "protocol": constants.PROTOCOL}
    obj.update(changes)
    obj["sig"] = hmac.new(helper.key, auth.canonical(obj), hashlib.sha256).hexdigest()
    return auth.canonical(obj) + b"\n"


def writer(uid=10001):
    sock = SimpleNamespace(getsockopt=Mock(return_value=struct.pack("3i", 123, uid, 10001)))
    return SimpleNamespace(get_extra_info=lambda key: sock, write=Mock(), drain=AsyncMock(), close=Mock(),
                           wait_closed=AsyncMock())


def repin_config(cfg, **changes):
    loaded = {key: value for key, value in cfg.items() if key.startswith("_loaded_")}
    raw = {key: value for key, value in cfg.items() if not key.startswith("_") or key == "_comment"}
    raw.update(changes)
    data = json.dumps(raw).encode()
    digest = hashlib.sha256(data).hexdigest()
    path = Path(cfg["_config"])
    storage.write_private(path, data)
    body = footprint._read(footprint.HOOK, 65536)
    trust = hooktrust.parse_hook(body, str(path.parent), str(footprint.HOOK))
    storage.write_private(footprint.HOOK, hooktrust.replace_hook(body, str(path.parent), str(footprint.HOOK),
                                                                trust["PINS"], digest))
    footprint.record_identity(path.parent, cfg["_install_id"])
    settings, _ = configuration.load_config(path, unraid.Unraid(), digest)
    cfg.clear()
    cfg.update(settings, **loaded)


def update_fixture(helper, monkeypatch):
    root = Path(helper.cfg["socket"]).parent
    data = archive_bytes()
    digest = hashlib.sha256(data).hexdigest()
    repin_config(helper.cfg, update_url="https://example.invalid/helper", update_version="0.2.0", update_sha256=digest)
    storage.write_private(root / "helper.pid", auth.canonical({"pid": 42, "start": "100", "path": str(helper.path),
                                                              "action_timeout": helper.cfg["action_timeout"]}))
    monkeypatch.setattr(storage, "process_start", lambda pid: "100")
    monkeypatch.setattr(os, "pidfd_open", lambda pid, flags=0: os.open("/dev/null", os.O_RDONLY))
    monkeypatch.setattr(signal, "pidfd_send_signal", Mock())
    monkeypatch.setattr(updates, "_stop", Mock())
    monkeypatch.setattr(updates, "_health", Mock())
    child = SimpleNamespace(pid=43, poll=Mock(return_value=None), wait=Mock(return_value=0))
    monkeypatch.setattr(updates.subprocess, "Popen", Mock(return_value=child))
    send = Mock()
    monkeypatch.setattr(updates, "_send", send)

    def receive(_):
        message = send.call_args.args[1]
        event = "READY" if message["event"] == "PREPARE" else "SERVING"
        binding = updates._binding(message["nonce"], message["sha256"], message["hook_sha256"], 43, "100")
        return {"event": event, **binding}
    monkeypatch.setattr(updates, "_receive", Mock(side_effect=receive))
    response, stream = SimpleNamespace(geturl=lambda: helper.cfg["update_url"], read=lambda n: data), Mock()
    stream.__enter__ = Mock(return_value=response)
    stream.__exit__ = Mock(return_value=False)
    opener = Mock(return_value=SimpleNamespace(open=Mock(return_value=stream)))
    monkeypatch.setattr(urllib.request, "build_opener", opener)
    return data, digest, response


def signal_callbacks(loop, monkeypatch):
    callbacks = {}
    monkeypatch.setattr(loop, "add_signal_handler", lambda sig, cb, *args: callbacks.update({sig: (cb, args)}))
    monkeypatch.setattr(loop, "remove_signal_handler", Mock(return_value=True))
    return callbacks


def mock_samba_process(monkeypatch):
    async def spawn(*argv, **kwargs):
        return SimpleNamespace(stdout=SimpleNamespace(read=AsyncMock(side_effect=[b"[global]\n", b""])),
                               wait=AsyncMock(return_value=0), pid=99999999)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(os, "killpg", Mock())


MONITOR = """[smart]
disk1.199="3"
disk1.ack="true"
disk2.5="8"
disk2.187="1"
cache2.199="2"
[used]
disk1="98"
"""

CRON = """# Generated mover schedule:
0 3 * * * /usr/local/sbin/mover &> /dev/null
@reboot /should/be/skipped
#
0 * * * * run-parts /etc/cron.hourly
30 4 * * 0 run-parts /etc/cron.weekly
not a cron line
*/5 * * * * /usr/local/emhttp/plugins/user.scripts/startCustom.php \
/boot/config/plugins/user.scripts/scripts/gp-mirrors/script > /dev/null
15 2 * * * /usr/bin/fstrim -a
"""


def tree(root, update):
    for sub, name, text in (("cron.d", "root", CRON), ("emhttp", "monitor.ini", MONITOR),
                            ("unraidcheck", "result.json", json.dumps(update)),
                            ("user.scripts", "schedule.json", json.dumps({
                                "a": {"frequency": "weekly",
                                      "script": "/boot/x/user.scripts/scripts/xfs_defrag/script"},
                                "b": {"frequency": "hourly", "id": "schedulenightly"},
                                "c": {"frequency": "custom", "script": "ignored"}})),
                            ("user.scripts.state/running", "gp-mirrors", ""),
                            ("user.scripts.state/finished", "old", "")):
        os.makedirs(root / sub, exist_ok=True)
        (root / sub / name).write_text(text)



def source_paths(root):
    return {name: root / name for name in tasks.SOURCES}


@pytest.fixture
def verified_generation(setup):
    from shazzzbot.helper import generations
    from tools import build_helper, setup_schedule

    cfg, _, _, config = setup
    root, hook = config.parent, footprint.HOOK
    staging = root / "signed-bundle"
    build_helper.bundle(staging, "v" + constants.VERSION, "a" * 40)
    archive = (staging / "helper.pyz").read_bytes()
    source, metadata = [(staging / name).read_bytes() for name in footprint.BUNDLE_FILES]
    with footprint.open_home(root) as fd:
        descriptor = generations.stage(fd, archive, config.read_bytes(), hashlib.sha256(archive).hexdigest(),
                                       archive_format=2, bundle=(source, metadata))
    owner = cfg["_install_id"]
    body = setup_schedule.generation_hook(root, hook, source, owner, descriptor, None)
    storage.write_private(hook, body)
    footprint.record_identity(root, owner)
    cfg, _ = configuration.load_config(config, unraid.Unraid(), descriptor["config_sha256"],
                                       generation=descriptor["id"])
    archived = root / "generations" / descriptor["id"] / "helper.pyz"
    return cfg, archived


RELEASED = Path(__file__).resolve().parent / "fixtures" / "released"


@pytest.fixture(scope="module", params=["v1.0.0"])
def released(request):
    version = request.param
    archive, manifest = setup_helper_legacy.RELEASES[version]
    expected = {"helper.pyz": archive, "helper-unraid.json": manifest,
                "shazzzbot-helper-unraid.py": setup_helper_legacy.ENTRY_SHA256,
                "script": setup_helper_legacy.HOOK_SHA256}
    files = {name: (RELEASED / version / name).read_bytes() for name in expected}
    assert {name: hashlib.sha256(data).hexdigest() for name, data in files.items()} == expected
    return version, files


@pytest.fixture
def legacy_install(released, tmp_path, monkeypatch):
    return make_legacy_install(released, tmp_path, monkeypatch, tmp_path / "script")


def make_legacy_install(released, tmp_path, monkeypatch, hook, *, active=False):
    version, files = released
    home = tmp_path / "helper"
    home.mkdir(mode=0o700)
    hook.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(footprint, "open_home", lambda path: setup_files.opened(path, directory=True))
    monkeypatch.setattr(footprint, "HOOK", hook)
    body = files["script"].replace(b"HOME = Path('/mnt/__helper_pool__/appdata/__helper_home__')",
                                   f"HOME = Path({str(home)!r})".encode(), 1)
    body = body.replace(b"HOOK = Path('/boot/__helper_hook__/script')", f"HOOK = Path({str(hook)!r})".encode(), 1)
    write_generation_identity(home, hook, body, active=active)
    for name in ("helper.pyz", *footprint.BUNDLE_FILES):
        setup_files.write_safe(home / name, files[name])
    archive_sha = hashlib.sha256((home / "helper.pyz").read_bytes()).hexdigest()
    policy = {"format": 1, "artifact": str(home / "helper.pyz"), "config": str(home / "config.json"),
              "sha256": archive_sha}
    setup_files.write_safe(home / "policy.json", json.dumps(policy).encode())
    config = {"format": 1, "key_file": str(home / "api.key"), "log_file": str(home / "helper.log"),
              "installation_policy": str(home / "policy.json"), "socket": str(footprint.WORK / "socket/helper.sock"),
              "enabled": ["tasks"]}
    setup_files.write_safe(home / "config.json", json.dumps(config).encode())
    setup_files.write_safe(home / "api.key", b"a" * 32)
    return version, home, hook


@pytest.fixture
def homes(tmp_path, monkeypatch):
    home, stage = (tmp_path / name for name in ("home", "stage"))
    home.mkdir(mode=0o700)
    stage.mkdir(mode=0o700)
    monkeypatch.setattr(footprint, "open_home", lambda path: setup_files.opened(path, directory=True))
    monkeypatch.setattr(footprint, "read_hook_trust", lambda *_: None)
    monkeypatch.setattr(footprint, "HOOK", tmp_path / "script")
    monkeypatch.setattr(helper, "active", lambda _: True)
    return home, stage


def installed(home, stage):
    for name in ("helper.pyz", *footprint.BUNDLE_FILES):
        data = archive_bytes() if name == "helper.pyz" else ("verified " + name).encode()
        setup_files.write_safe(home / name, data)
        setup_files.write_safe(stage / name, data)
    setup_files.write_safe(home / "config.json", b'{"format":1}')
    setup_files.write_safe(home / "api.key", b"a" * 32)
    policy = {"format": 1, "artifact": str(home / "helper.pyz"), "config": str(home / "config.json"),
              "sha256": hashlib.sha256((home / "helper.pyz").read_bytes()).hexdigest()}
    setup_files.write_safe(home / "policy.json", json.dumps(policy).encode())
    setup_files.write_safe(footprint.HOOK, hook_bytes(home, footprint.HOOK, (home / "config.json").read_bytes(),
                                                    [policy["sha256"]]))
    setup_files.write_safe(home / ".identity.json", json.dumps({
        "format": 1, "install_id": "a" * 32, "hook": str(footprint.HOOK),
        "hook_sha256": hashlib.sha256(footprint.HOOK.read_bytes()).hexdigest(), "active": True}).encode())


def stage_signed_bundle(stage):
    from tools import build_helper

    tag, revision = "v" + build_helper.version(), "a" * 40
    manifest = build_helper.bundle(stage, tag, revision)
    release = {"format": 1, "version": tag, "revision": revision, "source_sha256": "b" * 64,
               "helper_sha256": hashlib.sha256((stage / "helper.pyz").read_bytes()).hexdigest(),
               "image": "ghcr.io/example/project@sha256:" + "c" * 64,
               "platforms": {"unraid": hashlib.sha256(manifest.read_bytes()).hexdigest()}}
    setup_files.write_safe(stage / helper.RELEASE_PROOF, json.dumps(release).encode())
