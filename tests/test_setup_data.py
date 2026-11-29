import errno
import json
import os
import sqlite3
import subprocess
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from shazzzbot.helper import footprint
from tests.setup_data_support import APP_ID, OWNER, container, layout, mount, stop
from tools import (
    setup_data,
    setup_data_consumer,
    setup_data_launch,
    setup_data_retention,
    setup_detect,
    setup_files,
    setup_layout,
    setup_ledger,
    setup_manage,
    setup_transaction,
)

__all__ = ["layout"]

OTHER_ID = "f" * 64


def put(path, data):
    setup_files.write_safe(path, data)


def write_selection(app, generation, prior, owner=OWNER):
    put(app / ".setup-data", setup_data._encoded({"format": 1, "install_id": owner,
                                                 "active": asdict(generation), "prior": asdict(prior)}))
    marker = app / generation.name / "committed"
    marker.write_text(generation.name + "\n")
    marker.chmod(0o444)


def make_data_generation(app, name, uid=10001):
    directory = app / name
    directory.mkdir(mode=0o711)
    (directory / "data").mkdir(mode=0o700)
    os.chown(directory / "data", uid, -1)
    with setup_files.opened(app, directory=True) as fd, setup_data._store(fd, name, uid) as (generation, _):
        return generation


@pytest.mark.parametrize(("fault", "message"), [
    ("identity", "identity does not match"),
    ("missing-identity", "No such file"),
    ("missing-data", "No such file"),
    ("missing-pointer", "selection differs"),
    ("pointer", "selection differs"),
    ("proof", "invalid data generation committed proof"),
    ("writer", "data operation refused"),
    ("stopped-reference", "data operation refused"),
    ("relay-dir", "RELAY_DIR cannot change"),
])
def test_absent_launch_preflight_refuses_untrusted_or_referenced_data(layout, monkeypatch, fault, message):
    role = "relay" if fault == "relay-dir" else "bot"
    layout.rows.clear()
    active = setup_data.active(layout.app, OWNER, layout.data)
    if fault in {"missing-pointer", "pointer", "proof"}:
        legacy = active
        active = make_data_generation(layout.app, "data.20000101-000000.0123456789ab")
        write_selection(layout.app, active, legacy)
    payload = active.path(layout.app) / "kept"
    payload.write_bytes(b"original bytes")
    put(layout.app / ".setup-state", setup_layout.state_data("docker-run", role, "v1.0.0"))
    identity = layout.app / ".setup-identity"
    put(identity, setup_manage.identity(layout.app, role, "docker-run", "v1.0.0"))
    staged = layout.env
    if fault == "identity":
        parsed = json.loads(identity.read_bytes())
        parsed["ref"] = "v1.2.3"
        put(identity, json.dumps(parsed).encode())
    elif fault == "missing-identity":
        identity.unlink()
    elif fault == "missing-data":
        layout.data.rename(layout.app / "missing")
        payload = layout.app / "missing" / payload.name
    elif fault == "missing-pointer":
        (layout.app / ".setup-data").unlink()
    elif fault == "pointer":
        put(layout.app / ".setup-data", b"unverified selection\n")
    elif fault == "proof":
        (active.path(layout.app).parent / "committed").write_bytes(b"wrong proof\n")
    elif fault in {"writer", "stopped-reference"}:
        row = container(APP_ID, [mount(layout.data)], state="exited" if fault == "stopped-reference" else "running")
        layout.rows.append({**row, "name": "/other"})
    else:
        for name in ("api.key", "cert.pem", "key.pem"):
            credential = layout.data / name
            credential.write_bytes(b"retained credential")
            credential.chmod(0o600)
            os.chown(credential, 10001, -1)
        staged = layout.app / "staged.env"
        put(staged, b"RELAY_DIR=/data/nested\n")
    monkeypatch.setattr(setup_detect, "data_environment", lambda *_: pytest.fail("no old container is available"))
    with pytest.raises((ValueError, FileNotFoundError), match=message):
        setup_data.preflight(layout.app, layout.backup, layout.helper, OWNER, "absent", role,
                             staged, layout.cfg if role == "bot" else None)
    assert payload.read_bytes() == b"original bytes" and not layout.dst.exists()


