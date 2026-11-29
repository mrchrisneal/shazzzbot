"""Select and probe the Unraid API host source."""
from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import TypeVar

from . import helperclient, unraidapi
from .events import MAX_SHOWN, Event
from .helper.constants import version_number
from .host import Snapshot
from .unraid import Array
from .unraidapi import Operation
from .unraidapi_models import Info, Metrics, Network, SnapshotBuilder, Telemetry, unknown_parity

PROBE_TIMEOUT = 45
SAMPLE_MAX_AGE = 25
VERSION_FLOORS = {2: ((7, 2, 8), (4, 36, 1)), 3: ((7, 3, 3), (4, 37, 5))}
CHECKS = (Operation.INFO, Operation.METRICS, Operation.NETWORK, Operation.ARRAY,
          Operation.PARITY_STATUS, Operation.VMS, Operation.ARCHIVE)
API_ERRORS = frozenset({"tls", "refused", "unsupported", "malformed", "stale", "timeout",
                        "oversize", "redirect", "graphql", "unavailable"})
HELPER_ERRORS = frozenset({"refused", "malformed", "oversize", "timeout", "unreachable"})
_T = TypeVar("_T")


def _version(value: str | None, *, api: bool = False) -> tuple[int, int, int] | None:
    if not isinstance(value, str):
        return None
    core, sep, build = value.partition("-")
    if sep and (not api or re.fullmatch(r"(?:0|[1-9][0-9]{0,8})", build) is None):
        return None
    try:
        return version_number(core)
    except ValueError:
        return None


def supported_versions(unraid: str | None, api: str | None) -> bool:
    os_version, api_version = _version(unraid), _version(api, api=True)
    if os_version is None or api_version is None or os_version < (7, 2, 8):
        return False
    if os_version[:2] in ((7, 2), (7, 3)):
        floor, api_floor = VERSION_FLOORS[os_version[1]]
        return os_version >= floor and api_version >= api_floor
    return api_version >= VERSION_FLOORS[3][1]


@dataclass(frozen=True)
class Report:
    unraid_version: str | None
    api_version: str | None
    admitted: bool
    telemetry: bool
    checks: tuple[tuple[str, str], ...]


