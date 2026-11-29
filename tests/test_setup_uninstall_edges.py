import errno
import hashlib
import json
import os
from types import SimpleNamespace

import pytest

from shazzzbot.helper import formats
from tests.test_setup_uninstall import ID, ledger_install
from tools import setup_ledger, setup_manage, setup_schedule


def test_record_refuses_unknown_states_and_non_directories(tmp_path):
    ledger = tmp_path / setup_ledger.NAME
    (tmp_path / "file").write_text("x")
    with pytest.raises(ValueError, match="created or existed"):
        setup_ledger.record(ledger, ID, str(tmp_path), "maybe")
    with pytest.raises(ValueError, match="must be directories"):
        setup_ledger.record(ledger, ID, str(tmp_path / "file"), "created")
    assert not ledger.exists()


def test_a_tampered_ledger_item_is_refused(tmp_path):
    app, _, ledger = ledger_install(tmp_path)
    value = json.loads(ledger.read_text())
    value["items"][0]["created"] = "yes"
    ledger.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="invalid install ledger item"):
        setup_ledger.remove(ledger, ID, [("tree", str(app / "data"))])
    assert (app / "data" / "deep" / "f").exists()


def test_without_a_ledger_nothing_is_owned_or_removed(tmp_path):
    ledger = tmp_path / setup_ledger.NAME
    (tmp_path / "app").mkdir()
    assert not setup_ledger.created(ledger, ID, str(tmp_path / "gone"))
    assert setup_ledger.remove(ledger, ID, [("tree", str(tmp_path / "app"))]) == [f"kept {tmp_path / 'app'}"]
    assert (tmp_path / "app").is_dir()


def test_unknown_removal_modes_are_refused_before_anything_is_deleted(tmp_path):
    app, _, ledger = ledger_install(tmp_path)
    with pytest.raises(ValueError, match="tree, dir, entry, or subtree"):
        setup_ledger.remove(ledger, ID, [("tree", str(app / "data")), ("all", str(app))])
    assert (app / "data" / "deep" / "f").exists()


def test_a_directory_that_existed_before_setup_is_kept(tmp_path):
    _, _, ledger = ledger_install(tmp_path)
    found = tmp_path / "found"
    found.mkdir()
    setup_ledger.record(ledger, ID, str(found), "existed")
    assert setup_ledger.remove(ledger, ID, [("tree", str(found)), ("dir", str(found))]) == [
        f"kept {found}", f"kept {found}"]


def test_dir_mode_drops_the_ledger_it_holds_even_when_an_earlier_target_removed_it(tmp_path):
    _, backups, ledger = ledger_install(tmp_path)
    assert setup_ledger.remove(ledger, ID, [("dir", str(backups))]) == [f"removed {backups}"]
    (tmp_path / "second").mkdir()
    _, backups2, ledger2 = ledger_install(tmp_path / "second")
    assert setup_ledger.remove(ledger2, ID, [("entry", str(ledger2)), ("dir", str(backups2))]) == [
        f"removed {ledger2}", f"removed {backups2}"]


def test_a_target_swapped_during_removal_raises(tmp_path, monkeypatch):
    app, _, ledger = ledger_install(tmp_path)
    data = app / "data"

    def swap(fd, mount):
        data.rename(tmp_path / "moved")
        data.mkdir()
    monkeypatch.setattr(setup_ledger, "_clear", swap)
    with pytest.raises(ValueError, match="changed during removal"):
        setup_ledger.remove(ledger, ID, [("tree", str(data))])
    assert data.is_dir() and (tmp_path / "moved" / "deep" / "f").exists()


def test_a_swap_before_the_walk_clears_only_the_recorded_directory(tmp_path, monkeypatch):
    app, _, ledger = ledger_install(tmp_path)
    data = app / "data"
    clear = setup_ledger._clear

    def swap_then_walk(fd, mount):
        if not (tmp_path / "moved").exists():
            data.rename(tmp_path / "moved")
            data.mkdir()
            (data / "sentinel").write_text("someone else's")
        clear(fd, mount)
    monkeypatch.setattr(setup_ledger, "_clear", swap_then_walk)
    with pytest.raises(ValueError, match="changed during removal"):
        setup_ledger.remove(ledger, ID, [("tree", str(data))])
    assert (data / "sentinel").read_text() == "someone else's"
    assert list((tmp_path / "moved").iterdir()) == []


def test_an_unexpected_rmdir_error_is_raised_not_reported_as_nonempty(tmp_path, monkeypatch):
    app, _, ledger = ledger_install(tmp_path)

    def refuse(*args, **kwargs):
        raise PermissionError(errno.EACCES, "denied")
    monkeypatch.setattr(setup_ledger.os, "rmdir", refuse)
    with pytest.raises(PermissionError):
        setup_ledger.remove(ledger, ID, [("dir", str(app / "data"))])


