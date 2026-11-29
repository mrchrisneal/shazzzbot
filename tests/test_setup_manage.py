import hashlib
import io
import json
import os
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from shazzzbot.helper import footprint
from tests.test_setup_artifacts import make_release
from tools import setup_data, setup_data_consumer, setup_data_retention, setup_helper, setup_layout, setup_verify
from tools import setup_manage as manage
from tools import setup_transaction as transaction


@pytest.fixture
def tree(tmp_path, monkeypatch):
    app, helper = tmp_path / "app", tmp_path / "helper"
    app.mkdir(mode=0o700)
    helper.mkdir(mode=0o700)
    machine = tmp_path / "machine-id"
    machine.write_text("1" * 32)
    monkeypatch.setenv("SHAZZZBOT_MACHINE_ID", str(machine))
    monkeypatch.setenv("SHAZZZBOT_INSTALL_ID", "a" * 32)
    return app, helper, tmp_path / "backups", machine


def test_path_operation_does_not_import_config_or_helper(tmp_path):
    code = """
import runpy
import sys
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
assert not {"tools.setup_config", "tools.setup_helper"} & sys.modules.keys()
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", code, manage.__file__, "path", str(tmp_path)],
                            text=True, capture_output=True, check=True, timeout=15)
    assert result.stdout == f"{tmp_path}\n"


def stdin(monkeypatch, value):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(value)))


def test_release_signature_dispatch_returns_only_the_captured_verified_document(tmp_path, monkeypatch, capsys):
    path, value = make_release(tmp_path)
    original = path.read_bytes()
    seen = []

    def signed(document, source, signers, work, *, raw):
        seen.append((document, source, signers, work, raw))
        path.write_bytes(b"changed after signature verification")

    monkeypatch.setattr(setup_verify, "signed_release", signed)
    manage.manage(["release-signed", str(path), "v1.2.3", "https://example.com/download",
                   str(tmp_path / "signers"), str(tmp_path)])
    assert json.loads(capsys.readouterr().out) == value
    assert seen == [(value, "https://example.com/download", tmp_path / "signers", tmp_path, original)]
    stdin(monkeypatch, original)
    manage.manage(["release-data", "v1.2.3", "image"])
    assert capsys.readouterr().out == value["image"] + "\n"


@pytest.mark.parametrize("error", [setup_verify.Cannot("missing signature"), setup_verify.Changed("unsafe file")])
def test_missing_or_unsafe_signature_input_has_a_clean_cli_failure(tmp_path, monkeypatch, error):
    path, _ = make_release(tmp_path)

    def refused(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(setup_verify, "signed_release", refused)
    monkeypatch.setattr(sys, "argv", ["setup_manage.py", "release-signed", str(path), "v1.2.3",
                                      "https://example.com/download", str(tmp_path / "signers"), str(tmp_path)])
    with pytest.raises(SystemExit, match="installer file operation failed") as caught:
        manage.main()
    assert str(error) in str(caught.value)


def test_file_cli_dispatch_validates_reads_and_writes(tree, monkeypatch, capsys):
    app, _, _, machine = tree
    target = app / "file"
    stdin(monkeypatch, b"safe bytes")
    manage.manage(["write", str(target)])
    manage.manage(["trust", str(target)])
    manage.manage(["private", str(target)])
    manage.manage(["private", str(target), str(os.geteuid())])
    manage.manage(["trust", str(app)])
    manage.manage(["mkdir", str(app / "created")])
    manage.manage(["empty", str(app / "created")])
    manage.manage(["data-directory", str(app / "created"), str(os.geteuid())])
    (app / "linked").symlink_to(app / "created")
    with pytest.raises(OSError):
        manage.manage(["data-directory", str(app / "linked"), str(os.geteuid())])
    with pytest.raises(ValueError, match="not owned"):
        manage.manage(["empty", str(app)])
    manage.manage(["read", str(target)])
    assert capsys.readouterr().out == "safe bytes"
    manage.manage(["code", str(app)])
    manage.manage(["host", str(machine), str(app)])
    identifier = capsys.readouterr().out.strip()
    assert len(identifier) == 32 and int(identifier, 16) >= 0


def test_env_dispatch_uses_the_same_parser_and_never_logs_the_value(tree, monkeypatch, capsys):
    app, _, _, _ = tree
    env = app / ".env"
    env.write_text("A='some value' # comment\n")
    env.chmod(0o600)
    manage.manage(["env", str(env), "A"])
    assert capsys.readouterr().out == "some value\n"
    normalized = app / "normalized"
    manage.manage(["env-file", str(env), str(normalized)])
    assert normalized.read_text() == "A=some value\n"
    manage.manage(["env", str(app / "missing"), "A"])
    assert capsys.readouterr().out == "\n"


@pytest.mark.parametrize("case", [
    "quoted", "export", "absent", "matched", "unrelated", "invalid", "duplicate",
    "missing-identity", "identity-symlink", "identity-mode", "host", "app", "install_id", "role", "method", "ref",
])
def test_compose_stale_id_requires_the_exact_env_label_and_trusted_install(tree, capsys, case):
    app, _, _, _ = tree
    stale = "b" * 32
    install_id = os.environ["SHAZZZBOT_INSTALL_ID"]
    assignment = f"SHAZZZBOT_INSTALL_ID='{stale}'"
    lines = {
        "export": f"export SHAZZZBOT_INSTALL_ID = \"{stale}\" # previous install",
        "absent": "",
        "matched": f"SHAZZZBOT_INSTALL_ID={install_id}",
        "unrelated": "SHAZZZBOT_INSTALL_ID=" + "c" * 32,
        "invalid": "SHAZZZBOT_INSTALL_ID=wrong",
        "duplicate": f"{assignment}\n{assignment}",
    }
    env = private(app / ".env", f"UNRELATED=fixture-value\n{lines.get(case, assignment)}\n".encode())
    identity = {"format": 2, "host": "1" * 32, "app": str(app), "install_id": install_id,
                "role": "bot", "method": "compose-image", "ref": "v1.0.0"}
    if case in identity:
        identity[case] = "mismatch"
    path = app / ".setup-identity"
    if case != "missing-identity":
        private(path, json.dumps(identity).encode())
        if case == "identity-symlink":
            path.rename(app / "other")
            path.symlink_to(app / "other")
        elif case == "identity-mode":
            path.chmod(0o644)
    before = env.read_bytes()
    manage.manage(["compose-stale-id", str(app), stale, "bot", "compose-image", "v1.0.0"])
    out = capsys.readouterr()
    assert out == (f"{int(case in {'quoted', 'export'})}\n", "")
    assert env.read_bytes() == before


@pytest.mark.parametrize("bad", ["none", "path", "inode"])
def test_rollback_selection_dispatch_requires_its_recorded_helper(tree, monkeypatch, capsys, bad):
    app, helper, backups, _ = tree
    backups.mkdir(mode=0o700)
    journal = {"format": 2, "helper": str(helper), "helper_inode": [1, 2]}
    if bad == "path":
        journal["helper"] = str(app)
    elif bad == "inode":
        journal["helper_inode"] = None
    path = backups / "manifest.json"
    path.write_text(json.dumps(journal))
    path.chmod(0o600)
    stage = app / "rollback.pyz"
    seen = []

    def select(*args):
        seen.append(args)
        return "f" * 64

    monkeypatch.setattr(manage, "select_pinned_helper", select)
    if bad == "none":
        manage.manage(["select-helper", str(helper), str(stage), str(backups)])
        assert seen == [(helper, stage, [1, 2])]
        assert capsys.readouterr().out == "f" * 64 + "\n"
    else:
        with pytest.raises(ValueError, match="recorded installation"):
            manage.manage(["select-helper", str(helper), str(stage), str(backups)])
        assert seen == []


def test_detection_dispatch_is_read_only_and_checks_its_arguments(tree, monkeypatch, capsys):
    from tools import setup_detect

    app, helper, _, _ = tree
    args = [str(app), str(helper), str(helper / "hook"), "ghcr.io/example/shazzzbot", "v1.0.0", "bot", "/marker"]
    before = {str(path): path.read_bytes() for path in app.iterdir() if path.is_file()}
    seen = []

    def detect(*received):
        seen.append(received)
        return {"test": "report"}

    monkeypatch.setattr(setup_detect, "detect", detect)
    monkeypatch.setattr(setup_detect, "emit", lambda report: "line\t" + report["test"])
    manage.manage(["detect", *args])
    assert seen == [tuple(args)] and capsys.readouterr().out == "line\treport\n"
    assert {str(path): path.read_bytes() for path in app.iterdir() if path.is_file()} == before
    with pytest.raises(ValueError, match="seven arguments"):
        manage.manage(["detect", str(app)])


def test_cli_emits_versioned_deployment_state_and_reads_release_tag(tree, capsys):
    app, _, _, _ = tree
    manage.manage(["layout-state-data", str(app), "compose-image", "bot", "v1.2.3"])
    assert json.loads(capsys.readouterr().out) == {
        "format": 1, "method": "compose-image", "role": "bot", "ref": "v1.2.3"}
    release = app / "release.json"
    release.write_text(json.dumps({"format": 1, "version": "v1.2.3"}))
    manage.manage(["release-tag", str(release)])
    assert capsys.readouterr().out == "v1.2.3\n"


def test_state_fingerprint_tracks_metadata_and_the_directory_without_writing(tree, capsys):
    app, _, backups, _ = tree

    def fingerprint(root):
        manage.manage(["state-fingerprint", str(root), str(backups)])
        value = capsys.readouterr().out.strip()
        assert len(value) == 64 and int(value, 16) >= 0
        return value

    missing = app / "missing"
    assert fingerprint(missing) == fingerprint(missing) and not missing.exists()
    before = fingerprint(app)
    assert before == fingerprint(app) and not list(app.iterdir()) and not backups.exists()
    state = app / ".setup-state"
    state.write_text("compose-image bot v1.0.0\n")
    state.chmod(0o600)
    changed = fingerprint(app)
    assert changed != before
    backups.mkdir(mode=0o700)
    pending = backups / "pending"
    pending.write_text("interrupted\n")
    pending.chmod(0o600)
    assert fingerprint(app) != changed
    pending.unlink()
    saved = state.read_bytes()
    app.rename(app.with_name("previous"))
    app.mkdir(mode=0o700)
    state.write_bytes(saved)
    state.chmod(0o600)
    assert fingerprint(app) != changed


def test_identity_is_pinned_to_machine_and_install_path(tree, capsys):
    app, _, _, _ = tree
    manage.manage(["identity", str(app), "bot", "docker-run", "v1.2.3"])
    manage.manage(["owner", str(app)])
    manage.manage(["drift", str(app), "bot", "docker-run", "v1.2.3"])
    manage.manage(["identity-data", str(app), "bot", "docker-run", "v1.2.3"])
    assert json.loads(capsys.readouterr().out)["host"] == "1" * 32
    value = json.loads((app / ".setup-identity").read_bytes())
    value["host"] = "2" * 32
    (app / ".setup-identity").write_text(json.dumps(value))
    with pytest.raises(ValueError, match="identity mismatch"):
        manage.manage(["owner", str(app)])


def test_journal_cli_dispatch_restores_only_watched_targets(tree, monkeypatch, capsys):
    app, helper, backups, _ = tree
    manage.manage(["backup", str(app), str(helper), str(backups), "2"])
    folder = capsys.readouterr().out.strip()
    manage.manage(["watch", folder, "app", ".env"])
    stdin(monkeypatch, b"safe")
    manage.manage(["replace", folder, "app", ".env", str(os.geteuid())])
    stdin(monkeypatch, b"safe compose")
    manage.manage(["replace", folder, "app", "compose.yaml"])
    manage.manage(["seal", folder, "app", ".env"])
    manage.manage(["restore", folder, str(app), str(helper), "0"])
    assert not (app / ".env").exists() and not (app / "compose.yaml").exists()


def test_process_and_release_dispatch_pass_only_the_named_arguments(tree, monkeypatch, capsys):
    app, _, _, _ = tree
    seen = []
    monkeypatch.setattr(setup_helper, "process", lambda *args: seen.append(args))
    monkeypatch.setattr(setup_helper, "start", lambda *args: seen.append(args))
    for action in ("helper", "signal"):
        manage.manage([action, str(app / "config.json"), str(app / "helper.pyz")])
    manage.manage(["start-helper", str(app / "launcher.py"), str(app / "config.json"), str(app / "helper.pyz")])
    assert seen == [(app / "config.json", app / "helper.pyz", "helper"),
                    (app / "config.json", app / "helper.pyz", "signal"),
                    (app / "launcher.py", app / "config.json", app / "helper.pyz")]
    seen.clear()
    monkeypatch.setattr(manage.artifacts, "verify", lambda *args: seen.append(args))
    monkeypatch.setattr(manage.artifacts, "extract", lambda *args: seen.append(args))
    monkeypatch.setattr(manage.artifacts, "release", lambda *args: {"image": "pinned"})
    manage.manage(["verify", str(app / "file"), "hash"])
    manage.manage(["extract", str(app / "file"), str(app / "stage"), "hash"])
    manage.manage(["release", str(app / "release.json"), "v1.2.3", "image"])
    assert seen == [(app / "file", "hash"), (app / "file", app / "stage", "hash")]
    assert capsys.readouterr().out == "pinned\n"


def test_cli_errors_exit_nonzero_with_a_reason(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["setup_manage.py", "unknown", "/not-a-target"])
    with pytest.raises(SystemExit, match="unknown installer operation"):
        manage.main()
    with pytest.raises(SystemExit, match="unknown installer operation"):
        runpy.run_path(manage.__file__, run_name="__main__")
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("role,method,expected", [
    ("bot", "compose-build", ("compose.yaml", "docker-proxy/haproxy.cfg")),
    ("relay", "compose-build", ("compose.relay.yaml",)),
    ("bot", "compose-image", ("compose.yaml", "docker-proxy/haproxy.cfg")),
    ("relay", "compose-image", ("compose.yaml",)),
    ("bot", "docker-run", ("docker-proxy/haproxy.cfg",)),
    ("relay", "docker-run", ()), ("bot", "bot-only", ())])
def test_identity_tracks_only_the_files_managed_by_this_method(role, method, expected):
    assert manage.managed_names(role, method) == expected


def test_unneeded_files_are_not_adopted_by_an_install_identity(tree):
    app, _, _, _ = tree
    (app / "compose.yaml").write_text("unrelated application")
    value = json.loads(manage.identity(app, "bot", "bot-only", "v1.2.3"))
    assert "compose.yaml" not in value["files"]
    for role, method in (("unknown", "docker-run"), ("bot", "unknown"), ("relay", "bot-only")):
        with pytest.raises(ValueError, match="unknown install"):
            manage.managed_names(role, method)


def test_changed_managed_files_are_refused_but_user_config_remains_editable(tree):
    app, _, _, _ = tree
    compose = app / "compose.yaml"
    compose.write_text("owned")
    manage.manage(["identity", str(app), "bot", "compose-image", "v1.2.3"])
    manage.manage(["managed", str(app), "bot", "compose-image"])
    (app / "config.toml").write_text("operator config edit")
    (app / "config.toml").chmod(0o600)
    manage.managed_files(app, "bot", "compose-image")
    compose.write_text("unrelated application")
    with pytest.raises(ValueError, match="reconcile it"):
        manage.managed_files(app, "bot", "compose-image")
    assert compose.read_text() == "unrelated application"
    compose.unlink()
    manage.managed_files(app, "bot", "compose-image")
    compose.write_text("unregistered")
    manage.manage(["identity", str(app), "bot", "bot-only", "v1.2.3"])
    with pytest.raises(ValueError, match="reconcile it"):
        manage.managed_files(app, "bot", "compose-image")


@pytest.mark.parametrize(("value", "error", "reason"), [
    ([], ValueError, "must be an object"), ({"format": 99}, ValueError, "written by a newer Shazzzbot"),
    ({"format": 2, "files": []}, TypeError, "unsupported install identity")])
def test_unknown_identity_schemas_fail_closed(tree, value, error, reason):
    app, _, _, _ = tree
    path = app / ".setup-identity"
    path.write_text(json.dumps(value))
    path.chmod(0o600)
    with pytest.raises(error, match=reason):
        manage.managed_files(app, "bot", "compose-image")
    with pytest.raises(ValueError, match="identity mismatch" if error is TypeError else reason):
        manage.manage(["owner", str(app)])


def private(path, data):
    path.write_bytes(data)
    path.chmod(0o600)
    return path


def test_docker_env_replaces_only_the_group_line_and_refuses_bad_groups(tree, capsys):
    app = tree[0]
    env = private(app / ".env", b"A=1\nexport DOCKER_GID=5\nB=2")
    manage.manage(["docker-env", str(env), "281"])
    assert capsys.readouterr().out == "A=1\nB=2\nDOCKER_GID=281\n"
    for gid in ("-1", "01", "4294967295", "x"):
        with pytest.raises(ValueError, match="invalid Docker socket group"):
            manage.manage(["docker-env", str(env), gid])
    assert env.read_bytes() == b"A=1\nexport DOCKER_GID=5\nB=2"


def test_proxy_config_mode_check_does_not_change_the_file(tree):
    app = tree[0]
    (app / "docker-proxy").mkdir()
    cfg = private(app / "docker-proxy" / "haproxy.cfg", b"global\n")
    with pytest.raises(ValueError, match="^replacement Docker proxy configuration must have mode 0644$"):
        manage.manage(["proxy-readable", str(app)])
    assert cfg.stat().st_mode & 0o777 == 0o600
    cfg.chmod(0o644)
    manage.manage(["proxy-readable", str(app)])
    assert cfg.stat().st_mode & 0o777 == 0o644


def test_private_pair_and_source_dispatch_print_only_digests_and_the_mode(tree, capsys):
    app = tree[0]
    env = private(app / ".env", b"TOKEN=x\n")
    config = private(app / "config.toml", b'[host]\nsource = "files"\n')
    manage.manage(["read-private-env", str(env), str(os.geteuid())])
    manage.manage(["api-pair", str(app)])
    manage.manage(["bot-source", str(config)])
    assert capsys.readouterr().out == "TOKEN=x\n" + "".join(
        hashlib.sha256(path.read_bytes()).hexdigest() + "\n" for path in (env, config)) + "files\n"


def test_ledger_and_removal_dispatch_check_their_arguments(tree, monkeypatch, capsys):
    from tests.test_setup_uninstall import ID
    from tools import setup_detect, setup_ledger, setup_schedule

    app, _, backups, _ = tree
    backups.mkdir()
    ledger = backups / setup_ledger.NAME
    manage.manage(["ledger", str(ledger), ID, str(app), "created"])
    manage.manage(["ledger-created", str(ledger), ID, str(app)])
    manage.manage(["ledger-remove", str(ledger), ID, "entry", f"{app}/stale.*"])
    manage.manage(["mounts-under", str(app / "none")])
    monkeypatch.setattr(setup_detect, "occupants", lambda install, roots: [install, *roots])
    manage.manage(["occupants", ID, str(app)])
    monkeypatch.setattr(setup_schedule, "unschedule", lambda _: False)
    manage.manage(["unschedule", str(app)])
    assert capsys.readouterr().out == f"created\n\n\n{ID}\n{app}\nabsent\n"
    for argv in (["ledger", str(ledger), ID, str(app)], ["ledger-created", str(ledger), ID],
                 ["ledger-remove", str(ledger), ID, "entry"], ["remove-managed", str(app), "bot"]):
        with pytest.raises(ValueError, match="requires"):
            manage.manage(argv)


def test_restored_mount_check_reads_bounded_stdin(monkeypatch):
    from types import SimpleNamespace

    def feed(data):
        def read(size=-1):
            assert size == 1024 * 1024 + 1
            return data
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=SimpleNamespace(read=read)))
    feed(json.dumps({"services": {"shazzzbot": {"volumes": [
        {"target": "/config/config.toml", "type": "bind", "read_only": True},
        {"target": "/data", "type": "bind"}]}}}).encode())
    manage.manage(["layout-check-api-mounts", "-", "api"])
    feed(b"{}")
    with pytest.raises(ValueError, match="required profile"):
        manage.manage(["layout-check-api-mounts", "-", "api"])


def test_docker_env_with_a_journal_replaces_the_file_through_the_transaction(tree, monkeypatch, capsys):
    from tools import setup_transaction

    app = tree[0]
    env = private(app / ".env", b"A=1\n")
    calls = []
    monkeypatch.setattr(setup_transaction, "replace", lambda *a: calls.append(a))
    manage.manage(["docker-env", str(env), "281", str(app / "journal")])
    assert calls == [(app / "journal", "app", ".env", b"A=1\nDOCKER_GID=281\n")]
    assert capsys.readouterr().out == "" and env.read_bytes() == b"A=1\n"


def test_private_env_checks_the_file_without_printing_it(tree, capsys):
    env = private(tree[0] / ".env", b"TOKEN=x\n")
    manage.manage(["private-env", str(env), str(os.geteuid())])
    assert capsys.readouterr() == ("", "")
    env.chmod(0o644)
    with pytest.raises(ValueError, match="mode 0600"):
        manage.manage(["private-env", str(env), str(os.geteuid())])


def test_compose_stale_id_refuses_to_treat_the_current_label_as_stale(tree, capsys):
    app = tree[0]
    env = private(app / ".env", f"SHAZZZBOT_INSTALL_ID={'a' * 32}\n".encode())
    private(app / ".setup-identity", manage.identity(app, "bot", "compose-image", "v1.0.0"))
    manage.manage(["compose-stale-id", str(app), "a" * 32, "bot", "compose-image", "v1.0.0"])
    assert capsys.readouterr() == ("0\n", "")
    assert env.read_bytes() == f"SHAZZZBOT_INSTALL_ID={'a' * 32}\n".encode()


@pytest.fixture
def recovery_snapshot(tree, capsys):
    app, home, backups, _ = tree
    owner = os.environ["SHAZZZBOT_INSTALL_ID"]
    manage.manage(["backup", str(app), str(home), str(backups), "2", "sha256:" + "b" * 64, ""])
    folder = Path(capsys.readouterr().out.strip())
    manage.manage(["remember-id", str(backups), str(app), owner])
    return folder, app, home, owner


@pytest.mark.parametrize(("fault", "message"), [
    ("none", None),
    ("wrong-owner", "backup installation identity mismatch"),
    ("wrong-helper", "legacy backup helper directory mismatch"),
    ("no-identity", "legacy deployment method or role cannot be verified"),
    ("foreign-identity", "legacy install identity does not agree with the backup"),
    ("conflicting-identities", "legacy deployment method or role cannot be verified"),
    ("state", "legacy deployment state does not agree with the backup"),
    ("image", "invalid legacy image identities"),
])
def test_legacy_context_dispatch_verifies_backup_and_install_bindings(
    recovery_snapshot, monkeypatch, capsys, fault, message,
):
    folder, app, home, owner = recovery_snapshot
    marker = private(folder.parent / "pending", f"{folder}\n".encode())
    identity = app / ".setup-identity"
    private(identity, manage.identity(app, "bot", "docker-run", "v1.0.0"))
    private(app / ".setup-state", setup_layout.state_data(
        "compose-image" if fault == "state" else "docker-run", "bot", "v1.0.0",
    ))
    if fault in {"none", "conflicting-identities"}:
        transaction.watch(folder, "app", ".setup-identity")
    if fault in {"none", "no-identity"}:
        identity.unlink()
    elif fault == "foreign-identity":
        private(identity, json.dumps({**json.loads(identity.read_bytes()), "host": "b" * 32}).encode())
    elif fault == "conflicting-identities":
        private(identity, manage.identity(app, "bot", "compose-image", "v1.0.0"))
    elif fault == "image":
        value = transaction.manifest(folder)
        value["images"]["bot"] = "tag:latest"
        transaction.save(folder, value)
    elif fault == "wrong-helper":
        monkeypatch.setattr(footprint, "resolve_home", lambda path: path)
    target = home.with_name("other") if fault == "wrong-helper" else home
    args = ["legacy-context", str(folder), str(app), str(target), "b" * 32 if fault == "wrong-owner" else owner]
    files = [path for path in (*folder.rglob("*"), *app.iterdir(), marker) if path.is_file()]
    before = {path: path.read_bytes() for path in files}
    if message is None:
        manage.manage(args)
        assert capsys.readouterr() == (
            (f"J_METHOD=docker-run\0J_ROLE=bot\0J_ST_REF=v1.0.0\0J_HELPER_DIR={home}\0"
             f"J_HELPER_CHANGED=0\0J_OLD_BOT_IMAGE=sha256:{'b' * 64}\0J_OLD_PROXY_IMAGE=\0"), "",
        )
    else:
        with pytest.raises(ValueError) as refused:
            manage.manage(args)
        assert str(refused.value) == message
        assert capsys.readouterr() == ("", "")
    assert {path: path.read_bytes() for path in files} == before


def test_snapshot_dispatch_checks_identity_and_creation_time(recovery_snapshot, capsys):
    folder, app, home, owner = recovery_snapshot
    value = transaction.manifest(folder)
    manage.manage(["snapshot-check", str(folder), str(app), str(home)])
    binding = ["snapshot-binding", str(folder), str(app), str(home), str(folder.parent), owner]
    manage.manage(binding)
    with pytest.raises(ValueError, match=r"^backup is outside its recorded recovery root$"):
        manage.manage([*binding[:4], str(app), owner])
    manage.manage(["backup-created", str(folder)])
    assert capsys.readouterr() == (f"{value['created_ns'] // 1_000_000_000}\n", "")
    transaction.save(folder, {**value, "created_ns": True})
    before = (folder / "manifest.json").read_bytes()
    with pytest.raises(ValueError, match=r"^invalid backup creation time$"):
        manage.manage(["backup-created", str(folder)])
    assert (folder / "manifest.json").read_bytes() == before
    assert capsys.readouterr() == ("", "")


@pytest.mark.transition("restore-plan", "absent", 1, "forward")
@pytest.mark.transition("restore-plan", "absent", 1, "rollback")
def test_restore_dispatch_stages_and_checks_the_bound_plan_before_applying(recovery_snapshot, tmp_path, capsys):
    folder, app, home, _ = recovery_snapshot
    old = {".env": b"PREVIOUS=1\n", "compose.yaml": b"services: {}\n", "config.toml": b"config_format = 2\n"}
    for name, raw in old.items():
        private(app / name, raw)
    transaction.replace(folder, "app", ".env", b"CANDIDATE=1\n")
    files = [str(folder), str(app), str(home)]
    manage.manage(["restore-plan", *files, "app"])
    digest = capsys.readouterr().out.strip()
    scope = [*files, "app", digest]
    with pytest.raises(ValueError, match=r"^\.env changed outside this transaction$"):
        manage.manage(["restore-verify", *scope])
    manage.manage(["restore-check", *scope])
    stage = tmp_path / "rollback-launch"
    stage.mkdir(mode=0o700)
    manage.manage(["restore-launch", *files, digest, str(stage), "compose.yaml", "bot"])
    assert {p.name: p.read_bytes() for p in stage.iterdir()} == old
    assert (app / ".env").read_bytes() == b"CANDIDATE=1\n"
    manage.manage(["restore-apply", *scope])
    manage.manage(["restore-verify", *scope])
    assert (app / ".env").read_bytes() == old[".env"]
    assert capsys.readouterr() == ("", "")


@pytest.mark.transition("launch-record", "absent", 1, "forward")
def test_launch_dispatch_formats_rows_and_refuses_conflicting_records(tmp_path, monkeypatch, capsys):
    from tests.setup_data_support import TXN, values
    from tools import setup_journal

    image = "sha256:" + "b" * 64
    state = values(method="compose-image", backup_root=str(tmp_path), st_ref="v1.0.0", old_bot_image=image)
    context = {key: state[key] for key in setup_journal.LAUNCH_CONTEXT}
    context.update(project="shazzzbot", compose_file="compose.yaml")
    launch = tmp_path / f"launch.{TXN}.json"
    context_args = [TXN, *(f"{key}={value}" for key, value in context.items())]
    row = f'''shazzzbot {'a' * 64} {image} exited {'c' * 64} {'d' * 64} [["::1","8443",8443,"tcp"]]'''
    raw = f"service {row}\nservice docker-proxy absent\n".encode()
    stdin(monkeypatch, raw)
    with pytest.raises(ValueError, match=r"^launch record path differs from its backup root$"):
        manage.manage(["launch-save", str(tmp_path / "wrong"), *context_args])
    assert not list(tmp_path.iterdir())
    manage.manage(["launch-save", str(launch), *context_args])
    stored = launch.read_bytes()
    state["launch_sha"] = hashlib.sha256(stored).hexdigest()
    assert capsys.readouterr() == (state["launch_sha"] + "\n", "")
    stdin(monkeypatch, raw.replace(b"exited", b"running"))
    with pytest.raises(ValueError, match=r"^launch record already exists with different bytes$"):
        manage.manage(["launch-save", str(launch), *context_args])
    assert launch.read_bytes() == stored
    journal = private(tmp_path / f"journal.{TXN}", setup_journal.render(TXN, state))
    manage.manage(["launch-rows", str(journal), TXN, "services"])
    assert capsys.readouterr() == ("docker-proxy absent\n" + row + "\n", "")
    wrong = private(tmp_path / "wrong", journal.read_bytes())
    with pytest.raises(ValueError, match=r"^journal path differs from its backup root$"):
        manage.manage(["launch-rows", str(wrong), TXN, "services"])
    assert wrong.read_bytes() == journal.read_bytes()
    assert capsys.readouterr() == ("", "")


def test_schedule_owned_dispatch_refuses_another_scripts_row(tmp_path, capsys):
    hook = tmp_path / "user.scripts/scripts/shazzzbot-helper"
    hook.mkdir(parents=True, mode=0o700)
    schedule = hook.parent.parent / "schedule.json"
    private(schedule, json.dumps({"shazzzbot-helper": {"script": str(hook / "script")}}).encode())
    manage.manage(["schedule-owned", str(hook)])
    raw = b'{"shazzzbot-helper":{"script":"/other/script"}}'
    private(schedule, raw)
    with pytest.raises(ValueError, match=r"^User Scripts schedule name belongs to another script$"):
        manage.manage(["schedule-owned", str(hook)])
    assert schedule.read_bytes() == raw
    assert capsys.readouterr() == ("", "")


def test_data_consumer_dispatch_preserves_arguments_and_formats_results(tree, monkeypatch, capsys):
    app, _, backups, _ = tree
    owner, identifier, uid = "a" * 32, "b" * 64, "10001"
    kept, socket = app / "data.older", app / "docker.sock"
    monkeypatch.setenv("SHAZZZBOT_SETUP_DEBUG", "1")
    lock = Mock()
    monkeypatch.setattr(setup_data, "_require_lock", lock)
    for backend, function, action, cli, expected, result, output in [
        (setup_data_consumer, "runtime", "runtime", [owner, identifier, "bot", uid],
         (owner, identifier, "bot", 10001), None, ""),
        (setup_data_consumer, "inventory", "inventory", [str(backups), owner], (backups, owner),
         [("kept", kept), ("unknown", None)], f"kept {kept}\nunknown \n"),
        (setup_data_consumer, "relay_pair", "relay-pair", [owner], (owner,), ("fixture", "a" * 64),
         f"fixture\n{'a' * 64}\n"),
        (setup_data_retention, "check", "check-retention", [str(backups), owner, uid], (backups, owner, 10001),
         [kept, None], f"{kept}\n(unsupported name)\n"),
        (setup_data_retention, "prune", "retire", ["docker-run", "bot", str(socket)], ("docker-run", "bot", socket),
         kept, f"Kept older legacy data in {kept}; setup could not prove it owns the directory and mount.\n"),
        (setup_data_retention, "prune", "retire", ["docker-run", "bot", str(socket)], ("docker-run", "bot", socket),
         None, ""),
    ]:
        operation = Mock(return_value=result)
        monkeypatch.setattr(backend, function, operation)
        manage.manage([f"data-{action}", str(app), *cli])
        operation.assert_called_once_with(app, *expected)
        assert capsys.readouterr() == (output, "")
    assert lock.call_count == 2


def test_data_retire_dispatch_refuses_before_pruning_without_the_installer_lock(tree, monkeypatch, capsys):
    app = tree[0]
    monkeypatch.setenv("SHAZZZBOT_LOCK_FILE", str(app / "missing.lock"))
    prune = Mock()
    monkeypatch.setattr(setup_data_retention, "prune", prune)
    with pytest.raises(ValueError, match=r"^data clone requires the inherited installer lock$"):
        manage.manage(["data-retire", str(app), "docker-run", "bot", str(app / "docker.sock")])
    prune.assert_not_called()
    assert not list(app.iterdir())
    assert capsys.readouterr() == ("", "")
