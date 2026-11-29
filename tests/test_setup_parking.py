import hashlib
import json
import os
from copy import deepcopy
from pathlib import Path

import pytest

from tests.setup_data_support import UPGRADE, interrupt_data_cutover
from tests.setup_data_support import seeded_containers as _containers
from tests.setup_data_support import upgrade_seeded_install as _upgrade
from tests.setup_shkit import (
    RELAY_ANSWERS,
    RELAY_LOG,
    bot,
    calls,
    env,
    installed_docker_run,
    run,
    seed_app,
    seed_relay_files,
)
from tools import setup_data_consumer, setup_files, setup_journal, setup_ledger

__all__ = ["env", "installed_docker_run"]

TXN = "20260101-000000.aaaaaaaaaaaa"


def _installed(env):
    initial = bot(env, "docker-run", "--unattended", stdin="")
    assert initial.returncode == 0, initial.stderr
    root = Path(env["STUB_ROOT"])
    return root, _containers(root)


def test_an_upgrade_replaces_the_containers_and_discards_the_kept_ones(env):
    root, before = _installed(env)
    app = Path(env["SHAZZZBOT_APP_DIR"])
    assert not (app / ".setup-data").exists() and not list(app.glob("data.*"))
    old = app / "data/state.json"
    old.write_bytes(b'{"preserved":true}\n')
    result = _upgrade(env)
    assert result.returncode == 0, result.stderr
    after = _containers(root)
    assert set(after) == {"shazzzbot", "shazzzbot-proxy"} and not set(after.values()) & set(before.values())
    assert (root / "run_shazzzbot").exists() and (root / "run_shazzzbot-proxy").exists()
    assert "create --name shazzzbot-new-" in calls(env) and not list(root.glob("*/parked.*"))
    pointer = json.loads((app / ".setup-data").read_bytes())
    generation = app / pointer["active"]["name"]
    assert pointer["prior"]["name"] == "data"
    assert (generation / "data/state.json").read_bytes() == old.read_bytes() == b'{"preserved":true}\n'
    assert (generation / "committed").is_file()
    log = calls(env)
    assert log.index(" ready-trial ") < log.index(" ready ", log.index(" ready-trial "))
    assert log.index(" ready ", log.index(" ready-trial ")) < log.index(f"rm {before['shazzzbot']}")
    assert log.index(f"stop {before['shazzzbot']}") < log.index(f"start {after['shazzzbot']}")
    unchanged = (app / ".setup-data").read_bytes()
    rerun = run(env, *UPGRADE)
    assert rerun.returncode == 0 and "nothing to change" in rerun.stdout, rerun.stderr
    assert (app / ".setup-data").read_bytes() == unchanged and list(app.glob("data.*")) == [generation]
    assert _containers(root) == after
    writes = calls(env)[len(log):].splitlines()
    assert not any(line.startswith(("stop ", "rm ", "start ", "rename ", "create ")) for line in writes)


@pytest.mark.parametrize(("marker", "pattern"), [
    ("fail_at", "rename * shazzzbot-prev-*"),
    ("fail_at", "rename * shazzzbot-proxy-prev-*"),
    ("fail_at", "stop *"),
    ("fail_at", "create --name shazzzbot-new-*"),
    ("fail_after", "create --name shazzzbot-new-*"),
    ("fail_at", "start *"),
])
def test_a_failed_launch_restores_the_original_containers(env, installed_docker_run, marker, pattern):
    root, before = installed_docker_run
    app = Path(env["SHAZZZBOT_APP_DIR"])
    prior = app / "data/state.json"
    prior.write_bytes(b'{"old":true}\n')
    (root / marker).write_text(pattern)
    result = _upgrade(env)
    assert result.returncode != 0 and "recovery health verified" in result.stderr, result.stderr
    assert not (root / marker).exists()
    assert _containers(root) == before
    assert (root / "run_shazzzbot").exists() and (root / "run_shazzzbot-proxy").exists()
    assert not list(root.glob("*/parked.*"))
    assert prior.read_bytes() == b'{"old":true}\n'
    assert not (app / ".setup-data").exists() and not list(app.glob("data.*"))


