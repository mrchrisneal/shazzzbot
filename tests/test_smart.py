import logging
import os
from unittest.mock import patch

import pytest

from shazzzbot import smart

ATA = """ID# ATTRIBUTE_NAME          FLAG     VALUE WORST THRESH TYPE      UPDATED  WHEN_FAILED RAW_VALUE
  5 Reallocated_Sector_Ct   0x0033   100   100   010    Pre-fail  Always       -       1234567
197 Current_Pending_Sector  0x0012   100   100   000    Old_age   Always       -       2
198 Offline_Uncorrectable   0x0010   100   100   000    Old_age   Offline      -       0
199 UDMA_CRC_Error_Count    0x003e   200   200   000    Old_age   Always       -       9
"""
NVME = """Critical Warning:                   0x00
Available Spare:                    100%
Percentage Used:                    7%
Media and Data Integrity Errors:    1,234,567
"""


def cache(tmp_path, text=ATA):
    root = tmp_path / "smart"
    root.mkdir()
    path = root / "disk1"
    path.write_text(text)
    os.utime(path, (10000, 10000))
    return root, path


def test_parse_ata_and_nvme_without_serials():
    assert smart.parse(ATA) == {"kind": 0, "realloc": 1234567, "pend": 2, "unc": 0, "crc": 9}
    assert smart.parse(NVME) == {"kind": 1, "critical": 0, "spare": 100, "used": 7, "media": 1234567}
    assert smart.summary(smart.parse(ATA)) == "realloc 1234567 pend 2 unc 0 crc 9"
    assert smart.summary(smart.parse(NVME)) == "spare 100% used 7% media 1234567"


@pytest.mark.parametrize("text", ["", "SAS unsupported", "9 Power_On_Hours 0x0032 100 100 0 Old_age Always - 2",
                                       "5 " + "9" * 10000, "9" * 10000 + " a b c d e f g h 1",
                                       NVME.replace("0x00", "garbage").replace("100%", "nan")
                                       .replace("7%", "-1").replace("1,234,567", "secret")])
def test_empty_unknown_and_malformed_data_stays_unavailable(text):
    assert smart.parse(text) is None


def test_partial_attribute_sets_do_not_invent_zeroes():
    data = smart.parse(ATA.splitlines()[1])
    assert smart.summary(data) == "realloc 1234567 pend - unc - crc -"
    assert smart.summary(None) == "-"
    assert smart.warning(data)
    assert not smart.warning({"kind": 0, "crc": 42})
    assert smart.warning({"kind": 1, "critical": 1})


@pytest.mark.parametrize("age, available", [(0, True), (7200, True), (7201, False), (-1, False)])
def test_read_cache_age_boundary(tmp_path, age, available):
    cache(tmp_path)
    data = smart.read(str(tmp_path), ["disk1"], 10000 + age)
    assert ("disk1" in data) is available


def test_missing_cache_and_entry_are_unavailable(tmp_path):
    assert smart.read(str(tmp_path), ["disk1"], 10000) == {}
    (tmp_path / "smart").mkdir()
    assert smart.read(str(tmp_path), ["disk1"], 10000) == {}


def test_safe_read_rejects_links_fifo_directory_and_invalid_names(tmp_path):
    root, path = cache(tmp_path)
    (root / "disk2").symlink_to(path)
    os.mkfifo(root / "disk3")
    (root / "disk4").mkdir()
    (tmp_path / "outside").write_text(ATA)
    assert smart.read(str(tmp_path), ["disk2", "disk3", "disk4", "../outside", "/outside", ".", ".."], 10000) == {}
    assert smart.read(str(tmp_path), ["disk1"], 10000)["disk1"] == smart.parse(ATA)


