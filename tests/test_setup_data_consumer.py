import base64
import hashlib
import os
from pathlib import Path

import pytest

from tests import setup_data_support as support
from tools import setup_data_consumer as consumer
from tools import setup_data_launch, setup_detect, setup_files, setup_layout, setup_manage

layout = support.layout
staged_data_launch = support.staged_data_launch


@pytest.fixture
def committed(layout, staged_data_launch):
    trial = staged_data_launch()
    setup_data_launch.register(*trial.args, trial.row)
    trial.prepare_commit()
    assert setup_data_launch.publish_admission(*trial.args) == (trial.primary,)
    return trial


def test_retained_generation_launch_includes_the_existing_proof_bind(layout, committed):
    app = layout.app
    method, role = "bot-only", "bot"
    reference = "v1.0.0"
    setup_files.write_safe(app / ".setup-state", setup_layout.state_data(method, role, reference))
    setup_files.write_safe(app / ".setup-identity", setup_manage.identity(app, role, method, reference))
    before = support.data_tree(app, layout.backup)
    assert consumer.previous(app, support.OWNER, "absent", role, 10001, []) == (
        committed.generation, {
            "/data": str(committed.generation.path(app)),
            "/run/shazzzbot-upgrade": str(layout.dst),
            "/config/config.toml": str(layout.cfg),
        },
    )
    assert support.data_tree(app, layout.backup) == before


def test_copy_policy_refuses_a_bot_without_a_candidate_config(layout):
    before = support.data_tree(layout.app, layout.backup)
    with pytest.raises(ValueError, match=r"^candidate bot config is required for data preflight$"):
        consumer.copy_omissions(layout.app, support.APP_ID, "bot", layout.env, None)
    assert support.data_tree(layout.app, layout.backup) == before


def test_reported_data_refuses_a_proof_bind_for_a_legacy_install(layout):
    row = {"mounts": [
        {"source": str(layout.data), "destination": "/data", "type": "bind", "writable": True},
        {"source": str(layout.dst), "destination": "/run/shazzzbot-upgrade", "type": "bind", "writable": False},
    ]}
    before = support.data_tree(layout.app, layout.backup)
    with pytest.raises(ValueError, match=r"^a legacy install cannot have a data generation proof bind$"):
        consumer.reported_data(layout.app, row, support.OWNER, 10001)
    assert support.data_tree(layout.app, layout.backup) == before


@pytest.mark.parametrize("fault", ["read-only", "volume"])
def test_reported_generation_requires_its_writable_data_bind(layout, committed, fault):
    storage = {"source": str(committed.generation.path(layout.app)), "destination": "/data",
               "type": "bind", "writable": True}
    row = {"mounts": [storage, {"source": str(layout.dst), "destination": "/run/shazzzbot-upgrade",
                                "type": "bind", "writable": False}]}
    before = support.data_tree(layout.app, layout.backup)
    assert consumer.reported_data(layout.app, row, support.OWNER, 10001) == committed.generation.path(layout.app)
    if fault == "read-only":
        storage["writable"] = False
    else:
        storage["type"] = "volume"
    with pytest.raises(ValueError, match=r"^deployed data generation is not a writable bind$"):
        consumer.reported_data(layout.app, row, support.OWNER, 10001)
    assert support.data_tree(layout.app, layout.backup) == before


def test_runtime_requires_the_gate_setting_to_match_the_committed_generation(layout, committed, monkeypatch):
    args = (layout.app, support.OWNER, committed.primary, "bot", 10001)
    before = support.data_tree(layout.app, layout.backup)
    assert consumer.runtime(*args) is None
    monkeypatch.setattr(setup_detect, "data_environment", lambda _: {"SHAZZZBOT_DATA_GENERATION": "stale"})
    with pytest.raises(ValueError, match=r"^container does not use the committed data generation$"):
        consumer.runtime(*args)
    assert support.data_tree(layout.app, layout.backup) == before


@pytest.mark.parametrize(("fault", "reason"), [
    ("none", ""),
    ("mode", "invalid relay key mode"),
    ("hard-link", "invalid relay key mode"),
    ("short-key", "invalid relay key or certificate"),
    ("certificate", "invalid relay key or certificate"),
])
def test_relay_pair_defaults_to_the_data_root_and_refuses_untrusted_credentials(layout, fault, reason):
    layout.env.unlink()
    key, cert = layout.data / "api.key", layout.data / "cert.pem"
    token = "k" * 32
    der = b"fixture certificate"
    pem = b"-----BEGIN CERTIFICATE-----\n" + base64.b64encode(der) + b"\n-----END CERTIFICATE-----\n"
    key.write_text("short" if fault == "short-key" else token)
    cert.write_bytes(b"invalid pem" if fault == "certificate" else pem)
    for path in (key, cert):
        os.chown(path, 10001, -1)
        path.chmod(0o600)
    if fault == "mode":
        key.chmod(0o400)
    elif fault == "hard-link":
        (layout.data / "duplicate").hardlink_to(key)
    before = support.data_tree(layout.app, layout.backup)
    assert consumer.relay_directory(layout.app) == Path(".")
    if reason:
        with pytest.raises(ValueError) as refused:
            consumer.relay_pair(layout.app, support.OWNER)
        assert str(refused.value) == reason
    else:
        assert consumer.relay_pair(layout.app, support.OWNER) == (token, hashlib.sha256(der).hexdigest())
    assert support.data_tree(layout.app, layout.backup) == before


def test_inventory_verifies_the_selection_and_hides_unsupported_names(layout, committed):
    (layout.app / "data.bad\nname").mkdir(mode=0o700)
    before = support.data_tree(layout.app, layout.backup)
    assert consumer.inventory(layout.app, layout.backup, support.OWNER) == [
        ("owned", layout.dst), ("unknown", None),
    ]
    assert support.data_tree(layout.app, layout.backup) == before
    proof = layout.dst / "committed"
    proof.chmod(0o600)
    rejected = support.data_tree(layout.app, layout.backup)
    with pytest.raises(ValueError, match=r"^invalid data generation committed proof$"):
        consumer.inventory(layout.app, layout.backup, support.OWNER)
    assert support.data_tree(layout.app, layout.backup) == rejected
