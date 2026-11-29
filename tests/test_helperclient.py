import asyncio
import copy
import hashlib
import json
import logging
import os
import re
import time
from unittest.mock import AsyncMock, Mock

import pytest

from shazzzbot import helperclient as client
from shazzzbot.helper import VERSION
from shazzzbot.helper.auth import canonical
from tests.test_helper_support import writer
from tests.test_unraidapi_telemetry import wire

KEY = "c" * 32


def snapshot():
    return {"generated": time.time(), "jobs": [{"name": "Backup", "cron": "0 2 * * *"}], "smart": ["cache"],
            "os_update": "", "running": {}, "finished": {}, "durations": {"Backup": {"at": 1, "seconds": None}},
            "integrity": {"complete": True, "disks": []}}


def identity():
    return {"protocol": client.PROTOCOL, "version": VERSION, "sha256": "a" * 64,
            "bundle_version": VERSION, "entry_sha256": "b" * 64}


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_HELPER_KEY", KEY)
    return client.Settings(str(tmp_path / "helper.sock"), "TEST_HELPER_KEY")


def test_helper_settings_use_schema_required_keys_without_exposing_key_values(settings):
    assert set(client.schema.names("helper")) == {"socket", "key_env"}
    assert client.validate({"socket": settings.socket, "key_env": settings.key_env}) == settings
    with pytest.raises(SystemExit) as error:
        client.validate({"socket": settings.socket, "key_en": settings.key_env})
    assert "key_en" in str(error.value) and "key_env" in str(error.value) and KEY not in str(error.value)


def test_signed_requests_round_trip_through_real_helper_verifier(helper, settings):
    helper.key = KEY.encode()
    helper.cfg.update(enabled=["tasks"], peer_uids=[os.getuid()])
    data = snapshot()
    helper.platform.read = AsyncMock(return_value=data)
    verify = Mock(wraps=helper.verify)
    helper.verify = verify
    async def go():
        server = await asyncio.start_unix_server(helper.client, path=settings.socket)
        async with server:
            identity = await client.request(settings, "hello")
            entry = helper.path.parent / "shazzzbot-helper-unraid.py"
            assert identity == {"protocol": client.PROTOCOL, "version": VERSION, "sha256": helper.sha256,
                                "bundle_version": VERSION,
                                "entry_sha256": hashlib.sha256(entry.read_bytes()).hexdigest()}
            assert await client.request(settings, "tasks") == data
    asyncio.run(go())
    requests = [json.loads(call.args[0]) for call in verify.call_args_list]
    assert [r["action"] for r in requests] == ["hello", "tasks"]
    assert len({r["nonce"] for r in requests}) == 2
    assert all(r["protocol"] == client.PROTOCOL for r in requests)
    assert all(r["args"] == {} and abs(time.time() - r["ts"]) < 5 for r in requests)
    assert b"action tasks" in b"".join(helper.audit.lines)


@pytest.mark.parametrize("case", ["refused", "timeout", "oversize", "total-size", "broken-json", "duplicate",
                                 "constant", "list", "done-type", "done-fields", "done-secs", "failed", "missing",
                                 "trailing", "multiple", "task-fields", "task-data", "identity-fields", "version-type",
                                 "version", "sha-type", "sha", "eof", "deep"])