@pytest.mark.parametrize("fault", [
    "", "older-managed", "changed-inner", "partial-managed", "old-containers", "stopped-reference",
    "unowned", "prune-failure",
])
def test_commit_prunes_only_the_bound_older_generation_and_can_retry(layout, monkeypatch, fault):
    older = setup_data.active(layout.app, OWNER, layout.data)
    if fault in {"older-managed", "changed-inner", "partial-managed"}:
        older = make_data_generation(layout.app, "data.20000101-000000.000000000000")
    retired = layout.app / older.name
    first = make_data_generation(layout.app, "data.20000101-000000.111111111111")
    first_data = first.path(layout.app)
    write_selection(layout.app, first, older)
    old_file = older.path(layout.app) / "older"
    old_file.write_text("older bytes")
    old_mounts = [mount(first_data), mount(first_data.parent, "/run/shazzzbot-upgrade", rw=False),
                  mount(layout.cfg, "/config/config.toml", rw=False)]
    layout.old["mounts"] = old_mounts
    ledger = layout.backup / setup_ledger.NAME
    if fault != "unowned":
        setup_ledger.record(ledger, OWNER, str(retired), "created")
    setup_ledger.record(ledger, OWNER, str(first_data.parent), "created")
    setup_data.begin(layout.folder, *layout.args)
    stop(layout)
    active = setup_data.clone(layout.folder)
    write_selection(layout.app, active, first)
    monkeypatch.setattr(setup_data_retention.setup_data_launch, "verify_committed", lambda *_: (OTHER_ID,))
    monkeypatch.setattr(setup_data_retention, "_old_ids", lambda _: {APP_ID})
    args = (layout.folder, "bot-only", "bot", Path("/run/docker.sock"))
    if fault == "old-containers":
        with pytest.raises(ValueError, match="must be retired"):
            setup_data_retention.prune(*args)
        assert old_file.read_text() == "older bytes"
    layout.rows.clear()
    if fault == "stopped-reference":
        layout.rows.append(container(OTHER_ID, [mount(retired)], state="exited"))
        with pytest.raises(ValueError, match="can access"):
            setup_data_retention.prune(*args)
        assert old_file.read_text() == "older bytes"
        layout.rows.clear()
    if fault == "changed-inner":
        original = older.path(layout.app)
        saved = original.with_name("preserved")
        original.rename(saved)
        original.mkdir(mode=0o700)
        os.chown(original, 10001, -1)
        (original / "replacement").write_text("keep these bytes")
        with pytest.raises(ValueError, match="changed identity"):
            setup_data_retention.prune(*args)
        assert (original / "replacement").read_text() == "keep these bytes"
        original.rename(layout.app / "unowned")
        saved.rename(original)
    if fault in {"prune-failure", "partial-managed"}:
        remove = setup_ledger.remove

        def fail(*_args):
            old_file.unlink()
            if fault == "partial-managed":
                older.path(layout.app).rmdir()
            raise OSError("partial test removal")

        monkeypatch.setattr(setup_ledger, "remove", fail)
        with pytest.raises(OSError, match="partial"):
            setup_data_retention.prune(*args)
        assert setup_data._load(layout.folder)[1]["retiring"] is True
        assert setup_ledger.created(ledger, OWNER, str(retired))
        monkeypatch.setattr(setup_ledger, "remove", remove)
    setup_data_retention.prune(*args)
    setup_data_retention.prune(*args)
    assert retired.exists() is (fault == "unowned")
    if fault == "unowned":
        assert old_file.read_text() == "older bytes"
    if fault in {"older-managed", "changed-inner", "partial-managed"}:
        assert layout.data.is_dir()
    assert setup_data_consumer.selected(layout.app, OWNER, 10001, proof=True) == active
    assert {item["path"] for item in setup_ledger._items(ledger, OWNER)} == {
        str(first_data.parent), str(active.path(layout.app).parent),
    }


def test_retention_reports_unknown_data_and_blocks_unfinished_owned_generations(layout):
    ledger = layout.backup / setup_ledger.NAME
    unknown = layout.app / "data.owner-copy"
    unknown.mkdir()
    assert setup_data_retention.check(layout.app, layout.backup, OWNER, 10001) == [unknown]
    old = make_data_generation(layout.app, "data.20000101-000000.222222222222")
    directory = layout.app / old.name
    setup_ledger.record(ledger, OWNER, str(directory), "created")
    with pytest.raises(ValueError, match="still needs cleanup"):
        setup_data_retention.check(layout.app, layout.backup, OWNER, 10001)
    assert unknown.is_dir() and directory.is_dir()


@pytest.mark.parametrize(("share", "pool"), [("user", "cache"), ("user0", "disk1")])
def test_appdata_resolves_one_pool_and_checks_the_live_alias(tmp_path, monkeypatch, share, pool):
    mount_root = tmp_path / "mnt"
    real = mount_root / pool / "appdata" / "app"
    alias = mount_root / share / "appdata" / "app"
    for folder in (real / "data", alias / "data"):
        folder.mkdir(mode=0o700, parents=True)
    monkeypatch.setattr(footprint, "MNT", mount_root)
    monkeypatch.setattr(footprint, "mounted_pools", lambda: {"cache": 37} if pool == "cache" else {})
    monkeypatch.setattr(setup_data, "_unraid_mounts",
                        lambda *, shares=False: {share: 37} if shares else {"disk1": 37} if pool == "disk1" else {})
    monkeypatch.setattr(setup_ledger, "_mount_id", lambda _: 37)
    attributes = {alias: pool.encode(), alias / "data": pool.encode()}
    monkeypatch.setattr(os, "getxattr", lambda path, key, **kwargs: attributes.get(path, b""))

    assert setup_data.resolve_app_share(alias) == real
    assert setup_data.resolve_deployed_bind(real, alias / "data") == real / "data"
    attributes[alias / "data"] += b",cache2"
    with pytest.raises(ValueError, match="Move this install and its data to one pool"):
        setup_data.resolve_deployed_bind(real, alias / "data")
    attributes[alias] += b",cache2"
    with pytest.raises(ValueError, match="Appdata spans multiple pools"):
        setup_data.resolve_app_share(alias)


