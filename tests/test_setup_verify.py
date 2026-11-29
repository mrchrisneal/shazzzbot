import hashlib
import io
import json
import os
import runpy
import socket
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.test_helper_support import hook_bytes
from tests.test_manifest import make_signing_key, sign
from tools import manifest
from tools import setup_verify as verify

VERSION = "v" + (Path(__file__).parents[1] / "VERSION").read_text().strip()
IMAGE = "ghcr.io/mrchrisneal/shazzzbot@sha256:" + "a" * 64
SOURCE = "https://releases.example/download"


@pytest.fixture
def signed_documents(tmp_path):
    key, signers = make_signing_key(tmp_path)
    remote, work = tmp_path / "remote", tmp_path / "work"
    remote.mkdir()
    work.mkdir()
    release = {"format": 1, "version": VERSION, "revision": "d" * 40, "image": IMAGE,
               "source_sha256": "b" * 64, "helper_sha256": "c" * 64, "platforms": {"unraid": "e" * 64}}
    rows = {"helper/helper.pyz": ("c" * 64, 1), "helper/helper-unraid.json": ("e" * 64, 1),
            "helper/shazzzbot-helper-unraid.py": ("f" * 64, 1)}
    files = document(rows.items())
    files["revision"] = release["revision"]
    files["files"].append({"path": "hook/script", "class": "generated"})
    (remote / "files.json").write_bytes(manifest.dump(files))
    sign(remote / "files.json", key)
    raw = json.dumps(release).encode()
    hashes = {"release.json": hashlib.sha256(raw).hexdigest(),
              "files.json": hashlib.sha256((remote / "files.json").read_bytes()).hexdigest(),
              "source.tar.gz": "b" * 64, "helper.pyz": "c" * 64, "helper-unraid.json": "e" * 64,
              "shazzzbot-helper-unraid.py": "f" * 64}

    def sums():
        (remote / "SHA256SUMS").write_text("".join(f"{value}  {name}\n" for name, value in hashes.items()))
        sign(remote / "SHA256SUMS", key)

    sums()
    return SimpleNamespace(release=release, raw=raw, remote=remote, work=work, hashes=hashes, key=key,
                           signers=signers, sums=sums)


def check_release(fixture, monkeypatch):
    calls = []

    def fetch(url, output):
        calls.append(url)
        path = fixture.remote / url.rsplit("/", 1)[-1]
        if not path.exists():
            return False
        output.write_bytes(path.read_bytes())
        return True

    monkeypatch.setattr(verify, "fetch", fetch)
    verify.signed_release(fixture.release, SOURCE, fixture.signers, fixture.work, raw=fixture.raw)
    return calls


@pytest.mark.parametrize("include_sbom", [False, True])
@pytest.mark.transition("signed-inventory", "absent", 1, "forward")
def test_signed_release_binds_every_digest_and_both_signatures(signed_documents, monkeypatch, include_sbom):
    if include_sbom:
        signed_documents.hashes["runtime.cdx.json"] = "1" * 64
        signed_documents.sums()
    assert [url.rsplit("/", 1)[-1] for url in check_release(signed_documents, monkeypatch)] == [
        "files.json", "files.json.sig", "SHA256SUMS", "SHA256SUMS.sig"]


def test_signed_image_identity_allows_the_workflow_tag_without_changing_repository_or_digest(
        signed_documents, monkeypatch):
    f = signed_documents
    f.release["image"] = IMAGE.replace("@", ":" + VERSION + "@")
    f.raw = json.dumps(f.release).encode()
    f.hashes["release.json"] = hashlib.sha256(f.raw).hexdigest()
    f.sums()
    check_release(f, monkeypatch)


@pytest.mark.parametrize("value", [None, "not-an-image", "ghcr.io/example/other@sha256:" + "a" * 64])
def test_signed_image_must_be_a_matching_digest_reference(signed_documents, monkeypatch, value):
    f = signed_documents
    path = f.remote / "files.json"
    files = json.loads(path.read_bytes())
    files["image"] = value
    path.write_text(json.dumps(files))
    sign(path, f.key)
    f.hashes["files.json"] = hashlib.sha256(path.read_bytes()).hexdigest()
    f.sums()
    with pytest.raises(manifest.BadSignature):
        check_release(f, monkeypatch)


@pytest.mark.parametrize("name", ["files.json", "files.json.sig", "SHA256SUMS", "SHA256SUMS.sig"])
@pytest.mark.transition("signed-inventory", "absent", 1, "refusal")
def test_signed_release_missing_asset_refuses(signed_documents, monkeypatch, name):
    (signed_documents.remote / name).unlink()
    with pytest.raises(verify.Cannot):
        check_release(signed_documents, monkeypatch)


@pytest.mark.parametrize("name", ["files.json.sig", "SHA256SUMS.sig"])
def test_signed_release_bad_signature_refuses(signed_documents, monkeypatch, name):
    (signed_documents.remote / name).write_bytes(b"invalid signature")
    with pytest.raises(manifest.BadSignature):
        check_release(signed_documents, monkeypatch)


@pytest.mark.parametrize("field", ["version", "revision", "image", "source_sha256", "helper_sha256", "platforms"])
def test_individually_signed_documents_must_agree(signed_documents, monkeypatch, field):
    f = signed_documents
    replacement = {"version": "v99.0.0", "revision": "a" * 40, "image": IMAGE.replace("a" * 64, "b" * 64),
                   "source_sha256": "a" * 64, "helper_sha256": "a" * 64, "platforms": {"unraid": "a" * 64}}
    f.release[field] = replacement[field]
    f.raw = json.dumps(f.release).encode()
    f.hashes["release.json"] = hashlib.sha256(f.raw).hexdigest()
    f.sums()
    with pytest.raises(manifest.BadSignature):
        check_release(f, monkeypatch)


