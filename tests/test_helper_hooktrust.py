import errno
import hashlib
import io
import json
import os
import zipfile
from types import SimpleNamespace

import pytest

from shazzzbot.helper import footprint, hooktrust
from tests.test_helper_support import archive_bytes, hook_bytes
from tools import setup_files

HOME, HOOK = "/mnt/pool/appdata/helper", "/boot/user.scripts/scripts/shazzzbot-helper/script"


def body():
    return hook_bytes(HOME, HOOK, b"config", ["a" * 64])


def test_descriptor_is_data_and_requires_exact_paths_and_complete_fields():
    result = hooktrust.parse_hook(body(), HOME, HOOK)
    assert result == {"TRUST_FORMAT": 1, "HOME": HOME, "HOOK": HOOK, "PINS": ["a" * 64],
                      "CONFIG_SHA256": hashlib.sha256(b"config").hexdigest()}
    for home, hook in [("other", HOOK), (HOME, "other")]:
        with pytest.raises(ValueError, match="paths"):
            hooktrust.parse_hook(body(), home, hook)
    with pytest.raises(ValueError):
        hooktrust.parse_hook(b"PINS = __import__('os').getcwd()\n", HOME, HOOK)


@pytest.mark.parametrize("field,value", [("TRUST_FORMAT", True), ("TRUST_FORMAT", 2), ("PINS", []),
    ("PINS", ["a" * 64] * 2), ("PINS", ["a" * 64] * 3), ("PINS", "a" * 64),
    ("PINS", [None]), ("PINS", ["A" * 64]), ("CONFIG_SHA256", "bad"), ("CONFIG_SHA256", 1)])
def test_bad_trust_values_fail_closed(field, value):
    raw = b"\n".join((field + " = " + json.dumps(value)).encode() if line.startswith((field + " = ").encode())
                     else line for line in body().splitlines())
    with pytest.raises(ValueError):
        hooktrust.parse_hook(raw, HOME, HOOK)


def test_missing_duplicate_oversized_and_non_utf8_descriptors_refuse():
    for raw in [b"", body() + b"PINS = []\n", b"x" * (hooktrust.HOOK_LIMIT + 1), b"\xff"]:
        with pytest.raises(ValueError):
            hooktrust.parse_hook(raw, HOME, HOOK)


def test_replacement_changes_only_the_two_literal_pin_lines():
    old = b"#!/bin/sh\n# preserved\n" + body() + b"# tail\n"
    new = hooktrust.replace_hook(old, HOME, HOOK, ["b" * 64, "c" * 64], "d" * 64)
    skip = (b"PINS = ", b"CONFIG_SHA256 = ")
    assert [line for line in old.splitlines(keepends=True) if not line.startswith(skip)] == [
        line for line in new.splitlines(keepends=True) if not line.startswith(skip)]
    assert hooktrust.parse_hook(new, HOME, HOOK)["PINS"] == ["b" * 64, "c" * 64]
    assert hooktrust.parse_hook(new, HOME, HOOK)["CONFIG_SHA256"] == "d" * 64
    with pytest.raises(ValueError):
        hooktrust.replace_hook(old, HOME, HOOK, [], "d" * 64)


def test_archive_requires_flash_authorization_and_one_supported_marker():
    good = archive_bytes()
    digest = hashlib.sha256(good).hexdigest()
    assert hooktrust.trust_archive(good, [digest]) == digest
    with pytest.raises(ValueError, match="pinned by flash"):
        hooktrust.trust_archive(good, ["a" * 64])
    for rows in [[], [("TRUST_FORMAT", b"2\n")], [("TRUST_FORMAT", b"11\n")],
                 [("TRUST_FORMAT", b"1\n"), ("TRUST_FORMAT", b"1\n")],
                 [("TRUST_FORMAT", b"1\n"), ("VERSION", b"1.0.0\n"), ("VERSION", b"1.0.1\n")]]:
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            for name, data in rows:
                archive.writestr(name, data)
        raw = stream.getvalue()
        with pytest.raises(ValueError, match="trust format"):
            hooktrust.trust_archive(raw, [hashlib.sha256(raw).hexdigest()])
    raw = b"not a zip"
    with pytest.raises(ValueError, match="trust format"):
        hooktrust.trust_archive(raw, [hashlib.sha256(raw).hexdigest()])


