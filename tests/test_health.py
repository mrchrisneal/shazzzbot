import runpy
import sys

import pytest

from shazzzbot import health


def test_beat_then_ok_until_the_deadline(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTBEAT", str(tmp_path / "hb"))
    assert not health.ok()
    health.beat(10)
    assert health.ok() and 59 < float((tmp_path / "hb").read_text()) - __import__("time").time() <= 60
    (tmp_path / "hb").write_text("1")
    assert not health.ok()
    (tmp_path / "hb").write_text("junk")
    assert not health.ok()


def test_trial_and_normal_heartbeats_are_separate_and_bound_to_a_process(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTBEAT", str(tmp_path / "hb"))
    monkeypatch.setenv("SHAZZZBOT_DATA_GENERATION", "data.20261126-000000.0123456789ab")
    health.beat(5, trial=True)
    assert health.ok(trial=True) and not health.ok()
    health.beat(5)
    assert health.ok()
    trial = tmp_path / "hb.trial"
    pid, start, expires = trial.read_text().split()
    trial.write_text(f"{pid} unrelated:{start} {expires}")
    assert not health.ok(trial=True) and health.ok()


def test_runs_as_a_healthcheck(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTBEAT", str(tmp_path / "hb"))
    monkeypatch.delitem(sys.modules, "shazzzbot.health", raising=False)
    with pytest.raises(SystemExit) as e:
        runpy.run_module("shazzzbot.health", run_name="__main__")
    assert e.value.code == 1


def test_admission_refuses_bad_pids_dead_processes_and_bad_boot_ids(monkeypatch):
    import io
    import os

    for pid in (0, -1, True, "1"):
        with pytest.raises(ValueError, match="invalid admission pid"):
            health._process_start(pid)
    real = os.fdopen

    def zombie(fd, mode):
        os.close(fd)
        return io.BytesIO(b"1 (bot) Z " + b"0 " * 20)
    monkeypatch.setattr(health.os, "fdopen", zombie)
    with pytest.raises(ValueError, match="invalid admission process"):
        health._process_start(os.getpid())
    monkeypatch.setattr(health.os, "fdopen", real)
    monkeypatch.setattr(health, "open", lambda *_: io.BytesIO(b"short\n"), raising=False)
    with pytest.raises(ValueError, match="invalid admission boot identity"):
        health._process_start(os.getpid())


def test_a_hard_linked_admission_marker_is_not_trusted(tmp_path, monkeypatch):
    import os
    import time

    monkeypatch.setenv("HEARTBEAT", str(tmp_path / "hb"))
    health.publish_api_admission(time.monotonic() + 60)
    assert health.api_admitted()
    os.link(tmp_path / "shazzzbot-api" / "admitted", tmp_path / "copy")
    assert not health.api_admitted()


def test_an_oversized_admission_marker_is_not_trusted(tmp_path, monkeypatch):
    import time

    monkeypatch.setenv("HEARTBEAT", str(tmp_path / "hb"))
    health.publish_api_admission(time.monotonic() + 60)
    marker = tmp_path / "shazzzbot-api" / "admitted"
    pid, _, expires = marker.read_bytes().split(b" ")
    start = b"9" * health.API_LIMIT
    monkeypatch.setattr(health, "_process_start", lambda _pid: start)
    marker.write_bytes(b" ".join((pid, start, expires)))
    assert not health.api_admitted()
    monkeypatch.setattr(health, "API_LIMIT", health.API_LIMIT * 2)
    assert health.api_admitted()


def test_a_marker_that_vanishes_before_it_is_read_is_not_trusted(tmp_path, monkeypatch):
    import time

    monkeypatch.setenv("HEARTBEAT", str(tmp_path / "hb"))
    health.publish_api_admission(time.monotonic() + 60)
    assert health.api_admitted()
    monkeypatch.setattr(health.stateio, "read", lambda path, maximum: None)
    assert not health.api_admitted()


def test_oversized_trial_heartbeat_is_rejected_even_with_a_matching_process(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTBEAT", str(tmp_path / "hb"))
    health.beat(5, trial=True)
    path = tmp_path / "hb.trial"
    pid, _, expires = path.read_text().split()
    start = b"9" * health.API_LIMIT
    monkeypatch.setattr(health, "_process_start", lambda _pid: start)
    path.write_text(f"{pid} {start.decode()} {expires}")
    assert not health.ok(trial=True)
    monkeypatch.setattr(health, "API_LIMIT", health.API_LIMIT * 2)
    assert health.ok(trial=True)
