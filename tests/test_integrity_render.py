import io
import re
from unittest.mock import patch

import pytest
from PIL import Image, ImageDraw

from shazzzbot import jobs, panel, view
from shazzzbot.unraid import Array, Parity
from tests.test_jobs import NOW, TZ, Frozen


def record(name="disk1", percent=20, eta=3723, state="running"):
    return {"disk": name, "state": state, "percent": percent, "eta": eta}


def section(monkeypatch, progress, *, data=None, procs=frozenset()):
    monkeypatch.setattr(jobs, "datetime", Frozen)
    return jobs.tasks_section(data or {"generated": NOW.timestamp()}, None, TZ, [], {},
                              procs=procs, integrity=progress)


def test_overall_progress_eta_and_completed_names_use_only_verified_integrity_data(monkeypatch):
    progress = {"complete": True, "disks": [record(), record("disk2", 100, None, "done")]}
    sec = section(monkeypatch, progress)
    lines = [cells[0] for part in sec.parts[2:-1] for _, cells in part.rows]
    assert lines == ["60.0% - 1/2 disks done", "ETA 1h02m", "disk1 20.0%", "ETA 1h02m", "disk2 done"]
    assert sec.parts[1].rows[0][1] == ("", "File integrity check") and not sec.issues
    assert sec.parts[1].colours == [(panel.WARNING, panel.WARNING)]
    for renderer in (view.text, view.rich):
        shown = str(renderer(sec).to_dict())
        assert "60.0%" in shown and "1/2 disks done" in shown and "disk2 done" in shown


def test_partial_progress_and_missing_eta_never_claim_an_overall_estimate(monkeypatch):
    disks = [record(), record("disk2", 10, None)]
    sec = section(monkeypatch, {"complete": False, "disks": disks})
    lines = [cells[0] for part in sec.parts[2:-1] for _, cells in part.rows]
    assert lines == ["Partial data - per-disk progress only", "disk1 20.0%", "ETA 1h02m", "disk2 10.0%", "ETA -"]
    sec = section(monkeypatch, {"complete": True, "disks": disks})
    assert sec.parts[2].rows[:2] == [(0, ("15.0% - 0/2 disks done",)), (panel.CONT, ("ETA -",))]


def test_unavailable_or_stale_progress_never_decorates_a_same_named_user_script(monkeypatch):
    data = {"generated": NOW.timestamp(), "running": {"File integrity check": NOW.timestamp() - 120}}
    for progress in (None, {"complete": True, "disks": []}):
        sec = section(monkeypatch, progress, data=data)
        assert len(sec.parts) == 3 and sec.parts[1].rows[0][1] == ("2m", "File integrity check")
    data["generated"] -= jobs.STALE + 1
    sec = section(monkeypatch, {"complete": True, "disks": [record()]}, data=data)
    assert len(sec.parts) == 3 and sec.parts[1].rows[0][1] == ("idle",)


def test_continuation_parts_never_separate_a_disk_from_its_eta():
    progress = {"complete": False, "disks": [record(f"disk{i}") for i in range(1, 41)]}
    parts = jobs._integrity_parts(progress)
    assert len(parts) > 1 and all(len(part.rows) <= 10 and part.rows[0][0] == panel.FINE for part in parts)
    for part in parts:
        for index, (level, cells) in enumerate(part.rows):
            if cells[0].startswith("ETA "):
                assert level == panel.CONT and part.rows[index - 1][1][0].startswith("disk")


def test_helper_verified_task_keeps_the_last_duration_colour_rule(monkeypatch):
    from shazzzbot.taskstyle import Settings

    monkeypatch.setattr(jobs, "datetime", Frozen)
    sec = jobs.tasks_section({"generated": NOW.timestamp()}, None, TZ, [], {},
                             integrity={"complete": True, "disks": [record()]},
                             last={"File integrity check": 3900}, style=Settings(heavy_kinds=()))
    assert sec.parts[1].colours[0] == (panel.WARNING, panel.WARNING)
    assert sec.parts[1].rows[1][1] == ("", "Last took 1h05m")
    assert not sec.issues


def test_integrity_task_can_be_neutral_when_both_colour_rules_are_disabled(monkeypatch):
    from shazzzbot.taskstyle import Settings

    monkeypatch.setattr(jobs, "datetime", Frozen)
    sec = jobs.tasks_section({"generated": NOW.timestamp()}, None, TZ, [], {},
                             integrity={"complete": True, "disks": [record()]}, style=Settings(0, ()))
    assert sec.parts[1].rows[0][1] == ("", "File integrity check")
    assert sec.parts[1].colours[0] == (panel.FINE, panel.FINE)


@pytest.mark.parametrize("finished", [30, 39])
def test_long_finished_names_survive_parity_other_tasks_and_duration_notes_in_all_views(monkeypatch, finished):
    monkeypatch.setattr(jobs, "datetime", Frozen)
    names = [f"cache{'_' * 27}{i:03d}" for i in range(finished)]
    progress = {"complete": True, "disks": [record("disk99", 99.9, 35999999),
                 *[record(name, 100, None, "done") for name in names]]}
    data = {"generated": NOW.timestamp(),
            "running": {"B" * 28 + f"{i:02d}": NOW.timestamp() - 120 for i in range(20)},
            "jobs": [{"name": "J" * 28 + f"{i:02d}", "cron": "0 0 * * *"} for i in range(20)]}
    parity = Parity("check P", True, False, 35, 0, int(NOW.timestamp()) - 7200, 0, 0, 0)
    array = Array("example", "7.3.4", "STARTED", False, parity)
    sec = jobs.tasks_section(data, array, TZ, [], {}, procs=frozenset({"bunker"}), integrity=progress,
                             last={"File integrity check": 3900, "Parity check": 7200})
    text = view.text(sec).description
    rich = view.rich(sec)
    prose = "\n".join(field.value for field in rich.fields).replace("\\_", "_")
    assert len(text) <= 4096 and len(rich) <= 6000 and len(rich.fields) <= 25
    assert all(len(field.value) <= 1024 for field in rich.fields)
    plain = re.sub(r"\x1b\[[0-9;]*m", "", text)
    assert all(len(line) <= panel.WIDTH + 3 for line in plain.splitlines() if not line.startswith("**"))
    for value in (text, prose):
        assert all(name in value for name in names)
        assert f"{finished}/{finished + 1} disks done" in value and "Last took" in value and "Parity check" in value
    drawn = []
    original = ImageDraw.ImageDraw.text
    def draw(self, xy, value, *args, **kwargs):
        drawn.append(str(value))
        if str(value).startswith("cache"):
            box = self.textbbox(xy, value, font=kwargs["font"], anchor=kwargs.get("anchor"))
            assert 0 <= box[0] <= box[2] <= self._image.width
            assert 0 <= box[1] <= box[3] <= self._image.height
        return original(self, xy, value, *args, **kwargs)
    with patch.object(ImageDraw.ImageDraw, "text", draw):
        png = view.image(sec)
    image = Image.open(io.BytesIO(png))
    assert image.height > 1000 and all(name in "".join(drawn) for name in names)
    assert not sec.issues