def test_pointer_is_private_and_binds_both_generation_inodes(layout):
    current = setup_data.active(layout.app, OWNER, layout.data)
    with pytest.raises(ValueError, match="deployed /data"):
        setup_data.active(layout.app, OWNER, layout.data.with_name("other"))
    setup_data.begin(layout.folder, *layout.args)
    stop(layout)
    candidate = setup_data.clone(layout.folder)
    pointer = layout.app / ".setup-data"
    payload = {"format": 1, "install_id": OWNER, "active": asdict(candidate), "prior": asdict(current)}
    data = json.dumps(payload).encode()
    setup_transaction.replace(layout.folder, "app", pointer.name, data)
    setup_transaction.seal(layout.folder, "app", pointer.name)
    assert setup_data.active(layout.app, OWNER, layout.dst / "data") == candidate
    with pytest.raises(ValueError, match="another installation"):
        setup_data.active(layout.app, "f" * 32, layout.dst / "data")
    pointer.chmod(0o644)
    with pytest.raises(ValueError):
        setup_data.active(layout.app, OWNER, layout.dst / "data")
    pointer.chmod(0o600)
    prior = layout.data
    prior.rename(prior.with_name("hidden"))
    with pytest.raises(FileNotFoundError):
        setup_data.active(layout.app, OWNER, layout.dst / "data")
    prior.with_name("hidden").rename(prior)
    plan = setup_transaction.plan_restore(layout.folder, layout.app, layout.helper, "app")
    setup_transaction.apply_restore(layout.folder, layout.app, layout.helper, "app", plan)
    assert not pointer.exists()
    assert setup_data.active(layout.app, OWNER, layout.data) == current


def test_pointer_contributes_to_install_identity_and_setup_fingerprint(layout, capsys):
    def fingerprint():
        setup_manage.manage(["state-fingerprint", str(layout.app), str(layout.backup)])
        return capsys.readouterr().out

    def identity():
        return json.loads(setup_manage.identity(layout.app, "bot", "bot-only", "v1.0.0"))["files"]

    before = fingerprint()
    assert ".setup-data" not in identity()
    put(layout.app / ".setup-data", b"pointer")
    assert fingerprint() != before
    assert identity()[".setup-data"] == setup_transaction.digest(b"pointer")


def test_immutable_intent_blocks_legacy_and_only_app_restore_needs_progress(layout):
    setup_data.begin(layout.folder, *layout.args)
    progress = layout.backup / f"app-data.{layout.folder.name}.json"
    progress.unlink()
    assert "app_data" in setup_transaction.verify_snapshot(layout.folder, layout.app, layout.helper)
    assert setup_transaction.plan_restore(layout.folder, layout.app, layout.helper, "helper")["files"] == {}
    with pytest.raises(FileNotFoundError):
        setup_transaction.plan_restore(layout.folder, layout.app, layout.helper, "app")
    with pytest.raises(ValueError, match="requires its setup recovery journal"):
        setup_manage.legacy_context(layout.folder, layout.app, layout.helper, OWNER)


def test_progress_is_bound_to_exact_intent_and_cannot_be_overwritten(layout):
    setup_data.begin(layout.folder, *layout.args)
    with pytest.raises(ValueError, match="already has an immutable"):
        setup_data.begin(layout.folder, *layout.args)
    progress = layout.backup / f"app-data.{layout.folder.name}.json"
    record = json.loads(progress.read_bytes())
    record["intent"] = "0" * 64
    put(progress, json.dumps(record).encode())
    stop(layout)
    with pytest.raises(ValueError, match="bound intent"):
        setup_data.clone(layout.folder)
    assert not layout.dst.exists()


@pytest.fixture
def candidate_launch(layout, monkeypatch):
    setup_data.begin(layout.folder, *layout.args)
    stop(layout)
    clone = setup_data.clone(layout.folder)
    helper_socket = layout.helper / "socket"
    put(layout.env, f"HELPER_SOCKET_DIR={helper_socket}\nNOTIFY_DIR={layout.app / 'notifications'}\n".encode())
    binds = [mount(clone.path(layout.app)), mount(layout.dst, "/run/shazzzbot-upgrade", rw=False),
             mount(layout.cfg, "/config/config.toml", rw=False),
             mount(helper_socket, "/run/shazzzbot-helper", rw=False),
             mount("/proc", "/host/proc", rw=False), mount("/sys", "/host/sys", rw=False),
             mount("/var/local/emhttp", "/host/emhttp", rw=False)]
    trial = container(OTHER_ID, binds, state="created")
    trial["labels"]["org.shazzzbot.txn"] = layout.folder.name
    trial["name"] = "/shazzzbot"
    layout.rows.append(trial)
    image = "sha256:" + "1" * 64
    monkeypatch.setattr(setup_detect, "data_image", lambda _: image)
    monkeypatch.setattr(setup_detect, "data_environment", lambda _: {"SHAZZZBOT_DATA_GENERATION": clone.name})
    return trial, image