def test_clear_refuses_a_child_on_another_mount_and_a_directory_swapped_after_stat(tmp_path, monkeypatch):
    app, _, ledger = ledger_install(tmp_path)
    real = setup_ledger._mount_id
    root = None

    def mount(fd):
        nonlocal root
        if root is None:
            root = real(fd)
            return root
        return root + 1
    monkeypatch.setattr(setup_ledger, "_mount_id", mount)
    with pytest.raises(ValueError, match="cross a mount"):
        setup_ledger.remove(ledger, ID, [("tree", str(app / "data"))])
    monkeypatch.setattr(setup_ledger, "_mount_id", real)
    stat = os.stat

    def stale(name, *args, **kwargs):
        info = stat(name, *args, **kwargs)
        if name == "deep":
            return os.stat_result((info.st_mode, info.st_ino + 1, *info[2:]))
        return info
    monkeypatch.setattr(setup_ledger.os, "stat", stale)
    with pytest.raises(ValueError, match="directory changed during removal"):
        setup_ledger.remove(ledger, ID, [("tree", str(app / "data"))])
    assert (app / "data" / "deep" / "f").exists()


def test_entries_and_clear_skip_names_that_vanish_mid_walk(tmp_path, monkeypatch):
    app, _, ledger = ledger_install(tmp_path)
    (app / "backups").mkdir()
    (app / "backups" / "b").write_text("x")
    listdir, stat, unlink = os.listdir, os.stat, os.unlink
    a_dir = stat(app)

    def ghosts(fd):
        return [*listdir(fd), "ghost-file", "ghost-dir"]

    def fake_stat(name, *args, **kwargs):
        if name == "ghost-file":
            raise FileNotFoundError(name)
        return a_dir if name == "ghost-dir" else stat(name, *args, **kwargs)

    def racing_unlink(name, *args, **kwargs):
        unlink(name, *args, **kwargs)
        raise FileNotFoundError(name)
    monkeypatch.setattr(setup_ledger.os, "listdir", ghosts)
    monkeypatch.setattr(setup_ledger.os, "stat", fake_stat)
    monkeypatch.setattr(setup_ledger.os, "unlink", racing_unlink)
    assert setup_ledger.remove(ledger, ID, [("tree", str(app / "data")), ("subtree", f"{app}/ghost-*")]) == [
        f"removed {app / 'data'}"]
    assert not (app / "data").exists()


def test_mount_id_fails_closed_when_the_kernel_omits_it(monkeypatch):
    monkeypatch.setattr(setup_ledger, "Path", lambda _: SimpleNamespace(read_text=lambda: "pos:\t0\nflags:\t0\n"))
    with pytest.raises(ValueError, match="cannot read a directory's mount"):
        setup_ledger._mount_id(0)


def managed_install(tmp_path):
    app, _, ledger = ledger_install(tmp_path)
    (app / "docker-proxy").mkdir()
    files = {"compose.yaml": b"services: {}\n", "docker-proxy/haproxy.cfg": b"global\n"}
    for name, data in files.items():
        (app / name).write_bytes(data)
    identity = {"files": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}}
    (app / ".setup-identity").write_text(json.dumps(formats.dump(identity, 2)))
    (app / ".setup-identity").chmod(0o600)
    return app, ledger


def test_remove_managed_deletes_only_unchanged_files_in_the_recorded_directory(tmp_path):
    app, ledger = managed_install(tmp_path)
    (app / "compose.yaml").write_text("edited by the owner\n")
    assert setup_manage.remove_managed(app, "bot", "compose-build", ledger, ID) == [
        f"kept {app / 'compose.yaml'}", f"removed {app / 'docker-proxy/haproxy.cfg'}"]
    assert (app / "compose.yaml").exists() and not (app / "docker-proxy" / "haproxy.cfg").exists()
    assert setup_manage.remove_managed(app, "bot", "compose-build", ledger, ID) == [f"kept {app / 'compose.yaml'}"]


def test_remove_managed_keeps_everything_in_an_unrecorded_directory(tmp_path):
    app, ledger = managed_install(tmp_path)
    real = tmp_path / "real"
    app.rename(real)
    names = (".setup-identity", *setup_manage.managed_names("bot", "compose-build"))
    (app / "docker-proxy").mkdir(parents=True)
    for name in names:
        (app / name).write_bytes((real / name).read_bytes())
        (app / name).chmod((real / name).stat().st_mode & 0o777)
    before = {name: (real / name).read_bytes() for name in names}
    assert setup_manage.remove_managed(app, "bot", "compose-build", ledger, ID) == [
        f"kept {app / n}" for n in names[1:]]
    assert {name: (app / name).read_bytes() for name in names} == before
    assert {name: (real / name).read_bytes() for name in names} == before


