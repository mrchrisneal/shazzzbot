import asyncio
import io
import json
import logging
import math
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from shazzzbot import charts, panel, sysimage, view
from shazzzbot import commands as C
from shazzzbot import maintenance as M
from shazzzbot.docker import Container
from tests.botkit import OPER, PERMS, STRANGER, VIEW_ROLE, VIEWER, cmd_bot, ctx, make_bot

ADMIN = 7
NOW = 1_800_000_000.0


def test_change_itself_rejects_a_caller_without_admin_authority(tmp_path, caplog):
    bot, commands = admin_bot(tmp_path)
    caller = ctx(STRANGER)
    caller.command = commands["maintenance on"]
    with caplog.at_level(logging.INFO):
        assert not asyncio.run(M.change(bot, caller, M.Mode("work", None, ADMIN), "start work"))
    assert "maintenance change refused: permission changed" in caplog.text
    bot.audit.assert_not_awaited()
    assert bot.maintenance is None


def admin_bot(tmp_path):
    b, cmds = cmd_bot(tmp_path)
    b.cfg.perms = {**PERMS, "admin": {"users": [ADMIN]}}
    return b, cmds


def on(b, cmds, reason="disk swap", hours=0, who=ADMIN):
    c = ctx(who)
    asyncio.run(cmds["maintenance on"].callback(c, reason, hours))
    return c


def test_maintenance_on_options_keep_required_reason_and_optional_hours(tmp_path):
    _, commands = admin_bot(tmp_path)
    reason, hours = commands["maintenance on"].options
    assert reason.name == "reason" and reason.required and reason.description == "Why"
    assert reason.input_type.name == "string" and reason.max_length == M.REASON
    assert hours.name == "hours" and not hours.required and hours.default == 0
    assert hours.description == "Hours until it ends; 0 keeps it on until turned off"
    assert hours.input_type.name == "integer" and hours.min_value == 0 and hours.max_value == M.MAX_HOURS


# --- state ---

def test_dump_restore_round_trip():
    mode = M.Mode("disk swap", NOW + 3600, ADMIN)
    assert M.restore(M.dump(mode), NOW) == mode
    assert M.restore(M.dump(M.Mode("x", None, ADMIN)), NOW) == M.Mode("x", None, ADMIN)
    assert M.dump(None) is None and M.restore(None, NOW) is None


@pytest.mark.parametrize("raw", [
    {}, [], "on", {"reason": "", "until": None, "by": 1}, {"reason": "x" * 101, "until": None, "by": 1},
    {"reason": "a\nb", "until": None, "by": 1}, {"reason": " x", "until": None, "by": 1},
    {"reason": "x", "until": None, "by": 0}, {"reason": "x", "until": None, "by": True},
    {"reason": "x", "until": None, "by": 1.0}, {"reason": "x", "until": True, "by": 1},
    {"reason": "x", "until": math.inf, "by": 1}, {"reason": "x", "until": math.nan, "by": 1},
    {"reason": "x", "until": NOW + 170 * 3600, "by": 1}, {"reason": "x", "until": -10**20, "by": 1},
    {"reason": "x", "until": "soon", "by": 1}, M.UNREADABLE_STATE])
def test_restore_fails_closed(raw, caplog):
    with caplog.at_level(logging.ERROR, logger="shazzzbot.maintenance"):
        mode = M.restore(raw, NOW)
    assert mode == M.Mode(M.UNREADABLE, None, 0) and M.active(mode, NOW)
    assert "unreadable" in caplog.text


def test_active_and_clean():
    assert not M.active(None, NOW)
    assert M.active(M.Mode("x", NOW + 1, 1), NOW) and not M.active(M.Mode("x", NOW, 1), NOW)
    assert M.clean("  a\n\tb\x00c  " + "z" * 200) == "a b c " + "z" * 94
    assert M.clean("**bold** " + "`" * 3 + "fence `x`") == "bold " + "'" * 3 + "fence 'x'"


