import contextlib
import fcntl
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from unittest.mock import patch

from tests.setup_shkit import RELAY_LOG, ROOT, SOURCE_FILES, source_tar, stub_environment

V100_TAG = "v1.0.0"
V100_REVISION = "5b9a69c1c0e9085be9c2798c3f6ae16522215b99"
V100_INSTALL_ROOT = Path("/capture/install")
V100_FIXTURES = ROOT / "tests/fixtures/released" / V100_TAG
V100_HELPER_POOL = Path("/mnt/v100fixture")
V100_HELPER_HOME = V100_HELPER_POOL / "appdata/shazzzbot-helper"
V100_HELPER_HOOK = Path("/boot/config/plugins/user.scripts/scripts/shazzzbot-helper")
V100_CASES = {
    "docker-run": ("bot", "docker-run"),
    "compose-image": ("bot", "compose-image"),
    "compose-build": ("bot", "compose-build"),
    "relay-docker-run": ("relay", "docker-run"),
    "relay-compose-image": ("relay", "compose-image"),
    "relay-compose-build": ("relay", "compose-build"),
    "helper-only": ("helper", ""),
}
V100_IMAGE = "ghcr.io/mrchrisneal/shazzzbot"
V100_HELPER_ASSETS = {"helper.pyz", "shazzzbot-helper-unraid.py", "helper-unraid.json"}
V100_DAEMON_FILES = {"image", "image-pin", "ids", "net", "net-owner", "owner", "running-image", "state"}
V100_DAEMON_PREFIXES = ("access_", "compose_", "image_", "run_", "runtime_", "state_", "tag_")


def v100_environment(root, archive):
    with tarfile.open(archive, "r:") as tar:
        if tar.pax_headers.get("comment") != V100_REVISION:
            raise ValueError("expected a git archive of v1.0.0")
        members = tar.getmembers()
        if any(not Path(member.name).is_relative_to("shazzzbot") or
               not (member.isfile() or member.isdir()) for member in members):
            raise ValueError("unexpected v1.0.0 archive member")
        tar.extractall(root, members=members, filter="data")
    (root / "shazzzbot").rename(root / "bundle")
    env_values = stub_environment(root)
    del env_values["SHAZZZBOT_WIZARD_APP"]
    env_values["SHAZZZBOT_DISCORD_TOKEN"] = ".".join(("x" * 20, "x" * 4, "x" * 20))
    env_values["SHAZZZBOT_REQUIRE_ROOT"] = "1"
    (root / "logs").write_text("INFO shazzzbot.connection: logged in as Fixture\n")
    packed = root / f"src-{V100_TAG}.tar.gz"
    with (archive.open("rb") as source, packed.open("wb") as output,
          gzip.GzipFile(filename="", mode="wb", fileobj=output, mtime=0) as compressed):
        shutil.copyfileobj(source, compressed)
    image = f"{V100_IMAGE}:{V100_TAG}@sha256:{hashlib.sha256(V100_TAG.encode()).hexdigest()}"
    release = {"format": 1, "version": V100_TAG, "revision": V100_REVISION, "image": image,
               "source_sha256": hashlib.sha256(packed.read_bytes()).hexdigest(),
               "helper_sha256": hashlib.sha256((V100_FIXTURES / "helper.pyz").read_bytes()).hexdigest(),
               "platforms": {"unraid": hashlib.sha256((V100_FIXTURES / "helper-unraid.json").read_bytes()).hexdigest()}}
    (root / f"manifest-{V100_TAG}.json").write_text(json.dumps(release))
    (root / "image-pin").write_text(image)
    clone = Path(env_values["STUB_CLONE_SOURCE"])
    shutil.copytree(root / "bundle", clone)
    tracked = [p.relative_to(clone).as_posix() for p in clone.rglob("*") if p.is_file()]
    (clone / ".git").mkdir()
    (clone / ".git" / "HEAD").write_text(V100_REVISION + "\n")
    (clone / ".git" / "HEAD_SHA").write_text(V100_REVISION + "\n")
    (clone / ".git" / "origin").write_text("https://github.com/mrchrisneal/shazzzbot.git")
    (clone / ".git" / "config").write_text(
        '[remote "origin"]\nurl = https://github.com/mrchrisneal/shazzzbot.git\n')
    (clone / ".git" / "tracked").write_bytes("\0".join(sorted(tracked)).encode() + b"\0")
    return env_values


