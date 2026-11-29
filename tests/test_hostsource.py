import asyncio
from collections import Counter
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

from shazzzbot import helperclient, hostsource, unraidapi
from shazzzbot.host import Snapshot
from shazzzbot.unraidapi import DOCUMENTS, Error, Operation, settings
from shazzzbot.unraidapi_models import parse_telemetry
from tests.test_unraidapi_client import KEY, serve, tls
from tests.test_unraidapi_integration import fixture_response
from tests.test_unraidapi_models import ORIGIN, info, interface
from tests.test_unraidapi_models import clock as api_clock
from tests.test_unraidapi_telemetry import wire

__all__ = ["api_clock", "tls"]

HELPER = helperclient.Settings("/tmp/fixture.sock", "TEST_HELPER_KEY")
CORE_CHECKS = set(hostsource.CHECKS) - {Operation.ARCHIVE}


@pytest.fixture
def clock(api_clock, monkeypatch):
    monkeypatch.setattr(hostsource, "time", unraidapi.time)
    return api_clock


@pytest.mark.parametrize(("unraid", "api", "allowed"), [
    ("7.2.7", "4.99.0", False),
    ("7.2.8", "4.36.0", False),
    ("7.2.8", "4.36.1", True),
    ("7.2.10", "4.36.1-11", True),
    ("7.3.2", "4.99.0", False),
    ("7.3.3", "4.37.4-99", False),
    ("7.3.3", "4.37.5", True),
    ("7.3.3", "4.37.5-2", True),
    ("7.4.0", "4.37.4", False),
    ("7.4.0", "4.37.5", True),
    ("8.0.0", "5.0.0", True),
    ("7.3.3", "4.37.5-rc.2", False),
    ("7.3.3-rc.2", "4.37.5-2", False),
    ("7.3.3", "4.37.5-02", False),
    ("7.3.3", "4.37.5-1-2", False),
    ("7.3.3 ", "4.37.5", False),
    ("7.03.3", "4.37.5", False),
    (None, "4.37.5", False),
    ("7.3.3", None, False),
])
def test_stable_host_version_floors(unraid, api, allowed):
    assert hostsource.supported_versions(unraid, api) is allowed


def test_probe_requires_local_key_before_creating_a_session(monkeypatch):
    monkeypatch.delenv("UNRAID_API_KEY", raising=False)
    constructor = AsyncMock(side_effect=AssertionError("must not create a session"))
    monkeypatch.setattr(unraidapi.aiohttp, "ClientSession", constructor)
    with pytest.raises(Error, match="^invalid API key environment$"):
        asyncio.run(hostsource.ApiSource.start(ORIGIN))
    constructor.assert_not_called()


def test_startup_probes_fixed_roots_over_tls_and_reuses_the_cache(tls, clock):
    responses = fixture_response()
    seen = []

    async def handler(request):
        body = await request.json()
        op = Operation(body["operationName"])
        root, document = DOCUMENTS[op]
        assert body == {"operationName": op.value, "query": document}
        assert request.headers["x-api-key"] == KEY and request.path == "/graphql"
        seen.append(op)
        return web.json_response({"data": {root: responses[op]}})

    async def exercise():
        async with serve(tls, handler) as url:
            source = await hostsource.ApiSource.start(settings(url, tls_sha256=tls[2]), events=True)
            try:
                report = source.report()
                assert report.admitted and not report.telemetry
                assert (report.unraid_version, report.api_version) == ("7.3.3", "4.37.5-2")
                assert dict(report.checks) == {**dict.fromkeys((op.value for op in responses), "ok"),
                                               "Telemetry": "disabled"}
                assert source.latest_sample() == Snapshot.unavailable()
                sample = await source.sample()
                assert sample.cpu_pct == sample.net_rx_mbps == 0 and sample.ram_pct == 75
                assert source.latest_sample() == sample
                assert (await source.array()).parity.running
                assert len(await source.archive(1)) == 1
                assert await source.vms() == source.cached_vms()
                clock.steady = 25
                assert source.latest_sample() == sample
                clock.steady = 25.01
                assert source.latest_sample() == Snapshot.unavailable()
                assert source.cached_vms()["running"] == ["Win-11"]
                clock.steady = 35.01
                assert source.cached_vms() is None
                assert dict(source.report().checks)["Vms"] == "stale"
                report = source.report()
                checks = dict(report.checks)
                assert report.admitted and checks["Info"] == "ok"
                assert checks["Metrics"] == checks["Array"] == "stale"
                clock.steady = 120.01
                assert not source.report().admitted
                assert dict(source.report().checks)["Info"] == "stale"
            finally:
                await source.close()
            assert not source.report().admitted and source.cached_vms() is None

    asyncio.run(exercise())
    assert seen[0] is Operation.INFO
    assert Counter(seen) == dict.fromkeys(responses, 1)


