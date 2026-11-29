import asyncio
import json
import os
from unittest.mock import AsyncMock

import pytest

from shazzzbot import helperclient
from shazzzbot.helper.platforms import unraid

INVENTORY = {"running": ["Guest"], "paused": ["Paused"], "stopped": ["Stopped"]}


def query_results(all_names=None, running=None, paused=None):
    return [all_names if all_names is not None else ["Stopped", "Paused", "Guest"],
            running if running is not None else ["Guest"], paused if paused is not None else ["Paused"]]


def test_fixed_read_only_queries_preserve_exact_names_and_group_other_states():
    query = AsyncMock(side_effect=query_results(["Stopped", " 5", "Paused", "Guest "], ["Guest "], ["Paused"]))
    value = asyncio.run(unraid.Unraid().read("vms", 5, 65536, query))
    assert value == {"running": ["Guest "], "paused": ["Paused"], "stopped": [" 5", "Stopped"]}
    assert [call.args[0] for call in query.await_args_list] == [
        [unraid.BIN["vm"], "list", flag, "--name"] for flag in ("--all", "--state-running", "--state-paused")]


@pytest.mark.parametrize("answers", [query_results(["x", "x"], [], []), query_results(["x"], ["x", "x"], []),
    query_results(["x"], ["x"], ["x"]), query_results(["x"], ["outside"], []),
    query_results(["x"], [], ["outside"]), query_results(["-bad"], [], []),
    query_results(["x" * 129], [], []), query_results([f"vm{i}" for i in range(201)], [], [])])
def test_duplicate_inconsistent_invalid_and_oversized_inventory_is_rejected(answers):
    with pytest.raises(ValueError):
        asyncio.run(unraid.Unraid().read("vms", 5, 65536, AsyncMock(side_effect=answers)))


def test_vms_round_trips_through_real_auth_and_respects_the_enabled_list(helper, monkeypatch, tmp_path):
    helper.cfg.update(enabled=["vms"], peer_uids=[os.getuid()])
    helper.query = AsyncMock(side_effect=query_results())
    monkeypatch.setenv("TEST_HELPER_KEY", helper.key.decode())
    settings = helperclient.Settings(str(tmp_path / "vm.sock"), "TEST_HELPER_KEY")

    async def go():
        server = await asyncio.start_unix_server(helper.client, path=settings.socket)
        async with server:
            assert await helperclient.request(settings, "vms") == INVENTORY
            helper.cfg["enabled"] = []
            with pytest.raises(helperclient.Error) as error:
                await helperclient.request(settings, "vms")
            assert error.value.reason == "refused"
    asyncio.run(go())
    assert helper.query.await_count == 3
    assert not helper.actions and not helper.busy


@pytest.mark.parametrize("args,enabled", [({"name": "Guest"}, ["vms"]), ({}, [])])
def test_read_arguments_and_disabled_action_never_run_a_query(helper, args, enabled):
    helper.cfg["enabled"] = enabled
    helper.query = AsyncMock()
    with pytest.raises(ValueError, match="not enabled|arguments"):
        asyncio.run(helper.dispatch("vms", args, AsyncMock()))
    helper.query.assert_not_called()


@pytest.mark.parametrize("failure", ["nonzero", "truncated", "timeout", "oversize"])
def test_failed_vm_reads_are_bounded_and_never_send_a_partial_inventory(helper, failure):
    helper.cfg["enabled"] = ["vms"]
    if failure == "timeout":
        helper.cfg["action_timeout"] = 0.03
        async def slow(_argv):
            await asyncio.sleep(0.02)
            return ["Guest"]
        helper.query = AsyncMock(side_effect=slow)
    elif failure == "oversize":
        helper.cfg["output_bytes"] = 5
        helper.query = AsyncMock(side_effect=query_results())
    else:
        async def run(_argv, emit):
            if failure == "truncated":
                await emit({"truncated": True})
            return 1
        helper.run = run
    emit = AsyncMock()
    asyncio.run(helper.dispatch("vms", {}, emit))
    messages = [call.args[0] for call in emit.await_args_list]
    assert messages[0] == {"error": "VM inventory collection failed"}
    assert messages[-1]["done"] == 1 and not any("vms" in item for item in messages)
    assert not helper.actions and not helper.busy
    if failure == "timeout":
        assert helper.query.await_count == 2
    assert "VM inventory collection failed" in b"".join(helper.audit.lines).decode()


@pytest.mark.parametrize("value", [None, [], {}, {**INVENTORY, "extra": "private"},
    {"running": "Guest", "paused": [], "stopped": []},
    {"running": [True], "paused": [], "stopped": []},
    {"running": ["x", "x"], "paused": [], "stopped": []},
    {"running": ["x"], "paused": ["x"], "stopped": []},
    {"running": [], "paused": [], "stopped": ["x/y"]},
    {"running": [], "paused": [], "stopped": ["-bad"]},
    {"running": [], "paused": [], "stopped": [f"vm{i}" for i in range(201)]},
    {"running": [f"vm{i}" for i in range(100)], "paused": ["Paused"],
     "stopped": [f"other{i}" for i in range(100)]}])
def test_client_rejects_malformed_inventory_without_echoing_names(value):
    with pytest.raises(helperclient.Error) as error:
        helperclient.vms_data(value)
    assert error.value.reason == "malformed" and "private" not in str(error.value)


def test_client_preserves_spaces_and_rejects_wrong_payload_keys():
    assert helperclient.vms_data({"running": [" 5"], "paused": [], "stopped": ["Guest "]}) == {
        "running": [" 5"], "paused": [], "stopped": ["Guest "]}
    async def go():
        for value in ({"other": {}}, {"vms": INVENTORY, "private": "hidden"}):
            reader = asyncio.StreamReader()
            reader.feed_data(json.dumps(value).encode() + b'\n{"done":0,"secs":0}\n')
            reader.feed_eof()
            with pytest.raises(helperclient.Error) as error:
                await helperclient._receive(reader, "vms")
            assert error.value.reason == "malformed"
    asyncio.run(go())
