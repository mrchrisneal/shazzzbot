import base64
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from shazzzbot.helper import footprint
from tools import setup_layout as layout
from tools import setup_pack as pack


def test_relay_pairing_reads_credentials_from_the_committed_generation(tmp_path):
    from tests.test_setup_data import OWNER, make_data_generation, write_selection
    from tools.setup_data_consumer import relay_pair, selected
    from tools.setup_files import write_safe

    legacy = tmp_path / "data"
    legacy.mkdir(mode=0o700)
    os.chown(legacy, 10001, -1)
    prior = selected(tmp_path, OWNER, 10001)
    active = make_data_generation(tmp_path, "data.20000101-000000.111111111111")
    write_selection(tmp_path, active, prior)
    write_safe(tmp_path / ".env", b"RELAY_DIR=/data/private\n")
    for root, token in ((legacy, "p" * 32), (active.path(tmp_path), "n" * 32)):
        directory = root / "private"
        directory.mkdir(mode=0o700)
        os.chown(directory, 10001, -1)
        cert = base64.b64encode(token.encode())
        for name, raw in (("cert.pem", b"-----BEGIN CERTIFICATE-----\n" + cert + b"\n-----END CERTIFICATE-----\n"),
                          ("api.key", token.encode())):
            path = directory / name
            path.write_bytes(raw)
            path.chmod(0o600)
            os.chown(path, 10001, -1)
    assert relay_pair(tmp_path, OWNER) == ("n" * 32, hashlib.sha256(b"n" * 32).hexdigest())


@pytest.mark.parametrize("returncode,length", [(1, 0), (0, 16 * 1024**2 + 1), (0, 1)])
def test_pack_git_is_bounded_and_disables_hooks(tmp_path, monkeypatch, returncode, length):
    commands = []

    def run(argv, **kwargs):
        commands.append((argv, kwargs))
        return SimpleNamespace(returncode=returncode, stdout=b"x" * length)

    monkeypatch.setattr(pack.subprocess, "run", run)
    if returncode or length > 16 * 1024**2:
        with pytest.raises(ValueError, match="operation failed"):
            pack.git(tmp_path, "status")
    else:
        assert pack.git(tmp_path, "status") == b"x"
    argv, options = commands[0]
    assert "core.hooksPath=/dev/null" in argv and "core.fsmonitor=false" in argv
    assert options["timeout"] == 120 and options["env"]["GIT_OPTIONAL_LOCKS"] == "0"


@pytest.fixture
def source_pack(tmp_path, monkeypatch):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    archive = tmp_path / "source.pack"
    archive.write_bytes(b"PACK")
    commands = []
    answers = {}

    def git(directory, *args, **kwargs):
        assert directory == root
        commands.append(args)
        if args[0] == "init":
            (root / ".git").mkdir(mode=0o700)
        if args[0] == "unpack-objects":
            assert kwargs["input_file"].read() == b"PACK"
        defaults = {"cat-file": b"commit\n", "ls-tree": b"tools/setup.py\0"}
        return answers.get(args[0], defaults.get(args[0], b""))

    monkeypatch.setattr(pack, "git", git)
    return root, archive, commands, answers


def test_pack_apply_initializes_private_source_and_keeps_shallow_boundaries(source_pack):
    root, archive, commands, _answers = source_pack
    revision = "a" * 40
    pack.apply(root, archive, revision, "https://example.invalid/project.git")
    assert ("init", "-q", "-b", "main") in commands
    assert ("reset", "--hard", revision) in commands
    assert (root / ".git/shallow").read_text() == revision + "\n"
    pack.apply(root, archive, "b" * 40, "https://example.invalid/project.git")
    assert commands.count(("init", "-q", "-b", "main")) == 1
    assert (root / ".git/shallow").read_text().splitlines() == [revision, "b" * 40]


