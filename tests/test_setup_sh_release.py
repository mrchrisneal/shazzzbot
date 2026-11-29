import hashlib
import json
import os
import pty
import re
import shutil
import stat
import subprocess
import textwrap
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

from tests import setup_shkit
from tests.setup_shkit import (
    DOCKER_STUB,
    GUILD,
    ROOT,
    STATUS,
    TOKEN,
    backups,
    bot,
    calls,
    run,
    runtime_app,
    runtime_metadata,
    source_tar,
)
from tools import build_helper

pytestmark = setup_shkit.pytestmark


@pytest.mark.parametrize("sbom_case", ["valid", "invalid", "retagged"])
def test_release_ci_leaves_an_unsigned_draft_with_a_file_manifest(env, sbom_case):
    tag = "v1.10.0"
    workflow = (ROOT / ".github/workflows/release.yml").read_text()
    assert "group: release-images" in workflow and "release-${{ github.ref }}" not in workflow
    steps = yaml.safe_load(workflow)["jobs"]["image"]["steps"]
    body = "\n".join(step["run"] for step in steps if step.get("name") in ("Build and push", "Draft release"))
    git = Path(env["STUB_ROOT"]) / "bin" / "git"
    git.write_text('#!/bin/bash\n[ "$1" = archive ] && exec tar -cf - -T /dev/null\nexit 0\n')
    git.chmod(0o755)
    image = Path(env["STUB_ROOT"]) / "image-root/app"
    (image / "shazzzbot").mkdir(parents=True)
    (image / "VERSION").write_text(tag[1:] + "\n")
    (image / "shazzzbot/bot.py").write_text("print('bot')\n")
    work = Path(env["STUB_ROOT"]) / "release-work"
    (work / "tools").mkdir(parents=True)
    (work / "docker-proxy").mkdir()
    shutil.copy(ROOT / "docker-proxy/haproxy.cfg", work / "docker-proxy/haproxy.cfg")
    (work / "VERSION").write_text(tag[1:] + "\n")
    (work / "CHANGELOG.md").write_text(f"# Changes\n\n## {tag[1:]}\n\nExact release notes.\n")
    for name in ("__init__.py", "build_helper.py", "release_check.py", "setup_artifacts.py", "setup_files.py",
                 "manifest.py"):
        shutil.copy(ROOT / "tools" / name, work / "tools" / name)
    shutil.copy(ROOT / "shazzzbot-helper-unraid.py", work / "shazzzbot-helper-unraid.py")
    bootstrap = b"#!/bin/bash\nprintf 'bootstrap fixture\\n'\n"
    (work / "shazzzbot.sh").write_bytes(bootstrap)
    shutil.copytree(ROOT / "shazzzbot/helper", work / "shazzzbot/helper")
    shutil.copy(ROOT / "shazzzbot/__init__.py", work / "shazzzbot/__init__.py")
    docker = Path(env["STUB_ROOT"]) / "bin/docker"
    stub = DOCKER_STUB.replace('case "$1" in\n',
                      'case "$1" in\n  run) printf "%s\\n" "${TAG#v}"; exit 0 ;;\n'
                      '  create) echo releasectr; exit 0 ;;\n'
                      '  rm) [ "$2" = releasectr ]; exit ;;\n'
                      '  cp) exec tar -C "$STUB_ROOT/image-root" -cf - app ;;\n', 1)
    lookup = '    if [[ "$*" == *"{{.Id}}"* ]]; then image_id "$last"; exit 0; fi'
    assert stub.count(lookup) == 1
    docker.write_text(stub.replace(lookup, '    if [[ "$*" == *"{{.Id}}"* && -e "$s/retagged" ]]; then\n'
                                   '      printf "sha256:%064d\\n" 1; exit 0\n    fi\n' + lookup))
    trivy = Path(env["STUB_ROOT"]) / "bin/trivy"
    components = [{"purl": "pkg:deb/debian/libc6@2.41"}]
    if sbom_case != "invalid":
        components.append({"purl": "pkg:pypi/pytest@8.0.0"})
    sbom = json.dumps({"bomFormat": "CycloneDX", "components": components})
    trivy.write_text(textwrap.dedent(f"""\
        #!/bin/bash
        set -euo pipefail
        stage="ghcr.io/owner/project:staging-$SHA"
        [[ "$*" == "image --image-src docker --format cyclonedx --output dist/runtime.cdx.json $stage" ]]
        printf '%s\\n' '{sbom}' > "$7"
        if [ "$SBOM_CASE" = retagged ]; then touch "$STUB_ROOT/retagged"; fi
        """))
    trivy.chmod(0o755)
    gh = Path(env["STUB_ROOT"]) / "bin/gh"
    gh.write_text(textwrap.dedent(r'''#!/bin/bash
printf 'gh %s\n' "$*" >> "$STUB_LOG"
if [ "$1" = api ]; then
  case "$2" in
    */releases/tags/*) echo 'draft is not available through the published-tag endpoint' >&2; exit 77 ;;
  esac
elif [ "$1" = release ] && [ "$2" = view ]; then
  if [[ " $* " != *" --json "* ]]; then exit 1; fi
  python3 - <<'PYTHON'
import json
from pathlib import Path
names = ('source.tar.gz', 'helper.pyz', 'helper-unraid.json', 'shazzzbot-helper-unraid.py',
         'release.json', 'files.json', 'runtime.cdx.json', 'shazzzbot.sh', 'SHA256SUMS')
print(json.dumps({'draft': True, 'assets': [
    {'name': name, 'state': 'uploaded', 'size': (Path('dist') / name).stat().st_size} for name in names]}))
PYTHON
elif [ "$1" = release ] && [ "$2" = download ]; then
  cp -- dist/source.tar.gz dist/helper.pyz dist/helper-unraid.json dist/shazzzbot-helper-unraid.py \
    dist/release.json dist/files.json dist/runtime.cdx.json dist/shazzzbot.sh dist/SHA256SUMS "$5/"
fi
'''))
    gh.chmod(0o755)
    output = work / "github-output"
    result = subprocess.run(["bash", "-c", body], env={**env, "TOKEN": TOKEN, "ACTOR": "test", "TAG": tag,
                            "SHA": "a" * 40, "GITHUB_REPOSITORY": "owner/project", "GITHUB_OUTPUT": str(output),
                            "TRIVY_BIN": str(trivy), "SBOM_CASE": sbom_case},
                            capture_output=True,
                            text=True, check=False, timeout=30, cwd=work)
    pushes = [line for line in calls(env).splitlines() if line.startswith("push ")]
    if sbom_case != "valid":
        assert result.returncode == 1, result.stderr
        reason = {"invalid": "runtime SBOM must list Debian and PyPI packages",
                  "retagged": "release stage image changed during SBOM generation"}
        assert reason[sbom_case] in result.stderr
        assert not pushes and "gh release create" not in calls(env)
        return
    assert result.returncode == 0, result.stderr
    assert "push ghcr.io/owner/project:latest" not in calls(env) and "gh release edit" not in calls(env)
    assert pushes == ["push ghcr.io/owner/project:staging-" + "a" * 40]
    digest = "sha256:" + "a" * 64
    assert output.read_text() == f"image=ghcr.io/owner/project\ndigest={digest}\n"
    built = work / "dist"
    files = json.loads((built / "files.json").read_text())
    assert files["version"] == tag and files["revision"] == "a" * 40
    assert files["image"] == f"ghcr.io/owner/project@{digest}"
    rows = {row["path"]: row for row in files["files"]}
    assert rows["app/shazzzbot/bot.py"]["sha256"] == hashlib.sha256(b"print('bot')\n").hexdigest()
    assert rows["install/docker-proxy/haproxy.cfg"]["bytes"] == (ROOT / "docker-proxy/haproxy.cfg").stat().st_size
    assert rows["helper/helper.pyz"]["sha256"] == hashlib.sha256((built / "helper.pyz").read_bytes()).hexdigest()
    assert rows["hook/script"] == {"path": "hook/script", "class": "generated"}
    assert TOKEN not in result.stdout + result.stderr + calls(env)
    manifest = json.loads((built / "release.json").read_text())
    assert manifest["image"].startswith(f"ghcr.io/owner/project:{tag}@sha256:")
    for name, artifact in (("source", "source.tar.gz"), ("helper", "helper.pyz")):
        assert manifest[name + "_sha256"] == hashlib.sha256((built / artifact).read_bytes()).hexdigest()
    assert manifest["platforms"] == {
        "unraid": hashlib.sha256((built / "helper-unraid.json").read_bytes()).hexdigest()}
    platform = json.loads((built / "helper-unraid.json").read_bytes())
    assert platform == {
        "format": 1, "platform": "unraid", "version": tag, "revision": "a" * 40,
        "files": {name: {"sha256": hashlib.sha256((built / name).read_bytes()).hexdigest(),
                         "size": (built / name).stat().st_size}
                  for name in ("helper.pyz", "shazzzbot-helper-unraid.py")}}
    assert (work / "shazzzbot-helper-unraid.py").read_bytes() == (ROOT / "shazzzbot-helper-unraid.py").read_bytes()
    assert (built / "shazzzbot-helper-unraid.py").read_bytes() == build_helper.entry_source(
        work / "shazzzbot-helper-unraid.py")
    checksums = (built / "SHA256SUMS").read_text().splitlines()
    assert (built / "shazzzbot.sh").read_bytes() == bootstrap
    assets = {"source.tar.gz", "helper.pyz", "helper-unraid.json", "shazzzbot-helper-unraid.py", "release.json",
              "files.json", "runtime.cdx.json", "shazzzbot.sh"}
    assert len(checksums) == len(assets) and {line.split()[1] for line in checksums} == assets
    for line in checksums:
        digest, artifact = line.split()
        assert digest == hashlib.sha256((built / artifact).read_bytes()).hexdigest()
    assert f"gh release upload {tag} dist/source.tar.gz dist/helper.pyz dist/helper-unraid.json " \
        "dist/shazzzbot-helper-unraid.py dist/release.json dist/files.json dist/runtime.cdx.json " \
        "dist/shazzzbot.sh dist/SHA256SUMS" \
        in calls(env)
    assert f"gh release create {tag} --verify-tag --draft --latest=false --notes-file" in calls(env)
    assert calls(env).index(f"gh release create {tag}") < calls(env).index(f"gh release download {tag}")
    assert "queue: max" in workflow


