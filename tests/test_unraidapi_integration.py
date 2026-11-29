import asyncio
import io
import json
import os
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from aiohttp import web
from PIL import Image

from shazzzbot import bot as runtime
from shazzzbot import (
    events,
    helperclient,
    hostsource,
    panel,
    paritycmd,
    preview,
    previewdata,
    previewlog,
    renderbudget,
    unraid,
    unraidapi,
    view,
)
from shazzzbot.config import Config, Output
from shazzzbot.host import Snapshot
from shazzzbot.unraidapi import DOCUMENTS, Error, Operation, settings
from shazzzbot.unraidapi_models import MAX_CORES, MAX_DISKS, MAX_EVENTS, MAX_VMS, SnapshotBuilder, parse_telemetry
from tests.test_colour_dots import columns
from tests.test_helperclient import KEY as HELPER_KEY
from tests.test_helperclient import identity as helper_identity
from tests.test_helperclient import snapshot as helper_snapshot
from tests.test_image_widths import record_text
from tests.test_unraidapi_client import KEY, client, serve, tls
from tests.test_unraidapi_models import NOW, clock, disk, info, interface, inventory, metrics, notice, parity
from tests.test_unraidapi_telemetry import wire

__all__ = ["clock", "tls"]

DEMO = Path(__file__).resolve().parent.parent / "docs" / "demo"


def fixture_response(versions=("7.3.3", "4.37.5-2")):
    identity = info()
    identity["versions"]["core"] = dict(zip(("unraid", "api"), versions, strict=True))
    return {
        Operation.INFO: identity,
        Operation.METRICS: metrics(cpu=0, available=4 * 2**20),
        Operation.NETWORK: {"network": [interface("eth1", rxSec=125_000), interface()]},
        Operation.ARRAY: inventory(),
        Operation.PARITY_STATUS: parity("RUNNING"),
        Operation.ARCHIVE: {"list": [notice(subject=f"Fixture notification {KEY}")]},
        Operation.VMS: {"domains": [{"name": "Win-11", "state": "RUNNING"}]},
    }


@pytest.mark.parametrize("with_telemetry", [False, True])
@pytest.mark.parametrize("versions", [("7.2.8", "4.36.1"), ("7.3.3", "4.37.5-2")])
def test_adapter_replays_schema_fixtures_in_every_preview_mode(tls, clock, helper, tmp_path, monkeypatch,
                                                           with_telemetry, versions):
    responses = fixture_response(versions)
    seen = Counter()

    async def handler(request):
        body = await request.json()
        operation = Operation(body["operationName"])
        root, document = DOCUMENTS[operation]
        assert request.method == "POST" and request.path == "/graphql"
        assert request.headers["x-api-key"] == KEY and body["query"] == document
        seen[operation] += 1
        return web.json_response({"data": {root: responses[operation]}})

    async def exercise():
        builder = SnapshotBuilder()
        async with serve(tls, handler) as url, client(settings(url, tls_sha256=tls[2])) as api:
            identity = await api.info()
            metrics_data, network, array, archived, vms = await asyncio.gather(
                api.metrics(), api.network(), api.array(identity), api.events(20), api.vms())
            assert await api.info() is identity
        sample = builder.from_api(identity, metrics_data, network, now=clock.wall)
        assert sample.cpu_pct == sample.net_rx_mbps == 0 and sample.ram_pct == 75
        assert sample.net_rx_bytes == 2**64 - 1 and sample.net_tx_bytes == 2**53 + 1
        if with_telemetry:
            monkeypatch.setenv("TEST_HELPER_KEY", HELPER_KEY)
            socket = tmp_path / "helper.sock"
            helper.key = HELPER_KEY.encode("ascii")
            helper.cfg.update(enabled=["telemetry"], peer_uids=[os.getuid()])
            before, after = wire(), wire()
            after["cpu"] = [[value + 5 for value in row] for row in before["cpu"]]
            after["uptime"] += 10
            after["owners"][2][1] += 200
            helper.platform.read = AsyncMock(side_effect=[before, after])
            server = await asyncio.start_unix_server(helper.client, path=socket)
            async with server:
                helper_settings = helperclient.Settings(str(socket), "TEST_HELPER_KEY")
                first = builder.from_telemetry(await helperclient.request(helper_settings, "telemetry"), stamp=0)
                assert first.cpu_pct is None
                sample = builder.from_telemetry(await helperclient.request(helper_settings, "telemetry"), stamp=10)
            assert sample.cpu_pct == 75 and sample.apps_ram["VM: Win-11"] == 4
            assert sample.app_instances is None
        assert array.name == identity.hostname and array.version == identity.unraid_version
        assert (array.version, identity.api_version) == versions
        assert array.parity.running and array.usage == (600, 1000)
        assert all(paritycmd.refusal(array, action) == "state unavailable" for action in paritycmd.VERBS)
        assert vms == {"running": ["Win-11"], "paused": [], "stopped": []}
        assert len(archived) == 1 and KEY not in archived[0].text

        fixture = json.loads((DEMO / "snapshots.json").read_text())["sets"]["nohelper"][0]
        archive = {"enabled": True, "shown": 20, "archive_available": True,
                   "items": [event._asdict() for event in archived]}
        fixture.update(now=NOW, host_source="api", sections=["system", "disks", "events", "vms"],
                       snap=previewdata._plain(asdict(sample)), array=asdict(array), events=archive,
                       vms={"inventory": vms, "allow": [], "states": list(vms)})
        assert KEY in previewlog.secrets_of(None)
        return await previewdata.render(json.dumps(fixture, allow_nan=False), (DEMO / "demo.toml").read_text())

    rendered = asyncio.run(exercise())
    assert seen == dict.fromkeys(responses, 1)
    assert rendered["diagnostics"] == []
    frame = rendered["frame"]
    for mode in ("text", "rich"):
        parts = {part["key"]: json.dumps(part["embed"]) for packet in frame[mode] for part in packet}
        assert "fixture-unraid" in parts["system"] and "disk1" in parts["disks"]
        assert "Win-11" in parts["vms"] and "Fixture notification" in parts["events"]
        assert KEY not in parts["events"] and "event-1" not in parts["events"]
    for mode in ("image", "default"):
        parts = {part["key"]: part for packet in frame[mode] for part in packet}
        for key in ("system", "disks", "events", "vms"):
            with Image.open(io.BytesIO(parts[key]["png"])) as image:
                image.verify()


