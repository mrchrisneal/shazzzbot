import os
from contextlib import contextmanager
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from tests import setup_data_support as support
from tools import setup_data as data
from tools import setup_detect, setup_files, setup_ledger

layout = support.layout


@pytest.mark.parametrize(("content", "reason"), [
    (b"a", "data file shrank during copy"),
    (b"abc", "data file grew during copy"),
])
def test_copy_file_rejects_a_changed_source_length(tmp_path, content, reason):
    source = tmp_path / "state"
    source.write_bytes(b"ab")
    previous = source.stat()
    source.write_bytes(content)
    target = tmp_path / "clone"
    target.mkdir(mode=0o700)
    before = support.data_tree(source)
    with (
        setup_files.opened(source) as fd,
        setup_files.opened(target, directory=True) as destination,
        pytest.raises(ValueError) as caught,
    ):
        data._copy_file(fd, destination, source.name, previous)
    assert str(caught.value) == reason
    assert support.data_tree(source) == before
    assert (target / source.name).read_bytes() == content[:previous.st_size]


def test_new_clone_directory_refuses_an_unexpected_entry(layout, monkeypatch):
    mkdir = os.mkdir
    intruder = layout.dst / "foreign"

    def insert(path, mode=0o777, *, dir_fd=None):
        mkdir(path, mode, dir_fd=dir_fd)
        if path == layout.dst.name:
            intruder.write_bytes(b"keep")

    monkeypatch.setattr(os, "mkdir", insert)
    with (
        setup_files.opened(layout.app, directory=True) as fd,
        pytest.raises(ValueError) as caught,
        data._new_directory(fd, layout.dst.name),
    ):
        pytest.fail("accepted a nonempty clone directory")
    assert str(caught.value) == "new data clone directory is not empty and trusted"
    assert list(layout.dst.iterdir()) == [intruder]
    assert intruder.read_bytes() == b"keep"


@pytest.mark.parametrize(("fault", "reason"), [
    ("depth", "data store exceeds the directory depth limit"),
    ("owner", "untrusted data file owner or mode"),
    ("mode", "untrusted data file owner or mode"),
    ("blocks", "cannot determine app filesystem allocation size"),
])
def test_preflight_rejects_unsafe_tree_or_filesystem_metadata(layout, monkeypatch, fault, reason):
    if fault == "depth":
        path = layout.data
        for _ in range(129):
            path /= "d"
            path.mkdir(mode=0o700)
    elif fault == "blocks":
        monkeypatch.setattr(os, "fstatvfs", lambda _: SimpleNamespace(f_frsize=0))
    else:
        path = layout.data / "state"
        path.write_bytes(b"original")
        if fault == "owner":
            os.chown(path, 10002, -1)
        else:
            path.chmod(0o4600)
    before = support.data_tree(layout.app, layout.backup)
    with pytest.raises(ValueError) as caught:
        data.preflight(*layout.args)
    assert str(caught.value) == reason
    assert support.data_tree(layout.app, layout.backup) == before


@pytest.mark.parametrize(("fault", "reason"), [
    ("entry", "data entry changed while it was being read"),
    ("directory", "data directory changed while it was being read"),
])
def test_preflight_detects_replacement_during_traversal(layout, monkeypatch, fault, reason):
    path = layout.data / "state"
    path.write_bytes(b"original")
    saved = layout.app / "saved"
    directory_inode = layout.data.stat().st_ino
    stat = os.stat
    scandir = os.scandir
    injected = []

    def swap(name, *args, dir_fd=None, **kwargs):
        if name == path.name and dir_fd is not None and not injected and os.fstat(dir_fd).st_ino == directory_inode:
            path.rename(saved)
            path.write_bytes(b"replacement")
            injected.append(path)
        return stat(name, *args, dir_fd=dir_fd, **kwargs)

    @contextmanager
    def add_after_scan(fd):
        with scandir(fd) as entries:
            yield entries
        if fd == origin:
            late = layout.data / "late"
            late.write_bytes(b"late writer")
            info = layout.data.stat()
            os.utime(layout.data, ns=(info.st_atime_ns, info.st_mtime_ns + 10**9))
            injected.append(late)

    with setup_files.opened(layout.data, directory=True, uid=10001) as origin, monkeypatch.context() as patch:
        if fault == "entry":
            patch.setattr(os, "stat", swap)
        else:
            patch.setattr(data, "os", SimpleNamespace(**(vars(os) | {"scandir": add_after_scan})))
        with pytest.raises(ValueError) as caught:
            data._walk(origin, setup_ledger._mount_id(origin), 10001, 4096)
    assert str(caught.value) == reason
    assert len(injected) == 1
    assert (saved if fault == "entry" else path).read_bytes() == b"original"
    assert injected[0].read_bytes() == (b"replacement" if fault == "entry" else b"late writer")
    assert not layout.dst.exists()