def test_release_verification_hashes_the_captured_raw_bytes(signed_documents, monkeypatch):
    signed_documents.raw += b" "
    with pytest.raises(manifest.BadSignature):
        check_release(signed_documents, monkeypatch)


@pytest.mark.parametrize("problem", [
    "duplicate", "invalid", "nonascii", "missing", "files", "entry", "entry-row", "dot"])
def test_signed_checksum_content_cannot_weaken_verification(signed_documents, monkeypatch, problem):
    f = signed_documents
    path = f.remote / "SHA256SUMS"
    raw = path.read_bytes()
    if problem == "duplicate":
        raw += raw.splitlines(keepends=True)[0]
    elif problem == "invalid":
        raw = b"not a checksum\n"
    elif problem == "nonascii":
        raw = b"\xff"
    elif problem == "dot":
        raw += ("a" * 64 + "  ..\n").encode()
    elif problem == "entry-row":
        files_path = f.remote / "files.json"
        files = json.loads(files_path.read_bytes())
        files["files"] = [row for row in files["files"] if row["path"] != "helper/shazzzbot-helper-unraid.py"]
        files_path.write_text(json.dumps(files))
        sign(files_path, f.key)
        f.hashes["files.json"] = hashlib.sha256(files_path.read_bytes()).hexdigest()
        f.sums()
        raw = path.read_bytes()
    else:
        name = {"missing": "release.json", "files": "files.json", "entry": "shazzzbot-helper-unraid.py"}[problem]
        f.hashes.pop(name)
        f.sums()
        raw = path.read_bytes()
    path.write_bytes(raw)
    sign(path, f.key)
    with pytest.raises(manifest.BadSignature):
        check_release(f, monkeypatch)


def hashed(data):
    return hashlib.sha256(data).hexdigest(), len(data)


def document(files=(), version=VERSION, image=IMAGE):
    return {"format": 1, "project": "shazzzbot", "version": version, "image": image,
            "files": [{"path": name, "sha256": digest, "bytes": size} for name, (digest, size) in sorted(files)]}


def container(folder=""):
    return {"id": "test-container", "name": "test-bot", "proxy": False, "mounts": [],
            "labels": {"org.opencontainers.image.version": VERSION,
                       "com.docker.compose.project.working_dir": str(folder)}}


def arguments(tmp_path):
    return ["--source-url", SOURCE, "--image", IMAGE, "--helper-dir", str(tmp_path / "helper"),
            "--hook-dir", str(tmp_path / "hook"), "--signers", str(tmp_path / "signers"),
            "--own-version", VERSION]


@pytest.mark.parametrize("error", [None, OSError("missing"), subprocess.TimeoutExpired("test", 1)])
def test_run_uses_checked_bounded_argv_and_reports_failures(monkeypatch, error):
    run = Mock(return_value=SimpleNamespace(stdout=" result \n"), side_effect=error)
    monkeypatch.setattr(verify.subprocess, "run", run)
    if error:
        with pytest.raises(verify.Cannot, match="docker inspect failed"):
            verify._run(["docker", "inspect"], 7)
    else:
        assert verify._run(["docker", "inspect"], 7) == "result"
    assert run.call_args.kwargs == {"capture_output": True, "text": True, "timeout": 7, "check": True}


@pytest.mark.parametrize("status,exit,wanted", [("200", 0, True), ("404", 0, False), ("500", 0, None), ("", 0, None),
                                              ("200", 63, None), ("200", 28, None), ("404", 63, None),
                                              ("404", 28, None), ("404", 22, None)])
def test_fetch_is_https_only_bounded_and_distinguishes_missing(monkeypatch, tmp_path, status, exit, wanted):
    run = Mock(return_value=SimpleNamespace(stdout=status + "\n", returncode=exit))
    monkeypatch.setattr(verify.subprocess, "run", run)
    output = tmp_path / "download"
    if wanted is None:
        with pytest.raises(verify.Cannot, match="cannot download") as caught:
            verify.fetch(SOURCE, output)
        if exit:
            assert f"curl exit {exit}, HTTP {status}" in str(caught.value)
    else:
        assert verify.fetch(SOURCE, output) is wanted
    argv = run.call_args.args[0]
    assert argv[argv.index("--proto") + 1] == argv[argv.index("--proto-redir") + 1] == "=https"
    assert argv[argv.index("--max-filesize") + 1] == str(manifest.MAX_MANIFEST)
    assert argv[-1] == SOURCE and run.call_args.kwargs["timeout"] == 90


def test_fetch_reports_process_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(verify.subprocess, "run", Mock(side_effect=OSError("missing curl")))
    with pytest.raises(verify.Cannot, match="cannot download"):
        verify.fetch(SOURCE, tmp_path / "download")


def test_interrupted_manifest_download_never_reaches_signature_check_or_cache(monkeypatch, tmp_path):
    url = f"{SOURCE}/{VERSION}/files.json"
    partial = b'{"format":'

    def curl(argv, **_kwargs):
        assert argv[0] == "curl" and argv[-1] == url
        Path(argv[argv.index("-o") + 1]).write_bytes(partial)
        return subprocess.CompletedProcess(argv, 28, stdout="200", stderr="")

    run = Mock(side_effect=curl)
    signature = Mock()
    monkeypatch.setattr(verify.subprocess, "run", run)
    monkeypatch.setattr(manifest, "check_signature", signature)
    store = verify.Manifests(SOURCE, tmp_path / "signers", tmp_path)
    with pytest.raises(verify.Cannot) as error:
        store.get(VERSION)
    assert str(error.value) == f"cannot download {url} (curl exit 28, HTTP 200)"
    assert (tmp_path / f"{VERSION}.json").read_bytes() == partial
    assert store.cache == store.raw == {}
    run.assert_called_once()
    signature.assert_not_called()