class ApiSource:
    def __init__(self, client: unraidapi.Client, events: bool, helper: helperclient.Settings | None,
                 on_admission_lost: Callable[[], None] | None):
        self._client = client
        self._events = events
        self._helper = helper
        self._on_admission_lost = on_admission_lost
        self._builder = SnapshotBuilder()
        self._checks = dict.fromkeys(CHECKS, "unchecked")
        if not events:
            self._checks[Operation.ARCHIVE] = "disabled"
        self._helper_check = "disabled" if helper is None else "unchecked"
        self._helper_at: float | None = None
        self._telemetry = False
        self._versions: tuple[str | None, str | None] = (None, None)
        self._latest: tuple[float, Snapshot] | None = None
        self._iface: str | None = None
        self._inventory: dict[str, list[str]] | None = None
        self.generation = 0

    @classmethod
    async def start(cls, settings: unraidapi.Settings, *, events: bool = False,
                    helper: helperclient.Settings | None = None,
                    on_admission_lost: Callable[[], None] | None = None) -> ApiSource:
        source = cls(unraidapi.Client.from_env(settings), events, helper, on_admission_lost)
        try:
            try:
                async with asyncio.timeout(PROBE_TIMEOUT):
                    await source._probe()
            except TimeoutError:
                await source._client.cancel_pending()
        except (Exception, asyncio.CancelledError):
            await source.close()
            raise
        return source

    async def _probe(self) -> None:
        info = await self._info()
        if info is None:
            return
        async with asyncio.TaskGroup() as batch:
            batch.create_task(self._metrics())
            batch.create_task(self._network(info))
            batch.create_task(self._check(Operation.ARRAY, self._client.inventory()))
            batch.create_task(self._check(Operation.PARITY_STATUS, self._client.parity()))
            batch.create_task(self._vms())
            if self._events:
                batch.create_task(self._archive(MAX_SHOWN))
            if self._helper is not None:
                batch.create_task(self._select_telemetry(self._helper))

    async def _check(self, operation: Operation, read: Awaitable[_T],
                     missing: Callable[[_T], bool] | None = None) -> _T | None:
        try:
            result = await read
        except unraidapi.Error as error:
            self._checks[operation] = error.reason if error.reason in API_ERRORS else "unavailable"
            return None
        self._checks[operation] = "missing" if result is None or (missing and missing(result)) else "ok"
        return result

    async def _info(self) -> Info | None:
        info = await self._check(Operation.INFO, self._client.info())
        if info is not None:
            os_version, api_version = info.unraid_version, info.api_version
            self._versions = (os_version if _version(os_version) else None,
                              api_version if _version(api_version, api=True) else None)
            if supported_versions(os_version, api_version):
                return info
            self._checks[Operation.INFO] = "unsupported version"
        else:
            self._versions = (None, None)
        self.generation += 1
        if self._on_admission_lost is not None:
            self._on_admission_lost()
        self._latest = self._inventory = None
        self._builder.from_telemetry(None)
        return None

    async def _metrics(self) -> Metrics | None:
        return await self._check(Operation.METRICS, self._client.metrics(),
                                 lambda value: value.cpu_pct is None or not value.cpu_cores or value.mem_total is None)

    async def _network(self, info: Info) -> tuple[Network, ...] | None:
        self._iface = info.iface
        return await self._check(
            Operation.NETWORK, self._client.network(),
            lambda rows: info.speed_mbps is None or not any(row.name == info.iface for row in rows),
        )

    async def _read_telemetry(self, helper: helperclient.Settings) -> Telemetry | None:
        try:
            result = await helperclient.request(helper, "telemetry")
        except helperclient.Error as error:
            self._helper_check = error.reason if error.reason in HELPER_ERRORS else "unavailable"
            return None
        self._helper_check = "ok"
        self._helper_at = time.monotonic()
        return result

    async def _select_telemetry(self, helper: helperclient.Settings) -> None:
        self._telemetry = await self._read_telemetry(helper) is not None

    def _fresh(self, operation: Operation) -> bool:
        deadline = self._client.cached_until(operation)
        return deadline is not None and time.monotonic() <= deadline

    def _admitted(self) -> bool:
        return self.admission_deadline() is not None

    def admission_deadline(self) -> float | None:
        deadline = self._client.cached_until(Operation.INFO)
        if self._checks[Operation.INFO] == "ok" and deadline is not None and time.monotonic() <= deadline:
            return deadline
        return None

    def read_deadline(self, operation: Operation) -> float | None:
        return self._client.cached_until(operation)

    def current(self, expiry: float, generation: int) -> bool:
        return self.generation == generation and self._admitted() and time.monotonic() <= expiry

    async def sample(self, names: dict[str, str] | None = None) -> Snapshot:
        info = await self._info()
        if info is None:
            return Snapshot.unavailable()
        generation = self.generation
        expires = self.admission_deadline()
        deadlines = []
        if self._telemetry and self._helper is not None:
            reading = await self._read_telemetry(self._helper)
            sample = self._builder.from_telemetry(reading, names, stamp=time.monotonic())
        else:
            metrics, network = await asyncio.gather(self._metrics(), self._network(info))
            sample = self._builder.from_api(info, metrics, network, now=time.time())
            if metrics is not None:
                deadlines.append(self.read_deadline(Operation.METRICS))
            if sample.net_rx_bytes is not None:
                deadlines.append(self._client.network_until(info.iface))
        if (generation != self.generation or not self._admitted() or expires is None
                or any(deadline is None for deadline in deadlines)):
            self._builder.from_telemetry(None)
            return Snapshot.unavailable()
        expiry = min(expires, time.monotonic() + SAMPLE_MAX_AGE,
                     *(deadline for deadline in deadlines if deadline is not None))
        self._latest = (expiry, sample)
        return self.latest_sample()

    def sample_deadline(self) -> float | None:
        if self._admitted() and self._latest is not None and time.monotonic() <= self._latest[0]:
            return self._latest[0]
        return None

    def latest_sample(self) -> Snapshot:
        if self.sample_deadline() is not None and self._latest is not None:
            return self._latest[1]
        return Snapshot.unavailable()

    async def _observed(self, operation: Operation, read: Awaitable[_T]) -> tuple[_T | None, float | None]:
        value = await self._check(operation, read)
        return value, self.read_deadline(operation) if value is not None else None

    async def array_observation(self) -> tuple[Array | None, float | None]:
        info = await self._info()
        if info is None:
            return None, None
        expires = self.admission_deadline()
        generation = self.generation
        (inventory, disks_until), (parity, parity_until) = await asyncio.gather(
            self._observed(Operation.ARRAY, self._client.inventory()),
            self._observed(Operation.PARITY_STATUS, self._client.parity()),
        )
        if inventory is None or disks_until is None or expires is None:
            return None, None
        deadline = min(expires, disks_until, parity_until if parity_until is not None else expires)
        if not self.current(deadline, generation):
            return None, None
        return replace(inventory, name=info.hostname, version=info.unraid_version,
                       parity=parity or unknown_parity()), deadline

    async def array(self) -> Array | None:
        value, _ = await self.array_observation()
        return value

    async def _archive(self, shown: int) -> list[Event] | None:
        return await self._check(Operation.ARCHIVE, self._client.archive(shown))

    async def archive(self, shown: int) -> list[Event] | None:
        if not self._events or await self._info() is None:
            return None
        result = await self._archive(shown)
        return result if self._admitted() else None

    async def _vms(self) -> dict[str, list[str]] | None:
        inventory = await self._check(Operation.VMS, self._client.vm_inventory())
        self._inventory = {state: names.copy() for state, names in inventory.items()} if inventory is not None else None
        return inventory

    async def vms(self) -> dict[str, list[str]] | None:
        if await self._info() is None:
            return None
        result = await self._vms()
        return result if self._admitted() else None

    def cached_vms(self) -> dict[str, list[str]] | None:
        if self._inventory is None or not self._admitted() or not self._fresh(Operation.VMS):
            return None
        return {state: names.copy() for state, names in self._inventory.items()}

    def report(self) -> Report:
        checks = []
        for operation, status in self._checks.items():
            if status in {"ok", "missing"} and not self._fresh(operation):
                status = "stale"
            if operation is Operation.NETWORK and status == "ok" and self._client.network_until(self._iface) is None:
                status = "stale"
            checks.append((operation.value, status))
        helper_check = self._helper_check
        if helper_check == "ok" and self._helper_at is not None and time.monotonic() - self._helper_at > SAMPLE_MAX_AGE:
            helper_check = "stale"
        checks.append(("Telemetry", helper_check))
        return Report(*self._versions, self._admitted(), self._telemetry, tuple(checks))

    async def close(self) -> None:
        if self._on_admission_lost is not None:
            self._on_admission_lost()
        await self._client.aclose()
