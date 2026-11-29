import os
import subprocess
from pathlib import Path
from xml.etree import ElementTree

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_notification_mount_is_read_only_and_compose_never_creates_its_source():
    compose = (ROOT / "compose.yaml").read_text()
    block = compose.split("source: ${NOTIFY_DIR:-/tmp/notifications}", 1)[1].split("      - ./config.toml", 1)[0]
    assert "target: /host/notifications" in block and "read_only: true" in block and "create_host_path: false" in block
    template = ElementTree.parse(ROOT / "unraid/shazzzbot.xml")
    paths = [item for item in template.findall("Config") if item.get("Target") == "/host/notifications"]
    assert len(paths) == 1 and paths[0].get("Mode") == "ro" and paths[0].get("Default") == "/tmp/notifications"


@pytest.mark.parametrize(("case", "suffix"), [("missing", ""), ("present", ""), ("present", "//"), ("present", "/."),
                                              ("symlink", ""), ("symlink", "/"), ("symlink", "/."), ("comma", "")])
def test_plain_docker_binds_notifications_only_from_a_real_folder(tmp_path, case, suffix):
    notify = tmp_path / ("notifications,x" if case == "comma" else "notifications")
    if case in {"present", "comma"}:
        notify.mkdir()
    if case == "symlink":
        (tmp_path / "real").mkdir()
        notify.symlink_to(tmp_path / "real")
    script = tmp_path / "run.sh"
    script.write_text('''#!/usr/bin/env bash
set -euo pipefail
source "$REPO/tools/setup_configure.sh"
source "$REPO/tools/setup_deploy.sh"
ROLE=bot METHOD=bot-only ROLLING_BACK=0 OLD_BOT_IMAGE='' PINNED_IMAGE='' IMAGE=image INSTALL_ID=install
APP_DIR="$WORK" WORK_ROOT="$WORK" REF=tag ST_REF='' BACKUP_PATH=''
mkdir -p "$WORK/data"
temp_in() { TMPF="$WORK/env"; mkdir -p "$TMPF"; }
fs() {
  case "$1" in
    bot-mounts) printf 'files\n' ;;
    env-file) printf 'DISCORD_TOKEN=fixture\n' > "$3" ;;
    *) return 98 ;;
  esac
}
env_value() {
  case "$2" in
    NOTIFY_DIR) printf '%s' "$NOTIFY" ;;
    HELPER_SOCKET_DIR) printf '%s' "$WORK/socket" ;;
    *) printf '' ;;
  esac
}
replace_container() { return 0; }
say() { printf '%s\n' "$*"; }
docker() {
  if [ "$1 $2" = 'network inspect' ]; then return 1; fi
  if [ "$1" != run ]; then return 0; fi
  local before=''
  for arg in "$@"; do
    if [ "$before" = --mount ]; then printf '%s\n' "$arg"; fi
    before="$arg"
  done > "$WORK/mount"
}
run_containers "$REF"
''')
    result = subprocess.run(["bash", str(script)], env={**os.environ, "REPO": str(ROOT), "WORK": str(tmp_path),
                            "NOTIFY": f"{notify}{suffix}"}, capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode == 0, result.stderr
    mounts = (tmp_path / "mount").read_text().splitlines()
    assert f"type=bind,source={tmp_path}/data,target=/data" in mounts
    mounts = [mount for mount in mounts if ",target=/host/notifications" in mount]
    if case == "present" and suffix != "/.":
        assert mounts == [f"type=bind,source={notify},target=/host/notifications,readonly"]
    else:
        assert not mounts and "starting without Unraid notifications" in result.stdout
