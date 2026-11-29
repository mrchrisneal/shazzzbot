import asyncio
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from shazzzbot import events, panel, unraidapi
from shazzzbot import unraidapi_models as models
from shazzzbot.unraidapi import Error, Operation, settings
from tests.test_unraidapi_client import KEY, client

NOW = datetime(2026, 11, 20, 12, tzinfo=UTC).timestamp()
ORIGIN = settings("https://unraid.example")


def info(*, boot="2026-11-20T02:00:00-08:00", speed=2500):
    return {"versions": {"core": {"unraid": "7.3.3", "api": "4.37.5-2"}},
            "os": {"hostname": "fixture-unraid", "uptime": boot},
            "primaryNetwork": {"name": "br0", "speed": speed}}


def metrics(*, cpu=0, cores=None, total="16777216", available=0):
    return {"cpu": {"percentTotal": cpu, "cpus": [{"percentTotal": 1.5}] if cores is None else cores},
            "memory": {"total": total, "available": available}}


def interface(name="br0", *, age=0, **fields):
    stamp = datetime.fromtimestamp(NOW - age, UTC).isoformat()
    return {"name": name, "lastUpdated": stamp, "bytesReceived": str(2**64 - 1), "bytesSent": 2**53 + 1,
            "rxSec": 0, "txSec": 250000.25, **fields}


@pytest.fixture
def clock(monkeypatch):
    result = SimpleNamespace(steady=0.0, wall=NOW)
    monkeypatch.setattr(unraidapi, "time", SimpleNamespace(monotonic=lambda: result.steady, time=lambda: result.wall))
    monkeypatch.setenv("UNRAID_API_KEY", KEY)
    return result


@pytest.mark.parametrize(("raw", "at", "uptime"), [
    ("1970-01-01T00:00:00Z", 0.0, int(NOW)),
    ("2026-11-20T02:00:00-08:00", NOW - 7200, 7200),
    ("2026-11-20T10:00:00.125+00:00", NOW - 7199.875, 7199),
    ("2026-11-20T12:00:00+00:00", NOW, 0),
    ("2026-11-20T12:00:01+00:00", NOW + 1, None),
    (None, None, None),
])
def test_info_keeps_iso_boot_time_and_calculates_elapsed_seconds(raw, at, uptime):
    parsed = models.parse_info(info(boot=raw))
    assert parsed == models.Info("fixture-unraid", "7.3.3", "4.37.5-2", at, "br0", 2500)
    assert parsed.uptime_s(NOW) == uptime


@pytest.mark.parametrize("raw", [
    "1970-01-01T00:00:00+00:60", "1970-01-01T00:00:00+24:00", "1969-12-31T23:59:59Z",
    "2026-02-30T00:00:00Z", "2026-11-20T12:00:00", "2026-11-20", 0, "0", True,
])
def test_info_refuses_non_iso_or_invalid_boot_times(raw):
    with pytest.raises(ValueError, match="^invalid API timestamp$"):
        models.parse_info(info(boot=raw))


@pytest.mark.parametrize("speed", [None, 0, -1])
def test_info_keeps_unknown_link_speed_absent(speed):
    assert models.parse_info(info(speed=speed)).speed_mbps is None


def test_info_preserves_schema_nulls_but_refuses_missing_required_fields():
    raw = {"versions": {"core": {"unraid": None, "api": None}},
           "os": {"hostname": None, "uptime": None}, "primaryNetwork": None}
    assert models.parse_info(raw) == models.Info(None, None, None, None, None, None)
    del raw["primaryNetwork"]
    with pytest.raises(ValueError, match="missing API fields"):
        models.parse_info(raw)


@pytest.mark.parametrize("speed", [True, 2.5, "2500 Mbps", "2500", 2**31])
def test_info_rejects_link_speed_with_wrong_type_units_or_range(speed):
    with pytest.raises(ValueError, match="invalid API link speed"):
        models.parse_info(info(speed=speed))


def test_metrics_keeps_measured_zero_bigint_and_null_separate():
    assert models.parse_metrics(metrics(total=str(2**64 - 1))) == models.Metrics(0.0, (1.5,), 2**64 - 1, 0)
    assert models.parse_metrics({"cpu": None, "memory": None}) == models.Metrics(None, None, None, None)