def v100_command(path):
    role, method = V100_CASES[path]
    if role == "helper":
        return ["--helper-only", "--helper-bundle", "/capture/legacy-bundle"]
    command = ["--role", role, "--method", method, "--no-helper", "--unattended"]
    if method != "compose-build":
        command += ["--version", V100_TAG]
    return command


def v100_install_paths(path):
    root = V100_INSTALL_ROOT / path
    if path == "helper-only":
        return [V100_HELPER_HOME, V100_HELPER_HOOK, V100_HELPER_HOOK.parents[1] / "schedule.json"]
    daemon = [p for p in root.iterdir() if p.name in V100_DAEMON_FILES or p.name.startswith(V100_DAEMON_PREFIXES)]
    return [root / "app", root / "backups", *sorted(daemon)]


def v100_isolated():
    work = Path("/capture")
    return (os.geteuid() == 0 and Path("/.dockerenv").is_file() and not work.is_symlink()
            and (not work.exists() or work.is_dir()))


def _fixture_path_allowed(path, target):
    if not target.is_absolute() or ".." in target.parts:
        return False
    if path == "helper-only":
        schedule = V100_HELPER_HOOK.parents[1] / "schedule.json"
        return target == schedule or any(target.is_relative_to(p) for p in (V100_HELPER_HOME, V100_HELPER_HOOK))
    root = V100_INSTALL_ROOT / path
    if root not in target.parents:
        return False
    name = target.relative_to(root).parts[0]
    return name in {"app", "backups"} | V100_DAEMON_FILES or name.startswith(V100_DAEMON_PREFIXES)


def _released_fixture(path):
    folder = V100_FIXTURES / "install" / path
    source = json.loads((folder / "SOURCE").read_bytes())
    if (source["tag"], source["revision"], source["command"]) != (
            V100_TAG, V100_REVISION, ["bash", "setup.sh", *v100_command(path)]):
        raise ValueError("released fixture provenance differs")
    seen, used, verified = set(), set(), []
    for record in source["entries"]:
        target = Path(record["path"])
        if target in seen or not _fixture_path_allowed(path, target):
            raise ValueError(f"unexpected released fixture path: {target}")
        seen.add(target)
        if not all(type(record[key]) is int and 0 <= record[key] <= 2**31 - 1 for key in ("uid", "gid")) \
                or type(record["mode"]) is not int or not 0 <= record["mode"] <= 0o777:
            raise ValueError(f"invalid released fixture mode or owner: {target}")
        raw = None
        if "sha256" in record:
            digest = record["sha256"]
            if not isinstance(digest, str) or re.fullmatch("[a-f0-9]{64}", digest) is None:
                raise ValueError(f"invalid released fixture digest: {target}")
            if name := record.get("release_asset"):
                if name != target.name or name not in V100_HELPER_ASSETS:
                    raise ValueError(f"unexpected released asset: {target}")
                blob = V100_FIXTURES / name
            else:
                blob = folder / "files" / digest
                used.add(blob.name)
            raw = blob.read_bytes()
            if hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError(f"released fixture digest differs: {target}")
        verified.append((target, record, raw))
    if used != {blob.name for blob in (folder / "files").iterdir()}:
        raise ValueError("released fixture has unlisted blobs")
    return verified


