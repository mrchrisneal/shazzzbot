from unittest.mock import Mock

import pytest

from shazzzbot import charts, panel, view
from shazzzbot.glyphs import GREEN
from shazzzbot.panel import CRITICAL, FINE, WARNING, Part, Section
from tests.viewkit import ELL, section


def test_image_issue_wrapping_keeps_words_whole_and_bounds_unbroken_names(monkeypatch):
    monkeypatch.setattr(view, "W", 84)
    monkeypatch.setattr(view, "K", 1)
    font = Mock(getlength=len)
    part = Part([(WARNING, ("aa bb timeout cc",)), (CRITICAL, ("x" * 22,))])
    wrapped = view._wrap(part, font)
    assert wrapped.rows == [(WARNING, ("aa bb ",)), (panel.CONT, ("timeout cc",)),
                            (CRITICAL, ("x" * 10,)), (panel.CONT, ("x" * 10,)), (panel.CONT, ("xx",))]


def test_text_rich_and_image_share_one_section(monkeypatch):
    s = section()
    t = view.text(s)
    assert t.title == "Title" and t.footer.text == "foot" and t.timestamp is not None
    assert t.description.startswith("a note\n**Table**\n```") and ELL in t.description and "Only" not in t.description
    r = view.rich(s)
    assert r.description == f"a note\n\n{panel.SLOT[WARNING]} loose" and r.fields[0].name == "a_very_long_name_" * 4
    assert r.fields[0].value == f"{panel.CRIT} Size: 1G\n\u00a0"
    assert r.fields[1].name == "n0" and r.fields[1].value == "Size: -\n\u00a0"
    assert all(f.inline for f in r.fields)
    i = view.embed(s, "image")
    assert i.image.url == "attachment://k.png" and i.description == "a note" and not i.fields
    assert view.embed(s, "text").description == t.description and view.embed(s, "embed").fields
    drawn = []
    original = view.ImageDraw.ImageDraw.text
    def capture(draw, xy, text, **kwargs):
        drawn.append((xy, text, kwargs))
        return original(draw, xy, text, **kwargs)
    monkeypatch.setattr(view.ImageDraw.ImageDraw, "text", capture)
    assert view.image(s).startswith(b"\x89PNG")
    xy, _, style = next(row for row in drawn if row[1] == s.note)
    title = next(row for row in drawn if row[1] == s.title)
    heading = next(row for row in drawn if row[1] == "Table")
    assert title[0][1] < xy[1] < heading[0][1]
    assert style["fill"] == charts.DIM and style["font"].size < title[2]["font"].size


def test_rich_cuts_a_long_field():
    v = view.rich(section(200)).fields[0].value
    assert len(v) <= 1024 and v.endswith(" more")


def test_image_dot_can_mark_the_value():
    rows = [(WARNING, ("Stacks", "3 of 4 up")), (CRITICAL, ("gone", "-")), (FINE, ("Up", "1"))]
    for align in ("lr", "ll"):
        assert view.image(Section("d", "D", [Part(rows, align=align, on_value=True)])).startswith(b"\x89PNG")


def test_long_lines_keep_their_start_and_images_cap_rows():
    v = view.rich(Section("a", "A", [Part([(CRITICAL, ("x" * 2000,))], "Alerts", cut=None)])).fields[0].value
    assert "x" * 900 in v and v.endswith(ELL) and len(v) <= 1024
    big = Section("d", "D", [Part([(FINE, (str(i), "1")) for i in range(500)])])
    assert view._cap(big.parts[0]).rows[-1][1] == ("...and 461 more", "")
    assert view.image(big).startswith(b"\x89PNG")


def test_rich_rows_use_the_healthy_glyph_only_inside_its_render():
    with panel.healthy_glyph(True):
        assert view.rich(section()).fields[1].value == f"{GREEN} Size: -\n\u00a0"
    assert view.rich(section()).fields[1].value == "Size: -\n\u00a0"


