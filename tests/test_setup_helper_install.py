import hashlib
import json
import os
import pty
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from tests.setup_shkit import needs_api
from tests.test_helper_support import directory_mount_id
from tools import build_helper

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def install(tmp_path):
    source = tmp_path / "installer"
    source.mkdir(mode=0o700)
    shutil.copy(ROOT / "VERSION", source / "VERSION")
    shutil.copy(ROOT / "setup.sh", source / "setup.sh")
    shutil.copy(ROOT / "helper.example.json", source / "helper.example.json")
    shutil.copytree(ROOT / "tools", source / "tools", ignore=shutil.ignore_patterns("__pycache__"))
    (source / "shazzzbot").mkdir(mode=0o700)
    shutil.copy(ROOT / "shazzzbot/__init__.py", source / "shazzzbot/__init__.py")
    shutil.copy(ROOT / "shazzzbot/schema.py", source / "shazzzbot/schema.py")
    shutil.copy(ROOT / "shazzzbot/migrate.py", source / "shazzzbot/migrate.py")
    shutil.copytree(ROOT / "shazzzbot/helper", source / "shazzzbot/helper",
                    ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(ROOT / "shazzzbot-helper-unraid.py", source / "shazzzbot-helper-unraid.py")
    shutil.copy(ROOT / "release-signers", source / "release-signers")
    mounts, work, hook = (tmp_path / name for name in ("mnt", "work", "user.scripts/scripts/shazzzbot-helper"))
    pool = mounts / "pool"
    (pool / "appdata").mkdir(parents=True, mode=0o700)
    hook.parent.mkdir(parents=True, mode=0o700)
    home = pool / "appdata/helper"
    info = pool.stat()
    mountinfo = tmp_path / "mountinfo"
    mount_id = directory_mount_id(pool)
    device = f"{os.major(info.st_dev)}:{os.minor(info.st_dev)}"
    mountinfo.write_text(f"{mount_id} 0 {device} / {pool} rw - xfs /dev/fake rw\n")
    marker, machine = tmp_path / "unraid-version", tmp_path / "machine-id"
    marker.write_text('version="7.3.4"\n')
    machine.write_text("a" * 32)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(mode=0o700)
    docker = bin_dir / "docker"
    calls = tmp_path / "docker-calls"
    docker.write_text(f'#!/bin/sh\nprintf called >> "{calls}"\nexit 99\n')
    docker.chmod(0o700)
    testparm = bin_dir / "testparm"
    testparm.write_text("#!/bin/sh\nprintf '[global]\\n'\n")
    testparm.chmod(0o700)
    replacements = {'Path("/mnt")': f'Path({str(mounts)!r})',
                    'Path("/proc/self/mountinfo")': f'Path({str(mountinfo)!r})',
                    'Path("/tmp/shazzzbot-helper")': f'Path({str(work)!r})',
                    'Path("/boot/config/plugins/user.scripts/scripts/shazzzbot-helper/script")':
                    f'Path({str(hook / "script")!r})'}
    footprint = source / "shazzzbot/helper/footprint.py"
    text = footprint.read_text()
    for old, new in replacements.items():
        text = text.replace(old, new, 1)
    footprint.write_text(text)
    for path in (source / "setup.sh", source / "tools/setup_install_helper.sh", source / "tools/setup_prereqs.sh"):
        text = path.read_text().replace("/tmp/shazzzbot-helper", str(work))
        text = text.replace("/usr/bin/python3", sys.executable)
        path.write_text(text.replace("/usr/bin/testparm", str(testparm)))
    platform = source / "shazzzbot/helper/platforms/unraid.py"
    platform.write_text(platform.read_text().replace('"/usr/bin/testparm"', repr(str(testparm))))
    for path in source.rglob("*"):
        path.chmod(0o700 if path.is_dir() else 0o600)
    app = tmp_path / "unmanaged-app"
    app.mkdir(mode=0o700)
    (app / "keep").write_bytes(b"user data")
    env = {**os.environ, "PATH": str(bin_dir) + ":" + os.environ["PATH"],
           "SHAZZZBOT_HELPER_DIR": str(home), "SHAZZZBOT_HELPER_HOOK_DIR": str(hook),
           "SHAZZZBOT_UNRAID_MARKER": str(marker), "SHAZZZBOT_MACHINE_ID": str(machine),
           "SHAZZZBOT_APP_DIR": str(app), "SHAZZZBOT_WIZARD_PYTHON": sys.executable,
           "SHAZZZBOT_MIN_FREE_MB": "1"}
    return source, home, hook, app, calls, env


def bundle(install, name, fail=False, *, trust_format=1):
    source, *_ = install
    destination = source.parent / name
    package = source.parent / (name + "-source")
    helper = package / "shazzzbot/helper"
    shutil.copytree(source / "shazzzbot/helper", helper)
    if trust_format == 1:
        (helper / "cli.py").write_text(
            "import sys\nfrom pathlib import Path\n\ndef main():\n"
            "    config = Path(sys.argv[sys.argv.index('--config') + 1])\n"
            f"    failed = {fail!r} and config.with_name('helper.pyz').read_bytes() == Path(sys.argv[0]).read_bytes()\n"
            "    sys.exit(int(failed))\n")
    else:
        platform = helper / "platforms/__init__.py"
        platform.write_text(platform.read_text().replace('"/etc/unraid-version"',
                                                         repr(install[-1]["SHAZZZBOT_UNRAID_MARKER"])))
    shutil.copy(source / "shazzzbot-helper-unraid.py", package / "shazzzbot-helper-unraid.py")
    build_helper.bundle(destination, "v" + build_helper.version(), "a" * 40, helper, trust_format=trust_format)
    for path in destination.iterdir():
        path.chmod(0o600)
    return destination


def run(install, selected, *args):
    source, _, _, _, _, env = install
    return subprocess.run(["bash", str(source / "setup.sh"), "--helper-only", "--helper-bundle", str(selected),
                           "--yes", *args], env=env, text=True, capture_output=True, timeout=90, check=False)


def contents(path):
    return {str(file.relative_to(path)): file.read_bytes() for file in path.rglob("*") if file.is_file()}


def test_fresh_helper_only_commits_after_real_trial_and_reuses_the_generation(install):
    from shazzzbot.helper import hooktrust
    from tools import setup_schedule

    _, home, entry, app, calls, _ = install
    selected = bundle(install, "generation", trust_format=2)
    result = run(install, selected)
    assert result.returncode == 0, result.stdout + result.stderr
    hook = entry / "script"
    identity = json.loads((home / ".identity.json").read_bytes())
    trust = hooktrust.parse_hook(hook.read_bytes(), str(home), str(hook), install_id=identity["install_id"])
    assert trust["TRUST_FORMAT"] == 2 and not trust["PENDING"] and trust["PRIOR"] is None
    assert identity["active"] and not setup_schedule.active(entry)
    assert "Helper generation trial ready" in result.stderr
    before = contents(home), contents(entry)
    result = run(install, selected)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "helper is current" in result.stdout
    assert (contents(home), contents(entry)) == before
    assert contents(app) == {"keep": b"user data"} and not calls.exists()


@pytest.mark.parametrize("edited", [False, True], ids=["unchanged", "draft"])
def test_verified_release_upgrade_keeps_the_verified_baseline(install, edited):
    from shazzzbot.helper import hooktrust

    source, home, entry, _, calls, env = install
    platform = source / "shazzzbot/helper/platforms/__init__.py"
    platform.write_text(platform.read_text().replace('"/etc/unraid-version"',
                                                     repr(env["SHAZZZBOT_UNRAID_MARKER"])))
    current = platform.read_bytes()
    platform.write_bytes(current + b"\n")
    installed = bundle(install, "installed", trust_format=2)
    platform.write_bytes(current)
    first = run(install, installed)
    assert first.returncode == 0, first.stdout + first.stderr
    hook = entry / "script"
    owner = json.loads((home / ".identity.json").read_bytes())["install_id"]
    old = hooktrust.parse_hook(hook.read_bytes(), str(home), str(hook), install_id=owner)["ACTIVE"]
    baseline = (home / "generations" / old["id"] / "config.json").read_bytes()
    draft = b"{ private draft still in progress"
    mirror = draft if edited else baseline
    (home / "config.json").write_bytes(mirror)

    offered = bundle(install, "released", trust_format=2)
    archive = offered / "helper.pyz"
    with zipfile.ZipFile(archive, "a") as program:
        program.comment = b"updated release archive"
    manifest = offered / "helper-unraid.json"
    platform_record = json.loads(manifest.read_bytes())
    archive_pin = hashlib.sha256(archive.read_bytes()).hexdigest()
    platform_record["files"]["helper.pyz"] = {"sha256": archive_pin, "size": archive.stat().st_size}
    manifest.write_text(json.dumps(platform_record))
    release = {"format": 1, "version": platform_record["version"], "revision": platform_record["revision"],
               "source_sha256": "b" * 64, "helper_sha256": archive_pin,
               "image": "ghcr.io/example/project@sha256:" + "c" * 64,
               "platforms": {"unraid": hashlib.sha256(manifest.read_bytes()).hexdigest()}}
    (offered / "release.json").write_text(json.dumps(release))

    release_source = source / "tools/setup_source.sh"
    with release_source.open("a") as stream:
        stream.write('\nauthenticate_release() {\n'
                     '  RELEASE_DATA="$(cat "$RELEASE_MANIFEST")"\n  RELEASE_VERIFIED_TAG="$1"\n}\n')
    curl = calls.parent / "bin/curl"
    curl.write_text(r"""#!/bin/bash
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) dest="$2"; shift ;;
    --) url="$2"; break ;;
  esac
  shift
done
cp -- "$TEST_RELEASE/${url##*/}" "$dest"
""")
    curl.chmod(0o700)
    def upgrade():
        return subprocess.run(["bash", str(source / "setup.sh"), "--helper-only", "--yes"],
                              env={**env, "TEST_RELEASE": str(offered), "SHAZZZBOT_SETUP_DEBUG": "1"},
                              text=True, capture_output=True, timeout=90, check=False)

    result = upgrade()
    assert result.returncode == 0, result.stdout + result.stderr
    trust = hooktrust.parse_hook(hook.read_bytes(), str(home), str(hook), install_id=owner)
    selected = trust["ACTIVE"]
    assert selected["archive_sha256"] == archive_pin and trust["PRIOR"] == old
    assert (home / "generations" / selected["id"] / "config.json").read_bytes() == baseline
    assert (home / "config.json").read_bytes() == mirror
    assert ("Leaving the live helper config draft inactive" in result.stderr) == edited
    assert "private draft still in progress" not in result.stdout + result.stderr
    before = contents(home), contents(entry)
    rerun = upgrade()
    assert rerun.returncode == 0, rerun.stdout + rerun.stderr
    assert "helper is current" in rerun.stdout
    assert (contents(home), contents(entry)) == before
    assert not calls.exists()


def test_fresh_helper_only_and_upgrade_preserve_unmanaged_bot_and_secrets(install):
    _, home, hook, app, calls, _ = install
    selected = bundle(install, "bundle")
    first = run(install, selected)
    assert first.returncode == 0, first.stdout + first.stderr
    assert "NOT running" in first.stdout
    assert contents(app) == {"keep": b"user data"}
    assert not calls.exists()
    assert {"config.json", "api.key", "policy.json", ".identity.json", "helper.pyz",
            "shazzzbot-helper-unraid.py", "helper-unraid.json"} <= contents(home).keys()
    assert {"script", "name", "description"} == contents(hook).keys()
    key, config = (home / "api.key").read_bytes(), (home / "config.json").read_bytes()
    assert json.loads(config)["profile"] == "full"
    assert json.loads(config)["enabled"] == ["tasks", "ups_shutdown", "vms"]
    upgraded = bundle(install, "upgrade")
    with zipfile.ZipFile(upgraded / "helper.pyz", "a") as archive:
        archive.writestr("helper/extra.py", "VALUE = 1\n")
    manifest = upgraded / "helper-unraid.json"
    value = json.loads(manifest.read_bytes())
    data = (upgraded / "helper.pyz").read_bytes()
    value["files"]["helper.pyz"] = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    manifest.write_text(json.dumps(value))
    second = run(install, upgraded)
    assert second.returncode == 0, second.stdout + second.stderr
    assert (home / "helper.pyz").read_bytes() == data
    assert (home / "api.key").read_bytes() == key and (home / "config.json").read_bytes() == config
    assert contents(app) == {"keep": b"user data"} and not calls.exists()
    assert list((home / "transactions").glob("*/manifest.json"))
    assert not (home / "transactions/pending").exists()


def test_failed_helper_check_restores_previous_archive_config_key_and_hook(install):
    _, home, hook, app, calls, _ = install
    first = run(install, bundle(install, "good"))
    assert first.returncode == 0, first.stdout + first.stderr
    before = {name: (home / name).read_bytes() for name in ("helper.pyz", "config.json", "api.key", "policy.json")}
    old_hook = contents(hook)
    failed = run(install, bundle(install, "bad", fail=True))
    assert failed.returncode != 0
    assert "helper files restored" in failed.stdout + failed.stderr
    assert {name: (home / name).read_bytes() for name in before} == before
    assert contents(hook) == old_hook
    assert contents(app) == {"keep": b"user data"} and not calls.exists()
    assert not (home / "transactions/pending").exists()


def test_current_active_helper_rerun_does_not_rewrite_installed_files(install):
    source, home, hook, _, calls, env = install
    selected = bundle(install, "current")
    first = run(install, selected)
    assert first.returncode == 0, first.stdout + first.stderr
    identity = home / ".identity.json"
    value = json.loads(identity.read_bytes())
    value["active"] = True
    identity.write_text(json.dumps(value))
    schedule = hook.parent.parent / "schedule.json"
    schedule.write_text(json.dumps({"shazzzbot-helper": {"frequency": "boot", "script": str(hook / "script")}}))
    schedule.chmod(0o600)
    for name in ("helper.pyz", "shazzzbot-helper-unraid.py", "helper-unraid.json"):
        assert (home / name).read_bytes() == (selected / name).read_bytes(), name
    assert value["hook"] == str(hook / "script")
    code = ("import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
            "from tools.setup_helper_only import current; print(int(current(Path(sys.argv[2]),Path(sys.argv[3]))))")
    checked = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(source), str(home), str(selected)],
                             env=env, text=True, capture_output=True, timeout=15, check=False)
    assert checked.returncode == 0 and checked.stdout.strip() == "1", checked.stdout + checked.stderr
    script = source / "tools/setup_install_helper.sh"
    text = script.read_text()
    start = text.index("helper_running() {\n")
    end = text.index("\n}\n", start) + 3
    script.write_text(text[:start] + "helper_running() { return 0; }\n" + text[end:])
    before = contents(home)
    timestamps = {str(path.relative_to(home)): path.stat().st_mtime_ns for path in home.rglob("*") if path.is_file()}
    second = run(install, selected)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "helper is current; nothing to install" in second.stdout
    assert contents(home) == before
    after = {str(path.relative_to(home)): path.stat().st_mtime_ns for path in home.rglob("*") if path.is_file()}
    assert after == timestamps
    assert not calls.exists()