def test_a_container_in_a_state_rollback_cannot_restore_stops_the_upgrade(env, installed_docker_run):
    root, before = installed_docker_run
    (root / "state_shazzzbot").write_text("restarting\n")
    result = _upgrade(env)
    assert result.returncode != 0 and "container shazzzbot is restarting; left unchanged" in result.stderr
    assert _containers(root) == before and "rename" not in calls(env)


@pytest.mark.parametrize("mode", ["junk", "empty", "header", "row", "nonewline", "nul"])
def test_an_unreadable_inventory_stops_recovery_before_files_are_restored(env, installed_docker_run, mode):
    root, before = installed_docker_run
    (root / "corrupt_mode").write_text(mode)
    (root / "corrupt_at").write_text("start *")
    result = _upgrade(env)
    assert result.returncode != 0 and "recovery stopped before file restoration" in result.stderr, result.stderr
    assert "recovery health verified" not in result.stderr
    assert any("-prev-" in name for name in _containers(root)) and list(root.glob("*/parked.*"))
    assert set(before.values()) <= set(_containers(root).values())


def test_a_restore_that_cannot_confirm_the_recorded_state_fails(env, installed_docker_run):
    root, _ = installed_docker_run
    (root / "fail_at").write_text("start *\ninspect --format {{.Name}} {{.State.Running}} *\n")
    result = _upgrade(env)
    assert result.returncode != 0 and "recovery health verified" not in result.stderr, result.stderr
    assert "did not return to its recorded state" in result.stderr and list(root.glob("*/parked.*"))


@pytest.mark.parametrize(("pattern", "reason"), [
    ("ps -a --no-trunc --format *", "recovery health verified"),
    ("ps -a --no-trunc --filter name=^/shazzzbot-proxy$*", "Cannot verify the previous launch"),
    ("inspect --format {{.Name}} {{index *", "recovery health verified"),
])
def test_a_failure_before_parking_leaves_the_originals_untouched(env, installed_docker_run, pattern, reason):
    root, before = installed_docker_run
    (root / "fail_at").write_text(pattern)
    result = _upgrade(env)
    assert result.returncode != 0 and reason in result.stderr, result.stderr
    assert _containers(root) == before and (root / "run_shazzzbot").exists()
    assert not any(line.startswith(("stop ", "rename ", "create ")) for line in calls(env).splitlines())


@pytest.mark.parametrize(("fault", "reason"), [
    ("app", "not owned by this install"),
    ("proxy", "not owned by this install"),
    ("lookup", "cannot identify the previous app container"),
    ("late", "Container slot shazzzbot is occupied"),
])
def test_reinstall_refuses_an_occupied_or_unreadable_slot(env, installed_docker_run, fault, reason):
    root, original = installed_docker_run
    forget_seeded_launch(root, original)
    app = Path(env["SHAZZZBOT_APP_DIR"])
    saved = app / "data/state.json"
    saved.write_bytes(b"keep these bytes")
    if fault in {"app", "proxy"}:
        name = "shazzzbot" if fault == "app" else "shazzzbot-proxy"
        (root / f"owner_{name}").write_text("foreign-owner\n")
        (root / f"stopped_{name}").touch()
    elif fault == "lookup":
        (root / "fail_at").write_text("ps -a --no-trunc --filter name=^/shazzzbot$*")
    else:
        bundle = root / "bundle/tools/setup_data.sh"
        text = bundle.read_text()
        needle = '  fs data-verify "$BACKUP_PATH" >/dev/null || return 1\n'
        assert text.count(needle) == 1
        occupant = r'''
  printf '%s\n' "foreign-owner" > "$STUB_ROOT/owner_shazzzbot"
  touch "$STUB_ROOT/stopped_shazzzbot"
'''
        bundle.write_text(text.replace(needle, needle + occupant))
    before = calls(env)
    result = run(env, "--role", "bot", "--no-helper", "--action", "reinstall", "--unattended")
    assert result.returncode != 0 and reason in result.stderr, result.stderr
    assert saved.read_bytes() == b"keep these bytes" and not (app / ".setup-data").exists()
    assert not any(line.startswith(("rm ", "stop ", "rename ", "start ", "create "))
                   for line in calls(env)[len(before):].splitlines())