def candidate_proxy(layout, slot, socket):
    proxy = container("e" * 64, [
        mount(layout.app / "docker-proxy/haproxy.cfg", "/usr/local/etc/haproxy/haproxy.cfg", rw=False),
        mount(socket, "/var/run/docker.sock"),
    ], state="created")
    proxy["labels"]["org.shazzzbot.txn"] = layout.folder.name
    proxy["name"] = "/" + slot
    layout.rows.insert(1, proxy)
    return proxy


@pytest.mark.parametrize("fault", ["", "image", "writable-proof", "late-writer"])
def test_exact_candidate_registration_checks_image_binds_and_writers(layout, monkeypatch, candidate_launch, fault):
    trial, image = candidate_launch
    if fault == "late-writer":
        layout.old.update(running=True, state="running")
    elif fault == "writable-proof":
        next(row for row in trial["mounts"] if row["Destination"] == "/run/shazzzbot-upgrade")["RW"] = True
    elif fault == "image":
        monkeypatch.setattr(setup_detect, "data_image", lambda _: "sha256:" + "2" * 64)
    args = (layout.folder, "bot-only", "bot", Path("/run/docker.sock"))
    if fault:
        expected = ("data candidate shazzzbot changed image or mounts" if fault != "late-writer"
                    else f"Docker container {APP_ID[:12]} can access {layout.data}; data operation refused")
        with pytest.raises(ValueError) as refused:
            setup_data_launch.register(*args, f"shazzzbot {OTHER_ID} {image}")
        assert str(refused.value) == expected
    else:
        setup_data_launch.register(*args, f"shazzzbot {OTHER_ID} {image}")
        assert setup_data_launch.verified(*args) == OTHER_ID
        from tests.test_setup_journal import values
        from tools import setup_journal

        journal = layout.backup / f"journal.{layout.folder.name}"
        context = values(app_dir=str(layout.app), backup_root=str(layout.backup), install_id=OWNER,
                         method="bot-only", role="bot", docker_sock="/run//./docker.sock",
                         service_changed="1", launch_sha="3" * 64)
        put(journal, setup_journal.render(layout.folder.name, context))
        selection = setup_data_launch.pointer(layout.folder)
        setup_transaction.replace(layout.folder, "app", ".setup-data", selection)
        setup_transaction.seal(layout.folder, "app", ".setup-data")
        with pytest.raises(ValueError, match="not durably committed"):
            setup_data_launch.publish_admission(*args)
        assert not (layout.dst / "committed").exists()
        (layout.dst / "admitted").symlink_to("unreadable")
        put(journal, setup_journal.render(layout.folder.name, {**context, "committed": "1"}))
        assert setup_data_launch.publish_admission(*args) == (OTHER_ID,)
        marker = layout.dst / "committed"
        before = marker.stat()
        assert marker.read_text() == layout.dst.name + "\n" and before.st_mode & 0o777 == 0o444
        assert setup_data_launch.publish_admission(*args) == (OTHER_ID,)
        assert setup_data_launch.verify_committed(*args) == (OTHER_ID,)
        assert marker.stat().st_ino == before.st_ino
        assert (layout.dst / "admitted").is_symlink()


