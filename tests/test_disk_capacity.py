import io

import pytest
from PIL import Image

from shazzzbot import panel, renderbudget, smart, sysimage, unraid, view
from shazzzbot.host import Snapshot


def disk(kind="Data", size=1000, free=250, **kw):
    return {"type": kind, "fsSize": str(size), "fsFree": str(free), "status": "DISK_OK", **kw}


def test_capacity_groups_array_and_each_pool_once():
    arr = unraid.build({}, {"disk1": disk(), "disk2": disk(size=2000, free=1000),
                            "parity": disk("Parity"), "flash": disk("Flash"),
                            "cache": disk("Cache", fsMountpoint="/mnt/cache"),
                            "cache2": disk("Cache", fsMountpoint="/mnt/cache"),
                            "fast_pool": disk("Cache", 2000, 500, fsMountpoint="/mnt/fast_pool"),
                            "fast_pool2": disk("Cache", 2000, 500, fsMountpoint="/mnt/fast_pool"),
                            "fast_pool~special": disk("Cache", 100, 10)})
    assert arr.capacities == [("Array", (1750, 3000)), ("cache", (750, 1000)), ("fast_pool", (1500, 2000))]
    rows = next(p for p in panel.array_section(arr).parts if p.heading == "Capacity").rows
    assert rows[1][1] == ("Array", "3.1MB", "1.8MB", "1.3MB", "58%")
    system = sysimage.rows(Snapshot(), panel.DEFAULT_THRESHOLDS, usage=arr.usage)
    assert next(r for r in system if r.label == "Array").text == "1.8MB/3.1MB    (58%)"
    assert not any(r.label.startswith("Pool ") for r in system)


@pytest.mark.parametrize("values", [{"fsSize": ""}, {"fsFree": ""}, {"fsFree": "-1"},
                                   {"fsFree": "1001"}, {"fsSize": "0"}])
def test_unknown_filesystem_capacity_does_not_use_physical_size_or_partial_array_sum(values):
    arr = unraid.build({}, {"disk1": disk(), "disk2": {**disk(), "size": "9999", **values},
                            "cache2": disk("Cache", fsSize="", fsFree="")})
    assert arr.usage is None and arr.capacities == [("Array", None), ("cache2", None)]
    section = panel.array_section(arr)
    assert section.parts[1].rows[2][1][2:4] == ("-", "-")
    rows = next(p for p in section.parts if p.heading == "Capacity").rows
    assert rows[1][1][1:] == ("-",) * 4 and rows[2][1][1:] == ("-",) * 4
    assert not any(r.label == "Array" for r in sysimage.rows(Snapshot(), panel.DEFAULT_THRESHOLDS, usage=arr.usage))


def test_stopped_missing_and_emulated_filesystems_keep_explicit_known_values():
    arr = unraid.build({"mdState": "STOPPED"}, {"disk1": disk(status="DISK_NP_DSBL", color="yellow-on"),
                                               "cache": disk("Cache", fsFree="", color="red-off"),
                                               "cache2": disk("Cache", fsMountpoint="/mnt/cache"),
                                               "empty": {"color": "grey-off"}})
    assert arr.capacities == [("Array", (750, 1000)), ("cache", None)]
    assert [d.name for d in arr.disks] == ["disk1", "cache", "cache2"]


def test_cached_smart_raw_values_are_read_by_the_existing_emhttp_collection(tmp_path):
    from tests.test_smart import ATA

    (tmp_path / "var.ini").write_text('mdState="STARTED"\n')
    (tmp_path / "disks.ini").write_text('[disk1]\nstatus="DISK_OK"\ntype="Data"\nfsSize="1000"\nfsFree="250"\n')
    (tmp_path / "smart").mkdir()
    (tmp_path / "smart/disk1").write_text(ATA)
    arr = unraid.read(str(tmp_path))
    assert arr.disks[0].smart == smart.parse(ATA)
    section = panel.array_section(arr)
    assert section.parts[1].rows[1][1][-1] == "2 warnings"
    assert section.parts[1].marks[1][-1] == panel.WARNING
    assert section.issues == [(panel.WARNING, "disk1 2 SMART warnings: realloc 1234567 pend 2 unc 0 crc 9")]
    assert next(p for p in section.parts if p.heading == "SMART").rows[-1][1] == ("Total", "2 warnings")
    for embed in (view.text(section), view.rich(section)):
        assert "realloc 1234567" in str(embed.to_dict())


