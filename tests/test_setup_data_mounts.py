import errno
import os
from pathlib import Path

import pytest

from shazzzbot.helper import footprint
from tests import setup_data_support as support
from tools import setup_data as data
from tools import setup_files, setup_ledger

layout = support.layout
mounts = support.mounts


@pytest.mark.parametrize(
    ("fault", "reason"),
    [("invalid", "invalid mount information"), ("duplicate", "ambiguous Unraid appdata mount")],
)
def test_unraid_mount_reader_refuses_malformed_or_duplicate_rows(mounts, fault, reason):
    mounts.mountinfo.write_text(mounts.lines + ("broken\n" if fault == "invalid" else mounts.row("disk1", "xfs")))
    with pytest.raises(ValueError) as caught:
        data._unraid_mounts()
    assert str(caught.value) == reason


def test_array_ancestor_checks_the_mounted_disk_identity(mounts):
    disk = mounts.root / "disk1"
    assert not data.array_ancestor(mounts.root.parent)
    assert not data.array_ancestor(mounts.root / "cache" / "appdata")
    assert not data.array_ancestor(disk / "appdata" / "app")
    assert not data.array_ancestor(disk / "other")
    assert data.array_ancestor(disk)
    assert data.array_ancestor(disk / "appdata")
    mounts.mountinfo.write_text(mounts.row("disk1", "xfs", mode="ro"))
    with pytest.raises(ValueError) as missing:
        data.array_ancestor(disk)
    assert str(missing.value) == "array appdata disk is not mounted"
    mounts.mountinfo.write_text(mounts.row("disk1", "xfs", mounts.identifier + 1))
    with pytest.raises(ValueError) as changed:
        data.array_ancestor(disk)
    assert str(changed.value) == "array appdata mount changed"


@pytest.mark.parametrize("error", [errno.ENOENT, errno.ENODATA, errno.ENOTSUP, errno.EACCES])
def test_location_distinguishes_missing_attributes_from_read_errors(mounts, error):
    path = mounts.root / "user/appdata/app"
    mounts.attributes[path] = error
    if error == errno.EACCES:
        with pytest.raises(OSError) as caught:
            data._locations(path)
        assert caught.value.errno == error
    else:
        assert data._locations(path) == set()


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("shape", "app home must be /mnt/<pool>/appdata/<name>"),
        ("changed-mount", "the Unraid appdata share mount changed"),
        ("entry-file", "the appdata share entry is not a directory"),
        ("foreign-pool", "appdata location does not identify a mounted real pool"),
        ("two-stores", data.SPANS_POOLS),
        ("no-real-store", "cannot verify the real appdata directory"),
        ("ambiguous-user0", "appdata pool is ambiguous; pass --dir /mnt/<pool>/appdata/<name>"),
    ],
)
def test_share_resolution_refuses_unverified_locations(mounts, fault, reason):
    root = mounts.root
    path = root / ("user0" if fault == "ambiguous-user0" else "user") / "appdata/app"
    if fault == "shape":
        path /= "extra"
    elif fault == "changed-mount":
        mounts.mountinfo.write_text(mounts.row("user", "fuse.shfs", mounts.identifier + 1))
    elif fault == "entry-file":
        path.write_bytes(b"existing file")
    elif fault == "foreign-pool":
        mounts.attributes[path] = b"unknown"
    elif fault == "two-stores":
        for pool in ("cache", "disk1"):
            (root / pool / "appdata/app").mkdir()
    elif fault == "no-real-store":
        path.mkdir()
    before = support.data_tree(root)
    with pytest.raises(ValueError) as caught:
        data.resolve_app_share(path)
    assert str(caught.value) == reason
    assert support.data_tree(root) == before


def test_new_share_paths_use_the_existing_pool_preferences(mounts, tmp_path, monkeypatch):
    direct = mounts.root / "cache/appdata/app"
    assert data.resolve_app_share(direct) == direct
    share_config = tmp_path / "appdata.cfg"
    share_config.write_text('shareCachePool="cache"\n')
    monkeypatch.setattr(footprint, "SHARE_CONFIG", share_config)
    user = mounts.root / "user/appdata"
    user.rmdir()
    user0 = mounts.root / "user0/appdata"
    mounts.attributes[user0] = os.fsencode(mounts.root / "disk1/appdata")
    before = support.data_tree(mounts.root)
    assert data.resolve_app_share(user / "app") == direct
    assert data.resolve_app_share(user0 / "app") == mounts.root / "disk1/appdata/app"
    assert support.data_tree(mounts.root) == before


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("short", "deployed bind does not name an appdata path"),
        ("different-app", "deployed bind does not share the verified appdata pool"),
        ("symlink", "deployed appdata bind is not a regular file or directory"),
    ],
)
def test_deployed_share_bind_refuses_unverified_sources(mounts, fault, reason):
    app = mounts.root / "cache/appdata/app"
    alias = mounts.root / "user/appdata/app"
    app.mkdir()
    alias.mkdir()
    (alias / "data").symlink_to(app, target_is_directory=True)
    source = alias.parent if fault == "short" else alias / "data"
    expected = app.with_name("other") if fault == "different-app" else app
    before = support.data_tree(mounts.root)
    with pytest.raises(ValueError) as caught:
        data.resolve_deployed_bind(expected, source)
    assert str(caught.value) == reason
    assert support.data_tree(mounts.root) == before


