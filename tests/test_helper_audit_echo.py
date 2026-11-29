import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

from shazzzbot.helper import server as service
from shazzzbot.helper.platforms import unraid
from tests.test_helper_support import writer


def ring(helper):
    return b"".join(helper.audit.lines).decode()


def test_successful_read_action_stays_off_stdout_but_reaches_ring_and_log(helper, capsys):
    helper.cfg["enabled"] = ["tasks"]
    helper.platform.read = AsyncMock(return_value={})
    capsys.readouterr()
    asyncio.run(helper.dispatch("tasks", {}, AsyncMock()))
    assert capsys.readouterr().out == ""
    assert "action tasks target=host" in ring(helper) and "done tasks target=host rc=0" in ring(helper)
    helper.audit.flush()
    log = Path(helper.cfg["log_file"]).read_text()
    assert "action tasks target=host" in log and "done tasks target=host rc=0" in log


def test_privileged_action_echoes_only_a_failed_done_line(helper, capsys):
    helper.cfg["enabled"] = ["script"]
    helper.resolve = AsyncMock(return_value=["/usr/bin/example"])
    helper.run = AsyncMock(return_value=0)
    capsys.readouterr()
    asyncio.run(helper.dispatch("script.run", {"name": "named"}, AsyncMock()))
    assert capsys.readouterr().out == ""
    assert "action script.run target=named" in ring(helper) and "rc=0" in ring(helper)
    helper.run.return_value = 7
    asyncio.run(helper.dispatch("script.run", {"name": "named"}, AsyncMock()))
    out = capsys.readouterr().out
    assert "done script.run target=named rc=7" in out and "action " not in out


def test_startup_and_refused_requests_still_echo(helper, capsys):
    service.Helper(helper.cfg, helper.key, helper.path, unraid.Unraid())
    asyncio.run(helper.client(AsyncMock(), writer(uid=4242)))
    out = capsys.readouterr().out
    assert "startup version=" in out and "request refused" in out


def test_notice_lines_go_to_stderr_once_and_not_stdout(helper, capsys):
    capsys.readouterr()
    helper.audit.notice("bad", "b" * 64, helper.sha256, helper.path)
    helper.audit.notice("99.0.0", "b" * 64, helper.sha256, helper.path)
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.count("invalid update version bad") == 1 and output.err.count("update available") == 1
    assert "invalid update version bad" in ring(helper) and "update available" in ring(helper)


def test_flush_persists_suppressed_lines_with_the_key_redacted(helper, capsys):
    capsys.readouterr()
    helper.audit.add("quiet " + helper.key.decode(), echo=False)
    assert capsys.readouterr().out == ""
    helper.audit.flush()
    log = Path(helper.cfg["log_file"]).read_text()
    assert "quiet [redacted]" in log and helper.key.decode() not in log