@pytest.mark.parametrize("raw", [
    metrics(total=False), metrics(total="16 GiB"), metrics(total=2**64), metrics(total=1.0),
    metrics(total="-1"), metrics(total="1e6"), metrics(total=0), metrics(total=3, available=4),
    metrics(cpu=1.01e2), metrics(cpu=True), metrics(cpu="7%"), metrics(cpu=float("inf")),
    metrics(cores=[{"percentTotal": float("nan")}]), metrics(cores=[{"percentTotal": -1}]),
    metrics(cores=[{"percentTotal": 0.0}] * 257), metrics(cores=[None]), {"cpu": None}, [],
])
def test_metrics_rejects_bad_values_and_caps_the_core_list(raw):
    with pytest.raises(ValueError):
        models.parse_metrics(raw)


def test_network_preserves_counters_and_age_boundaries():
    parsed, = models.parse_network({"network": [interface()]})
    assert parsed == models.Network("br0", 2**64 - 1, 2**53 + 1, 0.0, 250000.25, NOW)
    assert parsed.fresh(NOW + 30) and not parsed.fresh(NOW + 30.01)
    assert parsed.fresh(NOW - 5) and not parsed.fresh(NOW - 5.01)
    assert models.parse_network({"network": []}) == ()


@pytest.mark.parametrize("raw", [
    {"network": None}, {"network": [interface(), interface()]},
    {"network": [interface(name=f"dev{i}") for i in range(257)]},
    {"network": [interface(name="x" * 41)]}, {"network": [interface(name="br 0")]},
    {"network": [interface(bytesReceived=2**64)]}, {"network": [interface(bytesSent=True)]},
    {"network": [interface(rxSec=-0.1)]}, {"network": [interface(txSec="250 kB/s")]},
    {"network": [interface(lastUpdated="2026-11-20T12:00:00")]},
])
def test_network_rejects_ambiguous_or_bad_records(raw):
    with pytest.raises(ValueError):
        models.parse_network(raw)


def test_cache_reuses_valid_typed_data_and_refreshes_on_monotonic_cadence(monkeypatch, clock):
    async def exercise():
        async with client(ORIGIN) as api:
            query = AsyncMock(side_effect=[metrics(cpu=1), info(), metrics(cpu=2)])
            monkeypatch.setattr(api, "_query", query)
            first = await api.metrics()
            assert first.cpu_pct == 1
            clock.wall += 120
            clock.steady = 9.5
            assert await api.metrics() is first
            assert (await api.info()).api_version == "4.37.5-2"
            clock.steady = 10
            assert (await api.metrics()).cpu_pct == 2
            assert [call.args[0] for call in query.await_args_list] == [
                Operation.METRICS, Operation.INFO, Operation.METRICS,
            ]

    asyncio.run(exercise())


def test_cache_drops_expired_values_even_when_the_next_poll_is_later(monkeypatch, clock):
    monkeypatch.setitem(unraidapi.POLICY, Operation.METRICS, (60, 25))

    async def exercise():
        async with client(ORIGIN) as api:
            query = AsyncMock(return_value=metrics())
            monkeypatch.setattr(api, "_query", query)
            assert (await api.metrics()).cpu_pct == 0
            clock.steady = 25
            assert (await api.metrics()).cpu_pct == 0
            clock.steady = 26
            with pytest.raises(Error, match="^stale$"):
                await api.metrics()
            query.assert_awaited_once()
            clock.steady = 60
            assert (await api.metrics()).cpu_pct == 0
            assert query.await_count == 2

    asyncio.run(exercise())


def test_cache_clears_success_on_refusal_and_resets_backoff_on_recovery(monkeypatch, clock):
    async def exercise():
        async with client(ORIGIN) as api:
            query = AsyncMock(side_effect=[
                metrics(cpu=1), Error("refused", 403), Error("refused", 200, 1), metrics(cpu=2),
                Error("unavailable", 503), metrics(cpu=3),
            ])
            monkeypatch.setattr(api, "_query", query)
            assert (await api.metrics()).cpu_pct == 1
            for steady, count, status, errors in ((10, 2, 403, None), (19, 2, 403, None), (20, 3, 200, 1),
                                                   (39, 3, 200, 1)):
                clock.steady = steady
                with pytest.raises(Error, match="^refused$") as refused:
                    await api.metrics()
                assert (refused.value.status, refused.value.count) == (status, errors)
                assert query.await_count == count
            clock.steady = 40
            assert (await api.metrics()).cpu_pct == 2
            clock.steady = 50
            with pytest.raises(Error, match="^unavailable$"):
                await api.metrics()
            clock.steady = 60
            assert (await api.metrics()).cpu_pct == 3
            assert query.await_count == 6

    asyncio.run(exercise())


