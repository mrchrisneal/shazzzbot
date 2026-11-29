import hashlib
import io
import json
import runpy
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from shazzzbot import __version__
from shazzzbot.helper.constants import VERSION
from tools import build_helper, release_check


@pytest.mark.parametrize("tag", [None, 1, "", "1.2.3", "v1.2", "v1.2.3.4", "v01.2.3", "v1.02.3", "v1.2.03",
                                  "v1.2.3-rc1", "v1.2.3+build", "v1.2.3\n", "v-1.2.3"])
def test_versions_reject_noncanonical_tags(tag):
    with pytest.raises(ValueError, match="canonical"):
        release_check.check_versions(tag, "1.2.3", "1.2.3", "1.2.3")


@pytest.mark.parametrize("versions", [("1.2.2", "1.2.3", "1.2.3"), ("1.2.3", "1.2.2", "1.2.3"),
                                       ("1.2.3", "1.2.3", "1.2.2"), (None, "1.2.3", "1.2.3")])
def test_versions_reject_each_mismatched_source(versions):
    with pytest.raises(ValueError, match="must agree"):
        release_check.check_versions("v1.2.3", *versions)


@pytest.mark.parametrize("version", ["0.0.0", "1.0.0", "10.20.30"])
def test_versions_admit_only_matching_release_artifacts(version):
    assert release_check.check_versions("v" + version, version, version, version) is None


def test_cli_versions_accept_valid_local_inputs():
    release_check.main(["versions", "v1.2.3", "1.2.3", "1.2.3", "1.2.3"])


@pytest.mark.parametrize("kind", ["versions", "json", "missing", "draft"])
def test_cli_refusals_exit_nonzero_with_a_clear_reason(tmp_path, capsys, kind):
    path = tmp_path / "draft.json"
    path.write_text("not json" if kind == "json" else "[]")
    args = ["versions", "v1.2.3", "1.2.3", "1.2.2", "1.2.3"] if kind == "versions" else \
        ["draft", str(path.with_name("missing") if kind == "missing" else path)]
    with pytest.raises(SystemExit) as error:
        release_check.main(args)
    assert error.value.code == 1
    assert "release check failed:" in capsys.readouterr().err


def test_script_entry_point_uses_the_same_admission_gate(monkeypatch):
    monkeypatch.setattr(sys, "argv", [release_check.__file__, "versions", "v1.2.3", "1.2.3", "1.2.3", "1.2.3"])
    runpy.run_path(release_check.__file__, run_name="__main__")


def test_bot_and_standalone_archive_use_one_lightweight_version_source(tmp_path):
    archive = tmp_path / "helper.pyz"
    build_helper.build(archive)
    root = Path(__file__).resolve().parent.parent
    for path, module, name in ((root, "shazzzbot", "__version__"), (archive, "helper", "VERSION")):
        probe = ("import sys; sys.path.insert(0,sys.argv[1]); "
                 f"from {module} import {name}; "
                 f"print({name}); "
                 "assert not any(n.endswith(('helper.server','helper.files','helper.process')) for n in sys.modules)")
        result = subprocess.run([sys.executable, "-I", "-B", "-c", probe, str(path)], cwd=tmp_path,
                                capture_output=True, text=True, timeout=10, check=True)
        assert result.stdout.strip() == __version__ == VERSION