def test_remove_managed_refuses_an_identity_without_a_file_table(tmp_path):
    app, ledger = managed_install(tmp_path)
    (app / ".setup-identity").write_text(json.dumps(formats.dump({"files": []}, 2)))
    with pytest.raises(TypeError, match="unsupported install identity"):
        setup_manage.remove_managed(app, "bot", "compose-build", ledger, ID)
    assert (app / "compose.yaml").exists()


def test_unschedule_refuses_anything_but_its_own_entry_in_the_plugin_schedule(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="User Scripts plugin directory"):
        setup_schedule.unschedule(tmp_path / "scripts" / "shazzzbot-helper")
    hook = tmp_path / "user.scripts" / "scripts" / "shazzzbot-helper"
    hook.parent.mkdir(parents=True)
    schedule = tmp_path / "user.scripts" / "schedule.json"
    assert not setup_schedule.unschedule(hook)
    schedule.write_text("[]")
    with pytest.raises(TypeError, match="invalid User Scripts schedule"):
        setup_schedule.unschedule(hook)
    original = json.dumps({"shazzzbot-helper": {"frequency": "boot", "script": str(hook / "script")}})
    schedule.write_text(original)
    monkeypatch.setattr(setup_schedule.time, "strftime", lambda *_: "20261122T1200Z")
    (schedule.parent / "schedule.json.bak-20261122T1200Z").write_text("earlier")
    with pytest.raises(FileExistsError, match="retry in a minute"):
        setup_schedule.unschedule(hook)
    (schedule.parent / "schedule.json.bak-20261122T1200Z").unlink()
    read_at = setup_schedule.read_at
    reads = []

    newer = json.dumps({"other": {"frequency": "daily", "script": "/x"}, **json.loads(original)})

    def racing(fd, name, *args, **kwargs):
        reads.append(name)
        if name == "schedule.json" and reads.count(name) == 2:
            schedule.write_text(newer)
        return read_at(fd, name, *args, **kwargs)
    monkeypatch.setattr(setup_schedule, "read_at", racing)
    with pytest.raises(ValueError, match="changed during uninstall"):
        setup_schedule.unschedule(hook)
    assert schedule.read_text() == newer
    assert (schedule.parent / "schedule.json.bak-20261122T1200Z").read_text() == original


@pytest.mark.parametrize(("case", "error", "reason"), [
    ("missing", None, ""),
    ("owned", None, ""),
    ("non-object", TypeError, "invalid User Scripts schedule"),
    ("legacy-collision", ValueError, "User Scripts schedule name belongs to another script"),
    ("native-collision", ValueError, "User Scripts schedule name belongs to another script"),
])
def test_schedule_ownership_probe_preserves_the_schedule(tmp_path, case, error, reason):
    helper = tmp_path / "user.scripts" / "scripts" / "shazzzbot-helper"
    helper.mkdir(parents=True)
    schedule = helper.parent.parent / "schedule.json"
    script = str(helper / "script")
    if case == "missing":
        setup_schedule.owned(helper)
        assert sorted(path.name for path in schedule.parent.iterdir()) == ["scripts"]
        return
    rows = {script: {"script": script, "frequency": "daily"}}
    if case.endswith("collision"):
        key = "shazzzbot-helper" if case == "legacy-collision" else script
        rows[key] = {"script": str(helper.parent / "other" / "script"), "frequency": "boot"}
    before = json.dumps([] if case == "non-object" else rows).encode()
    schedule.write_bytes(before)
    if error is None:
        assert setup_schedule.owned(helper) is None
    else:
        with pytest.raises(error, match=f"^{reason}$"):
            setup_schedule.owned(helper)
    assert schedule.read_bytes() == before
    assert sorted(path.name for path in schedule.parent.iterdir()) == ["schedule.json", "scripts"]


@pytest.mark.parametrize(("line", "error"), [
    ("[]", "invalid Docker inspection"), ('{"name": "/x", "mounts": {}}', "invalid Docker inspection"),
    ('{"name": "/x", "mounts": ["/data"]}', "invalid Docker mount")])
def test_occupants_refuse_malformed_docker_inspection(tmp_path, monkeypatch, line, error):
    from tools import setup_detect

    monkeypatch.setattr(setup_detect, "_inspect_all", lambda: line)
    with pytest.raises(TypeError, match=error):
        setup_detect.occupants(ID, [str(tmp_path)])


def test_remove_managed_cli_prints_each_outcome(tmp_path, capsys):
    app, ledger = managed_install(tmp_path)
    setup_manage.manage(["remove-managed", str(app), "bot", "compose-build", str(ledger), ID])
    assert capsys.readouterr().out == f"removed {app}/compose.yaml\nremoved {app}/docker-proxy/haproxy.cfg\n"
