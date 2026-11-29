import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tests import setup_shkit
from tests.setup_shkit import (
    APP_ID,
    AUDIT,
    COMMANDS,
    GUILD,
    RELAY_ANSWERS,
    RELAY_LOG,
    ROOT,
    SCRIPTS,
    STATUS,
    TOKEN,
    app_file,
    backups,
    bot,
    calls,
    checkout,
    relay_lines,
    run,
    runtime_app,
    runtime_metadata,
    seed_relay_files,
    source_tar,
)

pytestmark = setup_shkit.pytestmark


def test_verify_executes_the_read_only_verifier_before_lock_or_wizard(env):
    root = Path(env["STUB_ROOT"])
    recorded = root / "verify.argv"
    python = root / "bin/python3"
    python.write_text(
        "#!/bin/bash\n"
        'if [[ "${3:-}" == */tools/setup_verify.py ]]; then\n'
        '  printf "%s\\0" "$@" > "$VERIFY_ARGV"\n'
        "  exit 17\n"
        "fi\n"
        f'exec "{sys.executable}" "$@"\n')
    python.chmod(0o755)
    env["VERIFY_ARGV"] = str(recorded)
    env["SHAZZZBOT_HELPER_HOOK_DIR"] = str(root / "hook")
    result = run(env, "--verify")
    assert result.returncode == 17, result.stdout + result.stderr
    assert recorded.read_bytes().decode().split("\0")[:-1] == [
        "-I", "-B", str(root / "bundle/tools/setup_verify.py"),
        "--source-url", env["SHAZZZBOT_SOURCE_URL"],
        "--image", "ghcr.io/mrchrisneal/shazzzbot", "--helper-dir", env["SHAZZZBOT_HELPER_DIR"],
        "--hook-dir", env["SHAZZZBOT_HELPER_HOOK_DIR"], "--signers", str(root / "bundle/release-signers"),
        "--own-version", (root / "bundle/VERSION").read_text().strip()]
    assert not Path(env["SHAZZZBOT_LOCK_FILE"]).exists()
    assert not Path(env["SHAZZZBOT_APP_DIR"]).exists()
    assert calls(env) == "" and "Continue with" not in result.stdout


def test_help_and_usage_errors(env):
    result = run(env, "--help")
    assert result.returncode == 0
    for flag in ("--role", "--method", "--version", "--upgrade", "--helper", "--no-helper", "--unattended",
                 "--dry-run", "--dir", "--keep", "--set-icon", "--relay-allow", "--help"):
        assert flag in result.stdout
    sha = "a" * 64
    for args in (["--bogus"], ["--keep", "0"], ["--role", "x"], ["--method", "x"], ["--version", "1.0"],
                 ["--dir", "rel"], ["--source-sha256", ""], ["--source-sha256", "A" * 64],
                 ["--source-sha256", sha, "--verify"], ["--source-sha256", sha, "--helper-bundle", "/x"],
                 ["--method", "compose-image", "--helper-bundle", "/x"]):
        assert run(env, *args).returncode == 2, args


@pytest.mark.parametrize("problem", ["symlink", "group-writable"])
def test_an_untrusted_version_file_stops_setup_before_any_change(env, problem):
    version = Path(env["STUB_ROOT"]) / "bundle/VERSION"
    if problem == "symlink":
        target = version.with_name("VERSION.real")
        version.rename(target)
        version.symlink_to(target)
    else:
        version.chmod(0o664)
    result = run(env, "--role", "bot", "--method", "compose-image", "--no-helper", "-y")
    assert result.returncode != 0
    assert "installer source validation failed" in result.stderr
    assert " up " not in calls(env) and not Path(env["SHAZZZBOT_APP_DIR"]).exists()


def test_dry_run_changes_nothing(env):
    result = bot(env, "compose-image", "--dry-run", stdin="")
    assert result.returncode == 0, result.stderr
    assert "[dry-run]" in result.stdout
    assert not runtime_app(env).exists()
    assert not re.search(r"^(compose (up|pull)|run|pull)", calls(env), re.MULTILINE)
    assert not backups(env)
    assert not Path(env["SHAZZZBOT_LOCK_FILE"]).exists()