@pytest.mark.parametrize("data,warn", [({"kind": 0, "crc": 9}, False),
                                      ({"kind": 0, "realloc": 1}, True),
                                      ({"kind": 0, "pend": 1}, True),
                                      ({"kind": 0, "unc": 1}, True),
                                      ({"kind": 1, "critical": 0, "spare": 100, "used": 1, "media": 0}, False)])
def test_smart_value_colour_totals_and_issues_agree(data, warn):
    arr = unraid.build({"mdState": "STARTED"}, {"disk1": disk()})
    arr.disks[0].smart = data
    section = panel.array_section(arr)
    assert section.parts[1].marks[1][-1] == (panel.WARNING if warn else panel.FINE)
    detail = f"disk1 SMART warning: {smart.summary(data)}"
    assert section.issues == ([(panel.WARNING, detail)] if warn else [])
    assert section.parts[1].rows[1][1][-1] == ("1 warning" if warn else "ok")
    assert next(p for p in section.parts if p.heading == "SMART").rows[-1][1] == (
        "Total", "1 warning" if warn else "ok")
    previous = panel.array_section(arr, ["disk1"])
    assert previous.parts[1].marks[1][-1] == panel.WARNING
    assert next(p for p in previous.parts if p.heading == "SMART").rows[-1] == (
        panel.WARNING, ("Total", "1 warning"))
    assert previous.issues == [(panel.WARNING, detail)]


def test_disk_reset_sample_is_unmeasured_in_every_view():
    arr = unraid.build({}, {"disk1": disk(device="sda")})
    section = panel.array_section(arr, unmeasured=["sda"])
    assert section.parts[1].rows[1][1][4:7] == ("-", "-", "-")
    assert next(p for p in section.parts if p.only == "text").rows[1][1][4:7] == ("-", "-", "-")
    assert "Read:" in str(view.rich(section).to_dict())


