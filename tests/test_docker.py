import asyncio
import gzip
import logging
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from shazzzbot import docker, panel, view
from shazzzbot.docker import Container, Engine, Inventory, parse
from shazzzbot.glyphs import WARN


def inventory_row(cid="a" * 64, name="/web", **fields):
    return {"Id": cid, "Names": [name], "State": "running", "Status": "Up", **fields}


def ct(name, state="running", status="Up 1 hour", project="", nets=("bridge",)):
    return Container(name, name, state, status, project, nets)


def stack_cases():
    return [ct("healthy", project="healthy"), ct("warning", status="Up (unhealthy)", project="warning"),
            ct("critical-a", status="Up (unhealthy)", project="critical"),
            ct("critical-b", "exited", "Exited (0)", "critical"),
            ct("off-a", "exited", "Exited (1)", "off"), ct("off-b", "paused", "Up (unhealthy)", "off")]


def test_inventory_freshness_tracks_success_and_keeps_monotonic_zero(monkeypatch):
    now = 0.0
    monkeypatch.setattr(docker.time, "monotonic", lambda: now)
    inventory = Inventory()
    assert inventory.note() == ""
    inventory.failed = True
    assert inventory.note() == "Inventory unavailable; no successful read"
    inventory.success()
    assert inventory.updated == 0 and not inventory.failed and inventory.note() == ""
    now = 720
    inventory.failed = True
    assert inventory.note() == "Inventory stale; last updated 12m ago"
    now = -1
    assert inventory.note() == "Inventory stale; last updated 0s ago"
    now = 900
    inventory.success()
    assert inventory.updated == 900 and not inventory.failed and inventory.note() == ""


def test_parse_reads_project_and_networks():
    rows = [{"Id": "a" * 64, "Names": ["/web"], "State": "running", "Status": "Up",
             "Labels": {"com.docker.compose.project": "media"},
             "NetworkSettings": {"Networks": {"proxy": {}, "media_default": {}}},
             "Ports": [{"IP": "0.0.0.0", "PrivatePort": 80, "PublicPort": 8080, "Type": "tcp"},
                       {"IP": "::", "PrivatePort": 80, "PublicPort": 8080, "Type": "tcp"},
                       {"IP": "127.0.0.1", "PrivatePort": 9, "PublicPort": 9000, "Type": "tcp"},
                       {"IP": "::ffff:127.0.0.1", "PrivatePort": 9, "PublicPort": 9001, "Type": "tcp"},
                       {"IP": "203.0.113.4", "PrivatePort": 9, "PublicPort": 9002, "Type": "tcp"},
                       {"IP": "0.0.0.0", "PrivatePort": 53, "PublicPort": 53, "Type": "udp"},
                       {"PrivatePort": 443, "Type": "tcp"}, {"PrivatePort": 22, "PublicPort": 2222, "Type": "tcp"}]},
            {"Id": "b" * 64, "Names": ["/x"], "State": "exited", "Labels": None, "NetworkSettings": None,
             "Ports": None}]
    web, x = parse(rows)
    assert (web.name, web.project, web.networks, web.ports) == (
        "web", "media", ("media_default", "proxy"), (2222, 8080, 9002))
    assert (x.project, x.networks, x.status, x.ports) == ("", (), "", ())


def test_list_metadata_exposes_scheduler_image_and_command_without_repr_secrets():
    command = '/watchtower --schedule "0 0 3 * * *" --http-api-token private-secret'
    container, = parse([{"Id": "a" * 64, "Names": ["/updater"], "State": "running",
                         "Image": "containrrr/watchtower:latest", "Command": command}])
    assert container.image == "containrrr/watchtower:latest" and container.command == command
    assert "private-secret" not in repr(container)


@pytest.mark.parametrize("value", [None, 1, []])
def test_invalid_scheduler_metadata_is_ignored(value):
    container, = parse([inventory_row(Image=value, Command=value)])
    assert container.image == container.command == ""


def test_exit_code():
    assert ct("a", "exited", "Exited (137) 2 hours ago").exit_code == 137
    assert ct("a").exit_code is None