@pytest.mark.parametrize(("extra", "stdin"), [(("--dry-run",), ""), ((), "n\n")])
def test_supplied_config_cannot_probe_or_write_before_setup_confirmation(env, extra, stdin):
    result = bot(env, "compose-image", "--config-source", "/tmp/shazzzbot-helper/api-candidate-fixture",
                 *extra, stdin=stdin)
    assert result.returncode == 0, result.stderr
    assert "api-probe" not in calls(env) and "--probe-api" not in calls(env)
    assert not runtime_app(env).exists()
    assert not backups(env) and not Path(env["SHAZZZBOT_LOCK_FILE"]).exists()


def test_table_lists_every_prerequisite(env):
    result = bot(env, "compose-image", "--dry-run", stdin="")
    for label in ("running as root", "Unraid", "flock", "Docker engine running", "docker compose v2", "git",
                  "curl", "tar", "github.com", "ghcr.io", "free space", "install directory writable",
                  "Docker socket", "Discord token and ids", "python3 3.11", "User Scripts plugin",
                  "flash drive writable"):
        assert label in result.stdout, label


def test_compose_image_setup_is_idempotent(env):
    first = bot(env, "compose-image")
    assert first.returncode == 0, first.stderr
    app = runtime_app(env)
    for name in (".env", "config.toml"):
        assert stat.S_IMODE((app / name).stat().st_mode) == 0o600
    from tools.setup_config import dotenv

    assert dotenv(app_file(env, ".env"))["DISCORD_TOKEN"] == TOKEN
    config = app_file(env, "config.toml")
    assert f"guild_id = {GUILD}\n" in config and f"\nchannel = {STATUS}\n" in config
    assert f"audit_channel_id = {AUDIT}\n" in config and f"commands_channel_id = {COMMANDS}\n" in config
    compose = app_file(env, "compose.yaml")
    assert "image: ghcr.io/mrchrisneal/shazzzbot:v1.2.3" in compose and "build: ." not in compose
    assert all(compose.count(path) == 1
               for path in ("/host/proc", "/host/sys", "/host/emhttp", "/run/shazzzbot-helper"))
    assert compose.count("/host/notifications") == Path("/tmp/notifications").is_dir()
    assert "FILE HOST MOUNTS" not in compose and "HELPER SOCKET MOUNT" not in compose
    assert app_file(env, "docker-proxy/haproxy.cfg") == (ROOT / "docker-proxy/haproxy.cfg").read_text()
    assert json.loads(app_file(env, ".setup-state")) == {
        "format": 1, "method": "compose-image", "role": "bot", "ref": "v1.2.3"}
    assert f"https://discord.com/channels/{GUILD}/{STATUS}" in first.stderr
    assert f"client_id={APP_ID}" in first.stderr and "kb" not in first.stderr.lower()
    assert re.search(r"^compose .* -p shazzzbot -f .* up --no-start --no-build --no-recreate$",
                     calls(env), re.MULTILINE)
    before, made = calls(env), backups(env)
    second = bot(env, "compose-image", stdin="")
    assert second.returncode == 0, second.stderr
    assert "nothing to change" in second.stdout
    assert backups(env) == made
    assert not re.search(r"^compose .* up ", calls(env)[len(before):], re.MULTILINE)
    assert not list(app.glob(".setup.*"))


def test_compose_build_uses_the_checkout(env):
    template = checkout(env)
    result = bot(env, "compose-build")
    assert result.returncode == 0, result.stderr
    assert re.search(r"^build -q --build-arg OS_REFRESH=\d{4}-\d\d-\d\d --label .* \.$", calls(env), re.MULTILINE)
    metadata = runtime_metadata(env)
    assert "tag sha256:" + "a" * 64 + " " + metadata["dev_image"] in calls(env)
    assert not (runtime_app(env) / ".git").exists()
    assert not (runtime_app(env) / "source").exists()
    clone = next(line for line in calls(env).splitlines() if line.startswith("clone "))
    source = Path(clone.split()[-1])
    assert source.parent.parent == Path("/tmp/shazzzbot-helper") and not source.exists()
    assert source != template
    assert (template / ".git/HEAD_SHA").read_text().strip() == "a" * 40
    assert json.loads((runtime_app(env) / ".setup-state").read_text()) == {
        "format": 1, "method": "compose-build", "role": "bot", "ref": "a" * 40}
    before, saved = calls(env), backups(env)
    same = bot(env, "compose-build", "--unattended", stdin="")
    assert same.returncode == 0, same.stderr
    assert "nothing to change" in same.stdout and backups(env) == saved
    assert not re.search(r"^build ", calls(env)[len(before):], re.MULTILINE)


