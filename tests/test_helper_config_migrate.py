import json
from pathlib import Path

import pytest

from shazzzbot.helper import config_migrate
from shazzzbot.helper.platforms.unraid import Unraid

HOME = Path("/mnt/cache/appdata/helper")


def encoded(**settings):
    return json.dumps({"format": 1, **settings}).encode()


def test_released_full_profile_migration_preserves_config_and_effective_authority():
    old = encoded(enabled=["tasks", "ups_shutdown"], peer_uids=[10001], _comment="keep this")
    new = config_migrate.migrate(old, legacy=True)
    assert new != old
    assert json.loads(new) == {**json.loads(old), "profile": "full"}
    before = config_migrate.authority(HOME, old, legacy=True)
    after = config_migrate.authority(HOME, new, legacy=False)
    assert before == after
    assert config_migrate.migrate(new, legacy=False) == new


def test_expanding_an_operation_inside_an_existing_family_changes_authority(monkeypatch):
    old = encoded(enabled=["vm"])
    vm = {**Unraid.operations["vm"], "extra": "extra"}
    monkeypatch.setattr(Unraid, "operations", {**Unraid.operations, "vm": vm})
    new = config_migrate.migrate(old, legacy=True)
    before = config_migrate.authority(HOME, old, legacy=True)
    after = config_migrate.authority(HOME, new, legacy=False)
    assert "extra" not in before["actions"]["vm"][2]
    assert "extra" in after["actions"]["vm"][2]
    assert before != after


@pytest.mark.parametrize("change", [
    {"enabled": ["vms"]},
    {"peer_uids": [10001, 10002]},
    {"socket_gid": 123},
    {"script_binaries": ["/usr/bin/printf"], "scripts": {"example": ["/usr/bin/printf", "test"]}},
    {"userscript_allow": ["daily-*"]},
    {"accept_flash_share": True},
    {"update_url": "https://example.invalid/helper.pyz"},
    {"update_sha256": "a" * 64},
    {"update_version": "1.2.3"},
    {"release_url": "https://example.invalid/releases"},
])
def test_authority_accounts_for_effective_caller_action_and_update_settings(change):
    baseline = config_migrate.authority(HOME, encoded(), legacy=True)
    candidate = config_migrate.authority(HOME, encoded(profile="full", **change), legacy=False)
    assert baseline != candidate


def test_released_policy_cannot_enable_a_family_added_after_release():
    with pytest.raises(ValueError, match="invalid enabled family"):
        config_migrate.authority(HOME, encoded(enabled=["vms"]), legacy=True)


@pytest.mark.parametrize("operation", ["migrate", "authority"])
def test_released_profile_is_never_reinterpreted_as_a_legacy_baseline(operation):
    data = encoded(profile="full")
    with pytest.raises(ValueError, match=r"^released helper config unexpectedly declares a profile$"):
        if operation == "migrate":
            config_migrate.migrate(data, legacy=True)
        else:
            config_migrate.authority(Path("/mnt/cache/appdata/helper"), data, legacy=True)
