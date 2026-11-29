import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.setup_shkit import bot, calls, env, installed_docker_run, run, runtime_metadata, seed_app
from tests.test_setup_data import make_data_generation, write_selection
from tests.test_setup_helper_install import bundle, install
from tests.test_setup_helper_install import run as helper_run
from tools import setup_detect, setup_ledger, setup_manage
from tools.setup_data_consumer import selected
from tools.setup_schedule import unschedule

__all__ = ["env", "install", "installed_docker_run"]
ID = "i" * 32


def tree(*roots):
    return {path: path.read_bytes() if path.is_file() else None
            for root in roots for path in sorted(root.rglob("*"))}


def installed(env, method="docker-run"):
    result = bot(env, method)
    assert result.returncode == 0, result.stdout[-1500:] + result.stderr[-1500:]
    return Path(env["SHAZZZBOT_APP_DIR"]), Path(env["SHAZZZBOT_BACKUP_DIR"]), Path(env["STUB_ROOT"])


def test_dry_run_prints_the_plan_and_changes_nothing(env):
    app, backups, root = installed(env)
    before, logged = tree(app, backups), calls(env)
    result = run(env, "--uninstall", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert "uninstall plan" in result.stdout and "dry run: nothing changed" in result.stdout
    assert tree(app, backups) == before and (root / "run_shazzzbot").exists()
    assert " rm " not in calls(env)[len(logged):]


def test_managed_data_is_listed_kept_by_default_and_removed_only_with_typed_confirmation(env, installed_docker_run):
    root, _ = installed_docker_run
    app = Path(env["SHAZZZBOT_APP_DIR"])
    backup = Path(env["SHAZZZBOT_BACKUP_DIR"])
    backup.mkdir(mode=0o700)
    owner = (root / "owner").read_text().strip()
    prior = selected(app, owner, os.geteuid())
    active = make_data_generation(app, "data.20000101-000000.123456789abc", os.geteuid())
    write_selection(app, active, prior, owner)
    target = app / active.name
    payload = target / "data/state.json"
    payload.write_bytes(b"keep until confirmed")
    unknown = app / "data.manual-save"
    unknown.mkdir()
    (unknown / "outside").write_bytes(b"unowned data")
    ledger = backup / setup_ledger.NAME
    for owned in (app, backup, app / "data", target):
        setup_ledger.record(ledger, owner, str(owned), "created")
    before = tree(app, backup)
    dry = run(env, "--uninstall", "--dry-run")
    assert dry.returncode == 0, dry.stderr
    assert f"{target} (created)" in dry.stdout and f"{unknown} (kept)" in dry.stdout
    assert tree(app, backup) == before and (root / "run_shazzzbot").exists()
    kept = run(env, "--uninstall", "--yes")
    assert kept.returncode == 0, kept.stderr
    assert payload.read_bytes() == b"keep until confirmed" and (app / ".setup-data").is_file()
    denied = run(env, "--uninstall", "--remove-data", stdin="y\nwrong\n")
    assert denied.returncode != 0 and "typed path did not match" in denied.stderr
    assert payload.read_bytes() == b"keep until confirmed"
    removed = run(env, "--uninstall", "--remove-data", stdin=f"y\n{app}\n")
    assert removed.returncode == 0, removed.stderr
    assert not target.exists() and not (app / ".setup-data").exists()
    assert (unknown / "outside").read_bytes() == b"unowned data"


@pytest.mark.parametrize(("method", "role", "managed", "action", "drop_yaml"), [
    ("docker-run", "bot", False, "repair", False),
    ("bot-only", "bot", True, "reinstall", False),
    ("compose-image", "bot", False, "reinstall", False),
    ("compose-image", "bot", False, "reinstall", True),
    ("compose-build", "bot", True, "repair", False),
    ("docker-run", "relay", False, "repair", False),
])
def test_reinstall_after_uninstall_keeps_and_reuses_recorded_data(env, monkeypatch, method, role, managed, action,
                                                                    drop_yaml):
    ref = "a" * 40 if method == "compose-build" else "v1.0.0"
    root, _ = seed_app(env, monkeypatch, method, role, ref)
    app, backup = (Path(env[key]) for key in ("SHAZZZBOT_APP_DIR", "SHAZZZBOT_BACKUP_DIR"))
    identity = app / ".setup-identity"
    owner = json.loads(identity.read_bytes())["install_id"]
    uid = 10001 if role == "relay" else os.geteuid()
    retained = selected(app, owner, uid)
    backup.mkdir(mode=0o700)
    owned = [app, backup, app / "data"]
    if managed:
        prior = retained
        retained = make_data_generation(app, "data.20000101-000000.123456789abc", uid)
        write_selection(app, retained, prior, owner)
        owned.append(app / retained.name)
        with monkeypatch.context() as patch:
            patch.setenv("SHAZZZBOT_MACHINE_ID", env["SHAZZZBOT_MACHINE_ID"])
            patch.setenv("SHAZZZBOT_INSTALL_ID", owner)
            identity.write_bytes(setup_manage.identity(app, role, method, ref))
    for path in owned:
        setup_ledger.record(backup / setup_ledger.NAME, owner, str(path), "created")
    store = retained.path(app)
    payload = store / "saved"
    payload.write_bytes(b"retained data")
    saved = {path.name: path.read_bytes() for path in store.iterdir()}
    config = (app / "config.toml").read_bytes() if role == "bot" else None

    if drop_yaml:
        (app / "compose.yaml").unlink()
    result = run(env, "--uninstall", "--role", role, "--yes")
    assert result.returncode == 0, result.stderr
    assert not list((root / "ids").iterdir())
    assert not (app / "compose.yaml").exists()
    flags = ("--role", role, "--unattended", "--no-helper")
    result = run(env, "--action", action, *flags)
    assert result.returncode == 0, result.stderr
    active = selected(app, owner, uid, proof=True)
    assert active != retained and json.loads(identity.read_bytes())["install_id"] == owner
    assert json.loads((app / ".setup-data").read_bytes())["prior"]["name"] == retained.name
    assert {path.name: path.read_bytes() for path in store.iterdir()} == saved
    assert {name: (active.path(app) / name).read_bytes() for name in saved} == saved
    if config is not None:
        assert (app / "config.toml").read_bytes() == config
    trace = calls(env)
    rerun = run(env, "--upgrade", *flags)
    assert rerun.returncode == 0 and "nothing to change" in rerun.stdout, rerun.stderr
    assert selected(app, owner, uid) == active
    assert not any(line.startswith(("stop ", "rm ", "create ", "start ", "rename "))
                   for line in calls(env)[len(trace):].splitlines())


@pytest.mark.parametrize("method", ["docker-run", "compose-build"])
def test_uninstall_removes_services_and_setup_files_and_keeps_data(env, method):
    app, backups, root = installed(env, method)
    kept = {path: data for path, data in tree(app, backups).items()
            if path.name in {".env", "config.toml"} or app / "data" in path.parents or path.parent == backups}
    result = run(env, "--uninstall", "--yes")
    assert result.returncode == 0, result.stderr
    assert not list(root.glob("run_*")) and not (root / "net").exists()
    assert not any((app / name).exists() for name in ("compose.yaml", "docker-proxy"))
    assert (app / ".setup-state").is_file() and (app / ".setup-identity").is_file()
    assert {path: data for path, data in tree(app, backups).items() if path in kept} == kept
    assert (backups / setup_ledger.NAME).is_file() and "left in place: data" in result.stdout
    if method == "compose-build":
        assert sorted((root / "removed-images").read_text().split()) == sorted(runtime_metadata(env).values())
    result = run(env, "--uninstall", "--remove-data", stdin=f"y\n{app}\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not app.exists() and not backups.exists()


def test_a_changed_setup_file_is_kept_and_reported(env):
    app, _, _ = installed(env, "compose-build")
    (app / "compose.yaml").write_text("# edited by hand\n")
    result = run(env, "--uninstall", "--yes")
    assert result.returncode == 0, result.stderr
    assert (app / "compose.yaml").read_text() == "# edited by hand\n"
    assert f"left in place: {app}/compose.yaml was not created by setup, or changed" in result.stdout


def test_uninstall_refuses_while_another_install_uses_its_paths(env):
    app, backups, root = installed(env)
    before = tree(app, backups)
    (root / "owner").write_text("another-install\n")
    result = run(env, "--uninstall", "--yes")
    assert result.returncode != 0 and "containers of another install use these paths" in result.stderr
    assert (root / "run_shazzzbot").exists() and tree(app, backups) == before


@pytest.mark.parametrize("option", [["--keep", "3"], ["--set-icon"], ["--branch", "x"], ["--upgrade"]])
def test_uninstall_rejects_install_options(env, option):
    result = run(env, "--uninstall", *option)
    assert result.returncode == 2 and "not " + option[0] in result.stderr


def test_remove_data_needs_the_typed_install_path(env):
    app, backups, _ = installed(env)
    refused = run(env, "--uninstall", "--remove-data", "--yes")
    assert refused.returncode == 2 and "typed confirmation" in refused.stderr
    before = tree(app, backups)
    wrong = run(env, "--uninstall", "--remove-data", stdin="y\n/elsewhere\n")
    assert wrong.returncode != 0 and tree(app, backups) == before
    result = run(env, "--uninstall", "--remove-data", stdin=f"y\n{app}\n")
    assert result.returncode == 0, result.stderr
    assert not app.exists() and not backups.exists()


def test_remove_data_keeps_a_directory_that_existed_before_setup(env):
    app = Path(env["SHAZZZBOT_APP_DIR"])
    app.mkdir(mode=0o700)
    (app / "notes.txt").write_text("mine\n")
    installed(env)
    result = run(env, "--uninstall", "--remove-data", stdin=f"y\n{app}\n")
    assert result.returncode == 0, result.stderr
    assert sorted(path.name for path in app.iterdir()) == ["notes.txt"]
    assert f"{app} was not created by setup" in result.stdout


@pytest.mark.transition("install-ledger", "absent", 1, "forward")
@pytest.mark.transition("install-ledger", "absent", 1, "refusal")
def test_ledger_first_record_wins_and_a_replaced_directory_is_not_owned(tmp_path):
    ledger, target = tmp_path / "b" / setup_ledger.NAME, tmp_path / "app"
    ledger.parent.mkdir()
    target.mkdir()
    assert setup_ledger.record(ledger, ID, str(target), "created")
    assert not setup_ledger.record(ledger, ID, str(target), "existed")
    assert setup_ledger.created(ledger, ID, str(target))
    assert ledger.stat().st_mode & 0o777 == 0o600
    target.rename(tmp_path / "moved")
    target.mkdir()
    assert not setup_ledger.created(ledger, ID, str(target))
    with pytest.raises(ValueError, match="another installation"):
        setup_ledger.created(ledger, "j" * 32, str(target))
    for bad in ("/", "relative", str(tmp_path) + "/x/../app", str(tmp_path) + "/app/"):
        with pytest.raises(ValueError, match="canonical"):
            setup_ledger.record(ledger, ID, bad, "created")


def test_unschedule_drops_only_this_hook_after_a_backup_beside_it(tmp_path):
    scripts = tmp_path / "user.scripts" / "scripts"
    hook = scripts / "shazzzbot-helper"
    scripts.mkdir(parents=True)
    schedule = tmp_path / "user.scripts" / "schedule.json"
    original = json.dumps({"other": {"frequency": "daily", "script": "/x"},
                           "shazzzbot-helper": {"frequency": "boot", "script": str(hook / "script")}}).encode()
    schedule.write_bytes(original)
    assert unschedule(hook)
    assert json.loads(schedule.read_bytes()) == {"other": {"frequency": "daily", "script": "/x"}}
    [backup] = schedule.parent.glob("schedule.json.bak-*")
    assert backup.read_bytes() == original
    assert not unschedule(hook)
    native = {"other": {"frequency": "daily", "script": "/x"}, str(hook / "script"): {
        "script": str(hook / "script"), "frequency": "boot", "id": "scheduleshazzzbot-helper", "custom": ""}}
    schedule.write_text(json.dumps(native))
    os.remove(backup)
    assert unschedule(hook)
    assert json.loads(schedule.read_bytes()) == {"other": {"frequency": "daily", "script": "/x"}}
    [backup] = schedule.parent.glob("schedule.json.bak-*")
    foreign =json.dumps({"shazzzbot-helper": {"frequency": "boot", "script": "/elsewhere/script"}}).encode()
    schedule.write_bytes(foreign)
    os.remove(backup)
    with pytest.raises(ValueError, match="another script"):
        unschedule(hook)
    assert schedule.read_bytes() == foreign and not list(schedule.parent.glob("schedule.json.bak-*"))


def test_helper_only_uninstall_keeps_settings_then_removes_them_on_the_typed_path(install):
    source, home, hook, _, docker, env = install
    assert helper_run(install, bundle(install, "bundle")).returncode == 0
    schedule = hook.parent.parent / "schedule.json"
    other = {"frequency": "daily", "script": "/x"}
    schedule.write_text(json.dumps({"other": other,
                                    "shazzzbot-helper": {"frequency": "boot", "script": str(hook / "script")}}))

    def uninstall(*args, stdin=""):
        return subprocess.run(["bash", str(source / "setup.sh"), "--uninstall", "--helper-only", *args], env=env,
                              input=stdin, text=True, capture_output=True, timeout=90, check=False)

    draft = home / f"config.draft.{'a' * 16}.json"
    draft.write_text("{}")
    draft.chmod(0o600)
    result = uninstall("--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not hook.exists() and json.loads(schedule.read_text()) == {"other": other}
    assert len(list(schedule.parent.glob("schedule.json.bak-*"))) == 1
    names = {path.name for path in home.iterdir()}
    assert {"config.json", draft.name, "api.key", ".identity.json", setup_ledger.NAME} <= names
    assert not names & {"helper.pyz", "policy.json", "shazzzbot-helper-unraid.py", "helper-unraid.json"}
    assert not docker.exists()
    result = uninstall("--remove-data", stdin=f"y\n{home}\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not home.exists()


def test_occupants_are_other_containers_on_a_root_or_under_it_or_another_install_above_it(monkeypatch, tmp_path):
    app = tmp_path / "app"
    mounts = {"mine": (ID, app), "child": (None, app / "data"), "above": (None, tmp_path),
              "other": ("j" * 32, tmp_path), "root": ("j" * 32, Path("/")), "apart": (None, tmp_path / "x")}
    lines = [json.dumps({"name": "/" + name, "labels": {"org.shazzzbot.install": label} if label else None,
                         "mounts": [{"Source": str(source)}, {"Source": "tmpfs"}]})
             for name, (label, source) in mounts.items()]
    monkeypatch.setattr(setup_detect, "_inspect_all", lambda: "\n".join(lines))
    assert setup_detect.occupants(ID, [str(app)]) == ["child", "other", "root"]


def test_occupants_match_unraid_share_aliases_and_ignore_unrelated_shares(monkeypatch):
    monkeypatch.setattr(setup_detect, "_install_path", str)
    mounts = {"krusader": "/mnt/user", "media": "/mnt/user/media", "alias": "/mnt/user/appdata/shazzzbot/data",
              "pool": "/mnt/cache/appdata/shazzzbot"}
    lines = [json.dumps({"name": "/" + name, "labels": None, "mounts": [{"Source": source}]})
             for name, source in mounts.items()]
    monkeypatch.setattr(setup_detect, "_inspect_all", lambda: "\n".join(lines))
    assert setup_detect.occupants(ID, ["/mnt/cache/appdata/shazzzbot"]) == ["alias", "pool"]


def ledger_install(tmp_path):
    app, backups = tmp_path / "app", tmp_path / "backups"
    ledger = backups / setup_ledger.NAME
    for directory in (app, backups, app / "data"):
        directory.mkdir(mode=0o700)
    for directory in (app, backups, app / "data"):
        setup_ledger.record(ledger, ID, str(directory), "created")
    (app / "data" / "deep").mkdir()
    (app / "data" / "deep" / "f").write_text("x")
    for name in ("config.toml", "config.toml.bak-1", "config.toml.bak-2", "keep.txt"):
        (app / name).write_text(name)
    return app, backups, ledger


def test_ledger_remove_deletes_through_the_recorded_directory_only(tmp_path):
    app, backups, ledger = ledger_install(tmp_path)
    targets = [("entry", f"{app}/config.toml.bak-*"), ("tree", str(app / "data")), ("tree", str(backups)),
               ("dir", str(app))]
    assert setup_ledger.remove(ledger, ID, targets) == [
        f"removed {app}/config.toml.bak-1", f"removed {app}/config.toml.bak-2", f"removed {app}/data",
        f"removed {backups}", f"nonempty {app}"]
    assert sorted(path.name for path in app.iterdir()) == ["config.toml", "keep.txt"]


def test_ledger_remove_keeps_a_directory_swapped_into_place(tmp_path):
    app, _, ledger = ledger_install(tmp_path)
    app.rename(tmp_path / "real")
    app.mkdir(mode=0o700)
    (app / "config.toml").write_text("someone else's")
    assert setup_ledger.remove(ledger, ID, [("entry", f"{app}/config.toml"), ("tree", str(app / "data"))]) == [
        f"kept {app}/config.toml", f"absent {app}/data"]
    assert (app / "config.toml").read_text() == "someone else's"


def test_ledger_remove_refuses_a_mount_inside_a_target(tmp_path, monkeypatch):
    app, _, ledger = ledger_install(tmp_path)
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(f"36 35 98:0 / {app}/data/deep\\040dir rw - ext4 /dev/x rw\n")
    monkeypatch.setattr(setup_ledger, "MOUNTINFO", mountinfo)
    assert setup_ledger.mounts_under([str(app)]) == [f"{app}/data/deep dir"]
    with pytest.raises(ValueError, match="mount"):
        setup_ledger.remove(ledger, ID, [("tree", str(app / "data"))])
    assert (app / "data" / "deep" / "f").exists()


def test_helper_uninstall_refuses_a_pending_recovery(install):
    source, home, hook, _, _, env = install
    assert helper_run(install, bundle(install, "bundle")).returncode == 0
    (home / "transactions" / "pending").write_text("x")
    result = subprocess.run(["bash", str(source / "setup.sh"), "--uninstall", "--helper-only", "--yes"], env=env,
                            text=True, capture_output=True, timeout=90, check=False)
    assert result.returncode != 0 and "needs recovery" in result.stderr
    assert (hook / "script").exists() and (home / "helper.pyz").exists()


def test_ledger_entries_delete_files_only_unless_subtree_and_never_leave_their_directory(tmp_path):
    app, _, ledger = ledger_install(tmp_path)
    (app / "helper.log.1").mkdir()
    (app / "helper.log.1" / "mine").write_text("x")
    (app / "backups").mkdir()
    (app / "backups" / "b").write_text("x")
    assert setup_ledger.remove(ledger, ID, [("entry", f"{app}/helper.log.1"), ("subtree", f"{app}/backups")]) == [
        f"kept {app}/helper.log.1", f"removed {app}/backups"]
    assert (app / "helper.log.1" / "mine").exists() and not (app / "backups").exists()
    for bad in ("..", "."):
        with pytest.raises(ValueError, match="inside its directory"):
            setup_ledger.remove(ledger, ID, [("subtree", f"{app}/data/{bad}")])
    assert (app / "data" / "deep" / "f").exists()


def test_a_backup_directory_holding_the_bot_directory_is_refused(env):
    app = Path(env["SHAZZZBOT_APP_DIR"])
    for backups in (app, app.parent):
        result = bot({**env, "SHAZZZBOT_BACKUP_DIR": str(backups) + "/"}, "docker-run")
        assert result.returncode != 0 and "must not hold the bot or helper directory" in result.stderr


def test_generation_pruning_refuses_a_mount_under_the_generation_root(tmp_path, monkeypatch):
    root = tmp_path / "generations"
    candidate = root / ("a" * 32)
    candidate.mkdir(parents=True)
    payload = candidate / "helper.pyz"
    payload.write_bytes(b"keep")
    ledger = tmp_path / setup_ledger.NAME
    assert setup_ledger.record(ledger, ID, str(candidate), "created")
    before = ledger.read_bytes()
    mounts = tmp_path / "mountinfo"
    mounts.write_text(f"123 1 0:0 / {candidate} rw - tmpfs none rw\n")
    monkeypatch.setattr(setup_ledger, "MOUNTINFO", mounts)
    with pytest.raises(ValueError, match=r"^a mount sits inside the helper generation root$"):
        setup_ledger.remove_generations(ledger, ID, root, set())
    assert payload.read_bytes() == b"keep" and ledger.read_bytes() == before