def test_changing_only_the_canonical_file_changes_source_and_archive_versions(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    project = tmp_path / "project"
    helper = project / "shazzzbot/helper"
    helper.mkdir(parents=True)
    for name in ("__init__.py", "constants.py"):
        shutil.copyfile(root / "shazzzbot/helper" / name, helper / name)
    shutil.copyfile(root / "shazzzbot/__init__.py", project / "shazzzbot/__init__.py")
    monkeypatch.setattr(build_helper, "ROOT", project)
    for version in ("7.8.9", "7.8.10"):
        (project / "VERSION").write_text(version + "\n")
        archive = tmp_path / "helper.pyz"
        build_helper.build(archive, helper)
        for source, module, name in ((project, "shazzzbot", "__version__"), (archive, "helper", "VERSION")):
            command = ("import sys; sys.path.insert(0,sys.argv[1]); "
                       f"from {module} import {name}; print({name})")
            result = subprocess.run([sys.executable, "-I", "-B", "-c", command, str(source)], cwd=tmp_path,
                                    capture_output=True, text=True, timeout=10, check=True)
            assert result.stdout.strip() == version


@pytest.mark.parametrize("value", [b"1.0.0", b"1.0.0\n", b"0.0.0\n", b"10.20.30\n"])
def test_canonical_version_file_is_the_release_authority(tmp_path, value):
    path = tmp_path / "VERSION"
    path.write_bytes(value)
    assert release_check.version_file(path) == value.decode().rstrip("\n")


@pytest.mark.parametrize("value", [b"", b"v1.0.0\n", b"01.0.0\n", b"1.0.0 \n", b"1.0.0\r\n",
                                  b"1.0.0\n\n", b"1.0\n", b"1.0.0-rc1\n", b"1.0.0\xff"])
def test_version_file_rejects_noncanonical_contents(tmp_path, value):
    path = tmp_path / "VERSION"
    path.write_bytes(value)
    with pytest.raises(ValueError):
        release_check.version_file(path)


def test_changelog_notes_include_only_the_exact_plain_version_section():
    text = "# Changes\n\n## Unreleased\n\nFuture.\n\n## 1.0.0\n\nReleased.\n\n### Details\n- Safe.\n\n## 0.9.0\nOld.\n"
    assert release_check.notes(text, "v1.0.0") == "Released.\n\n### Details\n- Safe.\n"
    assert release_check.notes("## 1.0.0\nFinal without newline", "v1.0.0") == "Final without newline\n"


@pytest.mark.parametrize("text", ["## [1.0.0]\nWrong heading.\n", "## 0.1.0\nOther.\n",
                                 "## 1.0.0\n\n## 0.9.0\nOther.\n",
                                 "## 1.0.0\nFirst.\n## 1.0.0\nSecond.\n"])
def test_missing_duplicate_and_empty_release_notes_refuse(text):
    with pytest.raises(ValueError, match="CHANGELOG"):
        release_check.notes(text, "v1.0.0")


@pytest.fixture
def assets(tmp_path):
    root, downloaded = tmp_path / "local", tmp_path / "downloaded"
    root.mkdir()
    downloaded.mkdir()
    records = []
    for name in release_check.FINAL:
        data = ("verified content for " + name).encode()
        (root / name).write_bytes(data)
        if name in release_check.DRAFT:
            (downloaded / name).write_bytes(data)
        records.append({"name": name, "size": len(data), "state": "uploaded"})
    return root, downloaded, {"draft": True, "assets": records[:len(release_check.DRAFT)]}


def test_draft_assets_and_downloaded_bytes_must_all_match(assets):
    root, downloaded, value = assets
    release_check.check_draft(value)
    release_check.check_assets(value, root)
    release_check.check_downloads(root, downloaded)


def test_final_mode_requires_both_signatures_and_draft_mode_refuses_them(assets, tmp_path):
    root, downloaded, value = assets
    with pytest.raises(ValueError, match="11 expected"):
        release_check.check_assets(value, root, release_check.FINAL)
    signed = {"draft": True, "assets": [*value["assets"], *[
        {"name": name, "size": (root / name).stat().st_size, "state": "uploaded"}
        for name in release_check.FINAL[len(release_check.DRAFT):]]]}
    release_check.check_assets(signed, root, release_check.FINAL)
    with pytest.raises(ValueError, match="9 expected"):
        release_check.check_assets(signed, root)
    for name in release_check.FINAL[len(release_check.DRAFT):]:
        shutil.copy(root / name, downloaded / name)
    release_check.check_downloads(root, downloaded, release_check.FINAL)
    with pytest.raises(ValueError, match="names"):
        release_check.check_downloads(root, downloaded)
    assert "files.json.sig" not in release_check.DRAFT and "files.json" in release_check.DRAFT


@pytest.mark.parametrize("value", [None, [], {}, {"draft": False}, {"draft": 1}, {"draft": "true"}])
def test_published_or_malformed_release_is_never_modified(value):
    with pytest.raises(ValueError, match="remain a draft"):
        release_check.check_draft(value)


@pytest.mark.parametrize("records", [None, {}, [], [None], [1] * 9, [{}] * 9,
                                    [{"name": "extra"}] * 9])
def test_remote_assets_require_exact_names_and_count(assets, records):
    root, _, value = assets
    value["assets"] = records
    with pytest.raises(ValueError, match="assets|asset"):
        release_check.check_assets(value, root)


def test_remote_duplicate_asset_is_refused(assets):
    root, _, value = assets
    value["assets"][-1] = value["assets"][0]
    with pytest.raises(ValueError, match="duplicate"):
        release_check.check_assets(value, root)


def test_current_draft_requires_the_bootstrap(assets):
    root, downloaded, value = assets
    value["assets"] = [row for row in value["assets"] if row["name"] != "shazzzbot.sh"]
    (downloaded / "shazzzbot.sh").unlink()
    with pytest.raises(ValueError, match="exactly the 9 expected assets"):
        release_check.check_assets(value, root)
    with pytest.raises(ValueError, match="downloaded release assets do not match the expected names"):
        release_check.check_downloads(root, downloaded)


@pytest.mark.parametrize("with_sbom", [False, True], ids=["nine-assets", "ten-assets"])
def test_downloads_accepts_explicit_legacy_asset_sets(assets, with_sbom):
    root, downloaded, _ = assets
    for name in ("files.json.sig", "SHA256SUMS.sig"):
        shutil.copy(root / name, downloaded / name)
    (downloaded / "shazzzbot.sh").unlink()
    if not with_sbom:
        (downloaded / "runtime.cdx.json").unlink()
    mode = "--legacy-sbom" if with_sbom else "--legacy"
    assert len(list(downloaded.iterdir())) == (10 if with_sbom else 9)
    release_check.main(["downloads", str(root), str(downloaded), mode])
    with pytest.raises(ValueError, match="downloaded release assets do not match the expected names"):
        release_check.check_downloads(root, downloaded, release_check.FINAL)


def test_bootstrap_checksum_dispatch_prints_only_a_verified_asset_name(tmp_path, capsys):
    sums = tmp_path / "SHA256SUMS"
    sums.write_text("")
    release_check.main(["bootstrap", str(sums), "--optional"])
    assert capsys.readouterr().out == ""
    bootstrap = tmp_path / "shazzzbot.sh"
    bootstrap.write_bytes(b"verified bootstrap\n")
    sums.write_text(f"{hashlib.sha256(bootstrap.read_bytes()).hexdigest()}  shazzzbot.sh\n")
    release_check.main(["bootstrap", str(sums)])
    assert capsys.readouterr().out == "shazzzbot.sh\n"


@pytest.mark.parametrize("case", ["missing", "wrong-digest", "symlink", "unsigned-symlink", "duplicate"])
def test_bootstrap_must_be_a_regular_file_with_one_matching_checksum(tmp_path, case):
    sums = tmp_path / "SHA256SUMS"
    row = f"{hashlib.sha256(b'bootstrap').hexdigest()}  shazzzbot.sh\n"
    sums.write_text(row * {"duplicate": 2, "unsigned-symlink": 0}.get(case, 1))
    bootstrap = tmp_path / "shazzzbot.sh"
    if case in {"symlink", "unsigned-symlink"}:
        target = tmp_path / "other"
        if case == "symlink":
            target.write_bytes(b"bootstrap")
        bootstrap.symlink_to(target)
    elif case != "missing":
        bootstrap.write_bytes(b"wrong" if case == "wrong-digest" else b"bootstrap")
    with pytest.raises(ValueError, match=r"^SHA256SUMS must have one matching shazzzbot\.sh entry$"):
        release_check.check_bootstrap(sums, optional=True)


def test_bootstrap_rejects_oversized_checksum_list(tmp_path, monkeypatch):
    sums = tmp_path / "SHA256SUMS"
    sums.write_bytes(b"x" * 9)
    monkeypatch.setattr(release_check, "MAX_SBOM", 8)
    with pytest.raises(ValueError, match=r"^SHA256SUMS is too large to check shazzzbot\.sh$"):
        release_check.check_bootstrap(sums)


@pytest.mark.parametrize("field,bad", [("size", True), ("size", "10"), ("size", 0), ("size", 1),
                                      ("state", "new"), ("state", None)])
def test_remote_assets_require_uploaded_state_and_matching_size(assets, field, bad):
    root, _, value = assets
    value["assets"][0][field] = bad
    with pytest.raises(ValueError, match="size or upload state"):
        release_check.check_assets(value, root)


def test_empty_local_artifact_cannot_be_published(assets):
    root, _, value = assets
    (root / release_check.DRAFT[0]).write_bytes(b"")
    value["assets"][0]["size"] = 0
    with pytest.raises(ValueError, match="size or upload state"):
        release_check.check_assets(value, root)


@pytest.mark.parametrize("problem", ["missing", "extra", "tampered"])
def test_remote_download_is_rejected_before_publish_when_incomplete_or_changed(assets, problem):
    root, downloaded, _ = assets
    first = downloaded / release_check.DRAFT[0]
    if problem == "missing":
        first.unlink()
    elif problem == "extra":
        (downloaded / "unexpected").write_bytes(b"extra")
    else:
        first.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="names|SHA-256"):
        release_check.check_downloads(root, downloaded)


