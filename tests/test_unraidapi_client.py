import asyncio
import hashlib
import logging
import ssl
import subprocess
from contextlib import asynccontextmanager

import aiohttp
import pytest
from aiohttp import web

from shazzzbot import previewlog, unraidapi
from shazzzbot.unraidapi import Client, Error, Operation, Settings, settings

KEY = "fixture-" + "unraid-credential"
DISK = "name type device status color rotational fsSize fsFree numErrors"
INVENTORY = " ".join(f"{field} {{ {DISK} }}" for field in ("disks", "parities", "caches", "bootDevices"))
INVENTORY_TEMP = INVENTORY.replace("numErrors }", "numErrors temp }")
QUERIES = {
    Operation.INFO: ("info", ("info { versions { core { unraid api } } os { hostname uptime } "
                              "primaryNetwork { name speed } }")),
    Operation.METRICS: ("metrics", ("metrics { cpu { percentTotal cpus { percentTotal } } "
                                    "memory { total available } }")),
    Operation.NETWORK: ("metrics", "metrics { network { name bytesReceived bytesSent rxSec txSec lastUpdated } }"),
    Operation.ARRAY: ("array", "array { state " + INVENTORY + " }"),
    Operation.ARRAY_WITH_TEMPERATURE: ("array", "array { state " + INVENTORY_TEMP + " }"),
    Operation.PARITY_STATUS: ("array", "array { parityCheckStatus { status progress running paused correcting } }"),
    Operation.ARCHIVE: ("notifications", ("notifications { list(filter: {type: ARCHIVE, offset: 0, limit: 64}) "
                                          "{ id title subject importance timestamp } }")),
    Operation.VMS: ("vms", "vms { domains { name state } }"),
}


@pytest.fixture(scope="module")
def tls(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("api-tls")
    cert, private = tmp / "cert.pem", tmp / "key.pem"
    made = subprocess.run(
        ["/usr/bin/openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
         "-noenc", "-days", "1", "-subj", "/CN=unraid.example",
         "-addext", "subjectAltName=DNS:localhost,DNS:unraid.example",
         "-keyout", str(private), "-out", str(cert)],
        check=False, capture_output=True, text=True, timeout=10,
    )
    assert made.returncode == 0, made.stderr
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert, private)
    pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest()
    return server, cert, pin


@asynccontextmanager
async def serve(tls, handler):
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handler)
    runner = web.AppRunner(app, shutdown_timeout=0.5)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls[0])
        await site.start()
        yield f"https://127.0.0.1:{runner.addresses[0][1]}"
    finally:
        await runner.cleanup()


@asynccontextmanager
async def client(settings_value):
    api = Client.from_env(settings_value)
    try:
        yield api
    finally:
        await api.aclose()


@pytest.fixture
def api_key(monkeypatch):
    monkeypatch.setenv("UNRAID_API_KEY", KEY)


@pytest.mark.parametrize("url", [
    "http://unraid.example", "https://user@192.0.2.1", "https://unraid.example/a",
    "https://unraid.example?", "https://unraid.example#", "https://unraid.example:0",
    "https://unraid.example:65536", "https://unraid.example:", "https://unraid.example:-1",
    "https://unraid.example\n", "https://[::1]extra", "https://[fe80::1%25eth0]",
    "https://unknown%2eexample", "https://", "https://unraid.example\\test",
])
def test_settings_reject_invalid_origins_without_echoing_them(url):
    with pytest.raises(ValueError, match="^Unraid API requires an HTTPS origin$"):
        settings(url)


def test_settings_accept_https_origin_and_validate_tls_overrides():
    assert settings("https://[::1]:9443/", tls_name="::1") == Settings("https://[::1]:9443", "::1")
    assert settings("https://unraid.example/", tls_sha256="A" * 64).tls_sha256 == "a" * 64
    with pytest.raises(ValueError, match="at most one TLS override"):
        settings("https://unraid.example", "other.example", "a" * 64)
    with pytest.raises(ValueError, match="DNS name or IP address"):
        settings("https://unraid.example", tls_name="bad..example")
    with pytest.raises(ValueError, match="64 hexadecimal"):
        settings("https://unraid.example", tls_sha256="z" * 64)
    with pytest.raises(ValueError, match="HTTPS origin"):
        Client.from_env(Settings("http://unraid.example"))


