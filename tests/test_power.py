import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from shazzzbot import events, panel, power, ups

OL = ups.Reading(("OL",), 97, 2520, 23, 115)
OB = ups.Reading(("OB", "DISCHRG"), 80, 1500, 23, 115, True)
LB, FSD, NONE = ups.Reading(("OB", "LB"), 9, 45, 0, 0), ups.Reading(("OB", "LB", "FSD"), 5), ups.Reading()


def fake(enabled=True):
    return SimpleNamespace(cfg=SimpleNamespace(events_enabled=enabled), events=events.Feed(20),
                           maintenance_mark=lambda: "", audit=AsyncMock())


async def feed(watch, bot, readings):
    for reading in readings:
        watch.observe(bot, reading)
        await asyncio.sleep(0)
    bot.audit.assert_not_called()
    return [event.text for event in reversed(bot.events.snapshot())]


@pytest.mark.parametrize("status,name", [((), None), (("OL",), "online"), (("OL", "CHRG", "FUTURE"), "online"),
                                         (("OB",), "battery"), (("OB", "FUTURE"), "battery"),
                                         (("OB", "LB"), "low battery"), (("OL", "LB"), "online"),
                                         (("OB", "LB", "FSD"), "shutdown"), (("FSD",), "shutdown"),
                                         (("FUTURE",), None), (("BYPASS",), None)])
def test_state_maps_every_flag_combination(status, name):
    assert power.state(ups.Reading(status)) == name


@pytest.mark.parametrize("reading,text", [
    (OB, "UPS: on battery -- 80%, 25m left, 23% load (~115 W)"),
    (LB, "UPS: on battery, low battery -- 9%, 45s left, 0% load (0 W)"),
    (FSD, "UPS: forced shutdown started -- 5%"),
    (ups.Reading(("OL",)), "UPS: back on mains power"),
])
def test_line_is_fixed_words_and_numbers(reading, text):
    assert power.line(power.state(reading), reading) == text


def test_a_normal_start_is_silent_and_each_held_change_posts_once():
    bot = fake()
    sent = asyncio.run(feed(power.Watch(), bot, [OL, OL, OL, OB, OL, OB, OB, OB, OB, LB, LB, FSD, FSD, OL, OL, OL]))
    assert sent == ["UPS: on battery -- 80%, 25m left, 23% load (~115 W)",
                    "UPS: on battery, low battery -- 9%, 45s left, 0% load (0 W)",
                    "UPS: forced shutdown started -- 5%", "UPS: back on mains power -- 97%, 42m left, 23% load (115 W)"]


def test_a_start_on_battery_posts_after_two_reads():
    bot = fake()
    watch = power.Watch()
    assert asyncio.run(feed(watch, bot, [OB])) == []
    assert asyncio.run(feed(watch, bot, [OB])) == [power.line("battery", OB)]


def test_missing_data_clears_the_candidate_but_keeps_the_accepted_state():
    bot = fake()
    watch = power.Watch()
    assert asyncio.run(feed(watch, bot, [OL, OL, OB, NONE, OB, None])) == []
    assert watch.seen == "online" and watch.pending is None
    assert asyncio.run(feed(watch, bot, [OB, OB])) == [power.line("battery", OB)]



def test_disabled_feed_keeps_power_logs_and_never_posts(caplog):
    bot, watch = fake(False), power.Watch()
    with caplog.at_level(logging.INFO, "shazzzbot"):
        assert asyncio.run(feed(watch, bot, [OB, OB, OL, OL])) == []
    assert "UPS power state is now battery" in caplog.text
    assert "UPS power state is now online" in caplog.text
    assert watch.seen == "online"


def test_power_events_use_wall_time_and_the_expected_level(monkeypatch):
    bot = fake()
    monkeypatch.setattr(power, "time", SimpleNamespace(time=lambda: 1700000000))
    asyncio.run(feed(power.Watch(), bot, [OB, OB, LB, LB, FSD, FSD, OL, OL]))
    records = list(reversed(bot.events.snapshot()))
    assert [event.level for event in records] == [panel.WARNING, panel.CRITICAL, panel.CRITICAL, panel.FINE]
    assert all(event.at == 1700000000 for event in records)