FOREIGN_PROXY = r'''
  printf '%s\n' shazzzbot-proxy > "$STUB_ROOT/ids/$FOREIGN_ID"
  printf '%s\n' foreign-owner > "$STUB_ROOT/owner_shazzzbot-proxy"
  touch "$STUB_ROOT/stopped_shazzzbot-proxy"
'''


def forget_seeded_launch(root, containers):
    for name, identifier in containers.items():
        (root / f"run_{name}").unlink()
        (root / "ids" / identifier).unlink()


def inject_data_hook(root, anchor, hook):
    script = root / "bundle/tools/setup_data.sh"
    source = script.read_text()
    assert source.count(anchor) == 1
    script.write_text(source.replace(anchor, anchor + hook))


@pytest.fixture
def retained_bot_launch(env, installed_docker_run):
    root, containers = installed_docker_run
    forget_seeded_launch(root, containers)
    app = Path(env["SHAZZZBOT_APP_DIR"])
    (app / "data/state.json").write_bytes(b"retained bot data")
    return root, app


@pytest.mark.parametrize(("fault", "warning"), [
    ("occupant", "Container slot shazzzbot-proxy is occupied; left unchanged."),
    ("proxy-lookup", "Cannot verify that container slot shazzzbot-proxy is empty."),
])
def test_absent_launch_rechecks_proxy_slot_before_staging(env, retained_bot_launch, fault, warning):
    root, app = retained_bot_launch
    foreign_id = "b" * 64
    hook = FOREIGN_PROXY if fault == "occupant" else r'''
  printf '%s\n' 'ps -a --no-trunc --filter name=^/shazzzbot-proxy$ *' > "$STUB_ROOT/fail_at"
'''
    inject_data_hook(root, '    say "previous deployment left unchanged"\n    return 0\n  fi\n', hook)
    before = calls(env)
    result = run({**env, "FOREIGN_ID": foreign_id}, "--role", "bot", "--no-helper", "--action", "reinstall",
                 "--unattended")
    assert result.returncode == 1, result.stdout + result.stderr
    assert any(line.endswith(f"WARNING: {warning}") for line in result.stderr.splitlines())
    assert any(line.endswith("ERROR: The retained launch changed before staging.")
               for line in result.stderr.splitlines())
    expected = {"shazzzbot-proxy": foreign_id} if fault == "occupant" else {}
    assert _containers(root) == expected and not _mutations(calls(env)[len(before):])
    if fault == "occupant":
        assert (root / "stopped_shazzzbot-proxy").is_file()
        assert (root / "owner_shazzzbot-proxy").read_text() == "foreign-owner\n"
    else:
        assert not (root / "fail_at").exists()
    assert not (Path(env["SHAZZZBOT_BACKUP_DIR"]) / "pending").exists()
    assert not list(app.glob("data.*"))
    assert (app / "data/state.json").read_bytes() == b"retained bot data"


def test_absent_launch_replay_leaves_pending_when_proxy_appears_before_final_verification(env, retained_bot_launch):
    root, app = retained_bot_launch
    env["SHAZZZBOT_REPLAY_SETTLE"] = "0"
    interrupt_data_cutover(root, "cloned")
    flags = ("--role", "bot", "--unattended", "--no-helper")
    interrupted = run(env, "--action", "reinstall", *flags)
    assert interrupted.returncode == -9, interrupted.stdout + interrupted.stderr
    assert not _containers(root)
    pending = Path(env["SHAZZZBOT_BACKUP_DIR"]) / "pending"
    saved = pending.read_bytes()
    snapshot = Path(saved.decode().strip())
    inject_data_hook(root, "data_verify_rollback() {\n", FOREIGN_PROXY)
    foreign_id = "b" * 64

    before = calls(env)
    result = run({**env, "STUB_REPLAY_ONLY": "1", "FOREIGN_ID": foreign_id}, *flags)

    assert result.returncode == 1, result.stdout + result.stderr
    assert any(line.endswith("WARNING: Container slot shazzzbot-proxy is occupied; left unchanged.")
               for line in result.stderr.splitlines())
    assert any(line.endswith("WARNING: App recovery is pending. Run setup.sh again to retry it.")
               for line in result.stderr.splitlines())
    assert pending.read_bytes() == saved
    assert (app / f"data.{snapshot.name}" / "data/state.json").read_bytes() == b"retained bot data"
    assert (app / "data/state.json").read_bytes() == b"retained bot data"
    assert _containers(root) == {"shazzzbot-proxy": foreign_id}
    assert (root / "stopped_shazzzbot-proxy").is_file() and not _mutations(calls(env)[len(before):])
    assert (root / "owner_shazzzbot-proxy").read_text() == "foreign-owner\n"