@pytest.mark.parametrize("failure", ["revision", "dirty", "large", "object", "reserved", "unidentified"])
def test_pack_apply_refuses_invalid_source(source_pack, monkeypatch, failure):
    root, archive, _commands, answers = source_pack
    revision = "not-a-sha" if failure == "revision" else "a" * 40
    if failure == "unidentified":
        (root / "unowned").write_bytes(b"retain")
    elif failure == "dirty":
        answers["status"] = b" M tools/setup.py\n"
    elif failure == "object":
        answers["cat-file"] = b"tree\n"
    elif failure == "reserved":
        answers["ls-tree"] = b".env\0"
    elif failure == "large":
        actual = os.fstat
        monkeypatch.setattr(pack.os, "fstat", lambda fd: SimpleNamespace(
            st_size=512 * 1024**2 + 1, st_uid=actual(fd).st_uid, st_mode=actual(fd).st_mode))
    with pytest.raises(ValueError):
        pack.apply(root, archive, revision, "https://example.invalid/project.git")


def test_private_git_environment_ignores_ambient_git_redirects(monkeypatch):
    monkeypatch.setenv("GIT_DIR", "/public/.git")
    monkeypatch.setenv("GIT_WORK_TREE", "/public/source")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/public/config")
    monkeypatch.setenv("GIT_ALTERNATE_OBJECT_DIRECTORIES", "/public/objects")
    monkeypatch.setenv("SHAZZZBOT_TEST_KEEP", "kept")
    env = pack.environment()
    assert env["SHAZZZBOT_TEST_KEEP"] == "kept"
    assert {name: value for name, value in env.items() if name.startswith("GIT_")} == {
        "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_ATTR_NOSYSTEM": "1"}


@pytest.mark.parametrize("name", ["commondir", "objects/info/alternates",
                                  "objects/info/http-alternates", "info/grafts"])
def test_private_pack_rejects_external_git_object_metadata(source_pack, name):
    root, archive, commands, _answers = source_pack
    path = root / ".git" / name
    path.parent.mkdir(parents=True)
    path.write_text("/public/objects\n")
    with pytest.raises(ValueError, match="outside"):
        pack.apply(root, archive, "a" * 40, "https://example.invalid/project.git")
    assert commands == []



IDENTIFIER = "a" * 32
IMAGE = "sha256:" + "b" * 64


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("SHAZZZBOT_INSTALL_ID", IDENTIFIER)
    monkeypatch.setenv("SHAZZZBOT_INSTALL_ROLE", "bot")
    root = tmp_path / "app"
    root.mkdir(mode=0o700)
    return root


@pytest.mark.parametrize("role,project", [("bot", "shazzzbot"), ("relay", "shazzzbot_relay")])
def test_context_has_only_the_explicit_install_identity_and_role(app, monkeypatch, role, project):
    monkeypatch.setenv("SHAZZZBOT_INSTALL_ROLE", role)
    repository = "shazzzbot-" + hashlib.sha256(IDENTIFIER.encode()).hexdigest()[:16]
    assert layout.context() == {"install_id": IDENTIFIER, "role": role, "project": project,
                                "dev_image": repository + ":dev", "prev_image": repository + ":prev"}
    assert list(app.iterdir()) == []


@pytest.mark.parametrize("identifier", [None, "", "bad", "A" * 32, "a" * 32 + ":" + "b" * 64])
def test_context_refuses_missing_or_invalid_ids(app, monkeypatch, identifier):
    if identifier is None:
        monkeypatch.delenv("SHAZZZBOT_INSTALL_ID")
    else:
        monkeypatch.setenv("SHAZZZBOT_INSTALL_ID", identifier)
    with pytest.raises(ValueError, match="install id"):
        layout.context()
    assert list(app.iterdir()) == []


@pytest.mark.parametrize("role", [None, "", "other"])
def test_context_refuses_missing_or_unknown_roles(app, monkeypatch, role):
    if role is None:
        monkeypatch.delenv("SHAZZZBOT_INSTALL_ROLE")
    else:
        monkeypatch.setenv("SHAZZZBOT_INSTALL_ROLE", role)
    with pytest.raises(ValueError, match="role"):
        layout.context()


