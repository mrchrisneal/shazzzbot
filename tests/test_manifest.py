import errno
import hashlib
import io
import json
import os
import runpy
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tools import manifest

TAG, REVISION = "v2.3.4", "a" * 40
IMAGE = "ghcr.io/example/shazzzbot@sha256:" + "b" * 64


def digest(data):
    return hashlib.sha256(data).hexdigest(), len(data)


def archive(entries):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as output:
        for name, data, kind in entries:
            item = tarfile.TarInfo(name)
            item.type = kind
            item.size = len(data) if kind == tarfile.REGTYPE else 0
            if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                item.linkname = "/etc/passwd"
            output.addfile(item, io.BytesIO(data) if item.isreg() else None)
    stream.seek(0)
    return stream


@pytest.fixture
def release_files(tmp_path):
    helper, install = tmp_path / "helper", tmp_path / "install"
    helper.mkdir()
    for name in manifest.HELPER_STATIC:
        (helper / name).write_bytes(name.encode())
    (install / "docker-proxy").mkdir(parents=True)
    (install / "docker-proxy/haproxy.cfg").write_bytes(b"proxy")
    app = {"app/z.py": digest(b"z"), "app/a.py": digest(b"a")}
    value = manifest.build(app, helper, install, TAG, REVISION, IMAGE)
    path = tmp_path / "files.json"
    path.write_bytes(manifest.dump(value))
    tar = tmp_path / "app.tar"
    tar.write_bytes(archive([("app/z.py", b"z", tarfile.REGTYPE),
                             ("app/a.py", b"a", tarfile.REGTYPE)]).getvalue())
    return SimpleNamespace(helper=helper, install=install, app=app, value=value, path=path, tar=tar)


def make_signing_key(tmp_path):
    key = tmp_path / "key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "manifest fixture", "-f", str(key)],
                   check=True, capture_output=True, timeout=30)
    signers = tmp_path / "signers"
    signers.write_text(manifest.NAMESPACE + " " + key.with_suffix(".pub").read_text())
    return key, signers


@pytest.fixture
def signing_key(tmp_path):
    return make_signing_key(tmp_path)


def sign(path, key):
    signature = Path(str(path) + ".sig")
    signature.unlink(missing_ok=True)
    subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(key), "-n", manifest.NAMESPACE, str(path)],
                   check=True, capture_output=True, timeout=30)
    return signature


@pytest.mark.parametrize("error", [FileNotFoundError(), subprocess.TimeoutExpired("ssh-keygen", 30)])
def test_signature_verifier_unavailable_or_timed_out_fails_closed(tmp_path, monkeypatch, error):
    monkeypatch.setattr(manifest.subprocess, "run", Mock(side_effect=error))
    with pytest.raises(manifest.BadSignature, match="unavailable or timed out"):
        manifest.check_signature(b"signed payload", tmp_path / "payload.sig", tmp_path / "signers")


def test_system_tool_ignores_a_planted_path_entry_and_refuses_a_missing_tool(tmp_path, monkeypatch):
    planted = tmp_path / "git"
    planted.write_text("#!/bin/sh\nexit 0\n")
    planted.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ.get('PATH', '')}")
    found = manifest.system_tool("git")
    assert found != str(planted) and os.path.dirname(found) in manifest.SYSTEM_PATH.split(":")
    with pytest.raises(FileNotFoundError, match="not installed in a system directory"):
        manifest.system_tool("shazzzbot-absent-tool")


def check_args(files, signature, signers, *extra):
    return ["check", str(files.path), str(signature), "--signers", str(signers), "--version", TAG,
            "--select", "app,helper,install,hook", *extra]


@pytest.mark.parametrize("path", ["", "/app/a", "app//a", "app/./a", "app/../a", "app/a/", "app\\a", "app/\0a"])
def test_canonical_rejects_unsafe_paths(path):
    with pytest.raises(manifest.Invalid, match="unsafe path"):
        manifest.canonical(path)


def test_build_is_sorted_deterministic_and_includes_generated_metadata(release_files):
    files = release_files
    rebuilt = manifest.build(dict(reversed(list(files.app.items()))), files.helper, files.install,
                             TAG, REVISION, IMAGE)
    assert manifest.dump(rebuilt) == manifest.dump(files.value)
    assert manifest.load(manifest.dump(rebuilt)) == rebuilt
    assert [row["path"] for row in rebuilt["files"]] == sorted(row["path"] for row in rebuilt["files"])
    assert {"path": "hook/script", "class": "generated"} in rebuilt["files"]
    assert rebuilt["version"] == TAG and rebuilt["revision"] == REVISION and rebuilt["image"] == IMAGE


