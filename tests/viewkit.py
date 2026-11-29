import io

import pytest
from PIL import Image

from shazzzbot import charts, panel
from shazzzbot.panel import CRITICAL, FINE, WARNING, Part, Section

ELL = chr(0x2026)

def section(n: int = 3) -> Section:
    rows = [(FINE, ("Name", "Size")), (CRITICAL, ("a_very_long_name_" * 4, "1G"))] + [
        (FINE, (f"n{i}", "-")) for i in range(n)]
    return Section("k", "Title", [Part(rows, "Table", "lr", heads=True), Part([(WARNING, ("loose",))], cut=None),
                                  Part([(FINE, ("Only", "head"))], heads=True)], "a note", "foot", stamp=True)

def app_trends():
    from shazzzbot.apphistory import AppHistory
    from shazzzbot.host import Snapshot

    history = AppHistory(60)
    for t, value in ((0, 0), (120, 20), (300, 5)):
        snapshot = Snapshot(top_cpu=[("known", value)], top_ram=[("known", value * 10)])
        if t == 300:
            snapshot.top_cpu.append(("new", 1))
            snapshot.top_ram.append(("new", 16))
        history.add(snapshot, 300, t)
    return panel.apps_section(snapshot, history, 300, now=300)

@pytest.fixture
def tiny_png():
    buffer = io.BytesIO()
    Image.new("RGB", (12, 8), charts.BG).save(buffer, "PNG")
    return buffer.getvalue()

def sized_header(png, width, height):
    import struct
    import zlib

    data = bytearray(png)
    data[16:24] = struct.pack(">II", width, height)
    data[29:33] = struct.pack(">I", zlib.crc32(data[12:29]))
    return bytes(data)
