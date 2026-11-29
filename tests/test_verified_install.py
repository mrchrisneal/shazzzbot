import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tomllib
from pathlib import Path

import pytest

from shazzzbot import schema

ROOT = Path(__file__).resolve().parents[1]
NAMESPACE = "shazzzbot-release"
REPO = "https://github.com/mrchrisneal/shazzzbot/releases"
TOOLS = ("bash", "tar", "gzip", "ssh-keygen", "sha256sum", "grep", "cut", "mktemp", "mkdir", "cat")


def signer():
    return next(line for line in (ROOT / "release-signers").read_text().splitlines()
                if line and not line.startswith("#"))


def run(argv, *, check=False, **kwargs):
    return subprocess.run(argv, check=check, capture_output=True, text=True, timeout=15, **kwargs)


def test_bootstrap_pins_the_release_signer():
    script = (ROOT / "shazzzbot.sh").read_text()
    assert f"SIGNER='{signer()}'" in script
    assert script.rstrip().endswith('main "$@"')


def test_every_copy_of_the_install_and_upgrade_commands_agrees(tmp_path):
    from shazzzbot import paging
    from tests.botkit import make_bot

    readme = (ROOT / "README.md").read_text()
    lines = [line.strip() for line in readme.splitlines() if line.strip().startswith(schema.BOOTSTRAP)]
    install, update = f"{schema.BOOTSTRAP} install", schema.update_command()
    assert lines == [install, update]
    assert f"`{update}`" in (ROOT / "CHANGELOG.md").read_text()
    example = schema.SCHEMAS["config"]["node_updates"].example["bot"]["command"]
    config_line = next(line.removeprefix("# ") for line in (ROOT / "config.example.toml").read_text().splitlines()
                       if line.startswith('# command = "d='))
    generated = json.loads((ROOT / "docs/demo/schema.json").read_text())
    assert example == update == tomllib.loads(config_line)["command"]
    assert generated["sections"]["config"]["node_updates"]["example"]["bot"]["command"] == update
    key = tmp_path / "release.pub"
    key.write_text(signer().split(" ", 2)[2] + "\n")
    fingerprint = run(["ssh-keygen", "-lf", str(key)], check=True).stdout.split()[1]
    assert fingerprint in readme
    bot = make_bot(tmp_path, node_updates={"bot": {"hostname": "h" * 253, "command": update}})
    try:
        report = bot.update_report(bot.node_inventory()[0])
        assert f"```\n{update}\n```" in report and paging.units(report) <= 2000
    finally:
        bot.history.close()
        bot.app_history.close()


CURL = r"""#!/bin/sh
printf '%s\n' "$*" >> "$CURL_LOG"
case "$*" in *"%{url_effective} REPO/latest") printf '%s' "${LATEST_URL:-REPO/tag/v1.2.3}"; exit 0;; esac
early=0
rc=0
for item do
  case "$item" in
    --fail-early) early=1 ;;
    REPO/download/*)
      if cp "$ASSETS/${item#REPO/download/}" . 2>/dev/null; then rc=0; else rc=22; [ "$early" = 0 ] || exit 22; fi ;;
    https://*) exit 6 ;;
  esac
done
exit "$rc"
""".replace("REPO", REPO)


@pytest.fixture
def release(tmp_path):
    assets, work, bins = [tmp_path / name for name in ("assets", "work", "bin")]
    for path in (assets, work, bins):
        path.mkdir()
    key = tmp_path / "key"
    run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    pinned = f'{NAMESPACE} namespaces="{NAMESPACE}" ' + key.with_suffix(".pub").read_text().strip()
    script = tmp_path / "shazzzbot.sh"
    script.write_text((ROOT / "shazzzbot.sh").read_text().replace(signer(), pinned))
    setup = b'printf "%s\\0" "$@" > "$RESULT"\n'
    digests = {}
    for tag in ("v1.2.3", "v1.2.0"):
        folder = assets / tag
        folder.mkdir()
        with tarfile.open(folder / "source.tar.gz", "w:gz") as archive:
            entry = tarfile.TarInfo("source/setup.sh")
            entry.size = len(setup)
            archive.addfile(entry, io.BytesIO(setup))
        digests[tag] = hashlib.sha256((folder / "source.tar.gz").read_bytes()).hexdigest()
        sign(key, folder, f"{digests[tag]}  source.tar.gz\n")
    curl = bins / "curl"
    curl.write_text(CURL)
    curl.chmod(0o700)
    env = {**os.environ, "PATH": str(bins) + os.pathsep + os.environ["PATH"], "TMPDIR": str(work),
           "ASSETS": str(assets), "RESULT": str(tmp_path / "result"), "CURL_LOG": str(tmp_path / "curl.log")}
    return {"assets": assets, "work": work, "bins": bins, "key": key, "script": script, "digests": digests,
            "env": env, "result": tmp_path / "result", "log": tmp_path / "curl.log"}