def test_protocol_errors_are_clean_and_never_return_partial_data(settings, monkeypatch, case):
    hello = identity()
    done = {"done": 0, "secs": 0}
    messages = [hello, done]
    action = "hello"
    if case == "refused":
        messages = [{"error": "secret details"}]
    elif case == "oversize":
        monkeypatch.setattr(client, "MAX_RESPONSE", 128)
        messages = [{"padding": "x" * 256}]
    elif case == "total-size":
        monkeypatch.setattr(client, "MAX_RESPONSE", len(json.dumps(hello).encode()) + 1)
    elif case.startswith("done-"):
        messages[-1] = {"done": True, "secs": 0} if case == "done-type" else (
            {"done": 0} if case == "done-fields" else {"done": 0, "secs": "bad"})
    elif case == "failed":
        messages[-1]["done"] = 1
    elif case == "missing":
        messages = [done]
    elif case == "trailing":
        messages += [hello]
    elif case == "multiple":
        messages.insert(1, hello)
    elif case == "task-fields":
        action, messages = "tasks", [{"wrong": {}}, done]
    elif case == "task-data":
        action, messages = "tasks", [{"tasks": {}}, done]
    elif case == "identity-fields":
        messages[0] = {}
    elif case in {"version-type", "version", "sha-type", "sha"}:
        hello["version" if case.startswith("version") else "sha256"] = 1 if case.endswith("type") else "!"
    elif case == "list":
        messages = [[]]
    raw = b"".join(json.dumps(m).encode() + b"\n" for m in messages)
    if case == "broken-json":
        raw = b"broken\n"
    elif case == "duplicate":
        raw = b'{"version":"a","version":"b"}\n'
    elif case == "constant":
        raw = b'{"secs":NaN}\n'
    elif case == "deep":
        raw = b"[" * 2000 + b"0" + b"]" * 2000 + b"\n"
    elif case == "eof":
        raw = b""
    async def go():
        release = asyncio.Event()
        finished = asyncio.Event()
        async def respond(reader, output):
            try:
                await reader.readline()
                if case == "timeout":
                    await release.wait()
                else:
                    output.write(raw)
                    await output.drain()
            finally:
                output.close()
                await output.wait_closed()
                finished.set()
        server = await asyncio.start_unix_server(respond, path=settings.socket)
        async with server:
            with pytest.raises(client.Error) as caught:
                await client.request(settings, action)
            assert "secret" not in str(caught.value)
            expected = ("timeout" if case == "timeout" else "oversize" if case in {"oversize", "total-size"}
                        else "refused" if case in {"refused", "failed"} else "malformed")
            assert caught.value.reason == expected
            release.set()
            await finished.wait()
    if case == "timeout":
        monkeypatch.setattr(client, "TIMEOUT", 0.03)
    asyncio.run(go())


def test_missing_socket_key_and_privileged_action_fail_closed(settings, monkeypatch):
    with pytest.raises(client.Error, match="unreachable") as caught:
        asyncio.run(client.request(settings, "tasks"))
    assert caught.value.reason == "unreachable"
    with pytest.raises(client.Error, match="read-only") as caught:
        asyncio.run(client.request(settings, "vm.start"))
    assert caught.value.reason == "other"
    monkeypatch.delenv(settings.key_env)
    with pytest.raises(client.Error, match="key") as caught:
        asyncio.run(client.request(settings, "tasks"))
    assert caught.value.reason == "other"


@pytest.mark.parametrize("close_error", [None, OSError(), TimeoutError()])
def test_non_root_peer_is_refused_and_connection_is_closed(settings, monkeypatch, close_error):
    output = writer(uid=10001)
    output.wait_closed.side_effect = close_error
    monkeypatch.setattr(asyncio, "open_unix_connection", AsyncMock(return_value=(None, output)))
    with pytest.raises(client.Error, match="root") as caught:
        asyncio.run(client.request(settings, "tasks"))
    assert caught.value.reason == "refused"
    output.write.assert_not_called()
    output.close.assert_called_once()
    output.wait_closed.assert_awaited_once()