def test_docker_run_starts_proxy_and_bot_without_compose(env):
    result = bot(env, "docker-run")
    assert result.returncode == 0, result.stderr
    log = calls(env)
    assert "network create --label" in log and "compose" not in log.replace("compose version", "")
    proxy = next(line for line in log.splitlines() if "--name shazzzbot-proxy" in line)
    assert "--network-alias docker-proxy" in proxy and "haproxy.cfg:ro" in proxy and "@sha256:" in proxy
    gid = Path(env["SHAZZZBOT_DOCKER_SOCK"]).stat().st_gid
    assert f"--user 99:99 --group-add {gid}" in proxy
    assert f"DOCKER_GID={gid}\n" in app_file(env, ".env")
    assert (runtime_app(env) / "docker-proxy/haproxy.cfg").stat().st_mode & 0o777 == 0o644
    bot_line = next(line for line in log.splitlines() if "--name shazzzbot " in line)
    assert "--read-only" in bot_line and "--cap-drop ALL" in bot_line
    assert "ghcr.io/mrchrisneal/shazzzbot:v1.2.3" in bot_line
    assert (runtime_app(env) / "data").is_dir()


def test_bot_only_runs_no_proxy_and_needs_no_socket(env):
    os.unlink(env["SHAZZZBOT_DOCKER_SOCK"])
    result = bot(env, "bot-only")
    assert result.returncode == 0, result.stderr
    assert "shazzzbot-proxy" not in calls(env)
    assert not (runtime_app(env) / "docker-proxy").exists()
    assert '# docker_proxy = "http://docker-proxy:2375"' in app_file(env, "config.toml")
    assert bot(env, "docker-run", "--unattended").returncode == 1
    root = Path(env["STUB_ROOT"])
    source_tar(root, "v1.2.4")
    setup_shkit.select_release(root, "v1.2.4")
    result = run(env, "--upgrade", "--unattended")
    assert result.returncode == 0, result.stderr
    assert json.loads(app_file(env, ".setup-state")) == {
        "format": 1, "method": "bot-only", "role": "bot", "ref": "v1.2.4",
    }
    assert "shazzzbot-proxy" not in calls(env)


@pytest.mark.parametrize("mode", [0o600, 0o640, 0o620])
def test_proxy_setup_refuses_socket_without_both_group_permissions(env, mode):
    sock = Path(env["SHAZZZBOT_DOCKER_SOCK"])
    sock.chmod(mode)
    result = bot(env, "compose-image", "--unattended", stdin="")
    assert result.returncode != 0
    assert "with group read and write permissions" in result.stdout
    assert not (runtime_app(env) / ".env").exists()
    assert sock.stat().st_mode & 0o777 == mode


@pytest.mark.parametrize("method", ["compose-image", "docker-run"])
def test_relay_prints_the_bot_lines(env, method):
    seed_relay_files(env)
    Path(env["STUB_ROOT"], "logs").write_text(RELAY_LOG)
    result = run(env, "--role", "relay", "--method", method, "--relay-allow", "example.com,192.0.2.1",
                 stdin=RELAY_ANSWERS)
    assert result.returncode == 0, result.stderr
    assert "RELAY=https://<this machine's address>:8443," + "k" * 32 + "," \
        + hashlib.sha256(b"relay certificate fixture").hexdigest() in result.stdout
    assert "k" * 32 not in result.stderr + calls(env)
    assert app_file(env, ".env").splitlines()[1] == "RELAY_ALLOW=example.com 192.0.2.1"
    assert not (runtime_app(env) / "config.toml").exists()
    if method == "compose-image":
        assert "8443" in app_file(env, "compose.yaml")
    else:
        assert "-p 0.0.0.0:8443:8443" in calls(env)


@pytest.mark.parametrize("problem", [None, "missing", "symlink", "public", "executable", "owner", "fifo",
                                     "invalid", "certificate"])