def test_new_cli_commands_validate_local_release_before_publication(assets, tmp_path, capsys):
    root, downloaded, value = assets
    info = tmp_path / "release-info.json"
    info.write_text(json.dumps(value))
    version = tmp_path / "VERSION"
    version.write_text("1.0.0\n")
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## 1.0.0\n\nExact notes.\n")
    release_check.main(["version", str(version)])
    release_check.main(["notes", "v1.0.0", str(changelog)])
    assert capsys.readouterr().out == "1.0.0\nExact notes.\n"
    release_check.main(["draft", str(info)])
    release_check.main(["assets", str(info), str(root), "--draft"])
    release_check.main(["downloads", str(root), str(downloaded), "--draft"])
    shutil.rmtree(downloaded)
    with pytest.raises(SystemExit) as error:
        release_check.main(["downloads", str(root), str(downloaded), "--draft"])
    assert error.value.code == 1


def _source(path, files, size=1):
    with tarfile.open(path, "w:gz") as archive:
        top = tarfile.TarInfo("shazzzbot")
        top.type = tarfile.DIRTYPE
        archive.addfile(top)
        for index in range(files):
            item = tarfile.TarInfo(f"shazzzbot/f{index}")
            item.size = size
            archive.addfile(item, io.BytesIO(b"x" * size))
    return path


