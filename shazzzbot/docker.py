"""Docker through a proxy limited to inventory, stats, start, stop and restart."""
import ipaddress
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, NamedTuple

import aiohttp

from .tasktimes import elapsed

log = logging.getLogger(__name__)
PROJECT = "com.docker.compose.project"
REPLY_LIMITS = {"list": 8 * 1024**2, "info": 2 * 1024**2, "stats": 2 * 1024**2}
INVENTORY_LIMIT = 4096
JSON_DEPTH_LIMIT = 64
_EXITED = re.compile(r"Exited \((\d+)\)")
_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
_CONTAINER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")
_JSON_TYPE = re.compile(r"application/(?:[A-Za-z0-9_.+-]+\+)?json")
_JSON_MARKS = re.compile(rb'"|\\.|[\[\]{}]', re.DOTALL)


class _ReplyError(aiohttp.ClientPayloadError):
    pass


class Engine(NamedTuple):
    version: str
    driver: str
    images: int


@dataclass
class Stats:
    cpu: float | None = None
    memory: int | None = None
    limit: int | None = None
    rx: int | None = None
    tx: int | None = None
    read: int | None = None
    write: int | None = None
    pids: int | None = None


def _get(data: object, *keys: str) -> Any:
    for key in keys:
        data = data.get(key) if isinstance(data, dict) else None
    return data


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 2**64 - 1 else None


def _cpu(data: object) -> float | None:
    values = [_count(_get(data, key, "cpu_usage", "total_usage")) for key in ("cpu_stats", "precpu_stats")]
    values += [_count(_get(data, key, "system_cpu_usage")) for key in ("cpu_stats", "precpu_stats")]
    cpus = _count(_get(data, "cpu_stats", "online_cpus"))
    if cpus is None or not cpus or any(value is None for value in values):
        return None
    current, previous, system, before = (int(value) for value in values if value is not None)
    if current < previous or system <= before:
        return None
    return (current - previous) / (system - before) * cpus * 100


def _network(data: object, key: str) -> int | None:
    rows = _get(data, "networks")
    if not isinstance(rows, dict) or not rows:
        return None
    counts = [_count(_get(row, key)) for row in rows.values()]
    return None if any(value is None for value in counts) else sum(value for value in counts if value is not None)


def _block(data: object, op: str) -> int | None:
    rows = _get(data, "blkio_stats", "io_service_bytes_recursive")
    if not isinstance(rows, list):
        return None
    total = 0
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("op"), str):
            return None
        if row["op"].lower() == op:
            count = _count(row.get("value"))
            if count is None:
                return None
            total += count
    return total


def parse_stats(data: object) -> Stats:
    memory = _count(_get(data, "memory_stats", "usage"))
    cache = _count(_get(data, "memory_stats", "stats", "inactive_file"))
    if cache is None:
        cache = _count(_get(data, "memory_stats", "stats", "total_inactive_file"))
    return Stats(_cpu(data), max(0, memory - (cache or 0)) if memory is not None else None,
                 _count(_get(data, "memory_stats", "limit")), _network(data, "rx_bytes"), _network(data, "tx_bytes"),
                 _block(data, "read"), _block(data, "write"), _count(_get(data, "pids_stats", "current")))


@dataclass
class Inventory:
    updated: float | None = None
    failed: bool = False

    def success(self) -> None:
        self.updated = time.monotonic()
        self.failed = False

    def note(self) -> str:
        if not self.failed:
            return ""
        if self.updated is None:
            return "Inventory unavailable; no successful read"
        age = elapsed(max(0, time.monotonic() - self.updated))
        return f"Inventory stale; last updated {age} ago"


@dataclass
class Container:
    id: str
    name: str
    state: str
    status: str
    project: str = ""
    networks: tuple[str, ...] = ()
    ports: tuple[int, ...] = ()  # TCP ports published on a non-loopback host address
    image: str = ""
    command: str = field(default="", repr=False)

    @property
    def unhealthy(self) -> bool:
        return "(unhealthy)" in self.status

    @property
    def exit_code(self) -> int | None:
        m = _EXITED.match(self.status)
        return int(m[1]) if m else None


def _mapping(value: object) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _ReplyError("invalid inventory map")
    return value


def _text(value: object, limit: int, reason: str) -> str:
    if not isinstance(value, str) or len(value) > limit:
        raise _ReplyError(reason)
    return value