def test_state_reads_only_the_private_deployment_state(app):
    assert layout.state(app) == ""
    state = app / ".setup-state"
    state.write_bytes(layout.state_data("compose-build", "bot", "a" * 40))
    state.chmod(0o600)
    assert layout.state(app) == "compose-build bot " + "a" * 40
    state.chmod(0o644)
    with pytest.raises(ValueError, match="secret file"):
        layout.state(app)


@pytest.mark.parametrize("change", [{"extra": 1}, {"method": "unknown"}, {"role": "other"},
                                    {"role": "relay", "method": "bot-only"}, {"ref": 1}, {"ref": "bad"}])
def test_deployment_state_rejects_malformed_records_without_rewriting(app, change):
    value = {"format": 1, "method": "compose-image", "role": "bot", "ref": "v1.2.3", **change}
    path = app / ".setup-state"
    path.write_text(json.dumps(value))
    path.chmod(0o600)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="invalid deployment state"):
        layout.state(app)
    assert path.read_bytes() == before


def test_deployment_state_future_format_refuses_without_rewrite(app):
    path = app / ".setup-state"
    path.write_text(json.dumps({"format": 2}))
    path.chmod(0o600)
    with pytest.raises(ValueError, match="written by a newer Shazzzbot"):
        layout.state(app)
    assert json.loads(path.read_bytes()) == {"format": 2}


def test_environment_normalization_keeps_values_and_uses_the_fixed_ram_socket(app):
    env = app / ".env"
    special = ' space # hash "quoted" \\path \u00e9 '
    env.write_text("SPECIAL=" + json.dumps(special, ensure_ascii=False) + "\n")
    env.chmod(0o600)
    layout.normalize_environment(app, app, "bot")
    assert layout.dotenv(env.read_text()) == {"SPECIAL": special,
                                               "HELPER_SOCKET_DIR": str(footprint.WORK / "socket")}


def test_relay_environment_is_not_rewritten_and_missing_env_is_not_created(app):
    env = app / ".env"
    original = "CUSTOM_KEY=private\nHELPER_SOCKET_DIR=/private/socket\n"
    env.write_text(original)
    env.chmod(0o600)
    layout.normalize_environment(app, app, "relay")
    assert env.read_text() == original
    layout.normalize_environment(app, app, "bot")
    values = layout.dotenv(env.read_text())
    assert values == {"CUSTOM_KEY": "private", "HELPER_SOCKET_DIR": str(footprint.WORK / "socket")}
    env.unlink()
    layout.normalize_environment(app, app, "bot")
    assert not env.exists()


@pytest.mark.parametrize("role,file", [("bot", "compose.yaml"), ("relay", "compose.relay.yaml")])
def test_current_compose_files_use_owned_images_data_and_networks(app, monkeypatch, role, file):
    monkeypatch.setenv("SHAZZZBOT_INSTALL_ROLE", role)
    value = layout.context()
    (app / "config.toml").touch(mode=0o600)
    notify = app.parent / "notify"
    notify.mkdir()
    _env(app, f"NOTIFY_DIR={notify}\n")
    template = Path(file).read_text()
    compiled = layout.render_compose(template, value, app)
    original = "".join(line for line in template.splitlines(keepends=True)
                       if not line.startswith(("      # BEGIN ", "      # END ")))
    expected = original.replace(layout.NOTIFY_SOURCE, json.dumps(str(notify))).replace(
        layout.literal_bind("./data", "/data"), layout.literal_bind(json.dumps(str(app / "data")), "/data"))
    assert compiled == layout.compose(expected, value)
    assert layout.render_compose(original, value, app) == compiled
    assert "    build:" not in compiled
    assert "    image: " + value["dev_image"] in compiled
    assert f'source: "{app}/data"\n        target: /data\n' in compiled
    assert '    name: "' + value["project"] + '_default"' in compiled
    assert IDENTIFIER in compiled and "${SHAZZZBOT_INSTALL_ID:?run setup.sh}" in compiled