def test_writable_flash_dry_run_refuses_without_creating_helper_or_work(install):
    from shazzzbot.helper.platforms.unraid import flash_writable

    source, home, hook, app, calls, _ = install
    text = "[global]\n[flash]\npath = /boot\nread only = no\n"
    assert flash_writable(text)
    stub = source.parent / "bin/testparm"
    stub.write_text("#!/bin/sh\nprintf '[global]\\n[flash]\\npath = /boot\\nread only = no\\n'\n")
    failed = run(install, bundle(install, "flash"), "--dry-run")
    assert failed.returncode != 0
    assert "flash is writable" in failed.stdout + failed.stderr
    assert not home.exists() and not hook.exists() and not (source.parent / "work").exists()
    assert contents(app) == {"keep": b"user data"} and not calls.exists()


def managed_bot(app, host_source):
    config = app / "config.toml"
    config.write_text(f'[host]\nsource = "{host_source}"\n')
    config.chmod(0o600)
    identity_file = app / ".setup-identity"
    identity = json.dumps({"format": 2, "host": "a" * 32, "app": str(app), "install_id": "b" * 32,
                           "role": "bot", "method": "compose-image",
                           "files": {".env": hashlib.sha256((app / ".env").read_bytes()).hexdigest()}}).encode()
    identity_file.write_bytes(identity)
    identity_file.chmod(0o600)
    return identity