@pytest.mark.parametrize("missing", ["manifest", "signature", None])
def test_manifest_download_checks_signature_before_parsing_and_caches(monkeypatch, tmp_path, missing):
    calls = []
    raw = manifest.dump(document())
    def fetch(url, path):
        calls.append(url)
        path.write_bytes(raw if url.endswith("files.json") else b"signature")
        return not (missing == "manifest" and url.endswith("files.json")
                    or missing == "signature" and url.endswith("files.json.sig"))
    signed = Mock()
    monkeypatch.setattr(verify, "fetch", fetch)
    monkeypatch.setattr(manifest, "check_signature", signed)
    load = manifest.load
    def checked(data):
        signed.assert_called_once()
        return load(data)
    monkeypatch.setattr(manifest, "load", checked)
    store = verify.Manifests(SOURCE + "/", tmp_path / "signers", tmp_path)
    if missing:
        with pytest.raises(verify.Cannot, match="no manifest" if missing == "manifest" else "no manifest signature"):
            store.get(VERSION)
        signed.assert_not_called()
    else:
        assert store.get(VERSION) == document() and store.get(VERSION) is store.cache[VERSION]
        assert calls == [f"{SOURCE}/{VERSION}/files.json", f"{SOURCE}/{VERSION}/files.json.sig"]


def test_manifest_rejects_a_signed_document_for_another_version(monkeypatch, tmp_path):
    def fetch(_url, path):
        path.write_bytes(manifest.dump(document(version="v9.8.7")))
        return True
    monkeypatch.setattr(verify, "fetch", fetch)
    monkeypatch.setattr(manifest, "check_signature", Mock())
    with pytest.raises(manifest.BadSignature, match="names v9.8.7"):
        verify.Manifests(SOURCE, tmp_path / "signers", tmp_path).get(VERSION)


@pytest.mark.parametrize("count", [0, 1, 2])
def test_container_discovery_ignores_the_proxy_and_refuses_ambiguity(monkeypatch, count):
    rows = [container() for _ in range(count)]
    monkeypatch.setattr(verify.setup_detect, "containers", lambda _image: [{**container(), "proxy": True}, *rows])
    if count <= 1:
        assert verify.bot(IMAGE) is (rows[0] if rows else None)
    else:
        with pytest.raises(verify.Cannot, match="expected one Shazzzbot container"):
            verify.bot(IMAGE)


@pytest.mark.parametrize("label,digests", [(VERSION, [IMAGE]), ("", [IMAGE]), (VERSION, []),
                                          (VERSION, None), (VERSION, ""),
                                          (VERSION, ["ghcr.io/elsewhere/app@sha256:" + "b" * 64])])
def test_identity_uses_the_running_image_id_and_refuses_local_builds(monkeypatch, label, digests):
    row = container()
    row["labels"]["org.opencontainers.image.version"] = label
    run = Mock(side_effect=["sha256:running", "" if digests == "" else json.dumps(digests)])
    monkeypatch.setattr(verify, "_run", run)
    if label and digests == [IMAGE]:
        assert verify.identity(row, IMAGE) == (VERSION, IMAGE)
    else:
        with pytest.raises(verify.Cannot, match="local build"):
            verify.identity(row, IMAGE)
    assert run.call_args_list[1].args[0][-1] == "sha256:running"


@pytest.mark.parametrize("fail", [False, True])
def test_docker_cp_stream_is_parsed_without_container_execution_and_always_closed(monkeypatch, fail):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        member = tarfile.TarInfo("app/VERSION")
        member.size = 4
        archive.addfile(member, io.BytesIO(b"test"))
    stream.seek(0)
    process = Mock(stdout=stream)
    popen = Mock(return_value=process)
    monkeypatch.setattr(verify.subprocess, "Popen", popen)
    if fail:
        monkeypatch.setattr(manifest, "tar_files", Mock(side_effect=manifest.Invalid("bad archive")))
        with pytest.raises(manifest.Invalid, match="bad archive"):
            verify.app_files("test-container")
    else:
        assert verify.app_files("test-container") == {"app/VERSION": hashed(b"test")}
    assert popen.call_args.args[0] == ["docker", "cp", "test-container:/app", "-"]
    process.kill.assert_called_once_with()
    process.wait.assert_called_once_with(timeout=10)


@pytest.mark.parametrize("folder,mounts,expected", [
    ("/install", [], "/install"), ("", [], None),
    ("", [{"source": "/install/data.20000101-000000.123456789abc/data", "destination": "/data"}], "/install"),
    ("", [{"source": "/install/data.20000101-000000.123456789abc", "destination": "/run/shazzzbot-upgrade"}],
     "/install"),
    ("", [{"source": "/data", "destination": "/data"},
          {"source": "/install/config.toml", "destination": "/config/config.toml"}], "/install")])
def test_install_directory_comes_from_recorded_labels_or_config_mount(folder, mounts, expected):
    row = container(folder)
    row["mounts"] = mounts
    assert verify.install_dir(row) == (None if expected is None else Path(expected))