def test_cache_limits_backoff_to_five_minutes(monkeypatch, clock):
    async def exercise():
        async with client(ORIGIN) as api:
            query = AsyncMock(side_effect=Error("timeout"))
            monkeypatch.setattr(api, "_query", query)
            for attempt, delay in enumerate((60, 120, 240, 300, 300), 1):
                with pytest.raises(Error, match="^timeout$"):
                    await api.info()
                clock.steady += delay - 1
                with pytest.raises(Error, match="^timeout$"):
                    await api.info()
                assert query.await_count == attempt
                clock.steady += 1
            with pytest.raises(Error, match="^timeout$"):
                await api.info()
            assert query.await_count == 6

    asyncio.run(exercise())


def test_network_refuses_stale_and_future_rows_on_each_read(monkeypatch, clock):
    async def exercise():
        async with client(ORIGIN) as api:
            query = AsyncMock(side_effect=[
                {"network": [interface("br0", age=29), interface("old", age=31), interface("future", age=-6)]},
                {"network": [interface("br0", age=-50)]},
                {"network": []},
            ])
            monkeypatch.setattr(api, "_query", query)
            assert [row.name for row in await api.network()] == ["br0"]
            clock.wall += 2
            clock.steady = 2
            with pytest.raises(Error, match="^stale$"):
                await api.network()
            query.assert_awaited_once()
            clock.wall = NOW
            with pytest.raises(Error, match="^stale$"):
                await api.network()
            clock.steady = 10
            with pytest.raises(Error, match="^stale$"):
                await api.network()
            clock.steady = 20
            assert await api.network() == ()
            assert query.await_count == 3

    asyncio.run(exercise())


def test_cache_rejects_reflected_keys_and_does_not_cache_bad_input(monkeypatch, clock, caplog):
    raw = info()
    raw["os"]["hostname"] = KEY

    async def exercise():
        async with client(ORIGIN) as api:
            query = AsyncMock(side_effect=[raw, {"network": [interface("prefix-" + KEY)]}])
            monkeypatch.setattr(api, "_query", query)
            for read in (api.info, api.network):
                for _ in range(2):
                    with pytest.raises(Error, match="^malformed$") as error:
                        await read()
                    assert KEY not in str(error.value)
            assert query.await_count == 2

    with caplog.at_level(logging.DEBUG, "shazzzbot.unraidapi"):
        asyncio.run(exercise())
    assert KEY not in caplog.text and caplog.text.count("data rejected (malformed)") == 2


def test_concurrent_waiters_share_refresh_and_cancel_independently(monkeypatch, clock):
    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()

        async def response(operation):
            assert operation is Operation.METRICS
            entered.set()
            await release.wait()
            return metrics(cpu=11)

        async with client(ORIGIN) as api:
            query = AsyncMock(side_effect=response)
            monkeypatch.setattr(api, "_query", query)
            first = asyncio.create_task(api.metrics())
            await asyncio.wait_for(entered.wait(), timeout=2)
            second = asyncio.create_task(api.metrics())
            try:
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
                release.set()
                assert (await asyncio.wait_for(second, timeout=2)).cpu_pct == 11
                query.assert_awaited_once_with(Operation.METRICS)
            finally:
                release.set()

    asyncio.run(exercise())


def test_close_cancels_inflight_refresh_and_rejects_new_reads(monkeypatch, clock):
    async def exercise():
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def response(_operation):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        async with client(ORIGIN) as api:
            monkeypatch.setattr(api, "_query", response)
            pending = asyncio.create_task(api.info())
            await asyncio.wait_for(started.wait(), timeout=2)
            await api.aclose()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert cancelled.is_set() and api._http.closed
            with pytest.raises(Error, match="^unavailable$"):
                await api.info()

    asyncio.run(exercise())