@pytest.mark.parametrize(("host_source", "expected", "families"), [
    ("files", "full", ["tasks", "ups_shutdown", "vms"]),
    pytest.param("api", "api", ["tasks", "ups_shutdown", "telemetry"], marks=needs_api),
])
def test_helper_only_wires_managed_bot_env_without_rewriting_its_identity(install, host_source, expected, families):
    source, home, _, app, calls, _ = install
    original = b'# private comment\r\nHELPER_GID=12000\r\nUNRELATED_SECRET="keep this exact value"\r\n'
    env_file = app / ".env"
    env_file.write_bytes(original)
    env_file.chmod(0o600)
    identity = managed_bot(app, host_source)
    result = run(install, bundle(install, "managed"))
    assert result.returncode == 0, result.stdout + result.stderr
    helper = json.loads((home / "config.json").read_bytes())
    assert helper["socket_gid"] == 12000
    assert helper["profile"] == expected and helper["enabled"] == families
    key = (home / "api.key").read_bytes().strip()
    candidate = env_file.read_bytes()
    assert candidate.startswith(original)
    assert b'SHAZZZBOT_HELPER_KEY="' + key + b'"\r\n' in candidate
    socket = str(source.parent / "work/socket").encode()
    assert b'HELPER_SOCKET_DIR="' + socket + b'"\r\n' in candidate
    assert (app / ".setup-identity").read_bytes() == identity
    assert json.loads((home / ".identity.json").read_bytes())["install_id"] != "b" * 32
    assert not calls.exists()