@pytest.mark.parametrize(("fault", "message"), [
    ("missing-slot", "data candidate launch does not cover its exact slots"),
    ("malformed-id", "invalid data candidate launch entry"),
    ("malformed-image", "invalid data candidate launch entry"),
    ("owner", "data candidate shazzzbot changed identity"),
    ("state", "data candidate shazzzbot changed identity"),
    ("compose-project", "data candidate shazzzbot changed Compose ownership"),
    ("compose-service", "data candidate shazzzbot changed Compose ownership"),
    ("name", "data candidate shazzzbot changed container name"),
    ("extra", "another container has the data transaction label"),
    ("generation-env", "data candidate has no matching upgrade gate setting"),
    ("reregister", "data candidate launch changed after registration"),
])
def test_candidate_admission_refuses_changed_launch_evidence(layout, monkeypatch, candidate_launch, fault, message):
    trial, image = candidate_launch
    socket = layout.helper / "docker.sock"
    method = "bot-only"
    identifier = OTHER_ID
    proxy_line = ""
    if fault == "missing-slot":
        method = "docker-run"
    elif fault == "malformed-id":
        identifier = "not-an-id"
    elif fault == "malformed-image":
        image = "not-an-image"
    elif fault == "owner":
        trial["labels"]["org.shazzzbot.install"] = "b" * 32
    elif fault == "state":
        trial.update(state="running", running=True)
    elif fault in {"compose-project", "compose-service"}:
        method = "compose-image"
        proxy = candidate_proxy(layout, "docker-proxy", socket)
        proxy["labels"].update({
            "com.docker.compose.project": "shazzzbot", "com.docker.compose.service": "docker-proxy",
        })
        proxy_line = f"\ndocker-proxy {proxy['id']} {image}"
        trial["labels"].update({
            "com.docker.compose.project": "other" if fault == "compose-project" else "shazzzbot",
            "com.docker.compose.service": "other" if fault == "compose-service" else "shazzzbot",
        })
        trial["name"] = "/shazzzbot-shazzzbot-1"
    elif fault == "name":
        trial["name"] = "/other"
    elif fault == "extra":
        extra = container("b" * 64, [], state="created")
        extra["labels"]["org.shazzzbot.txn"] = layout.folder.name
        layout.rows.append(extra)
    elif fault == "generation-env":
        monkeypatch.setattr(setup_detect, "data_environment", lambda _: {})
    elif fault == "reregister":
        setup_data_launch.register(layout.folder, method, "bot", socket, f"shazzzbot {identifier} {image}")
        identifier = trial["id"] = "b" * 64
    raw = f"shazzzbot {identifier} {image}{proxy_line}"
    progress = layout.backup / f"app-data.{layout.folder.name}.json"
    before = progress.read_bytes()
    with pytest.raises(ValueError) as refused:
        setup_data_launch.register(layout.folder, method, "bot", socket, raw)
    assert str(refused.value) == message
    assert progress.read_bytes() == before


@pytest.mark.parametrize("fault", ["none", "foreign-owner", "unexpected-slot", "changed-id"])
def test_rollback_candidates_return_only_exact_ids_in_reverse_launch_order(layout, candidate_launch, fault):
    trial, image = candidate_launch
    socket = layout.helper / "docker.sock"
    proxy = candidate_proxy(layout, "shazzzbot-proxy", socket)
    proxy_id = proxy["id"]
    raw = f"shazzzbot-proxy {proxy_id} {image}\nshazzzbot {OTHER_ID} {image}"
    setup_data_launch.register(layout.folder, "docker-run", "bot", socket, raw)
    proxy["name"] += f"-new-{layout.folder.name}"
    if fault == "foreign-owner":
        trial["labels"]["org.shazzzbot.install"] = "b" * 32
    elif fault == "unexpected-slot":
        trial["name"] = "/other"
    elif fault == "changed-id":
        trial["id"] = "b" * 64
    progress = layout.backup / f"app-data.{layout.folder.name}.json"
    before = progress.read_bytes()
    args = (layout.folder, "docker-run", "bot")
    if fault == "none":
        assert setup_data_launch.rollback_candidates(*args) == [OTHER_ID, proxy_id]
    else:
        with pytest.raises(ValueError) as refused:
            setup_data_launch.rollback_candidates(*args)
        assert str(refused.value) == "unexpected container in the app data transaction"
    assert progress.read_bytes() == before


def test_data_launch_socket_path_still_refuses_parent_traversal(tmp_path):
    with pytest.raises(ValueError, match="invalid absolute data path"):
        setup_data_launch.manage("data-verify-launch", tmp_path, ["docker-run", "bot", "/run/link/../docker.sock"])


def test_copy_intent_cannot_invalidate_a_saved_recovery_plan(layout):
    setup_transaction.save_restore_plan(layout.folder, layout.app, layout.helper, "helper")
    with pytest.raises(ValueError, match="after a recovery plan was saved"):
        setup_data.begin(layout.folder, *layout.args)
    assert "app_data" not in setup_transaction.manifest(layout.folder)


@pytest.mark.parametrize("kind", ["other", "same-install", "parent", "child", "restarting"])
def test_preflight_exempts_only_the_exact_previous_container(layout, kind):
    source = {"parent": layout.app, "child": layout.data / "nested"}.get(kind, layout.data)
    layout.rows.append(container(OTHER_ID, [mount(source)], install=OWNER if kind == "same-install" else "e" * 32,
                                 state="restarting" if kind == "restarting" else "running"))
    with pytest.raises(ValueError, match="can access"):
        setup_data.preflight(*layout.args)
    assert not layout.dst.exists()


def test_unraid_fuse_aliases_include_writable_ancestors_and_descendants():
    data = Path("/mnt/cache/appdata/bot/data")
    for source in ("/mnt/user/appdata/bot/data", "/mnt/user0/appdata", "/mnt/user/appdata/bot/data/nested"):
        with pytest.raises(ValueError, match="can access"):
            setup_data._writers([container(OTHER_ID, [mount(source)])], data)
    setup_data._writers([container(OTHER_ID, [mount("/mnt/user/appdata/bot/data-other")])], data)
    setup_data._writers([container(OTHER_ID, [mount("/", rw=False)])], data, referenced=True)