def test_stack_state():
    init = ct("init", "exited", "Exited (0) 1 hour ago")
    assert panel.stack_state([ct("a"), init]) == (panel.CRITICAL, "degraded")
    assert panel.stack_state([ct("a"), ct("b", "exited", "Exited (1) 1 minute ago")]) == (panel.CRITICAL, "degraded")
    assert panel.stack_state([ct("a", status="Up 1 hour (unhealthy)")]) == (panel.WARNING, "unhealthy")
    assert panel.stack_state([ct("a", "exited", "Exited (137) 1 day ago")]) == (panel.FINE, "stopped")
    assert panel.stack_state([ct("a")]) == (panel.FINE, "up")


def test_docker_embed():
    cs = [ct("jf", project="media", nets=("media_default", "proxy")),
          ct("kavita", "exited", "Exited (1) 5 minutes ago", "media", ("media_default",)),
          ct("db", project="apps", nets=("apps_default",)), ct("solo")]
    e = view.text(panel.docker_section(cs, Engine("27.5.1", "overlay2", 41)))
    d = e.description
    assert e.title == "Docker Containers"
    assert "Engine    27.5.1 overlay2" in d and "Images    41" in d and "Running   3 of 4" in d
    assert "1 of 2 stacks up" in d and "4 networks in use" in d
    lines = d.splitlines()
    media = next(i for i, s in enumerate(lines) if " media " in s + " ")
    assert media < next(i for i, s in enumerate(lines) if " apps " in s + " ")
    assert lines[media].startswith(panel.CRIT + "    media") and lines[media].endswith("1/2") and WARN not in d
    assert "(no stack)" in d and "kavita exited (1)" in d
    assert "Engine" not in view.text(panel.docker_section([], None)).description


def test_client_list_info_restart():
    from shazzzbot.docker import Docker
    seen = []

    async def containers(req):
        seen.append(("list", req.query.get("all")))
        return web.json_response([inventory_row()])

    async def info(_):
        return web.json_response({"ServerVersion": "29.8.2", "Driver": "overlay2", "Images": 146,
                                  "HttpProxy": '"\\' + "[" * (docker.JSON_DEPTH_LIMIT + 1)})

    async def restart(req):
        seen.append(("restart", req.match_info["cid"], req.query.get("t")))
        return web.Response(status=204)

    async def go():
        app = web.Application()
        app.router.add_get("/containers/json", containers)
        app.router.add_get("/info", info)
        app.router.add_post("/containers/{cid}/restart", restart)
        async with TestServer(app) as srv, aiohttp.ClientSession() as http:
            d = Docker(str(srv.make_url("/")), http)
            assert [c.name for c in await d.list()] == ["web"]
            assert await d.info() == Engine("29.8.2", "overlay2", 146)
            await d.restart("a")
            try:
                await Docker(str(srv.make_url("/nope")), http).info()
            except aiohttp.ClientResponseError as e:
                return e.status
    assert asyncio.run(go()) == 404
    assert seen == [("list", "1"), ("restart", "a", "20")]


def test_client_logs_each_call_and_failure(caplog):
    from shazzzbot.docker import Docker

    async def containers(_):
        return web.json_response([inventory_row()])

    async def restart(_):
        return web.Response(status=204)

    async def info(_):
        return web.json_response({"Images": "many"})

    async def go():
        app = web.Application()
        app.router.add_get("/containers/json", containers)
        app.router.add_post("/containers/{cid}/restart", restart)
        app.router.add_get("/info", info)
        async with TestServer(app) as srv, aiohttp.ClientSession() as http:
            d = Docker(str(srv.make_url("/")), http)
            await d.list()
            await d.restart("a")
            with pytest.raises(aiohttp.ClientPayloadError):
                await d.info()
            with pytest.raises(aiohttp.ClientResponseError):
                await Docker(str(srv.make_url("/nope")), http).info()
    with caplog.at_level(logging.DEBUG, "shazzzbot.docker"):
        asyncio.run(go())
    text = caplog.text
    assert "docker list 200 in" in text and "docker list: 1 containers" in text and "docker restart 204 in" in text
    assert "docker info failed in" in text and "invalid info image count" in text and "ClientResponseError 404" in text
    assert "docker info 200" not in text