@needs_api
def test_existing_paired_profile_mismatch_requires_edit_and_interactive_repin(install):
    source, home, hook, app, calls, env = install
    selected = bundle(install, "paired")
    assert run(install, selected).returncode == 0
    dotenv = app / ".env"
    dotenv.write_text("DISCORD_TOKEN=example-placeholder\n")
    dotenv.chmod(0o600)
    managed_bot(app, "api")
    before = [contents(path) for path in (home, hook, app)]
    refused = run(install, selected)
    assert refused.returncode != 0
    assert "helper profile mismatch" in refused.stderr and "re-pin interactively" in refused.stderr
    assert [contents(path) for path in (home, hook, app)] == before
    assert not calls.exists()

    config = home / "config.json"
    updated = json.loads(config.read_text())
    updated.update(profile="api", enabled=["tasks", "ups_shutdown", "telemetry"])
    config.write_text(json.dumps(updated))
    before = [contents(path) for path in (home, hook, app)]
    refused = run(install, selected)
    assert refused.returncode != 0
    assert "--yes cannot approve it" in refused.stderr
    assert [contents(path) for path in (home, hook, app)] == before
    assert not calls.exists()

    master, terminal = pty.openpty()
    try:
        os.write(master, b"y\ny\nn\n")
        approved = subprocess.run(
            ["bash", str(source / "setup.sh"), "--helper-only", "--helper-bundle", str(selected)],
            env=env, stdin=terminal, text=True, capture_output=True, timeout=90, check=False,
        )
    finally:
        os.close(terminal)
        os.close(master)
    assert approved.returncode == 0, approved.stdout + approved.stderr
    assert f"Re-pin helper config SHA-256 {hashlib.sha256(config.read_bytes()).hexdigest()}?" in approved.stderr
    assert config.read_bytes() == before[0]["config.json"]
    assert hashlib.sha256(config.read_bytes()).hexdigest() in (hook / "script").read_text()
    assert b"SHAZZZBOT_HELPER_KEY=" in dotenv.read_bytes() and not calls.exists()

    cmd = ("import sys; sys.path.insert(0,sys.argv[1]); "
           "from tools.setup_helper_only import main; main(sys.argv[2:])")
    args = [sys.executable, "-I", "-B", "-c", cmd, str(source), "profile", str(home), "api", "pinned"]
    verified = subprocess.run(args, env=env, text=True, capture_output=True, timeout=15, check=False)
    assert verified.returncode == 0, verified.stderr
    config.write_bytes(config.read_bytes() + b"\n")
    tampered = subprocess.run(args, env=env, text=True, capture_output=True, timeout=15, check=False)
    assert tampered.returncode != 0 and "interactive re-pin approval" in tampered.stderr


def test_unattended_upgrade_restarts_a_scheduled_helper_found_stopped(install, tmp_path):
    source, home, hook, _, _, _ = install
    first = run(install, bundle(install, "first"))
    assert first.returncode == 0, first.stdout + first.stderr
    identity = home / ".identity.json"
    value = json.loads(identity.read_bytes())
    value["active"] = True
    identity.write_text(json.dumps(value))
    schedule = hook.parent.parent / "schedule.json"
    script = str(hook / "script")
    schedule.write_text(json.dumps({script: {"script": script, "frequency": "boot",
                                             "id": "scheduleshazzzbot-helper", "custom": ""}}))
    schedule.chmod(0o600)
    marker = tmp_path / "started"
    path = source / "tools/setup_prereqs.sh"
    text = path.read_text()
    start = text.index("start_helper() {\n")
    end = text.index("\n}\n", start) + 3
    path.write_text(text[:start] + f"start_helper() {{ : > {marker}; return 1; }}\n" + text[end:])
    second = run(install, bundle(install, "second"))
    assert marker.exists(), second.stdout + second.stderr