@pytest.mark.parametrize("digits", [7, 40])
def test_worst_case_capacity_and_smart_fit_all_render_limits(monkeypatch, digits):
    from tests.test_colour_dots import columns

    values = {f"disk{i}": disk(size=10**16, free=1, device=f"sd{i}") for i in range(1, 29)}
    values.update({f"parity{i}": disk("Parity", device=f"parity{i}") for i in (1, 2)})
    for i in range(35):
        name = "long_pool_name_" + chr(97 + i // 26) + chr(97 + i % 26)
        values[name] = disk("Cache", 10**16, 1, fsMountpoint="/mnt/" + name)
        values[name + "2"] = disk("Cache", 10**16, 1, fsMountpoint="/mnt/" + name)
    arr = unraid.build({"mdState": "STARTED"}, values)
    for d in arr.disks:
        d.smart = {"kind": 0, **dict.fromkeys(("realloc", "pend", "unc", "crc"), 10**digits - 1)}
    section = panel.array_section(arr)
    assert len(arr.disks) == 100 and len(arr.capacities) == 36
    assert all(row[1][-1] == "3 warnings" for row in section.parts[1].rows[1:-1])
    for line in view.text(section).description.splitlines():
        assert columns(line) <= panel.WIDTH + 3
    rich = view.rich(section)
    assert len(rich) <= 6000 and len(rich.fields) <= 25
    assert all(len(f.value) <= 1024 for f in rich.fields)
    estimates = []
    original = renderbudget.check

    def check(name, estimate):
        estimates.append(estimate)
        return original(name, estimate)

    monkeypatch.setattr(renderbudget, "check", check)
    png = view.image(section)
    with Image.open(io.BytesIO(png)) as image:
        assert image.height > 1000 and image.width >= view.MIN_W
    from tests.test_image_widths import worst_table

    storage = [r for r in sysimage.rows(Snapshot(), panel.DEFAULT_THRESHOLDS, usage=arr.usage)
               if r.label == "Array"]
    assert len(storage) == 1
    system = [r for r in worst_table() if r.label != "Array"] + storage
    with Image.open(io.BytesIO(sysimage.render(system))) as image:
        assert image.height > 1000
    summary = sysimage.section("System", "", "", system, None)
    assert len(view.rich(summary)) <= 6000
    assert len(view.text(summary).description) <= 4096
    assert estimates and max(estimates) <= renderbudget.RENDER_BUDGET


@pytest.mark.parametrize("digits", [7, 40])
@pytest.mark.parametrize("data, tokens", [
    ({"kind": 0, "realloc": 9999999, "pend": 9999999, "unc": 9999999, "crc": 9999999},
     ("realloc 9999999", "pend 9999999", "unc 9999999", "crc 9999999")),
    ({"kind": 1, "critical": 1, "spare": 100, "used": 9999999, "media": 9999999},
     ("spare 100%", "used 9999999%", "media 9999999")),
])
def test_all_smart_values_survive_every_render_with_the_longest_disk_name(monkeypatch, data, tokens, digits):
    from tests.test_colour_dots import columns
    from tests.test_image_widths import record_text

    if digits == 40:
        keys = ("used", "media") if data["kind"] else ("realloc", "pend", "unc", "crc")
        data = {**data, **dict.fromkeys(keys, 10**digits - 1)}
        tokens = tuple(f"{key} {data[key]}" + ("%" if key == "used" else "") for key in keys)
    records = record_text(monkeypatch)
    name = "long_named_pool_for_containers"
    arr = unraid.build({"mdState": "STARTED"}, {name: disk("Cache")})
    arr.disks[0].smart = data
    section = panel.array_section(arr)
    text = view.text(section).description
    rich = str(view.rich(section).to_dict())
    view.image(section)
    image_text = " ".join(" ".join(value for _, value, _, _ in records).split())
    for token in tokens:
        assert token in " ".join(text.split()) and token in rich and token in image_text
    assert all(columns(line) <= panel.WIDTH + 3 for line in text.splitlines())
    assert all(box[2] <= size[0] - 24 * view.K for size, _, _, box in records)


def test_decimal_rollover_never_prints_a_four_digit_mantissa():
    assert panel.size(999.94 / 1.024) == "999.9KB"
    assert panel.size(999.95 / 1.024) == "1.0MB"
    assert panel.mem(999.95 * 1e9 / 2**20) == "1.0TB"
    assert panel.size(2**64) == "18.9ZB"


def test_numeric_pool_names_stay_distinct_from_their_nonnumeric_neighbour():
    arr = unraid.build({}, {"fast": disk("Cache", 1000, 250), "fast2": disk("Cache", 2000, 1000),
                            "fast2~special": disk("Cache", 50, 20)})
    assert [(d.name, d.pool) for d in arr.disks] == [("fast", "fast"), ("fast2", "fast2"),
                                                  ("fast2~special", "fast2")]
    assert arr.capacities == [("Array", None), ("fast", (750, 1000)), ("fast2", (1000, 2000))]


def test_helper_list_only_raises_the_counters_and_a_monitor_acknowledgement_clears_them():
    arr = unraid.build({"mdState": "STARTED"}, {"disk1": disk(color="green-on")})
    arr.disks[0].smart = {"kind": 0, "realloc": 1, "pend": 2, "unc": 3, "crc": 4}
    detail = "disk1 4 SMART warnings: realloc 1 pend 2 unc 3 crc 4"
    section = panel.array_section(arr, ["disk1"] * 4)
    assert section.parts[1].rows[1][1][-1] == section.parts[1].rows[-1][1][-1] == "4 warnings"
    assert section.parts[1].icons[1] == "u:yellow-on"
    assert next(p for p in section.parts if p.heading == "SMART").rows[-1] == (
        panel.WARNING, ("Total", "4 warnings"))
    assert section.issues == [(panel.WARNING, detail)]
    assert (panel.WARNING, detail) in panel.alerts(Snapshot(), arr, [], panel.DEFAULT_THRESHOLDS, ["disk1"] * 4)
    assert panel.array_section(arr, []).parts[1].rows[1][1][-1] == "3 warnings"
    arr.disks[0].flags = []
    acknowledged = panel.array_section(arr, ["disk1"] * 4)
    assert acknowledged.parts[1].rows[1][1][-1] == acknowledged.parts[1].rows[-1][1][-1] == "ok"
    assert acknowledged.parts[1].icons[1] == "u:green-on"
    assert acknowledged.parts[1].marks[1][-1] == panel.FINE and acknowledged.issues == []


def test_any_unmeasured_contributing_disk_hides_all_aggregate_io_values():
    arr = unraid.build({"mdState": "STARTED"}, {"disk1": disk(device="sda"), "disk2": disk(device="sdb")})
    section = panel.array_section(arr, io={"sdb": (15, 25, 75)}, unmeasured=["sda"])
    assert section.parts[1].rows[2][1][4:7] == ("15MB/s", "25MB/s", "75%")
    assert section.parts[1].rows[-1][1][4:7] == ("-", "-", "-")
    assert section.parts[0].rows[1:] == [(0, ("Total read: -",)), (0, ("Total write: -",)), (0, ("Busiest disk: -",))]
    for mode in (view.text, view.rich):
        value = str(mode(section).to_dict())
        assert "Total read: -" in value and "Total write: -" in value and "Busiest disk: -" in value
    complete = panel.array_section(arr, io={"sdb": (15, 25, 75)}, unmeasured=["unassigned"])
    assert complete.parts[0].rows[1][1] == ("Total read: 15MB/s",)


@pytest.mark.parametrize("member, roots, expected", [
    ("cache2", {"cache": "/mnt/cache"}, "cache"),
    ("fast2", {"fast": "/mnt/fast", "fast2": "/mnt/fast2"}, "fast2"),
    ("fast22", {"fast": "/mnt/fast", "fast2": "/mnt/fast2"}, "fast2"),
    ("fast2", {}, "fast2"),
])
def test_unmounted_pool_members_use_only_the_longest_explicitly_mounted_pool(member, roots, expected):
    values = {member: disk("Cache", 2000, 500, fsMountpoint="")}
    values.update({name: disk("Cache", 1000, 250, fsMountpoint=mount) for name, mount in roots.items()})
    arr = unraid.build({}, values)
    assert next(d for d in arr.disks if d.name == member).pool == expected
    capacities = dict(arr.capacities)
    assert member not in capacities or member == expected
    assert capacities[expected] == ((750, 1000) if expected in roots else (1500, 2000))


@pytest.mark.parametrize("kind,mount", [("Cache", ""), ("Cache", "/mnt/cache/child"),
                                      ("Data", "/mnt/cache"), ("Cache", "/mnt/other")])
def test_pool_member_fallback_ignores_unmounted_invalid_or_noncache_candidates(kind, mount):
    arr = unraid.build({}, {"cache": disk(kind, fsMountpoint=mount), "cache2": disk("Cache", fsMountpoint="")})
    assert next(d for d in arr.disks if d.name == "cache2").pool == "cache2"


def test_pool_member_suffix_must_contain_only_ascii_digits():
    arr = unraid.build({}, {"cache": disk("Cache", fsMountpoint="/mnt/cache"),
                            "cache2extra": disk("Cache", fsMountpoint=""),
                            "cache2_extra": disk("Cache", fsMountpoint="")})
    assert [d.pool for d in arr.disks] == ["cache", "cache2extra", "cache2_extra"]


def _renders(monkeypatch, section):
    from tests.test_image_widths import record_text

    records = record_text(monkeypatch)
    view.image(section)
    return (" ".join(view.text(section).description.split()), " ".join(str(view.rich(section).to_dict()).split()),
            " ".join(" ".join(value for _, value, _, _ in records).split()), records)


def _monitor_host(tmp_path):
    from tests.test_smart import ATA

    (tmp_path / "var.ini").write_text('mdState="STARTED"\n')
    (tmp_path / "disks.ini").write_text("".join(
        f'[{name}]\nstatus="DISK_OK"\ntype="{kind}"\nfsSize="1000"\nfsFree="250"\ncolor="green-on"\n{extra}'
        for name, kind, extra in (("disk1", "Data", ""), ("disk2", "Data", ""), ("disk3", "Data", ""),
                                  ("Fast", "Cache", 'fsMountpoint="/mnt/Fast"\n'))))
    (tmp_path / "smart").mkdir()
    for name in ("disk2", "Fast"):
        (tmp_path / "smart" / name).write_text(ATA)
    (tmp_path / "monitor.ini").write_text(
        '[smart]\ndisk1.199="9"\ndisk1.ack="true"\ndisk2.5="17"\ndisk2.187="1"\nFast.199="3"\n')
    return unraid.read(str(tmp_path))


def test_monitor_file_decides_every_render_and_survives_preview_replay(tmp_path, monkeypatch):
    import dataclasses
    import json

    from shazzzbot import previewdata

    arr = _monitor_host(tmp_path)
    assert [d.flags for d in arr.disks] == [[], ["realloc 17", "reported unc 1"], [], ["crc 3"]]
    assert [d.acked for d in arr.disks] == [True, False, False, False]
    replayed = previewdata._array(json.loads(json.dumps(dataclasses.asdict(arr))))
    assert replayed == arr
    for array in (arr, replayed):
        section = panel.array_section(array, ["disk3"])
        assert section.issues == [(panel.WARNING, "disk2 2 SMART warnings: realloc 17, reported unc 1"),
                                  (panel.WARNING, "Fast SMART warning: crc 3")]
        assert [r[1][-1] for r in section.parts[1].rows[1:]] == ["ok", "2 warnings", "-", "1 warning", "3 warnings"]
        assert next(p for p in section.parts if p.heading == "SMART").rows[0] == (panel.FINE, ("disk1", "ok"))
        assert section.parts[1].icons[1:3] == ["u:green-on", "u:yellow-on"]
        text, rich, image, _ = _renders(monkeypatch, section)
        for found in (text, rich, image):
            assert "realloc 17, reported unc 1" in found and "crc 3" in found and "realloc 1234567" not in found
            assert " ok" in found.rsplit("disk1", 1)[1].split("disk2")[0]
            assert "warning" not in found.rsplit("disk3", 1)[1].split("Fast")[0]
    old = dataclasses.asdict(arr)
    for d in old["disks"]:
        del d["flags"], d["acked"]
    assert all(d.flags is None and d.acked is False for d in previewdata._array(old).disks)


def test_unreadable_monitor_keeps_cache_warnings_even_when_the_helper_list_is_empty(tmp_path):
    arr = _monitor_host(tmp_path)
    (tmp_path / "monitor.ini").write_bytes(b"[smart\n")
    arr = unraid.read(str(tmp_path))
    assert all(d.flags is None for d in arr.disks)
    assert [r[1][-1] for r in panel.array_section(arr, []).parts[1].rows[1:4]] == ["-", "2 warnings", "-"]
    assert panel.array_section(arr, ["disk3"]).parts[1].rows[3][1][-1] == "1 warning"


def test_worst_case_monitor_flags_fit_all_render_limits_and_stay_visible(monkeypatch):
    from tests.test_colour_dots import columns

    flags = [f"attr {chr(97 + i) * 32} {'9' * 24}" for i in range(5)]
    name = "long_named_pool_for_containers"
    arr = unraid.build({"mdState": "STARTED"}, {name: disk("Cache")})
    arr.disks[0].flags = flags
    section = panel.array_section(arr)
    detail = ", ".join(flags[:3]) + " +2 more"
    assert section.issues == [(panel.WARNING, f"{name} 5 SMART warnings: {detail}")]
    text, rich, image, records = _renders(monkeypatch, section)
    assert all(detail in found for found in (text, rich, image))
    assert all(columns(line) <= panel.WIDTH + 3 for line in view.text(section).description.splitlines())
    assert all(box[2] <= size[0] - 24 * view.K for size, _, _, box in records)

    values = {f"disk{i}": disk(device=f"sd{i}") for i in range(1, 29)}
    values.update({name + str(i): disk("Cache", fsMountpoint="/mnt/p") for i in range(72)})
    arr = unraid.build({"mdState": "STARTED"}, values)
    for d in arr.disks:
        d.flags = flags
    section = panel.array_section(arr)
    assert len(arr.disks) == 100
    for line in view.text(section).description.splitlines():
        assert columns(line) <= panel.WIDTH + 3
    rich = view.rich(section)
    assert len(rich) <= 6000 and len(rich.fields) <= 25 and all(len(f.value) <= 1024 for f in rich.fields)
    with Image.open(io.BytesIO(view.image(section))) as image:
        assert image.width >= view.MIN_W and image.height <= 16384
    assert sum("SMART" in text for _, text in panel.alerts(Snapshot(), arr, [], panel.DEFAULT_THRESHOLDS)) == 100