def test_all_container_profiles_bound_resources_and_rotate_logs():
    relay = (ROOT / "compose.relay.yaml").read_text()
    assert "mem_limit: 256m" in relay and "pids_limit: 128" in relay
    assert 'options: {max-size: 10m, max-file: "3"}' in relay
    template = (ROOT / "unraid/shazzzbot.xml").read_text()
    assert "--log-driver json-file --log-opt max-size=10m --log-opt max-file=3" in template
    assert "--memory 256m --pids-limit 128 -e SHAZZZBOT_ROLE=relay" in (
        ROOT / "tools/setup_deploy.sh").read_text()


def test_template_requires_explicit_private_paths_and_read_only_host_mounts():
    template = ET.fromstring((ROOT / "unraid/shazzzbot.xml").read_text())
    paths = {item.attrib["Target"]: item for item in template.findall("Config") if item.attrib["Type"] == "Path"}
    for target in ("/config/config.toml", "/data"):
        assert paths[target].attrib["Default"] == ""
        assert not paths[target].text
    assert paths["/config/config.toml"].attrib["Required"] == "false"
    assert paths["/config/config.toml"].attrib["Mode"] == "ro"
    assert paths["/run/shazzzbot-helper"].attrib["Mode"] == "ro"
    assert paths["/run/shazzzbot-helper"].attrib["Default"] == "/tmp/shazzzbot-helper/socket"
    assert paths["/data"].attrib["Mode"] == "rw"
    assert all(item.attrib["Mode"] == "ro" for target, item in paths.items() if target.startswith("/host/"))
    assert "/var/run/docker.sock" not in paths
    assert template.findtext("Privileged") == "false"