def test_tls_failure_does_not_send_requests_or_probe_the_helper(tls, clock, monkeypatch):
    received = []
    request = AsyncMock()
    monkeypatch.setattr(helperclient, "request", request)

    async def handler(_request):
        received.append(True)
        return web.json_response({})

    async def exercise():
        async with serve(tls, handler) as url:
            source = await hostsource.ApiSource.start(settings(url, tls_sha256="00" * 32), helper=HELPER)
            try:
                report = source.report()
                assert not report.admitted and dict(report.checks)["Info"] == "tls"
                assert dict(report.checks)["Metrics"] == "unchecked"
                assert await source.sample() == Snapshot.unavailable()
            finally:
                await source.close()

    asyncio.run(exercise())
    assert not received
    request.assert_not_awaited()


def test_network_timestamp_limits_sample_and_doctor_before_cache_expiry(clock, monkeypatch):
    responses = fixture_response()
    responses[Operation.NETWORK]["network"] = [interface(age=29), interface("eth1")]

    async def query(_client, operation):
        return responses[operation]

    monkeypatch.setattr(unraidapi.Client, "_query", query)

    async def exercise():
        source = await hostsource.ApiSource.start(ORIGIN)
        try:
            sample = await source.sample()
            assert sample.net_rx_bytes is not None
            assert source.sample_deadline() == 1
            assert dict(source.report().checks)["Network"] == "ok"
            clock.steady += 2
            clock.wall += 2
            assert source.latest_sample() == Snapshot.unavailable()
            assert source.read_deadline(Operation.NETWORK) == 25
            assert dict(source.report().checks)["Network"] == "stale"
        finally:
            await source.close()

    asyncio.run(exercise())


def test_version_gate_retries_info_on_its_cadence_and_closes_after_denial(clock, monkeypatch):
    responses = fixture_response()
    minimum = info()
    below = info()
    below["versions"]["core"]["unraid"] = "7.3.2"
    sequence = iter([below, minimum, Error("refused", 403), minimum])
    seen = Counter()

    async def query(_self, operation):
        seen[operation] += 1
        result = next(sequence) if operation is Operation.INFO else responses[operation]
        if isinstance(result, Error):
            raise result
        return result

    monkeypatch.setattr(unraidapi.Client, "_query", query)

    async def exercise():
        source = await hostsource.ApiSource.start(ORIGIN)
        try:
            report = source.report()
            assert not report.admitted and report.unraid_version == "7.3.2"
            assert dict(report.checks)["Info"] == "unsupported version"
            assert await source.array() is None and await source.sample() == Snapshot.unavailable()
            assert seen == {Operation.INFO: 1}
            clock.steady = 60
            assert (await source.sample()).cpu_pct == 0
            assert (await source.vms())["running"] == ["Win-11"]
            clock.steady = 120
            assert await source.array() is None
            assert source.latest_sample() == Snapshot.unavailable() and source.cached_vms() is None
            assert await source.sample() == Snapshot.unavailable()
            assert dict(source.report().checks)["Info"] == "refused"
            assert not seen[Operation.ARRAY] and not seen[Operation.PARITY_STATUS]
            clock.steady = 180
            assert (await source.sample()).cpu_pct == 0
        finally:
            await source.close()

    asyncio.run(exercise())
    assert seen[Operation.INFO] == 4


def test_probe_distinguishes_absence_from_denial_and_keeps_good_inventory(clock, monkeypatch):
    responses = fixture_response()
    responses[Operation.METRICS] = {"cpu": None, "memory": None}
    responses[Operation.NETWORK] = {"network": []}
    responses[Operation.VMS] = None
    responses[Operation.ARCHIVE] = {"list": []}

    async def query(_self, op):
        if op is Operation.PARITY_STATUS:
            raise Error("refused", 403)
        return responses[op]

    monkeypatch.setattr(unraidapi.Client, "_query", query)

    async def exercise():
        source = await hostsource.ApiSource.start(ORIGIN, events=True)
        try:
            assert dict(source.report().checks) == {
                "Info": "ok", "Metrics": "missing", "Network": "missing", "Array": "ok",
                "ParityStatus": "refused", "Vms": "missing", "Archive": "ok", "Telemetry": "disabled",
            }
            sample = await source.sample()
            assert sample.ram_pct is sample.cpu_pct is sample.net_rx_mbps is None and sample.uptime_s == 7200
            array = await source.array()
            assert array.disks[0].name == "disk1" and array.parity.running is None
            assert await source.archive(1) == [] and await source.vms() is None
        finally:
            await source.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("available", [False, True])
