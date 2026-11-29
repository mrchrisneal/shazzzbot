import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from shazzzbot import jobs, schedulecmd
from shazzzbot.docker import Container
from tests.botkit import STRANGER, VIEW_ROLE, VIEWER, cmd_bot, ctx

TZ = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 11, 15, 3, 0, tzinfo=TZ)  # a Sunday


def week(jobs_list, now=NOW, ignore=(), rename=None, containers=()):
    return jobs.week({"jobs": jobs_list}, now, list(ignore), rename or {}, containers)


def test_week_lists_every_run_before_the_end_soonest_first():
    runs, omitted = week([{"name": "Parity check", "cron": "0 3 * * 0"}, {"name": "Mover", "cron": "30 1 * * *"},
                          {"name": "Noise", "cron": "*/30 * * * *"}, {"name": "Bad", "cron": "x"}, {"name": "No cron"},
                          {"name": "Spare", "cron": "0 4 * * 1"}])
    assert omitted == 0 and [n for _, n in runs].count("Mover") == 7 and "Noise" not in [n for _, n in runs]
    assert "Parity check" not in [n for _, n in runs]  # exactly now + 7 days is outside the window
    assert runs == sorted(runs) and runs[0] == (NOW + timedelta(hours=22, minutes=30), "Mover")
    assert all(NOW < t < NOW + timedelta(days=7) for t, _ in runs)


def test_week_honours_ignore_rename_and_container_schedules():
    watch = Container("w", "updater", "running", "Up", image="watchtower", command="--schedule '0 22 * * *'")
    runs, _ = week([{"name": "Appdata.Backup", "cron": "0 5 * * 3"}, {"name": "Secret", "cron": "0 6 * * *"}],
                   ignore=["Secret"], rename={"updater": "Container updates"}, containers=[watch])
    names = [n for _, n in runs]
    assert "Appdata backup" in names and "Secret" not in names and names.count("Container updates") == 7


def test_week_caps_after_ordering_across_all_jobs():
    many = [{"name": f"Job {i:02d}", "cron": f"{i} 23 * * *"} for i in range(10)]
    runs, omitted = week([*many, {"name": "Early", "cron": "15 3 * * 0"}, {"name": "A same", "cron": "0 4 * * *"},
                          {"name": "B same", "cron": "0 4 * * *"}])
    assert len(runs) == jobs.WEEK_CAP and omitted == 10 * 7 + 1 + 14 - jobs.WEEK_CAP
    assert [n for _, n in runs[:3]] == ["Early", "A same", "B same"] and runs == sorted(runs)


def test_week_across_the_fall_back_change_stays_in_order():
    runs, _ = week([{"name": "Night", "cron": "30 1 * * *"}], now=datetime(2026, 10, 30, 12, 0, tzinfo=TZ))
    assert len(runs) == 7 and [t for t, _ in runs] == sorted(t for t, _ in runs)


def test_week_moves_a_time_skipped_by_spring_forward_past_the_gap():
    runs, _ = week([{"name": "Night", "cron": "30 2 * * *"}], now=datetime(2026, 3, 7, 12, 0, tzinfo=TZ))
    times = [t for t, _ in runs]
    assert len(times) == 7 and times[0] == datetime(2026, 3, 8, 3, 30, tzinfo=TZ) and times[1].hour == 2
    assert all(t == t.astimezone(UTC).astimezone(TZ) for t in times) and times == sorted(times)


def test_reply_formats_escapes_and_caps():
    assert schedulecmd.reply([], 0) == "No scheduled tasks in the next 7 days."
    text = schedulecmd.reply([(NOW + timedelta(hours=6), "**Mover**")], 0)
    assert text == "Scheduled tasks in the next 7 days:\n`Sun 9:00 AM` \\*\\*Mover\\*\\*"
    long = [(NOW + timedelta(hours=i), "x" * 80) for i in range(50)]
    capped = schedulecmd.reply(long, 3)
    assert len(capped) <= 2000 and capped.endswith(f"...and {3 + 50 - (len(capped.splitlines()) - 2)} more.")
    assert schedulecmd.reply(long[:2], 4).endswith("\n...and 4 more.")


def test_schedule_command(tmp_path):
    b, cmds = cmd_bot(tmp_path)
    for data in (None, {"generated": time.time() - jobs.STALE - 5, "jobs": []}):
        b._read_tasks = AsyncMock(return_value=data)
        c = ctx(VIEWER, [VIEW_ROLE])
        asyncio.run(cmds["schedule"].callback(c))
        c.respond.assert_awaited_once_with(schedulecmd.NO_HELPER, ephemeral=True)
    b._read_tasks = AsyncMock(return_value={"generated": time.time(), "jobs": [{"name": "Mover", "cron": "0 3 * * *"}]})
    c = ctx(VIEWER, [VIEW_ROLE])
    asyncio.run(cmds["schedule"].callback(c))
    text = c.respond.await_args.args[0]
    assert text.startswith("Scheduled tasks in the next 7 days:\n") and text.count("Mover") == 7
    assert c.respond.await_args.kwargs["ephemeral"] is True


@pytest.mark.parametrize("who", [STRANGER])
def test_schedule_needs_the_view_tier(tmp_path, who):
    b, cmds = cmd_bot(tmp_path)
    b._read_tasks = AsyncMock()
    c = ctx(who)
    asyncio.run(cmds["schedule"].callback(c))
    c.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
    b._read_tasks.assert_not_awaited()


def test_schedule_logs_distinct_causes_and_counts_without_names(tmp_path, caplog):
    b, cmds = cmd_bot(tmp_path)
    with caplog.at_level(logging.INFO, logger="shazzzbot.schedulecmd"):
        for data in (None, {"generated": time.time() - jobs.STALE - 5, "jobs": []},
                     {"generated": time.time(), "jobs": [{"name": "Secret job", "cron": "0 3 * * *"}]}):
            b._read_tasks = AsyncMock(return_value=data)
            asyncio.run(cmds["schedule"].callback(ctx(VIEWER, [VIEW_ROLE])))
    assert "schedule refused: no task data" in caplog.text
    assert "schedule refused: stale task data, " in caplog.text
    assert "schedule: 7 runs, 0 omitted" in caplog.text and "Secret" not in caplog.text


def test_schedule_refuses_a_demoted_member_after_reading_tasks(tmp_path):
    from types import SimpleNamespace

    bot, commands = cmd_bot(tmp_path)
    caller = ctx(VIEWER, [VIEW_ROLE])

    async def read():
        caller.guild.fetch_member.side_effect = None
        caller.guild.fetch_member.return_value = SimpleNamespace(id=VIEWER, roles=[])
        return {"generated": time.time(), "jobs": [{"name": "Private job", "cron": "0 3 * * *"}]}

    bot._read_tasks = AsyncMock(side_effect=read)
    asyncio.run(commands["schedule"].callback(caller))
    bot._read_tasks.assert_awaited_once()
    caller.respond.assert_awaited_once_with("Not allowed.", ephemeral=True)