def test_source_archive_limits(tmp_path, monkeypatch):
    path = _source(tmp_path / "source.tar.gz", 3, 4)
    release_check.check_source(path)
    monkeypatch.setattr(release_check, "MAX_FILES", 2)
    with pytest.raises(ValueError, match="unpacks to 3 files"):
        release_check.check_source(path)
    monkeypatch.setattr(release_check, "MAX_FILES", 3)
    monkeypatch.setattr(release_check, "MAX_SOURCE", 11)
    with pytest.raises(ValueError, match="12 bytes"):
        release_check.check_source(path)
    monkeypatch.setattr(release_check, "MAX_DOWNLOAD", 10)
    with pytest.raises(ValueError, match="setup downloads at most 10"):
        release_check.check_source(path)


def test_source_command_fails_closed_on_a_bad_archive(tmp_path, capsys):
    bad = tmp_path / "source.tar.gz"
    bad.write_bytes(b"not a tarball")
    with pytest.raises(SystemExit) as raised:
        release_check.main(["source", str(bad)])
    assert raised.value.code == 1 and "release check failed" in capsys.readouterr().err
    release_check.main(["source", str(_source(tmp_path / "ok.tar.gz", 1))])


@pytest.fixture
def runtime_sbom(tmp_path):
    path = tmp_path / release_check.SBOM
    path.write_text(json.dumps({"bomFormat": "CycloneDX", "components": [
        {"type": "operating-system", "name": "debian"},
        {"purl": "pkg:deb/debian/libc6@2.41"}, {"purl": "pkg:pypi/pytest@8.0.0"},
    ]}))
    return path


def test_runtime_sbom_cli_validates_the_inventory_and_optional_checksum(runtime_sbom):
    sums = runtime_sbom.with_name("SHA256SUMS")
    digest = hashlib.sha256(runtime_sbom.read_bytes()).hexdigest()
    sums.write_text(f"{'a' * 64}  files.json\n{digest}  {runtime_sbom.name}\n")
    release_check.main(["sbom", str(runtime_sbom)])
    release_check.main(["sbom", str(runtime_sbom), "--checksums", str(sums)])