def test_helper_telemetry_selection_stays_fixed_after_startup(clock, monkeypatch, available):
    responses = fixture_response()
    query = AsyncMock(side_effect=lambda op: responses[op])
    monkeypatch.setattr(unraidapi.Client, "_query", query)
    reading = parse_telemetry(wire())
    advanced = replace(reading, cpu=tuple(tuple(value + 1 for value in row) for row in reading.cpu))
    denied = helperclient.Error("fixture private response", reason="refused")
    helper = AsyncMock(side_effect=[reading, reading, advanced, denied, advanced] if available else [denied])
    monkeypatch.setattr(helperclient, "request", helper)

    async def exercise():
        source = await hostsource.ApiSource.start(ORIGIN, helper=HELPER)
        try:
            assert source.report().telemetry is available
            assert dict(source.report().checks)["Telemetry"] == ("ok" if available else "refused")
            assert KEY not in repr(source.report()) and "fixture private response" not in repr(source.report())
            assert await source.archive(1) is None
            clock.steady = 11
            result = await source.sample()
            if available:
                assert result.cpu_pct is None and result.ram_pct == 75
                clock.steady = 22
                assert (await source.sample()).cpu_pct == 75
                clock.steady = 33
                assert await source.sample() == Snapshot.unavailable()
                assert dict(source.report().checks)["Telemetry"] == "refused"
                clock.steady = 44
                recovery = await source.sample()
                assert recovery.cpu_pct is None and recovery.ram_pct == 75
            else:
                assert result.cpu_pct == 0
        finally:
            await source.close()

    asyncio.run(exercise())
    assert helper.await_count == (5 if available else 1)
    assert sum(call.args == (Operation.METRICS,) for call in query.await_args_list) == (1 if available else 2)
    assert {call.args[0] for call in query.await_args_list} == CORE_CHECKS


def test_probe_deadline_drains_shielded_reads_and_keeps_completed_checks(clock, monkeypatch):
    responses = fixture_response()
    cancelled = set()
    stalled = {Operation.ARRAY, Operation.PARITY_STATUS, Operation.VMS}
    waiting = True

    async def query(_self, op):
        if waiting and op in stalled:
            try:
                await asyncio.Future()
            finally:
                cancelled.add(op)
        return responses[op]

    monkeypatch.setattr(hostsource, "PROBE_TIMEOUT", 0.1)
    monkeypatch.setattr(unraidapi.Client, "_query", query)

    async def exercise():
        nonlocal waiting
        source = await hostsource.ApiSource.start(ORIGIN)
        try:
            assert cancelled == stalled
            report = dict(source.report().checks)
            assert report["Info"] == report["Metrics"] == "ok"
            assert all(report[op.value] == "unchecked" for op in stalled)
            waiting = False
            assert (await source.array()).disks[0].name == "disk1"
            assert dict(source.report().checks)["Array"] == "ok"
        finally:
            await source.close()

    asyncio.run(exercise())


def test_startup_cancellation_closes_the_session_and_cancels_inflight_info(clock, monkeypatch):
    sessions = []
    factory = unraidapi.Client.from_env

    def capture(config):
        client = factory(config)
        sessions.append(client)
        return client

    async def exercise():
        entered, drained = asyncio.Event(), asyncio.Event()

        async def blocked(_self, op):
            assert op is Operation.INFO
            entered.set()
            try:
                await asyncio.Future()
            finally:
                drained.set()

        monkeypatch.setattr(unraidapi.Client, "from_env", capture)
        monkeypatch.setattr(unraidapi.Client, "_query", blocked)
        task = asyncio.create_task(hostsource.ApiSource.start(ORIGIN))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert sessions[0]._http.closed and drained.is_set()

    asyncio.run(exercise())


def test_samples_drop_failed_metrics_and_refuse_unbounded_network_freshness(clock, monkeypatch):
    responses = fixture_response()

    async def query(_client, operation):
        if operation == Operation.METRICS:
            raise Error("unavailable")
        return responses[operation]

    monkeypatch.setattr(unraidapi.Client, "_query", query)

    async def exercise():
        source = await hostsource.ApiSource.start(ORIGIN)
        try:
            sample = await source.sample()
            assert sample.cpu_pct is None and sample.net_rx_bytes is not None
            monkeypatch.setattr(source._client, "network_until", lambda iface: None)
            assert await source.sample() == Snapshot.unavailable()
        finally:
            await source.close()

    asyncio.run(exercise())


def test_array_observation_is_dropped_when_the_source_changes_mid_read(clock, monkeypatch):
    responses = fixture_response()
    holder = {}

    async def query(_client, operation):
        if operation == Operation.ARRAY and "source" in holder:
            holder["source"].generation += 1
        return responses[operation]

    monkeypatch.setattr(unraidapi.Client, "_query", query)

    async def exercise():
        source = await hostsource.ApiSource.start(ORIGIN)
        try:
            assert (await source.array_observation())[0] is not None
            holder["source"] = source
            clock.steady += 60
            clock.wall += 60
            assert await source.array_observation() == (None, None)
        finally:
            await source.close()

    asyncio.run(exercise())