def test_verify_reports_wrong_committed_data_bind_without_modifying_it(tmp_path):
    from tests.test_setup_data import OWNER, make_data_generation, write_selection
    from tools.setup_data_consumer import selected

    legacy = tmp_path / "data"
    legacy.mkdir(mode=0o700)
    os.chown(legacy, 10001, -1)
    prior = selected(tmp_path, OWNER, 10001)
    active = make_data_generation(tmp_path, "data.20000101-000000.111111111111")
    write_selection(tmp_path, active, prior)
    row = container()
    row["labels"]["org.shazzzbot.install"] = OWNER
    row["mounts"] = [{"source": str(active.path(tmp_path)), "destination": "/data", "type": "bind", "writable": True},
                     {"source": str(tmp_path / active.name), "destination": "/run/shazzzbot-upgrade",
                      "type": "bind", "writable": False}]
    selected_bytes = (tmp_path / ".setup-data").read_bytes()
    assert verify.data_lines(tmp_path, row) == ["ok install data generation " + str(active.path(tmp_path))]
    row["mounts"][0]["source"] = str(legacy)
    assert verify.data_lines(tmp_path, row) == ["CHANGED install data generation"]
    row["mounts"].pop(0)
    assert verify.install_dir(row) == tmp_path
    assert verify.data_lines(tmp_path, row) == ["CHANGED install data generation"]
    assert (tmp_path / ".setup-data").read_bytes() == selected_bytes


@pytest.fixture
def helper(tmp_path, monkeypatch):
    home, hook = tmp_path / "helper", tmp_path / "hook"
    home.mkdir()
    hook.mkdir()
    with zipfile.ZipFile(home / "helper.pyz", "w") as archive:
        archive.writestr("VERSION", VERSION.removeprefix("v"))
        archive.writestr("TRUST_FORMAT", "1\n")
    (home / "helper-unraid.json").write_text(json.dumps({"version": VERSION}))
    (home / "shazzzbot-helper-unraid.py").write_bytes(b"entry")
    (home / "config.json").write_bytes(b'{"format":1}')
    body = hook_bytes(home, hook / "script", (home / "config.json").read_bytes(),
                      [hashlib.sha256((home / "helper.pyz").read_bytes()).hexdigest()])
    (hook / "script").write_bytes(body)
    monkeypatch.setattr(verify, "hook_text", lambda *_args: body)
    records = document((f"helper/{name}", hashed((home / name).read_bytes())) for name in manifest.HELPER_STATIC)
    store = Mock(get=Mock(return_value=records))
    return home, hook, store


@pytest.mark.parametrize("state", ["ok", "changed", "missing", "permission", "source_missing", "other_version",
                                    "extra", "symlink", "directory", "dangling", "hook_symlink", "hook_directory",
                                    "hook_fifo"])
def test_helper_files_and_generated_hook_report_integrity_and_skips(helper, monkeypatch, state):
    home, hook, store = helper
    own = VERSION
    if state == "changed":
        (hook / "script").write_bytes(b"tampered")
    elif state == "missing":
        (hook / "script").unlink()
    elif state == "source_missing":
        (home / "shazzzbot-helper-unraid.py").unlink()
    elif state == "permission":
        monkeypatch.setattr(verify, "hook_text", Mock(side_effect=PermissionError("needs root")))
    elif state == "other_version":
        own = "v9.8.7"
    elif state == "extra":
        (home / "unexpected.py").write_bytes(b"unexpected")
    elif state in {"symlink", "directory", "dangling"}:
        archive = home / "helper.pyz"
        archive.rename(home / "saved")
        if state == "directory":
            archive.mkdir()
        else:
            archive.symlink_to(home / ("saved" if state == "symlink" else "absent"))
    elif state in {"hook_symlink", "hook_directory", "hook_fifo"}:
        script = hook / "script"
        script.unlink()
        if state == "hook_symlink":
            target = hook / "target"
            target.write_bytes(b"rendered hook")
            script.symlink_to(target)
        elif state == "hook_directory":
            script.mkdir()
        else:
            os.mkfifo(script)
    lines = verify.helper_lines(store, home, hook, own)
    changed_hook = "CHANGED hook/script (invalid helper trust)"
    expected = {"ok": "ok hook/script", "changed": changed_hook, "missing": "MISSING hook/script",
                "permission": "SKIPPED hook/script (needs root)",
                "source_missing": "SKIPPED hook/script (helper source unavailable)",
                "other_version": f"SKIPPED hook/script (installed by {VERSION})",
                "extra": "EXTRA helper/unexpected.py", "hook_symlink": changed_hook,
                "hook_directory": changed_hook, "hook_fifo": changed_hook}.get(
                    state, "CHANGED helper/helper.pyz (not a regular file)")
    assert expected in lines
    if state == "ok":
        assert len(lines) == 4 and all(line.startswith("ok ") for line in lines)
        assert [call.args[0] for call in store.get.call_args_list] == [VERSION, VERSION]


def test_absent_helper_is_skipped(tmp_path):
    assert verify.helper_lines(Mock(), tmp_path, tmp_path, VERSION) == ["SKIPPED helper (not installed)"]


@pytest.mark.parametrize("runtime,bundle", [("bad", VERSION), (VERSION.removeprefix("v"), 7),
                                           (None, VERSION), ("1" * 33, VERSION)])
def test_invalid_helper_versions_are_not_treated_as_uninstalled(helper, runtime, bundle):
    home, hook, store = helper
    with zipfile.ZipFile(home / "helper.pyz", "w") as archive:
        archive.writestr("other" if runtime is None else "VERSION", runtime or "not a version")
    (home / "helper-unraid.json").write_text(json.dumps({"version": bundle}))
    with pytest.raises(verify.Cannot, match="version is unreadable"):
        verify.helper_lines(store, home, hook, VERSION)