def test_image_fits_right_aligned_columns_and_frames_the_crop():
    import io

    from PIL import Image

    from shazzzbot.charts import BG, PANEL
    rows = [(0, ("Service", "Local", "Public")), (0, ("A long service name to set width", "5ms", "103ms")),
            (2, ("Auth", "-", "refused"))]
    p = Part(rows, align="lrr", heads=True, marks=[(), (), (0, 0, 2)], icons=["", "run", "stop"])
    im = Image.open(io.BytesIO(view.image(Section("s", "S", [p], footer="", issues=())))).convert("RGB")
    w, h = im.size
    assert view.MIN_W <= w < view.W
    ink = [x for x in range(w) for y in range(60, h) if sum(im.getpixel((x, y))) > 300]  # text, not box edges
    assert w - 60 < max(ink) < w - 16  # the right-aligned column ends at the panel's padding
    assert im.getpixel((1, 1)) == BG and im.getpixel((12, h // 2)) == PANEL


def test_service_state_icons_draw_in_their_colours():
    import io

    from PIL import Image

    from shazzzbot.charts import GREEN, RED, YELLOW
    rows = [(0, ("Service", "Local"))] + [(0, (k, "1ms")) for k in ("run", "pause", "stop", "warn")]
    p = Part(rows, align="lr", heads=True, icons=["", "run", "pause", "stop", "warn"])
    im = Image.open(io.BytesIO(view.image(Section("s", "S", [p])))).convert("RGB")
    gutter = {im.getpixel((x, y)) for x in range(24, 24 + view.ICON_W) for y in range(im.size[1])}
    assert {GREEN, RED, YELLOW} <= gutter


def test_rich_grid_fields_keep_marks_qualifiers_and_mobile_spacing():
    rows = [(WARNING, ("CPU", "95%  (iowait 3%)")), (FINE, ("Empty", ""))]
    s = Section("s", "System", [Part(rows, grid=True, marks=[(CRITICAL, FINE)])])
    fields = view.rich(s).fields
    assert fields[0].name == "CPU" and fields[0].inline
    assert fields[0].value == f"95% {panel.CRIT}\n(iowait 3%)\n\u00a0"
    assert fields[1].value == "-\n\u00a0"
    fallback = view.rich(s._replace(parts=[s.parts[0]._replace(marks=())])).fields[0]
    assert fallback.value == f"95% {panel.WARN}\n(iowait 3%)\n\u00a0"


def test_rich_grid_dots_follow_values_except_alerts_and_tasks():
    rows = [(WARNING, ("Disk I/O", "R 1 MB/s  W 2 MB/s  (98% busiest)")),
            (CRITICAL, ("Alerts", "9 critical  11 warnings")),
            (WARNING, ("Tasks", "2 tasks running:  my_sync  Mover"))]
    marks = [(FINE, FINE, WARNING), (CRITICAL, WARNING), (FINE, WARNING, FINE)]
    s = Section("s", "System", [Part(rows, grid=True, marks=marks)])
    values = [f.value for f in view.rich(s).fields]
    assert values[0] == f"R 1 MB/s\nW 2 MB/s\n(98% busiest) {panel.WARN}\n\u00a0"
    assert values[1] == f"{panel.CRIT} 9 critical\n{panel.WARN} 11 warnings\n\u00a0"
    assert values[2] == f"2 tasks running:\n{panel.WARN} my\\_sync\nMover\n\u00a0"


def test_rich_grid_fallback_keeps_per_value_dots():
    rows = [(CRITICAL, ("Alerts", "9 critical  11 warnings"))] + [(FINE, (f"Row{i}", "x" * 300)) for i in range(30)]
    s = Section("s", "System", [Part(rows, "System", grid=True, marks=[(CRITICAL, WARNING)])])
    e = view.rich(s)
    text = (e.description or "") + "".join(f.value for f in e.fields)
    g = view.GAP2
    assert f"**Alerts:**{g}{panel.CRIT} 9 critical{g}{panel.WARN} 11 warnings" in text


def test_rich_escapes_markdown_in_data():
    s = Section("d", "Disks", [Part([(FINE, ("Disk",))], cut=None)], issues=[(CRITICAL, "disk2 DISK_INVALID")])
    e = view.rich(s)
    text = (e.description or "") + "".join(f.value for f in e.fields)
    assert "DISK\\_INVALID" in text
    assert view._md("[x](https://e.org) `a`") == "\\[x\\](https://e.org) \\`a\\`"


def test_multiline_issues_become_continuation_rows():
    s = Section("d", "Docker", [], issues=[(CRITICAL, "media degraded:\nkavita exited (1)\nphotoprism exited (137)")])
    rows = view.parts(s)[-1].rows
    assert rows == [(CRITICAL, ("media degraded:",)), (panel.CONT, ("kavita exited (1)",)),
                    (panel.CONT, ("photoprism exited (137)",))]
    assert "photoprism exited (137)" in (view.text(s).description or "")


def test_rich_table_grid_marks_values_and_skips_empty_cells():
    p = Part([(FINE, ("Disk", "Temp", "Free")), (WARNING, ("disk1", "31C", "72G")),
              (FINE, ("disk2", "", "-"))], heads=True, marks=[(), (FINE, FINE, CRITICAL)])
    fields = view.rich(Section("d", "Disks", [p])).fields
    assert fields[0].name == f"{panel.CRIT} disk1" and fields[0].inline
    assert fields[0].value == f"```ansi\nTemp: 31C\nFree: \x1b[1;31m72G\x1b[0m {panel.CRIT}\n```"
    assert fields[1].value == "Free: -\n\u00a0"


def test_rich_tables_reserve_space_for_issues_and_fall_back_as_a_whole():
    p = Part([(FINE, ("Disk", "Free"))] + [(FINE, (f"disk{i}", "72G")) for i in range(25)],
             "Disks", heads=True)
    e = view.rich(Section("d", "D", [p], issues=[(WARNING, "disk issue")]))
    assert [f.name for f in e.fields] == ["Disks", "Issues & Alerts"]
    assert not any(f.inline for f in e.fields)
    assert "**disk0**" in e.fields[0].value
    e = view.rich(Section("d", "D", [p._replace(rows=p.rows[:-1])], issues=[(WARNING, "disk issue")]))
    assert len(e.fields) == 25 and e.fields[0].inline and e.fields[-1].name == "Issues & Alerts"


def test_rich_limits_values_names_descriptions_and_total_size():
    p = Part([(FINE, ("x" * 300, "v" * 2000)) for _ in range(6)], "Grid", grid=True)
    e = view.rich(Section("s", "T", [p], note="n" * 3000))
    assert len(e) <= 6000 and not e.fields[0].inline
    assert len(e.description) <= 4096 and len(e.fields[0].value) <= 1024
    e = view.rich(Section("s", "T", [p._replace(rows=p.rows[:1])]))
    assert len(e.fields[0].name) == 256 and len(e.fields[0].value) <= 1024
    assert e.fields[0].value.endswith("\n\u00a0")
    parts = [Part([(FINE, ("v" * 2000,))], "n" * 300) for _ in range(30)]
    e = view.rich(Section("s", "t" * 1000, parts, "d" * 10000, "f" * 3000))
    assert len(e.fields) == 25 and len(e) <= 6000
    assert len(e.title) == 256 and len(e.footer.text) == 2048
    assert all(len(f.name) <= 256 and len(f.value) <= 1024 for f in e.fields)


def test_rich_table_without_values_uses_flat_fallback():
    p = Part([(FINE, ("Disk",)), (WARNING, ("disk1",))], heads=True)
    e = view.rich(Section("d", "D", [p]))
    assert not e.fields and "disk1" in e.description


def test_disk_read_errors_do_not_mark_healthy_temperature_critical():
    from shazzzbot import unraid

    disk = unraid.Disk("disk1", "Data", "sdb", "DISK_OK", 31, 100, 50, 12, True)
    array = unraid.Array("tower", "7", "STARTED", False,
                         unraid.Parity("", False, False, 0, 0, 0, 0, 0, 0), [disk])
    embed = view.rich(panel.array_section(array))
    field = next(f for f in embed.fields if f.name.endswith("disk1"))
    assert field.value.startswith("```ansi\nTemp:   31C\n") and "Errors: \x1b[1;31m12" in field.value
    assert "disk1 12 read/write errors" in embed.fields[-1].value


def test_image_draws_placeholder_cells_at_half_strength():
    import io

    from PIL import Image

    from shazzzbot.charts import PANEL, TEXT
    assert view.FAINT == tuple((t + b) // 2 for t, b in zip(TEXT, PANEL))
    rows = [(FINE, ("Service", "Local")), (FINE, ("Kavita", "N/A"))]
    im = Image.open(io.BytesIO(view.image(Section("s", "S", [Part(rows, align="lr", heads=True)])))).convert("RGB")
    assert view.FAINT in {im.getpixel((x, y)) for x in range(im.size[0]) for y in range(im.size[1])}


def test_stacks_render_with_a_leading_status_icon():
    from shazzzbot.docker import Container

    cs = [Container("1", "a", "running", "Up", "apps_stack"), Container("2", "b", "exited", "Exited (1)", "apps_stack")]
    field = [f for f in view.rich(panel.docker_section(cs, None)).fields if f.name == "Stacks"][-1]
    assert field.value.startswith(f"{panel.CRIT} **apps\\_stack:** Up: ")
    assert "`" not in field.value and "\x1b" not in field.value
    assert field.value.split("Up: ")[1].split()[0] == "1/2"


def test_stack_draws_coloured_note_spans():
    import io

    from PIL import Image as I

    from shazzzbot import charts
    png = view.image(Section("d", "D", [Part([(FINE, ("x",))])]))
    out = I.open(io.BytesIO(view.stack([png], [("repo v1", charts.DIM), (" (update available)", charts.GREEN)])))
    assert any(px[:3] == charts.GREEN for px in out.crop((0, out.height - 30, out.width, out.height)).getdata())


def test_rich_table_hides_not_applicable_checks():
    p = Part([(FINE, ("Service", "Status", "Local", "VPN")), (FINE, ("Kavita", "ok", "3ms", "N/A"))], heads=True)
    assert "N/A" not in view.rich(Section("s", "S", [p])).fields[0].value


def test_renamed_apps_are_italic_not_starred():
    from shazzzbot.host import Snapshot
    v = view.rich(panel.apps_section(Snapshot(top_cpu=[("*Docker shims", 0.3)]))).fields[0].value
    assert "**_Docker shims:_**" in v and "*D" not in v


def test_rich_heading_after_another_part_starts_its_own_row():
    first = Part([(FINE, ("CPU", "5%"))], grid=True)
    second = Part([(FINE, ("Disk", "Free")), (FINE, ("disk1", "72G"))], "Disks", heads=True)
    names = [f.name for f in view.rich(Section("s", "S", [first, second])).fields]
    assert names[names.index("Disks") + 1] == "disk1"


def test_wide_tables_widen_the_image_instead_of_cutting_names():
    import io

    from PIL import Image

    heads = ("Disk", "Temp", "Used", "Free", "Read", "Write", "Busy", "Errors", "SMART")
    row = ("cache2", "38C", "63%", "170.9GB", "132KB/s", "671KB/s", "2%", "0", "3 warnings")
    p = Part([(FINE, heads), (FINE, row)], align="l" + "r" * 8, heads=True)
    s = Section("d", "D", [p])
    w = Image.open(io.BytesIO(view.image(s))).size[0]
    assert view.W < w
    x0, widths, gap = view._layout(p, view._fonts()[2].font_variant(size=view._fonts()[2].size * view.K))
    assert x0 + sum(widths) + gap * 8 + 24 <= w
    huge = p._replace(rows=[p.rows[0], (FINE, ("x" * 200, *row[1:]))])
    huge_width = Image.open(io.BytesIO(view.image(s._replace(parts=[huge])))).size[0]
    assert huge_width > w and huge_width > 1000


def test_issues_put_errors_first_and_summarise_the_rest():
    def body(issues):
        return view.rich(Section("s", "S", [Part([(FINE, ("CPU", "5%"))], grid=True)], issues=issues)).fields[-1].value
    v = body([(WARNING, f"w{i}") for i in range(9)] + [(CRITICAL, "e1"), (CRITICAL, "e2")])
    assert v.splitlines()[:3] == [f"{panel.CRIT} e1", f"{panel.CRIT} e2", f"{panel.WARN} w0"]
    assert v.splitlines()[-1] == "+ _3 additional warnings not visible_"
    v = body([(CRITICAL, f"e{i}") for i in range(8)] + [(WARNING, "w"), (CRITICAL, "e8")])
    assert v.splitlines()[-1] == "+ _1 additional warning and 1 error not visible_"
    v = body([(CRITICAL, f"e{i}") for i in range(10)])
    assert v.splitlines()[-1] == "+ _2 additional errors not visible_"
    s = Section("s", "S", [Part([(FINE, ("CPU", "5%"))], grid=True)], issues=[(WARNING, f"w{i}") for i in range(10)])
    assert "+ 2 additional warnings not visible" in view.text(s).description
    assert view.image(s).startswith(b"\x89PNG") and len(body([(WARNING, "w")] * 8).splitlines()) == 8


def test_text_grid_marks_colour_value_pieces_not_labels():
    p = Part([(CRITICAL, ("Alerts", "2 critical  1 warning")), (FINE, ("OS", "Unraid"))], cut=None, grid=True,
             marks=[(CRITICAL, WARNING)])
    d = view.text(Section("s", "S", [p])).description
    assert "Alerts  \x1b[1;31m2 critical\x1b[0m  \x1b[1;33m1 warning\x1b[0m" in d and "OS      Unraid" in d


@pytest.mark.parametrize("icon", ["unknown", "../github", "/tmp/github"])
@pytest.mark.parametrize("note", ["", "repo"])
def test_stack_rejects_unknown_icons_before_opening_any_image(monkeypatch, icon, note):
    png = view.image(Section("d", "D", [Part([(FINE, ("x",))])]))
    opened = Mock()
    monkeypatch.setattr(view.Image, "open", opened)
    with pytest.raises(KeyError) as error:
        view.stack([png], note, icon=icon)
    assert error.value.args == (icon,)
    opened.assert_not_called()


def test_stack_leads_the_note_with_a_tinted_icon():
    import io

    from PIL import Image as I

    from shazzzbot import charts
    png = view.image(Section("d", "D", [Part([(FINE, ("x" * 60,))])]))
    plain = I.open(io.BytesIO(view.stack([png], [("repo v1", charts.DIM)]))).convert("RGB")
    marked = I.open(io.BytesIO(view.stack([png], [("repo v1", charts.DIM)], icon="github"))).convert("RGB")
    strip = (0, plain.height - 30, plain.width, plain.height)
    assert list(marked.crop(strip).getdata()) != list(plain.crop(strip).getdata())
    assert sum(px == charts.DIM for px in marked.crop(strip).getdata()) > sum(
        px == charts.DIM for px in plain.crop(strip).getdata())


def test_stack_shrinks_a_long_note_to_fit_inside_the_padding():
    import io

    from PIL import Image as I

    from shazzzbot import charts
    png = view.image(Section("d", "D", [Part([(FINE, ("x",))])]))
    out = I.open(io.BytesIO(view.stack([png], [("r" * 120, charts.DIM)], icon="github"))).convert("RGB")
    ink = [x for x in range(out.width) for y in range(out.height - 30, out.height) if sum(out.getpixel((x, y))) > 200]
    assert min(ink) >= view.FOOT_PAD - 2 and out.width - 1 - max(ink) >= view.FOOT_PAD - 2


def test_text_stacks_show_all_four_status_icons():
    from shazzzbot.glyphs import PLAY, STOP
    from tests.test_docker import stack_cases

    text = view.text(panel.docker_section(stack_cases(), None)).description
    assert f"\x1b[32m{PLAY}\x1b[0m  healthy" in text
    assert any("warning" in line and line.startswith(panel.WARN + " ") for line in text.splitlines())
    assert any("critical" in line and line.startswith(panel.CRIT + " ") for line in text.splitlines())
    assert f"{STOP}  off" in text and f"\x1b[30m{STOP}" not in text


def test_rich_stacks_show_all_four_status_icons():
    from shazzzbot.glyphs import PLAY, STOP
    from tests.test_docker import stack_cases

    fields = view.rich(panel.docker_section(stack_cases(), None)).fields
    matching = [field for field in fields if field.name == "Stacks"]
    assert len(matching) == 2
    summary, stacks = matching
    assert summary.inline and not stacks.inline
    assert summary.value == f"1 of 4 stacks up {panel.CRIT}\n\u00a0"
    text = stacks.value
    assert "`" not in text and "\x1b" not in text
    assert f"{PLAY} **healthy:**" in text
    assert f"{panel.WARN} **warning:**" in text
    assert f"{panel.CRIT} **critical:**" in text
    assert f"{STOP} **off:**" in text


@pytest.mark.parametrize("heads", [False, True])
def test_rich_blocks_without_icons_are_plain_and_keep_every_value(heads):
    rows = [(WARNING, ("legacy", "1/2"))]
    if heads:
        rows.insert(0, (FINE, ("Stack", "Up")))
    part = Part(rows, heading="Stacks", heads=heads, block=True)
    rich = view.rich(Section("s", "S", [part]))
    assert rich.fields[0].name == "Stacks"
    assert rich.fields[0].value.startswith(f"{panel.WARN} **legacy:** ")
    assert "1/2" in rich.fields[0].value and "`" not in rich.fields[0].value


def test_image_stacks_show_all_four_status_icons_and_muted_stop():
    import io
    from unittest.mock import patch

    from PIL import Image

    from shazzzbot.charts import DIM, GREEN, RED, YELLOW
    from tests.test_docker import stack_cases

    with patch.object(view, "_icon", wraps=view._icon) as icons:
        png = view.image(panel.docker_section(stack_cases(), None))
    assert [(call.args[1], call.kwargs["muted"]) for call in icons.call_args_list] == [
        ("dot2", False), ("dot1", False), ("run", False), ("stop", True)]
    image = Image.open(io.BytesIO(png)).convert("RGB")
    gutter = {image.getpixel((x, y)) for x in range(24, 24 + view.ICON_W) for y in range(image.height)}
    assert {GREEN, YELLOW, RED, DIM} <= gutter


def test_a_green_render_waiting_in_a_worker_thread_never_reaches_a_concurrent_render():
    import asyncio
    import threading

    started, release = threading.Event(), threading.Event()

    def worker():
        started.set()
        assert release.wait(5)
        return view.rich(section()).fields[1].value

    async def green():
        with panel.healthy_glyph(True):
            return await asyncio.to_thread(worker)

    async def go():
        task = asyncio.create_task(green())
        assert await asyncio.to_thread(started.wait, 5)
        assert view.rich(section()).fields[1].value == "Size: -\n\u00a0"
        release.set()
        assert await task == f"{GREEN} Size: -\n\u00a0"

    asyncio.run(go())
