import builtins
import errno
import logging

import pytest

from shazzzbot import unraid

VAR = 'NAME="tower"\nversion="7.3.4"\nmdState="STARTED"\nmdResync="0"\nmdResyncPos="50"\nmdResyncSize="200"\n' \
      'mdResyncAction="check P"\nsbSynced="100"\nsbSynced2="110"\nsbSyncExit="-4"\nsbSyncErrs="0"\n' \
      'shareMoverActive="no"\n'
DISKS = '["parity"]\nstatus="DISK_OK"\ntype="Parity"\ntemp="40"\nsize="100"\n' \
        '["disk1"]\nstatus="DISK_OK"\ntype="Data"\ndevice="sdb"\ntemp="*"\nrotational="0"\n' \
        'fsSize="1000"\nfsFree="20"\n' \
        'numErrors="0"\n' \
        '["parity2"]\nstatus="DISK_NP_DSBL"\ntype="Parity"\n'


def test_parse_and_build():
    p = unraid.parse_ini(DISKS)
    assert p["disk1"]["fsFree"] == "20"
    a = unraid.build(unraid.parse_ini(VAR)[""], p)
    assert a.name == "tower" and a.state == "STARTED"
    assert [d.name for d in a.disks] == ["parity", "disk1"]
    assert a.disks[1].temp is None and a.disks[1].free_kb == 20
    assert [d.rotational for d in a.disks] == [True, False]
    assert a.parity.running and a.parity.paused and a.parity.pct == 25.0
    assert (a.parity.resync_pos, a.parity.resync) == (50, 0)


def test_build_disk_rotational_flag():
    disks = {f"disk{i}": {"status": "DISK_OK", "rotational": value}
             for i, value in enumerate(("0", "1", "unknown"))}
    disks["disk3"] = {"status": "DISK_OK"}
    a = unraid.build({}, disks)
    assert [d.rotational for d in a.disks] == [False, True, True, True]


def test_build_shows_emulated_and_missing_disks_but_not_empty_slots():
    disks = {
        "parity2": {"status": "DISK_NP_DSBL", "color": "grey-off"},
        "disk1": {"status": "DISK_NP_DSBL", "color": "yellow-on"},
        "disk2": {"status": "DISK_NP_MISSING", "color": "red-off"},
        "disk3": {"status": "DISK_NP"},
        "disk5": {"status": "DISK_NP", "color": ""},
        "disk4": {"status": "DISK_OK", "color": "green-on"},
    }
    assert [d.name for d in unraid.build({}, disks).disks] == ["disk1", "disk2", "disk4"]


def test_read_missing_dir(tmp_path):
    assert unraid.read(str(tmp_path)) is None


def test_read_ignores_junk_lines(tmp_path):
    (tmp_path / "var.ini").write_text("# comment\n" + VAR)
    (tmp_path / "disks.ini").write_text(DISKS)
    a = unraid.read(str(tmp_path))
    assert a is not None and a.version == "7.3.4" and a.usage == (980, 1000)