@pytest.mark.parametrize("version,revision", [("2.3.4", REVISION), (TAG, "short")])
def test_build_rejects_invalid_identity(release_files, version, revision):
    with pytest.raises(manifest.Invalid, match="version must"):
        manifest.build({}, release_files.helper, release_files.install, version, revision, IMAGE)


@pytest.mark.parametrize("kind", ["missing", "symlink", "directory", "fifo"])
def test_build_refuses_missing_or_nonregular_static_files(release_files, kind):
    target = release_files.helper / "helper.pyz"
    target.unlink()
    if kind == "symlink":
        target.symlink_to(release_files.path)
    elif kind == "directory":
        target.mkdir()
    elif kind == "fifo":
        os.mkfifo(target)
    with pytest.raises(manifest.Invalid, match="static release file"):
        manifest.build({}, release_files.helper, release_files.install, TAG, REVISION, IMAGE)


def test_tar_hashes_files_without_extracting_and_ignores_directories():
    data = archive([("app", b"", tarfile.DIRTYPE), ("app/sub/", b"", tarfile.DIRTYPE),
                    ("app/sub/value", b"abc", tarfile.REGTYPE), ("app/empty", b"", tarfile.REGTYPE)])
    assert manifest.tar_files(data) == {"app/sub/value": digest(b"abc"), "app/empty": digest(b"")}


@pytest.mark.parametrize("entries,message", [
    ([("outside/file", b"x", tarfile.REGTYPE)], "outside"),
    ([("app/../escape", b"x", tarfile.REGTYPE)], "unsafe path"),
    ([("app/link", b"", tarfile.SYMTYPE)], "not a regular"),
    ([("app/link", b"", tarfile.LNKTYPE)], "not a regular"),
    ([("app/device", b"", tarfile.CHRTYPE)], "not a regular"),
    ([("app/same", b"x", tarfile.REGTYPE), ("app/same", b"y", tarfile.REGTYPE)], "duplicate"),
])
def test_tar_rejects_unsafe_members(entries, message):
    with pytest.raises(manifest.Invalid, match=message):
        manifest.tar_files(archive(entries))


def test_tar_bounds_file_count_and_total_bytes(monkeypatch):
    monkeypatch.setattr(manifest, "MAX_FILES", 1)
    entries = [("app/one", b"123", tarfile.REGTYPE), ("app/two", b"456", tarfile.REGTYPE)]
    with pytest.raises(manifest.Invalid, match="too many files"):
        manifest.tar_files(archive(entries))
    monkeypatch.setattr(manifest, "MAX_FILES", 2)
    monkeypatch.setattr(manifest, "MAX_TAR_BYTES", 5)
    with pytest.raises(manifest.Invalid, match="size limit"):
        manifest.tar_files(archive(entries))


def test_tar_rejects_a_regular_member_without_a_readable_stream(monkeypatch):
    monkeypatch.setattr(tarfile.TarFile, "extractfile", lambda *_args: None)
    with pytest.raises(manifest.Invalid, match="unreadable entry"):
        manifest.tar_files(archive([("app/value", b"x", tarfile.REGTYPE)]))


def test_dir_files_reports_missing_and_closes_descriptors_even_on_hash_failure(tmp_path, monkeypatch):
    (tmp_path / "value").write_bytes(b"value")
    assert manifest.dir_files(tmp_path, ["missing", "value"], "helper") == {
        "helper/missing": None, "helper/value": digest(b"value")}
    original = manifest.os.close
    closed = []
    def close(fd):
        closed.append(fd)
        original(fd)
    monkeypatch.setattr(manifest.os, "close", close)
    monkeypatch.setattr(manifest, "MAX_TAR_BYTES", 1)
    with pytest.raises(manifest.Invalid, match="size limit"):
        manifest.dir_files(tmp_path, ["value"], "helper")
    assert len(closed) == 1
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(closed[0])


def test_dir_files_propagates_other_open_errors(tmp_path, monkeypatch):
    def denied(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "fixture refusal")
    monkeypatch.setattr(manifest.os, "open", denied)
    with pytest.raises(PermissionError):
        manifest.dir_files(tmp_path, ["value"], "helper")


@pytest.mark.parametrize("data", [None, [], {}, {"format": 2}, {"format": 1, "project": "other"},
    {"format": 1, "project": "shazzzbot", "version": 1, "files": []},
    {"format": 1, "project": "shazzzbot", "version": "2.3.4", "files": []},
    {"format": 1, "project": "shazzzbot", "version": TAG, "files": None}])
def test_load_rejects_unsupported_shapes(data):
    with pytest.raises(manifest.Invalid, match="unsupported manifest"):
        manifest.load(json.dumps(data).encode())