@pytest.mark.parametrize("helper", [False, True])
def test_api_compose_keeps_config_and_data_and_only_the_selected_helper_mount(app, api_mode, helper):
    config = app / "config.toml"
    config.touch(mode=0o600)
    config.write_text('[host]\nsource = "api"\n' + ("[helper]\n" if helper else ""))
    text = layout.render_compose(Path("compose.yaml").read_text(), layout.context(), app)
    services = yaml.safe_load(text)["services"]
    bot = services["shazzzbot"]
    assert bot["volumes"][:2] == ["./config.toml:/config/config.toml:ro",
                                  {"type": "bind", "source": str(app / "data"), "target": "/data",
                                   "bind": {"create_host_path": False}}]
    assert len(bot["volumes"]) == 2 + helper
    if helper:
        socket = bot["volumes"][-1]
        assert socket["target"] == "/run/shazzzbot-helper" and socket["read_only"] is True
        assert bot["group_add"] == ["${HELPER_GID:-10001}"]
    else:
        assert "group_add" not in bot
    assert services["docker-proxy"] == yaml.safe_load(Path("compose.yaml").read_text())["services"]["docker-proxy"]
    assert "/host/" not in text


@pytest.mark.parametrize(("role", "template", "service"), [
    ("bot", "compose.yaml", "shazzzbot"), ("relay", "compose.relay.yaml", "relay"),
])
def test_compose_bakes_the_generation_and_uses_two_strict_binds(app, monkeypatch, role, template, service):
    monkeypatch.setenv("SHAZZZBOT_INSTALL_ROLE", role)
    (app / "config.toml").touch(mode=0o600)
    name = "data.20261126-000000.0123456789ab"
    source = app / name
    text = layout.render_compose(Path(template).read_text(), layout.context(), app, source / "data")
    compiled = yaml.safe_load(text)["services"][service]
    assert compiled["environment"]["SHAZZZBOT_DATA_GENERATION"] == name
    mounts = {m["target"]: m for m in compiled["volumes"] if isinstance(m, dict)}
    assert mounts["/data"] == {"type": "bind", "source": str(source / "data"), "target": "/data",
                              "bind": {"create_host_path": False}}
    assert mounts["/run/shazzzbot-upgrade"] == {
        "type": "bind", "source": str(source), "target": "/run/shazzzbot-upgrade", "read_only": True,
        "bind": {"create_host_path": False},
    }


@pytest.mark.parametrize(("old", "new", "error"), [
    ("      # BEGIN FILE HOST MOUNTS\n", "", "FILE HOST MOUNTS"),
    ("      # END HELPER SOCKET MOUNT\n", "", "HELPER SOCKET MOUNT"),
    ("/proc:/host/proc:ro", "/proc:/host/proc", "FILE HOST MOUNTS"),
    ("      - ./config.toml", "      - /proc:/host/proc:ro\n      - ./config.toml", "unexpected host bind"),
])
def test_invalid_api_compose_layout_fails_closed(app, api_mode, old, new, error):
    config = app / "config.toml"
    config.touch(mode=0o600)
    config.write_text('[host]\nsource = "api"\n')
    template = Path("compose.yaml").read_text().replace(old, new, 1)
    with pytest.raises(ValueError, match=error):
        layout.render_compose(template, layout.context(), app)


@pytest.mark.parametrize("role,service", [("bot", "shazzzbot"), ("relay", "relay")])
def test_rollback_pins_the_verified_image_and_never_builds(app, monkeypatch, role, service):
    monkeypatch.setenv("SHAZZZBOT_INSTALL_ROLE", role)
    file = app / "compose.yaml"
    file.write_text("services:\n  " + service + ":\n    build: {context: /source}\n"
                    "    image: shazzzbot:dev\n  other:\n    image: keep\n")
    layout.rollback_compose(app, file, IMAGE)
    assert "    image: " + IMAGE in file.read_text()
    assert "    image: keep" in file.read_text() and "    build:" not in file.read_text()
    with pytest.raises(ValueError, match="rollback image"):
        layout.rollback_compose(app, file, "latest")
    file.write_text("services:\n  other:\n    image: keep\n")
    with pytest.raises(ValueError, match="no image for " + service):
        layout.rollback_compose(app, file, IMAGE)