@pytest.mark.parametrize(
    ("updates", "error"),
    [
        ({"Id": "../unsafe"}, "inventory ID"),
        ({"Id": "a" * 64}, "inventory ID"),
        ({"Names": []}, "inventory name"),
        ({"Names": ["web"]}, "inventory name"),
        ({"Names": ["/bad/name"]}, "inventory name"),
        ({"State": ""}, "inventory state"),
        ({"State": True}, "inventory state"),
        ({"Status": []}, "inventory status"),
        ({"Status": "x" * 513}, "inventory status"),
        ({"Labels": []}, "inventory map"),
        ({"Labels": {docker.PROJECT: 1}}, "inventory project"),
        ({"NetworkSettings": {"Networks": []}}, "inventory map"),
        ({"NetworkSettings": {"Networks": {"x" * 256: {}}}}, "inventory network"),
        ({"Ports": {}}, "inventory ports"),
        ({"Ports": [{"Type": "tcp", "PublicPort": True}]}, "inventory port"),
        ({"Ports": [{"Type": "tcp", "PublicPort": 65536}]}, "inventory port"),
        ({"Ports": [{"Type": "tcp", "PublicPort": 80, "IP": "bad"}]}, "inventory port address"),
    ],
)
def test_invalid_inventory_rejects_the_entire_reply(updates, error):
    with pytest.raises(aiohttp.ClientPayloadError, match=error):
        parse([inventory_row(), {**inventory_row("b" * 64, "/db"), **updates}])


@pytest.mark.parametrize("row", [None, {"Type": 1, "PublicPort": 8080}], ids=["non-object", "non-string-type"])
def test_inventory_rejects_malformed_port_rows(row):
    with pytest.raises(aiohttp.ClientPayloadError, match=r"^invalid inventory port$"):
        parse([inventory_row(Ports=[row])])


def test_inventory_row_limit_and_row_shape(monkeypatch):
    monkeypatch.setattr(docker, "INVENTORY_LIMIT", 1)
    assert parse([]) == [] and len(parse([inventory_row()])) == 1
    with pytest.raises(aiohttp.ClientPayloadError, match="size or shape"):
        parse([inventory_row(), inventory_row("b" * 64, "/db")])
    with pytest.raises(aiohttp.ClientPayloadError, match="invalid inventory row"):
        parse([None])


@pytest.mark.parametrize("case", ["length", "chunked", "at-limit"])
def test_client_rejects_oversized_docker_replies(monkeypatch, case):
    limit = 64
    monkeypatch.setitem(docker.REPLY_LIMITS, "info", limit)

    async def info(req):
        assert req.headers["Accept-Encoding"] == "identity"
        if case == "chunked":
            response = web.StreamResponse(headers={"Content-Type": "application/json"})
            await response.prepare(req)
            await response.write(b"{}" + b" " * 30)
            await response.write(b" " * 33)
            await response.write_eof()
            return response
        size = limit if case == "at-limit" else limit + 1
        return web.Response(body=b"{}".ljust(size), content_type="application/json")

    async def go():
        app = web.Application()
        app.router.add_get("/info", info)
        async with TestServer(app) as srv, aiohttp.ClientSession() as http:
            client = docker.Docker(str(srv.make_url("/")), http)
            if case == "at-limit":
                assert await client.info() == Engine("", "", 0)
            else:
                with pytest.raises(aiohttp.ClientPayloadError, match="reply too large"):
                    await client.info()

    asyncio.run(go())