def test_relay_connection_lines_require_trusted_files_and_never_read_logs(env, problem):
    if os.geteuid() != 0:
        pytest.skip("test requires changing ownership to the relay uid")
    source = seed_relay_files(env)
    data = runtime_app(env) / "data"
    data.mkdir(parents=True, mode=0o700)
    key = data / "api.key"
    shutil.copy(source / "api.key", key)
    shutil.copy(source / "cert.pem", data / "cert.pem")
    for path in (data, key, data / "cert.pem"):
        os.chown(path, 10001, -1)
    if problem == "missing":
        key.unlink()
    elif problem == "symlink":
        key.unlink()
        key.symlink_to(source / "api.key")
    elif problem == "public":
        key.chmod(0o644)
    elif problem == "owner":
        os.chown(key, 0, -1)
    elif problem == "executable":
        key.chmod(0o700)
    elif problem == "fifo":
        key.unlink()
        os.mkfifo(key, 0o600)
    elif problem == "invalid":
        key.write_text("bad value\nRELAY=injected")
    elif problem == "certificate":
        (data / "cert.pem").unlink()
    result = relay_lines(env)
    assert "logs must not be read" not in result.stderr
    if problem is None:
        assert result.returncode == 0, result.stderr
        assert "RELAY=https://<this machine's address>:8443," + "k" * 32 + "," \
            + hashlib.sha256(b"relay certificate fixture").hexdigest() in result.stdout
    else:
        assert result.returncode != 0 and "regular file owned by uid 10001, mode 0600" in result.stderr
        assert "k" * 32 not in result.stdout + result.stderr
        assert "RELAY=injected" not in result.stdout + result.stderr


def test_menu_offers_only_working_methods_and_rechecks(env):
    Path(env["STUB_ROOT"], "git_fails").touch()
    result = run(env, "--role", "bot", "--no-helper", "--dry-run", stdin="r\n2\n")
    assert result.returncode == 0, result.stderr
    first, second = result.stdout.split("Install methods:")[1:3]
    assert "-  compose-build (needs: git)" in first
    assert "2) compose-build" in second
    assert "MISSING  git" in result.stdout and "fix: Unraid 7 includes git" in result.stdout
    assert "method compose-build" in result.stdout


def test_cancel_and_unattended_need_a_method(env):
    result = run(env, "--role", "bot", "--no-helper", stdin="y\nc\n")
    assert result.returncode == 1 and "setup cancelled" in result.stderr
    result = run(env, "--role", "bot", "--no-helper", "--unattended")
    assert result.returncode == 1 and "--unattended needs --method" in result.stderr
    Path(env["STUB_ROOT"], "git_fails").touch()
    result = bot(env, "compose-build", "--unattended", stdin="")
    assert result.returncode == 1 and "missing prerequisites for compose-build: git" in result.stderr


def test_unattended_setup_takes_values_from_the_environment(env):
    result = bot(env, "docker-run", "--unattended", "--timezone", "America/Los_Angeles", stdin="")
    assert result.returncode == 0, result.stderr
    assert 'timezone = "America/Los_Angeles"' in app_file(env, "config.toml")
    missing = {**env, "SHAZZZBOT_APP_DIR": env["SHAZZZBOT_APP_DIR"] + "2", "SHAZZZBOT_GUILD_ID": ""}
    result = bot(missing, "docker-run", "--unattended", stdin="")
    assert result.returncode == 1 and "Discord token and ids supplied" in result.stdout


def test_bad_ids_are_refused(env):
    result = bot({**env, "SHAZZZBOT_GUILD_ID": "12"}, "compose-image")
    assert result.returncode == 1
    assert not (runtime_app(env) / "config.toml").exists()
    assert not list(runtime_app(env).glob(".setup.*"))


def test_helper_prerequisites_offer_skip(env):
    shutil.rmtree(Path(env["STUB_ROOT"], "plugins"))
    result = run(env, "--role", "bot", "--method", "compose-image", "--dry-run", stdin="s\n")
    assert result.returncode == 0, result.stderr
    assert "MISSING  User Scripts plugin" in result.stdout and "helper no" in result.stdout


