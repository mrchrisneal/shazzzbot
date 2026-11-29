import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

from shazzzbot import events, jobs, tasknotify
from shazzzbot.unraid import Array, Parity

GAP = tasknotify.MIN_GAP


def fake():
    return SimpleNamespace(cfg=SimpleNamespace(events_enabled=True), events=events.Feed(20),
                           maintenance_mark=lambda: "", audit=AsyncMock())


async def feed(watch, bot, steps):
    for t, running in steps:
        watch.observe(bot, running, t)
        await asyncio.sleep(0)
    bot.audit.assert_not_called()
    return [event.text for event in reversed(bot.events.snapshot())]


def run(watch, steps):
    return asyncio.run(feed(watch, fake(), steps))


def helper(*names):
    return {"array": frozenset(), "procs": frozenset(), "helper": frozenset(names)}


def test_a_held_start_and_finish_post_once_with_the_observed_run_time():
    steps = [(0, helper()), (GAP, helper("Mover")), (2 * GAP, helper("Mover")), (3 * GAP, helper("Mover")),
             (3600, helper()), (3600 + GAP, helper()), (3600 + 2 * GAP, helper())]
    assert run(tasknotify.Watch(), steps) == ["Task started: Mover", "Task finished: Mover (ran about 59m)"]


def test_tasks_running_at_start_are_the_baseline_and_finish_without_a_run_time():
    steps = [(0, helper("Backup")), (GAP, helper()), (2 * GAP, helper())]
    assert run(tasknotify.Watch(), steps) == ["Task finished: Backup"]


def test_a_flap_shorter_than_hold_and_too_frequent_observations_are_silent():
    steps = [(0, helper()), (GAP, helper("Trim")), (2 * GAP, helper()), (3 * GAP, helper("Trim")),
             (3 * GAP + 1, helper("Trim")), (3 * GAP + 2, helper("Trim"))]
    assert run(tasknotify.Watch(), steps) == []


def test_an_unknown_source_keeps_its_state_and_never_posts_a_false_finish():
    watch = tasknotify.Watch()
    down = {"array": frozenset(), "procs": frozenset(), "helper": None}
    steps = [(0, helper("Backup")), (GAP, down), (2 * GAP, down), (3 * GAP, down), (4 * GAP, helper("Backup"))]
    assert run(watch, steps) == []
    late = tasknotify.Watch()
    assert run(late, [(0, down), (GAP, down), (2 * GAP, helper("Backup")), (3 * GAP, helper("Backup"))]) == []
    assert late.seen["helper"] == {"Backup"}


def test_sources_and_names_change_independently_and_names_are_escaped(caplog):
    long = "@everyone **" + "x" * 200
    a = {"array": frozenset({"Parity check"}), "procs": frozenset(), "helper": frozenset({long})}
    b = {"array": frozenset(), "procs": frozenset({"SSD trim"}), "helper": frozenset()}
    with caplog.at_level(logging.INFO, "shazzzbot"):
        sent = run(tasknotify.Watch(), [(0, a), (GAP, b), (2 * GAP, b)])
    assert sent[:2] == ["Task finished: Parity check", "Task started: SSD trim"]
    assert sent[2].startswith("Task finished: @everyone **x") and len(sent[2]) <= 80
    assert "task SSD trim started" in caplog.text


def test_running_names_every_source_with_ignore_rename_and_staleness():
    parity = Parity("check P", True, False, 50.0, 0.0, 0, 0, 0, 0)
    a = Array("t", "7.3.4", "STARTED", True, parity)
    data = {"generated": 1000, "running": {"Appdata.Backup": 1, "Secret": 2}}
    got = jobs.running(data, a, frozenset({"mover", "fstrim", "bunker"}), 1000, ["Secret", "File*"],
                       {"Parity check": "Parity"})
    assert got == {"array": {"Parity", "Mover"}, "procs": {"SSD trim"}, "helper": {"Appdata backup"}}
    assert jobs.running(data, None, None, 1000 + jobs.STALE + 1, [], {}) == {
        "array": None, "procs": None, "helper": None}
    assert jobs.running(None, None, frozenset(), 0, [], {})["helper"] is None


def test_a_hostile_name_stays_one_line_in_logs(caplog):
    bot = fake()
    bot.audit = AsyncMock(return_value=False)
    evil = "x\nshazzzbot CRITICAL forged"
    with caplog.at_level(logging.INFO, "shazzzbot"):
        asyncio.run(feed(tasknotify.Watch(), bot, [(0, helper()), (GAP, helper(evil)), (2 * GAP, helper(evil))]))
    assert caplog.messages == ["task x shazzzbot CRITICAL forged started"]


def test_disabled_feed_logs_only_and_accepted_events_use_wall_time(monkeypatch, caplog):
    watch, bot = tasknotify.Watch(), fake()
    bot.cfg.events_enabled = False
    monkeypatch.setattr(tasknotify, "time", SimpleNamespace(time=lambda: 1700000000))
    with caplog.at_level(logging.INFO, "shazzzbot"):
        asyncio.run(feed(watch, bot, [(0, helper()), (GAP, helper("Mover")), (2 * GAP, helper("Mover"))]))
    assert not bot.events.snapshot() and "task Mover started" in caplog.text
    bot.cfg.events_enabled = True
    asyncio.run(feed(watch, bot, [(3 * GAP, helper()), (4 * GAP, helper())]))
    assert bot.events.snapshot()[0].at == 1700000000
    assert "ran about" in bot.events.snapshot()[0].text