def disk(name="disk1", kind="DATA", **fields):
    return {"name": name, "type": kind, "device": "/dev/sdb", "status": "DISK_OK", "color": "GREEN_ON",
            "rotational": True, "fsSize": "1000", "fsFree": 400, "numErrors": 0, **fields}


def inventory(**fields):
    return {"state": "STARTED", "disks": [disk()], "parities": [], "caches": [], "bootDevices": [], **fields}


def parity(status="RUNNING", **fields):
    return {"parityCheckStatus": {"status": status, "progress": 42, "running": None, "paused": None,
                                  "correcting": None, **fields}}


def notice(key="event-1", **fields):
    return {"id": key, "title": "Array", "subject": "Read finished", "importance": "INFO",
            "timestamp": "2026-11-20T12:00:00Z", **fields}


def test_api_array_keeps_missing_or_emulated_disks_and_skips_empty_slots():
    raw = inventory(
        parities=[disk("parity", "PARITY"), disk(None, "PARITY", color="GREY_OFF")],
        disks=[disk(), disk("disk2", status="DISK_NP_DSBL", color="YELLOW_ON"),
               disk("disk3", device=None, status="DISK_NP_MISSING", color="RED_OFF", fsSize=None, fsFree=None),
               disk("disk4", status="DISK_NP", color=None), disk(None, device=None, status=None, color=None)],
        caches=[disk("fast2", "CACHE"), disk("fast22", "CACHE", rotational=None)],
        bootDevices=[disk("flash", "FLASH", device="/dev/sda")],
    )
    array = models.parse_array(raw)
    assert array.name is None and array.version is None and array.mover is None
    assert array.parity == models.unknown_parity()
    assert [(d.name, d.kind, d.color) for d in array.disks] == [
        ("parity", "Parity", "green-on"), ("disk1", "Data", "green-on"), ("disk2", "Data", "yellow-on"),
        ("disk3", "Data", "red-off"), ("fast2", "Cache", "green-on"), ("fast22", "Cache", "green-on"),
        ("flash", "Flash", "green-on"),
    ]
    assert all(d.pool is None and d.temp is None and d.smart is None for d in array.disks)
    assert array.disks[0].size_kb is None and array.disks[0].free_kb is None
    assert array.disks[1].device == "sdb" and array.disks[3].device is None
    assert array.disks[-2].rotational is None
    assert array.usage is None and array.capacities == [("Array", None), ("Pools", None)]


def test_api_array_preserves_data_disk_totals_and_uses_the_selected_temperature_projection():
    raw = inventory(disks=[disk(temp=0), disk("disk2", temp=None, fsSize=100, fsFree="10")])
    array = models.parse_array(raw, with_temperature=True)
    assert array.usage == (690, 1100)
    assert [d.temp for d in array.disks] == [0, None]
    assert models.parse_array(raw).disks[0].temp is None


@pytest.mark.parametrize("raw", [
    inventory(state="UNKNOWN"),
    inventory(disks=None),
    inventory(disks=[disk(name=None)]),
    inventory(disks=[disk(kind="CACHE")]),
    inventory(disks=[disk(), disk()], caches=[]),
    inventory(disks=[disk()], caches=[disk("disk1", "CACHE")]),
    inventory(disks=[disk(name=f"disk{i}") for i in range(64)], caches=[disk("fast", "CACHE")]),
    inventory(disks=[disk(device="/dev/../sdb")]),
    inventory(disks=[disk(color="FAKE")]),
    inventory(disks=[disk(status="FAKE")]),
    inventory(disks=[disk(rotational=1)]),
    inventory(disks=[disk(numErrors=-1)]),
    inventory(disks=[disk(fsSize="1TB")]),
])
def test_api_array_rejects_bad_or_ambiguous_inventory(raw):
    with pytest.raises(ValueError):
        models.parse_array(raw)


@pytest.mark.parametrize(("status", "running", "paused"), [
    ("NEVER_RUN", False, False), ("RUNNING", True, False), ("PAUSED", True, True),
    ("COMPLETED", False, False), ("CANCELLED", False, False), ("FAILED", False, False),
])
def test_api_parity_display_uses_the_enum_when_nullable_flags_are_absent(status, running, paused):
    parsed = models.parse_parity(parity(status, correcting=True))
    assert (parsed.running, parsed.paused, parsed.pct, parsed.correcting) == (running, paused, 42, None)
    assert parsed.label == "Array operation"
    assert parsed.action is parsed.speed_mbs is parsed.started is parsed.last_end is None
    assert parsed.last_exit is parsed.last_errors is parsed.eta_s is parsed.resync_pos is parsed.resync is None