@pytest.mark.parametrize("field,value", [("generated", True), ("generated", 0), ("generated", float("inf")),
                                       ("jobs", {}), ("jobs", [{}]), ("jobs", [{"name": "", "cron": "0 2 * * *"}]),
                                       ("jobs", [{"name": "a", "cron": 1}]),
                                       ("jobs", [{"name": "a", "cron": "x" * 257}]),
                                       ("jobs", [{"name": "a", "cron": "0 2 * *"}]),
                                       ("jobs", [{"name": "a", "cron": "99 2 * * *"}]),
                                       ("smart", {}), ("smart", [""]), ("os_update", 1), ("os_update", "x" * 257),
                                       ("os_update", "line\nbreak"), ("running", []), ("running", {"": 1}),
                                       ("running", {"a": -1}), ("finished", {"a": "bad"}), ("durations", []),
                                       ("durations", {"": {}}), ("durations", {"a": 1}),
                                       ("durations", {"a": {"seconds": 1}}),
                                       ("durations", {"a": {"at": True, "seconds": 1}}),
                                       ("durations", {"a": {"at": 1, "seconds": -1}})])
def test_task_snapshot_is_validated_as_a_whole(field, value):
    data = snapshot()
    data[field] = value
    with pytest.raises(client.Error):
        client.tasks_data(data)


def test_snapshot_requires_all_fields_freshness_and_valid_completed_durations():
    for value in ([], {}, {**snapshot(), "generated": time.time() + 31}):
        with pytest.raises(client.Error):
            client.tasks_data(value)
    data = snapshot()
    data["durations"]["Backup"]["seconds"] = 45
    data["running"] = {"Backup": time.time()}
    data["finished"] = {"Old": 1}
    projected = client.tasks_data(data)
    assert projected == data and projected is not data


def receive(action, messages):
    async def go():
        reader = asyncio.StreamReader(limit=client.MAX_RESPONSE)
        reader.feed_data(b"".join(json.dumps(message).encode() + b"\n" for message in messages))
        reader.feed_eof()
        return await client._receive(reader, action)
    return asyncio.run(go())


def test_telemetry_round_trip_uses_signed_request_and_root_peer(helper, settings):
    helper.key = KEY.encode()
    helper.cfg.update(enabled=["telemetry"], peer_uids=[os.getuid()])
    helper.platform.read = AsyncMock(return_value=wire())
    verify = Mock(wraps=helper.verify)
    helper.verify = verify

    async def go():
        server = await asyncio.start_unix_server(helper.client, path=settings.socket)
        async with server:
            sample = await client.request(settings, "telemetry")
            assert sample.net == (2**63, 100) and sample.owners_complete

    asyncio.run(go())
    request = json.loads(verify.call_args.args[0])
    assert request["protocol"] == client.PROTOCOL and request["action"] == "telemetry" and request["args"] == {}


@pytest.mark.parametrize(("case", "reason"), [
    ("missing", "malformed"), ("duplicate", "malformed"), ("trailing", "malformed"),
    ("wrong-key", "malformed"), ("invalid-counter", "malformed"), ("failed", "refused"),
    ("extra-done-field", "malformed"), ("over-cap", "oversize"), ("at-cap", None),
])
def test_telemetry_requires_one_bounded_valid_payload_and_a_successful_completion(settings, case, reason):
    obj = wire()
    if case == "invalid-counter":
        obj["net"] = [True, 0]
    payload = canonical({"other" if case == "wrong-key" else "telemetry": obj})
    if case in {"at-cap", "over-cap"}:
        payload = payload.ljust(client.MAX_TELEMETRY + (case == "over-cap"))
    done = {"done": 1 if case == "failed" else 0, "secs": 0}
    if case == "extra-done-field":
        done["extra"] = 0
    lines = [payload, canonical(done)]
    if case == "missing":
        lines.pop(0)
    if case == "duplicate":
        lines.insert(0, payload)
    if case == "trailing":
        lines.append(payload)

    async def go():
        async def respond(reader, output):
            await reader.readline()
            output.write(b"\n".join(lines) + b"\n")
            await output.drain()
            output.close()
            await output.wait_closed()

        server = await asyncio.start_unix_server(respond, path=settings.socket)
        async with server:
            if reason is None:
                assert (await client.request(settings, "telemetry")).net == (2**63, 100)
            else:
                with pytest.raises(client.Error) as error:
                    await client.request(settings, "telemetry")
                assert error.value.reason == reason

    asyncio.run(go())