def test_a_bind_alias_cannot_hide_a_writer_or_nested_backup_root(layout, monkeypatch):
    alias = layout.app / "alias"
    layout.rows.append(container(OTHER_ID, [mount(alias)]))
    actual = setup_data._backing
    monkeypatch.setattr(setup_data, "_backing",
                        lambda path, table: actual(layout.data / "nested" if path == alias else path, table))
    with pytest.raises(ValueError, match="can access"):
        setup_data._writers(layout.rows, layout.data, APP_ID)
    with pytest.raises(ValueError, match="overlaps"):
        setup_data._apart(layout.data, alias, layout.helper)


@pytest.mark.parametrize(("settings", "reason"), [
    (b"HEARTBEAT=/unmanaged/readiness\n", "HEARTBEAT"),
    (b"RELAY_DIR=/data/../outside\n", "RELAY_DIR"),
    (b"HEARTBEAT=/data/nested/state.json\n", "conflict"),
    (b"HEARTBEAT=/data/nested/config-overrides.json\n", "conflict"),
    (b"HEARTBEAT=/data/nested/preview-password-added.txt\n", "conflict"),
])
def test_preflight_validates_the_actual_candidate_data_paths(layout, settings, reason):
    put(layout.env, settings)
    with pytest.raises(ValueError, match=reason):
        setup_data.preflight(*layout.args)


def test_preflight_validates_the_old_environment_and_writable_mount(layout, monkeypatch):
    monkeypatch.setattr(setup_detect, "data_environment", lambda _: {"HEARTBEAT": "/tmp/stale"})
    with pytest.raises(ValueError, match="HEARTBEAT"):
        setup_data.preflight(*layout.args)
    layout.old["mounts"][0]["RW"] = False
    with pytest.raises(ValueError, match="expected bind"):
        setup_data.preflight(*layout.args)


def test_nested_container_mount_cannot_shadow_the_writable_data(layout):
    layout.old["mounts"].append(mount("", "/data/nested", kind="tmpfs"))
    with pytest.raises(ValueError, match="expected bind"):
        setup_data.preflight(*layout.args)


def test_preflight_refuses_a_helper_or_backup_root_inside_data(layout):
    args = list(layout.args)
    for index in (1, 2):
        changed = args.copy()
        changed[index] = layout.data / "subdir"
        with pytest.raises(ValueError, match="overlaps"):
            setup_data.preflight(*changed)


def test_relay_clone_keeps_the_identity_at_its_effective_directory(layout, monkeypatch):
    layout.old["mounts"].pop()
    monkeypatch.setattr(setup_detect, "data_environment", lambda _: {"RELAY_DIR": "/data/nested"})
    args = (*layout.args[:5], "relay", layout.env, None)
    with pytest.raises(ValueError, match="RELAY_DIR cannot change"):
        setup_data.preflight(*args)
    put(layout.env, b"RELAY_DIR=/data/nested\n")
    heartbeat = layout.data / "heartbeat"
    heartbeat.write_bytes(b"stale readiness")
    credentials = {name: name.encode() for name in ("api.key", "cert.pem", "key.pem")}
    for name, value in credentials.items():
        path = layout.data / "nested" / name
        path.write_bytes(value)
        path.chmod(0o600)
    setup_data.begin(layout.folder, *args)
    stop(layout)
    new = setup_data.clone(layout.folder).path(layout.app) / "nested"
    assert {path.name: path.read_bytes() for path in new.iterdir()} == credentials
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in new.iterdir())
    assert not (new.parent / "heartbeat").exists()
    assert heartbeat.read_bytes() == b"stale readiness"


@pytest.mark.parametrize("problem", ["symlink", "hardlink", "fifo", "nested-mount"])
def test_preflight_refuses_files_it_cannot_copy_safely(layout, monkeypatch, problem):
    existing = layout.data / "state"
    existing.write_bytes(b"original")
    bad = layout.data / "unsafe"
    if problem == "symlink":
        bad.symlink_to(existing)
    elif problem == "hardlink":
        os.link(existing, bad)
    elif problem == "fifo":
        os.mkfifo(bad)
    else:
        bad.mkdir()
        actual = setup_ledger._mount_id
        inode = bad.stat().st_ino
        monkeypatch.setattr(setup_ledger, "_mount_id", lambda fd: -1 if os.fstat(fd).st_ino == inode else actual(fd))
    with pytest.raises(ValueError):
        setup_data.preflight(*layout.args)
    assert existing.read_bytes() == b"original"