def test_ends_formats_local_time():
    from zoneinfo import ZoneInfo
    assert M.ends(M.Mode("x", None, 1), None) == "until turned off"
    assert M.ends(M.Mode("x", NOW, 1), ZoneInfo("UTC")) == "until Fri 8:00 AM UTC"


def test_state_survives_restart_and_broken_state_locks(tmp_path):
    b = make_bot(tmp_path)
    assert b.maintenance is None
    b.maintenance = M.Mode("disk swap", None, ADMIN)
    b._save_state()
    assert json.loads((tmp_path / "data" / "state.json").read_text())["maintenance"]["reason"] == "disk swap"
    assert make_bot(tmp_path).maintenance == M.Mode("disk swap", None, ADMIN)
    (tmp_path / "data" / "state.json").write_text("{broken")
    assert make_bot(tmp_path).maintenance == M.Mode(M.UNREADABLE, None, 0)
    (tmp_path / "data" / "state.json").unlink()
    (tmp_path / "data" / "state.json").mkdir()
    assert make_bot(tmp_path).maintenance == M.Mode(M.UNREADABLE, None, 0)


# --- commands ---

def test_on_off_and_replace(tmp_path):
    b, cmds = admin_bot(tmp_path)
    c = on(b, cmds, "disk  swap\n", 2)
    assert b.maintenance.reason == "disk swap" and b.maintenance.by == ADMIN
    assert 7100 < b.maintenance.until - time.time() <= 7200
    assert c.respond.await_args.args[0].startswith("Maintenance mode is on, until ")
    assert b.audit.await_args.args[1].startswith("requested: turned maintenance mode on, until ")
    assert json.loads((tmp_path / "data" / "state.json").read_text())["maintenance"]["reason"] == "disk swap"
    on(b, cmds, "longer", 0)
    assert b.maintenance == M.Mode("longer", None, ADMIN)
    c = ctx(ADMIN)
    asyncio.run(cmds["maintenance off"].callback(c))
    assert b.maintenance is None
    c.respond.assert_awaited_once_with("Maintenance mode is off.", ephemeral=True)
    assert "maintenance" not in json.loads((tmp_path / "data" / "state.json").read_text())
    c = ctx(ADMIN)
    asyncio.run(cmds["maintenance off"].callback(c))
    c.respond.assert_awaited_once_with("Maintenance mode is already off.", ephemeral=True)


def test_on_rejects_bad_input_and_non_admins(tmp_path):
    b, cmds = admin_bot(tmp_path)
    for reason, hours in (("\n\t", 0), ("x", -1), ("x", 169)):
        c = on(b, cmds, reason, hours)
        c.respond.assert_awaited_once_with("Give a reason and 0 to 168 hours.", ephemeral=True)
    for who in (OPER, VIEWER, STRANGER):
        on(b, cmds, who=who).respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
    assert b.maintenance is None
    b.audit.assert_not_awaited()


def test_audit_failure_changes_nothing(tmp_path):
    b, cmds = admin_bot(tmp_path)
    b.audit = AsyncMock(return_value=False)
    on(b, cmds).respond.assert_awaited_once_with(C.NO_AUDIT, ephemeral=True)
    assert b.maintenance is None
    b.maintenance = M.Mode("x", None, ADMIN)
    asyncio.run(cmds["maintenance off"].callback(ctx(ADMIN)))
    assert b.maintenance == M.Mode("x", None, ADMIN)


@pytest.mark.parametrize("error", [TimeoutError, OSError])
def test_audit_errors_change_nothing(tmp_path, error, caplog):
    b, cmds = admin_bot(tmp_path)
    b.audit = AsyncMock(side_effect=error)
    with caplog.at_level(logging.WARNING, logger="shazzzbot"):
        on(b, cmds).respond.assert_awaited_once_with(C.NO_AUDIT, ephemeral=True)
    assert b.maintenance is None and f"audit post failed: {error.__name__}" in caplog.text