def test_ctrl_c_after_mutation_restores_the_verified_backup(env):
    initial = bot(env, "compose-image")
    assert initial.returncode == 0, initial.stderr
    app = runtime_app(env)
    files = (".env", "config.toml", "compose.yaml", ".setup-state", ".setup-identity")
    original = {name: (app / name).read_bytes() for name in files}
    root = Path(env["STUB_ROOT"])
    source_tar(root, "v1.2.4")
    setup_shkit.select_release(root, "v1.2.4")
    stub = root / "bin" / "docker"
    body = stub.read_text()
    end_of_effects = 'if [ -f "$s/fail_after" ]'
    assert body.count(end_of_effects) == 1
    interrupt = r'''
if [[ " $* " == *" up --no-start --no-build --no-recreate "* && " $* " == *"/compose-launch."* ]]; then
  for id in "$s"/ids/*; do printf '%s\n' "${id##*/}"; done > "$s/interrupted-candidates"
  kill -INT "$(< "$s/installer.pid")"
  exit 1
fi
'''
    stub.write_text(body.replace(end_of_effects, interrupt + end_of_effects, 1))
    wrapper = 'printf "%s\\n" "$$" > "$STUB_ROOT/installer.pid"; exec bash "$@"'
    before = calls(env)
    result = subprocess.run(["bash", "-c", wrapper, "setup-interrupt", str(root / "bundle/setup.sh"),
                             "--upgrade", "--unattended"], env=env, input="", capture_output=True,
                            text=True, timeout=180, check=False)
    assert TOKEN not in result.stdout + result.stderr + calls(env)
    assert result.returncode == 130, result.stderr
    assert "recovery health verified" in result.stderr
    assert {name: (app / name).read_bytes() for name in files} == original
    candidates = (root / "interrupted-candidates").read_text().splitlines()
    assert len(candidates) == 2 and all(re.fullmatch(r"[a-f0-9]{64}", item) for item in candidates)
    assert {line for line in calls(env)[len(before):].splitlines() if line.startswith("rm -f ")} == {
        f"rm -f {item}" for item in candidates}
    assert all(not (root / "ids" / item).exists() for item in candidates)
    assert (root / "run_shazzzbot").exists() and (root / "run_docker-proxy").exists()
    assert not (Path(env["SHAZZZBOT_BACKUP_DIR"]) / "pending").exists()