def test_absent_relay_launch_replay_keeps_credentials_without_starting_a_container(env, monkeypatch):
    root, containers = seed_app(env, monkeypatch, "docker-run", "relay", ref="v1.0.0")
    forget_seeded_launch(root, containers)
    app = Path(env["SHAZZZBOT_APP_DIR"])
    original = retained_relay_tree(app / "data")
    env["SHAZZZBOT_REPLAY_SETTLE"] = "0"
    interrupt_data_cutover(root, "cloned")
    flags = ("--role", "relay", "--unattended", "--no-helper")
    interrupted = run(env, "--action", "repair", *flags)
    assert interrupted.returncode == -9, interrupted.stdout + interrupted.stderr
    pending = Path(env["SHAZZZBOT_BACKUP_DIR"]) / "pending"
    snapshot = Path(pending.read_text().strip())
    candidate = app / f"data.{snapshot.name}"
    assert not _containers(root) and candidate.is_dir()

    before = calls(env)
    result = run({**env, "STUB_REPLAY_ONLY": "1"}, *flags)

    assert result.returncode == 0, result.stdout + result.stderr
    assert any(line.endswith("Restored the retained data. No previous container was running.")
               for line in result.stdout.splitlines())
    assert not pending.exists() and not candidate.exists() and not (app / ".setup-data").exists()
    assert retained_relay_tree(app / "data") == original
    assert not _containers(root) and not _mutations(calls(env)[len(before):])


@pytest.mark.parametrize(("method", "name", "owned", "labelled", "reason"), [
    pytest.param("docker-run", f"shazzzbot-prev-{TXN}", True, False,
                 "a container kept by an unfinished recovery still exists", id="owned-parked-original"),
    pytest.param("docker-run", f"shazzzbot-new-{TXN}", True, False,
                 "a container kept by an unfinished recovery still exists", id="owned-parked-candidate"),
    pytest.param("docker-run", "shazzzbot", False, False,
                 "a recorded container slot is occupied; left unchanged", id="docker-run-name"),
    pytest.param("compose-image", "shazzzbot-shazzzbot-1", False, False,
                 "a recorded container slot is occupied; left unchanged", id="compose-hyphenated-name"),
    pytest.param("compose-image", "shazzzbot_shazzzbot_1", False, False,
                 "a recorded container slot is occupied; left unchanged", id="compose-underscored-name"),
    pytest.param("compose-image", "renamed-container", False, True,
                 "a recorded container slot is occupied; left unchanged", id="compose-labels"),
])
def test_retained_slots_refuse_parked_containers_and_slot_collisions(method, name, owned, labelled, reason):
    owner = "a" * 32
    project, slots = setup_journal.launch_slots("bot", method)
    labels = {"org.shazzzbot.install": owner if owned else "b" * 32}
    if labelled:
        labels.update({"com.docker.compose.project": project, "com.docker.compose.service": slots[0]})
    rows = [{"name": f"/{name}", "labels": labels}]
    before = deepcopy(rows)

    with pytest.raises(ValueError) as refused:
        setup_data_consumer.retained_slots_absent(rows, "bot", method, owner, project, slots)

    assert str(refused.value) == reason
    assert rows == before


def retained_relay_tree(app):
    files = {}
    for path in (app, *app.rglob("*")):
        info = path.stat()
        files[path] = (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid, info.st_nlink,
                       path.read_bytes() if path.is_file() else None)
    return files