@pytest.mark.parametrize("row", [None, {}, {"path": 1}, {"path": "../escape"},
    {"path": "app/a", "class": "generated", "sha256": "a" * 64},
    {"path": "app/a", "sha256": 1, "bytes": 1}, {"path": "app/a", "sha256": "short", "bytes": 1},
    {"path": "app/a", "sha256": "a" * 64, "bytes": True},
    {"path": "app/a", "sha256": "a" * 64, "bytes": -1},
    {"path": "app/a", "sha256": "a" * 64, "bytes": 1, "extra": True}])
def test_load_rejects_malformed_rows(release_files, row):
    with pytest.raises(manifest.Invalid):
        manifest.load(manifest.dump({**release_files.value, "files": [row]}))


def test_load_bounds_bytes_rows_and_path_order(release_files, monkeypatch):
    raw = manifest.dump(release_files.value)
    monkeypatch.setattr(manifest, "MAX_MANIFEST", len(raw) - 1)
    with pytest.raises(manifest.Invalid, match="too large"):
        manifest.load(raw)
    monkeypatch.setattr(manifest, "MAX_MANIFEST", len(raw) * 3)
    with pytest.raises(manifest.Invalid, match="not JSON"):
        manifest.load(b"not JSON")
    monkeypatch.setattr(manifest, "MAX_FILES", 1)
    with pytest.raises(manifest.Invalid, match="unsupported"):
        manifest.load(raw)
    monkeypatch.setattr(manifest, "MAX_FILES", 100)
    for rows in (list(reversed(release_files.value["files"])), [release_files.value["files"][0]] * 2):
        with pytest.raises(manifest.Invalid, match="unique and sorted"):
            manifest.load(manifest.dump({**release_files.value, "files": rows}))


def test_compare_reports_every_state_and_scopes_extras(release_files):
    expected = {"files": [
        {"path": "app/a", "sha256": "a" * 64, "bytes": 1},
        {"path": "app/b", "sha256": "b" * 64, "bytes": 2},
        {"path": "app/c", "sha256": "c" * 64, "bytes": 3},
        {"path": "hook/script", "class": "generated"}]}
    actual = {"app/a": ("a" * 64, 1), "app/b": ("changed", 2), "app/extra": digest(b"extra"),
              "ignored/file": digest(b"ignored")}
    assert manifest.compare(expected, actual, ["app", "hook"], ["app"]) == [
        "ok app/a", "CHANGED app/b", "MISSING app/c", "EXTRA app/extra"]
    assert manifest.compare(expected, actual, ["app/a"]) == ["ok app/a"]


def test_helper_extras_ignore_only_explicit_mutable_and_static_names(tmp_path):
    for name in (*manifest.HELPER_MUTABLE, *manifest.HELPER_STATIC, "payload.pyc", "extra.py"):
        (tmp_path / name).touch()
    assert manifest.helper_extras(tmp_path) == {
        "helper/extra.py": manifest.UNEXPECTED, "helper/payload.pyc": manifest.UNEXPECTED}


def test_git_comparison_checks_only_app_paths_present_at_revision(monkeypatch):
    tree = b"100644 blob aaaa\ta.py\0" + b"100644 blob bbbb\tb.py\0"
    runner = Mock(side_effect=[SimpleNamespace(stdout=tree), SimpleNamespace(stdout=b"a"),
                               SimpleNamespace(stdout=b"changed")])
    monkeypatch.setattr(manifest.subprocess, "run", runner)
    value = {"files": [{"path": path, "sha256": digest(data)[0]} for path, data in
                       (("helper/helper.pyz", b"helper"), ("app/generated.py", b"generated"),
                        ("app/a.py", b"a"), ("app/b.py", b"b"))]}
    assert manifest.git_mismatches(value, REVISION) == ["app/b.py"]
    assert runner.call_args_list[0].args[0] == [manifest.system_tool("git"), "ls-tree", "-r", "-z", REVISION]
    assert [call.args[0][-1] for call in runner.call_args_list[1:]] == ["aaaa", "bbbb"]


def test_cli_build_and_check_accept_matching_files(release_files, signing_key, capsys):
    files, (key, signers) = release_files, signing_key
    out = files.path.with_name("rebuilt.json")
    assert manifest.main(["build", "--app-tar", str(files.tar), "--helper-dir", str(files.helper),
                          "--install-dir", str(files.install), "--version", TAG, "--revision", REVISION,
                          "--image", IMAGE, "--out", str(out)]) == 0
    assert out.read_bytes() == files.path.read_bytes()
    signature = sign(files.path, key)
    assert manifest.main(check_args(files, signature, signers, "--app-tar", str(files.tar), "--helper-dir",
                                    str(files.helper), "--install-dir", str(files.install), "--image", IMAGE)) == 0
    assert capsys.readouterr().out.rstrip().endswith("PASS")