def sign(key, folder, text):
    (folder / "SHA256SUMS").write_text(text)
    (folder / "SHA256SUMS.sig").unlink(missing_ok=True)
    run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", NAMESPACE, str(folder / "SHA256SUMS")], check=True)


def bootstrap(release, *args, env=None):
    return run(["bash", str(release["script"]), *args], cwd=release["work"].parent, env=env or release["env"])


def requests(release):
    if not release["log"].exists():
        return []
    return [[word for word in line.split() if word.startswith("https://")]
            for line in release["log"].read_text().splitlines()]


def downloads(tag):
    return [f"{REPO}/download/{tag}/{name}" for name in ("source.tar.gz", "SHA256SUMS", "SHA256SUMS.sig")]


@pytest.mark.parametrize(("args", "expected"), [
    (["install"], ["--source-sha256", "{v1.2.3}"]),
    (["upgrade"], ["--upgrade", "--source-sha256", "{v1.2.3}"]),
    (["verify"], ["--verify"]),
    (["verify", "--version", "v1.2.0"], ["--verify"]),
    (["uninstall", "--helper-only", "-n"], ["--uninstall", "--helper-only", "-n"]),
    (["recover", "--role", "bot", "--yes"], ["--recover", "--role", "bot", "--yes"]),
    (["recover", "--version", "v1.2.0", "--role", "bot"], ["--recover", "--role", "bot"]),
    (["uninstall", "--version", "v1.2.0"], ["--uninstall"]),
    (["install", "--role", "relay", "--dir", "/mnt/x y", "--dry-run"],
     ["--source-sha256", "{v1.2.3}", "--role", "relay", "--dir", "/mnt/x y", "--dry-run"]),
    (["upgrade", "--version", "v1.2.0", "--helper"],
     ["--upgrade", "--source-sha256", "{v1.2.0}", "--helper", "--version", "v1.2.0"]),
    (["install", "--helper-only", "--helper-bundle", "/b"], ["--helper-only", "--helper-bundle", "/b"]),
    (["install", "--relay-allow", "--upgrade"], ["--source-sha256", "{v1.2.3}", "--relay-allow", "--upgrade"]),
])
def test_bootstrap_verifies_then_runs_setup_with_the_mapped_arguments(release, args, expected):
    result = bootstrap(release, *args)
    assert result.returncode == 0, result.stderr
    digests = {"{" + tag + "}": digest for tag, digest in release["digests"].items()}
    assert release["result"].read_bytes().split(b"\0")[:-1] == [digests.get(a, a).encode() for a in expected]
    folder, = release["work"].iterdir()
    assert (folder / "src/setup.sh").is_file() and (folder / "source.sum").is_file()
    assert oct(folder.stat().st_mode & 0o777) == "0o700"
    tag = "v1.2.0" if "v1.2.0" in args else "v1.2.3"
    latest = [] if tag == "v1.2.0" else [[f"{REPO}/latest"]]
    assert requests(release) == [*latest, downloads(tag)]
    assert f"Release {tag} verified" in result.stdout


@pytest.mark.parametrize(("case", "message"), [
    ("signature", "signature check failed"),
    ("both", "signature check failed"),
    ("hash", "source.tar.gz hash check failed"),
    ("missing", "SHA256SUMS must list source.tar.gz once"),
    ("conflicting", "SHA256SUMS must list source.tar.gz once"),
    ("badrow", "bad source.tar.gz row"),
    ("tampered", "signature check failed"),
    ("interrupted", "download of release v1.2.3 failed"),
    ("first", "download of release v1.2.3 failed"),
    ("middle", "download of release v1.2.3 failed"),
    ("host", "unexpected latest release address"),
    ("tag", "unexpected latest release address"),
    ("old", "release v1.0.0 is older than v1.1.0"),
])
def test_bootstrap_refuses_a_release_that_does_not_verify(release, case, message):
    folder, env = release["assets"] / "v1.2.3", dict(release["env"])
    digest = release["digests"]["v1.2.3"]
    if case == "signature":
        (folder / "SHA256SUMS.sig").write_text("not a signature\n")
    elif case == "both":
        (folder / "SHA256SUMS.sig").write_text("not a signature\n")
        (folder / "source.tar.gz").write_bytes(b"not the signed archive")
    elif case == "hash":
        sign(release["key"], folder, "0" * 64 + "  source.tar.gz\n")
    elif case == "missing":
        sign(release["key"], folder, f"{digest}  other.tar.gz\n")
    elif case == "conflicting":
        sign(release["key"], folder, f"{digest}  source.tar.gz\n" + "0" * 64 + "  source.tar.gz\n")
    elif case == "badrow":
        sign(release["key"], folder, f"{digest.upper()}  source.tar.gz\n")
    elif case == "tampered":
        (folder / "SHA256SUMS").write_text(f"{digest}  source.tar.gz\ntampered\n")
    elif case == "interrupted":
        (folder / "SHA256SUMS.sig").unlink()
    elif case == "first":
        (folder / "source.tar.gz").unlink()
    elif case == "middle":
        (folder / "SHA256SUMS").unlink()
    elif case == "host":
        env["LATEST_URL"] = "https://github.com/someone/shazzzbot/releases/tag/v1.2.3"
    elif case == "tag":
        env["LATEST_URL"] = f"{REPO}/tag/v01.2.3"
    else:
        env["LATEST_URL"] = f"{REPO}/tag/v1.0.0"
    result = bootstrap(release, "install", env=env)
    assert result.returncode == 2 and "shazzzbot.sh: " in result.stderr and message in result.stderr
    assert not release["result"].exists()
    assert not any(release["work"].glob("*/src"))
    if case in ("host", "tag", "old"):
        assert requests(release) == [[f"{REPO}/latest"]]