def test_read_logs_only_changes_and_recovery_without_host_data(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(unraid, "_read_error", None)
    caplog.set_level(logging.INFO, logger="shazzzbot.unraid")
    assert unraid.read(str(tmp_path)) is None
    assert unraid.read(str(tmp_path)) is None
    assert caplog.messages == ["emhttp var.ini unreadable (ENOENT); Disks and array info hidden"]
    (tmp_path / "var.ini").write_text(VAR)
    assert unraid.read(str(tmp_path)) is None
    assert caplog.messages[-1] == "emhttp disks.ini unreadable (ENOENT); Disks and array info hidden"
    (tmp_path / "disks.ini").write_text(DISKS)
    assert unraid.read(str(tmp_path)) is not None
    assert unraid.read(str(tmp_path)) is not None
    assert caplog.messages[-1] == "emhttp readable again; 2 disks"
    assert len(caplog.messages) == 3
    assert str(tmp_path) not in caplog.text and "tower" not in caplog.text
    assert VAR not in caplog.text and DISKS not in caplog.text


@pytest.mark.parametrize("failure, expected", [(PermissionError(errno.EACCES, "secret path"), "EACCES"),
                                             (OSError("secret path"), "UNKNOWN")])
def test_read_logs_fixed_errno_without_exception_details(tmp_path, monkeypatch, caplog, failure, expected):
    monkeypatch.setattr(unraid, "_read_error", ("disks.ini", "ENOENT"))
    caplog.set_level(logging.WARNING, logger="shazzzbot.unraid")
    (tmp_path / "var.ini").write_text(VAR)
    original = builtins.open

    def open_file(path, *args, **kwargs):
        if str(path).endswith("disks.ini"):
            raise failure
        return original(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", open_file)
    assert unraid.read(str(tmp_path)) is None
    assert unraid.read(str(tmp_path)) is None
    assert caplog.messages == [f"emhttp disks.ini unreadable ({expected}); Disks and array info hidden"]
    assert "secret" not in caplog.text and str(tmp_path) not in caplog.text


def test_read_logs_debug_lines_for_reads_and_failures(tmp_path, caplog):
    with caplog.at_level(logging.DEBUG, "shazzzbot.unraid"):
        unraid.read(str(tmp_path))
        (tmp_path / "var.ini").write_text(VAR)
        (tmp_path / "disks.ini").write_text(DISKS)
        a = unraid.read(str(tmp_path))
    text = caplog.text
    assert "emhttp var.ini unreadable (ENOENT)" in text
    assert f"{len(a.disks)} disks, array {a.state!r}" in text


@pytest.mark.parametrize("action, label", [
    ("", "Array operation"), ("check", "Read check"), ("check P", "Parity check"), ("check P Q", "Parity check"),
    ("recon P", "Parity sync"), ("recon Q", "Parity sync"), ("recon P Q", "Parity sync"), ("recon D5", "Data rebuild"),
    ("recon P D5", "Data rebuild"), ("clear", "Disk clear"), ("junk", "Array operation")])
def test_operation_names_every_resync_action(action, label):
    assert unraid.operation(action) == label
    assert unraid.Parity(action, True, False, 0, 0, 0, 0, 0, 0).label == label


@pytest.mark.parametrize("extra, correcting, eta", [
    ({}, False, 1500 * 10 // 300),
    ({"mdResyncCorr": "1"}, True, 50),
    ({"mdResync": "0"}, False, None),
    ({"mdResyncDb": "0"}, False, None),
    ({"mdResyncDb": "-5"}, False, None),
    ({"mdResyncDt": "-1"}, False, None),
    ({"mdResyncPos": "2000"}, False, None),
    ({"mdResyncPos": "0"}, False, None),
    ({"mdResyncSize": str(500 + unraid.ETA_MAX * 300 // 10 - 30), "mdResyncCorr": "0"}, False, unraid.ETA_MAX - 1),
    ({"mdResyncSize": str(500 + unraid.ETA_MAX * 300 // 10)}, False, None),
])
def test_build_sets_correcting_and_eta(extra, correcting, eta):
    var = {"mdResync": "1", "mdResyncPos": "500", "mdResyncSize": "2000", "mdResyncDt": "10", "mdResyncDb": "300",
           **extra}
    p = unraid.build(var, {}).parity
    assert (p.correcting, p.eta_s) == (correcting, eta)


@pytest.mark.parametrize("device,rotational,key", [
    ("sdb", True, "hdd_temp"), ("sdb", False, "ssd_temp"),
    ("nvme0n1", False, "nvme_temp"), ("nvme0n1", True, "nvme_temp"),
])
def test_disk_temperature_key(device, rotational, key):
    disk = unraid.Disk("disk", "Data", device, "DISK_OK", None, 100, 50, 0, rotational)
    assert unraid.temp_key(device, rotational) == disk.temp_key == key


def test_disk_colours_are_retained_without_changing_missing_disk_filtering():
    a = unraid.build({}, {"disk1": {"color": "green-blink"}, "disk2": {"color": "red-off"}, "cache": {}})
    assert [(d.name, d.color) for d in a.disks] == [("disk1", "green-blink"), ("disk2", "red-off"), ("cache", "")]


def test_unraid_models_keep_unknown_disk_capacity_and_thermal_class_absent():
    disk = unraid.Disk("disk1", "Data", "sdb", "DISK_OK", 55, None, 10, 0, rotational=None)
    assert disk.used_pct is None and disk.temp_key is None
    disk.device = "nvme0n1"
    assert disk.temp_key == "nvme_temp"
    disk.device = None
    assert disk.temp_key is None
    a = unraid.build({}, {})
    a.disks = [disk]
    assert a.usage is None and a.capacities == [("Array", None)]


@pytest.mark.parametrize("value, mover", [("yes", True), ("no", False), ("maybe", None), (None, None)])
def test_mover_flag_is_unknown_unless_unraid_says_yes_or_no(value, mover):
    var = {} if value is None else {"shareMoverActive": value}
    assert unraid.build(var, {}).mover is mover