def test_image_upgrade_backs_up_keeps_config_and_rolls_back(env):
    assert bot(env, "compose-image").returncode == 0
    original = app_file(env, ".env"), app_file(env, "config.toml")
    for n, tag in enumerate(["v1.2.4", "v1.2.5", "v1.2.6"]):
        source_tar(Path(env["STUB_ROOT"]), tag)
        setup_shkit.select_release(env["STUB_ROOT"], tag)
        result = run(env, "--upgrade", "--unattended", "--keep", "2")
        assert result.returncode == 0, result.stderr
        assert f"shazzzbot:{tag}" in app_file(env, "compose.yaml")
        assert (app_file(env, ".env"), app_file(env, "config.toml")) == original
        assert len(backups(env)) == min(n + 2, 2)
    for backup in backups(env):
        assert stat.S_IMODE(backup.stat().st_mode) == 0o700
        for path in (backup / "app").rglob("*"):
            assert stat.S_IMODE(path.stat().st_mode) == (0o700 if path.is_dir() else 0o600)
    prior_compose = app_file(env, "compose.yaml")
    Path(env["STUB_ROOT"], "not_ready").touch()
    source_tar(Path(env["STUB_ROOT"]), "v1.3.0")
    setup_shkit.select_release(env["STUB_ROOT"], "v1.3.0")
    Path(env["STUB_ROOT"], "ups").write_text("0")
    result = run(env, "--upgrade", "--unattended")
    assert result.returncode == 1 and "previous version runs again" in result.stderr
    assert app_file(env, "compose.yaml") == prior_compose
    assert json.loads(app_file(env, ".setup-state")) == {
        "format": 1, "method": "compose-image", "role": "bot", "ref": "v1.2.6"}


def test_compose_build_upgrade_failure_rolls_back(env):
    checkout(env)
    assert bot(env, "compose-build").returncode == 0
    root = Path(env["STUB_ROOT"])
    dev_tag = runtime_metadata(env)["dev_image"]
    tag = root / f"tag_{dev_tag}"
    original = tag.read_text().strip()
    candidate = "sha256:" + "b" * 64
    (root / "build-image").write_text(f"{candidate}\n")
    (root / "not_ready").touch()
    (root / "ups").write_text("0")
    (checkout(env) / ".git/HEAD_SHA").write_text("e" * 40)
    previous = calls(env)
    result = run(env, "--upgrade", "--unattended")
    assert result.returncode == 1 and "previous version runs again" in result.stderr, result.stderr
    retags = [line for line in calls(env)[len(previous):].splitlines()
              if line.startswith("tag ") and line.endswith(f" {dev_tag}")]
    assert retags == [f"tag {candidate} {dev_tag}", f"tag {original} {dev_tag}"]
    assert tag.read_text().strip() == original


def test_method_switch_is_refused(env):
    assert bot(env, "compose-image").returncode == 0
    result = bot(env, "docker-run", stdin="")
    assert result.returncode == 1 and "To switch, stop it first" in result.stderr