def test_telemetry_deadline_includes_wait_for_eof_and_does_not_wait_for_close(settings, monkeypatch):
    async def go():
        reader = asyncio.StreamReader()
        reader.feed_data(canonical({"telemetry": wire()}) + b'\n{"done":0,"secs":0}\n')
        output = writer(uid=0)
        output.wait_closed = AsyncMock(side_effect=AssertionError("must not wait after the deadline"))
        monkeypatch.setattr(client.asyncio, "open_unix_connection", AsyncMock(return_value=(reader, output)))
        monkeypatch.setattr(client, "TELEMETRY_TIMEOUT", 0.03)
        with pytest.raises(client.Error) as error:
            await client.request(settings, "telemetry")
        assert error.value.reason == "timeout"
        output.close.assert_called_once()
        output.wait_closed.assert_not_called()

    asyncio.run(go())


@pytest.mark.parametrize("action", ["hello", "tasks", "ups_shutdown", "empty-ups"])
def test_added_response_fields_are_accepted_but_projected_out(action):
    done = {"done": 0, "secs": 0, "future": {"not": "returned"}}
    if action == "hello":
        expected = identity()
        payload = {**expected, "future": {"not": "returned"}}
    elif action == "tasks":
        expected = snapshot()
        expected["running"] = {"Parity": time.time()}
        expected["kinds"] = {"Parity": "parity"}
        data = copy.deepcopy(expected)
        data["future"] = "not returned"
        data["jobs"][0]["future"] = "not returned"
        data["durations"]["Backup"]["future"] = "not returned"
        payload = {"tasks": data, "future": "not returned"}
    else:
        expected = {} if action == "empty-ups" else {"mode": "batt_level", "value": 40}
        data = {**expected, "future": "not returned"}
        payload = {"ups_shutdown": data, "future": "not returned"}
        action = "ups_shutdown"
    assert receive(action, [payload, done]) == expected


@pytest.mark.parametrize("protocol", [None, True, False, "1", -1, 65536])
def test_hello_protocol_must_be_a_known_integer(protocol):
    payload = identity()
    payload.pop("protocol")
    if protocol is not None:
        payload["protocol"] = protocol
    with pytest.raises(client.Error, match="identity") as caught:
        receive("hello", [payload, {"done": 0, "secs": 0}])
    assert not isinstance(caught.value, client.ProtocolMismatch)


@pytest.mark.parametrize("protocol", [0, 2])
def test_known_different_hello_protocol_is_an_explicit_mismatch(protocol):
    payload = {**identity(), "protocol": protocol}
    with pytest.raises(client.ProtocolMismatch) as caught:
        receive("hello", [payload, {"done": 0, "secs": 0}])
    assert caught.value.expected == client.PROTOCOL
    assert caught.value.received == protocol
    assert f"expected {client.PROTOCOL}" in str(caught.value)
    assert "rerun setup.sh --helper" in str(caught.value)


@pytest.mark.parametrize("action", ["hello", "tasks", "ups_shutdown"])
def test_authenticated_protocol_rejections_report_the_helpers_expected_version(action):
    with pytest.raises(client.ProtocolMismatch) as caught:
        receive(action, [{"error": "protocol mismatch", "expected": 2, "received": client.PROTOCOL,
                          "future": "secret details"}])
    assert caught.value.received == 2
    assert f"expected {client.PROTOCOL}, received 2" in str(caught.value)
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize("action", ["hello", "tasks"])
def test_refusal_errors_keep_their_type_without_exposing_details(action):
    with pytest.raises(client.Error, match="refused") as caught:
        receive(action, [{"error": "secret details"}])
    assert not isinstance(caught.value, client.ProtocolMismatch)
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize("expected", [None, True, "2", -1, 65536, client.PROTOCOL])
def test_protocol_rejections_need_a_known_different_integer(expected):
    with pytest.raises(client.Error, match="invalid protocol rejection") as caught:
        receive("hello", [{"error": "protocol mismatch", "expected": expected, "received": client.PROTOCOL}])
    assert not isinstance(caught.value, client.ProtocolMismatch)