def test_failed_refresh_drops_stale_data_without_discarding_other_reads(tls, clock):
    responses = fixture_response()
    seen = Counter()

    async def handler(request):
        operation = Operation((await request.json())["operationName"])
        seen[operation] += 1
        root, _ = DOCUMENTS[operation]
        if seen[operation] == 2 and operation in {Operation.METRICS, Operation.PARITY_STATUS}:
            return web.json_response({"data": {root: responses[operation]}, "errors": [{"message": KEY}]})
        return web.json_response({"data": {root: responses[operation]}})

    async def exercise():
        async with serve(tls, handler) as url, client(settings(url, tls_sha256=tls[2])) as api:
            identity = await api.info()
            assert (await api.metrics()).cpu_pct == 0
            assert (await api.array(identity)).parity.running
            assert len(await api.events(20)) == 1
            clock.steady = 15
            clock.wall = NOW + 31
            for read, reason in ((api.metrics, "graphql"), (api.network, "stale")):
                with pytest.raises(Error) as failure:
                    await read()
                assert failure.value.reason == reason and KEY not in str(failure.value)
            array = await api.array(identity)
            assert array.disks[0].name == "disk1"
            assert array.parity.running is None and paritycmd.refusal(array, "cancel") == "state unavailable"
            assert len(await api.events(20)) == 1
            clock.steady = 24.99
            with pytest.raises(Error, match="^graphql$"):
                await api.metrics()
            clock.steady = 25
            assert (await api.metrics()).cpu_pct == 0

    asyncio.run(exercise())
    assert seen == {Operation.INFO: 1, Operation.METRICS: 3, Operation.ARRAY: 2, Operation.PARITY_STATUS: 2,
                    Operation.NETWORK: 1, Operation.ARCHIVE: 1}