@pytest.mark.parametrize("raw", [
    {"parityCheckStatus": None}, parity("UNKNOWN"), parity("PAUSED", paused=False),
    parity("RUNNING", running=False), parity("COMPLETED", running=True), parity(running=1),
    parity(correcting="true"), parity(progress=True), parity(progress=101), parity(progress=-1),
])
def test_api_parity_refuses_invalid_or_contradictory_state(raw):
    with pytest.raises(ValueError):
        models.parse_parity(raw)


def test_api_parity_keeps_unknown_progress_and_accepts_matching_flags():
    result = models.parse_parity(parity("PAUSED", running=True, paused=True, progress=None))
    assert result.running and result.paused and result.pct is None


def test_api_events_clean_text_sort_ties_and_skip_bad_records():
    clean = notice("event-b", title="", subject=f"Started\n `safe` \x1b[31m{KEY}\x1b[0m", importance="ALERT")
    tied = notice("event-a", importance="WARNING")
    rows = [clean, notice("older", timestamp="2026-11-20T02:00:00-08:00"), tied, clean,
            notice("bad-time", timestamp=None), notice("no-title", title=None),
            notice("no-subject", subject=" "), notice("unknown-level", importance="BAD")]
    result = models.parse_events({"list": rows}, secret=KEY)
    assert result == [
        events.Event(NOW, panel.WARNING, "Array: Read finished"),
        events.Event(NOW, panel.CRITICAL, "Unraid: Started 'safe' [redacted]"),
        events.Event(NOW - 7200, panel.FINE, "Array: Read finished"),
    ]
    assert KEY not in str(result) and "event-b" not in str(result)


@pytest.mark.parametrize("rows", [
    [{"title": "No id"}], [notice(None)], [notice(KEY)], [notice(), notice(subject="Conflicting")],
    [notice(f"event-{i}") for i in range(65)], None,
])
def test_api_archive_refuses_bad_identifiers_conflicts_and_oversize_pages(rows):
    with pytest.raises(ValueError):
        models.parse_events({"list": rows}, secret=KEY)


def test_api_archive_caps_display_after_sorting_and_keeps_empty_page_valid():
    rows = [notice(f"event-{i:02}", subject=str(i), timestamp=f"2026-11-20T12:00:{i:02}Z") for i in range(60)]
    result = models.parse_events({"list": rows})
    assert len(result) == events.MAX_SHOWN and result[0].text == "Array: 59" and result[-1].text == "Array: 40"
    assert models.parse_events({"list": []}) == []


def test_api_vm_inventory_uses_exact_names_and_all_schema_states():
    by_state = {"z": "RUNNING", " 5": "RUNNING", "paused": "PAUSED", "unknown": "NOSTATE", "idle": "IDLE",
                "shutdown": "SHUTDOWN", "off": "SHUTOFF", "crashed": "CRASHED", "suspended": "PMSUSPENDED"}
    actual = models.parse_vms({"domains": [{"name": name, "state": state} for name, state in by_state.items()]})
    assert actual == {"running": [" 5", "z"], "paused": ["paused"],
                      "stopped": ["crashed", "idle", "off", "shutdown", "suspended", "unknown"]}
    assert models.parse_vms(None) is None and models.parse_vms({"domains": None}) is None
    assert models.parse_vms({"domains": []}) == {"running": [], "paused": [], "stopped": []}


@pytest.mark.parametrize("rows", [
    [{"name": None, "state": "RUNNING"}], [{"name": KEY, "state": "PAUSED"}],
    [{"name": "vm", "state": "MISSING"}], [{"name": "vm\n1", "state": "RUNNING"}],
    [{"name": "vm", "state": "RUNNING"}, {"name": "vm", "state": "PAUSED"}],
    [{"name": str(i), "state": "RUNNING"} for i in range(201)],
])
def test_api_vms_reject_bad_names_states_and_inventory_size(rows):
    with pytest.raises(ValueError):
        models.parse_vms({"domains": rows}, secret=KEY)