def test_backing_mount_must_explain_the_actual_descriptor(tmp_path):
    with pytest.raises(ValueError) as caught:
        data._backing(tmp_path / "not-yet-created", {})
    assert str(caught.value) == "cannot verify the backing mount for a data path"


def test_writer_check_reuses_a_backing_mount_and_ignores_nonwriters(layout, monkeypatch):
    outside = layout.helper / "outside"
    outside.mkdir()
    alias = os.fspath(outside)
    original = os.open
    opened = []

    def traced(path, flags, *args, **kwargs):
        if path == outside and flags == os.O_PATH | os.O_NOFOLLOW:
            opened.append(path)
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", traced)
    rows = [support.container(letter * 64, [support.mount(outside)]) for letter in "ef"]
    rows.append(support.container("1" * 64, [support.mount(layout.data, rw=False),
                                            {"Destination": "/tmp", "RW": True, "Type": "tmpfs"}]))
    assert data._source(alias) == outside
    data._writers(rows, layout.data)
    assert opened == [outside]
    rows[-1]["mounts"][0]["RW"] = 1
    with pytest.raises(ValueError) as caught:
        data._writers(rows, layout.data)
    assert str(caught.value) == "invalid Docker mount for data verification"


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("heartbeat", "HEARTBEAT must name a file under /data"),
        ("config-path", "cannot verify the bot config path used by the container"),
        ("config-toml", "cannot read the data paths in config.toml"),
    ],
)
def test_data_layout_rejects_invalid_heartbeat_or_config(fault, reason):
    env = {"HEARTBEAT": "/data"} if fault == "heartbeat" else {}
    if fault == "config-path":
        env["SHAZZZBOT_CONFIG"] = "/config/other.toml"
    with pytest.raises(ValueError) as caught:
        data._layout("bot", b"broken =", env)
    assert str(caught.value) == reason


@pytest.mark.parametrize(("identifier", "owner"), [
    ("invalid", support.OWNER),
    (support.APP_ID, "0" * 32),
    ("e" * 64, support.OWNER),
])
def test_previous_container_lookup_requires_an_exact_owned_id(layout, identifier, owner):
    layout.old["labels"]["org.shazzzbot.install"] = owner
    with pytest.raises(ValueError) as caught:
        data._old_container(layout.rows, identifier, support.OWNER)
    assert str(caught.value) == ("invalid previous app container ID" if identifier == "invalid" else
                                 "the previous app container is missing or belongs to another installation")


def test_generation_store_checks_both_mount_ids(layout, monkeypatch):
    name = "data." + support.TXN
    outer = layout.app / name
    outer.mkdir(mode=0o711)
    child = outer / "data"
    child.mkdir(mode=0o700)
    os.chown(child, 10001, -1)
    original = setup_ledger._mount_id
    before = support.data_tree(layout.app)
    for moved, reason in ((outer, "managed data generation is on a different mount"),
                          (child, "managed data directory is on a different mount")):
        inode = moved.stat().st_ino
        with monkeypatch.context() as patch, setup_files.opened(layout.app, directory=True) as fd:
            patch.setattr(setup_ledger, "_mount_id", lambda fd, inode=inode:
                          -1 if os.fstat(fd).st_ino == inode else original(fd))
            with pytest.raises(ValueError) as caught, data._store(fd, name, 10001):
                pytest.fail("accepted a generation on a different mount")
            assert str(caught.value) == reason
    assert support.data_tree(layout.app) == before


def test_share_bind_source_keeps_unraid_alias_without_resolving_it(monkeypatch):
    resolve = Path.resolve

    def resolve_elsewhere(path, *args, **kwargs):
        if path == Path("/mnt/user/appdata/app"):
            pytest.fail("Unraid alias was resolved before mount verification")
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve_elsewhere)
    assert data._source("/mnt/user/appdata/app") == Path("/mnt/user/appdata/app")