def test_slow_audit_is_bounded(tmp_path, monkeypatch):
    b, cmds = admin_bot(tmp_path)
    monkeypatch.setattr(C, "AUDIT_WAIT", 0.01)

    async def slow(user, text):
        await asyncio.sleep(1)

    b.audit = slow
    on(b, cmds).respond.assert_awaited_once_with(C.NO_AUDIT, ephemeral=True)
    assert b.maintenance is None and not b.maintenance_lock.locked()


def test_failure_reply_is_sent_after_the_lock_is_released(tmp_path):
    b, cmds = admin_bot(tmp_path)
    b.audit = AsyncMock(return_value=False)
    held = []
    c = ctx(ADMIN)

    async def respond(*_args, **_kwargs):
        held.append(b.maintenance_lock.locked())

    c.respond = AsyncMock(side_effect=respond)
    asyncio.run(cmds["maintenance on"].callback(c, "x", 0))
    assert held == [False]


def test_failed_save_keeps_the_previous_mode(tmp_path, caplog):
    b, cmds = admin_bot(tmp_path)
    b._save_state = MagicMock(side_effect=OSError("disk full"))
    with caplog.at_level(logging.ERROR, logger="shazzzbot.maintenance"):
        c = on(b, cmds)
    c.respond.assert_awaited_once_with(C.FAILED, ephemeral=True)
    assert b.maintenance is None and "not saved: OSError" in caplog.text


def test_concurrent_changes_are_serialized(tmp_path):
    b, cmds = admin_bot(tmp_path)
    order = []

    async def audit(user, text):
        order.append(text.split(",")[0])
        await asyncio.sleep(0)
        order.append(b.maintenance)
        return True

    b.audit = audit

    async def run():
        await asyncio.gather(cmds["maintenance on"].callback(ctx(ADMIN), "a", 0),
                             cmds["maintenance on"].callback(ctx(ADMIN), "b", 0))

    asyncio.run(run())
    assert order[1] is None and order[3] == M.Mode("a", None, ADMIN)
    assert b.maintenance == M.Mode("b", None, ADMIN)


# --- lockout ---

def test_every_command_locks_non_admins(tmp_path, monkeypatch):
    b, cmds = admin_bot(tmp_path)
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=True))
    b.maintenance = M.Mode("x", None, ADMIN)
    args = {"charts window": ("6h",), "docker restart": ("web",), "docker restart-stack": ("apps",),
            "docker restart-group": ("apps",), "chartgen": ("cpu",), "maintenance on": ("x", 0),
            "net add": ("nas",), "net remove": ("nas",), "net ping": ("nas",),
            "docker start": ("web",), "docker stop": ("web",), "docker stats": ("web",), "net port": ("nas", 443),
            "net dns": ("nas",), "net trace": ("nas",),
            "perms group create": ("team",), "perms group edit": ("team", "view"),
            "perms group delete": ("team",), "perms add": ("team", MagicMock(id=5)),
            "perms remove": ("team", MagicMock(id=5)), "perms grant": ("team", "status"),
            "perms revoke": ("team", "status"), "config set": ("system.title", "\"x\""),
            "config reset": ("system.title",),
            **{f"vm {action}": ("Ubuntu",)
               for action in ("start", "shutdown", "restart", "pause", "resume", "force-stop")}}
    for name, cmd in cmds.items():
        for who in (ctx(OPER), ctx(VIEWER, [VIEW_ROLE]), ctx(STRANGER)):
            asyncio.run(cmd.callback(who, *args.get(name, ())))
            who.respond.assert_awaited_once_with(M.LOCKED, ephemeral=True)
    b.refresh.assert_not_awaited()
    b.docker.restart.assert_not_awaited()
    b.audit.assert_not_awaited()
    c = ctx(ADMIN)
    asyncio.run(cmds["about"].callback(c))
    assert c.respond.await_args.args[0].startswith("Shazzzbot v")


def test_expired_mode_never_locks(tmp_path):
    b, cmds = admin_bot(tmp_path)
    b.maintenance = M.Mode("x", time.time() - 1, ADMIN)
    c = ctx(OPER)
    asyncio.run(cmds["panel refresh"].callback(c))
    b.refresh.assert_awaited_once()