def test_update_lock_refuses_a_writable_directory(tmp_path):
    tmp_path.chmod(0o777)
    with pytest.raises(ValueError, match="unsafe helper update directory"):
        hooktrust.update_lock(str(tmp_path))
    assert not (tmp_path / "update.lock").exists()


def test_update_lock_is_bounded_and_inherited_close_preserves_the_parent_lock(tmp_path):
    tmp_path.chmod(0o700)
    first = hooktrust.update_lock(str(tmp_path), timeout=0)
    try:
        inherited = hooktrust.update_lock(str(tmp_path), str(first), timeout=0)
        os.close(inherited)
        with pytest.raises(TimeoutError, match="timed out"):
            hooktrust.update_lock(str(tmp_path), timeout=0.01)
    finally:
        os.close(first)
    os.close(hooktrust.update_lock(str(tmp_path), timeout=0))


@pytest.mark.parametrize("value", ["", "2", "not-an-fd"])
def test_update_lock_refuses_invalid_inherited_descriptors(tmp_path, value):
    with pytest.raises(ValueError, match="invalid inherited"):
        hooktrust.update_lock(str(tmp_path), value)


def test_update_lock_refuses_a_descriptor_for_another_inode(tmp_path):
    other = os.open(tmp_path / "other", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with pytest.raises(ValueError, match="changed"):
            hooktrust.update_lock(str(tmp_path), str(other))
    finally:
        os.close(other)


@pytest.mark.parametrize("kind", ["symlink", "fifo", "loose", "directory"])
def test_update_lock_refuses_unsafe_existing_files_without_blocking(tmp_path, kind):
    path = tmp_path / "update.lock"
    if kind == "symlink":
        path.symlink_to(tmp_path / "other")
    elif kind == "fifo":
        os.mkfifo(path, 0o600)
    elif kind == "directory":
        path.mkdir()
    else:
        path.write_bytes(b"")
        path.chmod(0o644)
    with pytest.raises((ValueError, OSError)):
        hooktrust.update_lock(str(tmp_path), timeout=0)


def tree_state(root):
    state = {}
    for path in (root, *root.rglob("*")):
        info = path.lstat()
        data = path.readlink() if path.is_symlink() else path.read_bytes() if path.is_file() else None
        state[path] = (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid, info.st_mtime_ns, data)
    return state


def fake_stat(monkeypatch, path, **changes):
    expected = path.stat()
    fstat = os.fstat

    def inspect(fd):
        info = fstat(fd)
        if (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino):
            return info
        fields = {name: getattr(info, name) for name in ("st_mode", "st_uid", "st_dev")}
        return SimpleNamespace(**{**fields, **changes})

    monkeypatch.setattr(hooktrust.os, "fstat", inspect)


@pytest.mark.parametrize("fault", ["public-mode", "symlink"])
def test_pinned_config_refuses_an_unsafe_mirror_even_when_bytes_match(tmp_path, fault):
    baseline = b'{"format":1}'
    pin = hashlib.sha256(baseline).hexdigest()
    mirror = tmp_path / "config.pinned.json"
    if fault == "symlink":
        verified = tmp_path / "verified.json"
        setup_files.write_safe(verified, baseline)
        mirror.symlink_to(verified)
    else:
        setup_files.write_safe(mirror, baseline)
        mirror.chmod(0o644)
    before = tree_state(tmp_path)
    with setup_files.opened(tmp_path, directory=True) as fd:
        if fault == "symlink":
            with pytest.raises(OSError) as refused:
                hooktrust.pinned_config(fd, pin, b"unapproved draft", footprint.read_at)
            assert (refused.value.errno, refused.value.filename) == (errno.ELOOP, mirror.name)
        else:
            with pytest.raises(ValueError) as refused:
                hooktrust.pinned_config(fd, pin, b"unapproved draft", footprint.read_at)
            assert str(refused.value) == "helper files must be root-owned and private"
    assert tree_state(tmp_path) == before


@pytest.mark.parametrize(("change", "error", "message"), [
    ({"ACTIVE": []}, ValueError, "invalid helper generation"),
    ({"ACTIVE": {"id": "b" * 32}}, ValueError, "invalid helper generation"),
    ({"PENDING": 1}, ValueError, "invalid helper generation commit state"),
    ({"HOME": 0}, TypeError, "invalid helper trust paths"),
    ({"HOOK": 0}, TypeError, "invalid helper trust paths"),
])
def test_generation_hook_refuses_invalid_descriptor_fields(change, error, message):
    owner = "a" * 32
    active = {"id": "b" * 32, "archive_format": 2, "archive_sha256": "c" * 64, "config_sha256": "d" * 64}
    fields = {"TRUST_FORMAT": 2, "HOME": HOME, "HOOK": HOOK, "INSTALL_ID": owner, "ENTRY_SHA256": "e" * 64,
              "PENDING": False, "ACTIVE": active, "PRIOR": None, **change}
    raw = "".join(f"{key} = {json.dumps(value)}\n" for key, value in fields.items()).encode()
    with pytest.raises(error) as refused:
        hooktrust.parse_hook(raw, fields["HOME"], fields["HOOK"], install_id=owner)
    assert str(refused.value) == message


def test_hook_parser_rejects_decoder_recursion(monkeypatch):
    raw = body()

    def loads(_raw, **_kwargs):
        raise RecursionError("private descriptor contents")

    monkeypatch.setattr(hooktrust, "json", SimpleNamespace(loads=loads))
    with pytest.raises(ValueError) as refused:
        hooktrust.parse_hook(raw, HOME, HOOK)
    assert str(refused.value) == "invalid helper trust field"
    assert refused.value.__suppress_context__


@pytest.mark.parametrize("raw", [body() + b"PENDING = false\n", body().split(b"CONFIG_SHA256 = ", 1)[0]])
def test_format_one_hook_requires_exact_field_set(raw):
    with pytest.raises(ValueError, match=r"^invalid helper trust format$"):
        hooktrust.parse_hook(raw, HOME, HOOK)


@pytest.mark.parametrize("fault", ["empty", "oversized", "noninteger-format", "unsupported-format"])
def test_flash_pin_cannot_admit_an_out_of_bounds_archive(fault):
    if fault == "empty":
        data = b""
    elif fault == "oversized":
        data = b"x" * (hooktrust.ARCHIVE_LIMIT + 1)
    else:
        data = archive_bytes()
    version = {"noninteger-format": True, "unsupported-format": 3}.get(fault, 1)
    with pytest.raises(ValueError, match=r"^invalid helper archive size or trust format$"):
        hooktrust.trust_archive(data, [hashlib.sha256(data).hexdigest()], expected_format=version)


@pytest.mark.parametrize("fault", ["invalid-name", "existing-id", "mode", "owner", "device"])
def test_generation_directory_refuses_unsafe_or_reused_storage(tmp_path, monkeypatch, fault):
    name = "not-an-id" if fault == "invalid-name" else "a" * 32
    directory = tmp_path / name
    if fault != "invalid-name":
        directory.mkdir(mode=0o700)
        setup_files.write_safe(directory / "kept", b"keep")
    if fault == "mode":
        directory.chmod(0o750)
    elif fault == "owner":
        fake_stat(monkeypatch, directory, st_uid=10001)
    elif fault == "device":
        fake_stat(monkeypatch, directory, st_dev=directory.stat().st_dev + 1)
    before = tree_state(tmp_path)
    with setup_files.opened(tmp_path, directory=True) as fd:
        create = fault in {"invalid-name", "existing-id"}
        if fault == "existing-id":
            with pytest.raises(FileExistsError) as refused, hooktrust.generation_dir(fd, name, create=create):
                pytest.fail("an existing generation ID was reused")
            assert (refused.value.errno, refused.value.filename) == (errno.EEXIST, name)
        else:
            message = ("invalid helper generation ID" if fault == "invalid-name"
                       else "unsafe helper generation directory")
            with pytest.raises(ValueError) as refused, hooktrust.generation_dir(fd, name, create=create):
                pytest.fail("an unsafe generation directory was trusted")
            assert str(refused.value) == message
    assert tree_state(tmp_path) == before


@pytest.mark.parametrize("fault", ["digest", "size"])
def test_generation_entry_requires_both_the_pinned_digest_and_size_limit(tmp_path, fault):
    identifier = "b" * 32
    root = tmp_path / "generations"
    root.mkdir(mode=0o700)
    directory = root / identifier
    directory.mkdir(mode=0o700)
    entry = b"x" * (hooktrust.HOOK_LIMIT + 1) if fault == "size" else b"changed entry"
    setup_files.write_safe(directory / "shazzzbot-helper-unraid.py", entry)
    descriptor = {"id": identifier, "archive_format": 2, "archive_sha256": "c" * 64, "config_sha256": "d" * 64}
    pin = hashlib.sha256(entry if fault == "size" else b"previous entry").hexdigest()
    trust = {"ACTIVE": descriptor, "ENTRY_SHA256": pin}
    before = tree_state(tmp_path)
    with (
        setup_files.opened(tmp_path, directory=True) as fd,
        pytest.raises(ValueError, match=r"^helper generation entry changed$"),
    ):
        hooktrust.read_generation_entry(fd, trust, footprint.read_at)
    assert tree_state(tmp_path) == before


@pytest.mark.parametrize(("fault", "message"), [
    ("directory-mode", "unsafe helper transaction directory"),
    ("directory-owner", "unsafe helper transaction directory"),
    ("handoff-mode", "unsafe helper generation handoff"),
    ("handoff-owner", "unsafe helper generation handoff"),
    ("handoff-fifo", "unsafe helper generation handoff"),
    ("handoff-size", "helper generation handoff is too large"),
    ("missing-handoff", None),
    ("wrong-pin", None),
    ("none", None),
])
def test_pending_generation_requires_a_private_handoff_bound_to_the_selector(tmp_path, monkeypatch, fault, message):
    directory = tmp_path / "transactions"
    directory.mkdir(mode=0o700)
    handoff = directory / "generation.json"
    raw = b"x" * (hooktrust.ARCHIVE_LIMIT + 1) if fault == "handoff-size" else b"bound handoff"
    if fault == "handoff-fifo":
        os.mkfifo(handoff, 0o600)
        real_open = os.open

        def open_handoff(path, flags, *args, **kwargs):
            if path == handoff.name and kwargs.get("dir_fd") is not None:
                assert flags & os.O_NONBLOCK, "the handoff FIFO must be opened without blocking"
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(hooktrust.os, "open", open_handoff)
    elif fault != "missing-handoff":
        setup_files.write_safe(handoff, raw)
    marker = b"bound snapshot\n"
    setup_files.write_safe(directory / "pending", marker)
    if fault == "directory-mode":
        directory.chmod(0o750)
    elif fault == "handoff-mode":
        handoff.chmod(0o644)
    elif fault in {"directory-owner", "handoff-owner"}:
        fake_stat(monkeypatch, directory if fault == "directory-owner" else handoff, st_uid=10001)
    selector = hashlib.sha256(b"foreign handoff" if fault == "wrong-pin" else raw).hexdigest()
    before = tree_state(tmp_path)
    with setup_files.opened(tmp_path, directory=True) as fd:
        args = (fd, hashlib.sha256(marker).hexdigest())
        if message is None:
            assert hooktrust.generation_pending(*args, selector=selector) is (fault == "none")
        else:
            with pytest.raises(ValueError) as refused:
                hooktrust.generation_pending(*args, selector=selector)
            assert str(refused.value) == message
    assert tree_state(tmp_path) == before