def test_failed_rollback_never_claims_the_old_version_is_healthy(env):
    assert bot(env, "compose-image").returncode == 0
    root = Path(env["STUB_ROOT"])
    source_tar(root, "v1.2.4")
    setup_shkit.select_release(root, "v1.2.4")
    stub = root / "bin" / "docker"
    body = stub.read_text().replace('rm "$s/not_ready"', ':')
    exec_check = '  exec)\n    [ ! -f "$s/not_ready" ] || exit 1'
    assert body.count(exec_check) == 1
    direct_check = '  exec)\n    [[ " $* " != *" ready-trial "* ]] || [ ! -f "$s/not_ready" ] || exit 1'
    stub.write_text(body.replace(exec_check, direct_check, 1))
    (root / "not_ready").touch()
    result = run(env, "--upgrade", "--unattended")
    assert result.returncode == 1 and "recovery could not be verified" in result.stderr
    assert "previous version runs again" not in result.stderr
    backup_root = Path(env["SHAZZZBOT_BACKUP_DIR"])
    pending = backup_root / "pending"
    assert pending.exists()
    app = runtime_app(env)
    unchanged = {name: (app / name).read_bytes() for name in (".env", "config.toml", "compose.yaml", ".setup-state")}
    saved = {path.relative_to(backup_root): path.read_bytes()
             for path in backup_root.rglob("*") if path.is_file()}
    containers = {path.name: path.read_bytes() for path in (root / "ids").iterdir()}
    before = calls(env)
    retry = run(env, "--upgrade", "--unattended")
    assert retry.returncode == 1 and "App recovery is pending" in retry.stderr, retry.stderr
    assert "recovery of the interrupted install could not be verified" in retry.stderr
    assert "previous version runs again" not in retry.stderr
    assert pending.exists()
    assert {name: (app / name).read_bytes() for name in unchanged} == unchanged
    assert {path.relative_to(backup_root): path.read_bytes()
            for path in backup_root.rglob("*") if path.is_file()} == saved
    assert {path.name: path.read_bytes() for path in (root / "ids").iterdir()} == containers
    retry_calls = calls(env)[len(before):]
    assert not re.search(r"^(?:build|pull|tag|rm|run|start|stop|restart|kill|network (?:create|rm)|"
                         r"volume (?:create|rm))\b", retry_calls, re.MULTILINE)
    assert not re.search(r"^compose .*\b(?:up|down|rm|restart|stop|start|pull|build|create|kill)\b",
                         retry_calls, re.MULTILINE)
    read_only = [line for line in retry_calls.splitlines()
                 if line.startswith("exec ") or (line.startswith("compose ") and " exec " in line)]
    assert len(read_only) == 3
    assert read_only[0].endswith("exec docker-proxy haproxy -c -f /usr/local/etc/haproxy/haproxy.cfg")
    assert read_only[1].startswith("exec shazzzbot python ") and "http://docker-proxy:2375/info" in read_only[1]
    assert "exec -T shazzzbot python" in read_only[2] and read_only[2].endswith("ready /config/config.toml")