def test_restart_stops_when_maintenance_starts_during_confirm(tmp_path, monkeypatch):
    b, cmds = admin_bot(tmp_path)

    async def confirm(*_):
        b.maintenance = M.Mode("x", None, ADMIN)
        return True

    monkeypatch.setattr(C, "confirm", confirm)
    c = ctx(OPER)
    asyncio.run(cmds["docker restart"].callback(c, "web"))
    c.edit.assert_awaited_once_with(content=M.LOCKED)
    b.docker.restart.assert_not_awaited()
    b.audit.assert_not_awaited()


def test_restart_stops_when_maintenance_starts_during_the_audit(tmp_path, monkeypatch):
    b, cmds = admin_bot(tmp_path)
    monkeypatch.setattr(C, "confirm", AsyncMock(return_value=True))

    async def audit(user, text):
        b.maintenance = M.Mode("x", None, ADMIN)
        return True

    b.audit = AsyncMock(side_effect=audit)
    c = ctx(OPER)
    asyncio.run(cmds["docker restart"].callback(c, "web"))
    c.edit.assert_awaited_once_with(content=M.LOCKED)
    b.docker.restart.assert_not_awaited()


def test_batch_restart_stops_when_maintenance_starts(tmp_path, monkeypatch):
    from shazzzbot import restarts
    b, cmds = admin_bot(tmp_path)
    b.cfg.restart_allow = ["*"]
    apps = [Container(f"c{i}", f"app{i}", "running", "", project="apps") for i in range(3)]
    b.containers = apps
    b.docker.list = AsyncMock(return_value=apps)

    async def restart(cid):
        if cid == "c0":
            b.maintenance = M.Mode("x", None, ADMIN)

    b.docker.restart = AsyncMock(side_effect=restart)
    monkeypatch.setattr(restarts, "confirm", AsyncMock(return_value=True))
    c = ctx(OPER)
    asyncio.run(cmds["docker restart-stack"].callback(c, "apps"))
    assert b.docker.restart.await_count == 1
    texts = [call.args[1] for call in b.audit.await_args_list]
    assert "remaining restarts stopped: maintenance mode" in texts
    assert "the remaining restarts were stopped" in str(c.respond.await_args_list + c.edit.await_args_list)
    b.maintenance = None
    b.docker.restart.reset_mock()
    b.audit.reset_mock()

    async def confirm_then_lock(*_):
        b.maintenance = M.Mode("x", None, ADMIN)
        return True

    monkeypatch.setattr(restarts, "confirm", confirm_then_lock)
    asyncio.run(cmds["docker restart-stack"].callback(ctx(OPER), "apps"))
    b.docker.restart.assert_not_awaited()
    assert [call.args[1] for call in b.audit.await_args_list] == ["restart-stack stopped: maintenance mode"]


# --- expiry, banner, notices ---

def test_tick_ends_an_expired_mode_once(tmp_path):
    b = make_bot(tmp_path)
    b.maintenance = M.Mode("x", NOW, ADMIN)
    asyncio.run(M.tick(b, NOW - 1))
    assert b.maintenance is not None
    asyncio.run(M.tick(b, NOW))
    asyncio.run(M.tick(b, NOW + 1))
    assert b.maintenance is None
    assert [t for _, t in b.maintenance_notices.queue] == ["Maintenance mode ended (end time reached)."]
    assert "maintenance" not in json.loads((tmp_path / "data" / "state.json").read_text())


def test_tick_keeps_the_mode_when_the_save_fails(tmp_path, caplog):
    b = make_bot(tmp_path)
    b.maintenance = M.Mode("x", NOW, ADMIN)
    b._save_state = MagicMock(side_effect=OSError)
    with caplog.at_level(logging.ERROR, logger="shazzzbot.maintenance"):
        asyncio.run(M.tick(b, NOW + 1))
    assert b.maintenance == M.Mode("x", NOW, ADMIN) and not b.maintenance_notices.queue
    assert "end not saved" in caplog.text