@pytest.mark.parametrize("received", [None, True, False, "1", "secret", -1, 0, 2, 65536])
def test_protocol_rejections_must_match_the_clients_signed_protocol(received):
    with pytest.raises(client.Error, match="invalid protocol rejection") as caught:
        receive("hello", [{"error": "protocol mismatch", "expected": 2, "received": received}])
    assert not isinstance(caught.value, client.ProtocolMismatch)
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize("field", ["expected", "received"])
def test_protocol_rejection_fields_are_required(field):
    response = {"error": "protocol mismatch", "expected": 2, "received": client.PROTOCOL}
    response.pop(field)
    with pytest.raises(client.Error, match="invalid protocol rejection") as caught:
        receive("hello", [response])
    assert not isinstance(caught.value, client.ProtocolMismatch)


@pytest.mark.parametrize("fields", [{"version": VERSION}, {"sha256": "a" * 64}])
def test_identity_required_fields_remain_required_with_additions(fields):
    with pytest.raises(client.Error, match="identity"):
        receive("hello", [{"protocol": client.PROTOCOL, "future": "allowed", **fields}])


@pytest.mark.parametrize("field", ["version", "bundle_version", "sha256", "entry_sha256"])
def test_each_identity_field_is_required_even_with_unknown_additions(field):
    payload = identity()
    payload.pop(field)
    payload["future"] = "allowed"
    with pytest.raises(client.Error, match="identity"):
        receive("hello", [payload])


@pytest.mark.parametrize("field", ["version", "bundle_version"])
@pytest.mark.parametrize("value", [None, True, 1, "", "v0.2.0", "01.2.3", "1.02.3", "1.2.03", "1.2",
                                  "1.2.3.4", "0.2.0-beta", "0.2.0+build", "!", "1000000000.0.0"])
def test_runtime_and_bundle_versions_must_be_canonical_plain_versions(field, value):
    payload = identity()
    payload[field] = value
    with pytest.raises(client.Error, match="identity"):
        receive("hello", [payload])


@pytest.mark.parametrize("field", ["sha256", "entry_sha256"])
@pytest.mark.parametrize("value", [None, True, 1, "", "a" * 63, "a" * 65, "A" * 64, "g" * 64, "a" * 64 + "\n"])
def test_runtime_and_entry_hashes_must_be_lowercase_sha256(field, value):
    payload = identity()
    payload[field] = value
    with pytest.raises(client.Error, match="identity"):
        receive("hello", [payload])


def test_hello_preserves_distinct_runtime_and_installed_bundle_identities():
    expected = {**identity(), "version": "0.1.0", "bundle_version": "0.2.0"}
    payload = {**expected, "future": "discarded"}
    assert receive("hello", [payload, {"done": 0, "secs": 0}]) == expected


@pytest.mark.parametrize("kinds", [[], {"not running": "parity"}, {"Parity": 1}, {"Parity": "unknown"}])
def test_added_fields_do_not_relax_task_kind_values(kinds):
    data = snapshot()
    data.update(running={"Parity": time.time()}, kinds=kinds, future="allowed")
    with pytest.raises(client.Error, match="kinds"):
        client.tasks_data(data)


@pytest.mark.parametrize("data", [{"mode": "unknown", "value": 40}, {"mode": "batt_level", "value": True},
                                  {"mode": "batt_level", "value": -1}, {"mode": "batt_level"}])
def test_added_fields_do_not_relax_ups_required_fields_or_values(data):
    with pytest.raises(client.Error, match="UPS"):
        receive("ups_shutdown", [{"ups_shutdown": {**data, "future": "allowed"}, "future": "allowed"}])


