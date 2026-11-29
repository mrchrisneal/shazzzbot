import errno
import fcntl
import json
import logging
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests import setup_data_support as support
from tools import setup_data as data
from tools import setup_files, setup_manage

layout = support.layout
mounts = support.mounts


def test_data_dispatch_reports_resolved_active_and_planned_paths(layout, mounts, capsys):
    app = str(layout.app)
    alias = mounts.root / "user/appdata/app"
    pool = mounts.root / "cache/appdata/app"
    alias.mkdir()
    pool.mkdir()
    mounts.attributes[alias] = b"cache"
    roots = (layout.app, layout.backup, mounts.root)
    before = support.data_tree(*roots)
    setup_manage.manage(["data-resolve", str(alias)])
    assert capsys.readouterr().out == str(pool) + "\n"
    setup_manage.manage(["data-intent", str(layout.folder)])
    assert capsys.readouterr().out == "0\n"
    setup_manage.manage(["data-active", app, support.OWNER, str(layout.data), "10001"])
    active = json.loads(capsys.readouterr().out)
    info = layout.data.stat()
    assert active == {"name": "data", "outer": [info.st_dev, info.st_ino], "data": [info.st_dev, info.st_ino]}

    setup_manage.manage(["data-preflight", *map(str, layout.args), "10001"])
    checked = json.loads(capsys.readouterr().out)
    assert checked["generation"] == active
    assert checked["binds"] == {"/data": str(layout.data), "/config/config.toml": str(layout.cfg)}
    assert "nested/beat" in checked["omit"]
    estimate = checked["estimate"]
    assert estimate["required_bytes"] == estimate["copy_bytes"] + max(data.HEADROOM, (estimate["copy_bytes"] + 9) // 10)
    assert support.data_tree(*roots) == before


def _lock_boundary(layout, monkeypatch):
    lock = layout.backup / "installer.lock"
    setup_files.write_safe(lock, b"")
    monkeypatch.setenv("SHAZZZBOT_LOCK_FILE", str(lock))
    fstat = os.fstat
    flock = Mock()

    def inherited(fd):
        return lock.stat() if fd == 9 and not flock.called else fstat(fd)

    monkeypatch.setattr(data, "os", SimpleNamespace(**(vars(os) | {"fstat": inherited})))
    monkeypatch.setattr(data, "fcntl", SimpleNamespace(flock=flock, LOCK_EX=fcntl.LOCK_EX, LOCK_NB=fcntl.LOCK_NB))
    return flock


def test_data_clone_verify_and_cleanup_dispatch_preserve_original(layout, monkeypatch, capsys):
    original = layout.data / "state"
    original.write_bytes(b"original")
    data.begin(layout.folder, *layout.args)
    support.stop(layout)
    flock = _lock_boundary(layout, monkeypatch)
    folder = str(layout.folder)
    before = support.data_tree(layout.data)

    setup_manage.manage(["data-intent", folder])
    assert capsys.readouterr().out == "1\n"
    setup_manage.manage(["data-clone", folder])
    clone = json.loads(capsys.readouterr().out)
    assert clone["name"] == layout.dst.name
    assert (layout.dst / "data/state").read_bytes() == b"original"
    flock.assert_called_once_with(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
    setup_manage.manage(["data-verify", folder])
    assert json.loads(capsys.readouterr().out) == clone
    setup_manage.manage(["data-cleanup", folder])
    assert capsys.readouterr().out == ""
    assert not layout.dst.exists()
    assert data._load(layout.folder)[1]["phase"] == "cleaned"
    assert support.data_tree(layout.data) == before


def test_data_clone_lock_failure_does_not_stage_a_copy(layout, monkeypatch, capsys):
    flock = _lock_boundary(layout, monkeypatch)
    flock.side_effect = BlockingIOError(errno.EWOULDBLOCK, "busy")
    before = support.data_tree(layout.app, layout.backup)
    with pytest.raises(ValueError) as caught:
        setup_manage.manage(["data-clone", str(layout.folder)])
    assert str(caught.value) == "data clone requires the inherited installer lock"
    assert capsys.readouterr().out == ""
    assert support.data_tree(layout.app, layout.backup) == before


def test_data_dispatch_unknown_operation_refuses_after_configuring_debug(monkeypatch, tmp_path, capsys):
    basic_config = Mock()
    monkeypatch.setenv("SHAZZZBOT_SETUP_DEBUG", "1")
    monkeypatch.setattr(data, "logging", SimpleNamespace(basicConfig=basic_config, DEBUG=logging.DEBUG))
    before = support.data_tree(tmp_path)
    with pytest.raises(ValueError) as caught:
        data.manage("data-unknown", tmp_path, [])
    assert str(caught.value) == "unknown data installer operation"
    basic_config.assert_called_once_with(level=logging.DEBUG, format="%(levelname)s: %(message)s")
    assert capsys.readouterr().out == ""
    assert support.data_tree(tmp_path) == before
