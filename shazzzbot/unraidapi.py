"""Fixed read-only GraphQL requests to the Unraid management API."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, TypeVar, cast
from urllib.parse import urlsplit

import aiohttp

from . import schema
from . import unraidapi_models as models
from .events import MAX_SHOWN, Event
from .services import valid_tls_name
from .unraid import Array, Parity

log = logging.getLogger(__name__)
REQUEST_TIMEOUT = 10.0
CONNECT_TIMEOUT = 3.0
BODY_LIMIT = 256 * 1024
MAX_BACKOFF = 300
CONTENTS = frozenset({"application/json", "application/graphql-response+json"})
AUTH_CODES = frozenset({"UNAUTHENTICATED", "FORBIDDEN"})
AUTHORITY = re.compile(r"(\[[0-9a-fA-F:.]+\]|[a-zA-Z0-9.-]+)(?::[0-9]{1,5})?")


class Operation(Enum):
    INFO = "Info"
    METRICS = "Metrics"
    NETWORK = "Network"
    ARRAY = "Array"
    ARRAY_WITH_TEMPERATURE = "ArrayWithTemperature"
    PARITY_STATUS = "ParityStatus"
    ARCHIVE = "Archive"
    VMS = "Vms"


POLICY = {
    Operation.INFO: (60, 120),
    Operation.METRICS: (10, 25),
    Operation.NETWORK: (10, 25),
    Operation.ARRAY: (15, 35),
    Operation.ARRAY_WITH_TEMPERATURE: (15, 35),
    Operation.PARITY_STATUS: (15, 35),
    Operation.ARCHIVE: (30, 75),
    Operation.VMS: (15, 35),
}


DOCUMENTS = {
    Operation.INFO: ("info", """query Info {
  info {
    versions { core { unraid api } }
    os { hostname uptime }
    primaryNetwork { name speed }
  }
}"""),
    Operation.METRICS: ("metrics", """query Metrics {
  metrics { cpu { percentTotal cpus { percentTotal } } memory { total available } }
}"""),
    Operation.NETWORK: ("metrics", """query Network {
  metrics { network { name bytesReceived bytesSent rxSec txSec lastUpdated } }
}"""),
    Operation.ARRAY: ("array", """query Array {
  array {
    state
    disks { name type device status color rotational fsSize fsFree numErrors }
    parities { name type device status color rotational fsSize fsFree numErrors }
    caches { name type device status color rotational fsSize fsFree numErrors }
    bootDevices { name type device status color rotational fsSize fsFree numErrors }
  }
}"""),
    Operation.ARRAY_WITH_TEMPERATURE: ("array", """query ArrayWithTemperature {
  array {
    state
    disks { name type device status color rotational fsSize fsFree numErrors temp }
    parities { name type device status color rotational fsSize fsFree numErrors temp }
    caches { name type device status color rotational fsSize fsFree numErrors temp }
    bootDevices { name type device status color rotational fsSize fsFree numErrors temp }
  }
}"""),
    Operation.PARITY_STATUS: ("array", """query ParityStatus {
  array { parityCheckStatus { status progress running paused correcting } }
}"""),
    Operation.ARCHIVE: ("notifications", """query Archive {
  notifications { list(filter: {type: ARCHIVE, offset: 0, limit: 64}) {
    id title subject importance timestamp
  } }
}"""),
    Operation.VMS: ("vms", """query Vms {
  vms { domains { name state } }
}"""),
}


class Error(Exception):
    def __init__(self, reason: str, status: int | None = None, count: int | None = None):
        super().__init__(reason)
        self.reason, self.status, self.count = reason, status, count


@dataclass(frozen=True)
class Settings:
    url: str
    tls_name: str = ""
    tls_sha256: str = ""


_T = TypeVar("_T")


@dataclass
class _Cache:
    value: object = None
    received: float | None = None
    next_poll: float = -math.inf
    delay: int = 0
    failure: tuple[str, int | None, int | None] | None = None
    pending: asyncio.Task[None] | None = None


def settings(url: str, tls_name: str = "", tls_sha256: str = "") -> Settings:
    if (not isinstance(url, str) or not url.isascii() or any(not 33 <= ord(c) <= 126 for c in url)
            or "?" in url or "#" in url):
        raise ValueError("Unraid API requires an HTTPS origin")
    try:
        origin = urlsplit(url)
        if (origin.scheme != "https" or not AUTHORITY.fullmatch(origin.netloc)
                or origin.path not in ("", "/") or not origin.hostname or not valid_tls_name(origin.hostname)
                or origin.port == 0):
            raise ValueError
    except ValueError:
        raise ValueError("Unraid API requires an HTTPS origin") from None
    if not isinstance(tls_name, str) or not isinstance(tls_sha256, str) or tls_name and tls_sha256:
        raise ValueError("Unraid API requires at most one TLS override")
    if tls_name and not valid_tls_name(tls_name):
        raise ValueError("Unraid API TLS name must be a DNS name or IP address")
    if tls_sha256 and not re.fullmatch(r"[0-9a-fA-F]{64}", tls_sha256):
        raise ValueError("Unraid API TLS fingerprint must contain 64 hexadecimal characters")
    return Settings("https://" + origin.netloc, tls_name, tls_sha256.lower())


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("duplicate JSON key")
        result[name] = value
    return result


def _finite(number: str) -> float:
    value = float(number)
    if not math.isfinite(value):
        raise ValueError("non-finite JSON value")
    return value


def _error_code(error: object) -> str:
    extensions = error.get("extensions") if isinstance(error, dict) else None
    code = extensions.get("code") if isinstance(extensions, dict) else None
    return code if isinstance(code, str) else ""


def _decode(body: bytearray, root: str, *, nullable: bool = False) -> dict[str, Any] | None:
    try:
        envelope = json.loads(body.decode("utf-8"), object_pairs_hook=_object,
                              parse_float=_finite, parse_constant=_finite)
    except (ValueError, RecursionError):
        raise Error("malformed", 200) from None
    if not isinstance(envelope, dict) or set(envelope) - {"data", "errors", "extensions"}:
        raise Error("malformed", 200)
    if "extensions" in envelope and not isinstance(envelope["extensions"], dict):
        raise Error("malformed", 200)
    errors = envelope.get("errors", [])
    if not isinstance(errors, list):
        raise Error("malformed", 200)
    if errors:
        codes = {_error_code(error) for error in errors}
        if codes & AUTH_CODES:
            raise Error("refused", 200, len(errors))
        if codes == {"GRAPHQL_VALIDATION_FAILED"}:
            raise Error("unsupported", 200, len(errors))
        raise Error("graphql", 200, len(errors))
    data = envelope.get("data")
    if not isinstance(data, dict) or data.keys() != {root}:
        raise Error("malformed", 200)
    value = data[root]
    if value is None and nullable:
        return None
    if not isinstance(value, dict):
        raise Error("malformed", 200)
    return value


class Client:
    def __init__(self, config: Settings):
        config = settings(config.url, config.tls_name, config.tls_sha256)
        key = os.environ.get(schema.UNRAID_KEY_ENV, "")
        if not 6 <= len(key) <= 512 or any(not 33 <= ord(c) <= 126 for c in key):
            raise Error("invalid API key environment")
        self._key = key
        self._endpoint = config.url + "/graphql"
        self._tls_name = config.tls_name or None
        self._ssl = aiohttp.Fingerprint(bytes.fromhex(config.tls_sha256)) if config.tls_sha256 else True
        self._cache: dict[Operation, _Cache] = {}
        self._closed = False
        self._http = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=2),
            cookie_jar=aiohttp.DummyCookieJar(), trust_env=False, auto_decompress=False,
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT, connect=CONNECT_TIMEOUT, ceil_threshold=math.inf),
        )

    @classmethod
    def from_env(cls, config: Settings) -> Client:
        return cls(config)

    async def aclose(self) -> None:
        self._closed = True
        try:
            await self.cancel_pending()
        finally:
            self._cache.clear()
            await self._http.close()

    async def cancel_pending(self) -> None:
        pending = [(entry, entry.pending) for entry in self._cache.values() if entry.pending is not None]
        for _, task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*(task for _, task in pending), return_exceptions=True)
        for entry, task in pending:
            if entry.pending is task:
                entry.pending = None

    def cached_until(self, operation: Operation) -> float | None:
        entry = self._cache.get(operation)
        if self._closed or entry is None or entry.received is None or entry.failure is not None:
            return None
        return entry.received + POLICY[operation][1]

    def network_until(self, iface: str | None) -> float | None:
        deadline = self.cached_until(Operation.NETWORK)
        if deadline is None:
            return None
        steady, now = time.monotonic(), time.time()
        records = cast(tuple[models.Network, ...], self._cache[Operation.NETWORK].value)
        for record in records:
            if record.name == iface and record.fresh(now):
                return min(deadline, steady + (record.updated + models.NETWORK_MAX_AGE - now))
        return None

    async def info(self) -> models.Info:
        return await self._read(Operation.INFO, lambda data: models.parse_info(data, secret=self._key))

    async def metrics(self) -> models.Metrics:
        return await self._read(Operation.METRICS, models.parse_metrics)

    async def network(self) -> tuple[models.Network, ...]:
        return await self._read(Operation.NETWORK, lambda data: models.parse_network(data, secret=self._key),
                                check=_fresh_network)

    async def inventory(self, *, with_temperature: bool = False) -> Array:
        operation = Operation.ARRAY_WITH_TEMPERATURE if with_temperature else Operation.ARRAY
        inventory = await self._read(operation, lambda data: models.parse_array(
            data, with_temperature=with_temperature, secret=self._key))
        return replace(inventory, parity=replace(inventory.parity), disks=[replace(disk) for disk in inventory.disks])

    async def parity(self) -> Parity:
        return replace(await self._read(Operation.PARITY_STATUS, models.parse_parity))

    async def archive(self, shown: int) -> list[Event]:
        archive = await self._read(Operation.ARCHIVE, lambda data: models.parse_events(data, secret=self._key))
        return archive[:min(MAX_SHOWN, max(1, shown))]

    async def vm_inventory(self) -> dict[str, list[str]] | None:
        inventory = await self._read(Operation.VMS, lambda data: models.parse_vms(data, secret=self._key))
        return {state: names.copy() for state, names in inventory.items()} if inventory is not None else None

    async def array(self, info: models.Info | None, *, with_temperature: bool = False) -> Array | None:
        try:
            inventory = await self.inventory(with_temperature=with_temperature)
        except Error:
            return None
        try:
            parity = await self.parity()
        except Error:
            parity = models.unknown_parity()
        return replace(inventory, name=info.hostname if info else None, version=info.unraid_version if info else None,
                       parity=parity)

    async def events(self, shown: int) -> list[Event] | None:
        try:
            return await self.archive(shown)
        except Error:
            return None

    async def vms(self) -> dict[str, list[str]] | None:
        try:
            return await self.vm_inventory()
        except Error:
            return None

    async def _read(self, operation: Operation, parser: Callable[[object], _T],
                    *, check: Callable[[_T], _T] | None = None) -> _T:
        if self._closed:
            raise Error("unavailable")
        entry = self._cache.setdefault(operation, _Cache())
        every, max_age = POLICY[operation]
        if entry.pending is None and time.monotonic() >= entry.next_poll:
            entry.pending = asyncio.create_task(self._refresh(operation, entry, every, parser, check))
        if entry.pending is not None:
            await asyncio.shield(entry.pending)
        if self._closed:
            raise Error("unavailable")
        if entry.failure is not None:
            raise Error(*entry.failure)
        if entry.received is None or time.monotonic() - entry.received > max_age:
            entry.value, entry.received = None, None
            raise Error("stale")
        value = cast(_T, entry.value)
        if check is None:
            return value
        try:
            recent = check(value)
        except Error as exc:
            entry.value, entry.received = None, None
            entry.failure = (exc.reason, exc.status, exc.count)
            log.debug("Unraid API %s cached data rejected (%s)", operation.value, exc.reason)
            raise
        entry.value = recent
        return recent

    async def _refresh(self, operation: Operation, entry: _Cache, every: int, parser: Callable[[object], _T],
                       check: Callable[[_T], _T] | None) -> None:
        try:
            raw = await self._query(operation)
            try:
                value = parser(raw)
                if check is not None:
                    value = check(value)
            except ValueError:
                log.debug("Unraid API %s data rejected (malformed)", operation.value)
                raise Error("malformed", 200) from None
            except Error as exc:
                log.debug("Unraid API %s data rejected (%s)", operation.value, exc.reason)
                raise
        except Error as exc:
            entry.value, entry.received = None, None
            entry.failure = (exc.reason, exc.status, exc.count)
            entry.delay = min(MAX_BACKOFF, entry.delay * 2 if entry.delay else every)
            entry.next_poll = time.monotonic() + entry.delay
        else:
            received = time.monotonic()
            entry.value, entry.received, entry.failure = value, received, None
            entry.delay = 0
            entry.next_poll = received + every
        finally:
            entry.pending = None

    async def _query(self, operation: Operation) -> dict[str, Any] | None:
        root, document = DOCUMENTS[operation]
        try:
            body = await self._post(operation, document)
            return _decode(body, root, nullable=operation is Operation.VMS)
        except Error as exc:
            log.debug("Unraid API %s failed (%s, HTTP %s, errors=%s)",
                      operation.value, exc.reason, exc.status, exc.count)
            raise

    async def _post(self, operation: Operation, document: str) -> bytearray:
        try:
            async with self._http.post(
                self._endpoint, json={"query": document, "operationName": operation.value},
                headers={"x-api-key": self._key, "Accept": "application/graphql-response+json, application/json",
                         "Accept-Encoding": "identity"},
                allow_redirects=False, ssl=self._ssl, server_hostname=self._tls_name,
            ) as response:
                return await _read_body(response)
        except (aiohttp.ClientSSLError, aiohttp.ServerFingerprintMismatch):
            raise Error("tls") from None
        except TimeoutError:
            raise Error("timeout") from None
        except (aiohttp.ClientError, OSError):
            raise Error("unavailable") from None


async def _read_body(response: aiohttp.ClientResponse) -> bytearray:
    status = response.status
    if status in (401, 403):
        raise Error("refused", status)
    if 300 <= status < 400:
        raise Error("redirect", status)
    if status != 200:
        raise Error("unavailable", status)
    encoding = response.headers.get("Content-Encoding", "identity").lower()
    if response.content_type not in CONTENTS or encoding != "identity":
        raise Error("malformed", status)
    if response.content_length is not None and response.content_length > BODY_LIMIT:
        raise Error("oversize", status)
    body = bytearray()
    async for chunk in response.content.iter_chunked(16384):
        if len(body) + len(chunk) > BODY_LIMIT:
            raise Error("oversize", status)
        body.extend(chunk)
    return body


def _fresh_network(records: tuple[models.Network, ...]) -> tuple[models.Network, ...]:
    now = time.time()
    recent = tuple(record for record in records if record.fresh(now))
    if records and not recent:
        raise Error("stale", 200)
    return recent