def test_runtime_and_bundle_files_use_their_own_release_manifest(helper):
    home, hook, store = helper
    (home / "helper-unraid.json").write_text(json.dumps({"version": "v9.8.7"}))
    verify.helper_lines(store, home, hook, VERSION)
    assert [call.args[0] for call in store.get.call_args_list] == [VERSION, "v9.8.7"]


def test_helper_bundle_metadata_is_capped_before_json_parsing(helper):
    home, hook, store = helper
    (home / "helper-unraid.json").write_bytes(b" " * 65537)
    lines = verify.helper_lines(store, home, hook, VERSION)
    assert "CHANGED helper/helper-unraid.json (file exceeds the size limit)" in lines
    assert "SKIPPED hook/script (helper bundle unavailable)" in lines
    assert [call.args[0] for call in store.get.call_args_list] == [VERSION]


@pytest.mark.parametrize("metadata", [[], None])
def test_helper_bundle_metadata_requires_an_object(helper, metadata):
    home, hook, store = helper
    (home / "helper-unraid.json").write_text(json.dumps(metadata))
    with pytest.raises(verify.Cannot, match="version is unreadable"):
        verify.helper_lines(store, home, hook, VERSION)
    assert [call.args[0] for call in store.get.call_args_list] == [VERSION]


@pytest.mark.parametrize("state", ["missing", "ok", "unauthenticated", "failed"])
def test_github_checks_are_optional_not_integrity_failures(monkeypatch, state):
    monkeypatch.setattr(verify.shutil, "which", lambda _name: None if state == "missing" else "/bin/gh")
    def result(argv):
        if state == "unauthenticated" or state == "failed" and argv[1:3] != ["auth", "status"]:
            raise verify.Cannot("verification failed")
        return "ok"
    run = Mock(side_effect=result)
    monkeypatch.setattr(verify, "_run", run)
    lines = verify.github_lines(VERSION, IMAGE)
    expected = "ok " if state == "ok" else "FAILED " if state == "failed" else "UNAVAILABLE "
    assert all(line.startswith(expected) for line in lines)
    assert run.call_count == (0 if state == "missing" else 1 if state == "unauthenticated" else 3)
    if state == "ok":
        assert run.call_args.args[0][-1] == verify.WORKFLOW


@pytest.fixture
def installed(tmp_path, monkeypatch):
    monkeypatch.setattr(verify.setup_detect, "containers", lambda _image: [container()])
    monkeypatch.setattr(verify, "_run", Mock(side_effect=lambda argv: "image-id" if argv[1] == "inspect"
                                            else json.dumps([IMAGE])))
    monkeypatch.setattr(verify, "app_files", lambda _container: {"app/VERSION": hashed(b"test")})
    monkeypatch.setattr(verify.shutil, "which", lambda _name: None)
    release = document([("app/VERSION", hashed(b"test"))])
    def fetch(_url, path):
        path.write_bytes(manifest.dump(release))
        return True
    monkeypatch.setattr(verify, "fetch", fetch)
    monkeypatch.setattr(manifest, "check_signature", Mock())
    return arguments(tmp_path), release


@pytest.mark.parametrize("state,code", [("ok", 0), ("digest", 1), ("changed", 1), ("missing", 1),
                                       ("extra", 1), ("no_container", 2), ("two_containers", 2),
                                       ("local", 2), ("404", 2), ("bad_signature", 1), ("oserror", 2),
                                       ("bad_tar", 2), ("proxy", 0), ("proxy_absent", 0)])
def test_main_reports_real_integrity_failures_separately_from_unavailable_checks(
        installed, tmp_path, monkeypatch, capsys, state, code):
    argv, release = installed
    if state == "digest":
        release["image"] = IMAGE.replace("a" * 64, "b" * 64)
    elif state in {"changed", "missing", "extra"}:
        actual = {} if state == "missing" else {"app/VERSION": hashed(b"changed" if state == "changed" else b"test")}
        if state == "extra":
            actual["app/unexpected"] = hashed(b"extra")
        monkeypatch.setattr(verify, "app_files", lambda _container: actual)
    elif state in {"no_container", "two_containers"}:
        monkeypatch.setattr(verify.setup_detect, "containers", lambda _image: [] if state == "no_container" else [
            container(), container()])
    elif state == "local":
        monkeypatch.setattr(verify, "_run", lambda _argv: "")
    elif state == "404":
        monkeypatch.setattr(verify, "fetch", lambda *_args: False)
    elif state == "bad_signature":
        monkeypatch.setattr(manifest, "check_signature", Mock(side_effect=manifest.BadSignature("bad signature")))
    elif state == "oserror":
        monkeypatch.setattr(verify, "app_files", Mock(side_effect=PermissionError("cannot read")))
    elif state == "bad_tar":
        monkeypatch.setattr(verify, "app_files", Mock(side_effect=tarfile.ReadError("invalid tar")))
    elif state in {"proxy", "proxy_absent"}:
        monkeypatch.setattr(verify.setup_detect, "containers", lambda _image: [container(tmp_path)])
        if state == "proxy":
            proxy = tmp_path / "docker-proxy" / "haproxy.cfg"
            proxy.parent.mkdir()
            proxy.write_bytes(b"proxy")
            digest, size = hashed(b"proxy")
            release["files"].append({"path": "install/docker-proxy/haproxy.cfg", "sha256": digest, "bytes": size})
    assert verify.main(argv) == code
    captured = capsys.readouterr()
    if code == 0:
        assert captured.out.rstrip().endswith("PASS") and "UNAVAILABLE gh" in captured.out
        assert "SKIPPED helper (not installed)" in captured.out
    elif code == 1:
        assert captured.out.rstrip().endswith("FAIL")
    else:
        assert "cannot check:" in captured.err and "PASS" not in captured.out
    if state == "404":
        assert "no manifest published" in captured.err