def _verify_released_helper(root):
    from shazzzbot.helper import files, footprint
    from tools import setup_detect, setup_helper_legacy

    info = V100_HELPER_POOL.stat()
    with files.trusted_open(V100_HELPER_POOL, directory=True) as fd:
        mount_id = footprint._mount_id(fd)
    # Capture uses a real pool bind. The test container supplies mount inventory without changing the stored paths.
    mountinfo = root / "mountinfo"
    mountinfo.write_text(f"{mount_id} 1 {os.major(info.st_dev)}:{os.minor(info.st_dev)} / "
                         f"{V100_HELPER_POOL} rw - ext4 /dev/v100fixture rw\n")
    with patch.object(footprint, "MOUNTINFO", mountinfo), footprint.open_home(V100_HELPER_HOME) as fd:
        owner = footprint.identity(fd)["install_id"]
        legacy = setup_helper_legacy.baseline(V100_HELPER_HOME, V100_HELPER_HOOK / "script", owner)
        lines = setup_detect._helper(str(V100_HELPER_HOME), str(V100_HELPER_HOOK))
    if legacy.version != V100_TAG or lines[0] != "Helper: installed; startup schedule present":
        raise ValueError("current reader did not verify the released helper")
    return {"role": "helper", "ref": legacy.version, "state": "installed"}