@pytest.mark.parametrize("key", [None, "", "short", "invalid key", "invalid\nkey", "x" * 513])
def test_client_requires_a_header_safe_key_from_the_environment(monkeypatch, key):
    if key is None:
        monkeypatch.delenv("UNRAID_API_KEY", raising=False)
    else:
        monkeypatch.setenv("UNRAID_API_KEY", key)
    config = settings("https://unraid.example")
    with pytest.raises(Error, match="^invalid API key environment$"):
        Client.from_env(config)


def test_every_operation_sends_its_fixed_document_in_one_post(tls, api_key, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    received = []

    async def handler(request):
        body = await request.json()
        received.append((request.method, request.path_qs, request.headers["x-api-key"],
                         request.headers["Accept-Encoding"], request.headers.get("Cookie"), body))
        root = QUERIES[Operation(body["operationName"])][0]
        response = web.json_response({"data": {root: {}}}, content_type="application/graphql-response+json")
        response.set_cookie("ignored", "server-cookie")
        return response

    async def exercise():
        async with serve(tls, handler) as url, client(settings(url, tls_sha256=tls[2])) as api:
            monkeypatch.delenv("UNRAID_API_KEY")
            for operation in Operation:
                assert await api._query(operation) == {}
            assert KEY not in repr(api)
        assert api._http.closed

    asyncio.run(exercise())
    assert len(received) == len(QUERIES) == len(Operation)
    for (method, path, key, encoding, cookie, body), (operation, (_, fields)) in zip(
            received, QUERIES.items(), strict=True):
        assert (method, path, key, encoding, cookie) == ("POST", "/graphql", KEY, "identity", None)
        assert set(body) == {"operationName", "query"}
        assert body["operationName"] == operation.value
        assert " ".join(body["query"].split()) == f"query {operation.value} {{ {fields} }}"


def test_cancel_pending_drains_refresh_and_preserves_completed_cache(tls, api_key):
    async def exercise():
        entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def handler(request):
            operation = (await request.json())["operationName"]
            if operation == "Info":
                return web.json_response({"data": {"info": {
                    "versions": {"core": {"unraid": "7.3.3", "api": "4.37.5"}},
                    "os": {"hostname": None, "uptime": None}, "primaryNetwork": None}}})
            entered.set()
            try:
                await release.wait()
                return web.json_response({"data": {"metrics": {"cpu": None, "memory": None}}})
            finally:
                finished.set()

        async with serve(tls, handler) as url, client(settings(url, tls_sha256=tls[2])) as api:
            info = await api.info()
            waiting = asyncio.create_task(api.metrics())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                await api.cancel_pending()
                with pytest.raises(asyncio.CancelledError):
                    await waiting
                assert await api.info() is info and api.cached_until(Operation.METRICS) is None
            finally:
                release.set()
                await asyncio.wait_for(finished.wait(), 2)
            assert (await api.metrics()).cpu_pct is None

    asyncio.run(exercise())


@pytest.mark.parametrize(("trust", "mode", "expected"), [
    (True, "url", True),
    (False, "url", False),
    (True, "wrong hostname", False),
    (True, "name override", True),
    (False, "name override", False),
    (False, "pin", True),
    (False, "wrong pin", False),
])
def test_tls_verification_sends_http_only_to_an_authenticated_peer(tls, api_key, monkeypatch, trust, mode, expected):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if trust:
        context.load_verify_locations(cafile=tls[1])
    monkeypatch.setattr(aiohttp.connector, "_SSL_CONTEXT_VERIFIED", context)
    seen = []

    async def handler(request):
        seen.append(request.headers["x-api-key"])
        return web.json_response({"data": {"info": {}}})

    async def exercise():
        async with serve(tls, handler) as url:
            if mode == "url":
                url = url.replace("127.0.0.1", "localhost")
            config = settings(url, tls_name="unraid.example" if mode == "name override" else "",
                              tls_sha256={"pin": tls[2], "wrong pin": "00" * 32}.get(mode, ""))
            async with client(config) as api:
                if expected:
                    assert await api._query(Operation.INFO) == {}
                else:
                    with pytest.raises(Error, match="^tls$"):
                        await api._query(Operation.INFO)

    asyncio.run(exercise())
    assert seen == ([KEY] if expected else [])


@pytest.mark.parametrize(("status", "reason"), [
    (302, "redirect"), (307, "redirect"), (401, "refused"), (403, "refused"),
    (429, "unavailable"), (500, "unavailable"),
])
def test_http_failure_never_follows_or_retries(tls, api_key, caplog, status, reason):
    seen = []

    async def handler(request):
        seen.append(request.path)
        return web.Response(status=status, text=KEY, headers={"Location": "/unexpected"})

    async def exercise():
        async with serve(tls, handler) as url, client(settings(url, tls_sha256=tls[2])) as api:
            with pytest.raises(Error) as raised:
                await api._query(Operation.INFO)
            assert (raised.value.reason, raised.value.status) == (reason, status)

    with caplog.at_level(logging.DEBUG, "shazzzbot.unraidapi"):
        asyncio.run(exercise())
    assert seen == ["/graphql"]
    assert KEY not in caplog.text


@pytest.mark.parametrize(("code", "expected"), [
    ("UNAUTHENTICATED", "refused"), ("FORBIDDEN", "refused"),
    ("GRAPHQL_VALIDATION_FAILED", "unsupported"), (KEY, "graphql"), (None, "graphql"),
])
def test_graphql_errors_on_200_reject_partial_data_and_discard_reflected_text(tls, api_key, caplog, code, expected):
    async def handler(request):
        reflected = request.headers["x-api-key"]
        return web.json_response({"data": {"info": {"reflected": reflected}},
                                  "errors": [{"message": reflected, "path": [reflected],
                                              "extensions": {"code": code, "detail": reflected}}]})

    async def exercise():
        async with serve(tls, handler) as url, client(settings(url, tls_sha256=tls[2])) as api:
            with pytest.raises(Error, match=f"^{expected}$") as raised:
                await api._query(Operation.INFO)
            assert raised.value.status == 200 and raised.value.count == 1
            assert KEY not in repr(raised.value)
            assert KEY in previewlog.secrets_of(None)
            assert KEY not in previewlog.redact("reflected " + KEY, [KEY])

    with caplog.at_level(logging.DEBUG, "shazzzbot.unraidapi"):
        asyncio.run(exercise())
    assert f"Info failed ({expected}, HTTP 200, errors=1)" in caplog.text
    assert KEY not in caplog.text


@pytest.mark.parametrize("payload", [
    b"\xff", b"[]", b'{"data":{"info":null}}', b'{"data":{"info":[]}}', b'{"data":{"info":{}},"extensions":false}',
    b'{"data":{"info":{},"ignored":{}}}', b'{"data":{"wrong":{}}}', b'{"errors":{},"data":{"info":{}}}',
    b'{"data":{"info":{"name":1,"name":2}}}', b'{"data":{"info":{"weight":NaN}}}',
    b'{"data":{"info":{"weight":1e999}}}', b'{"data":' + b"[" * 10000 + b"]" * 10000 + b"}",
])
def test_malformed_replies_are_never_returned(tls, api_key, payload):
    async def handler(_request):
        return web.Response(body=payload, content_type="application/json")

    async def exercise():
        async with serve(tls, handler) as url, client(settings(url, tls_sha256=tls[2])) as api:
            with pytest.raises(Error, match="^malformed$"):
                await api._query(Operation.INFO)

    asyncio.run(exercise())


def test_nullable_vms_root_and_exact_integer_are_preserved(tls, api_key):
    async def handler(request):
        query = await request.json()
        if query["operationName"] == "Vms":
            return web.json_response({"data": {"vms": None}})
        return web.json_response({"data": {"metrics": {"total": 2**64 - 1}}, "errors": []})

    async def exercise():
        async with serve(tls, handler) as url, client(settings(url, tls_sha256=tls[2])) as api:
            assert await api._query(Operation.VMS) is None
            assert await api._query(Operation.METRICS) == {"total": 2**64 - 1}

    asyncio.run(exercise())


@pytest.mark.parametrize(("mode", "reason"), [
    ("at cap", ""), ("declared oversize", "oversize"), ("streamed oversize", "oversize"),
    ("compressed", "malformed"), ("not JSON", "malformed"),
])
def test_body_limits_and_content_type(tls, api_key, mode, reason):
    payload = b'{"data":{"info":{}}}'.ljust(unraidapi.BODY_LIMIT, b" ")

    async def handler(request):
        if mode == "streamed oversize":
            response = web.StreamResponse(headers={"Content-Type": "application/json"})
            await response.prepare(request)
            await response.write(payload + b" ")
            return response
        if mode == "compressed":
            return web.Response(body=payload, content_type="application/json", headers={"Content-Encoding": "gzip"})
        if mode == "not JSON":
            return web.Response(body=payload, content_type="text/html")
        return web.Response(body=payload + b" " * (mode == "declared oversize"), content_type="application/json")

    async def exercise():
        async with serve(tls, handler) as url, client(settings(url, tls_sha256=tls[2])) as api:
            if reason:
                with pytest.raises(Error, match=f"^{reason}$"):
                    await api._query(Operation.INFO)
            else:
                assert await api._query(Operation.INFO) == {}

    asyncio.run(exercise())


@pytest.mark.parametrize("cancel", [False, True])
def test_timeout_and_cancellation_close_the_request(tls, api_key, monkeypatch, cancel):
    monkeypatch.setattr(unraidapi, "REQUEST_TIMEOUT", 5 if cancel else 0.5)

    async def exercise():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def handler(_request):
            entered.set()
            await release.wait()
            return web.json_response({"data": {"info": {}}})

        async with serve(tls, handler) as url, client(settings(url, tls_sha256=tls[2])) as api:
            pending = asyncio.create_task(api._query(Operation.INFO))
            try:
                async with asyncio.timeout(2):
                    await entered.wait()
                if cancel:
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                else:
                    with pytest.raises(Error, match="^timeout$"):
                        await pending
                assert not api._http.connector._acquired
            finally:
                release.set()

    asyncio.run(exercise())


def test_cancel_before_a_refresh_starts_still_frees_its_slot(api_key):
    async def exercise():
        async with client(settings("https://unraid.example")) as api:
            waiting = asyncio.create_task(api.metrics())
            await asyncio.sleep(0)
            entry = api._cache[Operation.METRICS]
            assert entry.pending is not None and not entry.pending.done()
            await api.cancel_pending()
            assert entry.pending is None
            with pytest.raises(asyncio.CancelledError):
                await waiting

    asyncio.run(exercise())


def test_reads_fail_closed_without_data_after_close_and_when_unreachable(api_key, monkeypatch):
    async def exercise():
        async with client(settings("https://unraid.example")) as api:
            assert api.network_until("eth0") is None

            async def refused():
                raise Error("denied", 403)
            monkeypatch.setattr(api, "vm_inventory", refused)
            assert await api.vms() is None

            async def closes(operation):
                api._closed = True
                return {"metrics": {"cpu": None, "memory": None}}
            monkeypatch.setattr(api, "_query", closes)
            with pytest.raises(Error, match="unavailable"):
                await api.metrics()

        for failure in (ConnectionRefusedError(), aiohttp.ClientConnectionError()):
            async with client(settings("https://unraid.example")) as api:
                def refuse(*args, failure=failure, **kwargs):
                    raise failure
                monkeypatch.setattr(api._http, "post", refuse)
                with pytest.raises(Error, match="unavailable"):
                    await api.metrics()

    asyncio.run(exercise())
