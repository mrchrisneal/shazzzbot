import json

import pytest

from tests.test_helper_support import OWNER, legacy_install, released, write_generation_identity
from tools import setup_files, setup_helper_legacy

__all__ = ["legacy_install", "released"]


@pytest.mark.parametrize(("case", "reason"), [
    ("hook-path", "legacy helper hook paths changed"),
    ("policy-path", "invalid legacy helper policy"),
    ("unpinned-archive", "no released legacy helper archive is available"),
    ("config-path", "legacy helper config leaves its installation"),
    ("key", "invalid legacy helper key"),
])
def test_legacy_baseline_refuses_inconsistent_installed_files(legacy_install, case, reason):
    _, home, hook = legacy_install
    if case == "hook-path":
        selected = hook.read_bytes().replace(f"HOME = Path({str(home)!r})".encode(),
                                             f"HOME = Path({str(home.with_name('other'))!r})".encode(), 1)
        assert selected != hook.read_bytes()
        write_generation_identity(home, hook, selected)
    elif case == "policy-path":
        policy = home / "policy.json"
        setup_files.write_safe(policy, json.dumps({**json.loads(policy.read_bytes()), "artifact": str(hook)}).encode())
    elif case == "unpinned-archive":
        setup_files.write_safe(home / "helper.pyz", b"unpinned")
    elif case == "config-path":
        config = home / "config.json"
        setup_files.write_safe(config, json.dumps({**json.loads(config.read_bytes()), "key_file": str(hook)}).encode())
    else:
        setup_files.write_safe(home / "api.key", b"short")
    saved = {path: path.read_bytes() for path in [hook, *home.iterdir()]}
    with pytest.raises(ValueError, match=f"^{reason}$"):
        setup_helper_legacy.baseline(home, hook, OWNER)
    assert {path: path.read_bytes() for path in [hook, *home.iterdir()]} == saved


def test_legacy_baseline_skips_an_unpinned_primary_for_the_pinned_previous_archive(legacy_install):
    version, home, hook = legacy_install
    primary = home / "helper.pyz"
    previous = home / "helper.pyz.prev"
    primary.rename(previous)
    setup_files.write_safe(primary, b"unpinned")
    baseline = setup_helper_legacy.baseline(home, hook, OWNER)
    assert baseline.version == version
    assert baseline.archive == previous.read_bytes()
    assert baseline.config == (home / "config.json").read_bytes()
    assert primary.read_bytes() == b"unpinned"
