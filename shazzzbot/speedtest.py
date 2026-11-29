"""Speedtest Tracker results for the System card and separately authorized manual runs."""
import json
import logging
import math
import time
from datetime import UTC, datetime
from typing import Any, NamedTuple

import aiohttp

from . import forge, sysimage
from .collectors import Runs
from .panel import WARNING
from .tasktimes import elapsed

BODY_LIMIT = 64 * 1024
EVERY = 300.0
RUNNING = frozenset({"benchmarking", "checking", "running", "started", "waiting"})
STATUSES = RUNNING | {"completed", "failed", "skipped"}
MAX_AGE = 99 * 86400
MAX_MBPS = 999_000.0
log = logging.getLogger(__name__)


class Result(NamedTuple):
    down: float | None  # bytes per second
    up: float | None
    ping: float | None  # ms
    status: str
    at: float


class State(NamedTuple):
    result: Result | None = None
    error: str | None = None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return None
    return float(value)


def parse(payload: object) -> Result:
    data = payload.get("data") if isinstance(payload, dict) else None
    data = data if isinstance(data, dict) else {}
    status, created = data.get("status"), data.get("created_at")
    if not isinstance(status, str) or status.lower() not in STATUSES or not isinstance(created, str) \
            or len(created) > 40:
        raise ValueError("bad status or created_at")
    try:
        at = datetime.fromisoformat(created)
        stamp = (at if at.tzinfo else at.replace(tzinfo=UTC)).timestamp()
    except (ValueError, OverflowError):
        raise ValueError("bad created_at") from None
    out = Result(_number(data.get("download")), _number(data.get("upload")), _number(data.get("ping")),
                 status.lower(), stamp)
    if out.status == "completed" and None in out[:3]:
        raise ValueError("completed without values")
    return out


async def _request(session: aiohttp.ClientSession, url: str, key: str, *, start: bool = False) -> bytes | None:
    try:
        token = forge.credential(key)
    except forge.Problem:
        raise forge.Problem("token rejected") from None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    send = session.post if start else session.get
    path = "/api/v1/speedtests/run" if start else "/api/v1/results/latest"
    status = 0
    try:
        async with send(url.rstrip("/") + path, headers=headers,
                        timeout=forge.TIMEOUT, allow_redirects=False) as response:
            status = response.status
            if status == 404 and not start:
                return None
            if status in (401, 403):
                raise forge.Problem("token rejected", status)
            if status != (201 if start else 200):
                raise forge.Problem(f"HTTP {status}", status)
            if response.content_length is not None and response.content_length > BODY_LIMIT:
                raise forge.Problem("response too large", status)
            body = bytearray()
            async for chunk in response.content.iter_chunked(8192):
                body.extend(chunk)
                if len(body) > BODY_LIMIT:
                    raise forge.Problem("response too large", status)
    except (TimeoutError, aiohttp.ClientError):
        raise forge.Problem("unreachable", status) from None
    except ValueError:
        raise forge.Problem("invalid URL") from None
    return bytes(body)


async def run(session: aiohttp.ClientSession, url: str, key: str) -> None:
    await _request(session, url, key, start=True)


async def latest(session: aiohttp.ClientSession, url: str, key: str) -> Result | None:
    """None until the tracker has a first result (404)."""
    body = await _request(session, url, key)
    if body is None:
        return None
    try:
        return parse(json.loads(body))
    except (ValueError, OverflowError, RecursionError):
        raise forge.Problem("invalid data") from None


class Poller:
    def __init__(self) -> None:
        self.state = State()
        self.source: tuple[str, str] | None = None
        self._at = -math.inf

    def invalidate(self) -> None:
        self._at = -math.inf

    async def read(self, session: aiohttp.ClientSession | None, cfg: Any, runs: Runs | None = None) -> State:
        """The current state; fetches at most every EVERY seconds, and starts over when the URL or key changes."""
        source = (cfg.speedtest_url, cfg.speedtest_key)
        if source != self.source:
            self.source, self.state, self._at = source, State(), -math.inf
        started = time.monotonic()
        if session is None or started - self._at < EVERY:
            return self.state
        self._at = started
        try:
            result = await latest(session, *source)
        except forge.Problem as error:
            if str(error) != self.state.error:
                log.warning("speedtest latest result failed: %s", error)
            self.state = self.state._replace(error=str(error))
            if runs is not None:
                runs.done("speedtest", started, type(error).__name__)
            return self.state
        except Exception as error:
            if runs is not None:
                runs.done("speedtest", started, type(error).__name__)
            raise
        if self.state.error is not None:
            log.info("speedtest latest result recovered")
        self.state = State(result)
        if runs is not None:
            runs.done("speedtest", started)
        log.debug("speedtest latest result: %s in %.0f ms", result.status if result else "none yet",
                  (time.monotonic() - started) * 1000)
        return self.state

    def dump(self) -> dict:
        return {"result": None if self.state.result is None else self.state.result._asdict(),
                "error": self.state.error}

    def restore(self, raw: dict, cfg: Any) -> None:
        result = raw.get("result")
        self.state = State(None if result is None else Result(**result), raw.get("error"))
        self.source = (cfg.speedtest_url, cfg.speedtest_key)


def _mbps(rate: float | None) -> str:
    return sysimage.sig3(min(MAX_MBPS, (rate or 0.0) * 8 / 1e6), 1000, "bps")


def row(state: State, now: float, stale_hours: int) -> sysimage.Row:
    r = state.result
    age = elapsed(min(MAX_AGE, max(0.0, now - r.at))) if r else ""
    cols: tuple[str, ...] = ()
    if r is None:
        text = state.error or "no result yet"
    elif r.status == "completed":
        cols = (f"{sysimage.DOWN} {_mbps(r.down)}", f"{sysimage.UP} {_mbps(r.up)}",
                f"{min(9999, round(r.ping or 0.0))} ms, {age} ago")
        text = "   ".join(cols)
    elif r.status in RUNNING:
        text = "test running"
    else:
        text = f"last test {r.status} ({age} ago)"
    if state.error:
        reason = state.error
    elif r and r.status == "completed" and now - r.at > stale_hours * 3600:
        reason = f"no new result for {age}"
    else:
        reason = text if r and r.status in ("failed", "skipped") else ""
    if not reason:
        return sysimage.Row("Speedtest", text, cols=cols)
    return sysimage.Row("Speedtest", text, dot=WARNING, level=WARNING, cols=cols,
                        issues=((WARNING, f"Speedtest: {reason}"),))