def _replace_source(layout):
    layout.data.rename(layout.app / "saved-data")
    layout.data.mkdir(mode=0o700)
    os.chown(layout.data, 10001, -1)


@pytest.mark.parametrize("when", ["preflight", "intent"])
def test_begin_rejects_a_source_replaced_after_verification(layout, monkeypatch, when):
    if when == "preflight":
        def environment(identifier):
            assert identifier == support.APP_ID
            _replace_source(layout)
            return {}

        monkeypatch.setattr(setup_detect, "data_environment", environment)
    else:
        preflight = data.preflight

        def replace_after_preflight(*args):
            checked = preflight(*args)
            _replace_source(layout)
            return checked

        monkeypatch.setattr(data, "preflight", replace_after_preflight)
    original = layout.data / "state"
    original.write_bytes(b"original")
    backup = support.data_tree(layout.backup)
    with pytest.raises(ValueError) as caught:
        data.begin(layout.folder, *layout.args)
    assert str(caught.value) == ("data generation changed during preflight" if when == "preflight" else
                                 "data generation changed before its copy intent")
    assert (layout.app / "saved-data/state").read_bytes() == b"original"
    assert not list(layout.data.iterdir())
    assert not layout.dst.exists()
    assert support.data_tree(layout.backup) == backup


@pytest.mark.parametrize(("fault", "reason"), [
    ("app", "data installation directory changed identity"),
    ("source", "previous data generation changed before its copy"),
    ("already-started", "data clone has already started; recover it before retrying"),
])
def test_clone_refuses_replaced_or_already_staged_generations(layout, fault, reason):
    data.begin(layout.folder, *layout.args)
    support.stop(layout)
    if fault == "app":
        saved = layout.app.with_name("saved-app")
        layout.app.rename(saved)
        layout.app.mkdir(mode=0o700)
        (saved / "data").rename(layout.data)
    elif fault == "source":
        _replace_source(layout)
    else:
        data.clone(layout.folder)
    before = support.data_tree(layout.app, layout.backup)
    with pytest.raises(ValueError) as caught:
        data.clone(layout.folder)
    assert str(caught.value) == reason
    assert support.data_tree(layout.app, layout.backup) == before


@pytest.mark.parametrize(("fault", "reason"), [
    ("ledger", "cannot verify the data clone ownership record"),
    ("replaced", "data clone root changed before copying"),
])
def test_copy_stops_after_creating_an_unverified_clone_root(layout, monkeypatch, fault, reason):
    data.begin(layout.folder, *layout.args)
    support.stop(layout)
    original = layout.data / "state"
    original.write_bytes(b"original")
    before = support.data_tree(layout.data)
    parked = layout.dst.with_name("parked")
    ledger = layout.backup / setup_ledger.NAME
    record = setup_ledger.record
    created = setup_ledger.created
    if fault == "ledger":
        layout.dst.mkdir(mode=0o700)
        assert record(ledger, support.OWNER, str(layout.dst), "existed")
        layout.dst.rename(parked)
    else:
        def replace_after_check(*args):
            verified = created(*args)
            if verified:
                layout.dst.rename(parked)
                layout.dst.mkdir(mode=0o700)
                (layout.dst / "foreign").write_bytes(b"keep")
            return verified

        monkeypatch.setattr(setup_ledger, "created", replace_after_check)
    with pytest.raises(ValueError) as caught:
        data.clone(layout.folder)
    assert str(caught.value) == reason
    _, progress = data._load(layout.folder)
    assert progress["phase"] == "created" and progress["candidate"] is None
    assert support.data_tree(layout.data) == before
    if fault == "replaced":
        assert not list(parked.iterdir())
        assert list(layout.dst.iterdir()) == [layout.dst / "foreign"]
        assert (layout.dst / "foreign").read_bytes() == b"keep"
    else:
        assert not list(layout.dst.iterdir())