def test_rollback_pins_bot_and_proxy_images_independently(app):
    proxy = "sha256:" + "b" * 64
    file = app / "compose.yaml"
    original = "services:\n  shazzzbot:\n    image: shazzzbot:dev\n  docker-proxy:\n    image: haproxy:old\n"
    for bot_pin, proxy_pin in ((IMAGE, proxy), ("", proxy), (IMAGE, "")):
        file.write_text(original)
        layout.rollback_compose(app, file, bot_pin, proxy_pin)
        text = file.read_text()
        assert ("    image: " + (bot_pin or "shazzzbot:dev")) in text
        assert ("    image: " + (proxy_pin or "haproxy:old")) in text
    with pytest.raises(ValueError, match="rollback image"):
        layout.rollback_compose(app, file, "", "")
    file.write_text("services:\n  shazzzbot:\n    image: shazzzbot:dev\n")
    with pytest.raises(ValueError, match="no image for docker-proxy"):
        layout.rollback_compose(app, file, IMAGE, proxy)


def _env(app, text):
    (app / ".env").write_text(text)
    (app / ".env").chmod(0o600)


def _notify_volumes(text):
    volumes = yaml.safe_load(text)["services"]["shazzzbot"]["volumes"]
    return [v["source"] for v in volumes if isinstance(v, dict) and v["target"] == "/host/notifications"]


@pytest.mark.parametrize(("case", "suffix"), [("present", ""), ("present", "/"), ("present", "/."), ("missing", ""),
                                              ("symlink", ""), ("symlink", "/"), ("symlink", "/."), ("relative", "")])
def test_file_compose_binds_notifications_only_from_the_env_folder(app, monkeypatch, capsys, case, suffix):
    (app / "config.toml").touch(mode=0o600)
    notify = app.parent / "notify"
    if case == "present":
        notify.mkdir()
    if case == "symlink":
        (app.parent / "real").mkdir()
        notify.symlink_to(app.parent / "real")
    _env(app, f"NOTIFY_DIR={'notify' if case == 'relative' else notify}{suffix}\n")
    monkeypatch.setenv("NOTIFY_DIR", str(app.parent / "shell"))
    text = layout.render_compose(Path("compose.yaml").read_text(), layout.context(), app)
    assert "NOTIFY MOUNT" not in text and "shell" not in text
    if case == "present" and suffix != "/.":
        assert _notify_volumes(text) == [str(notify)] and "create_host_path: false" in text
    else:
        assert _notify_volumes(text) == [] and "starting without Unraid notifications" in capsys.readouterr().err


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("env_present", [False, True])
def test_rollback_drops_a_restored_notifications_bind_only_when_its_source_is_gone(app, monkeypatch, legacy,
                                                                                  env_present):
    monkeypatch.setenv("NOTIFY_DIR", str(app.parent / "shell"))
    (app / "config.toml").touch(mode=0o600)
    there, gone = app.parent / "there", app.parent / "gone"
    there.mkdir()
    _env(app, f"NOTIFY_DIR={there if env_present else gone}\n")
    text = layout.render_compose(Path("compose.yaml").read_text(), layout.context(), app)
    rendered = [layout.NOTIFY_BIND.format(layout.NOTIFY_SOURCE)] if legacy else \
        [layout.NOTIFY_BIND.format(json.dumps(str(path))) for path in (there, gone)]
    text = text.replace(layout.NOTIFY_BIND.format(json.dumps(str(there))), "")
    file = app / "compose.yaml"
    file.write_text(text.replace("      - ./config.toml", "".join(rendered) + "      - ./config.toml", 1))
    layout.rollback_compose(app, file, IMAGE)
    assert _notify_volumes(file.read_text()) == ([str(there)] if env_present or not legacy else [])
    assert "NOTIFY_DIR" not in file.read_text() and "shell" not in file.read_text()