def test_existing_config_is_validated_before_any_restart(env):
    assert bot(env, "compose-image").returncode == 0
    app = runtime_app(env)
    with (app / "config.toml").open("a") as stream:
        stream.write("\nnot valid toml\n")
    root = Path(env["STUB_ROOT"])
    source_tar(root, "v1.2.4")
    setup_shkit.select_release(root, "v1.2.4")
    original, saved = (app / "compose.yaml").read_bytes(), backups(env)
    before = calls(env)
    result = bot(env, "compose-image", "--unattended")
    assert result.returncode == 1 and "config validation failed" in result.stderr
    assert " up " not in calls(env)[len(before):]
    assert (app / "compose.yaml").read_bytes() == original and backups(env) == saved


@pytest.mark.parametrize("resource", ["network", "image"])
def test_unowned_network_and_image_are_not_reused(env, resource):
    root = Path(env["STUB_ROOT"])
    if resource == "network":
        (root / "net").touch()
        (root / "net-owner").write_text("another install")
        result = bot(env, "compose-image", "--unattended", stdin="")
        assert result.returncode == 1 and "network shazzzbot_default is not owned" in result.stderr
        assert "network create" not in calls(env) and not backups(env)
    else:
        (root / "image").touch()
        stub = root / "bin" / "docker"
        pattern = 'printf \'%s\\n\' "${SHAZZZBOT_INSTALL_ID:-$SHAZZZBOT_APP_DIR}"'
        stub.write_text(stub.read_text().replace(pattern, 'echo another-image'))
        result = bot(env, "compose-build", "--unattended", stdin="")
        image = runtime_metadata(env)["dev_image"]
        assert result.returncode == 1 and f"image {image} is not owned" in result.stderr
        assert not re.search(r"^tag ", calls(env), re.MULTILINE)


@pytest.mark.skipif(not os.environ.get("SHAZZZBOT_WIZARD_IMAGE"), reason="requires the local wizard test image")
def test_wizard_in_the_real_read_only_container(tmp_path):
    image = os.environ["SHAZZZBOT_WIZARD_IMAGE"]
    out = tmp_path / "out"
    out.mkdir()
    if os.geteuid() != 0:
        out.chmod(0o703)
    names = {"SHAZZZBOT_DISCORD_TOKEN": TOKEN, "SHAZZZBOT_GUILD_ID": GUILD,
             "SHAZZZBOT_STATUS_CHANNEL_ID": STATUS}
    command = ["docker", "run", "--rm", "-i", "--read-only", "--network", "none", "--tmpfs",
               "/tmp:rw,noexec,nosuid,size=16m", "-e", "TMPDIR=/tmp", "--cap-drop", "ALL",
               "--security-opt", "no-new-privileges:true", "--user", "0"]
    for name in names:
        command += ["-e", name]
    for source, target in (("tools/setup_config.py", "setup_config.py"), (".env.example", ".env.example"),
                           ("config.example.toml", "config.example.toml")):
        command += ["-v", f"{ROOT / source}:/setup/{target}:ro"]
    command += ["-v", f"{out}:/out", image, "python", "-I", "-B", "/setup/setup_config.py", "--examples", "/setup",
                "--out", "/out", "--role", "bot", "--create", ".env", "--create", "config.toml", "--no-prompt"]
    result = subprocess.run(command, env={**os.environ, **names}, capture_output=True, text=True,
                            check=False, timeout=60)
    assert result.returncode == 0, result.stderr
    assert TOKEN not in result.stdout + result.stderr + " ".join(command)
    assert sorted(p.name for p in out.iterdir()) == [".env", "config.toml"]
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 and p.stat().st_size for p in out.iterdir())
    configure = (ROOT / "tools/setup_configure.sh").read_text()
    launch = configure.split('docker run --rm -i ', 1)[1].split('"$(wizard_image)"', 1)[0]
    assert "--read-only" in launch and "--tmpfs /tmp:rw,noexec,nosuid,size=16m" in launch
    assert "-e TMPDIR=/tmp" in launch and "--user 0" in launch