def test_symlink_cache_directory_is_refused(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    (tmp_path / "smart").symlink_to(target, target_is_directory=True)
    assert smart.read(str(tmp_path), ["disk1"], 10000) == {}


@pytest.mark.parametrize("payload", [b"x" * (smart.LIMIT + 1), b"\xff", b""])
def test_invalid_oversize_and_empty_files_are_unavailable(tmp_path, payload):
    _, path = cache(tmp_path)
    path.write_bytes(payload)
    os.utime(path, (10000, 10000))
    assert smart.read(str(tmp_path), ["disk1"], 10000) == {}


def test_permission_failure_logs_only_the_class(tmp_path, monkeypatch, caplog):
    cache(tmp_path)
    original = os.open

    def open_file(path, flags, **kw):
        if kw:
            raise PermissionError("private path and content")
        return original(path, flags, **kw)

    monkeypatch.setattr(smart.os, "open", open_file)
    with caplog.at_level(logging.DEBUG, logger="shazzzbot.smart"):
        assert smart.read(str(tmp_path), ["disk1"], 10000) == {}
    assert "PermissionError" in caplog.text and "private" not in caplog.text


def test_per_poll_file_count_is_bounded_even_when_every_entry_is_missing(tmp_path, caplog):
    (tmp_path / "smart").mkdir()
    original = os.open
    with patch.object(smart.os, "open", wraps=original) as opened:
        assert smart.read(str(tmp_path), (f"disk{i}" for i in range(8000)), 10000) == {}
    assert opened.call_count == 2 + smart.MAX_FILES
    assert "read budget reached" in caplog.text


def test_read_always_closes_descriptors(tmp_path):
    cache(tmp_path)
    original = os.close
    with patch.object(smart.os, "close", wraps=original) as closed:
        smart.read(str(tmp_path), ["disk1"], 10000)
    assert closed.call_count == 3


def test_a_growing_file_is_rejected_at_the_per_file_read_bound(tmp_path, monkeypatch):
    _, path = cache(tmp_path)
    info = os.stat(path)
    path.write_bytes(b"x" * (smart.LIMIT + 1))
    monkeypatch.setattr(smart.os, "fstat", lambda fd: info)
    assert smart.read(str(tmp_path), ["disk1"], 10000) == {}


def test_total_budget_never_publishes_a_truncated_last_record(tmp_path, monkeypatch, caplog):
    root, _ = cache(tmp_path)
    (root / "disk2").write_text(ATA)
    os.utime(root / "disk2", (10000, 10000))
    monkeypatch.setattr(smart, "TOTAL", len(ATA) + 5)
    assert smart.read(str(tmp_path), ["disk1", "disk2"], 10000) == {"disk1": smart.parse(ATA)}
    assert "read budget reached" in caplog.text


MONITOR = """[DEFAULT]
disk9.5="1"
[smart]
disk1.199="7"
disk1.ack="true"
parity2.199="7"
dev3.187="1"
cache2.199="1"
cache2.ack="true"
disk2.5="17"
disk2.187="1"
disk3.9="1```@everyone"
disk4.temp="51 C"
Fast.Critical Warning="1"
cache3.5="2"
cache3.ACK="true"
nvme1.media="caf\u00e9"
[used]
disk1="98"
"""


def test_monitor_lists_unacknowledged_flags_with_unraid_raw_values(tmp_path):
    (tmp_path / "monitor.ini").write_text(MONITOR, encoding="utf-8")
    assert smart.monitor(str(tmp_path)) == {
        "disk1": [], "cache2": [], "cache3": [], "parity2": ["crc 7"], "dev3": ["reported unc 1"],
        "disk2": ["realloc 17", "reported unc 1"], "disk3": ["attr 9 ?"], "disk4": ["attr temp 51 C"],
        "Fast": ["attr Critical Warning 1"], "nvme1": ["attr media ?"]}


def test_monitor_without_a_file_is_unknown_and_without_a_section_flags_nothing(tmp_path):
    assert smart.monitor(str(tmp_path)) is None
    (tmp_path / "monitor.ini").write_text("[used]\ndisk1=\"98\"\n")
    assert smart.monitor(str(tmp_path)) == {}


@pytest.mark.parametrize("kind", ["symlink", "directory", "oversize", "malformed", "binary"])
def test_unreadable_monitor_is_unknown_and_logs_only_the_class(tmp_path, caplog, kind):
    target = tmp_path / "monitor.ini"
    if kind == "symlink":
        (tmp_path / "real").write_text(MONITOR)
        target.symlink_to(tmp_path / "real")
    elif kind == "directory":
        target.mkdir()
    else:
        target.write_bytes({"oversize": b"[smart]\n" + b"x" * smart.LIMIT, "malformed": b"[smart\ndisk1.5=1\n",
                            "binary": b"[smart]\ndisk1.5=\xff\n"}[kind])
    smart._monitor_error = None
    with caplog.at_level(logging.WARNING):
        assert smart.monitor(str(tmp_path)) is None
        assert smart.monitor(str(tmp_path)) is None
    assert len(caplog.records) == 1 and "x" * 8 not in caplog.text and "disk1" not in caplog.text


def test_flag_text_shows_three_then_the_rest_as_a_count():
    assert smart.flag_text(["a 1"]) == "a 1"
    assert smart.flag_text([f"a {i}" for i in range(5)]) == "a 0, a 1, a 2 +2 more"


def test_monitor_ignores_invalid_disk_keys_without_losing_valid_flags(tmp_path):
    path = tmp_path / "monitor.ini"
    path.write_text("[smart]\ninvalid disk.5=99\n.orphan=10\ncache.197=4\n")
    assert smart.monitor(str(tmp_path)) == {"cache": ["pending 4"]}