@pytest.mark.parametrize("helper", [None, False, True])
def test_a_bad_or_unmarked_notify_block(app, api_mode, helper):
    config = app / "config.toml"
    config.touch(mode=0o600)
    if helper is not None:
        config.write_text('[host]\nsource = "api"\n' + ("[helper]\n" if helper else ""))
    template = Path("compose.yaml").read_text()
    for bad in ("      # END NOTIFY MOUNT\n", "      # BEGIN NOTIFY MOUNT\n"):
        with pytest.raises(ValueError, match="NOTIFY MOUNT"):
            layout.render_compose(template.replace(bad, "", 1), layout.context(), app)
    strict = "        read_only: true\n        bind:\n          create_host_path: false"
    with pytest.raises(ValueError, match="NOTIFY MOUNT"):
        layout.render_compose(template.replace(strict, strict.replace("true", "false"), 1), layout.context(), app)
    unmarked = template.replace("      # BEGIN NOTIFY MOUNT\n", "").replace("      # END NOTIFY MOUNT\n", "")
    render = layout.render_compose
    assert render(unmarked, layout.context(), app) == render(template, layout.context(), app)


def test_bot_mounts_refuse_a_helper_that_is_not_a_table(app, api_mode):
    config = app / "config.toml"
    config.touch(mode=0o600)
    assert layout.bot_mounts(config) == "files"
    config.write_text('helper = 1\n[host]\nsource = "api"\n')
    with pytest.raises(TypeError, match="invalid helper table"):
        layout.bot_mounts(config)


def test_compose_without_both_services_or_with_a_broken_file_block_fails_closed(app):
    (app / "config.toml").touch(mode=0o600)
    template = Path("compose.yaml").read_text()
    with pytest.raises(ValueError, match="missing the bot or proxy"):
        layout.render_compose(template.replace("  docker-proxy:\n", "  proxy:\n"), layout.context(), app)
    with pytest.raises(ValueError, match="FILE HOST MOUNTS"):
        layout.render_compose(template.replace("/proc:/host/proc:ro", "/proc:/host/proc", 1), layout.context(), app)


def restored(*volumes, **extra):
    return json.dumps({"services": {"shazzzbot": {"volumes": [
        {"target": target, "type": kind, "read_only": ro} for target, kind, ro in volumes], **extra}}}).encode()


CONFIG = ("/config/config.toml", "bind", True)
DATA = ("/data", "bind", False)
SOCKET = ("/run/shazzzbot-helper", "bind", True)


@pytest.mark.parametrize(("data", "profile"), [
    (restored(DATA, CONFIG), "api"), (restored(CONFIG, DATA, SOCKET), "api-helper")])
def test_restored_api_mounts_match_the_profile(data, profile):
    layout.check_api_mounts(data, profile)


@pytest.mark.parametrize(("data", "profile"), [
    (restored(CONFIG, DATA, SOCKET), "api"),
    (restored(CONFIG, DATA), "api-helper"),
    (restored(CONFIG, DATA), "files"),
    (restored(CONFIG, ("/data", "bind", 0)), "api"),
    (restored(CONFIG, DATA, ("/host/proc", "bind", True)), "api"),
    (restored(("/config/config.toml", "bind", False), DATA), "api"),
    (restored(CONFIG, DATA, volumes_from=["other"]), "api"),
    (restored(CONFIG, DATA, secrets=["token"]), "api"),
    (b'{"services": {}}', "api"),
    (b"not json", "api"),
    pytest.param(restored(DATA, CONFIG).ljust(1024 * 1024 + 1), "api", id="valid-but-oversized"),
])
def test_restored_api_mounts_refuse_anything_else(data, profile):
    with pytest.raises(ValueError, match="do not match the required profile"):
        layout.check_api_mounts(data, profile)


RELEASED_DATA_BIND = "      - ./data:/data\n"


def test_render_data_bind_upgrades_the_released_short_bind_and_sets_the_generation(app):
    data = app / "data.20261126-000000.0123456789ab" / "data"
    template = ("services:\n  relay:\n    environment:\n      SHAZZZBOT_ROLE: relay\n"
                "    volumes:\n" + RELEASED_DATA_BIND)
    service = yaml.safe_load(layout.render_data_bind(template, app, data))["services"]["relay"]
    assert service["environment"] == {"SHAZZZBOT_ROLE": "relay", "SHAZZZBOT_DATA_GENERATION": data.parent.name}
    assert [(row["target"], row["source"], row.get("read_only", False), row["bind"])
            for row in service["volumes"]] == [
        ("/data", str(data), False, {"create_host_path": False}),
        (layout.UPGRADE_TARGET, str(data.parent), True, {"create_host_path": False}),
    ]