@pytest.mark.parametrize(("blocks", "inodes"), [(1, 100), (10**8, 1)])
def test_space_check_reads_destination_blocks_and_inodes(layout, monkeypatch, blocks, inodes):
    def capacity(fd):
        assert os.fstat(fd).st_ino == layout.app.stat().st_ino
        return SimpleNamespace(f_frsize=4096, f_bavail=blocks, f_favail=inodes, f_files=10**6)

    monkeypatch.setattr(os, "fstatvfs", capacity)
    with pytest.raises(ValueError, match=r"need .* bytes and .* inodes; have"):
        setup_data.preflight(*layout.args)
    assert not layout.dst.exists()


def test_space_check_skips_inodes_when_the_total_is_not_reported(layout, monkeypatch, caplog):
    real = os.fstatvfs

    def dynamic(fd):
        disk = real(fd)
        return SimpleNamespace(f_frsize=disk.f_frsize, f_bavail=disk.f_bavail, f_favail=0, f_files=0)

    monkeypatch.setattr(os, "fstatvfs", dynamic)
    app_fd = os.open(layout.app, os.O_RDONLY | os.O_DIRECTORY)
    source_fd = os.open(layout.data, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with caplog.at_level("DEBUG"):
            estimate = setup_data._estimate(app_fd, source_fd, layout.data, 10001)
    finally:
        os.close(source_fd)
        os.close(app_fd)
    assert estimate.available_inodes is None
    assert "inodes required, not reported available" in caplog.text


@pytest.mark.transition("data-intent", "absent", 1, "forward")
@pytest.mark.transition("data-progress", "absent", 1, "forward")
def test_clone_copies_wal_credentials_and_permissions_without_touching_original(layout, caplog):
    nested = layout.data / "nested"
    database = nested / "history.db"
    with sqlite3.connect(database) as db, caplog.at_level("DEBUG"):
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.execute("CREATE TABLE points (value TEXT)")
        db.execute("INSERT INTO points VALUES ('written through WAL')")
        db.commit()
        for path in ("beat", "beat.tmp", "state.json", "relay-identity.pem"):
            fd = os.open(nested / path, os.O_CREAT | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(path.encode())
                os.fchown(stream.fileno(), 10001, 10001)
        before = {p.name: p.read_bytes() for p in nested.iterdir()}
        assert {"history.db-shm", "history.db-wal"} <= before.keys()
        setup_data.begin(layout.folder, *layout.args)
        with pytest.raises(ValueError, match="can access"):
            setup_data.clone(layout.folder)
        assert not layout.dst.exists()
        stop(layout)
        clone = setup_data.clone(layout.folder)
        assert setup_data.verify(layout.folder) == clone
        dest = clone.path(layout.app) / "nested"
        assert {p.name for p in dest.iterdir()} == before.keys() - {"beat", "beat.tmp", "history.db-shm"}
        for file in dest.iterdir():
            item = file.stat()
            original = (nested / file.name).stat()
            assert (item.st_mode, item.st_uid, item.st_gid) == (original.st_mode, original.st_uid, original.st_gid)
            assert file.read_bytes() == before[file.name]
        with sqlite3.connect(f"file:{dest / 'history.db'}?mode=ro", uri=True) as copied:
            assert copied.execute("SELECT value FROM points").fetchone() == ("written through WAL",)
        assert {p.name for p in nested.iterdir()} == before.keys()
        for name in before.keys() - {"history.db-shm"}:
            assert (nested / name).read_bytes() == before[name]
        assert layout.dst.stat().st_mode & 0o777 == 0o711
        assert "preflight" in caplog.text and "is synced and ready" in caplog.text


@pytest.mark.transition("data-intent", "absent", 1, "rollback")
@pytest.mark.transition("data-progress", "absent", 1, "rollback")
def test_clone_enospc_keeps_original_and_only_removes_owned_unmounted_candidate(layout, monkeypatch):
    original = layout.data / "important"
    original.write_bytes(b"original")
    setup_data.begin(layout.folder, *layout.args)
    stop(layout)

    def no_space(*_args):
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(setup_data, "_copy_file", no_space)
    with pytest.raises(OSError, match="disk full"):
        setup_data.clone(layout.folder)
    assert original.read_bytes() == b"original"
    with pytest.raises(ValueError, match="not ready"):
        setup_data.verify(layout.folder)
    layout.rows.append(container(OTHER_ID, [mount(layout.dst / "data")], state="exited"))
    with pytest.raises(ValueError, match="can access"):
        setup_data.cleanup(layout.folder)
    assert layout.dst.exists()
    layout.rows.pop()
    setup_data.cleanup(layout.folder)
    setup_data.cleanup(layout.folder)
    assert not layout.dst.exists() and original.read_bytes() == b"original"


def test_clone_rechecks_writers_after_walking_and_before_creating_target(layout, monkeypatch):
    setup_data.begin(layout.folder, *layout.args)
    stop(layout)
    actual = setup_data._estimate

    def writer_arrives(*args):
        checked = actual(*args)
        layout.rows.append(container(OTHER_ID, [mount(layout.app)]))
        return checked

    monkeypatch.setattr(setup_data, "_estimate", writer_arrives)
    with pytest.raises(ValueError, match="can access"):
        setup_data.clone(layout.folder)
    assert not layout.dst.exists()


def test_cleanup_only_removes_pristine_unrecorded_target(layout):
    setup_data.begin(layout.folder, *layout.args)
    layout.dst.mkdir(mode=0o700)
    marker = layout.dst / "unknown"
    marker.write_bytes(b"keep")
    with pytest.raises(ValueError, match="not pristine"):
        setup_data.cleanup(layout.folder)
    assert marker.read_bytes() == b"keep"
    marker.unlink()
    setup_data.cleanup(layout.folder)
    assert not layout.dst.exists() and layout.data.exists()


def test_data_inventory_requires_a_row_for_every_listed_id(monkeypatch):
    row = container(APP_ID, [])
    monkeypatch.setattr(setup_detect, "_run", lambda args: (APP_ID[:12] + "\n").encode() if args[1] == "ps"
                        else json.dumps(row).encode())
    assert setup_detect.data_inventory() == [row]
    row["id"] = OTHER_ID
    with pytest.raises(ValueError, match="inventory changed"):
        setup_detect.data_inventory()


def test_clone_cli_refuses_without_the_installer_lock(layout, monkeypatch):
    lock = layout.backup / "lock"
    put(lock, b"")
    monkeypatch.setenv("SHAZZZBOT_LOCK_FILE", str(lock))
    with pytest.raises(ValueError, match="requires the inherited installer lock"):
        setup_manage.manage(["data-clone", str(layout.folder)])


def test_shell_clone_keeps_lock_fd_nine(layout, tmp_path):
    original = layout.data / "state.json"
    original.write_bytes(b"original")
    setup_data.begin(layout.folder, *layout.args)
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\n[ "$*" = "ps -aq --no-trunc" ]\n')
    docker.chmod(0o700)
    project = Path(__file__).resolve().parents[1]
    script = """
set -eu
SETUP_HOME="$1"
RECOVERY_END=0
source "$SETUP_HOME/tools/setup_runtime.sh"
source "$SETUP_HOME/tools/setup_prereqs.sh"
exec 9>>"$SHAZZZBOT_LOCK_FILE"
flock -n 9
fs data-clone "$2"
"""
    env = {**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
           "SHAZZZBOT_LOCK_FILE": str(layout.backup / "installer.lock")}
    result = subprocess.run(["bash", "-c", script, "clone", str(project), str(layout.folder)], env=env,
                            capture_output=True, text=True, check=False, timeout=15)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["name"] == layout.dst.name
    assert (layout.dst / "data/state.json").read_bytes() == b"original"
    assert original.read_bytes() == b"original"


def test_recorded_install_never_creates_a_replacement_for_missing_legacy_data(layout):
    layout.data.rename(layout.app / "saved-data")
    source = Path(__file__).resolve().parents[1] / "tools/setup_configure.sh"
    script = 'source "$1"; APP_DIR="$2"; ST_REF=v1.0.0; die() { echo "$*" >&2; exit 1; }; ensure_dirs'
    result = subprocess.run(["bash", "-c", script, "setup", str(source), str(layout.app)],
                            capture_output=True, text=True, check=False, timeout=5)
    assert result.returncode == 1 and "recorded installation data directory is missing" in result.stderr
    assert not layout.data.exists() and (layout.app / "saved-data").is_dir()


@pytest.mark.parametrize("mode", ["dry", "no-op"])
def test_a_dry_or_current_deployment_never_binds_a_data_copy_intent(layout, mode):
    project = Path(__file__).resolve().parents[1]
    script = r'''
set -eu
source "$1/tools/setup_data.sh"
ROLE=bot METHOD=docker-run ST_REF=v1.0.0 REF=v1.0.0 REQUIRE_ROOT=0 BOT_UID=10001
INSTALL_ID=install APP_DIR="$2" MODE="$3"
dry() { [ "$MODE" = dry ]; }
ship_configs() { :; }
create_configs() { :; }
validate_configs() { :; }
persist_docker_gid() { :; }
install_files() { dry; }
install_helper() { dry; }
helper_wire_env() { dry; }
stage_recorded_configs() { APP_CANDIDATE="$APP_DIR"; }
container() { echo shazzzbot; }
launch_slot_ids() { echo old-container; }
fs() { [ "$1" = data-installed ] && echo "$APP_DIR/data"; }
data_layout_current() { return 0; }
save_launch_record() { exit 82; }
mark_mutation() { exit 83; }
say() { :; }
prepare_app_deployment
if dry; then [ "$DATA_NOOP" = 0 ]; else [ "$DATA_NOOP" = 1 ]; fi
'''
    result = subprocess.run(["bash", "-c", script, "setup", str(project), str(layout.app), mode],
                            capture_output=True, text=True, check=False, timeout=5)
    assert result.returncode == 0, result.stderr
    assert not list(layout.app.glob("data.*"))