@pytest.mark.parametrize(("fault", "reason"), [
    ("retiring", "cannot roll back committed data retirement"),
    ("selection", "cannot remove a data generation before restoring the previous selection"),
    ("owner", "data clone cleanup target is untrusted"),
    ("replaced-before", "data clone cleanup identity changed"),
    ("replaced-after-open", "data clone cleanup identity changed"),
    ("ledger", "data clone could not be removed with its ownership record"),
])
def test_cleanup_refuses_unsafe_candidate_removal(layout, monkeypatch, fault, reason):
    previous = data.active(layout.app, support.OWNER, layout.data)
    data.begin(layout.folder, *layout.args)
    support.stop(layout)
    candidate = data.clone(layout.folder)
    _, progress = data._load(layout.folder)
    saved = layout.dst.with_name("saved")
    if fault == "retiring":
        data._progress_write(layout.folder, progress | {"retiring": True})
    elif fault == "selection":
        setup_files.write_safe(layout.app / data.POINTER, data._encoded({
            "format": 1, "install_id": support.OWNER, "active": asdict(candidate), "prior": asdict(previous),
        }))
    elif fault == "owner":
        os.chown(layout.dst, 10001, -1)
    elif fault == "replaced-before":
        layout.dst.rename(saved)
        layout.dst.mkdir(mode=0o700)
    elif fault == "ledger":
        (layout.backup / setup_ledger.NAME).unlink()
        data._progress_write(layout.folder, progress | {"phase": "cleaning"})
    stat = os.stat
    roots = (layout.app, layout.backup)
    snapshots = []

    def replace_before_stat(path, *args, **kwargs):
        if path == layout.dst.name and kwargs.get("dir_fd") is not None and not saved.exists():
            layout.dst.rename(saved)
            layout.dst.mkdir(mode=0o700)
            snapshots.append(support.data_tree(*roots))
        return stat(path, *args, **kwargs)

    before = support.data_tree(*roots)
    with monkeypatch.context() as patch:
        if fault == "replaced-after-open":
            patch.setattr(os, "stat", replace_before_stat)
        with pytest.raises(ValueError) as caught:
            data.cleanup(layout.folder)
    assert str(caught.value) == reason
    after = support.data_tree(*roots)
    if fault == "replaced-after-open":
        assert snapshots == [after]
        return
    if fault == "ledger":
        progress_path = data._progress_file(layout.folder)
        assert before.pop(progress_path)[1:] == after.pop(progress_path)[1:]
    assert after == before


@pytest.mark.parametrize("phase", ["created", "ready", "cleaning"])
def test_cleanup_resumes_only_when_progress_allows_an_absent_data_directory(layout, phase):
    data.begin(layout.folder, *layout.args)
    support.stop(layout)
    if phase == "created":
        _, progress = data._load(layout.folder)
        layout.dst.mkdir(mode=0o711)
        ledger = layout.backup / setup_ledger.NAME
        assert setup_ledger.record(ledger, support.OWNER, str(layout.dst), "created")
        info = layout.dst.stat()
        progress["outer"] = [info.st_dev, info.st_ino]
    else:
        data.clone(layout.folder)
        _, progress = data._load(layout.folder)
        (layout.dst / "data").rename(layout.app / "saved-copy")
    data._progress_write(layout.folder, progress | {"phase": phase})
    original = support.data_tree(layout.data)
    if phase == "ready":
        before = support.data_tree(layout.app, layout.backup)
        with pytest.raises(FileNotFoundError) as caught:
            data.cleanup(layout.folder)
        assert caught.value.filename == "data"
        assert support.data_tree(layout.app, layout.backup) == before
    else:
        data.cleanup(layout.folder)
        assert not layout.dst.exists()
        assert data._load(layout.folder)[1]["phase"] == "cleaned"
        entries = setup_ledger._items(layout.backup / setup_ledger.NAME, support.OWNER)
        assert str(layout.dst) not in {entry["path"] for entry in entries}
    assert support.data_tree(layout.data) == original