@pytest.mark.parametrize(("binds", "role", "generation", "reason"), [
    ("", "relay", "", "Compose template is missing its unique data bind"),
    (RELEASED_DATA_BIND * 2, "relay", "", "Compose template is missing its unique data bind"),
    (RELEASED_DATA_BIND, "relay", "      SHAZZZBOT_DATA_GENERATION: unexpected\n",
     "invalid Compose template data generation setting"),
    (RELEASED_DATA_BIND, "unknown", "", "Compose template has no application role"),
])
def test_render_data_bind_refuses_an_ambiguous_template(app, binds, role, generation, reason):
    template = ("services:\n  relay:\n    environment:\n"
                f"      SHAZZZBOT_ROLE: {role}\n{generation}    volumes:\n{binds}")
    with pytest.raises(ValueError, match=f"^{reason}$"):
        layout.render_data_bind(template, app, app / "data")


def test_restore_data_binds_replaces_both_released_and_generated_mounts(app):
    text = ("services:\n  relay:\n    volumes:\n" + RELEASED_DATA_BIND
            + layout.literal_bind("/old", layout.UPGRADE_TARGET, readonly=True)
            + "      - /other:/untouched:ro\n")
    path = str(app / "kept$store")
    result = yaml.safe_load(layout.restore_data_binds(text, {
        "/data": path + "/data", layout.UPGRADE_TARGET: path,
    }))["services"]["relay"]["volumes"]
    assert result == [
        {"type": "bind", "source": path.replace("$", "$$") + "/data", "target": "/data",
         "bind": {"create_host_path": False}},
        {"type": "bind", "source": path.replace("$", "$$"), "target": layout.UPGRADE_TARGET, "read_only": True,
         "bind": {"create_host_path": False}},
        "/other:/untouched:ro",
    ]


@pytest.mark.parametrize("count", [0, 2])
def test_restore_data_binds_requires_one_mount_for_each_recorded_target(app, count):
    with pytest.raises(ValueError, match=r"^previous Compose file lacks its recorded /data bind$"):
        layout.restore_data_binds(RELEASED_DATA_BIND * count, {"/data": str(app / "kept")})


def test_rollback_leaves_an_unrecognized_notification_source_intact(app):
    file = app / "compose.yaml"
    bind = layout.NOTIFY_BIND.format("${CUSTOM_NOTIFICATIONS}")
    file.write_text("services:\n  shazzzbot:\n    image: old\n    volumes:\n" + bind)
    layout.rollback_compose(app, file, IMAGE)
    assert file.read_text() == "services:\n  shazzzbot:\n    image: " + IMAGE + "\n    volumes:\n" + bind


@pytest.mark.parametrize("generation", [False, True])
def test_restored_api_mounts_only_admit_the_upgrade_mount_for_generations(generation):
    data = restored(CONFIG, DATA, (layout.UPGRADE_TARGET, "bind", True))
    if generation:
        layout.check_api_mounts(data, "api", generation=True)
    else:
        with pytest.raises(ValueError, match=r"^restored API Compose mounts do not match the required profile$"):
            layout.check_api_mounts(data, "api")


def test_rollback_labels_only_pinned_services_and_rejects_an_invalid_transaction(app):
    file = app / "compose.yaml"
    file.write_text("services:\n  shazzzbot:\n    image: old\n    labels: {keep: bot}\n"
                    "  docker-proxy:\n    image: proxy\n    labels: {keep: proxy}\n")
    original = file.read_bytes()
    with pytest.raises(ValueError, match=r"^invalid rollback transaction$"):
        layout.rollback_compose(app, file, IMAGE, txn="invalid")
    assert file.read_bytes() == original
    txn = "20261126-000000.0123456789ab"
    layout.rollback_compose(app, file, IMAGE, txn=txn)
    services = yaml.safe_load(file.read_bytes())["services"]
    assert services["shazzzbot"] == {"image": IMAGE, "labels": {"keep": "bot", "org.shazzzbot.rollback": txn}}
    assert services["docker-proxy"] == {"image": "proxy", "labels": {"keep": "proxy"}}