def _verify_released_app(env_values, role, method):
    script = """
import json
import os
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from tools import setup_config, setup_data_consumer, setup_detect
values = os.environ
app, role = Path(values["SHAZZZBOT_APP_DIR"]), sys.argv[3]
report = setup_detect.detect(
    str(app), values["SHAZZZBOT_HELPER_DIR"], values["SHAZZZBOT_HELPER_HOOK_DIR"],
    sys.argv[2], "", role, values["SHAZZZBOT_UNRAID_MARKER"],
)
if report["state"] == "installed":
    setup_config.validate_candidate(app, role)
    owner = json.loads((app / ".setup-identity").read_bytes())["install_id"]
    rows = setup_detect.data_inventory()
    primary = {"/shazzzbot", "/shazzzbot-relay", "/relay"}
    identifier, = [row["id"] for row in rows if row["name"] in primary and row["running"]]
    previous, binds = setup_data_consumer.previous(app, owner, identifier, role, 10001, rows)
    if previous.name != "data" or binds["/data"] != str(app / "data"):
        raise ValueError("released app does not use its captured legacy data bind")
    if role == "relay":
        setup_data_consumer.verify_relay_files(app, previous, 10001)
print(json.dumps(report))
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", script, str(ROOT), V100_IMAGE, role],
                            env=env_values, check=False, capture_output=True, text=True, timeout=20)
    if result.returncode:
        raise ValueError(f"released install reader exited {result.returncode}: {result.stderr.strip()}")
    report = json.loads(result.stdout)
    reference = V100_REVISION if method == "compose-build" else V100_TAG
    if (report["state"], report["role"], report["method"], report["ref"]) != ("installed", role, method, reference):
        raise ValueError(f"current reader did not verify the released install: {report}")
    return report


@contextlib.contextmanager
def load_released_install(path, *, verify=True):
    role, method = V100_CASES[path]
    entries = _released_fixture(path)
    root = V100_INSTALL_ROOT / path
    if not v100_isolated():
        raise ValueError("released fixture loading requires a disposable rootful container")
    V100_INSTALL_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (V100_INSTALL_ROOT / f"{path}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        schedule = V100_HELPER_HOOK.parents[1] / "schedule.json"
        owned = [root, V100_HELPER_HOME, V100_HELPER_HOOK, schedule] if role == "helper" else [root]
        if any(target.exists() or target.is_symlink() for target in owned):
            raise ValueError("released fixture target is already occupied")
        parents = {parent for target in owned[1:] for parent in target.parents if not parent.exists()}
        root.mkdir(mode=0o700)
        try:
            env_values = stub_environment(root)
            env_values["SHAZZZBOT_REQUIRE_ROOT"] = "1"
            env_values["SHAZZZBOT_HELPER_HOOK_DIR"] = str(root / "plugins/shazzzbot-helper")
            if role == "helper":
                env_values.update(SHAZZZBOT_APP_DIR="", SHAZZZBOT_HELPER_DIR=str(V100_HELPER_HOME),
                                  SHAZZZBOT_HELPER_HOOK_DIR=str(V100_HELPER_HOOK))
            for target, record, raw in sorted(entries, key=lambda entry: entry[0]):
                if raw is None:
                    target.mkdir(mode=0o700, parents=True, exist_ok=False)
                else:
                    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    with target.open("xb") as stream:
                        stream.write(raw)
                os.chown(target, record["uid"], record["gid"])
                target.chmod(record["mode"])
            report = None
            if verify:
                report = (_verify_released_helper(root) if role == "helper"
                          else _verify_released_app(env_values, role, method))
            yield env_values, report
        finally:
            for target in owned:
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target)
                else:
                    target.unlink(missing_ok=True)
            for parent in sorted(parents, key=lambda path: -len(path.parts)):
                with contextlib.suppress(OSError):
                    parent.rmdir()


def stage_upgrade(root, tag, *, build):
    bundle = root / "bundle"
    bundle.mkdir()
    for name in ("setup.sh", "VERSION", "helper.example.json", "shazzzbot-helper-unraid.py", "release-signers"):
        shutil.copyfile(ROOT / name, bundle / name)
    def ignore(directory, names):  # the installer ships no tools subpackage
        tool_dirs = Path(directory) == ROOT / "tools"
        return {"__pycache__", *(name for name in names if tool_dirs and (Path(directory) / name).is_dir())}

    for name in ("tools", "shazzzbot"):
        shutil.copytree(ROOT / name, bundle / name, ignore=ignore)
    for path in bundle.rglob("*"):
        path.chmod(0o755 if path.is_dir() else 0o644)
    source_tar(root, tag)
    if build:
        _stage_upgrade_checkout(root / "remote-repo")
    shutil.copyfile(root / "release-signers", bundle / "release-signers")


def offer_signed_helper(root, tag):
    from tools import build_helper, manifest

    assets = root / "helper-offer"
    bundle = root / "bundle"
    source = bundle / "shazzzbot/helper"
    if not V100_HELPER_POOL.is_mount():
        # The CI container has no real pool. Supply only its mount inventory to the working copies.
        for module in (source / "footprint.py", bundle / "shazzzbot-helper-unraid.py"):
            text = module.read_text()
            needle = 'MOUNTINFO = Path("/proc/self/mountinfo")'
            if text.count(needle) != 1:
                raise ValueError("helper mount inventory seam changed")
            module.write_text(text.replace(needle, f"MOUNTINFO = Path({str(root / 'mountinfo')!r})"))
    build_helper.bundle(assets, tag, UPGRADE_REVISION, source)
    release_path = root / f"manifest-{tag}.json"
    release = json.loads(release_path.read_bytes())
    release["helper_sha256"] = hashlib.sha256((assets / "helper.pyz").read_bytes()).hexdigest()
    release["platforms"]["unraid"] = hashlib.sha256((assets / "helper-unraid.json").read_bytes()).hexdigest()
    release_path.write_text(json.dumps(release))
    inventory = root / f"files-{tag}.json"
    inventory.write_bytes(manifest.dump(manifest.build({}, assets, ROOT, tag, release["revision"], release["image"])))
    checksums = root / f"sums-{tag}"
    published = {"release.json": release_path, "files.json": inventory, "source.tar.gz": root / f"src-{tag}.tar.gz"}
    published.update({path.name: path for path in assets.iterdir()})
    checksums.write_text("".join(f"{hashlib.sha256(file.read_bytes()).hexdigest()}  {name}\n"
                                 for name, file in published.items()))
    for file in (inventory, checksums):
        file.with_name(file.name + ".sig").unlink()
        subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(root / "release-key"),
                        "-n", "shazzzbot-release", str(file)], check=True, capture_output=True, timeout=10)
    curl = root / "bin/curl"
    old = "      */release.json) file=\"$STUB_ROOT/manifest-$tag.json\" ;;"
    text = curl.read_text()
    if text.count(old) != 1:
        raise ValueError("curl double release branch changed")
    curl.write_text(text.replace(old, old + '''
      */helper.pyz|*/helper-unraid.json|*/shazzzbot-helper-unraid.py) file="$STUB_ROOT/helper-offer/${u##*/}" ;;'''))


UPGRADE_REVISION = "a" * 40


def _stage_upgrade_checkout(checkout):
    checkout.mkdir()
    for name in SOURCE_FILES:
        target = checkout / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
        target.chmod(0o644)
    git = checkout / ".git"
    git.mkdir()
    repository = "https://github.com/mrchrisneal/shazzzbot.git"
    (git / "origin").write_text(repository)
    (git / "config").write_text(f'[remote "origin"]\nurl = {repository}\n')
    for name in ("HEAD", "HEAD_SHA"):
        (git / name).write_text(UPGRADE_REVISION + "\n")
    (git / "tracked").write_bytes(b"\0".join(os.fsencode(name) for name in SOURCE_FILES) + b"\0")


def upgrade_docker_model(root, method, role):
    if role == "relay":
        (root / "logs").write_text(RELAY_LOG)
    if method.startswith("compose-"):
        slots = ("relay",) if role == "relay" else ("shazzzbot", "docker-proxy")
        released_ids = {hashlib.sha256(f"{slot}:1".encode()).hexdigest() for slot in slots}
        if {path.name for path in (root / "ids").iterdir()} != released_ids:
            raise ValueError("released Compose fixture lacks the first launch's modeled IDs")
        (root / "compose-sequence").write_text("1\n")
    if method == "compose-build":
        (root / "build-image").write_text("sha256:" + "b" * 64 + "\n")

    stub = root / "bin/docker"
    source = stub.read_text()
    for needle, replacement in (
        ('''for f in "$s"/run_* "$s"/stopped_*; do
  [ -e "$f" ] || continue; n="${f##*/run_}"; n="${n##*/stopped_}"; register "$n" >/dev/null
done
''', ""),
        ('''id_named() { grep -lxF -- "$1" "$s"/ids/* 2>/dev/null | head -n 1 | sed 's#.*/##'; }''',
         '''id_named() {
  local file name
  for file in "$s"/ids/*; do
    [ ! -f "$file" ] || { name="$(< "$file")"; [ "$name" != "$1" ] || { printf '%s\\n' "${file##*/}"; return; }; }
  done
}'''),
        ('[ ! -f "$s/run_$last" ] || echo "$last" ;;',
         '[ ! -f "$s/run_$last" ] || id_named "$last" ;;'),
        ('[ -f "$s/run_$last" ] || [ -f "$s/stopped_$last" ]; exit ;;',
         ('n="$last"; [ ! -f "$s/ids/$last" ] || n="$(cat "$s/ids/$last")"\n'
          '    [ -f "$s/run_$n" ] || [ -f "$s/stopped_$n" ]; exit ;;')),
    ):
        if source.count(needle) != 1:
            raise ValueError("Docker test double branch changed")
        source = source.replace(needle, replacement)
    stub.write_text(source)


def replace_once(path, old, new):
    source = path.read_text()
    if source.count(old) != 1:
        raise ValueError(f"upgrade harness seam changed in {path.name}: {old!r}")
    path.write_text(source.replace(old, new))


def relocate_upgrade_work(bundle, work):
    replace_once(bundle / "setup.sh", "WORK_ROOT=/tmp/shazzzbot-helper", f"WORK_ROOT={work}")
    replace_once(bundle / "shazzzbot/helper/footprint.py",
                 'WORK = Path("/tmp/shazzzbot-helper")', f"WORK = Path({str(work)!r})")


def upgrade_helper_host(root):
    bundle = root / "bundle"
    helper = bundle / "shazzzbot/helper"
    work = root / "work"
    relocate_upgrade_work(bundle, work)
    tool = root / "bin/testparm"
    tool.write_text("#!/bin/sh\nprintf '[global]\\n'\n")
    tool.chmod(0o700)
    for name in ("tools/setup_prereqs.sh", "tools/setup_install_helper.sh", "shazzzbot-helper-unraid.py"):
        path = bundle / name
        path.write_text(path.read_text().replace("/usr/bin/python3", sys.executable))
    replace_once(bundle / "tools/setup_install_helper.sh", '"/usr/bin/testparm"', repr(str(tool)))
    replace_once(helper / "platforms/unraid.py", '"/usr/bin/testparm"', repr(str(tool)))
    replace_once(helper / "platforms/__init__.py", 'Path("/etc/unraid-version")',
                 f"Path({str(root / 'unraid-version')!r})")
    # Keep the released configuration bytes and isolate runtime IO from its fixed public socket path.
    legacy_socket = '"/tmp/shazzzbot-helper/socket/helper.sock"'
    replace_once(helper / "footprint.py", 'str(WORK / "socket/helper.sock")', legacy_socket)
    replace_once(bundle / "tools/setup_helper_legacy.py", 'str(footprint.WORK / "socket/helper.sock")', legacy_socket)
    replace_once(bundle / "tools/setup_helper.py", 'runtime = Path(cfg["socket"]).parent',
                 'runtime = footprint.WORK / "socket"')
    replace_once(bundle / "shazzzbot-helper-unraid.py", 'WORK = Path("/tmp/shazzzbot-helper")',
                 f"WORK = Path({str(work)!r})")


def durable_files(paths):
    result = {}
    for path in paths:
        info = path.stat()
        result[path] = (info.st_uid, info.st_gid, info.st_mode, path.read_bytes())
    return result


HELPER_REPLAY_DRIVER = r'''
import os
import signal
import sys
from pathlib import Path

sys.path.insert(0, os.environ["SETUP_HOME"])
from shazzzbot.helper import footprint
from tools import setup_helper_only, setup_helper_transaction, setup_manage, setup_transaction

footprint.MOUNTINFO = Path(os.environ["STUB_ROOT"]) / "mountinfo"
mode, *args = sys.argv[1:]
if mode == "inspect" and args[0] == "update-lock":
    footprint.WORK = Path(os.environ["WORK_ROOT"])
if mode == "transaction" and args[0] == "restore-apply" and os.environ["CUT_ROLLBACK"] == "1":
    write_at = setup_transaction.write_at

    def cut_restore(fd, name, *args, **kwargs):
        result = write_at(fd, name, *args, **kwargs)
        if name == "script":
            os.kill(int(os.environ["REPLAY_SHELL_PID"]), signal.SIGKILL)
            raise SystemExit(0)
        return result

    setup_transaction.write_at = cut_restore
{"fs": setup_manage.manage, "inspect": setup_helper_only.main, "transaction": setup_helper_transaction.main}[mode](args)
'''


HELPER_REPLAY = r'''
set -Eeuo pipefail
umask 077
source "$SETUP_HOME/tools/setup_prereqs.sh"
source "$SETUP_HOME/tools/setup_install_helper.sh"
source "$SETUP_HOME/tools/setup_helper_only.sh"
source "$SETUP_HOME/tools/setup_journal.sh"
export REPLAY_SHELL_PID=$$
bounded() { "$@"; }
helper_transaction() { "$PYTHON" -I -B -c "$HELPER_REPLAY_DRIVER" transaction "$@"; }
helper_inspect() {
  if [ "$1" = generation-recovery-process ]; then process "$5"
  else "$PYTHON" -I -B -c "$HELPER_REPLAY_DRIVER" inspect "$@"; fi
}
fs() {
  case "$1" in
    helper|signal|start-helper) process "$@" ;;
    *) "$PYTHON" -I -B -c "$HELPER_REPLAY_DRIVER" fs "$@" ;;
  esac
}
process() {
  local state
  state="$(< "$HELPER_STATE")"
  case "$1" in
    helper) if [ "$state" != stopped ]; then echo 1; fi ;;
    signal) if [ "$state" != stopped ]; then echo stopped > "$HELPER_STATE"; echo 1; fi ;;
    start-helper)
      [ "$state" = stopped ] && [ "$2" = "$HOOK_DIR/script" ] &&
        ! grep -q '^TRUST_FORMAT = 2$' "$2" || return 1
      echo predecessor > "$HELPER_STATE"
      ;;
  esac
}
say() { printf '%s\n' "$*"; }
warn() { say "$*" >&2; }
die() { warn "$*"; exit 1; }
helper_only_replay
'''


def released_helper_replay(env, home, hook, state, work, *, cut_rollback=False):
    child = {
        **env, "SETUP_HOME": str(ROOT), "PYTHON": sys.executable, "HELPER_REPLAY_DRIVER": HELPER_REPLAY_DRIVER,
        "APP_DIR": "", "HELPER_ONLY": "1", "HELPER_DIR": str(home), "HOOK_DIR": str(hook.parent),
        "HELPER_RUNTIME": str(home / "helper.pyz"), "WORK_ROOT": str(work), "HELPER_STATE": str(state),
        "CUT_ROLLBACK": str(int(cut_rollback)),
    }
    return subprocess.run(["bash", "-c", HELPER_REPLAY], check=False, capture_output=True, text=True,
                          timeout=30, env=child)


APP_CUT = r'''
resolve_paths
TEMP_FILES=()
BACKUP_PATH="" KEEP=5 MUTATING=0 COMMITTED=0 SERVICE_CHANGED=0 HELPER_CHANGED=0 HELPER_WAS_RUNNING=0 ROLLING_BACK=0
FILES_CHANGED=0 IMAGE_READY=0 RELAY_PORT=8443 BOT_UID=10001 REQUIRE_ROOT=1 MODE=upgrade
HEALTH_TIMEOUT="$SHAZZZBOT_HEALTH_TIMEOUT"
METHOD="$CUT_METHOD" ST_METHOD="$CUT_METHOD" ST_REF="$CUT_ST_REF" REF="$CUT_REF"
SRC="$STUB_ROOT/cut-source" SOURCE_DIR="$SRC" DISCOVER_PY=fixture
REPO_URL=https://github.com/mrchrisneal/shazzzbot.git
PINNED_IMAGE="$CUT_IMAGE" IMAGE="${CUT_IMAGE%%:*}"
DEV_IMAGE="$(fs layout-info "$APP_DIR" dev_image)"
PREV_IMAGE="$(fs layout-info "$APP_DIR" prev_image)"
if [ "$METHOD" = compose-build ]; then SOURCE_DIR="$STUB_CLONE_SOURCE"; SRC="$SOURCE_DIR"; fi
OLD_BOT_IMAGE="" OLD_PROXY_IMAGE=""
capture_images
save_launch_record data
mark_mutation

if [ "$CUT_PHASE" = build ]; then
  ensure_image
  cut build
fi

legacy_slot="$(container)"
if [[ "$METHOD" = compose-* ]]; then legacy_slot="$(service)"; fi
DATA_ORIGINAL="$(launch_slot_ids "$legacy_slot")"
config=""
if [ "$ROLE" = bot ]; then config="$APP_DIR/config.toml"; fi
fs data-begin "$BACKUP_PATH" "$APP_DIR" "$BACKUP_ROOT" "$HELPER_DIR" "$INSTALL_ID" "$DATA_ORIGINAL" \
  "$ROLE" "$APP_DIR/.env" "$config" "$BOT_UID"
DATA_REPLACEMENT=1
DATA_BIND="$APP_DIR/data"
install_file "$(< "$APP_DIR/.env")"$'\n# candidate publication' "$APP_DIR/.env"
install_files
if [ "$CUT_PHASE" = file ]; then cut file; fi

ensure_dirs() { [ -d "$WORK_ROOT" ]; }
deploy
die "requested cut was not reached"
'''


def released_app_phase(env, role, method, phase, *, replay=False):
    from tests import test_setup_journal_replay as harness

    script = harness.B1B_REPLAY
    for old, new in (
        ('source "$TOOLS/setup_journal.sh"',
         '\n'.join(f'source "$TOOLS/setup_{part}.sh"'
                   for part in ("runtime", "source", "configure", "api", "data", "detect", "journal"))),
        ('\nHOOK_DIR=/boot/config/plugins/user.scripts/scripts/shazzzbot-helper',
         '\nHOOK_DIR="$SHAZZZBOT_HELPER_HOOK_DIR"'),
        ("docker_socket_gid() { printf '10001\\n'; }",
         """docker_socket_gid() { stat -c '%g' "$1"; }"""),
        ('coproc FILE_OP',
         '''exec 9>> "$SHAZZZBOT_LOCK_FILE"
flock -n 9
cut() { printf '%s\\n' "$1" > "$STUB_ROOT/reached"; kill -KILL "$$"; }
dry() { return 1; }
bounded() { "$@"; }
coproc FILE_OP'''),
        ("compose-mounts|write)",
         "compose-mounts|compose-mount-fingerprints|layout-compose-input|write|replace|launch-save|data-register-launch)"),
        ('  [ "$status" = 0 ] || return 1\n',
         '''  [ "$status" = 0 ] || return 1
  if [ "$BREAK_AT" = cut-cleanup ] && [ "$1" = data-retire ]; then cut cleanup; fi
  if [ "$BREAK_AT" = cut-restore ] && [ "$1" = restore-apply ]; then cut restore-apply; fi
  if [ "$CUT_PHASE" = data-selection ] && [ "$1:${3:-}:${4:-}" = seal:app:.setup-data ]; then
    cut data-selection
  fi
  if [ "$CUT_PHASE" = committed ] && [ "$1" = journal-save ] && [[ " $* " = *' committed=1 '* ]]; then
    cut committed
  fi
'''),
        ('  command docker "$@" || return 1\n',
         '''  command docker "$@" || return 1
  if [ "$BREAK_AT" = cut-create ] && [[ "$*" = *' up --no-start --no-build --no-recreate '* ]]; then
    cut create
  fi
  if [ "$BREAK_AT" = cut-start ] && [ "$1" = start ]; then cut start; fi
'''),
        ('healthy() { [ -e "$STUB_ROOT/run_$(service)" ]; }',
         '''healthy() {
  local slot
  if [[ "$METHOD" = compose-* ]]; then slot="$(service)"; else slot="$(container)"; fi
  [ -e "$STUB_ROOT/run_$slot" ] || return 1
  if [ -n "${3:-}" ]; then readiness "${2:-normal}" "$3" "${4:-}" || return 1; fi
  if [ "${2:-}" = trial ] && [[ "$CUT_PHASE" = trial-ready || "$CUT_PHASE" = rollback ]]; then
    cut "$CUT_PHASE"
  fi
}'''),
        ('replay_root "$ROLE"\n',
         'BOT_UID=10001 REQUIRE_ROOT=1 DISCOVER_PY=fixture\n'
         'if [ "$CUT_PHASE" = replay ]; then replay_root "$ROLE"; else\n' + APP_CUT + '\nfi\n'),
    ):
        if script.count(old) != 1:
            raise ValueError(f"replay harness seam changed: {old[:40]!r}")
        script = script.replace(old, new)
    state = json.loads((Path(env["SHAZZZBOT_APP_DIR"]) / ".setup-state").read_bytes())
    tag = "v" + (ROOT / "VERSION").read_text().strip()
    ref = UPGRADE_REVISION if method == "compose-build" else tag
    digest = hashlib.sha256(tag.encode()).hexdigest()
    breaking = {"cleanup": "cut-cleanup", "create": "cut-create", "start": "cut-start"}.get(phase, "")
    if replay:
        breaking = "cut-restore" if phase == "rollback" else ""
    child = {**env, "TOOLS": str(ROOT / "tools"), "PYTHON": sys.executable, "REPLAY_ROLE": role,
             "BREAK_AT": breaking, "SHAZZZBOT_INSTALL_ROLE": role, "FILE_WORKER": harness.B1B_FILE_WORKER,
             "SHAZZZBOT_REPLAY_SETTLE": "0", "CUT_PHASE": "replay" if replay else phase, "CUT_METHOD": method,
             "CUT_ST_REF": state["ref"], "CUT_REF": ref, "CUT_IMAGE": f"{V100_IMAGE}:{tag}@sha256:{digest}"}
    return subprocess.run(["bash", "-c", script], check=False, capture_output=True, text=True, timeout=30, env=child)
