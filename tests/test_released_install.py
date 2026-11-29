import json
from pathlib import Path

import pytest

from tests.released_support import (
    V100_CASES,
    V100_HELPER_HOME,
    V100_HELPER_HOOK,
    V100_REVISION,
    V100_TAG,
    load_released_install,
)
from tools import setup_layout, setup_schedule


@pytest.mark.parametrize("path", V100_CASES)
def test_released_install_loads_and_passes_current_reader(path):
    role, method = V100_CASES[path]
    ref = V100_REVISION if method == "compose-build" else V100_TAG
    with load_released_install(path) as (env, report):
        assert report["state"] == "installed" and report["role"] == role and report["ref"] == ref
        if role == "helper":
            assert setup_schedule.active(V100_HELPER_HOOK)
            identity = json.loads((V100_HELPER_HOME / ".identity.json").read_bytes())
            assert identity["hook"] == str(V100_HELPER_HOOK / "script") and identity["active"]
        else:
            app = Path(env["SHAZZZBOT_APP_DIR"])
            assert report["app"] == str(app) and report["method"] == method
            assert setup_layout.state(app).split() == [method, role, ref]
            assert (app / "data").is_dir()