def test_running_api_bot_and_preview_never_read_host_files_or_fall_back(tls, clock, tmp_path, monkeypatch):
    responses = fixture_response()
    denied = set()
    block_files = Mock(side_effect=AssertionError("API mode cannot read host files"))
    monkeypatch.setattr(runtime, "Host", block_files)
    monkeypatch.setattr(unraid, "read", block_files)
    monkeypatch.setattr(events.Feed, "poll", block_files)
    monkeypatch.setattr(hostsource, "time", unraidapi.time)
    monkeypatch.setattr(discord.Bot, "start", AsyncMock())
    monkeypatch.setattr(preview, "start", AsyncMock())

    async def helper_read(_settings, action):
        if action == "telemetry":
            raise helperclient.Error("disabled", reason="refused")
        if action == "hello":
            return helper_identity()
        assert action == "tasks"
        return helper_snapshot()

    helper = AsyncMock(side_effect=helper_read)
    monkeypatch.setattr(helperclient, "request", helper)

    async def http(request):
        op = Operation((await request.json())["operationName"])
        if op in denied:
            return web.json_response({"errors": [{"message": KEY}]}, status=403)
        return web.json_response({"data": {DOCUMENTS[op][0]: responses[op]}})

    async def exercise():
        async with serve(tls, http) as url:
            cfg = Config("fixture-token", 10, [Output(20)], state_file=str(tmp_path / "state.json"),
                         host_source="api", unraid_api_url=url, unraid_api_tls_sha256=tls[2], events_enabled=True,
                         events_notifications="/host/notifications", collectors_disabled=["release"],
                         helper=helperclient.Settings("/tmp/fixture.sock", "TEST_HELPER_KEY"))
            bot = runtime.Bot(cfg)
            bot.sample_loop.start = Mock()
            try:
                await bot.start(cfg.token)
                await bot.sample()
                sections = {section.key: section for section in await bot.collect()}
                assert {"disks", "vms", "events"} <= sections.keys()
                assert bot._snap.cpu_pct == 0 and len(bot.history.samples) == 1
                assert (await paritycmd.array(bot)).parity.running
                bot.events.add(NOW, 0, "Local notice")
                captured = await previewdata.dump(bot)
                assert captured["host_source"] == "api" and captured["events"]["archive_available"] is True
                assert captured["array"]["disks"][0]["name"] == "disk1"
                assert captured["vms"]["inventory"]["running"] == ["Win-11"]
                assert {event["text"] for event in captured["events"]["items"]} == {
                    "Local notice", "Array: Fixture notification [redacted]",
                }
                assert KEY not in json.dumps(captured, allow_nan=False)
                clock.steady = 36
                denied.update({Operation.ARRAY, Operation.VMS, Operation.ARCHIVE})
                assert bot.array is not None
                captured = await previewdata.dump(bot)
                assert captured["array"] is None and captured["vms"]["inventory"] is None
                assert captured["snap"]["cpu_pct"] is None
                assert [event["text"] for event in captured["events"]["items"]] == ["Local notice"]
                assert captured["events"]["archive_available"] is False
                assert bot.api_source.cached_vms() is None
                unavailable = {section.key: section for section in await bot.collect()}
                for key in ("disks", "vms"):
                    assert unavailable[key].parts[0].rows == [(panel.FINE, ("-",))]
                assert unavailable["events"].parts[0].rows[0][1] == ("Unraid archive", "-")
                assert bot.tasks_watch.seen["array"] == {"Array operation"}
                assert all("Task finished" not in event.text for event in bot.events.snapshot())
            finally:
                await bot.close()
            assert not bot.api_source.report().admitted

    asyncio.run(exercise())
    block_files.assert_not_called()
    assert {call.args[1] for call in helper.await_args_list} == {"telemetry", "hello", "tasks"}