@pytest.mark.parametrize("helper,code,result", [
    (["ok helper/helper.pyz", "SKIPPED hook/script (installed by v1.0.0)"], 2, "INCOMPLETE"),
    (["ok helper/helper.pyz", "SKIPPED hook/script (needs root)"], 2, "INCOMPLETE"),
    (["ok helper/helper.pyz", "SKIPPED hook/script (helper source unavailable)"], 2, "INCOMPLETE"),
    (["SKIPPED hook/script (needs root)", "CHANGED helper/config.json (flash pin mismatch)"], 1, "FAIL"),
    (["ok helper/helper.pyz", "ok hook/script"], 0, "PASS"),
])
def test_main_is_incomplete_when_the_hook_was_not_checked(installed, monkeypatch, capsys, helper, code, result):
    argv, _ = installed
    monkeypatch.setattr(verify, "helper_lines", lambda *_args: helper)
    assert verify.main(argv) == code
    out = capsys.readouterr().out
    assert out.rstrip().endswith(result) and (result == "PASS") == ("PASS" in out)
    assert "UNAVAILABLE gh" in out


def test_helper_only_verify_is_incomplete_with_a_different_installer_version(helper, tmp_path, monkeypatch, capsys):
    _, _, store = helper
    monkeypatch.setattr(verify.setup_detect, "containers", lambda _image: [])
    monkeypatch.setattr(verify, "Manifests", lambda *_args: store)
    argv = arguments(tmp_path)
    argv[-1] = "v0.0.0"
    assert verify.main(argv) == 2
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert "ok helper/helper.pyz" in lines
    assert lines[-2:] == [f"SKIPPED hook/script (installed by {VERSION})", "INCOMPLETE"]
    assert "PASS" not in lines and captured.err == ""


def test_module_entry_returns_the_cannot_check_exit_code(tmp_path, monkeypatch):
    monkeypatch.setattr(verify.setup_detect, "containers", lambda _image: [])
    monkeypatch.setattr(sys, "argv", ["setup_verify.py", *arguments(tmp_path)])
    with pytest.raises(SystemExit) as caught:
        runpy.run_module("tools.setup_verify", run_name="__main__")
    assert caught.value.code == 2


def test_main_rejects_symlinked_helper_archive_as_changed_instead_of_skipping(installed, tmp_path, capsys):
    argv, _release = installed
    home = tmp_path / "helper"
    home.mkdir()
    (home / "helper.pyz").symlink_to(home / "absent")
    assert verify.main(argv) == 1
    output = capsys.readouterr().out
    assert "CHANGED helper/helper.pyz" in output and output.rstrip().endswith("FAIL")


@pytest.mark.parametrize("evidence", ["helper/.identity.json", "helper/config.json", "hook/script"])
def test_main_fails_when_an_installed_helper_is_missing_its_archive(installed, tmp_path, capsys, evidence):
    argv, _ = installed
    path = tmp_path / evidence
    path.parent.mkdir()
    path.touch()
    assert verify.main(argv) == 1
    output = capsys.readouterr().out
    assert "MISSING helper/helper.pyz" in output
    assert output.rstrip().endswith("FAIL")


def test_main_cannot_check_a_helper_archive_without_read_access(installed, tmp_path, monkeypatch, capsys):
    argv, _release = installed
    home = tmp_path / "helper"
    home.mkdir()
    (home / "helper.pyz").write_bytes(b"unreadable")
    monkeypatch.setattr(verify.zipfile, "ZipFile", Mock(side_effect=PermissionError("needs root")))
    assert verify.main(argv) == 2
    output = capsys.readouterr()
    assert "cannot check:" in output.err and "PASS" not in output.out


@pytest.mark.parametrize("version", ["../../escape", "/tmp/escape", "", None, 7, "v1.2.3/extra"])
def test_download_versions_are_validated_before_paths_or_requests(tmp_path, monkeypatch, version):
    fetch = Mock(side_effect=AssertionError("invalid version reached downloader"))
    monkeypatch.setattr(verify, "fetch", fetch)
    with pytest.raises((verify.Cannot, manifest.Invalid), match="version"):
        verify.Manifests(SOURCE, tmp_path / "signers", tmp_path).get(version)
    fetch.assert_not_called()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("version", ["../../escape", "/tmp/escape", "", "v1.2.3/extra"])
def test_helper_bundle_versions_cannot_escape_the_download_directory(helper, version):
    home, hook, store = helper
    (home / "helper-unraid.json").write_text(json.dumps({"version": version}))
    with pytest.raises((verify.Cannot, manifest.Invalid), match="version"):
        verify.helper_lines(store, home, hook, VERSION)
    assert [call.args[0] for call in store.get.call_args_list] == [VERSION]