@pytest.mark.parametrize(("fault", "reason"), [
    ("changed-generation", "relay data generation changed while reading its identity"),
    ("nested-mount", "relay identity is on a different mount"),
    ("hard-link", "invalid retained relay credential"),
    ("empty-file", "invalid retained relay credential"),
    ("credential-mount", "invalid retained relay credential"),
    ("exposed-key", "invalid retained relay credential"),
])
def test_retained_relay_refuses_changed_or_untrusted_store(env, monkeypatch, fault, reason):
    app = Path(env["SHAZZZBOT_APP_DIR"])
    app.mkdir(mode=0o700)
    data = app / "data"
    data.mkdir(mode=0o700)
    credentials = data / "nested"
    seed_relay_files(env).rename(credentials)
    setup_files.write_safe(app / ".env", b"RELAY_DIR=/data/nested\n")
    (credentials / "cert.pem").chmod(0o644)
    key = credentials / "key.pem"
    key.chmod(0o600)
    uid = os.geteuid()
    active = setup_data_consumer.selected(app, "a" * 32, uid)
    setup_data_consumer.verify_relay_files(app, active, uid)

    if fault == "changed-generation":
        previous = app / "previous-data"
        data.rename(previous)
        data.mkdir(mode=0o700)
        (previous / "nested").rename(credentials)
    elif fault == "hard-link":
        (credentials / "extra-key").hardlink_to(key)
    elif fault == "empty-file":
        key.write_bytes(b"")
    elif fault == "exposed-key":
        key.chmod(0o644)
    else:
        target = credentials if fault == "nested-mount" else key
        inode = target.stat().st_ino
        mount_id = setup_ledger._mount_id

        def other_mount(fd):
            return mount_id(fd) + int(os.fstat(fd).st_ino == inode)

        monkeypatch.setattr(setup_ledger, "_mount_id", other_mount)

    before = retained_relay_tree(app), calls(env)
    with pytest.raises(ValueError) as refused:
        setup_data_consumer.verify_relay_files(app, active, uid)

    assert str(refused.value) == reason
    assert (retained_relay_tree(app), calls(env)) == before


def test_a_late_candidate_returns_no_name_and_the_next_run_removes_it(env, installed_docker_run):
    root, before = installed_docker_run
    (root / "fail_at").write_text("create --name shazzzbot-new-*")
    assert _upgrade(env).returncode != 0
    late = f"shazzzbot-new-{TXN}"
    (root / f"stopped_{late}").touch()
    assert {k: v for k, v in _containers(root).items() if k != late} == before
    again = _upgrade(env)
    assert again.returncode == 0, again.stderr
    assert f"removed {late}, left by an earlier run" in again.stdout + again.stderr
    assert set(_containers(root)) == {"shazzzbot", "shazzzbot-proxy"}


@pytest.mark.parametrize("kind", ["prev", "new"])
def test_a_stopped_leftover_of_this_install_is_removed(env, installed_docker_run, kind):
    root, _ = installed_docker_run
    name = f"shazzzbot-{kind}-{TXN}"
    (root / f"stopped_{name}").touch()
    if kind == "prev":
        refused = _upgrade(env)
        assert refused.returncode != 0 and "original kept by an unfinished recovery" in refused.stderr
        identifier = _containers(root)[name]
        record = Path(env["SHAZZZBOT_BACKUP_DIR"]) / f"commit.{TXN}"
        record.write_text(f"txn {TXN}\n{identifier}\n")
    result = _upgrade(env)
    assert result.returncode == 0, result.stderr
    assert f"removed {name}, left by an earlier run" in result.stdout + result.stderr
    assert set(_containers(root)) == {"shazzzbot", "shazzzbot-proxy"}


@pytest.mark.parametrize(("state", "reason"), [
    ("foreign", "not owned by this install"),
    ("running", "is running; left unchanged"),
    ("data-writer", "data operation refused"),
])
def test_a_foreign_or_running_leftover_stops_the_upgrade_unchanged(env, installed_docker_run, state, reason):
    root, before = installed_docker_run
    name = f"shazzzbot-prev-{TXN}"
    (root / (f"stopped_{name}" if state == "foreign" else f"run_{name}")).touch()
    if state == "foreign":
        (root / f"owner_{name}").write_text("someone-else\n")
    elif state == "running":
        identifier = hashlib.sha256(name.encode()).hexdigest()
        (root / f"runtime_{identifier}").write_text('{"mounts":[],"env":[]}')
    app = Path(env["SHAZZZBOT_APP_DIR"])
    data = app / "data/state.json"
    data.write_bytes(b"original bytes")
    result = _upgrade(env)
    assert result.returncode != 0 and reason in result.stderr, result.stderr
    assert name in _containers(root)
    assert {k: v for k, v in _containers(root).items() if k != name} == before
    assert data.read_bytes() == b"original bytes" and not list(app.glob("data.*"))