def test_lock_blocks_a_second_run(env):
    import fcntl

    with open(env["SHAZZZBOT_LOCK_FILE"], "a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = bot(env, "compose-image", "--unattended")
    assert result.returncode == 1 and "another setup.sh run" in result.stderr


@pytest.mark.parametrize("path", SCRIPTS)
def test_scripts_never_touch_power_array_or_prune(path):
    text = path.read_text()
    if path.name == "setup_uninstall.sh":
        owned = 'docker image rm "$img" >/dev/null || die "cannot remove image $img"'
        assert text.count(owned) == 1 and 'assert_image "$img"' in text
        text = text.replace(owned, "")
    if path.name == "setup_compose_recovery.sh":
        owned = 'guarded_docker image rm --no-prune "$tag" >/dev/null || return 1'
        assert text.count(owned) == 1 and "check_recovery_tags || return 1" in text
        text = text.replace(owned, "")
    assert not re.search(r"\b(reboot|poweroff|halt|mdcmd|emcmd|shutdown|prune|rmi)\b", text)
    assert not re.search(r"\b(volume|image) rm\b|\beval\b|curl[^\n]*\|\s*(ba)?sh", text)
    assert text.isascii()


def test_upgrade_keeps_the_recorded_role(env):
    env["SHAZZZBOT_REQUIRE_ROOT"] = "1"
    seed_relay_files(env)
    Path(env["STUB_ROOT"], "logs").write_text(RELAY_LOG)
    assert run(env, "--role", "relay", "--method", "docker-run", "--relay-allow", "example.com",
               stdin=RELAY_ANSWERS).returncode == 0
    assert json.loads(app_file(env, ".setup-state")) == {
        "format": 1, "method": "docker-run", "role": "relay", "ref": "v1.2.3"}
    result = run(env, "--upgrade", "--role", "bot", "--unattended")
    assert result.returncode == 1 and "holds a relay install, not bot" in result.stderr
    source_tar(Path(env["STUB_ROOT"]), "v1.2.4")
    setup_shkit.select_release(env["STUB_ROOT"], "v1.2.4")
    result = run(env, "--upgrade", "--unattended")
    assert result.returncode == 0, result.stderr
    assert "relay node, method docker-run" in result.stdout
    assert json.loads(app_file(env, ".setup-state")) == {
        "format": 1, "method": "docker-run", "role": "relay", "ref": "v1.2.4"}
    assert "--name shazzzbot-relay" in calls(env).split("v1.2.3")[-1]


def test_relay_default_directory_is_explicit_private_storage(env):
    home = {key: value for key, value in env.items() if key != "SHAZZZBOT_APP_DIR"}
    home.update(SHAZZZBOT_UNRAID_MARKER=env["STUB_ROOT"] + "/no-unraid")
    result = run(home, "--role", "relay", "--method", "docker-run", "--relay-allow", "example.com",
                 "--dry-run", "--unattended")
    assert result.returncode == 0, result.stderr
    assert "install directory /var/lib/shazzzbot-relay" in result.stdout
    assert not re.search(r"^(run|pull|rm) ", calls(env), re.MULTILINE)


@pytest.mark.parametrize("unsafe", ["owner", "write", "symlink", "ancestor", "secret"])
def test_untrusted_paths_refuse_before_mutation(env, unsafe):
    if unsafe == "ancestor":
        parent = Path(env["STUB_ROOT"]) / "private"
        parent.mkdir(mode=0o700)
        env = {**env, "SHAZZZBOT_APP_DIR": str(parent / "app")}
    assert bot(env, "compose-image", "--unattended", stdin="").returncode == 0
    app = runtime_app(env)
    before, saved = calls(env), backups(env)
    if unsafe == "owner":
        if os.geteuid() != 0:
            pytest.skip("requires chown")
        os.chown(app, 10001, -1)
    elif unsafe == "write":
        app.chmod(0o777)
    elif unsafe == "symlink":
        app.rename(app.with_name("original-app"))
        app.symlink_to(Path(env["STUB_ROOT"]), target_is_directory=True)
    elif unsafe == "ancestor":
        app.parent.chmod(0o777)
    else:
        (app / ".env").write_text("DISCORD_TOKEN=private")
        (app / ".env").chmod(0o644)
    result = bot(env, "compose-image", "--unattended")
    assert result.returncode == 1 and "untrusted" in result.stderr
    assert not re.search(r"^(pull|run|rm|compose .* up) ", calls(env)[len(before):], re.MULTILINE)
    assert backups(env) == saved


def test_compose_uses_only_explicit_project_file_and_env(env):
    result = bot({**env, "COMPOSE_FILE": "/evil.yaml", "COMPOSE_PROJECT_NAME": "other",
                  "COMPOSE_REMOVE_ORPHANS": "1", "COMPOSE_PROFILES": "foreign",
                  "DOCKER_HOST": "tcp://192.0.2.1:2375", "DOCKER_CONTEXT": "foreign"}, "compose-image")
    assert result.returncode == 0, result.stderr
    lines = [line for line in calls(env).splitlines() if line.startswith("compose ") and "version" not in line]
    assert lines and all("-p shazzzbot -f " in line for line in lines if not line.startswith("compose ps"))
    assert all("evil" not in line and "other" not in line for line in lines)
    evidence = (Path(env["STUB_ROOT"]) / "daemon.env").read_text().splitlines()
    assert evidence and set(evidence) == {f"unix://{env['SHAZZZBOT_DOCKER_SOCK']}|unset|0"}


def test_override_is_refused_instead_of_executed_as_root(env):
    assert bot(env, "compose-image", "--unattended", stdin="").returncode == 0
    app = runtime_app(env)
    saved, before = backups(env), calls(env)
    (app / "compose.override.yaml").write_text("services: {}")
    result = bot(env, "compose-image", "--unattended")
    assert result.returncode == 1 and "unreviewed Compose override" in result.stderr
    assert backups(env) == saved
    assert " up " not in calls(env)[len(before):]


def test_unowned_container_is_not_removed(env):
    Path(env["STUB_ROOT"], "run_shazzzbot").touch()
    Path(env["STUB_ROOT"], "owner").write_text("another install")
    result = bot(env, "docker-run", "--unattended")
    assert result.returncode == 1 and "Cannot replace shazzzbot without .setup-state" in result.stderr
    assert not re.search(r"^rm ", calls(env), re.MULTILINE)
    assert not backups(env)


def test_backup_failure_does_not_replace_any_file(env):
    assert bot(env, "compose-image").returncode == 0
    app = runtime_app(env)
    original = (app / "compose.yaml").read_bytes()
    root = Path(env["STUB_ROOT"])
    (root / "bin" / "python3").write_text(
        '#!/bin/bash\nfor arg in "$@"; do [ "$arg" != backup ] || exit 1; done\nexec ' + sys.executable + ' "$@"\n')
    (root / "bin" / "python3").chmod(0o755)
    source_tar(root, "v1.2.4")
    setup_shkit.select_release(root, "v1.2.4")
    before = calls(env)
    result = run(env, "--upgrade", "--unattended")
    assert result.returncode == 1 and "backup failed" in result.stderr
    assert (app / "compose.yaml").read_bytes() == original
    assert " up " not in calls(env)[len(before):]


def test_failed_start_uses_central_rollback_and_verifies_health(env):
    assert bot(env, "compose-image").returncode == 0
    original = app_file(env, "compose.yaml")
    root = Path(env["STUB_ROOT"])
    source_tar(root, "v1.2.4")
    setup_shkit.select_release(root, "v1.2.4")
    (root / "fail_up").touch()
    result = run(env, "--upgrade", "--unattended")
    assert result.returncode == 1
    assert "recovery health verified" in result.stderr
    assert app_file(env, "compose.yaml") == original
    assert json.loads(app_file(env, ".setup-state")) == {
        "format": 1, "method": "compose-image", "role": "bot", "ref": "v1.2.3"}
    assert " --no-recreate --pull never " in calls(env)


def test_start_recreates_compose_containers_even_with_an_unchanged_image():
    script = r'''
set -Eeuo pipefail
source tools/setup_deploy.sh
source tools/setup_compose_recovery.sh
check_launch_env() { :; }
load_recorded_launch() { launch_services=("relay absent"); }
fs() { :; }
compose() {
  if [ "$1" = --launch-override ]; then shift 2; fi
  printf '%s\n' "$*"
  if [ "$1" = up ]; then launched=1; fi
}
launch_slot_ids() { [ "${launched:-0}" = 0 ] || printf '%064d\n' 1; }
candidate_ids() { printf '%064d\n' 1; }
guarded_docker() { [ "$1" = start ] && trace_started=1; }
BACKUP_ROOT=/backups BACKUP_PATH=/backups/20000101-000000.0123456789ab ROLE=relay ST_REF=v1.0.0
for METHOD in compose-build compose-image; do
  CONFIG_DRIFT=0 launched=0 trace_started=0
  start
  [ "$trace_started" = 1 ]
done
'''
    result = subprocess.run(["bash", "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=10,
                            check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["up --no-start --no-build --no-recreate", "pull -q",
                                          "up --no-start --no-build --no-recreate"]


def test_same_release_config_drift_recreates_instead_of_skipping(env):
    assert bot(env, "compose-image").returncode == 0
    app = runtime_app(env)
    with (app / "config.toml").open("a") as stream:
        stream.write("\n# operator edit\n")
    before = calls(env)
    result = bot(env, "compose-image", "--unattended")
    assert result.returncode == 0, result.stderr
    assert "nothing to change" not in result.stdout
    assert "up --no-start --no-build --no-recreate" in calls(env)[len(before):]


def test_same_release_not_ready_cannot_pass_idempotency_guard(env):
    assert bot(env, "compose-image").returncode == 0
    Path(env["STUB_ROOT"], "not_ready").touch()
    Path(env["STUB_ROOT"], "ups").write_text("0")
    result = bot(env, "compose-image", "--unattended")
    assert result.returncode == 1 and "nothing to change" not in result.stdout
    assert "ready /config/config.toml" in calls(env)