@pytest.mark.parametrize("name", ["helper-unraid.json", "shazzzbot-helper-unraid.py"])
@pytest.mark.parametrize("kind", ["symlink", "directory", "fifo", "socket"])
def test_nonregular_helper_metadata_and_source_are_changed_without_opening_them(helper, monkeypatch, name, kind):
    home, hook, store = helper
    file = home / name
    file.unlink()
    if kind == "symlink":
        target = home / "config.json"
        target.write_bytes(b"not a trusted release file")
        file.symlink_to(target)
    elif kind == "directory":
        file.mkdir()
    elif kind == "fifo":
        os.mkfifo(file)
    else:
        monkeypatch.chdir(home)
        with socket.socket(socket.AF_UNIX) as endpoint:
            endpoint.bind(name)
    lines = verify.helper_lines(store, home, hook, VERSION)
    assert any(line.startswith(f"CHANGED helper/{name}") for line in lines)
    assert "ok hook/script" not in lines


def test_helper_config_bytes_must_match_the_flash_pin(helper):
    home, hook, store = helper
    with (home / "config.json").open("ab") as stream:
        stream.write(b"\n")
    assert "CHANGED helper/config.json (flash pin mismatch)" in verify.helper_lines(store, home, hook, VERSION)


def test_hook_matches_the_bundle_installer_not_the_updated_runtime(helper, monkeypatch):
    home, hook, store = helper
    runtime = "v9.8.7"
    with zipfile.ZipFile(home / "helper.pyz", "w") as archive:
        archive.writestr("VERSION", runtime.removeprefix("v"))
        archive.writestr("TRUST_FORMAT", b"1\n")
    body = hook_bytes(home, hook / "script", (home / "config.json").read_bytes(),
                      [hashlib.sha256((home / "helper.pyz").read_bytes()).hexdigest()])
    (hook / "script").write_bytes(body)
    monkeypatch.setattr(verify, "hook_text", lambda *_args: body)
    assert "ok hook/script" in verify.helper_lines(store, home, hook, VERSION)
    lines = verify.helper_lines(store, home, hook, runtime)
    assert f"SKIPPED hook/script (installed by {VERSION})" in lines


def test_a_recorded_proxy_requires_its_static_configuration(installed, tmp_path, monkeypatch, capsys):
    argv, release = installed
    digest, size = hashed(b"proxy")
    release["files"].append({"path": "install/docker-proxy/haproxy.cfg", "sha256": digest, "bytes": size})
    monkeypatch.setattr(verify.setup_detect, "containers", lambda _image: [
        container(tmp_path), {**container(tmp_path), "proxy": True}])
    assert verify.main(argv) == 1
    output = capsys.readouterr().out
    assert "MISSING install/docker-proxy/haproxy.cfg" in output and output.rstrip().endswith("FAIL")


def test_authenticated_invalid_attestation_fails_the_whole_check(installed, monkeypatch, capsys):
    argv, _release = installed
    monkeypatch.setattr(verify.shutil, "which", lambda _name: "/bin/gh")
    original = verify._run
    def run(argv):
        if argv[:3] == ["gh", "attestation", "verify"]:
            raise verify.Cannot("invalid attestation")
        return "ok" if argv[0] == "gh" else original(argv)
    monkeypatch.setattr(verify, "_run", run)
    assert verify.main(argv) == 1
    output = capsys.readouterr().out
    assert "FAILED gh attestation" in output and output.rstrip().endswith("FAIL")


def test_helper_only_install_checks_without_inspecting_a_bot(helper, tmp_path, monkeypatch, capsys):
    home, _hook, store = helper
    release = store.get.return_value
    probes = Mock(return_value=[])
    monkeypatch.setattr(verify.setup_detect, "containers", probes)
    monkeypatch.setattr(verify, "_run", Mock(side_effect=AssertionError("must not inspect Docker image or run gh")))
    def fetch(_url, path):
        path.write_bytes(manifest.dump(release))
        return True
    monkeypatch.setattr(verify, "fetch", fetch)
    monkeypatch.setattr(manifest, "check_signature", Mock())
    assert verify.main(arguments(tmp_path)) == 0
    output = capsys.readouterr().out
    assert "ok helper/helper.pyz" in output and "ok hook/script" in output and output.rstrip().endswith("PASS")
    probes.assert_called_once_with(IMAGE)
    assert home.name == "helper"


@pytest.mark.parametrize("state", ["missing", "changed", "too_large"])
def test_unavailable_bundle_or_changed_source_never_produces_an_ok_hook(helper, state):
    home, hook, store = helper
    if state == "missing":
        (home / "helper-unraid.json").unlink()
        expected = "MISSING helper/helper-unraid.json"
    else:
        (home / "shazzzbot-helper-unraid.py").write_bytes(b"tampered" if state == "changed" else b"x" * 65537)
        expected = ("CHANGED helper/shazzzbot-helper-unraid.py" if state == "changed" else
                    "CHANGED helper/shazzzbot-helper-unraid.py (file exceeds the size limit)")
    lines = verify.helper_lines(store, home, hook, VERSION)
    assert expected in lines and "ok hook/script" not in lines


@pytest.mark.parametrize("state", ["ok", "oversize", "read_error"])
def test_safe_reader_closes_its_validated_descriptor_on_success_and_failure(tmp_path, monkeypatch, state):
    path = tmp_path / "payload"
    path.write_bytes(b"payload")
    opened = []
    original = verify.os.open
    def capture(*args):
        fd = original(*args)
        opened.append(fd)
        return fd
    monkeypatch.setattr(verify.os, "open", capture)
    if state == "read_error":
        stream = Mock()
        stream.read.side_effect = OSError("read failure")
        context = Mock()
        context.__enter__ = Mock(return_value=stream)
        context.__exit__ = Mock(return_value=False)
        monkeypatch.setattr(verify.os, "fdopen", lambda *_args, **_kwargs: context)
        with pytest.raises(OSError, match="read failure"):
            verify._read_file(path, 7)
    elif state == "oversize":
        with pytest.raises(verify.Changed, match="exceeds the size limit"):
            verify._read_file(path, 6)
    else:
        assert verify._read_file(path, 7) == b"payload"
    assert len(opened) == 1
    with pytest.raises(OSError):
        os.fstat(opened[0])