def _ports(value: object) -> tuple[int, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise _ReplyError("invalid inventory ports")
    ports = set()
    for row in value:
        if not isinstance(row, dict) or not isinstance(row.get("Type"), str):
            raise _ReplyError("invalid inventory port")
        if row["Type"] != "tcp":
            continue
        port = row.get("PublicPort", 0)
        if type(port) is not int or not 0 <= port <= 65535:
            raise _ReplyError("invalid inventory port")
        if port:
            ip = _text(row.get("IP", ""), 255, "invalid inventory port address")
            try:
                if _reachable(ip):
                    ports.add(port)
            except ValueError:
                raise _ReplyError("invalid inventory port address") from None
    return tuple(sorted(ports))


def parse(rows: object) -> list[Container]:
    if not isinstance(rows, list) or len(rows) > INVENTORY_LIMIT:
        raise _ReplyError("invalid inventory size or shape")
    containers = []
    ids: set[str] = set()
    names: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise _ReplyError("invalid inventory row")
        cid, aliases = row.get("Id"), row.get("Names")
        if not isinstance(cid, str) or not _CONTAINER_ID.fullmatch(cid) or cid in ids:
            raise _ReplyError("invalid or duplicate inventory ID")
        if not isinstance(aliases, list) or not aliases or not isinstance(aliases[0], str):
            raise _ReplyError("invalid inventory name")
        name = aliases[0].removeprefix("/")
        if not _CONTAINER_NAME.fullmatch(name) or name in names:
            raise _ReplyError("invalid or duplicate inventory name")
        state = _text(row.get("State"), 255, "invalid inventory state")
        if not state:
            raise _ReplyError("invalid inventory state")
        status = _text(row.get("Status", ""), 512, "invalid inventory status")
        project = _text(_mapping(row.get("Labels")).get(PROJECT, ""), 255, "invalid inventory project")
        networks = _mapping(_mapping(row.get("NetworkSettings")).get("Networks"))
        network_names = tuple(sorted(_text(key, 255, "invalid inventory network") for key in networks))
        image, command = row.get("Image"), row.get("Command")
        containers.append(Container(
            cid, name, state, status, project, network_names, _ports(row.get("Ports")),
            image if isinstance(image, str) else "", command if isinstance(command, str) else "",
        ))
        ids.add(cid)
        names.add(name)
    return containers


def parse_info(data: object) -> Engine:
    if not isinstance(data, dict):
        raise _ReplyError("invalid info shape")
    version = _text(data.get("ServerVersion", ""), 255, "invalid info version")
    driver = _text(data.get("Driver", ""), 255, "invalid info driver")
    images = _count(data.get("Images", 0))
    if images is None:
        raise _ReplyError("invalid info image count")
    return Engine(version, driver, images)


def _stats_reply(data: object) -> Stats:
    if not isinstance(data, dict):
        raise _ReplyError("invalid stats shape")
    return parse_stats(data)


def _reachable(ip: str) -> bool:
    """A router can forward to any bind but loopback."""
    if not ip:
        return True
    a = ipaddress.ip_address(ip)
    return not (a.ipv4_mapped or a if isinstance(a, ipaddress.IPv6Address) else a).is_loopback


def _check_json_depth(body: bytearray) -> None:
    depth = 0
    quoted = False
    for match in _JSON_MARKS.finditer(body):
        mark = match[0]
        if mark == b'"':
            quoted = not quoted
        elif not quoted and len(mark) == 1:
            depth += 1 if mark in (b"[", b"{") else -1
            if depth > JSON_DEPTH_LIMIT:
                raise _ReplyError("reply nesting too deep")


async def _read_reply(response: aiohttp.ClientResponse, limit: int) -> object:
    if any(value.strip().lower() != "identity" for value in response.headers.getall("Content-Encoding", ())):
        raise _ReplyError("unexpected content encoding")
    if response.content_length is not None and response.content_length > limit:
        raise _ReplyError("reply too large")
    if not _JSON_TYPE.fullmatch(response.content_type):
        raise _ReplyError("unexpected content type")
    body = bytearray()
    async for chunk in response.content.iter_chunked(65536):
        if len(body) + len(chunk) > limit:
            raise _ReplyError("reply too large")
        body.extend(chunk)
    _check_json_depth(body)
    try:
        return json.loads(body.decode("utf-8"))
    except RecursionError:
        raise _ReplyError("reply nesting too deep") from None
    except ValueError:
        raise _ReplyError("invalid JSON reply") from None


class Docker:
    def __init__(self, url: str, session: aiohttp.ClientSession):
        self.url = url.rstrip("/")
        self.http = session

    async def _call(self, op: str, method: str, path: str, convert: Any = None, **kw: Any) -> Any:
        started = time.monotonic()
        if convert is not None:
            kw.update(headers={"Accept-Encoding": "identity"}, auto_decompress=False)
        try:
            async with self.http.request(method, f"{self.url}{path}", **kw) as r:
                r.raise_for_status()
                body = convert(await _read_reply(r, REPLY_LIMITS[op])) if convert is not None else None
        except Exception as e:
            detail = f" {e.status}" if isinstance(e, aiohttp.ClientResponseError) else ""
            if isinstance(e, _ReplyError):
                detail = f" ({e})"
            log.debug("docker %s failed in %.0fms: %s%s", op, (time.monotonic() - started) * 1000,
                      type(e).__name__, detail)
            raise
        log.debug("docker %s %d in %.0fms", op, r.status, (time.monotonic() - started) * 1000)
        return body

    async def list(self) -> list[Container]:
        rows: list[Container] = await self._call("list", "GET", "/containers/json", parse, params={"all": "1"})
        log.debug("docker list: %d containers", len(rows))
        return rows

    async def info(self) -> Engine:
        engine: Engine = await self._call("info", "GET", "/info", parse_info)
        return engine

    async def restart(self, cid: str, grace: int = 20) -> None:
        """Docker waits `grace` seconds before killing, so the request must outlive that."""
        await self._call("restart", "POST", f"/containers/{cid}/restart", params={"t": str(grace)},
                         timeout=aiohttp.ClientTimeout(total=grace + 30))

    async def start(self, cid: str) -> None:
        await self._call("start", "POST", f"/containers/{cid}/start", timeout=aiohttp.ClientTimeout(total=30))

    async def stop(self, cid: str, grace: int = 20) -> None:
        await self._call("stop", "POST", f"/containers/{cid}/stop", params={"t": str(grace)},
                         timeout=aiohttp.ClientTimeout(total=grace + 30))

    async def stats(self, cid: str) -> Stats:
        stats: Stats = await self._call("stats", "GET", f"/containers/{cid}/stats", _stats_reply,
                                        params={"stream": "false"}, timeout=aiohttp.ClientTimeout(total=10))
        return stats