@pytest.mark.parametrize("action", sorted(client.PARITY_ACTIONS))
def test_parity_actions_sign_and_verify_through_the_real_helper(helper, settings, action):
    helper.key = KEY.encode()
    helper.cfg.update(enabled=["parity"], peer_uids=[os.getuid()])
    helper.platform.ensure_safe = AsyncMock()
    helper.resolve = AsyncMock(return_value=["/usr/local/sbin/mdcmd", "fixture"])

    async def run(argv, emit):
        await emit({"out": "one"})
        await emit({"out": "two"})
        await emit({"truncated": True})
        return 7

    helper.run = run
    helper.verify = Mock(wraps=helper.verify)

    async def go():
        server = await asyncio.start_unix_server(helper.client, path=settings.socket)
        async with server:
            result = await client.act(settings, action, {})
            assert result.rc == 7 and result.lines == ["one", "two"] and result.truncated and result.secs >= 0

    asyncio.run(go())
    body = json.loads(helper.verify.call_args.args[0])
    assert body["action"] == action and body["args"] == {} and body["protocol"] == client.PROTOCOL


@pytest.mark.parametrize("action,args", [("vm.start", {}), ("tasks", {}), ("parity.reboot", {}),
                                        ("parity.check", {"name": "x"}), ("parity.pause", [])])
def test_action_allowlist_and_argument_shapes_are_checked_before_connecting(settings, monkeypatch, action, args):
    connect = AsyncMock()
    monkeypatch.setattr(client.asyncio, "open_unix_connection", connect)
    with pytest.raises(client.Error, match="action or arguments"):
        asyncio.run(client.act(settings, action, args))
    connect.assert_not_awaited()


def action_receive(messages):
    async def go():
        reader = asyncio.StreamReader(limit=client.MAX_RESPONSE)
        reader.feed_data(b"".join(json.dumps(value).encode() + b"\n" for value in messages))
        reader.feed_eof()
        return await client._action_receive(reader)

    return asyncio.run(go())


def test_empty_action_output_and_nonzero_completion_are_results():
    assert action_receive([{"done": -9, "secs": 1.25}]) == client.Result(-9, [], False, 1.25)


@pytest.mark.parametrize("messages,reason", [
    ([{"error": "busy"}], "busy"), ([{"error": "secret"}], "refused"),
    ([[]], "malformed"), ([{"out": 1}], "malformed"), ([{"truncated": 1}], "malformed"),
    ([{"truncated": True}, {"out": "late"}], "malformed"),
    ([{"truncated": True}, {"truncated": True}], "malformed"),
    ([{"done": True, "secs": 0}], "malformed"), ([{"done": 0, "secs": -1}], "malformed"),
    ([{"done": 2**32, "secs": 0}], "malformed"), ([{"done": 0, "secs": 0}, {"out": "extra"}], "malformed"),
    ([{"out": "x" * (client.ACTION_LINE + 1)}], "oversize"),
    ([{"out": "x"}] * (client.ACTION_LINES + 1), "oversize"),
])
def test_action_stream_rejects_malformed_or_excess_output(messages, reason):
    with pytest.raises(client.Error) as error:
        action_receive(messages)
    assert error.value.reason == reason and "secret" not in str(error.value)


def test_action_total_size_bound(monkeypatch):
    monkeypatch.setattr(client, "MAX_RESPONSE", 20)
    with pytest.raises(client.Error) as error:
        action_receive([{"out": "a"}, {"out": "b"}])
    assert error.value.reason == "oversize"