@pytest.mark.parametrize("kind", ["tampered", "wrong-key"])
def test_real_signatures_refuse_tampered_bytes_or_another_key(release_files, signing_key, tmp_path, capsys, kind):
    key, signers = signing_key
    signature = sign(release_files.path, key)
    if kind == "tampered":
        release_files.path.write_bytes(release_files.path.read_bytes() + b" ")
    else:
        other = tmp_path / "other"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(other)],
                       check=True, capture_output=True, timeout=30)
        signers.write_text(manifest.NAMESPACE + " " + other.with_suffix(".pub").read_text())
    assert manifest.main(check_args(release_files, signature, signers)) == 1
    assert "FAIL" in capsys.readouterr().out


def test_signature_cli_accepts_valid_signature_and_version_mismatch_is_cannot_check(release_files, signing_key,
                                                                                 capsys):
    key, signers = signing_key
    signature = sign(release_files.path, key)
    args = ["signature", str(release_files.path), str(signature), "--signers", str(signers)]
    assert manifest.main(args) == 0
    assert "signature ok for " + TAG in capsys.readouterr().out
    args = check_args(release_files, signature, signers)
    args[args.index(TAG)] = "v9.9.9"
    assert manifest.main(args) == 2
    assert "not v9.9.9" in capsys.readouterr().err


@pytest.mark.parametrize("kind", ["symlink", "directory", "fifo"])
def test_unexpected_helper_type_is_changed_not_cannot_check(release_files, signing_key, capsys, kind):
    key, signers = signing_key
    signature = sign(release_files.path, key)
    path = release_files.helper / "helper.pyz"
    path.unlink()
    if kind == "symlink":
        path.symlink_to(release_files.path)
    elif kind == "directory":
        path.mkdir()
    else:
        os.mkfifo(path)
    args = check_args(release_files, signature, signers, "--helper-dir", str(release_files.helper))
    args[args.index("app,helper,install,hook")] = "helper/helper.pyz"
    assert manifest.main(args) == 1
    output = capsys.readouterr()
    assert "CHANGED helper/helper.pyz" in output.out and "FAIL" in output.out and not output.err


@pytest.mark.parametrize("selected", ["helper/shazzzbot-helper-unraid.py", "hook", "app,"])
def test_cli_selects_helper_subsets_without_unrelated_extras(release_files, signing_key, selected):
    key, signers = signing_key
    signature = sign(release_files.path, key)
    args = check_args(release_files, signature, signers, "--helper-dir", str(release_files.helper))
    args[args.index("app,helper,install,hook")] = selected
    assert manifest.main(args) == (1 if selected == "app," else 0)


@pytest.mark.parametrize("image", [IMAGE, "missing-digest", IMAGE[:-1] + "c"])
def test_cli_image_digest_check_rejects_missing_or_different_digest(release_files, signing_key, capsys, image):
    key, signers = signing_key
    signature = sign(release_files.path, key)
    args = check_args(release_files, signature, signers, "--image", image)
    args[args.index("app,helper,install,hook")] = "hook"
    assert manifest.main(args) == (0 if image == IMAGE else 1)
    assert ("ok" if image == IMAGE else "CHANGED") + " image digest" in capsys.readouterr().out


@pytest.mark.parametrize("bad", [False, True])
def test_cli_git_reports_comparison_result(release_files, monkeypatch, capsys, bad):
    monkeypatch.setattr(manifest, "git_mismatches", lambda *_args: ["app/a.py"] if bad else [])
    assert manifest.main(["git", str(release_files.path), REVISION]) == int(bad)
    output = capsys.readouterr().out
    assert ("CHANGED app/a.py (differs from git)" if bad else "ok app files match git") in output
    assert output.rstrip().endswith("FAIL" if bad else "PASS")


def test_cli_missing_input_and_invalid_tar_are_cannot_check(tmp_path, release_files, capsys):
    assert manifest.main(["git", str(tmp_path / "absent"), REVISION]) == 2
    assert "cannot check:" in capsys.readouterr().err
    release_files.tar.write_bytes(b"not a tar")
    assert manifest.main(["build", "--app-tar", str(release_files.tar), "--helper-dir", str(release_files.helper),
                          "--install-dir", str(release_files.install), "--version", TAG, "--revision", REVISION,
                          "--image", IMAGE, "--out", str(tmp_path / "out")]) == 2
    assert "cannot check:" in capsys.readouterr().err


def test_module_entry_point_has_argument_error_exit_two(monkeypatch):
    monkeypatch.setattr(sys, "argv", [manifest.__file__])
    with pytest.raises(SystemExit) as error:
        runpy.run_path(manifest.__file__, run_name="__main__")
    assert error.value.code == 2
