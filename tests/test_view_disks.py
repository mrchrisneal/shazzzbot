import pytest
from PIL import Image

from shazzzbot import charts, panel, view
from shazzzbot.panel import CRITICAL, FINE, WARNING, Part, Section


@pytest.mark.parametrize("colour", ["green", "yellow", "red", "blue"])
@pytest.mark.parametrize("state", ["on", "blink", "off"])
def test_unraid_disk_icons_have_exact_colour_and_shape_in_all_views(colour, state):
    from PIL import ImageDraw

    from shazzzbot import glyphs, unraid

    a = unraid.build({}, {"disk1": {"color": f"{colour}-{state}", "temp": "40", "device": "sdb"}})
    section = panel.array_section(a)
    lead = glyphs.UNRAID[colour]
    line = next(line for line in view.text(section).description.splitlines() if "disk1" in line)
    assert line.startswith(lead + " ") and line.count(lead) == 1
    field = next(field for field in view.rich(section).fields if "disk1" in field.name)
    assert field.name == lead + " disk1"
    assert not any(dot in field.value for dot in glyphs.UNRAID.values())
    canvas = Image.new("RGB", (32 * view.K, 32 * view.K), charts.PANEL)
    view._icon(ImageDraw.Draw(canvas), f"u:{colour}-{state}", 16, 16)
    ink = {"green": charts.GREEN, "yellow": charts.YELLOW, "red": charts.RED, "blue": charts.BLUE}[colour]
    assert canvas.getpixel((16 * view.K, 10 * view.K)) == ink
    assert canvas.getpixel((16 * view.K, 16 * view.K)) == (ink if state == "on" else charts.PANEL)
    assert view.image(section).startswith(b"\x89PNG")


@pytest.mark.parametrize("temp,lead,icon", [(45, panel.WARN, "u:yellow-on"), (55, panel.CRIT, "u:red-on")])
def test_hot_disk_uses_one_temperature_marker_in_each_render(monkeypatch, temp, lead, icon):
    from shazzzbot import unraid

    a = unraid.build({}, {"disk1": {"color": "blue-off", "temp": str(temp), "device": "sdb"}})
    section = panel.array_section(a)
    line = next(line for line in view.text(section).description.splitlines() if "disk1" in line)
    assert line.startswith(lead + " ") and line.count(lead) == 1
    field = next(field for field in view.rich(section).fields if "disk1" in field.name)
    assert field.name == lead + " disk1" and lead not in field.value
    icons = []
    original = view._icon

    def record(draw, kind, *args, **kwargs):
        icons.append(kind)
        return original(draw, kind, *args, **kwargs)

    monkeypatch.setattr(view, "_icon", record)
    assert view.image(section).startswith(b"\x89PNG")
    assert icons.count(icon) == 1 and "u:blue-off" not in icons


def test_unraid_marker_is_not_repeated_on_wrapped_lines():
    from shazzzbot import glyphs

    part = Part([(WARNING, ("disk1 " + "detail " * 30,))], cut=None, icons=["u:blue-off"], disk_icons=True)
    section = Section("disks", "Disks", [part])
    rows, leads = view._text_rows(part, view._lines(part, True), True)
    assert len(rows) > 2 and leads == [glyphs.BLUE, *([""] * (len(rows) - 1))]
    lines = view.text(section).description.splitlines()[1:-1]
    assert lines[0].startswith(glyphs.BLUE + " ")
    assert all(line.startswith("   ") and not any(d in line for d in glyphs.UNRAID.values()) for line in lines[1:])
    assert all(len(view._plain(line)) <= panel.WIDTH + 3 for line in lines)


def test_unraid_lead_overrides_the_marker_of_a_single_value_inline_field():
    from shazzzbot import glyphs

    part = Part([(FINE, ("Disk", "Temp")), (CRITICAL, ("disk1", "40C"))], heads=True,
                icons=["", "u:green-on"], disk_icons=True)
    field, = view.rich(Section("disks", "Disks", [part])).fields
    assert field.name == glyphs.GREEN + " disk1" and field.value == "Temp: 40C\n\u00a0"


def test_capped_icon_metadata_never_labels_the_summary_as_a_disk(monkeypatch):
    part = Part([(FINE, (f"disk{i}", "40C")) for i in range(50)], icons=["u:green-on"] * 50,
                marks=[(WARNING,)] * 50, colours=[(CRITICAL,)] * 50, disk_icons=True)
    capped = view._cap(part)
    assert len(capped.icons) == len(capped.marks) == len(capped.colours) == len(capped.rows) == view.MAX_ROWS
    assert capped.icons[-1] == "" and capped.marks[-1] == capped.colours[-1] == ()
    icons = []
    original = view._icon

    def record(draw, kind, *args, **kwargs):
        icons.append(kind)
        return original(draw, kind, *args, **kwargs)

    monkeypatch.setattr(view, "_icon", record)
    assert view.image(Section("disks", "Disks", [part])).startswith(b"\x89PNG")
    assert icons.count("u:green-on") == view.MAX_ROWS - 1


def test_unknown_disk_icon_uses_its_row_level_in_the_image(monkeypatch):
    from shazzzbot import unraid

    section = panel.array_section(unraid.build({}, {"disk1": {"color": "purple-on", "numErrors": "1"}}))
    icons = []
    original = view._icon

    def record(draw, kind, *args, **kwargs):
        icons.append(kind)
        return original(draw, kind, *args, **kwargs)

    monkeypatch.setattr(view, "_icon", record)
    assert view.image(section).startswith(b"\x89PNG")
    assert "dot2" in icons and "u:purple-on" not in icons


def test_rich_disk_fallback_keeps_one_unraid_marker_per_row():
    from shazzzbot import glyphs

    part = Part([(FINE, ("Disk", "Temp")), *[(CRITICAL, (f"disk{i}", "40C")) for i in range(30)]],
                heads=True, icons=["", *(["u:blue-off"] * 30)], disk_icons=True)
    embed = view.rich(Section("disks", "Disks", [part]))
    shown = embed.description or "\n".join(field.value for field in embed.fields)
    assert len(embed.fields) <= 25 and len(embed) <= 6000
    assert glyphs.CRIT not in shown
    assert all(f"{glyphs.BLUE} **disk{i}**" in shown for i in range(30))


def test_standalone_docker_rows_keep_the_state_icon_indent_when_icons_are_empty():
    from shazzzbot.docker import Container

    section = panel.docker_section([Container("a", "web", "running", "Up")], None)
    part = next(part for part in section.parts if part.heading == "Stacks")
    assert part.icons == ["", ""] and not part.disk_icons
    lines = view._lines(part, False)
    assert all(line.startswith(" " * panel.ICON_TEXT_WIDTH) for _, line in lines)
    text = view.text(section).description
    assert next(line for line in text.splitlines() if "(no stack)" in line).startswith(" " * panel.ICON_TEXT_WIDTH)
    wrapped = part._replace(rows=[part.rows[0], (FINE, ("(no stack)", "detail " * 20))])
    rows, leads = view._text_rows(wrapped, view._lines(wrapped, False), False)
    assert len(rows) > len(wrapped.rows) and not any(leads)
    assert all(line.startswith(" " * panel.ICON_TEXT_WIDTH) for _, line in rows)