def test_action_peer_and_timeout_use_the_same_connection_guards(settings, monkeypatch):
    output = writer(uid=10001)
    monkeypatch.setattr(client.asyncio, "open_unix_connection", AsyncMock(return_value=(None, output)))
    with pytest.raises(client.Error) as error:
        asyncio.run(client.act(settings, "parity.check", {}))
    assert error.value.reason == "refused"
    output.close.assert_called_once()
    output.write.assert_not_called()

    async def slow(*_args, **_kwargs):
        await asyncio.sleep(10)

    monkeypatch.setattr(client.asyncio, "open_unix_connection", slow)
    monkeypatch.setattr(client, "ACTION_TIMEOUT", 0.001)
    with pytest.raises(client.Error) as error:
        asyncio.run(client.act(settings, "parity.cancel", {}))
    assert error.value.reason == "timeout"


def test_action_protocol_mismatch_is_validated_the_same_way_as_readonly():
    with pytest.raises(client.ProtocolMismatch) as error:
        action_receive([{"error": "protocol mismatch", "expected": 2, "received": client.PROTOCOL}])
    assert (error.value.expected, error.value.received) == (client.PROTOCOL, 2)


@pytest.mark.parametrize("raw,reason", [(b"x" * 200 + b"\n", "oversize"), (b"bad\n", "malformed"),
                                       (b"", "malformed"), (b'{"out":1,"out":2}\n', "malformed")])
def test_action_transport_never_returns_partial_or_unparsed_output(settings, monkeypatch, raw, reason):
    async def go():
        reader = asyncio.StreamReader(limit=100)
        reader.feed_data(raw)
        reader.feed_eof()
        output = writer(uid=0)
        monkeypatch.setattr(client.asyncio, "open_unix_connection", AsyncMock(return_value=(reader, output)))
        with pytest.raises(client.Error) as error:
            await client.act(settings, "parity.pause", {})
        assert error.value.reason == reason
        output.close.assert_called_once()

    asyncio.run(go())


@pytest.mark.parametrize("action", sorted(client.VM_ACTIONS))
def test_vm_actions_use_real_verification_and_uuid_resolution(helper, settings, action):
    helper.key = KEY.encode()
    helper.cfg.update(enabled=["vm"], peer_uids=[os.getuid()])
    helper.platform.ensure_safe = AsyncMock()
    uuid = "12345678-1234-1234-1234-123456789012"
    helper.query = AsyncMock(side_effect=[["Guest VM"], [uuid], ["Guest VM"]])
    helper.run = AsyncMock(return_value=0)
    helper.verify = Mock(wraps=helper.verify)

    async def go():
        server = await asyncio.start_unix_server(helper.client, path=settings.socket)
        async with server:
            result = await client.act(settings, action, {"name": "Guest VM"})
            assert result.rc == 0 and result.lines == [] and not result.truncated

    asyncio.run(go())
    verbs = {"start": "start", "shutdown": "shutdown", "restart": "reboot", "pause": "suspend",
             "resume": "resume", "force-stop": "destroy"}
    assert helper.run.await_args.args[0] == ["/usr/bin/virsh", verbs[action.split(".")[1]], uuid]
    signed = json.loads(helper.verify.call_args.args[0])
    assert signed["action"] == action and signed["args"] == {"name": "Guest VM"}


@pytest.mark.parametrize("name", ["x", "x" * 128, "Guest VM", "vm-1_2.d", "a'b`c", " leading space "])
def test_vm_target_names_follow_the_helpers_exact_rule(settings, monkeypatch, name):
    exchange = AsyncMock(return_value=client.Result(0, [], False, 0))
    monkeypatch.setattr(client, "_exchange", exchange)
    assert asyncio.run(client.act(settings, "vm.start", {"name": name})).rc == 0
    assert exchange.await_args.args[:3] == (settings, "vm.start", {"name": name})


@pytest.mark.parametrize("args", [{}, {"name": "x", "extra": 1}, {"other": "x"}, {"name": None}, {"name": 1},
                                  {"name": ""}, {"name": "x" * 129}, {"name": "-x"}, {"name": "."},
                                  {"name": ".."}, {"name": "../x"}, {"name": "x/y"}, {"name": "x\n"},
                                  {"name": "x\r"}, {"name": "x\t"}, {"name": "x\0"}, {"name": "x\x7f"}])