def test_client_keeps_array_when_parity_is_unavailable_and_returns_independent_copies(monkeypatch, clock):
    async def exercise():
        async with client(ORIGIN) as api:
            query = AsyncMock(side_effect=[inventory(), Error("refused", 403)])
            monkeypatch.setattr(api, "_query", query)
            first = await api.array(models.parse_info(info()))
            assert first.name == "fixture-unraid" and first.version == "7.3.3"
            assert first.parity == models.unknown_parity()
            first.disks[0].name = "changed"
            first.parity.running = True
            again = await api.array(None)
            assert again.name is None and again.version is None
            assert again.disks[0].name == "disk1" and again.parity.running is None and query.await_count == 2

    asyncio.run(exercise())


def test_strict_readers_preserve_errors_and_share_the_convenience_methods_cache(monkeypatch, clock):
    async def exercise():
        async with client(ORIGIN) as api:
            query = AsyncMock(side_effect=[inventory(), Error("refused", 403),
                                           Error("unsupported", 200), {"domains": []}])
            monkeypatch.setattr(api, "_query", query)
            available = await api.inventory()
            available.disks[0].name = "changed"
            assert (await api.array(None)).disks[0].name == "disk1"
            with pytest.raises(Error) as parity_error:
                await api.parity()
            assert (parity_error.value.reason, parity_error.value.status) == ("refused", 403)
            with pytest.raises(Error, match="^unsupported$"):
                await api.archive(1)
            assert await api.events(1) is None
            assert await api.vm_inventory() == await api.vms() == {"running": [], "paused": [], "stopped": []}
            assert query.await_count == 4
            assert api.cached_until(Operation.ARRAY) == 35
            assert api.cached_until(Operation.PARITY_STATUS) is None
        assert api.cached_until(Operation.ARRAY) is None

    asyncio.run(exercise())


def test_client_selects_the_approved_array_projection_and_keeps_known_parity(monkeypatch, clock):
    async def exercise():
        async with client(ORIGIN) as api:
            query = AsyncMock(side_effect=[inventory(disks=[disk(temp=41)]), parity("PAUSED"), Error("unavailable")])
            monkeypatch.setattr(api, "_query", query)
            actual = await api.array(None, with_temperature=True)
            assert actual.disks[0].temp == 41 and actual.parity.paused
            assert await api.array(None) is None
            assert [call.args[0] for call in query.await_args_list] == [
                Operation.ARRAY_WITH_TEMPERATURE, Operation.PARITY_STATUS, Operation.ARRAY,
            ]

    asyncio.run(exercise())


def test_client_caps_events_per_caller_and_handles_failed_reads_and_empty_vms(monkeypatch, clock):
    async def exercise():
        async with client(ORIGIN) as api:
            query = AsyncMock(side_effect=[
                {"list": [notice("first"), notice("second")]}, {"domains": []}, Error("refused", 200, 1), None,
            ])
            monkeypatch.setattr(api, "_query", query)
            first = await api.events(1)
            assert len(first) == 1
            first.clear()
            assert len(await api.events(20)) == 2
            vms = await api.vms()
            assert vms == {"running": [], "paused": [], "stopped": []}
            vms["running"].append("changed")
            assert (await api.vms())["running"] == []
            clock.steady = 30
            assert await api.events(20) is None and await api.vms() is None

    asyncio.run(exercise())


@pytest.mark.parametrize("temp", ["41", True, 41.0, 2**31, -(2**31) - 1])
def test_api_disk_temperature_must_be_a_32_bit_integer(temp):
    raw = inventory(disks=[disk(temp=temp)])
    with pytest.raises(ValueError, match="invalid API disk temperature"):
        models.parse_array(raw, with_temperature=True)
    assert models.parse_array(raw).disks[0].temp is None
    assert models.parse_array(inventory(disks=[disk(temp=-(2**31))]), with_temperature=True).disks[0].temp == -(2**31)


def test_api_events_skip_a_notice_dated_outside_the_event_range():
    rows = [notice("pre-epoch", timestamp="1969-12-31T23:59:59Z"),
            notice("past-year-9999", timestamp="9999-12-31T23:59:59-23:59"), notice()]
    assert [e.text for e in models.parse_events({"list": rows}, secret=KEY)] == ["Array: Read finished"]