def test_a_failed_discard_keeps_the_committed_recovery_pending_until_the_next_run(env, installed_docker_run):
    root, _ = installed_docker_run
    backups = Path(env["SHAZZZBOT_BACKUP_DIR"])
    app = Path(env["SHAZZZBOT_APP_DIR"])
    (root / "fail_at").write_text("rm *")
    result = _upgrade(env)
    assert result.returncode != 0 and "the next setup run removes it" in result.stderr, result.stderr
    assert any("-prev-" in name for name in _containers(root))
    pointer = (app / ".setup-data").read_bytes()
    assert (backups / "pending").is_file()
    again = run(env, *UPGRADE)
    assert again.returncode == 0, again.stderr
    assert not any("-prev-" in name for name in _containers(root))
    assert not (backups / "pending").exists() and (app / ".setup-data").read_bytes() == pointer


def _stateless(env, method="docker-run"):
    initial = bot(env, method, "--unattended", stdin="")
    assert initial.returncode == 0, initial.stderr
    root = Path(env["STUB_ROOT"])
    (Path(env["SHAZZZBOT_APP_DIR"]) / ".setup-state").unlink()
    return root, _containers(root)


def _mutations(log):
    verbs = {"create", "down", "kill", "pause", "rename", "restart", "rm", "run", "start", "stop", "unpause", "up"}
    compose_options = {"--project-directory", "--env-file", "-p", "--project-name", "-f", "--file"}
    mutations = []
    for line in log.splitlines():
        words = line.split()
        if words and words[0] in {"container", "compose"}:
            frontend, *words = words
            if frontend == "compose":
                while words and words[0] in compose_options:
                    words = words[2:]
        if words and words[0] in verbs:
            mutations.append(line)
    return mutations


@pytest.mark.parametrize(("method", "remnant"), [
    ("docker-run", "stopped bot"), ("docker-run", "proxy only"), ("bot-only", "stopped bot"),
])
def test_a_container_without_deployment_state_stops_setup_unchanged(env, method, remnant):
    root, before = _stateless(env, method)
    if remnant == "proxy only":
        (root / "run_shazzzbot").unlink()
        (root / "ids" / before.pop("shazzzbot")).unlink()
    else:
        (root / "run_shazzzbot").rename(root / "stopped_shazzzbot")
    mark = len(calls(env))
    result = bot(env, method, "--action", "repair", "--unattended", stdin="")
    name = "shazzzbot" if remnant == "stopped bot" else "shazzzbot-proxy"
    assert result.returncode != 0
    assert f"Cannot replace {name} without .setup-state" in result.stderr
    assert _containers(root) == before
    assert not _mutations(calls(env)[mark:])


def test_a_dry_run_without_deployment_state_reports_the_occupant(env):
    root, before = _stateless(env)
    result = bot(env, "docker-run", "--action", "repair", "--dry-run", "--unattended", stdin="")
    assert result.returncode != 0 and "Cannot replace shazzzbot without .setup-state" in result.stderr
    assert _containers(root) == before


def test_a_failed_container_lookup_without_deployment_state_stops_setup(env):
    root, before = _stateless(env)
    (root / "fail_at").write_text("ps -a --no-trunc --filter name=^/shazzzbot$ *\n")
    result = bot(env, "docker-run", "--action", "repair", "--unattended", stdin="")
    assert result.returncode != 0 and "Cannot verify that shazzzbot is absent" in result.stderr
    assert _containers(root) == before


def test_a_relay_container_without_deployment_state_stops_setup_unchanged(env):
    seed_relay_files(env)
    root = Path(env["STUB_ROOT"])
    (root / "logs").write_text(RELAY_LOG)
    relay = ("--role", "relay", "--method", "docker-run", "--relay-allow", "example.com")
    assert run(env, *relay, stdin=RELAY_ANSWERS).returncode == 0
    (Path(env["SHAZZZBOT_APP_DIR"]) / ".setup-state").unlink()
    before, mark = _containers(root), len(calls(env))
    result = run(env, *relay, "--action", "repair", "--unattended")
    assert result.returncode != 0 and "Cannot replace shazzzbot-relay without .setup-state" in result.stderr
    assert _containers(root) == before and not _mutations(calls(env)[mark:])