def test_vm_bad_names_or_argument_shapes_never_connect(settings, monkeypatch, args):
    exchange = AsyncMock()
    monkeypatch.setattr(client, "_exchange", exchange)
    with pytest.raises(client.Error) as error:
        asyncio.run(client.act(settings, "vm.start", args))
    assert error.value.reason == "other"
    exchange.assert_not_awaited()


@pytest.mark.parametrize("action,args", [("vm.destroy", {"name": "x"}), ("vm.exec", {"name": "x"}),
                                        ("container.start", {"name": "x"}), ([], {}),
                                        ("parity.check", {"name": "x"}), ("vm.start", None)])
def test_extended_action_set_still_refuses_every_other_operation(settings, monkeypatch, action, args):
    exchange = AsyncMock()
    monkeypatch.setattr(client, "_exchange", exchange)
    with pytest.raises(client.Error):
        asyncio.run(client.act(settings, action, args))
    exchange.assert_not_awaited()


def test_every_exchange_logs_one_debug_outcome_without_path_or_key(settings, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, "shazzzbot")
    with pytest.raises(client.Error):
        asyncio.run(client.request(settings, "tasks"))
    monkeypatch.setattr(asyncio, "open_unix_connection", AsyncMock(return_value=(None, writer(uid=10001))))
    with pytest.raises(client.Error):
        asyncio.run(client.request(settings, "hello"))
    monkeypatch.setattr(asyncio, "open_unix_connection", AsyncMock(side_effect=OSError("no errno")))
    with pytest.raises(client.Error):
        asyncio.run(client.request(settings, "tasks"))
    monkeypatch.setattr(client, "_receive", AsyncMock(return_value={"ok": 1}))
    monkeypatch.setattr(asyncio, "open_unix_connection", AsyncMock(return_value=(None, writer(uid=0))))
    assert asyncio.run(client.request(settings, "tasks")) == {"ok": 1}
    monkeypatch.setattr(client, "_receive", AsyncMock(side_effect=RuntimeError("x")))
    with pytest.raises(RuntimeError):
        asyncio.run(client.request(settings, "tasks"))
    monkeypatch.delenv(settings.key_env)
    with pytest.raises(client.Error):
        asyncio.run(client.request(settings, "tasks"))
    assert [re.sub(r" in \d+ ms$", "", r.getMessage()) for r in caplog.records] == [
        "helper tasks unreachable ENOENT", "helper hello refused peer not root", "helper tasks unreachable",
        "helper tasks answered", "helper tasks raised", "helper tasks other key"]
    assert settings.socket not in caplog.text and KEY not in caplog.text


def test_invalid_public_calls_log_fixed_reasons_without_the_supplied_values(settings, caplog):
    with caplog.at_level(logging.DEBUG, logger="shazzzbot"):
        with pytest.raises(client.Error):
            asyncio.run(client.request(settings, "private-input"))
        with pytest.raises(client.Error):
            asyncio.run(client.request(settings, []))  # type: ignore[arg-type]
        with pytest.raises(client.Error):
            asyncio.run(client.act(settings, "vm.start", {"name": "private-input/invalid"}))
    assert [r.getMessage() for r in caplog.records] == [
        "helper request refused: invalid action", "helper request refused: invalid action",
        "helper action refused: invalid action or arguments"]
    assert "private-input" not in caplog.text


def test_telemetry_lines_stay_capped_even_behind_a_larger_stream_limit():
    async def go():
        reader = asyncio.StreamReader(limit=client.MAX_TELEMETRY * 2)
        reader.feed_data(b" " * (client.MAX_TELEMETRY + 1) + b"\n")
        reader.feed_eof()
        with pytest.raises(client.Error) as caught:
            await client._receive(reader, "telemetry")
        assert caught.value.reason == "oversize"

    asyncio.run(go())