@pytest.mark.parametrize(("raw", "reason"), [
    (None, "No such file"),
    (b"", "invalid JSON"),
    (b"\xff", "invalid JSON"),
    (b"[]", "CycloneDX object"),
    (b'{"bomFormat": "CycloneDX", "components": NaN}', "invalid JSON"),
    (b'{"bomFormat": "CycloneDX", "components": []}', "no components"),
    (b'{"bomFormat": "CycloneDX", "components": [null]}', "invalid component"),
    (b'{"bomFormat": "CycloneDX", "components": [{"purl": "pkg:deb/"}]}', "invalid package URL"),
    (b'{"bomFormat": "CycloneDX", "components": [{"purl": "pkg:deb/debian/libc6"}]}', "Debian and PyPI"),
    (b'{"bomFormat": "CycloneDX", "components": [{"purl": "pkg:pypi/pytest"}]}', "Debian and PyPI"),
])
def test_invalid_runtime_sbom_fails_closed(tmp_path, capsys, raw, reason):
    path = tmp_path / release_check.SBOM
    if raw is not None:
        path.write_bytes(raw)
    with pytest.raises(SystemExit) as raised:
        release_check.main(["sbom", str(path)])
    assert raised.value.code == 1
    assert reason in capsys.readouterr().err


def test_oversized_runtime_sbom_is_rejected_before_parsing(runtime_sbom, monkeypatch):
    monkeypatch.setattr(release_check, "MAX_SBOM", runtime_sbom.stat().st_size - 1)
    with pytest.raises(ValueError, match="SBOM exceeds"):
        release_check.check_sbom(runtime_sbom)


def test_oversized_runtime_sbom_checksums_are_rejected(runtime_sbom, monkeypatch):
    raw = runtime_sbom.read_bytes()
    limit = len(raw)
    monkeypatch.setattr(release_check, "MAX_SBOM", limit)
    sums = runtime_sbom.with_name("SHA256SUMS")
    digest = hashlib.sha256(raw).hexdigest()
    sums.write_text(f"{'a' * 64}  files.json\n" * (limit // 64 + 1) + f"{digest}  {runtime_sbom.name}\n")
    with pytest.raises(ValueError, match=r"^SHA256SUMS is too large to check the runtime SBOM$"):
        release_check.check_sbom(runtime_sbom, sums)


def test_recursive_runtime_sbom_is_rejected_as_invalid_json(runtime_sbom, monkeypatch):
    def too_deep(*_args, **_kwargs):
        raise RecursionError

    monkeypatch.setattr(release_check.json, "loads", too_deep)
    with pytest.raises(ValueError, match=r"^runtime SBOM is invalid JSON$"):
        release_check.check_sbom(runtime_sbom)


@pytest.mark.parametrize("purl", [42, "pypi/pytest"], ids=["wrong-type", "wrong-prefix"])
def test_runtime_sbom_rejects_invalid_package_url(runtime_sbom, purl):
    bom = json.loads(runtime_sbom.read_bytes())
    bom["components"].append({"purl": purl})
    runtime_sbom.write_text(json.dumps(bom))
    with pytest.raises(ValueError, match=r"^runtime SBOM contains an invalid package URL$"):
        release_check.check_sbom(runtime_sbom)


@pytest.mark.parametrize("change", ["missing", "duplicate", "changed", "malformed"])
def test_the_signing_input_requires_exactly_one_matching_sbom_checksum(runtime_sbom, change):
    sums = runtime_sbom.with_name("SHA256SUMS")
    digest = hashlib.sha256(runtime_sbom.read_bytes()).hexdigest()
    entry = f"{digest}  {runtime_sbom.name}\n"
    rows = {
        "missing": f"{digest}  files.json\n",
        "duplicate": entry * 2,
        "changed": f"{'0' * 64}  {runtime_sbom.name}\n",
        "malformed": entry + f"bad  {runtime_sbom.name}\n",
    }
    sums.write_text(rows[change])
    with pytest.raises(ValueError, match="invalid SHA256SUMS|one matching runtime SBOM"):
        release_check.check_sbom(runtime_sbom, sums)