@pytest.mark.parametrize(
    ("operation", "body", "content_type", "encoding", "reason"),
    [
        ("list", b'["fixture-private"', "application/json", "", "invalid JSON reply"),
        ("list", b"[\xff]", "application/json", "", "invalid JSON reply"),
        ("list", b"[]", "text/plain", "", "unexpected content type"),
        ("list", gzip.compress(b"[]" + b" " * 4096), "application/json", "gzip", "unexpected content encoding"),
        ("list", b"[" * (docker.JSON_DEPTH_LIMIT + 1) + b"]" * (docker.JSON_DEPTH_LIMIT + 1),
         "application/json", "", "reply nesting too deep"),
        ("list", b"{}", "application/json", "", "inventory size or shape"),
        ("info", b"[]", "application/json", "", "invalid info shape"),
        ("info", b'{"Images":"fixture-private"}', "application/json", "", "invalid info image count"),
        ("stats", b"null", "application/json", "", "invalid stats shape"),
    ],
)
def test_client_reports_invalid_replies_as_request_errors(caplog, operation, body, content_type, encoding, reason):
    async def handler(_):
        headers = {"Content-Encoding": encoding} if encoding else {}
        return web.Response(body=body, content_type=content_type, headers=headers)

    async def go():
        app = web.Application()
        app.router.add_get("/{path:.*}", handler)
        async with TestServer(app) as srv, aiohttp.ClientSession() as http:
            client = docker.Docker(str(srv.make_url("/")), http)
            read = {"list": client.list, "info": client.info, "stats": lambda: client.stats("web")}[operation]
            with pytest.raises(aiohttp.ClientPayloadError, match=reason) as caught:
                await read()
            assert "fixture-private" not in str(caught.value)
            if caught.value.__context__ is not None:
                assert caught.value.__suppress_context__

    with caplog.at_level(logging.DEBUG, "shazzzbot.docker"):
        asyncio.run(go())
    assert reason in caplog.text and "fixture-private" not in caplog.text


def test_client_converts_json_decoder_recursion_to_a_payload_error(monkeypatch):
    def decode(text):
        assert text == "[]"
        raise RecursionError("decoder details")

    monkeypatch.setattr(docker, "json", SimpleNamespace(loads=decode))

    async def handler(_):
        return web.Response(body=b"[]", content_type="application/json")

    async def go():
        app = web.Application()
        app.router.add_get("/containers/json", handler)
        async with TestServer(app) as srv, aiohttp.ClientSession() as http:
            client = docker.Docker(str(srv.make_url("/")), http)
            with pytest.raises(aiohttp.ClientPayloadError, match=r"^reply nesting too deep$") as caught:
                await client.list()
            assert isinstance(caught.value.__context__, RecursionError) and caught.value.__suppress_context__

    asyncio.run(go())


def test_client_accepts_tagged_identity_json_with_escaped_quotes_and_brackets():
    command = 'echo "' + "[{" * docker.JSON_DEPTH_LIMIT + "}]" * docker.JSON_DEPTH_LIMIT + '"'

    async def handler(req):
        assert req.headers["Accept-Encoding"] == "identity"
        return web.json_response([inventory_row(Command=command)], content_type="application/vnd.docker+json",
                                 headers={"Content-Encoding": "identity"})

    async def go():
        app = web.Application()
        app.router.add_get("/containers/json", handler)
        async with TestServer(app) as srv, aiohttp.ClientSession() as http:
            client = docker.Docker(str(srv.make_url("/")), http)
            assert await client.list() == [Container("a" * 64, "web", "running", "Up", command=command)]

    asyncio.run(go())


def stats_body(cache_key="inactive_file"):
    return {"cpu_stats": {"cpu_usage": {"total_usage": 140}, "system_cpu_usage": 2000, "online_cpus": 4},
            "precpu_stats": {"cpu_usage": {"total_usage": 100}, "system_cpu_usage": 1000},
            "memory_stats": {"usage": 500, "limit": 1000, "stats": {cache_key: 100}},
            "networks": {"eth0": {"rx_bytes": 20, "tx_bytes": 30}, "eth1": {"rx_bytes": 10, "tx_bytes": 15}},
            "blkio_stats": {"io_service_bytes_recursive": [{"op": "Read", "value": 10},
                                                           {"op": "read", "value": 5},
                                                           {"op": "Write", "value": 20},
                                                           {"op": "Total", "value": 35}]},
            "pids_stats": {"current": 12}}