def test_tick_rechecks_under_the_lock(tmp_path):
    b = make_bot(tmp_path)
    b.maintenance = M.Mode("x", NOW, ADMIN)

    async def run():
        async with b.maintenance_lock:
            task = asyncio.create_task(M.tick(b, NOW + 1))
            await asyncio.sleep(0)
            b.maintenance = M.Mode("y", None, ADMIN)
        await task

    asyncio.run(run())
    assert b.maintenance == M.Mode("y", None, ADMIN) and not b.maintenance_notices.queue


def test_notices_keep_the_maintenance_state_at_acceptance(tmp_path):
    from shazzzbot import events, ups

    b = make_bot(tmp_path, events_enabled=True)
    b.events = events.Feed(10)
    battery = ups.Reading(("OB",))
    b.power.observe(b, battery)
    b.power.observe(b, battery)
    b.maintenance = M.Mode("x", None, ADMIN)
    b.tasks_watch.observe(b, {"helper": frozenset()}, 0)
    b.tasks_watch.observe(b, {"helper": frozenset({"Mover"})}, 20)
    b.tasks_watch.observe(b, {"helper": frozenset({"Mover"})}, 40)
    b.maintenance = None
    texts = [event.text for event in b.events.snapshot()]
    assert "UPS: on battery" in texts
    assert "During maintenance: Task started: Mover" in texts


def test_banner_row_leads_the_system_table_in_every_view():
    banner = sysimage.Row("Maintenance", "x" * 100 + " (until Fri 11:00 PM PDT)", dot=panel.WARNING,
                          level=panel.WARNING)
    crit = [sysimage.Row(f"R{i}", "bad", dot=panel.CRITICAL, level=panel.CRITICAL) for i in range(20)]
    table = [*crit, sysimage.Row("Hostname", "tower"), banner]
    s = sysimage.section("System", "", "1:00 PM", table, None)
    rows = s.parts[0].rows
    assert rows[0][1][0] == "Maintenance"
    assert not any(t.startswith("Maintenance") for _, t in s.issues)
    text, rich = view.embed(s, "text").description, view.embed(s, "rich").fields
    lines = text.splitlines()
    wrapped = "".join(lines[1:5]).replace(" ", "")
    assert "Maintenance" in lines[1] and wrapped.endswith("x" * 100 + "(untilFri11:00PMPDT)")
    assert rich[0].name == "Maintenance" and rich[0].value.startswith("x" * 100 + " (until")
    table_ = sysimage.image_order([banner, *crit])
    _, head, small = (f.font_variant(size=f.size * sysimage.K) for f in charts._fonts())
    layout = sysimage.layout(table_, head, small)
    image = Image.open(io.BytesIO(sysimage.render(table_, now=123)))
    assert image.width == layout.width > sysimage.W and max(layout.right_edges) <= image.width - 24


def test_collect_puts_the_banner_first_only_while_active(tmp_path):
    b = make_bot(tmp_path)

    async def go():
        await b.sample()
        b.maintenance = M.Mode("disk swap", None, ADMIN)
        await b.collect()
        assert b._system[0].label == "Maintenance" and b._system[0].text == "disk swap (until turned off)"
        b.maintenance = None
        await b.collect()
        assert all(r.label != "Maintenance" for r in b._system)

    asyncio.run(go())


def test_changes_and_expiry_log_transitions_without_the_reason(tmp_path, caplog):
    b, cmds = admin_bot(tmp_path)
    with caplog.at_level(logging.INFO, logger="shazzzbot.maintenance"):
        on(b, cmds, "secret swap", 2)
        on(b, cmds, "secret swap", 0)
        asyncio.run(cmds["maintenance off"].callback(ctx(ADMIN)))
        b.audit = AsyncMock(return_value=False)
        on(b, cmds, "secret swap")
        b.maintenance = M.Mode("x", NOW, ADMIN)
        asyncio.run(M.tick(b, NOW + 1))
    for line in ("maintenance on with an end time, saved", "maintenance on until turned off, saved",
                 "maintenance off, saved", "maintenance change refused: audit failed",
                 "maintenance off, saved: end time reached"):
        assert line in caplog.text
    assert "secret" not in caplog.text