def _wide_api_inputs(profile):
    if profile == "unavailable":
        return Snapshot.unavailable(), None, None, None
    max_counter = 2**64 - 1
    arr = unraidapi.models.parse_array(inventory(disks=[
        disk(f"drive{i:02d}" + "W" * 121, device=f"nvme{i}n1", fsSize=str(max_counter),
             fsFree=None if i == 0 else str(max_counter // 2), numErrors=None if i == 0 else str(max_counter))
        for i in range(MAX_DISKS)
    ]))
    arr.name = "W" * 253
    arr.parity = unraidapi.models.parse_parity(parity(progress=None))
    machines = unraidapi.models.parse_vms({"domains": [
        {"name": str(i).zfill(3) + "W" * 125, "state": "RUNNING"} for i in range(MAX_VMS)
    ]})
    archive = unraidapi.models.parse_events({"list": [
        notice(id=f"event-{i}", subject="W" * 80) for i in range(MAX_EVENTS)
    ]})
    sample = Snapshot.unavailable()
    sample.cpu_pct, sample.cpu_cores = 0, [90.0] * MAX_CORES
    sample.net_rx_bytes, sample.net_rx_mbps = max_counter, 99_999
    if profile == "api-helper":
        previous = wire()
        previous.update(cpu=[[1] * 8] * (MAX_CORES + 1), disks={},
                        owners=[[f"owner{i:04d}" + "W" * 24, 1, 2**40, 1] for i in range(1024)], procs_total=1024)
        builder = SnapshotBuilder()
        builder.from_telemetry(parse_telemetry(previous), stamp=0)
        sample = builder.from_telemetry(parse_telemetry({
            **previous, "cpu": [[100] * 8] * (MAX_CORES + 1),
            "owners": [[name, 100, rss, count] for name, _, rss, count in previous["owners"]],
            "temp_c": None, "net": [max_counter, 0],
        }), stamp=10)
        assert sample.app_instances is None
    return sample, asdict(arr), machines, archive


@pytest.mark.parametrize("profile", ["unavailable", "api", "api-helper"])
def test_api_preview_missing_fields_and_worst_cases_fit_every_renderer(profile, monkeypatch):
    sample, arr, vms, archive = _wide_api_inputs(profile)
    data = json.loads((DEMO / "snapshots.json").read_text())["sets"]["nohelper"][0]
    wanted = {"system", "history", "apps", "disks", "tasks", "vms", "events"}
    items = [event._asdict() for event in archive[:events.MAX_SHOWN]] if archive is not None else [
        {"at": NOW, "level": panel.FINE, "text": "Local notice"}]
    data.update(now=NOW, host_source="api", sections=sorted(wanted), array=arr,
                docker=False, services=[], results=[], exposed=None,
                helper=profile == "api-helper", snap=previewdata._plain(asdict(sample)),
                vms={"inventory": vms, "allow": [], "states": ["running", "paused", "stopped"]},
                events={"enabled": True, "shown": 20, "items": items, "archive_available": archive is not None},
                history=[[NOW - 60, 60, 70, 10, 20, 30, 40],
                         [NOW, sample.cpu_pct, None, None, None, sample.net_rx_mbps, None, *(sample.cpu_cores or ())]])
    estimates = {}
    check = renderbudget.check

    def measured(key, required):
        estimates[key] = max(estimates.get(key, 0), required)
        return check(key, required)

    def over_budget(key, _title, width, *_args):
        pytest.fail(f"{key} fell back to a placeholder at {width}px: {estimates}")

    monkeypatch.setattr(renderbudget, "check", measured)
    monkeypatch.setattr(view, "placeholder", over_budget)
    drawings = record_text(monkeypatch)
    result = asyncio.run(previewdata.render(json.dumps(data, allow_nan=False), (DEMO / "demo.toml").read_text()))
    assert not result["diagnostics"]
    for mode, packets in result["frame"].items():
        assert {part["key"] for packet in packets for part in packet} == wanted
        for packet in packets:
            cards = [discord.Embed.from_dict(part["embed"]) for part in packet]
            assert len(cards) <= 10 and sum(len(card) for card in cards) <= 6000
            assert sum("png" in part for part in packet) <= 10
            for card in cards:
                assert len(card.fields) <= 25 and len(card.description or "") <= 4096
                assert all(len(field.name) <= 256 and len(field.value) <= 1024 for field in card.fields)
                if mode == "text":
                    assert all(columns(line) <= panel.WIDTH + 3 for line in (card.description or "").splitlines()
                               if not line.startswith(("**", "```")))
    for packet in result["frame"]["image"]:
        for part in packet:
            with Image.open(io.BytesIO(part["png"])) as image:
                assert image.width >= view.MIN_W
                image.verify()
    assert estimates and all(0 < value <= renderbudget.RENDER_BUDGET for value in estimates.values())
    assert any(text.strip() == "-" for _, text, _, _ in drawings)
    assert all(box[2] <= size[0] for size, _, _, box in drawings)
    for mode in ("text", "rich"):
        cards = {part["key"]: json.dumps(part["embed"]) for packet in result["frame"][mode] for part in packet}
        assert all(label in cards["system"] for label in ("Temp", "Array", "Net total", "Disk I/O"))
        assert " - " in cards["system"] and "-" in cards["history"] and "-" in cards["vms"]
        assert "-" in cards["disks"] and "-" in cards["tasks"]
        if profile == "unavailable":
            assert "Unraid archive" in cards["events"] and "Local notice" in cards["events"]
        else:
            assert "Unraid archive" not in cards["events"] and "drive00" in cards["disks"]