def test_bootstrap_stops_when_it_cannot_make_its_directory(release, tmp_path):
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "mktemp").write_text("#!/bin/sh\nexit 1\n")
    (broken / "mktemp").chmod(0o700)
    env = {**release["env"], "PATH": f"{broken}{os.pathsep}{release['env']['PATH']}"}
    result = bootstrap(release, "install", env=env)
    assert result.returncode == 2 and "cannot create a private setup directory" in result.stderr
    assert requests(release) == [[f"{REPO}/latest"]]
    assert sorted(path.name for path in tmp_path.iterdir()) == ["assets", "bin", "broken", "curl.log", "key",
                                                                 "key.pub", "shazzzbot.sh", "work"]


def test_the_one_line_command_runs_nothing_when_mktemp_fails(release, tmp_path):
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "mktemp").write_text("#!/bin/sh\nexit 1\n")
    (broken / "mktemp").chmod(0o700)
    env = {**release["env"], "PATH": f"{broken}{os.pathsep}{release['env']['PATH']}"}
    result = run(["bash", "-c", schema.BOOTSTRAP + " install"], cwd=tmp_path, env=env)
    assert result.returncode != 0 and requests(release) == []
    assert not release["result"].exists()


@pytest.mark.parametrize(("args", "message"), [
    ([], "Usage: bash shazzzbot.sh COMMAND"),
    (["reinstall"], "unknown command: reinstall"),
    (["install", "--upgrade"], "--upgrade is set by the command"),
    (["install", "--verify"], "--verify is set by the command"),
    (["install", "--uninstall"], "--uninstall is set by the command"),
    (["verify", "--recover"], "--recover is set by the command"),
    (["upgrade", "--source-sha256", "0" * 64], "--source-sha256 is set by the command"),
    (["install", "--version", "1.2.0"], "--version must be vX.Y.Z"),
    (["install", "--version", "v1.0.5"], "release v1.0.5 is older than v1.1.0"),
    (["recover", "--version", "v0.9.0"], "release v0.9.0 is older than v1.1.0"),
    (["install", "--version", ""], "--version needs a value"),
    (["install", "--version"], "--version needs a value"),
    (["install", "--helper-only", "--helper-bundle", ""], "--helper-bundle needs a value"),
    (["install", "--dir"], "--dir needs a value"),
])
def test_bootstrap_rejects_bad_arguments_before_any_download(release, args, message):
    result = bootstrap(release, *args)
    assert result.returncode == 2 and message in result.stderr
    assert requests(release) == [] and not any(release["work"].iterdir()) and not release["result"].exists()


def test_bootstrap_help_needs_no_download(release):
    result = bootstrap(release, "help")
    assert result.returncode == 0 and "bash shazzzbot.sh install --help" in result.stdout
    assert requests(release) == [] and not any(release["work"].iterdir())


def test_bootstrap_names_every_missing_tool(release, tmp_path):
    only = tmp_path / "only"
    only.mkdir()
    for tool in TOOLS:
        if tool != "sha256sum":
            (only / tool).symlink_to(shutil.which(tool))
    (only / "curl").symlink_to(release["bins"] / "curl")
    result = bootstrap(release, "install", env={**release["env"], "PATH": str(only)})
    assert result.returncode == 2 and "install these tools first: sha256sum" in result.stderr
    assert requests(release) == [] and not any(release["work"].iterdir())


def test_bootstrap_has_no_partial_run_and_reads_no_curlrc():
    script = (ROOT / "shazzzbot.sh").read_text()
    assert re.search(r"(?m)^main\(\) \{$", script) and script.count('main "$@"') == 1
    assert "curl -q " in script and "--proto '=https' --proto-redir '=https'" in script
    assert "--fail-early --remote-name-all" in script