@pytest.mark.parametrize("cache_key", ["inactive_file", "total_inactive_file"])
def test_stats_cpu_memory_network_block_and_pids(cache_key):
    assert docker.parse_stats(stats_body(cache_key)) == docker.Stats(16.0, 400, 1000, 30, 45, 15, 20, 12)


@pytest.mark.parametrize("data", [None, [], "bad", 3, True, {},
                                  {"cpu_stats": [], "memory_stats": "x", "networks": [], "blkio_stats": None},
                                  {"cpu_stats": {"cpu_usage": []}, "precpu_stats": 3,
                                   "networks": {"eth0": None}, "pids_stats": {"current": True}}])
def test_missing_and_malformed_stats_never_raise_or_guess(data):
    assert docker.parse_stats(data) == docker.Stats()


@pytest.mark.parametrize("path,value", [
    (("cpu_stats", "online_cpus"), 0), (("cpu_stats", "online_cpus"), None),
    (("cpu_stats", "cpu_usage", "total_usage"), 99), (("cpu_stats", "system_cpu_usage"), 1000),
    (("cpu_stats", "system_cpu_usage"), 900), (("cpu_stats", "cpu_usage", "total_usage"), "140"),
    (("cpu_stats", "online_cpus"), float("inf")), (("cpu_stats", "online_cpus"), 2**65),
])
def test_invalid_cpu_deltas_are_unknown(path, value):
    data = stats_body()
    row = data
    for key in path[:-1]:
        row = row[key]
    row[path[-1]] = value
    assert docker.parse_stats(data).cpu is None


def test_stats_zero_values_memory_cache_and_partial_counters():
    data = stats_body()
    data["cpu_stats"]["cpu_usage"]["total_usage"] = 100
    data["memory_stats"] = {"usage": 20, "limit": 1000, "stats": {"inactive_file": 100}}
    data["blkio_stats"]["io_service_bytes_recursive"] = []
    data["pids_stats"]["current"] = 0
    parsed = docker.parse_stats(data)
    assert (parsed.cpu, parsed.memory, parsed.read, parsed.write, parsed.pids) == (0, 0, 0, 0, 0)
    data["memory_stats"] = {"usage": 20}
    assert docker.parse_stats(data).memory == 20
    data["memory_stats"]["usage"] = False
    data["networks"]["eth1"].pop("rx_bytes")
    assert docker.parse_stats(data).memory is None and docker.parse_stats(data).rx is None
    assert docker.parse_stats(data).tx == 45


@pytest.mark.parametrize("rows", [[None], [{"op": 3}], [{"op": "Read", "value": -1}],
                                  [{"op": "Read", "value": float("nan")}], [{"op": "Read"}]])
def test_malformed_block_counters_are_unknown(rows):
    data = {"blkio_stats": {"io_service_bytes_recursive": rows}}
    assert docker.parse_stats(data).read is None


@pytest.mark.parametrize("status", [204, 304])
def test_client_start_stop_stats_request_contracts(status):
    seen = []

    async def action(req):
        seen.append((req.method, req.path, dict(req.query), await req.read()))
        return web.Response(status=status)

    async def stats(req):
        seen.append((req.method, req.path, dict(req.query), await req.read()))
        return web.json_response(stats_body(), content_type="application/vnd.docker+json")

    async def go():
        app = web.Application()
        app.router.add_post("/containers/web/start", action)
        app.router.add_post("/containers/web/stop", action)
        app.router.add_get("/containers/web/stats", stats)
        async with TestServer(app) as srv, aiohttp.ClientSession() as http:
            client = docker.Docker(str(srv.make_url("/")), http)
            await client.start("web")
            await client.stop("web")
            await client.stop("web", grace=5)
            assert await client.stats("web") == docker.Stats(16.0, 400, 1000, 30, 45, 15, 20, 12)

    asyncio.run(go())
    assert seen == [("POST", "/containers/web/start", {}, b""),
                    ("POST", "/containers/web/stop", {"t": "20"}, b""),
                    ("POST", "/containers/web/stop", {"t": "5"}, b""),
                    ("GET", "/containers/web/stats", {"stream": "false"}, b"")]
