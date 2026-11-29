import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from shazzzbot.helper import footprint, generation_ready
from tests.test_helper_cli import TRIAL_PARENT, TRIAL_START, trial_socket
from tools import setup_compose_recovery, setup_data, setup_data_launch
from tools import setup_detect as D

__all__ = ["trial_socket"]

OWNER = "a" * 32
PROXY, BOT = "1" * 64, "2" * 64
IMAGE = "sha256:" + "3" * 64


def test_trial_that_cannot_bind_leaves_the_existing_socket(trial_socket):
    trial_socket.path.write_bytes(b"someone else")
    inode = trial_socket.path.stat().st_ino
    with pytest.raises(FileExistsError):
        generation_ready.serve_trial({}, trial_socket.key, TRIAL_PARENT, TRIAL_START)
    trial_socket.server.bind.assert_called_once()
    assert trial_socket.server.bind.call_args.args[0].endswith("/trial.sock")
    assert trial_socket.path.read_bytes() == b"someone else" and trial_socket.path.stat().st_ino == inode


def test_docker_ports_refuse_a_binding_with_unexpected_fields():
    with pytest.raises(ValueError, match="unexpected Docker port binding"):
        setup_compose_recovery._ports({"80/tcp": [{"HostIp": ""}]}, True)


def test_compose_manage_ignores_an_action_it_does_not_own(tmp_path):
    assert setup_compose_recovery.manage("data-pointer", tmp_path / "x", []) is None
    assert not (tmp_path / "x").exists()


def test_backing_refuses_a_path_with_no_openable_ancestor(monkeypatch, tmp_path):
    def missing(*args, **kwargs):
        raise FileNotFoundError(args[0])
    monkeypatch.setattr(setup_data.os, "open", missing)
    with pytest.raises(ValueError, match="cannot find a backing mount"):
        setup_data._backing(tmp_path / "data", {})


@pytest.mark.parametrize(("source", "normalized"), [
    ("/var/run//docker.sock", "/var/run/docker.sock"),
    ("/other//docker.sock", "/other//docker.sock"),
])
def test_proxy_socket_mount_is_normalized_only_when_it_is_the_install_socket(monkeypatch, tmp_path, source,
                                                                              normalized):
    folder = tmp_path / "20261128-120000.0123456789ab"
    labels = {setup_data_launch.INSTALL_LABEL: OWNER, setup_data_launch.TXN_LABEL: folder.name}
    proxy = {"id": PROXY, "name": "/shazzzbot-proxy", "labels": labels, "state": "created",
             "mounts": [{"Destination": "/data"}, {"Destination": "/var/run/docker.sock", "Source": source}]}
    monkeypatch.setattr(setup_data_launch.data, "_load", lambda _: ({"source": "s", "app": "/app",
                                                                     "install_id": OWNER}, None))
    monkeypatch.setattr(setup_data_launch.data, "verify", lambda _: SimpleNamespace(name="g"))
    monkeypatch.setattr(setup_data_launch.data.Generation, "load", lambda _: None)
    monkeypatch.setattr(setup_data_launch.setup_detect, "data_inventory", lambda: [proxy])
    monkeypatch.setattr(setup_data_launch, "_expected", lambda *args: {})
    seen = []
    monkeypatch.setattr(setup_data_launch, "_matches", lambda row, _: seen.append(row["mounts"][1]["Source"]))
    launch = {"shazzzbot-proxy": {"id": PROXY, "image": IMAGE}, "shazzzbot": {"id": BOT, "image": IMAGE}}
    with pytest.raises(ValueError, match="data candidate shazzzbot-proxy changed image or mounts"):
        setup_data_launch._inspect(folder, launch, "docker-run", "bot", Path("/var/run/docker.sock"),
                                   before_start=True)
    assert seen == [normalized]


def test_helper_detection_skips_generation_checks_for_a_non_generation_hook(setup, monkeypatch):
    home, hook = setup[3].parent, footprint.HOOK
    monkeypatch.setattr(footprint, "read_hook", lambda path: b"#!/bin/sh\n")
    baseline = D._helper(str(home), str(hook.parent))
    (home / "generations").mkdir()
    assert D._helper(str(home), str(hook.parent)) == baseline
    assert not any("helper generation" in line for line in baseline)
    assert os.path.isdir(home / "generations")