def test_rollback_compose_writes_the_recorded_ports(app):
    file = app / "compose.yaml"
    file.write_text('services:\n  shazzzbot:\n    image: old\n    ports:\n      - "9999:8443"\n'
                    '  docker-proxy:\n    image: proxy\n')
    layout.rollback_compose(app, file, IMAGE, ports={"shazzzbot": [("127.0.0.1", "8443", 8443, "tcp")]})
    services = yaml.safe_load(file.read_bytes())["services"]
    assert services["shazzzbot"] == {"image": IMAGE, "ports": [
        {"target": 8443, "published": "8443", "protocol": "tcp", "host_ip": "127.0.0.1"}]}
    assert services["docker-proxy"] == {"image": "proxy"}


@pytest.mark.parametrize("existing", ["block", "empty", "missing"])
def test_rollback_pins_port_records_without_changing_other_services(existing):
    block = {
        "block": '    ports:\n      - "${RELAY_BIND}:18443:8443"\n',
        "empty": "    ports: []\n",
        "missing": "",
    }[existing]
    original = ("services:\n  relay:\n    image: old\n" + block + "    env_file: .env\n"
                '  sibling:\n    image: sibling\n    ports:\n      - "1234:1234"\n')
    expected = [{"target": 8443, "published": "8443", "protocol": "tcp"},
                {"target": 8443, "published": "8443", "protocol": "tcp", "host_ip": "::1"},
                {"target": 8443, "published": "8443", "protocol": "udp", "host_ip": "127.0.0.1"}]
    bindings = [(row.get("host_ip", ""), "8443", 8443, row["protocol"]) for row in expected]
    pinned = layout.pin_rollback_images(original, {"relay": IMAGE}, "relay", ports={"relay": bindings})
    services = yaml.safe_load(pinned)["services"]
    assert services["relay"] == {"image": IMAGE, "ports": expected, "env_file": ".env"}
    assert services["sibling"] == yaml.safe_load(original)["services"]["sibling"]
    removed = layout.pin_rollback_images(pinned, {"relay": IMAGE}, "relay", ports={"relay": []})
    assert yaml.safe_load(removed)["services"]["relay"] == {"image": IMAGE, "env_file": ".env"}


def test_rollback_port_pinning_logs_each_slot_in_debug(monkeypatch, capsys):
    monkeypatch.setenv("SHAZZZBOT_SETUP_DEBUG", "1")
    layout.pin_rollback_images("services:\n  relay:\n    image: old\n", {"relay": IMAGE}, "relay",
                               ports={"relay": [("", "8443", 8443, "tcp")]})
    assert capsys.readouterr().err == "DEBUG: Pinned 1 rollback port bindings for relay\n"


@pytest.mark.parametrize("text", ["services:\n  other:\n    image: old\n",
                                  "services:\n  relay:\n    image: old\n  relay:\n    image: old\n"],
                         ids=["missing", "repeated"])
def test_rollback_port_pinning_needs_one_service_block(text):
    with pytest.raises(ValueError, match=r"^rollback template has no unique service for the recorded ports$"):
        layout._pin_rollback_ports(text, {"relay": []})


def test_rollback_port_slots_must_match_the_image_pins():
    with pytest.raises(ValueError, match=r"^rollback port slots differ from the recorded images$"):
        layout.pin_rollback_images("services:\n  relay:\n    image: old\n", {"relay": IMAGE}, "relay", ports={})


@pytest.mark.parametrize("block", [
    '    ports: *ports\n',
    '    ports: []\n    "ports": []\n',
])
def test_rollback_refuses_ambiguous_ports_blocks(block):
    original = "services:\n  relay:\n    image: old\n" + block
    with pytest.raises(ValueError, match=r"^unsupported previous Compose ports block$"):
        layout.pin_rollback_images(original, {"relay": IMAGE}, "relay", ports={"relay": []})