def test_secret_prompts_keep_a_tty_when_output_is_captured(env):
    fresh = {key: value for key, value in env.items() if key != "SHAZZZBOT_WIZARD_PYTHON"}
    master, slave = pty.openpty()
    try:
        os.write(master, b"y\n")
        script = Path(env["STUB_ROOT"]) / "bundle" / "setup.sh"
        result = subprocess.run(["bash", str(script), "--role", "bot", "--method", "compose-image", "--no-helper"],
                                env=fresh, stdin=slave, capture_output=True, text=True, check=False, timeout=180)
    finally:
        os.close(master)
        os.close(slave)
    assert result.returncode == 1 and "untrusted .env" in result.stderr
    assert "run --rm -i -t --read-only" in calls(env)
    assert TOKEN not in result.stdout + result.stderr + calls(env)


@pytest.mark.skipif(not os.environ.get("SHAZZZBOT_WIZARD_IMAGE"), reason="requires the local wizard test image")
def test_validation_uses_root_private_staging_in_the_real_read_only_container(tmp_path):
    image = os.environ["SHAZZZBOT_WIZARD_IMAGE"]
    source, stage = tmp_path / "source", tmp_path / "stage"
    for folder in (source, stage):
        folder.mkdir(mode=0o703)
        folder.chmod(0o703)
    common = ["docker", "run", "--rm", "--read-only", "--network", "none", "--tmpfs",
              "/tmp:rw,noexec,nosuid,size=16m", "-e", "TMPDIR=/tmp", "--cap-drop", "ALL",
              "--security-opt", "no-new-privileges:true"]
    factory = common + ["--user", "10001", "-e", "DISCORD_TOKEN", "-e", "CANDIDATE_CONFIG", "-v",
                        f"{source}:/candidate", image, "python", "-I", "-B", "-c",
                        ("import os,pathlib; os.umask(0o077); root=pathlib.Path('/candidate'); "
                        "(root/'.env').write_text('DISCORD_TOKEN='+os.environ['DISCORD_TOKEN']); "
                        "(root/'config.toml').write_text(os.environ['CANDIDATE_CONFIG'])")]
    result = subprocess.run(factory, env={**os.environ, "DISCORD_TOKEN": TOKEN,
                            "CANDIDATE_CONFIG": (f"config_format = 1\nguild_id = {GUILD}\n"
                                                 f"[[outputs]]\nchannel = {STATUS}\n")},
                            capture_output=True, text=True, check=False, timeout=60)
    assert result.returncode == 0, result.stderr
    assert (source / "config.toml").stat().st_uid == 10001
    assert (source / "config.toml").stat().st_mode & 0o077 == 0

    def validate(folder):
        command = common + ["--user", "0", "-v", f"{ROOT / 'tools/setup_config.py'}:/setup/setup_config.py:ro",
                            "-v", f"{folder}:/candidate:ro", image, "python", "-I", "-B", "/setup/setup_config.py",
                            "--validate", "/candidate", "bot"]
        return subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
    assert validate(source).returncode != 0
    prepare = common + ["--cap-add", "DAC_OVERRIDE", "--user", "0", "-v", f"{source}:/source:ro",
                        "-v", f"{stage}:/stage", image, "python", "-I", "-B", "-c",
                        ("import os,pathlib; os.umask(0o077); "
                        "[(pathlib.Path('/stage')/n).write_bytes((pathlib.Path('/source')/n).read_bytes()) "
                        "for n in ('.env','config.toml')]")]
    result = subprocess.run(prepare, capture_output=True, text=True, check=False, timeout=60)
    assert result.returncode == 0, result.stderr
    result = validate(stage)
    assert result.returncode == 0, result.stderr
    assert TOKEN not in result.stdout + result.stderr + " ".join(factory + prepare)
    body = (ROOT / "tools/setup_prereqs.sh").read_text()
    assert '-v "$candidate:/candidate:ro"' in body


def test_inherited_shell_tracing_cannot_print_the_bot_token(env):
    result = bot({**env, "SHELLOPTS": "xtrace"}, "docker-run", "--unattended", stdin="")
    assert result.returncode == 0, result.stderr
    assert TOKEN not in result.stdout + result.stderr + calls(env)
