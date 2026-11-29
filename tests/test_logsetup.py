from __future__ import annotations

import logging
from typing import ClassVar

import pytest

from shazzzbot import collectors, logsetup, schema

NAMES = ("", "shazzzbot", "discord.http", "discord.gateway", *collectors.LOGGERS.values())


class FakeTimer:
    made: ClassVar[list[FakeTimer]] = []

    def __init__(self, delay, fn, args):
        self.delay, self.fn, self.args, self.daemon, self.started = delay, fn, args, False, False
        FakeTimer.made.append(self)

    def start(self):
        self.started = True


@pytest.fixture(autouse=True)
def restore_levels():
    saved = {n: logging.getLogger(n).level for n in NAMES}
    FakeTimer.made = []
    yield
    for n, level in saved.items():
        logging.getLogger(n).setLevel(level)


def levels():
    return {n: logging.getLogger(n).getEffectiveLevel() for n in NAMES[:4]}


def test_defaults():
    assert schema.default("config", "log_level") == "info"
    assert schema.default("config", "debug_hours") == 24


def test_info_sets_no_timer():
    logsetup.configure("info", 24, FakeTimer)
    assert set(levels().values()) == {logging.INFO}
    assert FakeTimer.made == []


def test_debug_is_own_loggers_only_and_reverts():
    logsetup.configure("debug", 24, FakeTimer)
    assert levels() == {"": logging.INFO, "shazzzbot": logging.DEBUG, "discord.http": logging.INFO,
                        "discord.gateway": logging.INFO}
    assert not logging.getLogger("discord.gateway").isEnabledFor(logging.DEBUG)
    [t] = FakeTimer.made
    assert (t.delay, t.daemon, t.started) == (24 * 3600, True, True)
    t.fn(*t.args)
    assert logging.getLogger("shazzzbot").getEffectiveLevel() == logging.INFO


def test_debug_zero_hours_has_no_limit():
    logsetup.configure("debug", 0, FakeTimer)
    assert logging.getLogger("shazzzbot").getEffectiveLevel() == logging.DEBUG
    assert FakeTimer.made == []


def test_error_keeps_discord_rate_limit_warnings():
    logsetup.configure("error", 24, FakeTimer)
    assert levels()[""] == logging.ERROR
    assert logging.getLogger("discord.http").isEnabledFor(logging.WARNING)
    assert not logging.getLogger("discord.gateway").isEnabledFor(logging.WARNING)


@pytest.mark.parametrize(("key", "value"), [("log_level", "verbose"), ("log_level", "DEBUG"),
                                            ("debug_hours", -1), ("debug_hours", 169), ("debug_hours", True)])
def test_schema_rejects(key, value):
    with pytest.raises(SystemExit):
        schema.validate_field("config", key, value, key)


@pytest.mark.parametrize(("key", "value"), [("log_level", "warning"), ("debug_hours", 0), ("debug_hours", 168)])
def test_schema_accepts(key, value):
    schema.validate_field("config", key, value, key)


def test_levels_match_the_config_choices():
    assert logsetup.LEVELS == schema.SCHEMAS["config"]["log_level"].choices


def test_collector_levels_are_isolated_and_debug_expires_with_parent_info():
    logsetup.configure("info", 24, FakeTimer, overrides={"docker": "debug", "services": "error"})
    assert logging.getLogger("shazzzbot.docker").isEnabledFor(logging.DEBUG)
    assert not logging.getLogger("shazzzbot.ups").isEnabledFor(logging.DEBUG)
    assert logging.getLogger("shazzzbot.services").getEffectiveLevel() == logging.ERROR
    [timer] = FakeTimer.made
    timer.fn(*timer.args)
    assert logging.getLogger("shazzzbot.docker").getEffectiveLevel() == logging.INFO
    assert logging.getLogger("shazzzbot.services").getEffectiveLevel() == logging.ERROR


def test_global_debug_expiry_clears_child_debug_but_keeps_other_levels():
    logsetup.configure("debug", 1, FakeTimer, overrides={"ups": "debug", "netdata": "warning"})
    [timer] = FakeTimer.made
    timer.fn(*timer.args)
    assert logging.getLogger("shazzzbot").level == logging.INFO
    assert logging.getLogger("shazzzbot.ups").level == logging.INFO
    assert logging.getLogger("shazzzbot.netdata").level == logging.WARNING


def test_collector_debug_with_no_limit_and_a_new_configuration_clears_old_overrides():
    logsetup.configure("error", 0, FakeTimer, overrides={"speedtest": "debug"})
    assert not FakeTimer.made and logging.getLogger("shazzzbot.speedtest").isEnabledFor(logging.DEBUG)
    logsetup.configure("info", 24, FakeTimer)
    assert logging.getLogger("shazzzbot.speedtest").level == logging.NOTSET