def test_helper_archive_size_cap_reports_changed_without_opening_the_zip(helper, monkeypatch):
    home, hook, store = helper
    monkeypatch.setattr(verify, "MAX_UPDATE", 8)
    zip_open = Mock(side_effect=AssertionError("oversized archive reached ZIP parser"))
    monkeypatch.setattr(verify.zipfile, "ZipFile", zip_open)
    assert verify.helper_lines(store, home, hook, VERSION) == [
        "CHANGED helper/helper.pyz (file exceeds the size limit)"]
    zip_open.assert_not_called()


def test_helper_only_changed_archive_is_a_failure_without_a_bot(installed, tmp_path, monkeypatch, capsys):
    argv, _release = installed
    monkeypatch.setattr(verify.setup_detect, "containers", lambda _image: [])
    home = tmp_path / "helper"
    home.mkdir()
    (home / "helper.pyz").mkdir()
    assert verify.main(argv) == 1
    output = capsys.readouterr().out
    assert "CHANGED helper/helper.pyz" in output and output.rstrip().endswith("FAIL")


def test_safe_reader_does_not_hide_permission_errors_on_regular_files(tmp_path, monkeypatch):
    path = tmp_path / "file"
    path.write_bytes(b"payload")
    monkeypatch.setattr(verify.os, "open", Mock(side_effect=PermissionError("read denied")))
    with pytest.raises(PermissionError, match="read denied"):
        verify._read_file(path, 8)


def test_safe_reader_preserves_an_ordinary_missing_path(tmp_path):
    with pytest.raises(FileNotFoundError):
        verify._read_file(tmp_path / "absent", 8)


@pytest.mark.parametrize("case", ["verified", "pending", "metadata", "permission", "missing",
                                   "empty-config", "oversized-config"])
def test_generation_verification_compares_the_pinned_release_and_ignores_the_editable_draft(
    tmp_path, monkeypatch, case,
):
    from shazzzbot.helper import footprint, generations
    from tools import build_helper, setup_files
    from tools.setup_schedule import generation_hook

    home, entry, release = (tmp_path / name for name in ("home", "entry", "release"))
    home.mkdir(mode=0o700)
    entry.mkdir(mode=0o700)
    hook = entry / "script"
    monkeypatch.setattr(footprint, "HOOK", hook)
    monkeypatch.setattr(footprint, "open_home", lambda path: setup_files.opened(path, directory=True))
    build_helper.bundle(release, VERSION, "a" * 40)
    archive, source, bundle = [(release / name).read_bytes() for name in manifest.HELPER_STATIC]
    digest = hashlib.sha256(archive).hexdigest()
    with footprint.open_home(home) as fd:
        if case in {"empty-config", "oversized-config"}:
            config = b"" if case == "empty-config" else b"x" * (footprint.MAX_BYTES + 1)
            with pytest.raises(ValueError, match=r"^invalid helper generation config size$"):
                generations.stage(fd, archive, config, digest, archive_format=2)
            assert not list(home.iterdir())
            return
        selected = generations.stage(fd, archive, b'{"format":1}', digest, archive_format=2, bundle=(source, bundle))
    owner = "a" * 32
    body = generation_hook(home, hook, source, owner, selected, None, pending=case == "pending")
    setup_files.write_safe(hook, body)
    identity = {"format": 1, "install_id": owner, "active": True,
                "hook": str(hook), "hook_sha256": hashlib.sha256(body).hexdigest()}
    setup_files.write_safe(home / ".identity.json", json.dumps(identity).encode())
    setup_files.write_safe(home / "config.json", b"unapproved draft")
    records = document((f"helper/{name}", hashed((release / name).read_bytes())) for name in manifest.HELPER_STATIC)
    store = Mock(get=Mock(return_value=records))
    folder = home / "generations" / selected["id"]
    metadata = folder / "helper-unraid.json"
    if case == "metadata":
        setup_files.write_safe(metadata, b'{"version":"invalid"}')
    elif case == "permission":
        original_open = os.open

        def open_generation_file(path, *args, **kwargs):
            if path == metadata.name and kwargs.get("dir_fd") is not None:
                raise PermissionError("fixture metadata is unreadable")
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(os, "open", open_generation_file)
    elif case == "missing":
        metadata.unlink()
    if case != "verified":
        expected = {
            "pending": "SKIPPED hook/script (helper generation recovery pending)",
            "metadata": "CHANGED helper/helper-unraid.json",
            "permission": "SKIPPED hook/script (needs root)",
            "missing": "MISSING helper generation files",
        }
        assert verify.helper_lines(store, home, entry, VERSION) == [expected[case]]
        store.get.assert_not_called()
        assert hook.read_bytes() == body and (home / "config.json").read_bytes() == b"unapproved draft"
        return
    assert set(verify.helper_lines(store, home, entry, VERSION)) == {
        "ok hook/script", "ok helper/helper.pyz", "ok helper/shazzzbot-helper-unraid.py",
        "ok helper/helper-unraid.json", "ok helper/config.json"}
    config = folder / "config.json"
    setup_files.write_safe(config, b"tampered")
    assert verify.helper_lines(store, home, entry, VERSION) == ["CHANGED hook/script (invalid helper generation trust)"]
